"""Spark admin metrics: derive() over canned HogQL rows, compute() with posthog_admin.endpoint mocked."""

import asyncio
import io
import json
import os
import re
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from threading import current_thread

import pytest

os.environ.setdefault("CLERK_ISSUER", "https://test.clerk.accounts.dev")

from core.observability import spark_store  # noqa: E402
from core.services.ops import spark_checks, spark_metrics as sm  # noqa: E402

NOW = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)  # Tuesday; current week = 2026-11-23 (partial)
REAL_ACCOUNT_ROWS = sm.spark_accounts.account_rows


def _ok(results):
    return {
        "columns": [],
        "results": results,
        "stubbed": False,
        "error": None,
        "as_of": datetime.now(timezone.utc).isoformat(),
    }


@pytest.fixture(autouse=True)
def _no_cache(monkeypatch):
    sm._cache.clear()
    sm._posthog_cache.clear()
    monkeypatch.setattr(sm, "_account_cache", None)
    monkeypatch.setattr(sm.spark_accounts, "account_rows", AsyncMock(return_value=[]))
    s3 = Mock()
    s3.get_paginator.return_value.paginate.return_value = []
    monkeypatch.setattr(spark_store, "_client", lambda: s3)
    yield
    sm._cache.clear()
    sm._posthog_cache.clear()


def install(
    launch,
    *,
    platform="mac",
    channel="unknown",
    signin=0,
    brain=0,
    perm=0,
    onb=0,
    tasks=0,
    act24=0,
    d7=0,
    w4=0,
    sub=0,
    last="",
    perm_step=0,
):
    """One `installs` row (column order documented in build_queries)."""
    return [
        launch.isoformat(),
        platform,
        "1.0",
        "chatgpt",
        channel,
        "",
        signin,
        brain,
        perm,
        onb,
        tasks,
        act24,
        d7,
        w4,
        sub,
        last,
        perm_step,
    ]


def _rows(**over):
    names = "doers_weekly doers_7d installs problems voice_monthly subs signals invites"
    return {**{k: [] for k in names.split()}, **over}


def test_internal_filter_excludes_by_person_and_drops_unsafe_ids():
    with (
        patch.object(sm.settings, "SPARK_INTERNAL_USER_IDS", "user_a, x') or 1=1 --"),
        patch.object(sm.settings, "PLATFORM_ADMIN_USER_IDS", "user_admin"),
    ):
        f = sm._internal_filter()
    assert "person_id not in (select person_id from person_distinct_ids" in f
    assert "'user_a'" in f and "'user_admin'" in f and "1=1" not in f


def test_internal_filter_excludes_company_domain_insensitively_without_configured_ids(monkeypatch):
    monkeypatch.setattr(sm.settings, "SPARK_INTERNAL_USER_IDS", "")
    monkeypatch.setattr(sm.settings, "PLATFORM_ADMIN_USER_IDS", "")
    assert (
        "person_id not in (select id from persons "
        "where endsWith(lower(toString(properties.email)), '@thelightbulb.company'))"
    ) in sm._internal_filter()


def test_build_queries_team_skips_internal_filter(monkeypatch):
    monkeypatch.setattr(sm.settings, "ENVIRONMENT", "prod")
    excluded = sm._internal_filter()
    default = sm.build_queries()
    including_team = sm.build_queries(include_team=True)
    assert default.keys() == including_team.keys()
    for name, query in default.items():
        assert excluded in query, name
        assert excluded not in including_team[name], name
        assert "properties.environment = 'prod'" in including_team[name], name


def test_historical_test_account_hashes_filter_every_prod_query_and_invite_referrers(monkeypatch):
    monkeypatch.setattr(sm.settings, "ENVIRONMENT", "prod")
    monkeypatch.setattr(sm.settings, "SPARK_INTERNAL_USER_IDS", "")
    monkeypatch.setattr(sm.settings, "PLATFORM_ADMIN_USER_IDS", "")
    hashes = sm.spark_accounts.historical_test_id_hashes()
    assert len(hashes) == 2
    assert all(re.fullmatch(r"[0-9a-f]{64}", digest) for digest in hashes)
    hash_values = ", ".join(repr(digest) for digest in sorted(hashes))
    direct = f"SHA256(distinct_id) not in ({hash_values})"
    aliases = (
        f"person_id not in (select person_id from person_distinct_ids where SHA256(distinct_id) in ({hash_values}))"
    )
    queries = sm.build_queries()
    for name, query in queries.items():
        assert direct in query, name
        assert aliases in query, name
    referrer_lookup = queries["invites"].split(
        "left join (select person_id, distinct_id from person_distinct_ids where "
    )[1]
    referrer_lookup = referrer_lookup.split(") as d on d.distinct_id = f.ref")[0]
    assert direct in referrer_lookup and aliases in referrer_lookup

    assert all("SHA256(distinct_id)" not in query for query in sm.build_queries(include_team=True).values())
    monkeypatch.setattr(sm.settings, "ENVIRONMENT", "dev")
    assert all("SHA256(distinct_id)" not in query for query in sm.build_queries().values())


def test_historical_test_account_rows_excluded_without_passing_raw_user_ids_to_posthog(monkeypatch):
    user_id = "user_synthetic_historical_test"
    digest = sha256(user_id.encode()).hexdigest()
    install_id = "ba81e000-370c-412c-8442-aaaabbbbcccc"
    row = {"user_id": user_id, "os_created_at": 1000, "os_install_ids": {install_id}}
    monkeypatch.setattr(sm.spark_accounts, "_HISTORICAL_TEST_ID_HASHES", frozenset({digest}))
    monkeypatch.setattr(sm.settings, "SPARK_INTERNAL_USER_IDS", "")
    monkeypatch.setattr(sm.settings, "PLATFORM_ADMIN_USER_IDS", "")
    monkeypatch.setattr(sm.settings, "ENVIRONMENT", "prod")

    assert sm.spark_accounts.accounts_from_rows([row], 1001) == []
    assert len(sm.spark_accounts.accounts_from_rows([row], 1001, include_team=True)) == 1
    assert sm.spark_accounts.excluded_distinct_ids([row]) == {install_id}

    monkeypatch.setattr(sm.settings, "ENVIRONMENT", "dev")
    assert len(sm.spark_accounts.accounts_from_rows([row], 1001)) == 1
    assert sm.spark_accounts.excluded_distinct_ids([row]) == set()


@pytest.mark.asyncio
async def test_compute_team_uses_separate_endpoints_and_cache(monkeypatch):
    monkeypatch.setattr(sm.settings, "ENVIRONMENT", "prod")

    with patch("core.services.posthog_admin.endpoint", AsyncMock(return_value=_ok([]))) as endpoint:
        team, _, _ = await sm.compute(include_team=True)
        assert "downloads" not in team
        assert {c.args[0] for c in endpoint.await_args_list} == {f"spark_prod_{n}_team" for n in sm.build_queries()}

        endpoint.reset_mock()
        default, _, _ = await sm.compute()
        assert "downloads" not in default
        assert {c.args[0] for c in endpoint.await_args_list} == {f"spark_prod_{n}" for n in sm.build_queries()}

        endpoint.reset_mock()
        assert (await sm.compute(include_team=True))[0] == team
        assert (await sm.compute())[0] == default
        endpoint.assert_not_awaited()


@pytest.mark.parametrize("stripe_lag", [False, True])
async def test_growth_keeps_authoritative_stages_when_other_sources_are_capped_or_out_of_window(
    monkeypatch, stripe_lag
):
    iid = "ba81e000-370c-412c-8442-aaaabbbbcccc"
    launch = NOW - timedelta(days=3)
    trial = NOW - timedelta(days=2)
    paid = NOW - timedelta(days=1)
    monkeypatch.setattr(
        sm.spark_accounts,
        "account_rows",
        AsyncMock(
            return_value=[{"user_id": "user_a", "os_install_ids": {iid}, "os_trial_started_at": int(trial.timestamp())}]
        ),
    )
    money = sm.spark_money
    monkeypatch.setattr(
        money,
        "stripe_facts",
        AsyncMock(
            return_value=money.StripeFacts(
                [],
                [],
                [],
                ({"user_id": "user_a", "paid_at": int(paid.timestamp())},),
                as_of=NOW - timedelta(minutes=1) if stripe_lag else NOW,
            )
        ),
    )
    monkeypatch.setitem(sm.spark_growth.ROW_CAP, "growth_voice", 1)

    async def fake(stem, sql, **kwargs):
        if stem.endswith("_growth_installs"):
            return {**_ok([[iid, launch.isoformat(), None, None, None, "anonymous"]]), "as_of": NOW.isoformat()}
        if stem.endswith("_growth_web"):
            return {**_ok([]), "as_of": (NOW + timedelta(days=2)).isoformat()}
        if stem.endswith("_growth_voice"):
            return {**_ok([["user_a", paid.isoformat()]]), "as_of": NOW.isoformat()}
        if stem.endswith("_growth_channels"):
            return {**_ok([]), "as_of": "invalid"}
        return _ok([])

    with patch("core.services.posthog_admin.endpoint", AsyncMock(side_effect=fake)):
        data, state, errors = await sm._refresh_payload(False, 90, NOW, sm.time.monotonic() + sm.BUDGET_S)

    assert state == "partial"
    assert [step["n"] for step in data["growth"]["steps"]] == [None, None, 1, 1, 0, None, 1, None if stripe_lag else 1]
    assert data["growth"]["through"] == NOW.isoformat()
    assert {"domain": "posthog:growth_channels", "reason": "computation timestamp unavailable"} in errors
    if stripe_lag:
        assert {"domain": "stripe:growth_paid", "reason": "window coverage unavailable"} in errors
    assert {"domain": "posthog:growth_voice", "reason": "growth row limit reached"} in errors
    assert {"domain": "posthog:growth_web", "reason": "window coverage unavailable"} in errors


def test_installs_are_released_first_launches_and_legacy_usage_needs_an_account():
    f = sm._account_filter()
    qs = sm.build_queries()
    first = (
        qs["installs"].split("from events where event = 'app_first_launch'")[1].split("group by person_id having")[0]
    )
    assert sm._release_install() in first and f not in first  # every released first launch, signed in or not
    assert "if(" + f + ", 1, 0) as has_account" in qs["installs"]  # "signed in" = the person owns an account
    assert "countIf(e.event = 'signin_completed'" not in qs["installs"]
    for name, q in qs.items():
        if name not in ("installs", "conversations", "voice_cost", *sm.spark_growth.ROW_CAP):
            assert f in q, name  # usage: signed-in people only
    assert "startsWith(distinct_id, 'user_')" in qs["voice_cost"]
    assert "downloads" not in qs


def test_queries_define_human_task_and_bound_scans():
    qs = sm.build_queries()
    assert len(qs) <= 20  # legacy queries plus conversations, voice cost, Quality and Growth
    for name in ("doers_weekly", "doers_7d", "quality"):
        assert "!= 'automation'" in qs[name], name
    assert ">= 2" in qs["doers_weekly"] and "uniq(toDate(toTimeZone(timestamp, 'UTC')))" in qs["doers_weekly"]
    assert "toStartOfWeek(toTimeZone(timestamp, 'UTC'), 1)" in qs["doers_weekly"]
    assert "e.timestamp <= l.launch + interval 24 hour" in qs["installs"]  # any task in [launch, +24h]
    for name, q in qs.items():
        if name == "voice_cost":
            assert "interval 179 day" in q and "toTimeZone(timestamp, 'UTC')" in q
        else:
            assert "timestamp >= now() - interval" in q, name
        assert "health" not in q
    assert not ({"seen_events", "success_weekly", "success_version"} & qs.keys())


def test_automation_makes_no_doer_but_derive_counts_what_sql_returns():
    # The SQL excludes automation (asserted above); derive reports the counts it is given, weekly + rolling.
    d = sm.derive(_rows(doers_weekly=[["2026-11-16", 4]], doers_7d=[["last7", 3], ["prev7", 2]]), NOW)
    assert d["wad"]["last7"] == 3 and d["wad"]["prev7"] == 2
    assert [w["doers"] for w in d["wad"]["weekly"]][-2:] == [4, 0]


def test_current_week_is_partial_on_a_tuesday():
    d = sm.derive(_rows(), NOW)
    weeks = d["wad"]["weekly"]
    assert weeks[-1] == {"week": "2026-11-23", "partial": True, "doers": 0}
    assert not any(w["partial"] for w in weeks[:-1])


def test_returning_user_with_old_task_and_task_after_launch_is_activated():
    # act24 counts ANY human task in [launch, launch+24h], not the person's first-ever task.
    launch = NOW - timedelta(days=3)
    d = sm.derive(_rows(installs=[install(launch, tasks=2, act24=1)]), NOW)
    assert d["cohorts"][0]["activated_24h"] == {"k": 1, "n": 1}


def test_unsettled_install_is_not_in_the_activation_denominator():
    d = sm.derive(_rows(installs=[install(NOW - timedelta(hours=2))]), NOW)
    c = d["cohorts"][0]
    assert c["installs"] == 1 and c["activated_24h"] == {"k": 0, "n": 0}


def test_w4_denominator_is_activated_installs_only():
    launch = datetime(2026, 10, 12, 9, tzinfo=timezone.utc)  # cohort 2026-10-12: mature (+36d = 11-17)
    rows = [install(launch, tasks=3, act24=1, w4=2), install(launch, tasks=1, act24=0, w4=1)]
    d = sm.derive(_rows(installs=rows), NOW)
    assert d["cohorts"][0]["w4"] == {"k": 1, "n": 1}


def test_w4_maturity_boundary():
    launch = datetime(2026, 10, 19, 9, tzinfo=timezone.utc)  # week start + 36d = 2026-11-24 00:00
    rows = _rows(installs=[install(launch, act24=1)])
    assert sm.derive(rows, datetime(2026, 11, 23, 23, 59, tzinfo=timezone.utc))["cohorts"][0]["w4"] is None
    assert sm.derive(rows, datetime(2026, 11, 24, 0, 0, tzinfo=timezone.utc))["cohorts"][0]["w4"] == {"k": 0, "n": 1}


def test_d7_only_counts_installs_a_week_old():
    old, young = NOW - timedelta(days=10), NOW - timedelta(days=2)
    d = sm.derive(_rows(installs=[install(old, d7=2, act24=1), install(young, d7=2, act24=1)]), NOW)
    assert sum(c["activated_d7"]["n"] for c in d["cohorts"]) == 1
    assert sum(c["activated_d7"]["k"] for c in d["cohorts"]) == 1


def test_install_people_and_furthest_step():
    launch = NOW - timedelta(days=9)
    row = install(
        launch, signin=1, brain=1, perm=1, onb=1, tasks=4, act24=1, d7=3, channel="referral", last="2026-11-20"
    )
    d = sm.derive(_rows(installs=[row, install(NOW - timedelta(days=1))]), NOW)
    p = d["people"][0]
    assert p["furthest"] == "activated d7" and p["last_task"] == "2026-11-20" and p["channel"] == "referral"
    assert d["people"][1]["furthest"] == "first launch" and d["people"][1]["last_task"] is None


def test_brain_unavailable_headline_counts_distinct_install_reports():
    data = sm.derive(_rows(problems=[[2]]), NOW)
    assert data["brain_unavailable_installs_24h"] == 2


@pytest.mark.asyncio
async def test_compute_stubbed_when_posthog_unconfigured():
    stub = {"columns": [], "results": [], "stubbed": True, "error": None}
    with patch("core.services.posthog_admin.endpoint", AsyncMock(return_value=stub)):
        data, state, errors = await sm.compute()
    assert data is None and state == "unavailable" and errors[0]["reason"] == "not configured"


@pytest.mark.asyncio
async def test_compute_ok_is_cached():
    mock = AsyncMock(return_value=_ok([]))
    with patch("core.services.posthog_admin.endpoint", mock):
        data, state, _ = await sm.compute()
        calls = mock.await_count
        await sm.compute()
    assert state == "ok" and data["wad"]["last7"] == 0 and mock.await_count == calls


@pytest.mark.asyncio
async def test_failed_query_degrades_only_its_sections_and_is_cached_briefly():
    async def fake(stem, q, **_):
        return (
            {"columns": [], "results": [], "stubbed": False, "error": "timeout"}
            if stem.endswith("_invites")
            else _ok([])
        )

    mock = AsyncMock(side_effect=fake)
    with patch("core.services.posthog_admin.endpoint", mock):
        data, state, errors = await sm.compute()
        calls = mock.await_count
        await sm.compute()
    assert state == "partial" and errors == [{"domain": "posthog:invites", "reason": "timeout"}]
    assert data["unavailable"] == ["invites"] and data["wad"]["last7"] == 0  # other sections still there
    assert mock.await_count == calls  # failure served from the 60s cache
    assert sm._cache[(False, 7)][0] - __import__("time").monotonic() <= sm.FAIL_TTL_S


@pytest.mark.asyncio
async def test_compute_runs_three_queries_at_a_time():
    """PostHog runs 3 API queries at once per project and queues the rest: sent all together, the queued ones spent
    their whole client timeout waiting in line and their sections showed "couldn't load" (seen in prod 2026-11-26)."""
    running = peak = 0

    async def fake(stem, q, **_):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return _ok([])

    with patch("core.services.posthog_admin.endpoint", AsyncMock(side_effect=fake)) as mock:
        _, state, _ = await sm.compute()
    assert state == "ok" and peak == sm.PARALLEL == 3 and mock.await_count == len(sm.QUERY_KEYS)


@pytest.mark.asyncio
async def test_a_query_that_cannot_start_inside_the_budget_is_a_timeout_and_is_not_sent(monkeypatch):
    monkeypatch.setattr(sm, "BUDGET_S", 0.0)
    with patch("core.services.posthog_admin.endpoint", AsyncMock(return_value=_ok([]))) as mock:
        data, state, errors = await sm.compute(include_team=True)
    assert mock.await_count == 0 and state == "partial"
    assert {e["reason"] for e in errors} == {"timeout"} and len(errors) == len(sm.QUERY_KEYS) + 1
    assert set(data["unavailable"]) == {k for keys in sm.QUERY_KEYS.values() for k in keys}


@pytest.mark.asyncio
async def test_a_query_still_running_at_the_budget_is_cut_off_as_a_timeout(monkeypatch):
    """The API gateway gives up at 30 seconds and the page then gets nothing: the load must end inside the budget."""
    monkeypatch.setattr(sm, "BUDGET_S", 0.05)

    async def fake(stem, q, **_):
        await asyncio.sleep(5)
        return _ok([])

    started = asyncio.get_running_loop().time()
    with patch("core.services.posthog_admin.endpoint", AsyncMock(side_effect=fake)):
        _, state, errors = await sm.compute()
    assert asyncio.get_running_loop().time() - started < 1
    assert state == "partial" and {e["reason"] for e in errors} == {"timeout"} and len(errors) == len(sm.QUERY_KEYS)


def test_the_budget_leaves_room_under_the_api_gateway_timeout():
    assert sm.BUDGET_S <= 25  # apps/infra/lib/stacks/api-stack.ts: timeoutInMillis 30000


@pytest.mark.asyncio
async def test_each_query_gets_the_time_left_in_the_budget_never_more_than_its_own_timeout(monkeypatch):
    monkeypatch.setattr(sm, "BUDGET_S", 4.0)
    with patch("core.services.posthog_admin.endpoint", AsyncMock(return_value=_ok([]))) as mock:
        await sm.compute()
    assert all(0 < c.kwargs["timeout_s"] <= 4.0 for c in mock.await_args_list)
    monkeypatch.setattr(sm, "BUDGET_S", 600.0)
    sm._cache.clear()
    sm._posthog_cache.clear()
    with patch("core.services.posthog_admin.endpoint", AsyncMock(return_value=_ok([]))) as mock:
        await sm.compute()
    assert {c.kwargs["timeout_s"] for c in mock.await_args_list} == {sm.QUERY_TIMEOUT_S}


@pytest.mark.asyncio
async def test_each_query_is_a_saved_endpoint_named_for_this_environment(monkeypatch):
    monkeypatch.setattr("core.config.settings.ENVIRONMENT", "prod")
    with patch("core.services.posthog_admin.endpoint", AsyncMock(return_value=_ok([]))) as mock:
        await sm.compute()
    queries = sm.build_queries()
    assert {c.args for c in mock.await_args_list} == {(f"spark_prod_{n}", q) for n, q in queries.items()}


@pytest.mark.asyncio
async def test_generated_at_is_the_oldest_time_posthog_computed_a_query():
    times = iter(["2026-11-26T16:15:03+00:00", "2026-11-26T16:00:20Z"])

    async def fake(stem, q, **_):
        return {**_ok([]), "as_of": next(times, "2026-11-26T16:30:00+00:00")}

    with patch("core.services.posthog_admin.endpoint", AsyncMock(side_effect=fake)):
        data, _, _ = await sm.compute()
    assert data["generated_at"] == "2026-11-26T16:00:20+00:00"


def test_every_query_has_section_keys():
    assert set(sm.QUERY_KEYS) == set(sm.build_queries())


def test_truncated_flag_at_row_cap_and_installs_query_shape():
    rows = [install(NOW - timedelta(days=1))] * sm.INSTALL_CAP
    assert sm.derive(_rows(installs=rows), NOW)["truncated"] is True
    q = sm.build_queries()["installs"]
    assert "having launch >= now() - interval 84 day" in q and "from persons" in q and "person.properties" not in q


# ---- money and query definitions -------------------------------------------------------------


def test_new_query_definitions():
    qs = sm.build_queries()
    assert (
        "event = 'voice_session_ended'" in qs["voice_monthly"] and "toInt(v.properties.seconds)" in qs["voice_monthly"]
    )
    assert "interval 6 month" in qs["voice_monthly"] and "toStartOfMonth(toTimeZone(" in qs["voice_monthly"]
    for e in ("account_created", "subscription_started", "subscription_updated", "subscription_cancelled"):
        assert f"'{e}'" in qs["subs"]
    assert "order by timestamp" in qs["subs"] and "interval 12 month" in qs["subs"]
    assert "'onboarding_step'" in qs["installs"] and "!= 'automation'" in qs["installs"]
    for q in qs.values():  # every query is team-filtered
        assert "person_id not in" in q or "1 = 1" in q


def sub(person, event, month="2026-11-01", to="", reason="", feedback=""):
    return [person, event, month, to, reason, feedback]


def test_money_mrr_paying_and_unknown_rule():
    subs = [
        sub("a", "subscription_started"),
        sub("a", "subscription_updated", to="trialing"),
        sub("a", "subscription_updated", to="active"),
        sub("b", "subscription_updated", to="active"),
        sub("c", "subscription_updated", to="trialing"),
        sub("c", "subscription_updated", to="canceled"),
        sub("d", "subscription_started"),  # old data: no update -> unknown, not paying
    ]
    with patch.object(sm.settings, "SPARK_PRICE_USD", 20):
        m = sm.derive(_rows(subs=subs), NOW)["money"]["subs"]
    assert m["paying"] == 2 and m["mrr_usd"] == 40 and m["unknown"] == 1


def test_money_no_data_when_events_never_seen():
    m = sm.derive(_rows(subs=[sub("d", "subscription_started")]), NOW)["money"]
    assert m["subs"] is None and m["voice"] is None  # paying cannot be told without any update


def test_trial_to_paid_and_cancellations_by_month():
    subs = [
        sub("a", "account_created", "2026-10-01"),
        sub("a", "subscription_updated", "2026-10-01", "active"),
        sub("b", "account_created", "2026-10-01"),
        sub("c", "account_created", "2026-09-01"),
        sub("a", "subscription_cancelled", "2026-11-01", reason="cancellation_requested", feedback="too_expensive"),
        sub("e", "subscription_cancelled", "2026-11-01", reason="payment_failed"),
    ]
    m = sm.derive(_rows(subs=subs), NOW)["money"]["subs"]
    assert m["trial_to_paid"] == [
        {"month": "2026-10", "k": 1, "n": 2, "partial": True}
    ]  # first update month  # Sept predates the first update
    c = m["cancellations"][0]
    assert c["month"] == "2026-11" and c["count"] == 2
    assert {"key": "payment_failed", "count": 1} in c["reasons"] and {"key": "too_expensive", "count": 1} in c[
        "feedback"
    ]
    assert {"key": "none", "count": 1} in c["feedback"]


def test_trial_to_paid_partial_flags_first_update_and_current_month():
    subs = [
        sub("a", "account_created", "2026-09-01"),
        sub("a", "subscription_updated", "2026-09-01", "active"),
        sub("b", "account_created", "2026-10-01"),
        sub("c", "account_created", "2026-11-01"),
    ]
    rows = sm.derive(_rows(subs=subs), NOW)["money"]["subs"]["trial_to_paid"]
    assert [(r["month"], r["partial"]) for r in rows] == [("2026-09", True), ("2026-10", False), ("2026-11", True)]


def test_server_event_queries_read_spark_product_only():
    qs = sm.build_queries()
    for name in ("subs", "voice_monthly"):
        assert (
            "toString(properties.product) = 'spark'" in qs[name]
            and "coalesce(nullIf(toString(properties.product)" not in qs[name]
        )


def test_voice_months_percentiles_cost_and_top_margin():
    voice = [
        ["2026-11-01", "a", 6000, 5, "a@x.co"],  # 100 min, paying
        ["2026-11-01", "b", 600, 1, ""],  # 10 min, no status
        ["2026-10-01", "a", 60, 1, "a@x.co"],
    ]
    subs = [sub("a", "subscription_updated", to="active")]
    with patch.object(sm.settings, "SPARK_PRICE_USD", 20):
        money = sm.derive(_rows(voice_monthly=voice, subs=subs), NOW)["money"]
    nov = money["voice"]["months"][1]
    assert nov == {"month": "2026-11", "minutes": 110.0, "users": 2, "p50": 55.0, "p90": 100.0, "cost_usd": 5.5}
    assert money["voice"]["top"][0] == {
        "email": "a@x.co",
        "status": "active",
        "minutes": 100.0,
        "cost_usd": 5.0,
        "margin_usd": 15.0,
    }
    assert money["voice"]["top"][1]["status"] == "none" and money["voice"]["top"][1]["margin_usd"] == -0.5


def test_windows_install_reaches_permission_step_via_brain_or_step_event():
    old = NOW - timedelta(days=3)
    rows = [
        install(old, platform="windows", signin=1, brain=1),
        install(old, platform="windows", signin=1),
        install(old, platform="mac", brain=1),
        install(old, platform="mac", perm_step=1),
    ]
    people = sm.derive(_rows(installs=rows), NOW)["people"]
    assert [row["furthest"] for row in people] == ["permission", "signin", "brain", "permission"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["voice_monthly", "subs", "signals"])
async def test_a_failed_new_query_marks_its_section_unavailable(failing):
    names = list(sm.build_queries())

    async def fake(stem, q, **_):
        bad = sm.build_queries()[failing]
        return {**_ok([]), "error": "boom" if q == bad else None}

    with patch("core.services.posthog_admin.endpoint", AsyncMock(side_effect=fake)):
        data, state, errors = await sm.compute()
    assert state == "partial" and errors[0]["domain"] == f"posthog:{failing}" and failing in names
    assert data["unavailable"] == list(sm.QUERY_KEYS[failing])


# ---- signals: stops, automations, features, crashes, versions ---------------------------------------


def test_signals_query_reads_the_new_events_and_never_feeds_the_doer_or_success_queries():
    qs = sm.build_queries()
    q = qs["signals"]
    for e in (
        "task_stopped",
        "automation_fired",
        "feature_used",
        "voice_session_ended",
        "app_opened",
        "update_installed",
    ):
        assert f"'{e}'" in q, e
    assert "interval 30 day" in q
    assert "!= 'automation'" in q  # started n counts human tasks only
    assert "properties.how" in q and "properties.feature" in q
    for name in ("doers_weekly", "doers_7d", "quality"):
        for e in ("task_stopped", "automation_fired", "feature_used"):
            assert e not in qs[name], (name, e)


# columns: event, key, count, people 30d, people 7d, people with full access
SIGNALS = [
    ["task_started", "-", 12, 4, 3, 0],
    ["task_stopped", "pressed", 2, 2, 1, 0],
    ["task_stopped", "said", 1, 1, 1, 0],
    ["automation_fired", "true/true", 5, 2, 2, 0],
    ["automation_fired", "true/false", 3, 3, 1, 0],
    ["automation_fired", "false/true", 2, 1, 1, 0],
    ["automation_fired", "*", 10, 5, 3, 0],
    ["feature_used", "dictation", 6, 3, 2, 0],
    ["feature_used", "marks", 1, 1, 0, 0],
    ["feature_used", "automation_created", 2, 2, 1, 0],
    ["voice_session_ended", "hold", 20, 4, 3, 2],
    ["voice_session_ended", "typed", 4, 1, 1, 1],
    ["voice_session_ended", "-", 1, 1, 1, 0],
    ["voice_session_ended", "*", 25, 7, 5, 2],
    ["problem_raised", "-", 3, 2, 2, 0],
    ["app_opened", "1.0", 50, 6, 4, 0],
    ["app_opened", "1.1", 30, 3, 3, 0],
    ["app_opened", "-", 1, 1, 1, 0],
    ["update_installed", "1.9", 1, 1, 1, 0],
    ["update_installed", "1.10", 2, 2, 2, 0],
]


def test_signals_stops_as_k_of_started_with_how_split():
    s = sm.derive(_rows(signals=SIGNALS), NOW)["signals"]
    assert s["stopped"] == {
        "k": 3,
        "n": 12,
        "how": [{"key": "pressed", "count": 2}, {"key": "said", "count": 1}, {"key": "other", "count": 0}],
    }
    odd = [
        ["task_started", "-", 1, 1, 1, 0],
        ["task_stopped", "pressed", 3, 1, 1, 0],
        ["task_stopped", "-", 1, 1, 1, 0],
    ]
    s = sm.derive(_rows(signals=odd), NOW)["signals"]["stopped"]  # a missing how folds into other; k can exceed n
    assert s == {
        "k": 4,
        "n": 1,
        "how": [{"key": "pressed", "count": 3}, {"key": "said", "count": 0}, {"key": "other", "count": 1}],
    }


def test_signals_automations_started_k_of_runs_and_brain():
    a = sm.derive(_rows(signals=SIGNALS), NOW)["signals"]["automations"]
    assert a["runs"] == 10 and a["ok"] == {"k": 8, "n": 10} and a["with_brain"] == {"k": 7, "n": 10}
    assert a["people_30d"] == 5  # from the `*` row: exact, not the biggest per-key row


def test_signals_features_ordered_by_people_with_full_access_from_the_sixth_column():
    f = sm.derive(_rows(signals=SIGNALS), NOW)["signals"]["features"]
    assert f[0]["feature"] == "automation ran"  # 5 people, the most
    assert {"feature": "push to talk", "people_30d": 4, "people_7d": 3} in f
    by = {x["feature"]: x for x in f}
    assert by["full access"] == {"feature": "full access", "people_30d": 2, "people_7d": None}  # only a 30d column
    assert by["typing"] == {"feature": "typing", "people_30d": 1, "people_7d": 1}
    assert by["dictation"]["people_30d"] == 3 and by["marks"]["people_30d"] == 1
    assert by["automation ran"] == {"feature": "automation ran", "people_30d": 5, "people_7d": 3}
    assert by["created an automation"] == {"feature": "created an automation", "people_30d": 2, "people_7d": 1}
    assert by["unknown"]["people_30d"] == 1  # a missing voice kind
    keys = [(-x["people_30d"], x["feature"]) for x in f]
    assert keys == sorted(keys)  # ties break by label, so a refresh never reorders them


def test_signals_crash_versions_and_updates():
    s = sm.derive(_rows(signals=SIGNALS), NOW)["signals"]
    # crash people 7d / sum of per-version people 7d (about)
    assert s["crash"] == {"k": 2, "n": 8}
    assert s["versions"] == [
        {"version": "1.0", "people_7d": 4},
        {"version": "1.1", "people_7d": 3},
        {"version": "unknown", "people_7d": 1},
    ]
    # newest first, as numbers: 1.10 is newer than 1.9
    assert s["updates"] == [{"to_version": "1.10", "installs_30d": 2}, {"to_version": "1.9", "installs_30d": 1}]


def test_signals_omit_versions_without_people_in_the_last_seven_days():
    older_open = ["app_opened", "1.0", 5, 2, 0, 0]
    recent_open = ["app_opened", "1.1", 3, 1, 1, 0]
    assert sm.derive(_rows(signals=[older_open, recent_open]), NOW)["signals"]["versions"] == [
        {"version": "1.1", "people_7d": 1},
    ]
    assert sm.derive(_rows(signals=[older_open]), NOW)["signals"]["versions"] is None


def test_signals_parts_are_none_until_their_events_exist():
    assert sm.derive(_rows(), NOW)["signals"] == {
        "stopped": None,
        "automations": None,
        "features": None,
        "crash": None,
        "versions": None,
        "updates": None,
    }
    only_open = sm.derive(_rows(signals=[["app_opened", "1.0", 5, 2, 2, 0]]), NOW)["signals"]
    assert only_open["stopped"] is None and only_open["automations"] is None and only_open["features"] is None
    assert only_open["crash"] == {"k": 0, "n": 2} and only_open["versions"] == [{"version": "1.0", "people_7d": 2}]


def test_signals_people_come_from_the_star_rows_not_the_biggest_key():
    rows = [
        ["voice_session_ended", "hold", 9, 2, 2, 2],  # two full-access people who only hold
        ["voice_session_ended", "handsFree", 9, 3, 3, 3],  # three others who only use hands-free
        ["voice_session_ended", "*", 18, 5, 5, 5],
        ["automation_fired", "true/true", 4, 2, 1, 0],  # different people in each key
        ["automation_fired", "true/false", 3, 3, 2, 0],
        ["automation_fired", "*", 7, 5, 3, 0],
    ]
    s = sm.derive(_rows(signals=rows), NOW)["signals"]
    by = {f["feature"]: f for f in s["features"]}
    assert by["full access"]["people_30d"] == 5
    assert by["automation ran"] == {"feature": "automation ran", "people_30d": 5, "people_7d": 3}
    assert s["automations"]["people_30d"] == 5 and s["automations"]["runs"] == 7
    assert not any("*" in f["feature"] for f in s["features"])
    assert s["versions"] is None and s["updates"] is None


def test_signals_automations_are_no_data_without_their_star_row():
    rows = [["automation_fired", "true/true", 4, 2, 1, 0], ["voice_session_ended", "hold", 3, 2, 2, 1]]
    s = sm.derive(_rows(signals=rows), NOW)["signals"]
    assert s["automations"] is None
    assert [f["feature"] for f in s["features"]] == ["push to talk"]  # no full access, no automation ran


def test_signals_query_unions_exact_totals_with_the_team_filter_and_30_days_in_both_halves():
    q = sm.build_queries()["signals"]
    assert q.count("union all") == 1 and "'*' as k" in q
    first, second = q.split("union all")
    for half in (first, second):
        assert "timestamp >= now() - interval 30 day" in half and "person_id not in" in half or "1 = 1" in half
        assert "toString(properties.product) = 'spark'" in half


# ---- invites -------------------------------------------------------------------------------------


def test_invites_are_none_until_their_events_exist():
    d = sm.derive(_rows(), NOW)
    assert d["invites"] is None


def test_invites_totals_and_per_referrer_table():
    rows = _rows(
        invites=[
            ["referral_link_copied", "user_a", "a@x.co", 3, 0, 0],
            ["referral_link_copied", "user_b", "b@x.co", 1, 0, 0],
            ["referral_applied", "user_a", "a@x.co", 2, 0, 0],
            ["referral_applied", "user_b", "b@x.co", 0, 0, 0],  # capped: applied, but nobody got a day
            ["friend", "user_a", "a@x.co", 1, 1, 1],
            ["friend", "user_a", "a@x.co", 1, 0, 0],
            ["friend", "user_c", "", 0, 0, 0],
        ]
    )
    i = sm.derive(rows, NOW)["invites"]
    assert (i["copied"], i["credited_days"], i["referrers_credited"], i["invited"]) == (2, 2, 1, 3)
    assert i["signed_in"] == {"k": 2, "n": 3} and i["first_task"] == {"k": 1, "n": 3}
    assert i["subscribed"] == {"k": 1, "n": 3}
    assert i["referrers"][0] == {"email": "a@x.co", "copies": 3, "friends": 2, "tasks": 1, "paying": 1}
    assert [r["email"] for r in i["referrers"]] == ["a@x.co", None, "b@x.co"]


def test_invites_counts_external_friends_without_exposing_excluded_referrers():
    rows = _rows(
        invites=[
            ["friend", "", "", 1, 1, 1],
            ["friend", "user_external", "outside@example.com", 1, 0, 0],
        ]
    )
    invites = sm.derive(rows, NOW)["invites"]
    assert invites["invited"] == 2
    assert invites["signed_in"] == {"k": 2, "n": 2}
    assert invites["first_task"] == invites["subscribed"] == {"k": 1, "n": 2}
    assert invites["referrers"] == [
        {"email": "outside@example.com", "copies": 0, "friends": 1, "tasks": 0, "paying": 0}
    ]


def test_invites_default_filters_the_referrer_identity_lookup(monkeypatch):
    monkeypatch.setattr(sm.settings, "SPARK_INTERNAL_USER_IDS", "user_team")
    query = " ".join(sm.build_queries()["invites"].split())
    team_query = " ".join(sm.build_queries(include_team=True)["invites"].split())
    assert (
        "left join (select person_id, distinct_id from person_distinct_ids "
        f"where {sm._internal_filter()}) as d on d.distinct_id = f.ref"
    ) in query
    assert "select 'friend', coalesce(d.distinct_id, '')," in query
    assert "select 'friend', f.ref," in team_query
    assert sm._internal_filter() not in team_query


def test_invite_queries_read_the_new_events_with_the_team_filter():
    qs = sm.build_queries()
    for e in ("referral_link_copied", "referral_applied", "referred_by_applied", "spark_referrer", "'capped'"):
        assert e in qs["invites"]
    assert qs["invites"].count("person_id not in") >= 3 or "1 = 1" in qs["invites"]


def test_conversations_query_shape(monkeypatch):
    monkeypatch.setattr(sm.settings, "ENVIRONMENT", "prod")
    monkeypatch.setattr(sm.settings, "SPARK_INTERNAL_USER_IDS", "user_team")
    query = " ".join(sm.build_queries()["conversations"].split())
    team_query = " ".join(sm.build_queries(include_team=True)["conversations"].split())

    assert sm.QUERY_KEYS["conversations"] == ("overview", "usage")
    assert query.startswith(
        "select c.person_id, coalesce(d.uid, '') as uid, coalesce(p.email, '') as email, "
        "c.day, c.hour, c.voice_sessions, c.voice_s, c.typed"
    )
    assert "event = 'voice_session_ended' and toInt(properties.seconds) > 0" in query
    assert "toString(properties.ended_reason), '') != 'signed_out'" in query
    assert "event = 'task_started' and toString(properties.source) = 'typed'" in query
    assert "toString(properties.product) = 'spark'" in query
    assert "properties.environment = 'prod'" in query and "properties.$host in" in query
    assert "timestamp >= now() - interval 400 day" in query
    assert "toDate(toTimeZone(timestamp, 'UTC'))" in query
    assert "toHour(toTimeZone(timestamp, 'UTC'))" in query
    assert "group by person_id, day, hour" in query
    assert "limit 50000" in query
    assert sm._internal_filter() in query and sm._internal_filter() not in team_query
    assert sm._account_filter() not in query and sm._account_filter() not in team_query

    # Use the resolved person's current Clerk id even when all event rows came from an anonymous install.
    assert (
        "left join (select person_id, max(distinct_id) as uid from person_distinct_ids "
        "where startsWith(distinct_id, 'user_') group by person_id) as d on d.person_id = c.person_id"
    ) in query
    assert "left join (select id, toString(properties.email) as email from persons) as p on p.id = c.person_id" in query


@pytest.mark.asyncio
async def test_conversations_query_at_cap_marks_usage_and_overview_unavailable(monkeypatch):
    monkeypatch.setattr(sm, "CONVERSATION_CAP", 2, raising=False)

    async def endpoint(stem, query, **kwargs):
        return (
            _ok([["person", "", "", "2026-11-24", hour, 0, 0, 1] for hour in range(2)])
            if stem.endswith("_conversations")
            else _ok([])
        )

    with patch.object(sm.posthog_admin, "endpoint", side_effect=endpoint):
        data, state, errors = await sm.compute()

    assert state == "partial"
    assert data["unavailable"] == ["overview", "usage"]
    assert errors == [{"domain": "posthog:conversations", "reason": "conversation row limit reached"}]
    assert data["overview"] is None and data["usage"] is None
    assert "activity_through" not in data


@pytest.mark.asyncio
async def test_team_accounts_and_posthog_start_in_parallel_and_accounts_timeout_leaves_usage(monkeypatch):
    monkeypatch.setattr(sm, "BUDGET_S", 0.1)
    account_started = asyncio.Event()
    posthog_started = asyncio.Event()

    async def accounts(*_args, **_kwargs):
        account_started.set()
        await posthog_started.wait()
        await asyncio.Future()

    async def posthog(*_args, **_kwargs):
        posthog_started.set()
        await account_started.wait()
        return _ok([])

    monkeypatch.setattr(sm.spark_accounts, "account_rows", accounts)
    monkeypatch.setattr(sm.posthog_admin, "endpoint", posthog)
    data, state, errors = await sm.compute(include_team=True)
    assert state == "partial"
    assert errors == [{"domain": "dynamodb:accounts", "reason": "timeout"}]
    assert data["unavailable"] == ["overview"]
    assert data["usage"] is not None


@pytest.mark.asyncio
async def test_overlapping_ranges_share_posthog_batch_and_account_snapshot(monkeypatch):
    release = asyncio.Event()
    posthog_started = asyncio.Event()

    async def posthog(*_args, **_kwargs):
        posthog_started.set()
        await release.wait()
        return _ok([])

    endpoint = AsyncMock(side_effect=posthog)
    accounts = AsyncMock(return_value=[])
    monkeypatch.setattr(sm.posthog_admin, "endpoint", endpoint)
    monkeypatch.setattr(sm.spark_accounts, "account_rows", accounts)
    first = asyncio.create_task(sm.compute(days=7))
    await posthog_started.wait()
    same_range = asyncio.create_task(sm.compute(days=7))
    other_range = asyncio.create_task(sm.compute(days=30))
    release.set()
    first, same_range, other_range = await asyncio.gather(first, same_range, other_range)
    assert first == same_range
    assert other_range[0]["usage"]["days"] == 30
    assert endpoint.await_count == len(sm.QUERY_KEYS)
    assert accounts.await_count == 1


@pytest.mark.asyncio
async def test_cancelling_the_first_waiter_keeps_the_shared_refresh_alive(monkeypatch):
    release = asyncio.Event()
    started = asyncio.Event()

    async def posthog(*_args, **_kwargs):
        started.set()
        await release.wait()
        return _ok([])

    endpoint = AsyncMock(side_effect=posthog)
    monkeypatch.setattr(sm.posthog_admin, "endpoint", endpoint)
    first = asyncio.create_task(sm.compute())
    await started.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()

    _, state, _ = await sm.compute()
    assert state == "ok"
    assert endpoint.await_count == len(sm.QUERY_KEYS)


@pytest.mark.asyncio
@pytest.mark.parametrize("has_pending_alias", [False, True])
async def test_authoritative_company_account_excludes_voice_and_install_history_without_posthog_email(
    monkeypatch, has_pending_alias
):
    user = "user_example_company"
    linked = "ba81e000-370c-412c-8442-aaaabbbbcccc"
    pending_alias = "ba81e000-370c-412c-8442-ddddeeeeffff"
    company = {
        "user_id": user,
        "email": "employee@TheLightbulb.Company",
        "os_created_at": 1_000,
        "os_install_ids": {pending_alias, "invalid"},
    }
    pages = AsyncMock(
        side_effect=[
            {"Items": [], "LastEvaluatedKey": {"user_id": "user_example_after"}},
            {"Items": [company]},
        ]
    )

    async def scan(_method, **kwargs):
        page = await pages(**kwargs)
        fields = {part.strip() for part in kwargs["ProjectionExpression"].split(",")}
        return {**page, "Items": [{k: v for k, v in row.items() if k in fields} for row in page["Items"]]}

    monkeypatch.setattr(sm.spark_accounts, "get_table", lambda _name: SimpleNamespace(scan=object()))
    monkeypatch.setattr(sm.spark_accounts, "run_in_thread", scan)
    monkeypatch.setattr(sm.spark_accounts, "account_rows", REAL_ACCOUNT_ROWS)
    monkeypatch.setattr(sm.settings, "SPARK_INTERNAL_USER_IDS", "")
    monkeypatch.setattr(sm.settings, "PLATFORM_ADMIN_USER_IDS", "")
    day = datetime.now(timezone.utc) - timedelta(days=1)
    usage = [
        (user, "company", user, 1, 30, 0),
        (linked, "company", user, 0, 0, 1),
    ]
    if has_pending_alias:
        usage.append((pending_alias, "install", "", 0, 0, 1))

    async def query(stem, sql, **_kwargs):
        if not stem.removesuffix("_team").endswith("_conversations"):
            return {**_ok([]), "as_of": NOW.isoformat()}
        direct = re.search(r"distinct_id not in \(([^)]+)\)", sql)
        aliases = re.search(
            r"person_id not in \(select person_id from person_distinct_ids where distinct_id in \(([^)]+)\)", sql
        )
        # The aliased install has no email or literal match, but its PostHog person owns the Clerk id.
        # The other install has no PostHog person mapping yet and is excluded by its event distinct ID.
        known_ids = {"company": {user, linked}, "install": set()}
        rows = [
            [person, uid, "", day.date().isoformat(), 10, voice, seconds, typed]
            for distinct, person, uid, voice, seconds, typed in usage
            if not (direct and f"'{distinct}'" in direct[1])
            and not (aliases and any(f"'{value}'" in aliases[1] for value in known_ids[person]))
        ]
        return _ok(rows)

    endpoint = AsyncMock(side_effect=query)
    monkeypatch.setattr(sm.posthog_admin, "endpoint", endpoint)
    default, default_state, _ = await sm.compute()
    team, team_state, _ = await sm.compute(include_team=True)
    assert default_state == team_state == "ok"
    assert default["overview"]["tiles"]["users"]["value"] == 0
    assert default["overview"]["tiles"]["active"]["value"] == 0
    assert default["usage"]["voice_vs_typed"] == {"voice": 0, "typed": 0}
    assert team["overview"]["tiles"]["users"]["value"] == 1
    assert team["overview"]["tiles"]["active"]["value"] == 1 + has_pending_alias
    assert team["usage"]["voice_vs_typed"] == {"voice": 1, "typed": 1 + has_pending_alias}
    assert pages.await_count == 2
    for call in endpoint.await_args_list:
        stem, sql = call.args
        if stem.endswith("_team"):
            assert user not in sql and pending_alias not in sql
        else:
            assert f"'{user}'" in sql and f"'{pending_alias}'" in sql
            assert "'invalid'" not in sql
            assert "person_id not in (select person_id from person_distinct_ids" in sql
            if stem.endswith("_invites"):
                assert "from person_distinct_ids where" in sql.split("as f", 1)[1]


@pytest.mark.asyncio
async def test_refresh_rechecks_exclusions_before_reusing_still_fresh_posthog_rows(monkeypatch):
    tick = 100.0
    monkeypatch.setattr(sm, "time", SimpleNamespace(monotonic=lambda: tick))
    changed = "user_example_changed"
    accounts = AsyncMock(
        side_effect=[
            [],
            [{"user_id": changed, "email": "employee@thelightbulb.company"}],
            RuntimeError("private database details"),
        ]
    )

    async def posthog(*_args, **_kwargs):
        nonlocal tick
        tick += 0.01
        return {**_ok([]), "as_of": NOW.isoformat()}

    endpoint = AsyncMock(side_effect=posthog)
    monkeypatch.setattr(sm.spark_accounts, "account_rows", accounts)
    monkeypatch.setattr(sm.posthog_admin, "endpoint", endpoint)

    assert (await sm.compute())[1] == "ok"
    assert (await sm.compute(include_team=True))[1] == "ok"
    assert accounts.await_count == 1
    assert endpoint.await_count == 2 * len(sm.QUERY_KEYS)

    tick = 100 + sm.OK_TTL_S
    endpoint.reset_mock()
    one, two = await asyncio.gather(sm.compute(days=30), sm.compute(days=90))
    assert one[1] == two[1] == "ok"
    assert accounts.await_count == 2
    assert endpoint.await_count == len(sm.QUERY_KEYS)
    assert all(f"'{changed}'" in call.args[1] for call in endpoint.await_args_list)
    endpoint.reset_mock()
    assert (await sm.compute(include_team=True, days=90))[1] == "ok"
    endpoint.assert_not_awaited()

    tick = 100 + 2 * sm.OK_TTL_S - 0.01
    assert (await sm.compute(days=30))[1] == "ok"
    assert accounts.await_count == 2
    tick += 0.01
    data, state, errors = await sm.compute(days=30)
    assert data is None and state == "unavailable"
    assert errors == [{"domain": "dynamodb:accounts", "reason": "read failed"}]
    assert accounts.await_count == 3
    endpoint.assert_not_awaited()


def test_quality_groups_at_the_selected_range_without_summing_distinct_people():
    data = sm.derive(
        _rows(
            quality=[
                [7, "crash", "1.2.3", "windows", 1, 1],
                [30, "crash", "1.2.3", "windows", 5, 2],
                [30, "version", "1.2.3", "", 4, 1],
                [30, "platform", "windows", "", 2, 1],
                [30, "provider", "claude", "", 3, 1],
                [30, "failure", "auth", "", 2, 0],
                [30, "problem", "permission.fullDiskAccess", "", 3, 0],
                [30, "opened", "1.2.3", "windows", 11, 6],
                [30, "opened", "1.2.0", "mac", 0, 0],
            ]
        ),
        NOW,
        days=30,
    )
    assert data["quality"] == {
        "days": 30,
        "by_version": [{"key": "1.2.3", "success": {"k": 4, "n": 5}}],
        "by_platform": [{"key": "windows", "success": {"k": 2, "n": 3}}],
        "by_provider": [{"key": "claude", "success": {"k": 3, "n": 4}}],
        "failed_reasons": [{"key": "auth", "count": 2}],
        "problem_kinds": [{"key": "permission.fullDiskAccess", "count": 3}],
        "crashes": [{"version": "1.2.3", "platform": "windows", "people": 2, "reports": 5}],
        "versions": [{"version": "1.2.3", "platform": "windows", "people": 6}],
    }


async def test_growth_hides_account_counts_when_cached_scan_precedes_new_posthog_snapshot(monkeypatch):
    class Clock(datetime):
        current = NOW

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(sm, "datetime", Clock)
    iid = "ba81e000-370c-412c-8442-aaaabbbbcccc"
    launch = NOW - timedelta(days=2)
    milestone = NOW - timedelta(days=1)
    scan = AsyncMock(
        return_value=[{"user_id": "user_a", "os_install_ids": {iid}, "os_trial_started_at": int(milestone.timestamp())}]
    )
    monkeypatch.setattr(sm.spark_accounts, "account_rows", scan)

    async def stripe(now):
        return sm.spark_money.StripeFacts(
            [], [], [], ({"user_id": "user_a", "paid_at": int(milestone.timestamp())},), as_of=now
        )

    monkeypatch.setattr(sm.spark_money, "stripe_facts", stripe)
    monkeypatch.setattr(sm.spark_money, "openai_costs", AsyncMock(return_value=None))

    async def endpoint(stem, sql, **kwargs):
        rows = {
            "growth_installs": [[iid, launch.isoformat(), None, None, None, "user_a"]],
            "growth_voice": [["user_a", milestone.isoformat()]],
        }.get(stem.split("_", 2)[-1], [])
        return {**_ok(rows), "as_of": Clock.current.isoformat()}

    with patch("core.services.posthog_admin.endpoint", endpoint):
        fresh, _, _ = await sm.compute()
        assert [step["n"] for step in fresh["growth"]["steps"]] == [0, 0, 1, 1, 0, 1, 1, 1]
        assert fresh["growth"]["channels"] == [{"channel": "unknown", "installs": 1}]
        Clock.current += timedelta(minutes=1)
        sm._posthog_cache.clear()  # Refresh PostHog independently of the still-valid account cache.
        stale, state, errors = await sm.compute(days=30)

    scan.assert_awaited_once_with(consistent=True)
    assert stale["growth"]["through"] == Clock.current.isoformat()
    assert [step["n"] for step in stale["growth"]["steps"]] == [0, 0, 1, None, 0, None, None, None]
    assert stale["growth"]["channels"] is None
    assert state == "partial"
    assert {"domain": "dynamodb:growth_accounts", "reason": "window coverage unavailable"} in errors


@pytest.mark.asyncio
async def test_refresh_omits_retired_dashboard_queries_and_payload():
    retired = ("setup_steps", "tasks_unfinished", "trials", "success_provider")

    async def respond(stem, _sql, **_):
        result = _ok([])
        if stem.endswith(tuple(f"_{key}" for key in retired)):
            result["error"] = "obsolete endpoint"
        return result

    with patch.object(sm.posthog_admin, "endpoint", side_effect=respond):
        data, state, _ = await sm.compute()
    assert state == "ok"
    assert not {"setup", "trials", "success", "funnel", "channels", "time_to_first_task", "heard_from"} & data.keys()


@pytest.mark.parametrize("metrics_configured", [False, True])
@pytest.mark.parametrize("age, elapsed_seconds, stale", [(36, 0, False), (36, 1, True), (36.1, 0, True)])
@pytest.mark.parametrize("missing_voice_coverage", [False, True])
@pytest.mark.asyncio
async def test_compute_shows_latest_nightly_report_with_response_freshness(
    monkeypatch, age, elapsed_seconds, stale, metrics_configured, missing_voice_coverage
):
    clock = datetime(2026, 12, 3, 14, tzinfo=timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    monkeypatch.setattr(sm, "datetime", Clock)
    ran_at = clock - timedelta(hours=age)
    day = (ran_at.date() - timedelta(days=1)).isoformat()
    key = f"data/checks/{day}.json"
    report = {
        "day": day,
        "ran_at": ran_at.isoformat(),
        "checks": [
            {
                "name": "Voice cost yesterday",
                "ours": 3.7,
                "theirs": 4.1,
                "diff": -0.4,
                "ok": False,
                "detail": "source data must stay private",
                "raw_rows": ["private"],
            }
        ],
    }
    if missing_voice_coverage:
        report["checks"][0] = spark_checks.voice_cost((3.7, 0, False), 4.1, False)
    report["checks"].extend(
        {"name": name, "ours": 0, "theirs": 0, "ok": True}
        for name in ("Paying people", "Revenue yesterday", "Outside accounts")
    )
    uid = "user_test_voice_reset"
    monkeypatch.setattr(spark_checks, "_RESET_SECONDS", {sha256(uid.encode()).hexdigest(): 30})
    report["checks"].append(spark_checks.voice_seconds([{"user_id": uid, "voice_s": 300}], {uid: (10, 10)}))
    report["checks"].append(
        {
            "name": "Dev leak",
            "ours": 4,
            "theirs": 0,
            "ok": False,
            "detail": "Shared PostHog project contains 3 Spark events tagged outside prod and 1 with no environment.",
        }
    )
    s3 = Mock()
    s3.get_paginator.return_value.paginate.return_value = [
        {"Contents": [{"Key": "data/checks/2026-01-01.json"}]},
        {"Contents": [{"Key": key}, {"Key": "data/checks/debug.txt"}]},
    ]
    s3.get_object.return_value = {"Body": io.BytesIO(json.dumps(report).encode())}
    monkeypatch.setattr(spark_store.settings, "ENVIRONMENT", "prod")
    monkeypatch.setattr(spark_store, "_client", lambda: s3)
    stub = {"columns": [], "results": [], "stubbed": True, "error": None}
    advance_at = clock + timedelta(seconds=elapsed_seconds)

    async def endpoint(*args, **kwargs):
        nonlocal clock
        clock = advance_at
        return _ok([]) if metrics_configured else stub

    monkeypatch.setattr(sm.posthog_admin, "endpoint", endpoint)
    data, state, _ = await sm.compute()
    assert state == ("ok" if metrics_configured else "partial")
    assert data["checks"]["stale"] is stale
    assert data["checks"]["ran_at"] == report["ran_at"]
    voice = data["checks"]["checks"][0]
    if missing_voice_coverage:
        assert (
            voice["explanation"]
            == "DynamoDB and PostHog do not establish complete voice-session coverage for the UTC day."
        )
    else:
        assert voice == {"name": "Voice cost yesterday", "ours": 3.7, "theirs": 4.1, "ok": False}
    assert data["checks"]["checks"][-2]["explanation"] == "PostHog voice history does not cover a recorded trial reset."
    assert data["checks"]["checks"][-1]["explanation"] == (
        "Shared PostHog project contains 3 Spark events tagged outside prod and 1 with no environment."
    )
    s3.get_object.assert_called_once_with(Bucket="lightbulb-prod-spark-store", Key=key)


@pytest.mark.asyncio
async def test_compute_reads_s3_on_an_executor_separate_from_dynamodb(monkeypatch):
    default_thread = await asyncio.to_thread(current_thread)
    reader_threads = []

    def paginator(*args):
        reader_threads.append(current_thread())
        return Mock(paginate=Mock(return_value=[]))

    s3 = Mock(get_paginator=paginator)
    monkeypatch.setattr(spark_store.settings, "ENVIRONMENT", "prod")
    monkeypatch.setattr(spark_store, "_client", lambda: s3)
    monkeypatch.setattr(sm.posthog_admin, "endpoint", AsyncMock(return_value=_ok([])))
    data, _, _ = await sm.compute()
    assert data["checks"]["stale"] is True
    assert len(reader_threads) == 1 and reader_threads[0] is not default_thread
