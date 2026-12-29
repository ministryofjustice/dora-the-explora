"""Per-repository DORA metrics for Cloud Platform (CP) tenants.

Each Cloud Platform *production* namespace provisions a GitHub Actions deployer
service account via a Terraform resource file (``resources/*github*.tf`` in the
``cloud-platform-environments`` repo). That definition names the repository the
service account deploys for, via ``github_repo = "..."`` (module-template form)
or ``github_repos = ["...", ...]`` (locals form). This is the authoritative
namespace->repo link -- more reliable than the free-text ``source-code``
annotation -- so this tool resolves tenant repos from the service account
definitions of production namespaces, then computes the four DORA metrics for
each from its GitHub Deployments.

IMPORTANT difference from MPE: CP applications deploy in different ways. Some
emit GitHub Deployment objects (usable here); many deploy via Concourse/kubectl
and emit NONE. This tool therefore performs a capability check per repo and
clearly reports "no GitHub deployment signal" rather than silently miscounting.
For repos that DO emit deployments, over the requested window:

  * Deployment Frequency  -- successful production deployments per day of the window.
  * Lead Time for Change  -- deployed commit author-date -> prod deploy success.
  * Change Failure Rate   -- share of conclusive prod deployments hitting error.
  * Mean Time to Recovery -- failed prod deployment -> next successful one.

"Production" is inferred from the environment name (production/prod/live) or the
deployment's production_environment flag.

Auth: reads ACCESS_TOKEN (see metrics_common.get_access_token). Needs repo read
on cloud-platform-environments and on the tenant repos.

Usage:
    python3 cp_dora.py --since 2025-01-01
    python3 cp_dora.py --repos laa-court-data-adaptor,address-matcher-api
    python3 cp_dora.py --limit 2    # only scan 2 code-search pages (quick)
"""

import argparse
import base64
import re
import statistics
import sys
import time
from datetime import datetime

import requests

import github_api
from metrics_common import (
    OWNER,
    configure_logger,
    deployments_per_day,
    get_access_token,
    utc_now,
)

CP_REPO = "cloud-platform-environments"
LIVE_PREFIX = "namespaces/live.cloud-platform.service.justice.gov.uk/"
# The service account definition names the deploy repo as github_repo = "x" or
# github_repos = ["x", ...]; it may live in any *.tf under the namespace.
GITHUB_REPO_RE = re.compile(r'github_repos?\s*=\s*(\[.*?\]|"[^"]+")', re.S)
QUOTED_RE = re.compile(r'"([\w.-]+)"')
PROD_ENV_RE = re.compile(r"(^|[-/])(production|prod|live)([-/]|$)", re.IGNORECASE)
SUCCESS_STATE = "success"
FAILURE_STATES = {"failure", "error"}
MIN_DEPLOYS = 10


def parse_gh_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)


def _api_get(url, token, params=None, max_tries=6):
    headers = github_api._headers(token)
    delay = 2
    for _ in range(max_tries):
        resp = requests.get(url, headers=headers, params=params,
                            timeout=github_api.REQUEST_TIMEOUT)
        if resp.status_code == 200:
            return resp, resp.json()
        if resp.status_code == 404:
            return resp, None  # repo/endpoint gone; caller handles
        remaining = resp.headers.get("x-ratelimit-remaining")
        if resp.status_code in (403, 429) and remaining == "0":
            reset = resp.headers.get("x-ratelimit-reset")
            wait = 60
            if reset and reset.isdigit():
                wait = min(900, max(1, int(reset) - int(time.time())) + 2)
            print(f"    rate-limited; sleeping {wait}s", file=sys.stderr)
            time.sleep(wait)
            continue
        if resp.status_code in (403, 429, 500, 502, 503):
            time.sleep(delay)
            delay = min(delay * 2, 120)
            continue
        resp.raise_for_status()
    raise RuntimeError(f"giving up on {url}")


def _paginate(url, token, params=None):
    while True:
        resp, data = _api_get(url, token, params=params)
        if data is None:
            break
        yield data
        nxt = resp.links.get("next")
        if not nxt:
            break
        url, params = nxt["url"], None


def _prod_namespace(path):
    """Return the production namespace for a repo file path, else None."""
    if not path.startswith(LIVE_PREFIX):
        return None
    ns = path[len(LIVE_PREFIX):].split("/")[0]
    return ns if (ns.endswith("-prod") or ns.endswith("-production")) else None


def enumerate_cp_repos(token, limit=None):
    """Return CP tenant repos from production namespaces' service account defs.

    Uses GitHub code search to find the ``github_repo``/``github_repos``
    argument wherever it lives in a namespace's ``resources/*.tf`` (it is not
    confined to a github-named file), restricts to production namespaces, then
    reads only those files to extract the repo name(s). Code search is capped at
    1000 results and rate-limited, so ``_api_get`` handles the pacing.
    """
    # 1. find candidate files via code search (paths only). Code search returns
    #    at most 1000 results (10 pages of 100); `limit` caps pages for quick runs.
    max_pages = min(limit, 10) if limit else 10
    paths = set()
    for page in range(1, max_pages + 1):
        url = (f"https://api.github.com/search/code?q=github_repo+"
               f"repo:{OWNER}/{CP_REPO}&per_page=100&page={page}")
        _, data = _api_get(url, token)
        items = (data or {}).get("items", [])
        for it in items:
            if _prod_namespace(it["path"]):
                paths.add(it["path"])
        if len(items) < 100:
            break

    # 2. read each candidate file and extract the deploy repo(s)
    repos = set()
    for path in sorted(paths):
        _, blob = _api_get(
            f"https://api.github.com/repos/{OWNER}/{CP_REPO}/contents/{path}",
            token)
        if not blob or "content" not in blob:
            continue
        text = base64.b64decode(blob["content"]).decode("utf-8", "replace")
        m = GITHUB_REPO_RE.search(text)
        if m:
            for name in QUOTED_RE.findall(m.group(1)):
                repos.add(name)
    print(f"resolved {len(repos)} deploy repos from {len(paths)} production "
          f"namespace service-account definitions", file=sys.stderr)
    return sorted(repos)


def repo_dora(repo, since, until, token, max_deploys=400):
    """Compute DORA for one CP repo, or flag no deployment signal."""
    url = f"https://api.github.com/repos/{OWNER}/{repo}/deployments"
    lead_times = []
    n_deploys = 0
    n_conclusive = 0
    n_failed = 0
    outcomes = []
    any_deployments = False

    window_start = since
    oldest_counted = None
    stop = False
    for page in _paginate(url, token, {"per_page": 100}):
        any_deployments = any_deployments or len(page) > 0
        if stop:
            break
        for dep in page:
            if not (dep.get("production_environment")
                    or PROD_ENV_RE.search(dep.get("environment") or "")):
                continue
            created = parse_gh_time(dep["created_at"])
            if created > until:
                continue  # made while the report was running
            if created < since:
                stop = True
                break
            if n_deploys >= max_deploys:
                window_start = oldest_counted  # this one and older are left out
                stop = True
                break
            n_deploys += 1
            oldest_counted = created
            try:
                _, statuses = _api_get(
                    f"https://api.github.com/repos/{OWNER}/{repo}"
                    f"/deployments/{dep['id']}/statuses?per_page=100", token)
            except Exception:
                statuses = None
            statuses = statuses or []
            success_t = None
            failed = False
            for s in statuses:
                st = s["state"]
                if st == SUCCESS_STATE and success_t is None:
                    success_t = parse_gh_time(s["created_at"])
                if st in FAILURE_STATES:
                    failed = True
            if statuses:
                n_conclusive += 1
                if failed:
                    n_failed += 1
                outcomes.append((success_t or created,
                                 "fail" if (failed and success_t is None) else "ok"))
            if success_t is not None:
                try:
                    _, commit = _api_get(
                        f"https://api.github.com/repos/{OWNER}/{repo}"
                        f"/commits/{dep['sha']}", token)
                    if commit:
                        ct = parse_gh_time(commit["commit"]["author"]["date"])
                        if (success_t - ct).total_seconds() >= 0:
                            lead_times.append((success_t - ct).total_seconds())
                # A missing/errored commit drops one deployment's lead time only.
                except Exception:  # nosec B110
                    pass

    if not any_deployments:
        return {"repo": repo, "deploys": 0, "signal": False}

    outcomes.sort(key=lambda e: e[0])
    open_fail = None
    recoveries = []
    for t, outcome in outcomes:
        if outcome == "fail" and open_fail is None:
            open_fail = t
        elif outcome == "ok" and open_fail is not None:
            recoveries.append((t - open_fail).total_seconds())
            open_fail = None

    return {
        "repo": repo, "signal": True, "deploys": n_deploys,
        "df_per_day": deployments_per_day(n_deploys, window_start, until),
        "lead_time_median_h": (statistics.median(lead_times) / 3600
                               if lead_times else None),
        "cfr_pct": (100 * n_failed / n_conclusive) if n_conclusive else None,
        "mttr_median_h": (statistics.median(recoveries) / 3600
                          if recoveries else None),
    }


def _fmt(v, suffix=""):
    return f"{v:.1f}{suffix}" if v is not None else "-"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--since", default="2025-01-01",
                        help="earliest deployment date to consider (YYYY-MM-DD)")
    parser.add_argument("--repos", default=None,
                        help="comma-separated repo names (default: enumerate CP)")
    parser.add_argument("--limit", type=int, default=None,
                        help="cap code-search pages when enumerating (quick runs)")
    args = parser.parse_args()

    since = datetime.strptime(args.since, "%Y-%m-%d")
    until = utc_now()
    token = get_access_token()
    logger = configure_logger()

    repos = (args.repos.split(",") if args.repos
             else enumerate_cp_repos(token, args.limit))
    print(f"{len(repos)} CP tenant repos to check", file=sys.stderr)

    results = []
    for i, repo in enumerate(repos):
        print(f"[{i+1}/{len(repos)}] {repo}", file=sys.stderr)
        try:
            results.append(repo_dora(repo, since, until, token))
        except Exception as e:
            print(f"  skip {repo}: {e}", file=sys.stderr)

    report = format_report(results, args.since)
    print(report)
    logger.info(report)


def _table(rows):
    """Render a Markdown table of repo result dicts (deploys-desc)."""
    out = ["| Repository | Deploys | DF/day | Lead time | CFR | MTTR |",
           "| --- | --: | --: | --: | --: | --: |"]
    for r in sorted(rows, key=lambda r: -r["deploys"]):
        out.append(
            f"| {r['repo']} | {r['deploys']} | {r['df_per_day']:.2f} | "
            f"{_fmt(r['lead_time_median_h'], 'h')} | "
            f"{_fmt(r['cfr_pct'], '%')} | {_fmt(r['mttr_median_h'], 'h')} |")
    return "\n".join(out)


def format_report(results, since):
    """Build a Markdown report: summary, active repos, collapsed long tail."""
    with_signal = [r for r in results if r.get("signal")]
    no_signal = [r for r in results if not r.get("signal")]
    active = [r for r in with_signal if r["deploys"] >= MIN_DEPLOYS]
    low_n = [r for r in with_signal if r["deploys"] < MIN_DEPLOYS]

    total_deploys = sum(r["deploys"] for r in with_signal)
    lead_times = [r["lead_time_median_h"] for r in active
                  if r["lead_time_median_h"] is not None]
    cfrs = [r["cfr_pct"] for r in active if r["cfr_pct"] is not None]

    lines = [
        "# DORA metrics for Cloud Platform tenants",
        f"Production deployments since **{since}**. DF/day is the average over every "
        f"day since then.",
        "",
        f"- **{len(results)}** tenant repos checked: **{len(with_signal)}** emit "
        f"GitHub Deployments, **{len(no_signal)}** do not (Concourse/kubectl etc, "
        f"collapsed below).",
        f"- **{len(active)}** with ≥{MIN_DEPLOYS} production deployments (shown "
        f"below); {len(low_n)} with fewer.",
        f"- **{total_deploys}** production deployments across the cohort.",
    ]
    if lead_times:
        lines.append(f"- Median lead time across active repos: "
                     f"**{statistics.median(lead_times):.1f}h**.")
    if cfrs:
        lines.append(f"- Median change failure rate across active repos: "
                     f"**{statistics.median(cfrs):.0f}%**.")
    lines += ["", "## Active repositories", "", _table(active)]

    if low_n:
        lines += ["",
                  f"<details><summary>{len(low_n)} repos with 1–"
                  f"{MIN_DEPLOYS - 1} deployments</summary>", "",
                  _table(low_n), "", "</details>"]
    if no_signal:
        names = ", ".join(sorted(r["repo"] for r in no_signal))
        lines += ["",
                  f"<details><summary>{len(no_signal)} repos with no GitHub "
                  f"deployment signal (likely Concourse/kubectl)</summary>", "",
                  names, "", "</details>"]
    return "\n".join(lines)


if __name__ == "__main__":
    main()
