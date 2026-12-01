from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256
from uuid import uuid5

import pytest

from core.observability.spark_events import NS
from core.services.ops import spark_accounts, spark_checks, spark_money

NOW = datetime(2026, 12, 1, tzinfo=UTC)
END = int(NOW.timestamp())
START = END - 86400


def account(uid="user_real", *, created=START, paying=True, seconds=50):
    return spark_accounts.Account(
        user_id=uid, email="", created=created, status="trial", trial_ends=None, voice_s=seconds, paying=paying
    )


def test_paying_people_counts_people_not_subscriptions():
    facts = spark_money.StripeFacts([{"user_id": "user_real", "status": "past_due"}] * 2, [], [])
    assert spark_checks.paying_people([account()], facts)["ok"]
    assert spark_checks.paying_people([], facts)["diff"] == -1


def test_revenue_is_net_of_refunds_for_utc_day():
    facts = spark_money.StripeFacts(
        [],
        [{"paid_at": START, "amount_usd": 10}, {"paid_at": END, "amount_usd": 20}],
        [{"at": END - 1, "amount_usd": 2}, {"at": START - 1, "amount_usd": 4}],
    )
    assert spark_checks.revenue(facts, 8, START, END)["ok"]
    assert spark_checks.revenue(facts, 7, START, END)["diff"] == -1


def test_voice_cost_tolerance_and_coverage():
    assert spark_checks.voice_cost((95, 0), 100)["ok"]
    assert not spark_checks.voice_cost((94, 0), 100)["ok"]
    assert spark_checks.voice_cost((0, 0), 0)["ok"]
    assert not spark_checks.voice_cost((0.01, 0), 0)["ok"]
    matched = spark_checks.voice_cost((95, 0), 100)
    assert "priced from reported GPT-Live usage" in matched["detail"]
    assert "billed OpenAI" in matched["detail"]


@pytest.mark.parametrize("billed", [100, None])
def test_voice_cost_does_not_compare_partial_session_coverage(billed):
    result = spark_checks.voice_cost((95, 1), billed)
    assert result["ok"] is None
    assert result["ours"] is None and result["diff"] is None
    assert result["theirs"] == billed
    assert "1 voice close lacked pricing from reported GPT-Live usage" in result["detail"]
    assert ("OpenAI Costs API bucket unavailable" in result["detail"]) == (billed is None)


def test_voice_seconds_only_adjusts_resets_for_current_cohort(monkeypatch):
    monkeypatch.setattr(spark_checks, "_RESET_SECONDS", {sha256(b"user_real").hexdigest(): 2118})
    result = spark_checks.voice_seconds([account()], {"user_real": 2168, "user_deleted": 150})
    assert result["ok"] and result["ours"] == result["theirs"] == 50
    assert spark_checks.voice_seconds([account()], {"user_real": 2169})["diff"] == -1


def test_accounts_do_not_subtract_an_already_purged_creation():
    deleted = str(uuid5(NS, "account_deleted:user_deleted"))
    orphan = str(uuid5(NS, "account_deleted:user_purged"))
    created = {"user_real": START, "user_deleted": START}
    accounts = [account(), account("user_legacy", created=START - 1)]
    assert spark_checks.outside_accounts(accounts, (START, created, {deleted: END, orphan: END}))["ok"]
    assert spark_checks.outside_accounts(accounts + [account("user_missing")], (START, created, {}))["ok"]
    result = spark_checks.outside_accounts(accounts + [account("user_missing")], (START, created, {deleted: END}))
    assert result["diff"] == 1 and not result["ok"]


def test_dev_events_expect_zero():
    assert spark_checks.dev_events((0, 0))["ok"]
    assert spark_checks.dev_events((2, 1))["diff"] == 3


@pytest.mark.asyncio
async def test_run_uses_utc_and_keeps_other_checks_on_source_failure(monkeypatch):
    async def accounts(*, consistent):
        assert consistent
        return []

    async def broken_stripe(now):
        raise RuntimeError("sensitive exception")

    async def openai(start, end):
        assert (start, end) == (START, END)
        return [{"day": "2026-11-30", "usd": 0}]

    async def query(sql):
        if "usage_count" in sql:
            return [[0, 0]]
        if "explicit_dev" in sql:
            return [[0, 0]]
        if "payment_succeeded" in sql:
            return [[0, 0]]
        return []

    monkeypatch.setattr(spark_accounts, "account_rows", accounts)
    monkeypatch.setattr(spark_money, "stripe_facts", broken_stripe)
    monkeypatch.setattr(spark_money, "openai_costs", openai)
    monkeypatch.setattr(spark_checks.posthog_admin, "hogql", query)
    result = await spark_checks.run_checks(NOW.astimezone(timezone(timedelta(hours=-6))))
    assert result["day"] == "2026-11-30"
    assert result["ran_at"] == NOW.isoformat()
    assert len(result["checks"]) == 6
    assert [check["ok"] for check in result["checks"]] == [None, None, True, True, True, True]
    assert result["checks"][0]["detail"] == "Stripe unavailable"
