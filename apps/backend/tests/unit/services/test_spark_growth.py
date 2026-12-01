"""Growth cohort identity and availability."""

from datetime import datetime, timedelta, timezone

from core.services.ops import spark_growth

CUTOFF = datetime(2026, 12, 1, tzinfo=timezone.utc)
LAUNCH = "2026-11-28T08:00:00+00:00"
LATER = "2026-11-29T08:00:00+00:00"


def test_reinstalls_and_unlinked_launches_are_distinct_and_only_first_payment_counts():
    launch = int(datetime.fromisoformat(LAUNCH).timestamp())
    later = int(datetime.fromisoformat(LATER).timestamp())
    installs = [
        ["a", LAUNCH, None, None, LATER, "", "", '{"at":"2026-11-27T08:00:00Z","utm_source":"search"}', "friend"],
        ["b", LATER, None, None, None, "", "", '{"at":"2026-11-30T08:00:00Z","utm_source":"later"}', "skipped"],
        ["c", LAUNCH, LATER, LATER, None, "", "", "", "reddit"],
    ]
    accounts = [{"user_id": "user_a", "os_install_ids": {"a", "b"}, "os_trial_started_at": launch + 1}]
    payments = [{"user_id": "user_a", "paid_at": later - 1}]
    voices = [["user_a", LATER]]
    web = [["browser", LAUNCH, "visit"], ["browser", LATER, "download"]]

    result = spark_growth.derive(web, installs, CUTOFF, 7, accounts=accounts, payments=payments, voice=voices)

    assert [step["n"] for step in result["steps"]] == [1, 1, 3, 2, 1, 3, 1, 1]
    assert result["steps"][2]["of_prev"] is None
    assert result["steps"][4]["of_prev"] == {"k": 0, "n": 2}
    assert result["steps"][6]["of_prev"] == {"k": 1, "n": 3}
    assert {row["channel"]: row["installs"] for row in result["channels"]} == {"search": 1, "unknown": 1, "reddit": 1}
    assert result["time_to_first_task"][-1] == {"bucket": "unobserved", "k": 2, "n": 3}


def test_missing_sources_keep_available_stages():
    result = spark_growth.derive(None, [], CUTOFF, 30)
    assert [step["n"] for step in result["steps"]] == [None, None, 0, None, 0, None, None, None]
    assert result["channels"] == []


def test_source_coverage_has_an_independent_lower_edge():
    newer = CUTOFF + timedelta(days=2)
    assert spark_growth.covers(newer, CUTOFF, 7)
    assert not spark_growth.covers(newer, CUTOFF, 90)
    assert not spark_growth.covers(CUTOFF - timedelta(seconds=1), CUTOFF, 7)
