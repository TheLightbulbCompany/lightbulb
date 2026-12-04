"""The included brain's limit math (core.services.brain_key.settle), as a table."""

import pytest

from core.services import brain_key as bk

P, S, INC, T = bk._PERIOD, bk._START, bk._INCLUDED, bk._TOPUP


def state(period="2026-12", start=0.0, included=5.0, topup=0.0):
    return {P: period, S: start, INC: included, T: topup}


# (name, stored state, key usage, current period, included now, expected state, expected limit)
CASES = [
    (
        "same period, nothing changes",
        state(start=2, included=5, topup=8),
        3.0,
        "2026-12",
        5,
        state(start=2, included=5, topup=8),
        15,
    ),
    ("trial raised to monthly in the period", state(included=1), 0.4, "2026-12", 5, state(included=5), 5),
    ("included never lowers in a period", state(included=5), 0.0, "2026-12", 0, state(included=5), 5),
    (
        "new month, under included: topups untouched",
        state(start=0, included=5, topup=8),
        4.0,
        "2027-01",
        5,
        state(period="2027-01", start=4, included=5, topup=8),
        17,
    ),
    (
        "new month, spent past included eats topups",
        state(start=0, included=5, topup=8),
        7.0,
        "2027-01",
        5,
        state(period="2027-01", start=7, included=5, topup=6),
        18,
    ),
    (
        "new month, everything spent",
        state(start=0, included=5, topup=8),
        13.0,
        "2027-01",
        5,
        state(period="2027-01", start=13, included=5, topup=0),
        18,
    ),
    (
        "new month, overshoot cannot go negative",
        state(start=0, included=5, topup=2),
        20.0,
        "2027-01",
        5,
        state(period="2027-01", start=20, included=5, topup=0),
        25,
    ),
    (
        "new month after the trial's dollar",
        state(start=0, included=1, topup=0),
        0.9,
        "2027-01",
        5,
        state(period="2027-01", start=0.9, included=5, topup=0),
        5.9,
    ),
    (
        "new month while ended: no included, topups stay",
        state(start=1, included=5, topup=3),
        4.0,
        "2027-01",
        0,
        state(period="2027-01", start=4, included=0, topup=3),
        7,
    ),
]


@pytest.mark.parametrize(("name", "old", "usage", "period", "inc", "want", "limit"), CASES, ids=[c[0] for c in CASES])
def test_settle(name, old, usage, period, inc, want, limit):
    got = bk.settle(old, usage, period, inc)
    assert got[P] == want[P]
    assert [got[k] for k in (S, INC, T)] == pytest.approx([want[k] for k in (S, INC, T)])
    assert got["limit"] == pytest.approx(limit)


@pytest.mark.parametrize(
    ("limit", "usage", "included", "topup", "pct"),
    [(5, 0, 5, 0, 100), (5, 1.25, 5, 0, 75), (13, 5, 5, 8, 62), (5, 5, 5, 0, 0), (5, 9, 5, 0, 0), (1, 0, 0, 0, 100)],
)
def test_left_pct(limit, usage, included, topup, pct):
    assert bk.left_pct(state(included=included, topup=topup) | {"limit": limit}, usage) == pct


@pytest.mark.parametrize(
    ("now", "period", "renews"),
    [
        (1_800_000_000, "2027-01", "2027-02-01T00:00:00Z"),
        (1_796_000_000, "2026-11", "2026-12-01T00:00:00Z"),
        (1_798_000_000, "2026-12", "2027-01-01T00:00:00Z"),
    ],
)
def test_period_and_renewal(now, period, renews):
    assert (bk.period_of(now), bk.renews_at(now)) == (period, renews)
