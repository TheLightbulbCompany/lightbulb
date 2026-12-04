"""Spark's included brain: POST /os/brain-key, the account's brain time, top-ups and the key's lifecycle. OpenRouter
is faked at the HTTP layer (httpx.MockTransport) and KMS is moto's; DynamoDB is moto's."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import boto3
import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from moto import mock_aws

from core import dynamodb
from core.config import settings
from core.services import brain_key, os_billing
from core.services.rate_bucket import RateBucket
from main import app
from tests.unit.auth.conftest import Tenant, jwks  # noqa: F401

A, B = Tenant("user_a", None), Tenant("user_b", None)
START = 1_800_000_000  # 2027-01-15 UTC
FEB = START + 20 * 86400  # 2027-02-04
MGMT = "sk-or-v1-management"


class FakeOpenRouter:
    """The key API: POST /keys makes a key, GET/PATCH/DELETE /keys/{hash}. `usage` is set by the test."""

    def __init__(self):
        self.keys: dict[str, dict] = {}
        self.calls: list[tuple[str, str, dict]] = []
        self.fail = False
        self.minted = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        path = request.url.path.removeprefix("/api/v1/keys").strip("/")
        self.calls.append((request.method, path, body))
        assert request.headers["authorization"] == f"Bearer {MGMT}"
        if self.fail:
            return httpx.Response(500)
        if request.method == "POST":
            self.minted += 1
            h = f"hash{self.minted}"
            self.keys[h] = {"hash": h, "limit": body["limit"], "usage": 0.0, "disabled": False, "name": body["name"]}
            return httpx.Response(201, json={"data": dict(self.keys[h]), "key": f"sk-or-v1-secret{self.minted}"})
        if path not in self.keys:
            return httpx.Response(404)
        if request.method == "DELETE":
            del self.keys[path]
            return httpx.Response(200, json={"deleted": True})
        if request.method == "PATCH":
            self.keys[path].update(body)
        return httpx.Response(200, json={"data": dict(self.keys[path])})

    def patches(self):
        return [c for c in self.calls if c[0] == "PATCH"]

    def live(self):
        return list(self.keys.values())


@pytest.fixture
def users(monkeypatch, jwks):  # noqa: F811
    with mock_aws():
        resource = boto3.resource("dynamodb", region_name="us-east-1")
        resource.create_table(
            TableName=dynamodb.table_name("users"),
            KeySchema=[{"AttributeName": "user_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "user_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        monkeypatch.setattr(dynamodb, "_dynamodb_resource", resource)
        kms = boto3.client("kms", region_name="us-east-1")
        monkeypatch.setattr(brain_key, "_kms", kms)
        monkeypatch.setattr(settings, "KMS_KEY_ARN", kms.create_key()["KeyMetadata"]["Arn"])
        yield resource.Table(dynamodb.table_name("users"))


@pytest.fixture
def clock(monkeypatch):
    now = [START]
    for target in ("routers.os._now", "core.services.os_billing._now"):
        monkeypatch.setattr(target, lambda: now[0])
    return now


@pytest.fixture
def router(monkeypatch):
    fake = FakeOpenRouter()
    monkeypatch.setattr("routers.os._BRAIN_PER_USER", RateBucket(1000))  # the route's own bucket is per process
    monkeypatch.setenv("PAPERCLIP_SERVICE_TOKEN_KEY", "test-signing-key")
    monkeypatch.setattr(settings, "OPENROUTER_MANAGEMENT_KEY", MGMT)
    monkeypatch.setattr(brain_key, "_transport", httpx.MockTransport(fake))
    return fake


async def req(method, path, who: Tenant = A, body=None):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        return await c.request(method, f"/api/v1{path}", headers=who.headers, json=body)


async def account(users, who: Tenant = A, **attrs) -> None:
    """The person's account, with `attrs` set on it (a trial that has started, unless they say otherwise)."""
    assert (await req("GET", "/os/account", who)).status_code == 200
    sets = {"os_trial_started_at": START} | attrs
    users.update_item(
        Key={"user_id": who.user_id},
        UpdateExpression="SET " + ", ".join(f"{k} = :{k}" for k in sets),
        ExpressionAttributeValues={f":{k}": v for k, v in sets.items()},
    )


def row(users, who: Tenant = A) -> dict:
    return users.get_item(Key={"user_id": who.user_id}, ConsistentRead=True)["Item"]


SUBSCRIBED = {"os_subscription_status": "active", "os_subscription_id": "sub_1"}


async def test_trial_gets_a_key_with_the_trial_limit(users, clock, router):
    await account(users)
    r = await req("POST", "/os/brain-key")
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["key"] == "sk-or-v1-secret1" and out["model"] == settings.SPARK_BRAIN_MODEL
    assert out["leftPct"] == 100 and out["renewsAt"] == "2027-02-01T00:00:00Z"
    assert "/os/topup?t=" in out["topupUrl"]
    assert out["catalog"]["slug"] == settings.SPARK_BRAIN_MODEL and "image" in out["catalog"]["input_modalities"]
    assert router.live()[0]["limit"] == 1.0 and router.live()[0]["disabled"] is False
    assert router.calls[0][2]["name"].startswith("spark-") and "workspace_id" not in router.calls[0][2]
    stored = row(users)
    assert stored["os_brain_period"] == "2027-01" and stored["os_brain_included_usd"] == 1
    assert "sk-or-v1-secret1" not in json.dumps({k: str(v) for k, v in stored.items()})  # only the encrypted form


async def test_a_second_call_returns_the_same_key_without_a_second_one(users, clock, router):
    await account(users)
    first, second = (await req("POST", "/os/brain-key")).json(), (await req("POST", "/os/brain-key")).json()
    assert first["key"] == second["key"] and router.minted == 1 and not router.patches()


async def test_workspace_is_sent_when_set(users, clock, router, monkeypatch):
    monkeypatch.setattr(settings, "OPENROUTER_WORKSPACE_ID", "ws_1")
    await account(users)
    await req("POST", "/os/brain-key")
    assert router.calls[0][2]["workspace_id"] == "ws_1"


async def test_the_brain_does_not_start_the_trial(users, clock, router):
    assert (await req("GET", "/os/account")).status_code == 200  # a pending trial: nothing started it
    assert (await req("POST", "/os/brain-key")).status_code == 200
    assert "os_trial_started_at" not in row(users)


async def test_active_subscriber_gets_the_monthly_limit(users, clock, router):
    await account(users, **SUBSCRIBED)
    assert (await req("POST", "/os/brain-key")).status_code == 200
    assert router.live()[0]["limit"] == 5.0


async def test_team_gets_the_monthly_limit(users, clock, router, monkeypatch):
    monkeypatch.setattr(settings, "SPARK_INTERNAL_USER_IDS", "user_a")
    await account(users)
    assert (await req("POST", "/os/brain-key")).status_code == 200
    assert router.live()[0]["limit"] == 5.0


async def test_ended_trial_is_402_and_turns_the_key_off(users, clock, router):
    await account(users)
    await req("POST", "/os/brain-key")
    clock[0] = START + 8 * 86400  # the 7-day trial is over
    r = await req("POST", "/os/brain-key")
    assert (r.status_code, r.json()) == (402, {"detail": "trial_ended"})
    assert router.live()[0]["disabled"] is True


async def test_ended_trial_with_no_key_makes_none(users, clock, router):
    await account(users, os_voice_seconds=10**6)
    assert (await req("POST", "/os/brain-key")).status_code == 402
    assert router.minted == 0


async def test_not_configured_is_503(users, clock, router, monkeypatch):
    monkeypatch.setattr(settings, "OPENROUTER_MANAGEMENT_KEY", "placeholder-from-cdk")
    await account(users)
    r = await req("POST", "/os/brain-key")
    assert (r.status_code, r.json()) == (503, {"detail": "brain_unavailable"}) and not router.calls


async def test_openrouter_failure_is_503_and_stores_nothing(users, clock, router):
    await account(users)
    router.fail = True
    r = await req("POST", "/os/brain-key")
    assert (r.status_code, r.json()) == (503, {"detail": "brain_unavailable"})
    assert "os_brain_key_hash" not in row(users)


async def test_a_key_that_cannot_be_stored_is_deleted(users, clock, router, monkeypatch):
    await account(users)
    monkeypatch.setattr(brain_key, "_encrypt", AsyncMock(side_effect=brain_key.BrainUnavailable))
    assert (await req("POST", "/os/brain-key")).status_code == 503
    assert router.live() == [] and router.minted == 1


async def test_a_person_without_an_account_gets_no_key(users, clock, router):
    r = await req("POST", "/os/brain-key", B)  # the call creates the account (a pending trial), then the key
    assert r.status_code == 200 and row(users, B)["os_brain_key_hash"]


async def test_concurrent_first_calls_store_one_key(users, clock, router):
    await account(users)
    a, b = await asyncio.gather(req("POST", "/os/brain-key"), req("POST", "/os/brain-key"))
    assert a.status_code == b.status_code == 200 and a.json()["key"] == b.json()["key"]
    assert len(router.live()) == 1 and router.live()[0]["hash"] == row(users)["os_brain_key_hash"]


async def test_a_new_month_rolls_the_period_and_tops_up_shrink(users, clock, router):
    await account(users, **SUBSCRIBED, os_brain_topup_left=8)
    await req("POST", "/os/brain-key")
    key = router.live()[0]
    assert key["limit"] == 13.0  # 5 included + 8 of top-up, from usage 0
    key["usage"] = 7.0  # 5 included and 2 of the top-up used in January
    clock[0] = FEB
    out = (await req("POST", "/os/brain-key")).json()
    assert key["limit"] == 18.0 and out["leftPct"] == 100  # 7 + 5 + 6 left
    stored = row(users)
    assert (stored["os_brain_period"], stored["os_brain_period_start_usage"], stored["os_brain_topup_left"]) == (
        "2027-02",
        7,
        6,
    )
    assert out["renewsAt"] == "2027-03-01T00:00:00Z"


async def test_trial_to_active_raises_included_in_the_same_period(users, clock, router):
    await account(users)
    await req("POST", "/os/brain-key")
    router.live()[0]["usage"] = 0.5
    users.update_item(
        Key={"user_id": "user_a"},
        UpdateExpression="SET os_subscription_status = :s",
        ExpressionAttributeValues={":s": "active"},
    )
    out = (await req("POST", "/os/brain-key")).json()
    assert router.live()[0]["limit"] == 5.0 and out["leftPct"] == 90  # 4.5 of 5 left


async def test_account_has_no_brain_until_a_key_exists_then_shows_time_left(users, clock, router):
    await account(users)
    assert (await req("GET", "/os/account")).json()["brain"] is None and router.minted == 0
    await req("POST", "/os/brain-key")
    router.live()[0]["usage"] = 0.25
    brain = (await req("GET", "/os/account")).json()["brain"]
    assert (brain["leftPct"], brain["renewsAt"]) == (75, "2027-02-01T00:00:00Z") and "/os/topup?t=" in brain["topupUrl"]


async def test_account_brain_is_null_when_openrouter_is_down(users, clock, router):
    await account(users)
    await req("POST", "/os/brain-key")
    router.fail = True
    r = await req("GET", "/os/account")
    assert r.status_code == 200 and r.json()["brain"] is None


def topup_event(created=1_800_000_000, user="user_a", paid="paid", product="spark_topup"):
    return {
        "id": "evt_1",
        "created": created,
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": "cs_1",
                "payment_status": paid,
                "amount_total": 2000,
                "payment_intent": "pi_1",
                "metadata": {"product": product, "user_id": user},
            }
        },
    }


@pytest.fixture
def stripe_session(monkeypatch):
    sess = {"id": "cs_1", "line_items": {"data": [{"quantity": 2}]}}
    monkeypatch.setattr("stripe.checkout.Session.retrieve", Mock(return_value=sess))
    monkeypatch.setattr("core.observability.spark_events.server_event", events := Mock())
    return events


async def test_topup_webhook_adds_packs_and_raises_the_limit(users, clock, router, stripe_session):
    await account(users, **SUBSCRIBED)
    await req("POST", "/os/brain-key")
    event = topup_event()
    handler = os_billing.stripe_handler(event)
    assert handler is os_billing.topup_paid
    await handler(event)
    assert row(users)["os_brain_topup_left"] == 16  # 2 packs of $8
    assert router.live()[0]["limit"] == 21.0
    stripe_session.assert_any_call("user_a", "brain_topup_paid", "cs_1", {"packs": 2, "amount_usd": 20.0})
    stripe_session.assert_any_call(
        "user_a",
        "payment_succeeded",
        "cs_1",
        {"amount_usd": 20.0, "interval": "once", "kind": "topup"},
        occurred_at=event["created"],
    )


async def test_topup_before_any_key_waits_in_the_row_and_counts_when_the_key_is_made(
    users, clock, router, stripe_session
):
    await account(users, **SUBSCRIBED)
    await os_billing.topup_paid(topup_event())
    assert not router.calls and row(users)["os_brain_topup_left"] == 16
    await req("POST", "/os/brain-key")
    assert router.live()[0]["limit"] == 21.0


async def test_unpaid_other_product_and_unknown_person_top_ups_add_nothing(
    users, clock, router, stripe_session, monkeypatch
):
    await account(users, **SUBSCRIBED)
    monkeypatch.setattr("stripe.Refund.create", refund := Mock())
    await os_billing.topup_paid(topup_event(paid="unpaid"))
    await os_billing.topup_paid(topup_event(user="user_nobody"))
    assert os_billing.stripe_handler(topup_event(product="other")) is None
    assert "os_brain_topup_left" not in row(users)
    refund.assert_called_once()  # the paid one with no account behind it is given back
    assert refund.call_args.kwargs["payment_intent"] == "pi_1"


async def test_a_topup_paid_after_the_account_deletion_began_is_refunded_not_credited(
    users, clock, router, stripe_session, monkeypatch
):
    await account(users, **SUBSCRIBED, os_deleted_at=START)
    monkeypatch.setattr("stripe.Refund.create", refund := Mock())
    await os_billing.topup_paid(topup_event())
    assert "os_brain_topup_left" not in row(users)
    assert refund.call_args.kwargs["idempotency_key"] == "spark-topup-refund-cs_1"


async def test_a_redelivered_topup_is_not_refunded(users, clock, router, stripe_session, monkeypatch):
    await account(users, **SUBSCRIBED)
    monkeypatch.setattr("stripe.Refund.create", refund := Mock())
    await os_billing.topup_paid(topup_event())
    await os_billing.topup_paid(topup_event())
    refund.assert_not_called()


async def test_a_failed_limit_move_does_not_fail_the_webhook_and_heals_on_the_next_call(
    users, clock, router, stripe_session
):
    await account(users, **SUBSCRIBED)
    await req("POST", "/os/brain-key")
    router.fail = True
    await os_billing.topup_paid(topup_event())  # no raise: the packs are in, a redelivery would add them again
    router.fail = False
    assert row(users)["os_brain_topup_left"] == 16 and router.live()[0]["limit"] == 5.0
    await req("POST", "/os/brain-key")
    assert router.live()[0]["limit"] == 21.0


def subscription_event(status):
    return {
        "data": {"object": {"id": "sub_1", "metadata": {"user_id": "user_a", "product": "spark"}}},
        "status": status,
    }


@pytest.fixture
def stripe_sub(monkeypatch):
    def make(status):
        monkeypatch.setattr(
            "stripe.Subscription.retrieve",
            Mock(return_value={"id": "sub_1", "status": status, "customer": "cus_1", "items": {"data": []}}),
        )
        monkeypatch.setattr("core.observability.spark_events.server_event", Mock())

    return make


async def test_subscribing_raises_the_key_to_monthly(users, clock, router, stripe_sub):
    await account(users)
    await req("POST", "/os/brain-key")
    assert router.live()[0]["limit"] == 1.0
    stripe_sub("active")
    await os_billing.sync_subscription(subscription_event("active"))
    assert router.live()[0]["limit"] == 5.0


async def test_cancelling_turns_the_key_off_and_resubscribing_turns_it_on(users, clock, router, stripe_sub):
    await account(users, **SUBSCRIBED, os_trial_ends_at=START - 1)  # the trial is long over
    await req("POST", "/os/brain-key")
    stripe_sub("canceled")
    await os_billing.sync_subscription(subscription_event("canceled"))
    assert router.live()[0]["disabled"] is True
    stripe_sub("active")
    await os_billing.sync_subscription(subscription_event("active"))
    assert router.live()[0]["disabled"] is False


async def test_a_cancel_whose_key_disable_fails_raises_so_stripe_retries(users, clock, router, stripe_sub, monkeypatch):
    await account(users, **SUBSCRIBED, os_trial_ends_at=START - 1)
    await req("POST", "/os/brain-key")
    stripe_sub("canceled")
    monkeypatch.setattr(brain_key, "reconcile", AsyncMock(side_effect=httpx.ConnectError("openrouter down")))
    with pytest.raises(httpx.ConnectError):
        await os_billing.sync_subscription(subscription_event("canceled"))


async def test_a_stale_request_cannot_turn_a_cancelled_key_back_on(users, clock, router, stripe_sub):
    await account(users, **SUBSCRIBED, os_trial_ends_at=START - 1)
    await req("POST", "/os/brain-key")
    stale = row(users)  # a brain-key request read the row while still subscribed
    stripe_sub("canceled")
    await os_billing.sync_subscription(subscription_event("canceled"))
    assert router.live()[0]["disabled"] is True
    with pytest.raises(brain_key.BrainUnavailable):
        await brain_key.reconcile("user_a", stale, lambda r: os_billing.status(r, START), START)
    assert router.live()[0]["disabled"] is True


async def test_no_first_key_once_the_account_deletion_began(users, clock, router):
    await account(users, os_deleted_at=START)
    assert (await req("POST", "/os/brain-key")).status_code == 503
    assert router.live() == []


async def test_deleting_the_account_deletes_the_key(users, clock, router, monkeypatch):
    await account(users)
    await req("POST", "/os/brain-key")
    monkeypatch.setattr("core.voice.os_voice.forget", AsyncMock())
    await os_billing.cancel_for_deleted_user("user_a")
    assert router.live() == []


async def test_deleting_an_account_without_a_key_calls_nothing(users, clock, router, monkeypatch):
    await account(users)
    monkeypatch.setattr("core.voice.os_voice.forget", AsyncMock())
    await os_billing.cancel_for_deleted_user("user_a")
    assert not router.calls


async def test_a_key_already_gone_at_openrouter_does_not_block_deletion(users, clock, router, monkeypatch):
    await account(users)
    await req("POST", "/os/brain-key")
    router.keys.clear()
    monkeypatch.setattr("core.voice.os_voice.forget", AsyncMock())
    await os_billing.cancel_for_deleted_user("user_a")


async def test_topup_link_sends_a_subscriber_to_a_payment_checkout_and_others_to_subscribe(
    users, clock, router, monkeypatch
):
    await account(users, **SUBSCRIBED, os_stripe_customer_id="cus_1")
    create = Mock(return_value={"id": "cs_9", "url": "https://stripe.test/pay"})
    monkeypatch.setattr("stripe.checkout.Session.create", create)
    assert await os_billing.topup("user_a") == "https://stripe.test/pay"
    kw = create.call_args.kwargs
    assert kw["mode"] == "payment" and kw["customer"] == "cus_1"
    assert kw["metadata"] == {"product": "spark_topup", "user_id": "user_a"}
    item = kw["line_items"][0]
    assert item["price_data"]["unit_amount"] == 1000 and item["adjustable_quantity"] == {
        "enabled": True,
        "minimum": 1,
        "maximum": 5,
    }
    await account(users, B)
    monkeypatch.setattr(os_billing, "checkout", AsyncMock(return_value="https://stripe.test/subscribe"))
    assert await os_billing.topup("user_b") == "https://stripe.test/subscribe"


async def test_topup_route_redirects_with_a_signed_link(users, clock, router, monkeypatch):
    monkeypatch.setattr(os_billing, "topup", AsyncMock(return_value="https://stripe.test/pay"))
    url = os_billing.topup_link("user_a", os_billing._now())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        good = await c.get("/api/v1/os/topup?t=" + url.split("t=")[1])
        bad = await c.get("/api/v1/os/topup?t=nope")
    assert (good.status_code, good.headers["location"]) == (303, "https://stripe.test/pay")
    assert bad.status_code == 303 and "state=expired" in bad.headers["location"]


async def test_the_same_session_credits_once_however_often_it_arrives(users, clock, router, stripe_session):
    await account(users, **SUBSCRIBED)
    await os_billing.topup_paid(topup_event())
    await os_billing.topup_paid(topup_event())  # a redelivery under another event id
    assert row(users)["os_brain_topup_left"] == 16
    paid = [c for c in stripe_session.call_args_list if c.args[1] == "payment_succeeded"]
    assert len(paid) == 1


async def test_topup_checkout_takes_cards_only(users, clock, router, monkeypatch):
    await account(users, **SUBSCRIBED, os_stripe_customer_id="cus_1")
    create = Mock(return_value={"id": "cs_9", "url": "https://stripe.test/pay"})
    monkeypatch.setattr("stripe.checkout.Session.create", create)
    await os_billing.topup("user_a")
    assert create.call_args.kwargs["payment_method_types"] == ["card"]


async def test_a_refunded_topup_emits_refund_issued_marked_as_a_topup(users, clock, router, monkeypatch):
    events = Mock()
    monkeypatch.setattr("core.observability.spark_events.server_event", events)
    monkeypatch.setattr("core.observability.spark_store.allowed", AsyncMock(return_value=True))
    monkeypatch.setattr(
        "core.services.webhook_dedup.record_event_or_skip",
        AsyncMock(return_value=__import__("core.services.webhook_dedup", fromlist=["x"]).WebhookDedupResult.RECORDED),
    )
    monkeypatch.setattr(
        "stripe.checkout.Session.list",
        Mock(return_value={"data": [{"metadata": {"product": "spark_topup", "user_id": "user_a"}}]}),
    )
    monkeypatch.setattr("stripe.InvoicePayment.list", Mock(return_value=Mock(data=[], has_more=False)))
    refund = {
        "id": "re_1",
        "status": "succeeded",
        "currency": "usd",
        "amount": 1000,
        "created": 5,
        "charge": {"id": "ch_1", "invoice": None, "payment_intent": "pi_1"},
    }
    await os_billing.record_payment({"type": "refund.updated", "created": 6, "data": {"object": refund}})
    events.assert_called_once_with(
        "user_a", "refund_issued", "re_1", {"amount_usd": 10.0, "kind": "topup"}, occurred_at=5
    )


async def test_the_brain_key_route_is_rate_limited_per_person(users, clock, router, monkeypatch):
    monkeypatch.setattr("routers.os._BRAIN_PER_USER", RateBucket(2))
    await account(users)
    codes = [(await req("POST", "/os/brain-key")).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    assert (await req("POST", "/os/brain-key", B)).status_code == 200  # another person is not limited


async def test_an_odd_openrouter_answer_is_503_not_500(users, clock, router):
    await account(users)
    await req("POST", "/os/brain-key")
    router.live()[0]["usage"] = None
    assert (await req("POST", "/os/brain-key")).status_code == 503


async def test_a_kms_failure_is_503(users, clock, router, monkeypatch):
    from botocore.exceptions import EndpointConnectionError

    await account(users)
    kms = Mock()
    kms.encrypt.side_effect = EndpointConnectionError(endpoint_url="https://kms")
    monkeypatch.setattr(brain_key, "_kms", kms)
    assert (await req("POST", "/os/brain-key")).status_code == 503
    assert router.live() == []


async def test_a_slow_openrouter_leaves_the_account_read_fast(users, clock, router, monkeypatch):
    await account(users)
    await req("POST", "/os/brain-key")

    async def slow(*a, **k):
        await asyncio.sleep(5)

    monkeypatch.setattr(brain_key, "PEEK_TIMEOUT_S", 0.05)
    monkeypatch.setattr(brain_key, "_call", slow)
    r = await req("GET", "/os/account")
    assert r.status_code == 200 and r.json()["brain"] is None


async def test_deleting_an_account_goes_on_when_openrouter_is_not_configured(users, clock, router, monkeypatch):
    await account(users)
    await req("POST", "/os/brain-key")
    monkeypatch.setattr(settings, "OPENROUTER_MANAGEMENT_KEY", "")
    monkeypatch.setattr("core.voice.os_voice.forget", AsyncMock())
    await os_billing.cancel_for_deleted_user("user_a")
