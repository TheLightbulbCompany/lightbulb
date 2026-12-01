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
