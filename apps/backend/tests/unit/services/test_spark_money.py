"""Spark Money through its payload and external billing boundaries."""

import os

import pytest
from datetime import UTC, datetime, timedelta

os.environ.setdefault("CLERK_ISSUER", "https://test.clerk.accounts.dev")

from core.services.ops import spark_money as sm  # noqa: E402

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)


def _at(day):
    return int(datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp())


def _cost_days(end, days, amounts):
    from datetime import timedelta

    return [
        {"day": day, "usd": amounts.get(day, 0)}
        for offset in range(days - 1, -1, -1)
        if (day := (end - timedelta(days=offset)).isoformat())
    ]


def test_money_uses_stripe_for_revenue_and_keeps_per_user_cost_estimates():
    facts = sm.StripeFacts(
        [
            {"user_id": "user_a", "status": "active", "started": _at("2026-11-01"), "canceled_at": None},
            {"user_id": "user_b", "status": "past_due", "started": _at("2026-11-01"), "canceled_at": None},
        ],
        [{"user_id": "user_a", "paid_at": _at("2026-11-30"), "amount_usd": 20}],
        [{"user_id": "user_a", "at": _at("2026-12-01"), "amount_usd": 5}],
    )
    accounts = [
        {
            "user_id": "user_a",
            "email": "a@example.com",
            "status": "active",
            "paying": True,
            "trial_ends": _at("2026-11-27"),
        },
        {"user_id": "user_b", "email": "b@example.com", "status": "past_due", "paying": True, "trial_ends": None},
    ]
    voice = [
        ["person_a", "user_a", "", "2026-11-30", 60, 0.05, "estimate"],
        ["person_a", "user_a", "", "2026-12-01", 120, 0.10, "usage"],
    ]
    result = sm.money(
        facts, _cost_days(NOW.date(), 7, {"2026-11-30": 0.05, "2026-12-01": 0.10}), voice, accounts, NOW, 7
    )
    tiles = result["tiles"]
    assert tiles["mrr"] == {"value": 40, "prev": None}
    assert tiles["paying"]["prev"] is None
    assert tiles["paying"]["value"] == 2
    assert tiles["revenue"] == {"value": 15, "prev": 0}
    assert tiles["refunds"]["value"] == 5
    assert tiles["margin"]["value"] == 14.85
    assert result["monthly"][-2:] == [
        {"month": "2026-11", "revenue": 20, "refunds": 0, "voice_cost": 0.05, "openai_cost": 0.05, "estimate": True},
        {"month": "2026-12", "revenue": -5, "refunds": 5, "voice_cost": 0.10, "openai_cost": 0.10, "estimate": False},
    ]
    assert result["per_user"][0] == {
        "email": "a@example.com",
        "status": "active",
        "revenue": 15,
        "voice_min": 3,
        "cost": 0.15,
        "margin": 14.85,
        "estimate": True,
    }
    assert result["trial_to_paid"] == {"k": 1, "n": 1}
    assert result["checks"][0]["ok"] is True
    assert result["checks"][0]["reason"] == "coverage_unverified"
    assert result["checks"][1]["ok"] is True


@pytest.mark.parametrize("mixed", [None, "old", "current"])
async def test_stripe_reads_all_pages_and_uses_invoice_payment_date(monkeypatch, mixed):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import stripe

    for name, value in {"STRIPE_SECRET_KEY": "placeholder", "STRIPE_SPARK_PRICE_ID": "price_spark"}.items():
        monkeypatch.setattr(sm.settings, name, value)
    price = {
        "id": "price_spark",
        "currency": "usd",
        "unit_amount": 2000,
        "recurring": {"interval": "month", "interval_count": 1},
    }
    item = {"price": price, "quantity": 1}
    spark = {
        "id": "sub_spark",
        "metadata": {"product": "spark", "user_id": "user_a"},
        "status": "active",
        "start_date": _at("2026-11-01"),
        "items": {"data": [item], "has_more": False},
    }
    old = {"id": "sub_old", "metadata": {"product": "lightbulb", "user_id": "user_a"}}
    line = {"pricing": {"price_details": {"price": "price_spark"}}, "amount": 2000}
    invoice = {
        "id": "in_spark",
        "currency": "usd",
        "amount_paid": 2000,
        "status_transitions": {"paid_at": _at("2026-11-30")},
        "lines": {"data": [line], "has_more": False},
    }
    refund = {
        "id": "re_1",
        "status": "succeeded",
        "currency": "usd",
        "amount": 500,
        "created": _at("2026-12-01"),
        "charge": {"id": "ch_1", "payment_intent": "pi_1"},
    }

    def page(*rows):
        async def events():
            for row in rows:
                yield row

        return SimpleNamespace(auto_paging_iter=events)

    monkeypatch.setattr(stripe.Subscription, "list_async", AsyncMock(return_value=page(old, spark)))
    old_paid = invoice | {"id": "in_older", "status_transitions": {"paid_at": _at("2026-01-15")}}
    zero_paid = invoice | {"id": "in_trial", "status_transitions": {"paid_at": _at("2026-01-01")}, "amount_paid": 0}
    mixed_lines = {"data": [line, {"price": {"id": "other"}, "amount": 1000}], "has_more": False}
    if mixed == "old":
        old_paid = old_paid | {"lines": mixed_lines}
    elif mixed == "current":
        invoice = invoice | {"lines": mixed_lines}
    monkeypatch.setattr(sm, "_stripe_cache", None)
    monkeypatch.setattr(stripe.Invoice, "list_async", AsyncMock(return_value=page(zero_paid, old_paid, invoice)))
    monkeypatch.setattr(
        stripe.Refund, "list_async", AsyncMock(return_value=page(refund, refund | {"status": "failed"}))
    )
    monkeypatch.setattr(stripe.InvoicePayment, "list_async", AsyncMock(return_value=page({"invoice": "in_spark"})))
    pack = {
        "metadata": {"product": "spark_topup", "user_id": "user_a"},
        "payment_status": "paid",
        "amount_total": 2000,
        "currency": "usd",
        "created": _at("2026-11-29"),
        "payment_intent": {
            "id": "pi_pack",
            "latest_charge": {"created": _at("2026-11-30")},
        },  # opened 11-29, paid 11-30
    }
    old_pack = pack | {"created": _at("2026-01-01"), "payment_intent": "pi_old"}  # bought before the window
    unpaid_pack = pack | {"payment_status": "unpaid", "payment_intent": "pi_unpaid"}
    other = pack | {"metadata": {"product": "other"}}
    monkeypatch.setattr(
        stripe.checkout.Session, "list_async", AsyncMock(return_value=page(pack, old_pack, unpaid_pack, other))
    )
    pack_refund = refund | {"id": "re_pack", "amount": 1000, "payment_intent": "pi_pack", "charge": "ch_pack"}
    old_pack_refund = pack_refund | {"id": "re_old", "amount": 300, "payment_intent": "pi_old"}
    monkeypatch.setattr(
        stripe.Refund,
        "list_async",
        AsyncMock(return_value=page(refund, refund | {"status": "failed"}, pack_refund, old_pack_refund)),
    )
    facts = await sm.stripe_facts(NOW)
    if mixed == "current":
        assert facts is None
        return
    assert [(s["user_id"], s["monthly_usd"]) for s in facts.subscriptions] == [("user_a", 20)]
    assert facts.invoices == [
        {"user_id": "user_a", "paid_at": _at("2026-11-30"), "amount_usd": 20},
        {"user_id": "user_a", "paid_at": _at("2026-11-30"), "amount_usd": 20},  # a brain-time pack, when paid
    ]
    expected = ({"user_id": "user_a", "paid_at": _at("2026-01-15")},)
    assert facts.first_payments == (None if mixed == "old" else expected)
    assert facts.as_of == NOW
    assert facts.refunds == [
        {"user_id": "user_a", "at": _at("2026-12-01"), "amount_usd": 5},
        {"user_id": "user_a", "at": _at("2026-12-01"), "amount_usd": 10},
        {"user_id": "user_a", "at": _at("2026-12-01"), "amount_usd": 3},  # the older pack's refund still counts
    ]


async def test_compute_keeps_stripe_revenue_when_posthog_and_openai_are_unavailable(monkeypatch):
    from unittest.mock import AsyncMock

    from core.services.ops import spark_metrics

    monkeypatch.setattr(spark_metrics, "_cache", {})
    monkeypatch.setattr(spark_metrics, "_posthog_cache", {})
    monkeypatch.setattr(spark_metrics, "_account_cache", None)
    monkeypatch.setattr(spark_metrics.spark_accounts, "account_rows", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        spark_metrics.posthog_admin,
        "endpoint",
        AsyncMock(return_value={"columns": [], "results": [], "stubbed": True, "error": None}),
    )
    today = int(datetime.now(UTC).timestamp())
    monkeypatch.setattr(
        sm,
        "stripe_facts",
        AsyncMock(return_value=sm.StripeFacts([], [{"user_id": "user_a", "paid_at": today, "amount_usd": 20}], [])),
    )
    monkeypatch.setattr(sm, "openai_costs", AsyncMock(return_value=None))
    result, state, _ = await spark_metrics.compute()
    assert state == "partial"
    assert result["money"]["tiles"]["revenue"]["value"] == 20
    assert result["money"]["tiles"]["voice_cost"]["value"] is None
    assert result["money"]["checks"][0]["ok"] is None


async def test_openai_costs_paginates_only_verified_live_voice_lines(monkeypatch):
    import httpx

    monkeypatch.setattr(sm.settings, "ENVIRONMENT", "prod")
    monkeypatch.setattr(sm.settings, "OPENAI_ADMIN_KEY", "placeholder")
    monkeypatch.setattr(sm.settings, "OPENAI_LIVE_PROJECT_ID", "proj_live")
    monkeypatch.setattr(sm.settings, "OPENAI_LIVE_VOICE_LINE_ITEMS", ["voice, active", "voice, standby"])
    client = httpx.AsyncClient

    def bucket(day, amount, line):
        return {
            "start_time": _at(day),
            "results": [
                {
                    "project_id": "proj_live",
                    "line_item": line,
                    "amount": {"currency": "USD", "value": amount},
                }
            ],
        }

    def handle(request):
        assert request.url.params.get_list("project_ids") == ["proj_live"]
        assert request.url.params.get_list("line_items") == ["voice, active", "voice, standby"]
        if request.url.params.get("page") is None:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"start_time": _at("2026-11-29"), "results": []},
                        bucket("2026-11-30", 0.05, "voice, active"),
                    ],
                    "has_more": True,
                    "next_page": "next",
                },
            )
        assert request.url.params["page"] == "next"
        return httpx.Response(
            200,
            json={
                "data": [bucket("2026-12-01", 0.02, "voice, standby")],
                "has_more": False,
            },
        )

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(**kw, transport=httpx.MockTransport(handle)))
    assert await sm.openai_costs(_at("2026-11-28"), _at("2026-12-02")) == [
        {"day": "2026-11-29", "usd": 0},
        {"day": "2026-11-30", "usd": 0.05},
        {"day": "2026-12-01", "usd": 0.02},
    ]
    monkeypatch.setattr(sm.settings, "OPENAI_LIVE_VOICE_LINE_ITEMS", [])
    assert await sm.openai_costs(_at("2026-11-30"), _at("2026-12-02")) is None


def test_failed_sources_stay_unavailable_but_successful_empty_reads_show_zero():
    empty = sm.StripeFacts([], [], [])
    result = sm.money(empty, _cost_days(NOW.date(), 14, {}), [], [], NOW, 7)
    assert result["tiles"]["mrr"] == result["tiles"]["paying"] == {"value": 0, "prev": None}
    assert all(
        result["tiles"][key] == {"value": 0, "prev": 0} for key in ("revenue", "refunds", "voice_cost", "margin")
    )
    result = sm.money(empty, None, [], [], NOW, 7)
    assert result["tiles"]["voice_cost"] == {"value": None, "prev": None}
    assert result["checks"][0]["ok"] is None
    assert result["tiles"]["revenue"]["value"] == 0
    result = sm.money(None, [], None, [], NOW, 7)
    assert result["tiles"]["revenue"]["value"] is None
    assert result["tiles"]["voice_cost"]["value"] is None
    assert result["openai_project"] == {"reported_usd": None, "reported_days": 0, "expected_days": 7}
    assert result["checks"][0]["ok"] is None


async def test_show_team_changes_actor_scope_and_reconciliation(monkeypatch):
    from unittest.mock import AsyncMock

    from core.services.ops import spark_metrics

    monkeypatch.setattr(spark_metrics, "_cache", {})
    monkeypatch.setattr(spark_metrics, "_posthog_cache", {})
    monkeypatch.setattr(spark_metrics, "_account_cache", None)
    now = datetime.now(UTC)
    today = now.date().isoformat()
    stamp = int(now.timestamp())
    monkeypatch.setattr(
        spark_metrics.spark_accounts,
        "account_rows",
        AsyncMock(
            return_value=[
                {
                    "user_id": "user_team",
                    "email": "test@thelightbulb.company",
                    "os_created_at": stamp,
                    "os_subscription_status": "active",
                },
                {
                    "user_id": "user_external",
                    "email": "a@example.com",
                    "os_created_at": stamp,
                    "os_subscription_status": "active",
                },
            ]
        ),
    )

    async def endpoint(stem, sql, **kw):
        events = []
        if stem.endswith(("voice_cost", "voice_cost_team")):
            events = [["p1", "user_external", "", today, 60, None, "unpriced"]]
            if stem.endswith("_team"):
                events.append(["p2", "user_team", "", today, 60, 0.02, "usage"])
            else:
                assert "'user_team'" in sql
        return {"columns": [], "results": events, "stubbed": False, "error": None}

    monkeypatch.setattr(spark_metrics.posthog_admin, "endpoint", endpoint)
    actors = ["user_team", "user_external"]
    monkeypatch.setattr(
        sm,
        "stripe_facts",
        AsyncMock(
            return_value=sm.StripeFacts(
                [{"user_id": actor, "status": "active", "started": stamp, "canceled_at": None} for actor in actors],
                [{"user_id": actor, "paid_at": stamp, "amount_usd": 20} for actor in actors],
                [],
            )
        ),
    )
    openai = AsyncMock(return_value=_cost_days(now.date(), 30, {today: 0.07}))
    monkeypatch.setattr(sm, "openai_costs", openai)

    default, _, _ = await spark_metrics.compute(days=7)
    team, _, _ = await spark_metrics.compute(include_team=True, days=30)
    default, team = default["money"], team["money"]
    assert default["tiles"]["revenue"]["value"] == 20
    assert team["tiles"]["revenue"]["value"] == 40
    assert default["tiles"]["voice_cost"]["value"] == 0.05
    assert team["tiles"]["voice_cost"]["value"] == 0.07
    assert default["voice_cost_estimate"] is True
    assert default["checks"][0] == {
        "name": "OpenAI voice cost",
        "scope": "live_project",
        "reason": "team_excluded",
        "ours": None,
        "theirs": 0.07,
        "estimate": False,
        "difference_usd": None,
        "ok": None,
    }
    assert team["checks"][0]["ours"] == 0.07
    assert team["checks"][0]["ok"] is True
    assert team["checks"][0]["reason"] == "coverage_unverified"
    assert default["openai_project"] == {"reported_usd": 0.07, "reported_days": 7, "expected_days": 7}
    assert [user["email"] for user in default["per_user"]] == ["a@example.com"]
    assert all(payload["checks"][1]["ok"] is True for payload in (default, team))
    assert openai.await_count == 2


async def test_failed_stripe_page_does_not_return_partial_or_cached_zero(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import stripe

    monkeypatch.setattr(sm, "_stripe_cache", None)
    monkeypatch.setattr(sm.settings, "STRIPE_SECRET_KEY", "placeholder")
    monkeypatch.setattr(sm.settings, "STRIPE_SPARK_PRICE_ID", "price_spark")

    async def broken_pages():
        yield {"metadata": {"product": "lightbulb"}}
        raise stripe.APIConnectionError("fixture read failed after first page")

    async def complete_pages():
        for row in ():
            yield row

    monkeypatch.setattr(
        stripe.checkout.Session, "list_async", AsyncMock(return_value=SimpleNamespace(auto_paging_iter=complete_pages))
    )
    monkeypatch.setattr(
        stripe.Subscription,
        "list_async",
        AsyncMock(
            side_effect=[
                SimpleNamespace(auto_paging_iter=broken_pages),
                SimpleNamespace(auto_paging_iter=complete_pages),
            ]
        ),
    )
    assert await sm.stripe_facts(NOW) is None
    complete = await sm.stripe_facts(NOW)
    assert complete == sm.StripeFacts([], [], [], (), NOW)
    assert await sm.stripe_facts(NOW + timedelta(minutes=1)) is complete
    complete = await sm.stripe_facts(NOW)
    assert complete == sm.StripeFacts([], [], [], (), NOW)
    assert await sm.stripe_facts(NOW + timedelta(minutes=1)) is complete


def test_partial_project_cost_does_not_become_a_complete_billed_tile_or_a_pass():
    billed = [{"day": "2026-12-01", "usd": 0.10}]
    voice = [["person_a", "user_a", "", "2026-12-01", 60, 0.10, "usage"]]
    money = sm.money(sm.StripeFacts([], [], []), billed, voice, [], NOW, 7)
    assert money["voice_cost_source"] is None
    assert money["tiles"]["voice_cost"]["value"] is None
    assert money["openai_project"] == {"reported_usd": 0.10, "reported_days": 1, "expected_days": 7}
    assert money["checks"][0]["reason"] == "billing_incomplete"
    assert money["checks"][0]["theirs"] is None
    assert money["checks"][0]["difference_usd"] is None
    assert money["checks"][0]["ok"] is None


def test_openai_comparison_shows_coverage_caveat_within_and_outside_five_percent():
    billed = _cost_days(NOW.date(), 7, {"2026-12-01": 4})
    for tracked, expected_difference, within_tolerance in [(3.80, -0.20, True), (4.21, 0.21, False)]:
        voice = [["person_a", "user_a", "", "2026-12-01", 60, tracked, "estimate"]]
        fact = sm.money(sm.StripeFacts([], [], []), billed, voice, [], NOW, 7)["checks"][0]
        assert fact == {
            "name": "OpenAI voice cost",
            "scope": "live_project",
            "reason": "coverage_unverified",
            "ours": tracked,
            "theirs": 4,
            "estimate": True,
            "difference_usd": expected_difference,
            "ok": within_tolerance,
        }
