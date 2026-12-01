import gzip
import json
from datetime import datetime, timezone

from core.observability import spark_store, spark_traces
from core.services.ops import spark_people


def test_timeline_merges_sources_and_paginates_timestamp_ties():
    instant = datetime(2026, 11, 30, tzinfo=timezone.utc)
    micros = int(instant.timestamp()) * 1_000_000
    events = [(micros, f"e{i:02}", "task_started", "", None) for i in range(51)]
    facts = [(micros, "s0", "payment", "Payment received", "$5.00")]
    first, cursor = spark_people.timeline_page(events, facts, None)
    assert len(first) == 50
    assert first[0]["label"] == "Payment received"
    remaining, cursor = spark_people.timeline_page(events, facts, cursor)
    assert len(remaining) == 2
    assert cursor is None


def test_trace_reads_task_and_eleven_children():
    now = 1796083200000000
    steps = [{"kind": "tool", "tool": "open_app"}] * 6 + [{"kind": "thinking"}] * 4 + [{"kind": "commentary"}]
    turns, rows = spark_store.log_rows(
        "user_Test",
        "fixture",
        {
            "task": {
                "id": "dlg_0123456789",
                "status": "failed",
                "request": "Open the sample app",
                "steps": steps,
            }
        },
        "all",
        now,
        {},
    )
    # Build the fixture with the production encoder to exercise OTLP AnyValue and parent IDs.
    assert len(rows) == 12
    raw = gzip.compress(json.dumps(spark_traces.to_otlp(turns, rows)[0]).encode())
    [task] = spark_people.parse_object(raw, "fixture")
    assert task["task_id"] == "dlg_0123456789"
    assert task["request"] == "Open the sample app"
    assert len(task["spans"]) == 11
    assert sum(span["tool"] == "open_app" for span in task["spans"]) == 6


def test_corrupt_and_empty_objects_are_unreadable():
    for raw in (b"not gzip", gzip.compress(b""), gzip.compress(b"{}")):
        assert spark_people.parse_object(raw, "fixture") == [{"task_id": "fixture", "error": "unreadable"}]


async def test_trace_listing_is_person_and_day_scoped_and_capped(monkeypatch):
    from unittest.mock import AsyncMock, Mock

    list_objects = Mock(return_value={"Contents": [{"Key": "trace-key"}], "IsTruncated": True})
    read_objects = AsyncMock(return_value=[])
    monkeypatch.setattr(spark_people, "_list", list_objects)
    monkeypatch.setattr(spark_people, "_read_keys", read_objects)
    assert await spark_people.traces("user_Test", "2026-11-30") == []
    list_objects.assert_called_once_with("data/traces/user_Test/2026-11-30/", 200)
    read_objects.assert_awaited_once_with(["trace-key"])


async def test_tool_usage_counts_tool_steps_and_caches_the_capped_sample(monkeypatch):
    from unittest.mock import AsyncMock

    recent = AsyncMock(return_value=(["trace-key"], True))
    read = AsyncMock(
        return_value=[
            {
                "spans": [
                    {"kind": "tool", "tool": "open_app"},
                    {"kind": "tool", "tool": "open_app"},
                    {"kind": "confirm", "tool": "open_app"},
                    {"kind": "thinking", "tool": None},
                ]
            }
        ]
    )
    monkeypatch.setattr(spark_people, "_tool_cache", {})
    monkeypatch.setattr(spark_people, "_recent_keys", recent)
    monkeypatch.setattr(spark_people, "_read_keys", read)

    for _ in range(2):
        assert await spark_people.top_tools(True) == {
            "tools": [{"name": "open_app", "count": 2}],
            "partial": True,
        }
    recent.assert_awaited_once()
    read.assert_awaited_once_with(["trace-key"])


async def test_person_events_use_the_environment_and_bind_the_cursor(monkeypatch):
    from unittest.mock import AsyncMock

    endpoint = AsyncMock(
        return_value={
            "error": None,
            "stubbed": False,
            "results": [[123, "e1", "task_failed", "dlg_0123456789", "mac", "2.0", "brain_timeout", None, None, None]],
        }
    )
    monkeypatch.setattr(spark_people.posthog_admin, "endpoint", endpoint)
    monkeypatch.setattr(spark_people.settings, "ENVIRONMENT", "prod")

    assert await spark_people._events("user_Test", "456:e2") == [
        (123, "e1", "task_failed", "mac · 2.0 · brain_timeout", "dlg_0123456789"),
    ]
    stem, sql = endpoint.call_args.args
    assert stem == "spark_prod_timeline"
    assert "properties.environment = 'prod'" in sql
    assert "properties.product = 'spark'" in sql
    assert "user_Test" not in sql
    assert endpoint.call_args.kwargs["variable"] == ("spark_timeline_cursor", "|0|z", "user_Test|456|e2")
