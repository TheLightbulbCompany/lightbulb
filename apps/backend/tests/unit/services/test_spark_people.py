import gzip
import json
import re
import sqlite3
from datetime import date, datetime, timezone
from hashlib import sha256
from io import BytesIO
from unittest.mock import AsyncMock, Mock

import httpx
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
    read_objects.assert_awaited_once_with(
        ["data/traces/user_Test/2026-11-30/trace-key"], summaries=True, selected=None, cutoffs={"user_Test": 0}
    )


async def test_tool_usage_counts_tool_steps_and_caches_the_capped_sample(monkeypatch):
    key = "data/traces/user_Test/2026-11-30/trace-key"
    recent = AsyncMock(return_value=([key], True, "data/traces/user_Test/"))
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
    monkeypatch.setattr(spark_people, "_row", AsyncMock(return_value={"user_id": "user_Test"}))
    monkeypatch.setattr(spark_people, "_read_keys", read)

    for _ in range(2):
        assert await spark_people.top_tools(True) == {
            "tools": [{"name": "open_app", "count": 2}],
            "partial": True,
        }
    recent.assert_awaited_once()
    read.assert_awaited_once_with([key], cutoffs={"user_Test": 0})


@pytest.mark.parametrize("include_team", [False, True])
@pytest.mark.parametrize("revoked", [None, {"os_deleted_at": 1}, {"os_analytics_off": True}])
async def test_tool_sample_and_cache_respect_live_eligibility(monkeypatch, include_team, revoked):
    root = "data/traces/"
    person = f"{root}user_Test/"
    missing = f"{root}user_Missing/"
    today = datetime.now(timezone.utc).date()
    row = {"user_id": "user_Test"}
    listed = []

    def listing(prefix, limit, **options):
        listed.append(prefix)
        if prefix == root:
            return {"CommonPrefixes": [{"Prefix": person}, {"Prefix": missing}]}
        if prefix in (person, missing):
            return {"CommonPrefixes": [{"Prefix": f"{prefix}{today}/"}]}
        return {"Contents": [{"Key": f"{prefix}trace", "LastModified": today}]}

    async def account(user_id):
        return row if user_id == "user_Test" else None

    async def read_keys(keys, *, cutoffs):
        return [{"spans": [{"kind": "tool", "tool": "open_app"}]}] if keys else []

    read = AsyncMock(side_effect=read_keys)
    monkeypatch.setattr(spark_people, "_row", account)
    monkeypatch.setattr(spark_people, "_list", listing)
    monkeypatch.setattr(spark_people, "_read_keys", read)
    monkeypatch.setattr(spark_people, "_tool_cache", {})

    assert (await spark_people.top_tools(include_team))["tools"] == [{"name": "open_app", "count": 1}]
    read.assert_awaited_once_with([f"{person}{today}/trace"], cutoffs={"user_Test": 0})
    assert missing not in listed

    row = revoked
    listed.clear()
    read.reset_mock()
    assert (await spark_people.top_tools(include_team))["tools"] == []
    assert person not in listed
    assert all(not call.args[0] for call in read.await_args_list)


async def test_tool_cache_resamples_after_consent_changes_between_requests(monkeypatch):
    key = "data/traces/user_Test/2026-11-30/trace-key"
    recent = AsyncMock(side_effect=[([key], False, None), ([], False, None)])
    row = {"user_id": "user_Test", "os_analytics_at": 1}
    read = AsyncMock(side_effect=[[{"spans": [{"kind": "tool", "tool": "old_tool"}]}], []])
    monkeypatch.setattr(spark_people, "_row", AsyncMock(return_value=row))
    monkeypatch.setattr(spark_people, "_recent_keys", recent)
    monkeypatch.setattr(spark_people, "_read_keys", read)
    monkeypatch.setattr(spark_people, "_tool_cache", {})

    assert (await spark_people.top_tools(True))["tools"] == [{"name": "old_tool", "count": 1}]
    row["os_analytics_at"] = 3  # opted out, the purge ran, and they opted back in
    assert (await spark_people.top_tools(True))["tools"] == []


@pytest.mark.parametrize("include_team", [False, True])
async def test_trace_reads_and_cached_sample_exclude_pre_consent_and_uncertain_uploads(monkeypatch, include_team):
    user = "user_Test"
    day = "2026-11-30"
    prefix = f"data/traces/{user}/{day}/"
    start = int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp()) * 1000
    row = {"user_id": user, "os_analytics_at": start * 1_000_000}

    def upload(task_id, created, step_at, *, old_clock_marker=False):
        task = {
            "id": task_id,
            "status": "failed",
            "request": task_id,
            "steps": [{"kind": "tool", "tool": task_id, "at": step_at}],
        }
        if created is not None:
            task["createdAt"] = created
        turns, steps = spark_store.log_rows(user, "fixture", {"task": task}, "all", (start + 5000) * 1000, {})
        export = spark_traces.to_otlp(turns, steps)[0]
        if old_clock_marker:
            for resource in export["resourceSpans"]:
                for scope in resource["scopeSpans"]:
                    for span in scope["spans"]:
                        span["attributes"].append({"key": "spark.collection_time_known", "value": {"boolValue": True}})
        return gzip.compress(json.dumps(export).encode())

    objects = {
        prefix + "old": upload("dlg_0000000001", start + 100, start + 200),
        prefix + "disabled": upload("dlg_0000000002", start + 1500, start + 1600),
        prefix + "uncertain": upload("dlg_0000000003", None, start + 3100),
        prefix + "fast-client-clock": upload("dlg_0000000004", start + 3000, start + 3100, old_clock_marker=True),
        prefix + "old-step": upload("dlg_0000000005", start + 3000, start + 100),
        prefix + "legacy": upload("dlg_0000000006", start + 3000, start + 3100),
    }
    files = [{"Key": key, "LastModified": datetime.now(timezone.utc)} for key in objects]
    client = Mock()
    client.list_objects_v2.return_value = {"Contents": files}
    client.get_object.side_effect = lambda **args: {"Body": BytesIO(objects[args["Key"]])}
    monkeypatch.setattr(spark_store, "_client", lambda: client)
    monkeypatch.setattr(spark_people, "_row", AsyncMock(return_value=row))
    monkeypatch.setattr(spark_people, "_recent_keys", AsyncMock(return_value=(list(objects), False, None)))
    monkeypatch.setattr(spark_people, "_tool_cache", {})

    assert len((await spark_people.top_tools(include_team))["tools"]) == len(objects)
    assert len((await spark_people.traces(user, day))["tasks"]) == len(objects)
    row.update(os_analytics_withdrawn_at=(start + 1000) * 1_000_000, os_analytics_at=(start + 2000) * 1_000_000)
    client.get_object.reset_mock()
    assert (await spark_people.top_tools(include_team))["tools"] == []
    assert (await spark_people.top_tools(include_team))["tools"] == []
    client.get_object.assert_not_called()

    consent = await spark_people.trace_consent(user, include_team)
    result = await spark_people.traces(user, day, cutoff_ns=consent.cutoff_ns)
    assert result["tasks"] == []
    result = await spark_people.traces(user, day, "dlg_0000000001", exact_upload=True, cutoff_ns=consent.cutoff_ns)
    assert result["tasks"] == []
    client.get_object.assert_not_called()


async def test_person_events_use_the_environment_and_bind_the_cursor(monkeypatch):
    hogql = AsyncMock(
        return_value=[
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
    )
    monkeypatch.setattr(spark_people.posthog_admin, "hogql", hogql)
    monkeypatch.setattr(spark_people.settings, "ENVIRONMENT", "prod")

    install = "00000000-0000-0000-0000-000000000001"
    assert await spark_people._events("user_Test", "456:e2", [install]) == (
        [
            (123, "e1", "task_failed", "mac · 2.0 · brain_timeout", "dlg_0123456789"),
            (124, "e2", "task_completed", "10–29 s", None),
            (125, "e3", "voice_session_ended", "20 s metered · Estimated cost US$0.01", None),
        ],
        None,
    )
    (sql,) = hogql.call_args.args
    assert "properties.environment = 'prod'" in sql
    assert "properties.product = 'spark'" in sql
    assert "user_Test" not in sql
    assert install not in sql
    assert hogql.call_args.kwargs["values"] == {"user_id": "user_Test", "at": 456, "tie": "e2", "install_ids": install}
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
        spark_people,
        "_read_object",
        lambda key, cutoff_ns: [trace if key == match_key else {**trace, "task_id": "dlg_other"}],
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

    def read(key, cutoff_ns):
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


async def test_trace_survives_a_file_deleted_after_listing(monkeypatch):
    day = "2026-11-30"
    prefix = f"data/traces/user_Test/{day}/"
    client = Mock()
    client.list_objects_v2.return_value = {
        "Contents": [{"Key": prefix + name} for name in ("deleted.jsonl.gz", "kept.jsonl.gz")]
    }

    def get_object(**kwargs):
        if kwargs["Key"].endswith("deleted.jsonl.gz"):
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": BytesIO(b"trace")}

    client.get_object.side_effect = get_object
    monkeypatch.setattr(spark_people.spark_store, "_client", lambda: client)
    monkeypatch.setattr(spark_people, "parse_object", lambda raw, obj: [{"task_id": "task_kept", "spans": []}])

    result = await spark_people.traces("user_Test", day, "task_kept", exact_upload=True)
    assert {task["task_id"]: task.get("error") for task in result["tasks"]} == {
        "task_kept": None,
        "deleted": "missing",
    }
    assert result["partial"] is True


@pytest.mark.parametrize("code", ["AccessDenied", "NoSuchBucket", "ServiceUnavailable"])
async def test_s3_store_errors_are_not_partial_trace_reads(monkeypatch, code):
    client = Mock()
    client.get_object.side_effect = ClientError({"Error": {"Code": code}}, "GetObject")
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
        if path == f"{outside}{today}/":
            return {"Contents": [{"Key": key, "LastModified": today}]}
        assert path in (outside, f"{prefix}user_Stale/")
        assert opts == {"Delimiter": "/", "StartAfter": f"{path}2026-11-25"}
        return {"CommonPrefixes": [{"Prefix": f"{outside}{today}/"}]} if path == outside else {}

    monkeypatch.setattr(spark_people, "_list", listing)

    async def row(user_id):
        return {"email": "example@thelightbulb.company" if user_id == "user_TeamEmail" else ""}

    monkeypatch.setattr(spark_people, "_row", row)
    assert await spark_people._recent_keys(today, False, None) == ([key], False, None)


async def test_busy_older_upload_day_cannot_hide_newer_files(monkeypatch):
    today = date(2026, 12, 1)
    root = "data/traces/"
    person = f"{root}user_Test/"
    older, newer = f"{person}2026-11-25/", f"{person}{today}/"
    old_files = [{"Key": f"{older}{n:03}", "LastModified": today} for n in range(200)]
    newest = {"Key": f"{newer}one", "LastModified": date(2026, 11, 30)}

    def list_objects(prefix, limit, **options):
        if prefix == root:
            return {"CommonPrefixes": [{"Prefix": person}]}
        if prefix == person and options.get("Delimiter"):
            return {"CommonPrefixes": [{"Prefix": older}, {"Prefix": newer}]}
        if prefix == person:
            return {"Contents": old_files, "IsTruncated": True}
        return {"Contents": ([newest] if prefix == newer else old_files)[:limit], "IsTruncated": prefix == older}

    listing = Mock(side_effect=list_objects)
    monkeypatch.setattr(spark_people, "_list", listing)

    monkeypatch.setattr(spark_people, "_row", AsyncMock(return_value={"user_id": "user_Test"}))
    keys, partial, resume = await spark_people._recent_keys(today, True, None)
    assert keys[0] == newest["Key"]
    assert len(keys) == 200
    assert partial is True
    assert resume is None
    assert [call.args[0] for call in listing.call_args_list] == [root, person, newer, older]


@pytest.mark.parametrize("unavailable", ["stripe", "events", "ownership"])
async def test_partial_timeline_resumes_the_same_cursor_after_recovery(monkeypatch, unavailable):
    at = int(datetime.now(timezone.utc).timestamp())
    uid = "user_Test"
    monkeypatch.setattr(spark_people, "_row", AsyncMock(return_value={"user_id": uid, "os_created_at": at - 500}))
    events = [((at - n) * spark_people.MICROS, f"e{n}", "task_started", "", None) for n in range(51)]
    stripe = spark_people.spark_money.StripeFacts([], [{"user_id": uid, "paid_at": at, "amount_usd": 5}], [])
    monkeypatch.setattr(spark_people.spark_accounts, "account_rows", AsyncMock(return_value=[]))
    install_read = AsyncMock(side_effect=[([], "timeout") if unavailable == "ownership" else ([], None), ([], None)])
    monkeypatch.setattr(spark_people, "_timeline_installs", install_read)
    event_read = AsyncMock(side_effect=[([], "timeout") if unavailable == "events" else (events, None), (events, None)])
    stripe_read = AsyncMock(side_effect=[None if unavailable == "stripe" else stripe, stripe])
    monkeypatch.setattr(spark_people, "_events", event_read)
    monkeypatch.setattr(spark_people.spark_money, "stripe_facts", stripe_read)

    before = f"{(at + 1) * spark_people.MICROS}:e1"
    partial = await spark_people.person(uid, before)
    assert partial["next_before"] is None
    assert (partial["events_error"] is not None) == (unavailable != "stripe")
    if unavailable == "ownership":
        assert any(event["kind"] == "task_started" for event in partial["timeline"])
        assert event_read.await_args.args[2] == []
    recovered = await spark_people.person(uid, before)
    assert recovered["next_before"]
    assert recovered["timeline"][0]["label"] == "Payment received"
    assert [call.args[1] for call in event_read.await_args_list] == [before, before]


async def test_person_recovers_exclusive_alias_activity_and_rejects_dynamo_conflicts(monkeypatch):
    uid = "user_Test"
    alias, shared, other, claimed, refused, merged = [f"00000000-0000-4000-a000-00000000000{n}" for n in range(6)]
    row = {"user_id": uid, "os_created_at": 1, "os_install_ids": {shared}}
    monkeypatch.setattr(spark_people, "_row", AsyncMock(return_value=row))
    monkeypatch.setattr(
        spark_people.spark_accounts,
        "account_rows",
        AsyncMock(return_value=[row, {"user_id": "user_Other", "os_install_ids": {shared, other}}]),
    )
    monkeypatch.setattr(
        spark_people.spark_money,
        "stripe_facts",
        AsyncMock(return_value=spark_people.spark_money.StripeFacts([], [], [])),
    )

    async def hogql(sql, *, values):
        if "with other_people" in sql:
            # Execute the ownership predicate with synthetic rows. Translate the
            # HogQL property access and bound string to SQLite equivalents.
            with sqlite3.connect(":memory:") as db:
                db.create_function("startsWith", 2, str.startswith)
                db.create_function("match", 2, lambda value, pattern: bool(re.fullmatch(pattern, value)))
                db.create_function("toString", 1, lambda value: value or "")
                db.create_function("if", 3, lambda test, yes, no: yes if test else no)
                db.execute("create table person_distinct_ids (person_id text, distinct_id text)")
                db.executemany(
                    "insert into person_distinct_ids values (?, ?)",
                    [("mine", identity) for identity in (uid, alias, shared, other, claimed, refused, merged)]
                    + [("different", "user_Merged"), ("different", merged)],
                )
                db.execute("create table events (event text, distinct_id text, properties text)")
                db.executemany(
                    "insert into events values (?, ?, ?)",
                    [
                        ("app_opened", "user_OverCap", json.dumps({"product": "spark", "install_id": claimed})),
                        ("$create_alias", "user_Refused", json.dumps({"alias": refused})),
                    ],
                )
                user, known = values["user_id"], values["install_ids"]
                query = sql.replace(
                    "arrayJoin(splitByChar(',', {install_ids})) as install_id",
                    "value as install_id from json_each(:known)",
                ).replace("{user_id}", ":user")
                query = re.sub(r"properties\.([a-z_]+)", r"json_extract(properties, '$.\1')", query)
                results = db.execute(query, {"user": user, "known": json.dumps(known.split(","))}).fetchall()
        else:
            assert values["install_ids"] == alias
            assert "event in ('app_first_launch', 'app_opened')" in sql
            results = [
                [at, f"e{at}", kind, *([None] * 10)]
                for at, kind in [(3_000_000, "app_opened"), (2_000_000, "app_first_launch")]
            ]
        return [list(row) for row in results]

    monkeypatch.setattr(spark_people.posthog_admin, "hogql", hogql)
    result = await spark_people.person(uid, None)
    assert [event["kind"] for event in result["timeline"]] == ["app_opened", "app_first_launch", "account"]
    assert result["events_error"] is None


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
    install_read = AsyncMock(return_value=([mine], None))
    monkeypatch.setattr(spark_people, "_timeline_installs", install_read)
    event_read = AsyncMock(return_value=([], None))
    monkeypatch.setattr(spark_people, "_events", event_read)
    subs = [
        {"user_id": uid, "started": at - 100, "canceled_at": at - 50, "status": "canceled"},
        {"user_id": uid, "started": at - 20, "canceled_at": None, "status": "active"},
    ]
    stripe = spark_people.spark_money.StripeFacts(subs, [{"user_id": uid, "paid_at": 1, "amount_usd": 5}], [])
    monkeypatch.setattr(spark_people.spark_money, "stripe_facts", AsyncMock(return_value=stripe))

    result = await spark_people.person(uid, None)
    install_read.assert_awaited_once_with(uid, [mine])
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
    result = [
        [10**100, "e1", "task_failed", None, None, None, None, None, None, None, None, None, None],
    ]
    monkeypatch.setattr(spark_people.posthog_admin, "hogql", AsyncMock(return_value=result))
    assert await spark_people._events("user_Test", "456:e2", []) == ([], "invalid_response")


@pytest.mark.parametrize("which", ["installs", "events"])
async def test_people_timeline_reports_redacted_source_failures(monkeypatch, which):
    request = httpx.Request("POST", "https://us.posthog.com/api/projects/12345/query/")
    error = httpx.HTTPStatusError(
        "private upstream message", request=request, response=httpx.Response(429, request=request)
    )
    monkeypatch.setattr(
        spark_people.posthog_admin, "hogql", AsyncMock(side_effect=[error, httpx.ReadTimeout("private timeout")])
    )
    read = spark_people._timeline_installs if which == "installs" else spark_people._events
    args = ("user_Test", []) if which == "installs" else ("user_Test", None, [])
    assert await read(*args) == ([], "http_429")
    assert await read(*args) == ([], "timeout")


async def test_people_timeline_rejects_invalid_identifiers_before_query(monkeypatch):
    hogql = AsyncMock()
    monkeypatch.setattr(spark_people.posthog_admin, "hogql", hogql)
    with pytest.raises(ValueError, match="invalid timeline lookup"):
        await spark_people._timeline_installs("user_Test", ["malformed"])
    with pytest.raises(ValueError, match="invalid timeline lookup"):
        await spark_people._events("user_Test", "456:malformed'any", [])
    hogql.assert_not_awaited()
