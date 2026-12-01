import sqlite3
from contextlib import closing

from core.services.ops import spark_quality


def test_crash_counts_use_thirty_days_under_every_range():
    rows = [
        [7, "crash", "1.2.3", "windows", 1, 1],
        [30, "crash", "1.2.3", "windows", 5, 2],
        [90, "crash", "1.2.3", "windows", 9, 3],
    ]
    for days in (7, 30, 90):
        assert spark_quality.derive(rows, days)["crashes"] == [
            {"version": "1.2.3", "platform": "windows", "people": 2, "reports": 5},
        ]


def test_terminal_event_allowlist_preserves_only_known_providers_and_sources():
    from core.observability.spark_events import allowed_properties

    for event in ("task_completed", "task_failed"):
        assert allowed_properties(event, {"provider": "claude", "source": "automation"}) == {
            "provider": "claude",
            "source": "automation",
        }
        assert allowed_properties(event, {"provider": "invalid", "source": "invalid"}) == {}


def test_query_uses_terminal_provider_and_install_scoped_start_evidence():
    sql = spark_quality.query("environment_filter", "account_filter")
    assert "e.properties.provider" in sql
    assert "brain_chosen" not in sql
    assert "event = 'task_started'" in sql
    assert "s.person_id = e.person_id" in sql
    assert "s.install_id = e.install_id" in sql
    assert "s.task_id = e.task_id" in sql
    assert "coalesce(nullIf(toString(e.properties.source), ''), s.source, '') != 'automation'" in sql


def test_query_counts_open_and_update_evidence_together_by_distinct_person():
    sql = spark_quality.query("environment_filter", "account_filter")
    assert "e.event in ('app_opened', 'update_installed'), ['opened']" in sql
    assert "properties.to_version" in sql
    assert "uniqExact(person_id)" in sql


def test_quality_counts_crash_retries_once_before_merges():
    sql = spark_quality.query("1 = 1", "1 = 1")
    # Run the query's grouped projection against pre-merge rows after category expansion.
    projection = sql.split("from (", 1)[0]
    projection = projection.replace("countIf(", "sum(").replace("uniqExact(", "count(distinct ")
    projection = projection.replace("if(", "iif(")
    rows = [
        (30, category, key, platform, event, person, event_uuid)
        for category, key, platform, event, person, event_uuid in [
            ("crash", "1.2.3", "windows", "problem_raised", "p1", "crash-1"),
            ("crash", "1.2.3", "windows", "problem_raised", "p1", "crash-1"),
            ("crash", "1.2.3", "windows", "problem_raised", "p1", "crash-2"),
            ("problem", "crash", "", "problem_raised", "p1", "crash-1"),
            ("problem", "crash", "", "problem_raised", "p1", "crash-1"),
            ("problem", "crash", "", "problem_raised", "p1", "crash-2"),
            ("problem", "brain.unavailable", "", "problem_raised", "p1", "other-1"),
            ("problem", "brain.unavailable", "", "problem_raised", "p1", "other-1"),
            ("provider", "claude", "", "task_completed", "p1", "done-1"),
            ("provider", "claude", "", "task_completed", "p1", "done-1"),
            ("provider", "claude", "", "task_failed", "p1", "failed-1"),
            ("failure", "quota", "", "task_failed", "p1", "failed-1"),
            ("opened", "1.2.3", "windows", "app_opened", "p1", "open-1"),
            ("opened", "1.2.3", "windows", "update_installed", "p1", "update-1"),
        ]
    ]
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("create table metrics (period, category, metric_key, metric_platform, event, person_id, uuid)")
        db.executemany("insert into metrics values (?, ?, ?, ?, ?, ?, ?)", rows)
        result = db.execute(
            projection + "from metrics group by period, category, metric_key, metric_platform"
        ).fetchall()

    assert set(result) == {
        (30, "crash", "1.2.3", "windows", 2, 1),
        (30, "problem", "crash", "", 2, 0),
        (30, "problem", "brain.unavailable", "", 2, 0),
        (30, "provider", "claude", "", 2, 1),
        (30, "failure", "quota", "", 1, 1),
        (30, "opened", "1.2.3", "windows", 2, 1),
    }
