"""Growth cohort identity and availability."""

from datetime import datetime, timedelta, timezone

from core.services.ops import spark_growth

CUTOFF = datetime(2026, 12, 1, tzinfo=timezone.utc)
LAUNCH = "2026-11-28T08:00:00+00:00"
LATER = "2026-11-29T08:00:00+00:00"


def test_reinstalls_and_unlinked_launches_are_distinct_and_only_first_payment_counts():
    launch = int(datetime.fromisoformat(LAUNCH).timestamp())
    later = int(datetime.fromisoformat(LATER).timestamp())
    install_a = "00000000-0000-4000-8000-000000000001"
    install_b = "00000000-0000-4000-8000-000000000002"
    installs = [
        [install_a, LAUNCH, None, None, LATER, "anon_a"],
        [install_b, LATER, None, None, None, "anon_b"],
        ["c", LAUNCH, LATER, LATER, None, "anon_c"],
    ]
    channels = [
        ["user_a", "touch", None, '{"at":"2026-11-27T08:00:00Z","utm_source":"search"}'],
        ["user_b", "campaign", "2026-11-30T08:00:00Z", "too_late"],
        [install_b, "heard", "2026-11-30T08:00:00Z", "skipped"],
        ["c", "heard", LATER, "reddit"],
    ]
    accounts = [
        {"user_id": "user_a", "os_install_ids": {install_a}, "os_trial_started_at": launch + 1},
        {"user_id": "user_b", "os_install_ids": {install_b}},
    ]
    payments = [{"user_id": "user_a", "paid_at": later - 1}]
    voices = [["user_a", LATER], ["user_b", LATER]]
    web = [["browser", LAUNCH, "visit"], ["browser", LATER, "download"]]

    result = spark_growth.derive(
        web, installs, CUTOFF, 7, accounts=accounts, payments=payments, voice=voices, attribution=channels
    )

    assert [step["n"] for step in result["steps"]] == [1, 1, 3, 2, 1, 3, 1, 1]
    assert result["steps"][2]["of_prev"] is None
    assert result["steps"][4]["of_prev"] == {"k": 0, "n": 2}
    assert result["steps"][6]["of_prev"] == {"k": 1, "n": 3}
    assert {row["channel"]: row["installs"] for row in result["channels"]} == {"search": 1, "unknown": 1, "reddit": 1}
    assert result["time_to_first_task"][-1] == {"bucket": "unobserved", "k": 2, "n": 3}


def test_missing_sources_keep_available_stages():
    result = spark_growth.derive(None, [], CUTOFF, 30)
    assert [step["n"] for step in result["steps"]] == [None, None, 0, None, 0, None, None, None]
    assert result["channels"] is None


def test_campaign_and_referral_are_bounded_at_launch_and_survey_at_cutoff():
    installs = [
        ["a", LAUNCH, None, None, None, "user_a"],
        ["b", LAUNCH, None, None, None, "user_b"],
        ["c", LAUNCH, None, None, None, "anonymous"],
    ]
    channels = [
        ["user_a", "campaign", LAUNCH, "creator"],
        ["user_a", "referral", LATER, "referral"],
        ["user_b", "referral", LAUNCH, "referral"],
        ["c", "heard", "2026-12-02T00:00:00Z", "newsletter"],
    ]

    result = spark_growth.derive(None, installs, CUTOFF, 7, accounts=[], attribution=channels)

    assert result["channels"] == [
        {"channel": "creator", "installs": 1},
        {"channel": "referral", "installs": 1},
        {"channel": "unknown", "installs": 1},
    ]


def test_source_coverage_has_an_independent_lower_edge():
    newer = CUTOFF + timedelta(days=2)
    assert spark_growth.covers(newer, CUTOFF, 7)
    assert not spark_growth.covers(newer, CUTOFF, 90)
    assert not spark_growth.covers(CUTOFF - timedelta(seconds=1), CUTOFF, 7)


def test_historical_utm_requires_a_preceding_landing_and_respects_timestamped_first_touch():
    installs = [
        [name, LAUNCH, None, None, None, f"user_{name}"]
        for name in ("preceding", "undated", "same_time", "later", "first_touch")
    ]
    preceding = "2026-11-27T08:00:00Z"
    channels = [
        ["user_preceding", "legacy_touch", preceding, "historical"],
        ["user_undated", "legacy_touch", None, "unverified"],
        ["user_same_time", "legacy_touch", LAUNCH, "unverified"],
        ["user_later", "legacy_touch", LATER, "unverified"],
        ["user_first_touch", "legacy_touch", preceding, "historical"],
        ["user_first_touch", "touch", None, '{"at":"2026-11-27T08:00:00Z","utm_source":"first touch"}'],
        ["preceding", "heard", LATER, "survey"],
    ]

    result = spark_growth.derive(None, installs, CUTOFF, 7, accounts=[], attribution=channels)

    assert {row["channel"]: row["installs"] for row in result["channels"]} == {
        "historical": 1,
        "first touch": 1,
        "unknown": 3,
    }


def test_current_account_link_does_not_establish_sign_in_by_cutoff():
    iid = "00000000-0000-4000-8000-000000000001"
    account = {"user_id": "user_a", "os_install_ids": [iid, iid]}
    result = spark_growth.derive(
        None,
        [[iid, LAUNCH, None, None, None, "anon"]],
        CUTOFF,
        7,
        accounts=[account],
        payments=[{"user_id": "user_a", "paid_at": int(CUTOFF.timestamp()) + 1}],
        voice=[["user_a", "2026-12-02T00:00:00Z"]],
    )

    assert result["steps"][3]["label"] == "Currently linked to an account"
    assert result["steps"][3]["n"] == 1
    assert result["steps"][5]["n"] == result["steps"][7]["n"] == 0
