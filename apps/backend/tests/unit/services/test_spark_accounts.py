from decimal import Decimal

import pytest

from core.config import settings
from core.services.ops import spark_accounts

NOW = 2_000


def row(user_id, **fields):
    return {
        "user_id": user_id,
        "os_created_at": Decimal(1_000),
        "os_trial_started_at": Decimal(1_000),
        "os_trial_ends_at": Decimal(3_000),
        **fields,
    }


@pytest.fixture
def scan(monkeypatch):
    def install(pages):
        class Users:
            def scan(self, **kwargs):
                calls.append(kwargs)
                page = pages[len(calls) - 1]
                if "ProjectionExpression" not in kwargs:
                    return page
                aliases = kwargs.get("ExpressionAttributeNames", {})
                fields = [aliases.get(name.strip(), name.strip()) for name in kwargs["ProjectionExpression"].split(",")]
                return page | {"Items": [{k: item[k] for k in fields if k in item} for item in page["Items"]]}

        def get_table(name):
            assert name == "users"
            return users

        users, calls = Users(), []
        monkeypatch.setattr(spark_accounts, "get_table", get_table)
        return calls

    return install


@pytest.mark.asyncio
@pytest.mark.parametrize("include_team", [False, True])
async def test_accounts_exclude_team_test_and_deleted(scan, monkeypatch, include_team):
    monkeypatch.setattr(settings, "SPARK_INTERNAL_USER_IDS", "user_example_team,user_example_deleted_test")
    monkeypatch.setattr(settings, "PLATFORM_ADMIN_USER_IDS", "user_example_admin")
    scan(
        [
            {
                "Items": [
                    row("user_example_team", email="team@example.test"),
                    row("user_example_admin", email="admin@example.test"),
                    row("user_example_deleted_test"),
                    row("user_example_e2e", email="e2e@TheLightbulb.Company"),
                    {"user_id": "user_example_deleted", "os_deleted_at": Decimal(1_500)},
                    {"user_id": "user_example_clerk_only", "created_at": Decimal(1_000)},
                    row("user_example_public", email="public@example.test"),
                ]
            }
        ]
    )

    expected = ["user_example_public"]
    if include_team:
        expected[:0] = ["user_example_team", "user_example_admin", "user_example_deleted_test", "user_example_e2e"]
    assert [account["user_id"] for account in await spark_accounts.accounts(NOW, include_team)] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subscription", "status", "paying"),
    [({}, "ended", False), ({"os_subscription_status": "active"}, "active", True)],
)
async def test_accounts_includes_recreated_account_without_a_second_trial(scan, subscription, status, paying):
    item = {
        "user_id": "user_example_recreated",
        "os_deleted_at": Decimal(1_000),
        "os_created_at": Decimal(1_500),
        "os_trial_ends_at": Decimal(1_500),
        **subscription,
    }
    scan([{"Items": [item]}])

    [recreated] = await spark_accounts.accounts(NOW)

    assert recreated["status"] == status
    assert recreated["trial_ends"] == 1_500
    assert recreated["paying"] is paying


@pytest.mark.asyncio
async def test_accounts_paginates(scan):
    first_key = {"user_id": "user_example_first"}
    second_key = {"user_id": "user_example_skipped"}
    calls = scan(
        [
            {"Items": [row("user_example_first")], "LastEvaluatedKey": first_key},
            {"Items": [], "LastEvaluatedKey": second_key},
            {"Items": [row("user_example_last")]},
        ]
    )

    result = await spark_accounts.accounts(NOW)

    assert [account["user_id"] for account in result] == ["user_example_first", "user_example_last"]
    assert [call.get("ExclusiveStartKey") for call in calls] == [None, first_key, second_key]
    assert all(call.get("ProjectionExpression") for call in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fields", "status", "trial_ends", "paying"),
    [
        ({}, "trial", 3_000, False),
        ({"os_trial_ends_at": Decimal(NOW)}, "ended", NOW, False),
        ({"os_trial_ends_at": None}, "ended", None, False),
        ({"os_voice_seconds": Decimal(7_200)}, "ended", 3_000, False),
        ({"os_voice_seconds": Decimal(7_200), "os_referrals": Decimal(1)}, "trial", 3_000, False),
        ({"os_voice_seconds": Decimal(7_200), "os_referral_days": Decimal(1)}, "trial", 3_000, False),
        ({"os_voice_seconds": Decimal(7_200), "os_invite_bonus_days": Decimal(1)}, "trial", 3_000, False),
        ({"os_subscription_status": "active", "os_trial_ends_at": None}, "active", None, True),
        ({"os_subscription_status": "past_due", "os_trial_ends_at": Decimal(NOW)}, "ended", NOW, True),
        ({"os_subscription_status": "trialing", "os_trial_ends_at": Decimal(NOW)}, "active", NOW, False),
    ],
)
async def test_accounts_exposes_paywall_status_and_billing_fact(scan, fields, status, trial_ends, paying):
    item = row("user_example_public", **fields)
    if item["os_trial_ends_at"] is None:
        del item["os_trial_ends_at"]
    scan([{"Items": [item]}])

    assert await spark_accounts.accounts(NOW) == [
        {
            "user_id": "user_example_public",
            "email": "",
            "created": 1_000,
            "status": status,
            "trial_ends": trial_ends,
            "voice_s": int(fields.get("os_voice_seconds", 0)),
            "paying": paying,
        }
    ]


@pytest.mark.asyncio
async def test_accounts_gives_an_unstarted_trial_its_full_deadline_and_earned_days(scan):
    item = {
        "user_id": "user_example_pending",
        "os_created_at": Decimal(1_000),
        "os_trial_ends_at": Decimal(605_800),
        "os_referral_days": Decimal(1),
        "os_invite_bonus_days": Decimal(1),
    }
    scan([{"Items": [item]}])

    [pending] = await spark_accounts.accounts(700_000)

    assert pending["status"] == "trial"
    assert pending["trial_ends"] == 1_477_600
    assert pending["paying"] is False


@pytest.mark.asyncio
async def test_accounts_team_paywall_exemption_does_not_count_as_paying(scan, monkeypatch):
    monkeypatch.setattr(settings, "SPARK_INTERNAL_USER_IDS", "user_example_team")
    scan([{"Items": [row("user_example_team", os_trial_ends_at=Decimal(NOW))]}])

    [team] = await spark_accounts.accounts(NOW, include_team=True)

    assert team["status"] == "active"
    assert team["paying"] is False
