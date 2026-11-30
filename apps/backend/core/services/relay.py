"""Spark's relay (the Cloudflare Worker in apps/relay): forgetting a person's devices there when their account goes.

Empty RELAY_URL (the relay not deployed yet): a no-op, as there is nothing there to forget. The relay being down never
blocks an account deletion: it holds only push tokens and sealed envelopes, so a failure is logged and skipped."""

import logging
from urllib.parse import quote

import httpx

from core.config import settings

logger = logging.getLogger(__name__)
_TIMEOUT_S = 5.0


async def forget_user(user_id: str) -> bool:
    """DELETE {RELAY_URL}/internal/users/{user_id} with the relay secret: the user's Durable Object closes their sockets
    and deletes their device rows. Idempotent. Never raises: a failure is logged (no ids, no secret) and returns False; the
    Clerk `user.deleted` webhook fails on it so Svix retries, the in-app delete ignores it."""
    if not settings.RELAY_URL:
        return True
    # A Spark User-Agent: workers.dev's Browser Integrity Check refuses some default library ones (error 1010).
    headers = {"X-Relay-Secret": settings.RELAY_SECRET, "User-Agent": "Spark-backend"}
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_S) as client:
            r = await client.delete(
                f"{settings.RELAY_URL.rstrip('/')}/internal/users/{quote(user_id, safe='')}", headers=headers
            )
        if r.status_code != 204:
            logger.warning("relay.forget_user: relay answered http_%d", r.status_code)
            return False
    except httpx.HTTPError as e:
        logger.warning("relay.forget_user: relay not reached: %s", type(e).__name__)
        return False
    return True
