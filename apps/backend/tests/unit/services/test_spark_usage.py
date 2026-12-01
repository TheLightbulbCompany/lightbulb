from datetime import UTC, datetime

from core.services.ops import spark_usage

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)


def conversation(person, day, *, hour=0, uid="", email="", voice=0, seconds=0, typed=1):
    return [person, uid, email, day, hour, voice, seconds, typed]


def test_active_new_and_previous_period():
    rows = [
        conversation("a", "2026-11-22"),
        conversation("a", "2026-11-28"),
        conversation("b", "2026-11-30"),
        conversation("c", "2026-11-10"),
    ]
    short = spark_usage.overview(rows, [], NOW, 7)
    longer = spark_usage.overview(rows, [], NOW, 30)
    assert set(short) == {"days", "tiles", "w1", "m1", "weekly", "cohorts", "people", "attention"}
    assert set(short["tiles"]) == {"users", "active", "new", "conversations", "voice_min", "trials", "paying"}
    assert short["tiles"]["active"] == {"value": 2, "prev": 1}
    assert short["tiles"]["new"] == {"value": 1, "prev": 1}
    assert longer["tiles"]["active"] == {"value": 3, "prev": 0}
    assert short["cohorts"] == longer["cohorts"]
    assert len(short["weekly"]) == 12
    assert short["weekly"][-1] == {"week": "2026-11-30", "new": 1, "returning": 0, "partial": True}


def test_retention_cells_and_too_early():
    rows = [
        conversation("a", "2026-11-20", email="a@example.com"),
        conversation("b", "2026-11-22", email="b@example.com"),
        conversation("a", "2026-11-23"),
        conversation("c", "2026-11-30"),
    ]
    result = spark_usage.overview(rows, [], NOW, 7)
    earlier, current = result["cohorts"]
    assert earlier["week"] == "2026-11-16"
    assert earlier["size"] == 2
    assert earlier["people"] == ["a@example.com", "b@example.com"]
    assert earlier["cells"][:3] == [{"k": 2, "n": 2}, {"k": 1, "n": 2}, None]
    assert current["week"] == "2026-11-30"
    assert current["cells"][1] is None
    assert result["w1"] == {"k": 1, "n": 2}
    assert result["m1"] is None


def account(uid, created, *, email=None, status="trial", paying=False):
    return {
        "user_id": uid,
        "email": email or f"{uid}@example.com",
        "created": int(created.timestamp()),
        "status": status,
        "trial_ends": None,
        "voice_s": 0,
        "paying": paying,
    }


def test_people_merge_anonymous_history_and_include_accounts_without_conversations():
    accounts = [
        account("user_a", datetime(2026, 11, 25, tzinfo=UTC), status="active", paying=True),
        account("user_d", datetime(2026, 11, 20, tzinfo=UTC)),
        account("user_team", NOW, status="active"),
    ]
    rows = [
        conversation("a", "2026-11-22"),
        conversation("a", "2026-11-29", uid="user_a", typed=2),
        conversation("alias", "2026-11-30", uid="user_a", voice=1, seconds=60, typed=0),
        conversation("unknown", "2026-11-30"),
    ]
    result = spark_usage.overview(rows, accounts, NOW, 7)
    assert result["tiles"]["users"] == {"value": 3, "prev": 1}
    assert result["tiles"]["active"] == {"value": 2, "prev": 1}
    assert result["tiles"]["trials"] == {"value": 1, "prev": None}
    assert result["tiles"]["paying"] == {"value": 1, "prev": None}
    assert len(result["people"]) == 4
    people = {person["user_id"]: person for person in result["people"]}
    assert people["user_a"] == {
        "email": "user_a@example.com",
        "user_id": "user_a",
        "status": "active",
        "first": "2026-11-22",
        "last": "2026-11-30",
        "conversations": 3,
        "days_active": 2,
        "voice_min": 1,
        "trend": "up",
    }
    assert people["user_d"]["first"] is None and people["user_d"]["last"] is None
    assert people["user_d"]["conversations"] == 0 and people["user_d"]["trend"] == "flat"
    assert people[None]["email"] is None and people[None]["trend"] == "new"
    assert any("user_d@example.com" in message for message in result["attention"])
    assert all("user_team@example.com" not in message for message in result["attention"])


def test_usage_counts_conversations_days_and_comebacks():
    rows = [
        conversation("a", "2026-11-15"),
        conversation("a", "2026-11-24", hour=15, voice=2, seconds=90, typed=1),
        conversation("a", "2026-11-25", hour=15),
        conversation("a", "2026-11-25", hour=16),
        conversation("a", "2026-11-30"),
        conversation("b", "2026-11-19"),
        conversation("b", "2026-11-26"),
    ]
    result = spark_usage.usage(rows, NOW, 7)
    assert set(result) == {"days", "weekly", "days_active", "habit", "by_hour", "voice_vs_typed", "comebacks"}
    assert result["weekly"] == [
        {"week": "2026-11-23", "conversations": 6, "voice_min": 1.5, "typed": 4, "people": 2},
        {"week": "2026-11-30", "conversations": 1, "voice_min": 0, "typed": 1, "people": 1},
    ]
    assert result["voice_vs_typed"] == {"voice": 2, "typed": 5}
    assert len(result["by_hour"]) == 24
    assert result["by_hour"][15] == 4 and result["by_hour"][16] == 1
    assert sum(result["by_hour"]) == 7
    assert result["days_active"] == {"1": 2, "2": 1, "3": 0, "4": 0, "5": 0, "6": 0, "7": 0}
    assert result["habit"] == 4 / 3
    assert result["comebacks"] == 1


def test_activity_snapshot_controls_hour_boundaries_and_week_maturity():
    snapshot = datetime.fromisoformat("2026-11-29T17:45:00-06:00")  # Sunday 23:45 UTC
    now = datetime(2026, 11, 30, 2, tzinfo=UTC)
    rows = [
        conversation("a", "2026-11-17"),
        conversation("a", "2026-11-22", hour=22),
        conversation("a", "2026-11-22", hour=23),
        conversation("a", "2026-11-29", hour=22),
        conversation("b", "2026-11-29", hour=23),
        conversation("c", "2026-11-30"),
    ]
    accounts = [account("user_a", datetime(2026, 11, 23, 1, tzinfo=UTC)), account("user_b", now)]
    stale = spark_usage.overview(rows, accounts, now, 7, activity_as_of=snapshot)
    assert stale["tiles"]["users"] == {"value": 2, "prev": 1}
    assert stale["tiles"]["conversations"] == {"value": 2, "prev": 2}
    assert stale["weekly"][-1] == {"week": "2026-11-23", "new": 0, "returning": 1, "partial": True}
    assert stale["w1"] is None
    assert spark_usage.usage(rows, snapshot, 7)["voice_vs_typed"] == {"voice": 0, "typed": 2}

    monday = datetime(2026, 11, 30, tzinfo=UTC)
    complete = spark_usage.overview(rows, accounts, monday, 7)
    assert complete["w1"] == {"k": 1, "n": 1}
    assert complete["weekly"][-2]["partial"] is False
    assert complete["weekly"][-1] == {"week": "2026-11-30", "new": 0, "returning": 0, "partial": True}
    assert spark_usage.usage(rows, monday, 7)["weekly"] == [
        {"week": "2026-11-23", "conversations": 2, "voice_min": 0, "typed": 2, "people": 2}
    ]


def test_retention_aggregates_mature_cohorts_and_flags_zero_return():
    rows = [
        conversation("a", "2026-10-12"),
        conversation("b", "2026-10-18"),
        conversation("a", "2026-11-09"),
        conversation("c", "2026-10-19"),
        conversation("c", "2026-10-26"),
    ]
    result = spark_usage.overview(rows, [], NOW, 7)
    assert result["w1"] == {"k": 1, "n": 3}
    assert result["m1"] == {"k": 1, "n": 3}
    assert any("2 people" in message and "week 1." in message for message in result["attention"])


def test_retention_headlines_include_cohorts_older_than_the_grid():
    rows = [
        conversation("older", "2026-08-24"),
        conversation("older", "2026-08-31"),
        conversation("older", "2026-09-21"),
        conversation("visible", "2026-11-16"),
    ]
    result = spark_usage.overview(rows, [], NOW, 7)
    assert [cohort["week"] for cohort in result["cohorts"]] == ["2026-11-16"]
    assert result["w1"] == {"k": 1, "n": 2}
    assert result["m1"] == {"k": 1, "n": 1}


def test_empty_and_invalid_rows_do_not_invent_activity():
    rows = [
        [],
        conversation("", "2026-11-28"),
        conversation("invalid", "2026-11-31"),
        conversation("invalid", "2026-11-28", hour=24),
        conversation("invalid", "2026-11-28", typed=-1),
        conversation("invalid", "2026-11-28", typed="1"),
        conversation("invalid", "2026-11-28", typed=0),
    ]
    result = spark_usage.overview(rows, [], NOW, 7)
    assert all(tile["value"] == 0 for tile in result["tiles"].values())
    assert result["w1"] is None and result["m1"] is None
    assert result["cohorts"] == result["people"] == result["attention"] == []
    assert len(result["weekly"]) == 12
    assert all(week["new"] == week["returning"] == 0 for week in result["weekly"])
    usage = spark_usage.usage(rows, NOW, 7)
    assert usage["habit"] is None
    assert not any(usage["days_active"].values())
    assert usage["by_hour"] == [0] * 24
    assert usage["voice_vs_typed"] == {"voice": 0, "typed": 0}
    assert usage["comebacks"] == 0


def test_open_hour_can_link_completed_activity_without_counting_its_conversations():
    snapshot = datetime(2026, 12, 1, 12, 23, tzinfo=UTC)
    rows = [
        conversation("person", "2026-11-30"),
        conversation("person", "2026-12-01", hour=12, uid="user_a"),
        conversation("future_person", "2026-11-30"),
        conversation("future_person", "2026-12-01", hour=13, uid="user_b"),
    ]
    accounts = [account("user_a", NOW), account("user_b", NOW)]
    result = spark_usage.overview(rows, accounts, snapshot, 7)
    assert result["tiles"]["active"] == {"value": 2, "prev": 0}
    assert result["tiles"]["conversations"] == {"value": 2, "prev": 0}
    people = {person["user_id"]: person for person in result["people"]}
    assert len(result["people"]) == 3
    assert people["user_a"]["first"] == people["user_a"]["last"] == "2026-11-30"
    assert people["user_a"]["conversations"] == 1
    assert people["user_b"]["first"] is None
