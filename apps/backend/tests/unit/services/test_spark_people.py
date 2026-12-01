import gzip
import json
from datetime import date, datetime, timezone
from hashlib import sha256
from unittest.mock import AsyncMock, Mock

import pytest
from botocore.exceptions import ClientError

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
    assert task["status"] == "failed"
    assert task["request"] == "Open the sample app"
    assert len(task["spans"]) == 11
    assert sum(span["tool"] == "open_app" for span in task["spans"]) == 6


def test_corrupt_and_empty_objects_are_unreadable():
    for raw in (b"not gzip", gzip.compress(b""), gzip.compress(b"{}")):
        assert spark_people.parse_object(raw, "fixture") == [{"task_id": "fixture", "error": "unreadable"}]


async def test_trace_listing_is_person_and_day_scoped_and_capped(monkeypatch):
    list_objects = Mock(
        return_value={"Contents": [{"Key": "data/traces/user_Test/2026-11-30/trace-key"}], "IsTruncated": True}
    )
    read_objects = AsyncMock(return_value=[])
    monkeypatch.setattr(spark_people, "_list", list_objects)
    monkeypatch.setattr(spark_people, "_read_keys", read_objects)
    assert await spark_people.traces("user_Test", "2026-11-30") == {"tasks": [], "partial": True}
    list_objects.assert_called_once_with("data/traces/user_Test/2026-11-30/", 200)
    read_objects.assert_awaited_once_with(["data/traces/user_Test/2026-11-30/trace-key"], summaries=True, selected=None)


async def test_tool_usage_counts_tool_steps_and_caches_the_capped_sample(monkeypatch):
    recent = AsyncMock(return_value=(["trace-key"], True, "data/traces/user_Test/"))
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
    endpoint = AsyncMock(
        return_value={
            "error": None,
            "stubbed": False,
            "results": [
                [
                    123,
                    "e1",
                    "task_failed",
                    "dlg_0123456789",
                    "mac",
                    "2.0",
                    "brain_timeout",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                ],
                [124, "e2", "task_completed", None, None, None, None, None, None, None, None, "lt30", None],
                [125, "e3", "voice_session_ended", None, None, None, None, None, "20", "0.01", "estimate", None, None],
            ],
        }
    )
    monkeypatch.setattr(spark_people.posthog_admin, "endpoint", endpoint)
    monkeypatch.setattr(spark_people.settings, "ENVIRONMENT", "prod")

    assert await spark_people._events("user_Test", "456:e2", ["sample-id"]) == (
        [
            (123, "e1", "task_failed", "mac · 2.0 · brain_timeout", "dlg_0123456789"),
            (124, "e2", "task_completed", "10–29 s", None),
            (125, "e3", "voice_session_ended", "20 s metered · Estimated cost US$0.01", None),
        ],
        None,
    )
    stem, sql = endpoint.call_args.args
    assert stem == "spark_prod_timeline"
    assert "properties.environment = 'prod'" in sql
    assert "properties.product = 'spark'" in sql
    assert "user_Test" not in sql
    assert endpoint.call_args.kwargs["variable"] == ("spark_timeline_cursor", "|0|z|", "user_Test|456|e2|sample-id")
    assert "person_distinct_ids" not in sql
    assert "distinct_id = toString(properties.install_id)" in sql


async def test_exact_trace_uses_upload_day_and_does_not_return_other_task_details(monkeypatch):
    day = "2026-11-30"
    tomorrow = "2026-12-01"
    prefix = "data/traces/user_Test/"
    other_key, match_key = f"{prefix}{day}/other", f"{prefix}{tomorrow}/match"
    files = {
        f"{prefix}{day}/": {"Contents": [{"Key": other_key}], "IsTruncated": True},
        f"{prefix}{tomorrow}/": {"Contents": [{"Key": match_key}]},
    }
    trace = {
        "task_id": "dlg_match",
        "started": f"{day}T23:59:00",
        "duration_ms": 50,
        "status": "stopped",
        "spans": [{"name": "step"}],
        "request": "sample",
    }
    monkeypatch.setattr(spark_people, "_list", lambda path, limit: files.get(path, {}))
    monkeypatch.setattr(
        spark_people, "_read_object", lambda key: [trace if key == match_key else {**trace, "task_id": "dlg_other"}]
    )

    assert await spark_people.traces("user_Test", day, "dlg_match") == {
        "tasks": [{**trace, "upload_day": tomorrow}],
        "partial": True,
    }
    assert await spark_people.traces("user_Test", day) == {
        "tasks": [
            {
                k: v
                for k, v in {**trace, "upload_day": day, "task_id": "dlg_other"}.items()
                if k not in ("spans", "request")
            }
        ],
        "partial": True,
    }


async def test_listed_trace_reopens_with_busy_nearby_partitions(monkeypatch):
    user = "user_Test"
    day = "2026-11-30"
    selected = f"dlg_{day}_023"
    listing = Mock(
        side_effect=lambda prefix, limit: {
            "Contents": [{"Key": f"{prefix}{index:03}"} for index in range(limit)],
            "IsTruncated": True,
        }
    )

    def read(key):
        _, upload_day, index = key.rsplit("/", 2)
        return [
            {
                "task_id": f"dlg_{upload_day}_{index}",
                "started": f"{upload_day}T00:00:00Z",
                "duration_ms": 50,
                "status": "done",
                "spans": [{"name": "step"}],
            }
        ]

    monkeypatch.setattr(spark_people, "_list", listing)
    monkeypatch.setattr(spark_people, "_read_object", read)

    summaries = await spark_people.traces(user, day)
    assert next(row for row in summaries["tasks"] if row["task_id"] == selected)["upload_day"] == day
    assert await spark_people.traces(user, day, selected) == {"tasks": [], "partial": True}

    listing.reset_mock()
    detail = await spark_people.traces(user, day, selected, exact_upload=True)
    assert [row["task_id"] for row in detail["tasks"]] == [selected]
    assert detail["tasks"][0]["spans"] == [{"name": "step"}]
    assert detail["partial"] is True
    listing.assert_called_once_with(f"data/traces/{user}/{day}/", 200)


async def test_s3_permission_error_is_not_a_corrupt_trace(monkeypatch):
    client = Mock()
    client.get_object.side_effect = ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
    monkeypatch.setattr(spark_people.spark_store, "_client", lambda: client)
    with pytest.raises(ClientError):
        await spark_people._read_keys(["data/traces/user_Test/2026-11-30/trace"])


async def test_recent_sample_walks_past_excluded_and_stale_prefixes(monkeypatch):
    today = date(2026, 12, 1)
    prefix = "data/traces/"
    outside = f"{prefix}user_Outside/"
    key = f"{outside}{today}/trace"
    historical = "user_Historical"
    monkeypatch.setattr(
        spark_people.spark_accounts, "historical_test_id_hashes", lambda: {sha256(historical.encode()).hexdigest()}
    )

    def listing(path, limit, **opts):
        if path == prefix:
            if opts.get("ContinuationToken"):
                return {"CommonPrefixes": [{"Prefix": outside}]}
            return {
                "CommonPrefixes": [
                    {"Prefix": f"{prefix}{uid}/"} for uid in (historical, "user_TeamEmail", "user_Stale")
                ],
                "IsTruncated": True,
                "NextContinuationToken": "more",
            }
        assert path in (outside, f"{prefix}user_Stale/")
        assert opts == {"StartAfter": f"{path}2026-11-25/"}
        return {"Contents": [{"Key": key, "LastModified": today}]} if path == outside else {}

    monkeypatch.setattr(spark_people, "_list", listing)
    assert await spark_people._recent_keys(today, frozenset({"user_TeamEmail"}), None) == ([key], False, None)


@pytest.mark.parametrize("unavailable", ["stripe", "events"])
async def test_partial_timeline_resumes_the_same_cursor_after_recovery(monkeypatch, unavailable):
    at = int(datetime.now(timezone.utc).timestamp())
    uid = "user_Test"
    monkeypatch.setattr(spark_people, "_row", AsyncMock(return_value={"user_id": uid, "os_created_at": at - 500}))
    events = [((at - n) * spark_people.MICROS, f"e{n}", "task_started", "", None) for n in range(51)]
    stripe = spark_people.spark_money.StripeFacts([], [{"user_id": uid, "paid_at": at, "amount_usd": 5}], [])
    event_read = AsyncMock(side_effect=[([], "timeout") if unavailable == "events" else (events, None), (events, None)])
    stripe_read = AsyncMock(side_effect=[None if unavailable == "stripe" else stripe, stripe])
    monkeypatch.setattr(spark_people, "_events", event_read)
    monkeypatch.setattr(spark_people.spark_money, "stripe_facts", stripe_read)

    before = f"{(at + 1) * spark_people.MICROS}:e1"
    partial = await spark_people.person(uid, before)
    assert partial["next_before"] is None
    assert (partial["events_error"] is not None) == (unavailable == "events")
    recovered = await spark_people.person(uid, before)
    assert recovered["next_before"]
    assert recovered["timeline"][0]["label"] == "Payment received"
    assert [call.args[1] for call in event_read.await_args_list] == [before, before]


async def test_person_binds_only_current_single_owner_install_and_shows_all_subscription_changes(monkeypatch):
    uid = "user_Test"
    mine, shared, other = [f"00000000-0000-4000-a000-00000000000{n}" for n in range(3)]
    at = int(datetime.now(timezone.utc).timestamp())
    row = {"user_id": uid, "os_created_at": at - 500, "os_install_ids": {mine, shared}}
    monkeypatch.setattr(spark_people, "_row", AsyncMock(return_value=row))
    monkeypatch.setattr(
        spark_people.spark_accounts,
        "account_rows",
        AsyncMock(
            return_value=[
                row,
                {"user_id": "user_Other", "os_install_ids": {shared, other}},
            ]
        ),
    )
    event_read = AsyncMock(return_value=([], None))
    monkeypatch.setattr(spark_people, "_events", event_read)
    subs = [
        {"user_id": uid, "started": at - 100, "canceled_at": at - 50, "status": "canceled"},
        {"user_id": uid, "started": at - 20, "canceled_at": None, "status": "active"},
    ]
    stripe = spark_people.spark_money.StripeFacts(subs, [{"user_id": uid, "paid_at": 1, "amount_usd": 5}], [])
    monkeypatch.setattr(spark_people.spark_money, "stripe_facts", AsyncMock(return_value=stripe))

    result = await spark_people.person(uid, None)
    event_read.assert_awaited_once_with(uid, None, [mine])
    assert result["stripe"]["status"] == "active"
    assert result["stripe"]["payments"] == []
    assert [row["label"] for row in result["timeline"]] == [
        "Started subscription",
        "Subscription cancellation recorded",
        "Started subscription",
        "Created Spark account",
    ]


async def test_search_detail_and_trace_share_historical_and_email_team_policy(monkeypatch):
    historical = "user_Historical"
    employee = "user_Employee"
    rows = [
        {"user_id": historical, "email": "history@example.test", "os_created_at": 1},
        {"user_id": employee, "email": "sample@thelightbulb.company", "os_created_at": 1},
    ]
    monkeypatch.setattr(
        spark_people.spark_accounts, "historical_test_id_hashes", lambda: {sha256(historical.encode()).hexdigest()}
    )
    monkeypatch.setattr(spark_people.spark_accounts, "account_rows", AsyncMock(return_value=rows))

    assert await spark_people.search("@") == []
    assert {row["user_id"] for row in await spark_people.search("@", True)} == {historical, employee}
    for row in rows:
        monkeypatch.setattr(spark_people, "_row", AsyncMock(return_value=row))
        assert await spark_people.person(row["user_id"], None) is None
        assert not await spark_people.trace_visible(row["user_id"], False)
        assert await spark_people.trace_visible(row["user_id"], True)


async def test_malformed_timeline_row_keeps_the_cursor_retryable(monkeypatch):
    result = {
        "error": None,
        "stubbed": False,
        "results": [
            [10**100, "e1", "task_failed", None, None, None, None, None, None, None, None, None, None],
        ],
    }
    monkeypatch.setattr(spark_people.posthog_admin, "endpoint", AsyncMock(return_value=result))
    assert await spark_people._events("user_Test", "456:e2", []) == ([], "invalid_response")
