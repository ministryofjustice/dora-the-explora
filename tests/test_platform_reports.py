"""Unit tests for Deployment Frequency in the MPE and CP platform reports.

The API helpers are replaced with in-memory pages, so these run without network
access or an ACCESS_TOKEN.
"""

from datetime import datetime, timedelta

import pytest

import cp_dora
import mpe_dora
from metrics_common import deployments_per_day

SINCE = datetime(2026, 1, 1)
UNTIL = datetime(2026, 4, 1)  # 90 days later


def deployment(created):
    return {
        "id": 1,
        "sha": "abc",
        "environment": "production",
        "created_at": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


@pytest.fixture(params=[(mpe_dora, "app_dora"), (cp_dora, "repo_dora")], ids=["mpe", "cp"])
def compute(request, monkeypatch):
    """Run one report's computation over deployments created at the given times."""
    module, function = request.param

    def run(created, until=UNTIL, **kwargs):
        page = [deployment(c) for c in sorted(created, reverse=True)]  # newest first
        monkeypatch.setattr(module, "_paginate", lambda *args, **kw: iter([page]))
        monkeypatch.setattr(module, "_api_get", lambda *args, **kw: (None, []))
        return getattr(module, function)("example", SINCE, until, "token", **kwargs)

    return run


def test_df_does_not_depend_on_how_deployments_are_spread(compute):
    # Regression: the denominator was 30 days per month that had a deployment.
    one_day = [datetime(2026, 1, 2, hour) for hour in range(12)]
    three_months = [datetime(2026, month, day) for month in (1, 2, 3) for day in (2, 3, 4, 5)]
    for created in (one_day, three_months):
        result = compute(created)
        assert result["deploys"] == 12
        assert result["df_per_day"] == pytest.approx(12 / 90)


def test_df_counts_the_days_of_a_long_window(compute):
    created = [datetime(2026, 1, 2, hour) for hour in range(12)]
    assert compute(created, until=datetime(2027, 9, 1))["df_per_day"] == pytest.approx(12 / 608)


def test_df_ignores_deployments_before_the_window(compute):
    result = compute([SINCE - timedelta(days=1), SINCE + timedelta(days=1)])
    assert result["deploys"] == 1
    assert result["df_per_day"] == pytest.approx(1 / 90)


def test_df_at_the_deployment_cap_covers_only_the_days_counted(compute):
    # One a day for 90 days, but only the newest 30 are counted.
    created = [UNTIL - timedelta(days=n) for n in range(1, 91)]
    result = compute(created, max_deploys=30)
    assert result["deploys"] == 30
    assert result["df_per_day"] == pytest.approx(1.0)


def test_df_is_zero_without_deployments_in_the_window(compute):
    assert compute([SINCE - timedelta(days=1)])["df_per_day"] == 0


def test_deployments_per_day_floors_the_window_at_one_day():
    assert deployments_per_day(3, SINCE, SINCE + timedelta(hours=6)) == 3


def test_df_ignores_deployments_after_the_window(compute):
    result = compute([datetime(2026, 3, 31), datetime(2026, 4, 2)])
    assert result["deploys"] == 1
    assert result["df_per_day"] == pytest.approx(1 / 90)


def test_df_covers_the_whole_window_when_the_cap_leaves_nothing_out(compute):
    # Exactly as many deployments as the cap, all in the last 30 of 90 days.
    created = [UNTIL - timedelta(days=n) for n in range(1, 31)]
    result = compute(created, max_deploys=30)
    assert result["deploys"] == 30
    assert result["df_per_day"] == pytest.approx(30 / 90)
