"""Integration test: replayed Stripe webhooks are no-ops thanks to dedup."""

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, patch

import boto3
import pytest
import stripe
from moto import mock_aws

from core import dynamodb


@pytest.fixture
def dedup_table_and_settings(monkeypatch):
    """Provision a moto-mocked dedup table and point the Settings at it."""
    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        client.create_table(
            TableName="test-webhook-event-dedup",
            KeySchema=[{"AttributeName": "event_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "event_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        monkeypatch.setenv("WEBHOOK_DEDUP_TABLE", "test-webhook-event-dedup")
        yield


@pytest.fixture
def billing_users(dedup_table_and_settings, monkeypatch):
    resource = boto3.resource("dynamodb", region_name="us-east-1")
    table = resource.create_table(
        TableName=dynamodb.table_name("users"),
        KeySchema=[{"AttributeName": "user_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "user_id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    monkeypatch.setattr(dynamodb, "_dynamodb_resource", resource)
    return table


@pytest.mark.asyncio
async def test_replayed_stripe_webhook_processed_once(dedup_table_and_settings, async_client, monkeypatch):
    """Same event.id POSTed twice => underlying handler runs once."""

    fake_event = {
        "id": "evt_replay_test_1",
        "type": "customer.subscription.updated",
        "data": {
            "object": {
                "customer": "cus_x",
                "id": "sub_x",
                "status": "active",
                "items": {
                    "data": [
                        {
                            "id": "si_workspace",
                            "price": {
                                "id": "price_workspace_test",
                                "recurring": {"interval": "month"},
                            },
                        }
                    ]
                },
            }
        },
    }

    # Bypass Stripe signature verification — we're testing dedup, not auth.
    monkeypatch.setattr(
        "stripe.Webhook.construct_event",
        lambda body, sig, secret: fake_event,
    )

    # Spy on the Spark handler.
    handler = AsyncMock(return_value=None)
    with patch("routers.billing.os_billing.stripe_handler", return_value=handler):
        body = json.dumps(fake_event)
        first = await async_client.post(
            "/api/v1/billing/webhooks/stripe",
            content=body,
            headers={"stripe-signature": "ignored"},
        )
        second = await async_client.post(
            "/api/v1/billing/webhooks/stripe",
            content=body,
            headers={"stripe-signature": "ignored"},
        )

    assert first.status_code == 200
    assert second.status_code == 200
    assert handler.await_count == 1, f"Expected 1 handler run, got {handler.await_count}"


@pytest.mark.asyncio
@pytest.mark.parametrize("account", [{}, None, {"os_analytics_off": True}, {"os_deleted_at": 1795999900}])
async def test_paid_spark_invoice_replay_honors_consent(billing_users, async_client, monkeypatch, account):
    if account is not None:
        billing_users.put_item(Item={"user_id": "user_test", **account})
    event = {
        "id": "evt_spark_paid",
        "type": "invoice.paid",
        "created": 1796000000,
        "data": {
            "object": {
                "id": "in_spark",
                "currency": "usd",
                "amount_paid": 2000,
                "status_transitions": {"paid_at": 1795999998},
                "parent": {
                    "type": "subscription_details",
                    "subscription_details": {
                        "subscription": "sub_spark",
                        "metadata": {"product": "spark", "user_id": "user_test"},
                    },
                },
            },
        },
    }
    monkeypatch.setattr("stripe.Webhook.construct_event", lambda *_: stripe.Event.construct_from(event, "test"))
    client = Mock()
    monkeypatch.setattr("core.observability.product_analytics._client_or_none", lambda: client)

    for _ in range(2):
        response = await async_client.post("/api/v1/billing/webhooks/stripe", json=event)
        assert response.status_code == 200

    if account != {}:
        client.capture.assert_not_called()
        return
    assert client.capture.call_count == 1
    person, name, properties = client.capture.call_args.args
    assert (person, name) == ("user_test", "payment_succeeded")
    assert properties["amount_usd"] == 20.0
    assert properties["interval"] == "month"
    assert client.capture.call_args.kwargs["timestamp"] == datetime.fromtimestamp(1795999998, UTC)


@pytest.mark.asyncio
@pytest.mark.parametrize("invoice_reference", [{"payment_intent": "pi_spark"}, {"invoice": "in_spark"}])
async def test_partial_refunds_emit_each_stripe_refund_once_out_of_order(
    billing_users, async_client, monkeypatch, invoice_reference
):
    billing_users.put_item(Item={"user_id": "user_test"})

    def stripe_list(data):
        return stripe.ListObject.construct_from({"object": "list", "data": data, "has_more": False}, "test")

    monkeypatch.setattr(
        "stripe.Webhook.construct_event", lambda body, *_: stripe.Event.construct_from(json.loads(body), "test")
    )
    lookup = Mock(return_value=stripe_list([{"invoice": "in_spark"}]))
    monkeypatch.setattr("stripe.InvoicePayment.list", lookup)
    monkeypatch.setattr(
        "stripe.Invoice.retrieve",
        Mock(
            return_value={
                "id": "in_spark",
                "parent": {"subscription_details": {"metadata": {"product": "spark", "user_id": "user_test"}}},
            }
        ),
    )
    monkeypatch.setattr(
        "stripe.Refund.list",
        Mock(
            return_value=stripe_list(
                [
                    {
                        "id": "re_second",
                        "amount": 1250,
                        "currency": "usd",
                        "status": "succeeded",
                        "created": 1796000010,
                    },
                    {"id": "re_first", "amount": 500, "currency": "usd", "status": "succeeded", "created": 1796000000},
                    {"id": "re_failed", "amount": 100, "currency": "usd", "status": "failed", "created": 1796000000},
                ]
            )
        ),
    )
    client = Mock()
    monkeypatch.setattr("core.observability.product_analytics._client_or_none", lambda: client)

    for identifier, created, cumulative in [
        ("evt_second", 1796000010, 1750),
        ("evt_first", 1796000000, 500),
        ("evt_second", 1796000010, 1750),
    ]:
        event = {
            "id": identifier,
            "type": "charge.refunded",
            "created": created,
            "data": {
                "object": {
                    "id": "ch_spark",
                    "currency": "usd",
                    **invoice_reference,
                    "amount_refunded": cumulative,
                }
            },
        }
        response = await async_client.post("/api/v1/billing/webhooks/stripe", json=event)
        assert response.status_code == 200

    captures = client.capture.call_args_list
    assert [(person, name, props["amount_usd"]) for person, name, props in (call.args for call in captures)] == [
        ("user_test", "refund_issued", 12.5),
        ("user_test", "refund_issued", 5.0),
    ]
    assert len({call.kwargs["uuid"] for call in captures}) == 2
    assert [call.kwargs["timestamp"] for call in captures] == [
        datetime.fromtimestamp(1796000010, UTC),
        datetime.fromtimestamp(1796000000, UTC),
    ]
    if "invoice" in invoice_reference:
        lookup.assert_not_called()
    else:
        assert lookup.call_count == 2
        assert lookup.call_args.kwargs["payment"] == {"type": "payment_intent", "payment_intent": "pi_spark"}


@pytest.mark.asyncio
@pytest.mark.parametrize("consent", ["on", "off", "transient_error"])
async def test_refund_update_records_settled_pending_refund_once(billing_users, async_client, monkeypatch, consent):
    billing_users.put_item(Item={"user_id": "user_test", "os_analytics_off": consent == "off"})
    charge = {"id": "ch_spark", "invoice": "in_spark"}
    refund = {"id": "re_pending", "currency": "usd", "amount": 525, "created": 1796000000, "charge": charge["id"]}
    pending = refund | {"status": "pending"}
    settled = refund | {"status": "succeeded"}

    def refund_list(obj):
        return stripe.ListObject.construct_from({"object": "list", "data": [obj], "has_more": False}, "test")

    monkeypatch.setattr(
        "stripe.Webhook.construct_event", lambda body, *_: stripe.Event.construct_from(json.loads(body), "test")
    )
    monkeypatch.setattr("stripe.Charge.retrieve", Mock(return_value=charge))
    monkeypatch.setattr(
        "stripe.Invoice.retrieve",
        Mock(return_value={"subscription_details": {"metadata": {"product": "spark", "user_id": "user_test"}}}),
    )
    monkeypatch.setattr("stripe.Refund.list", Mock(side_effect=[refund_list(pending), refund_list(settled)]))
    client = Mock()
    monkeypatch.setattr("core.observability.product_analytics._client_or_none", lambda: client)

    async def deliver(identifier, kind, obj):
        response = await async_client.post(
            "/api/v1/billing/webhooks/stripe",
            json={"id": identifier, "type": kind, "created": 1796000010, "data": {"object": obj}},
        )
        assert response.status_code == 200

    await deliver("evt_charge_pending", "charge.refunded", charge)
    await deliver("evt_refund_pending", "refund.updated", pending)
    client.capture.assert_not_called()

    if consent == "transient_error":
        monkeypatch.setattr(
            "core.observability.spark_store.get_table",
            Mock(side_effect=[RuntimeError("temporary DynamoDB read failure"), billing_users]),
        )
    await deliver("evt_refund_settled", "refund.updated", settled)
    assert client.capture.call_count == (1 if consent == "on" else 0)

    await deliver("evt_charge_settled", "charge.refunded", charge)
    assert client.capture.call_count == (0 if consent == "off" else 1)
    if consent != "off":
        person, name, props = client.capture.call_args.args
        assert (person, name, props["amount_usd"]) == ("user_test", "refund_issued", 5.25)
