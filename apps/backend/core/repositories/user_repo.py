"""User repository -- DynamoDB operations for the users table."""

import time

from botocore.exceptions import ClientError

from core.dynamodb import get_table, run_in_thread, utc_now_iso


def _get_table():
    return get_table("users")


async def get(user_id: str) -> dict | None:
    table = _get_table()
    response = await run_in_thread(table.get_item, Key={"user_id": user_id})
    return response.get("Item")


async def put(user_id: str, email: str | None = None) -> dict | None:
    """Persist a users-table row.

    ``email`` is optional; the Clerk ``user.created`` webhook supplies it.
    Writing an empty string would shadow Clerk's actual primary email
    in any future upsert, so we omit the attribute entirely when the
    caller has nothing to record.

    An UpdateItem that keeps every other attribute: a redelivered Clerk
    ``user.created`` must not drop the Spark account.
    """
    table = _get_table()
    sets, values = ["created_at = if_not_exists(created_at, :c)"], {":c": utc_now_iso()}
    if email:
        sets.append("email = :e")
        values[":e"] = email
    try:
        got = await run_in_thread(
            table.update_item,
            Key={"user_id": user_id},
            UpdateExpression="SET " + ", ".join(sets),
            ConditionExpression="attribute_not_exists(clerk_deleted)",
            ExpressionAttributeValues=values,
            ReturnValues="ALL_NEW",
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        return None  # A delayed user.created cannot restore a deleted Clerk identity.
    return got["Attributes"]


async def delete(user_id: str) -> None:
    """Replace the deleted Clerk identity with a durable, data-free revocation marker."""
    await run_in_thread(
        _get_table().put_item,
        Item={"user_id": user_id, "os_deleted_at": int(time.time()), "clerk_deleted": True},
    )
