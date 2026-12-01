"""Spark payment analytics through the Stripe event dispatcher."""

from unittest.mock import AsyncMock, Mock

import boto3
import pytest
from moto import mock_aws

from core import dynamodb
from core.config import settings
from core.services import os_billing


def payment_event(kind: str, obj: dict) -> dict:
    return {"id": "evt_test", "type": kind, "created": 1796000000, "data": {"object": obj}}


@pytest.fixture
def capture(monkeypatch):
    monkeypatch.setattr("core.observability.spark_store.allowed", AsyncMock(return_value=True))
    capture = Mock()
    monkeypatch.setattr("core.observability.spark_events.server_event", capture)
    return capture


@pytest.mark.asyncio
async def test_failed_payment_uses_spark_invoice_line_metadata(capture):
    event = payment_event(
        "invoice.payment_failed",
        {
            "id": "in_failed",
            "currency": "usd",
            "amount_due": 2300,
            "amount_remaining": 1200,
            "lines": {"data": [{"metadata": {"product": "spark", "user_id": "user_test"}}]},
        },
    )
    handler = os_billing.stripe_handler(event)
    assert handler is os_billing.record_payment
    await handler(event)
    capture.assert_called_once_with(
        "user_test", "payment_failed", "evt_test", {"amount_usd": 12.0}, occurred_at=1796000000
    )


def test_invoice_for_another_product_has_no_handler():
    event = payment_event(
        "invoice.paid",
        {
            "id": "in_other",
            "metadata": {"product": "spark", "user_id": "user_test"},
            "parent": {
                "subscription_details": {
                    "subscription": "sub_other",
                    "metadata": {"product": "other", "user_id": "user_test"},
                }
            },
        },
    )
    assert os_billing.stripe_handler(event) is None


@pytest.mark.asyncio
async def test_paid_invoice_resolves_metadata_from_its_subscription(monkeypatch, capture):
    retrieve = Mock(return_value={"metadata": {"product": "spark", "user_id": "user_from_sub"}})
    monkeypatch.setattr("stripe.Subscription.retrieve", retrieve)
    event = payment_event(
        "invoice.paid",
        {
            "id": "in_legacy",
            "currency": "usd",
            "amount_paid": 2000,
            "subscription": "sub_spark",
            "lines": {"data": [{"metadata": {"product": "spark", "user_id": "user_from_line"}}]},
        },
    )

    handler = os_billing.stripe_handler(event)
    assert handler is os_billing.record_payment
    await handler(event)

    capture.assert_called_once_with(
        "user_from_sub",
        "payment_succeeded",
        "in_legacy",
        {"amount_usd": 20.0, "interval": "month"},
        occurred_at=1796000000,
    )


@pytest.mark.asyncio
async def test_checkout_adds_posthog_person_to_new_stripe_customer(monkeypatch):
    monkeypatch.setattr(settings, "STRIPE_SPARK_PRICE_ID", "price_spark_test")
    create_customer = Mock(return_value={"id": "cus_spark"})
    monkeypatch.setattr("stripe.Customer.create", create_customer)
    monkeypatch.setattr("stripe.Subscription.list", Mock(return_value={"data": []}))
    monkeypatch.setattr(
        "stripe.checkout.Session.create", Mock(return_value={"id": "cs_spark", "url": "https://checkout.example"})
    )
    with mock_aws():
        resource = boto3.resource("dynamodb", region_name="us-east-1")
        users = resource.create_table(
            TableName=dynamodb.table_name("users"),
            KeySchema=[{"AttributeName": "user_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "user_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        monkeypatch.setattr(dynamodb, "_dynamodb_resource", resource)
        users.put_item(Item={"user_id": "user_test", "os_trial_ends_at": 1796000000})
        assert await os_billing.checkout("user_test") == "https://checkout.example"

    assert create_customer.call_args.kwargs["metadata"] == {
        "user_id": "user_test",
        "posthog_person_distinct_id": "user_test",
    }


@pytest.mark.asyncio
async def test_refunded_charge_for_another_product_sends_no_event(monkeypatch, capture):
    monkeypatch.setattr(
        "stripe.Invoice.retrieve",
        Mock(return_value={"subscription_details": {"metadata": {"product": "other", "user_id": "user_test"}}}),
    )
    list_refunds = Mock()
    monkeypatch.setattr("stripe.Refund.list", list_refunds)
    event = payment_event("charge.refunded", {"id": "ch_other", "invoice": "in_other"})

    handler = os_billing.stripe_handler(event)
    await handler(event)
    list_refunds.assert_not_called()
    capture.assert_not_called()
