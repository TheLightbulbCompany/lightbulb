"""Growth headline counts and paired denominators from dashboard snapshot rows."""

from datetime import datetime, timezone

from core.services.ops import spark_growth


def test_growth_counts_each_reached_stage_and_compares_only_observed_pairs():
    cutoff = datetime(2026, 12, 1, tzinfo=timezone.utc)
    first = "2026-11-28 08:00:00"
    later = "2026-11-29 08:00:00"
    before = "2026-11-20 08:00:00"
    after = "2026-12-02 08:00:00"
    rows = [
        [first, first, None, later, first, later, "referer", "creator", "launch", "friend"],
        [first, None, later, None, None, None, "", "", "search", "friend"],
        [first, None, None, None, None, after, "", "", "", "reddit"],
        [later, before, None, None, None, None, "", "", "", "skipped"],
        [before, first, None, None, None, None, "", "", "", ""],
    ]
    web = [
        ["a", first, "visit"],
        ["a", first, "visit"],
        ["a", later, "download"],
        ["b", later, "download"],
        ["z", after, "visit"],
    ]

    result = spark_growth.derive(web, rows, cutoff, 7)

    assert [s["n"] for s in result["steps"]] == [1, 2, 4, 1, 1, 1, 1, 1]
    assert [s["of_prev"] for s in result["steps"]] == [
        None,
        {"k": 1, "n": 1},
        None,
        {"k": 1, "n": 4},
        {"k": 0, "n": 1},
        {"k": 0, "n": 1},
        {"k": 1, "n": 1},
        {"k": 1, "n": 1},
    ]
    assert {c["channel"]: c["installs"] for c in result["channels"]} == {
        "referral": 1,
        "search": 1,
        "reddit": 1,
        "unknown": 1,
    }


def test_missing_sources_keep_available_stages_and_name_the_missing_steps():
    cutoff = datetime(2026, 12, 1, tzinfo=timezone.utc)
    result = spark_growth.derive(None, [], cutoff, 30)

    assert [s["label"] for s in result["steps"] if s["n"] is None] == ["Website visitors", "Download clickers"]
    assert result["channels"] == []
