"""Spark's relay (the Cloudflare Worker in apps/relay): forgetting a person's devices there when their account goes.

Empty RELAY_URL (the relay not deployed yet): a no-op, as there is nothing there to forget."""

from urllib.parse import quote

import httpx

from core.config import settings

_TIMEOUT_S = 5.0


async def forget_user(user_id: str) -> None:
    """DELETE {RELAY_URL}/internal/users/{user_id} with the relay secret: the user's Durable Object closes their sockets
    and deletes their device rows. Idempotent. RAISES on anything but 204, or no answer."""
    if not settings.RELAY_URL:
        return
    if not settings.RELAY_SECRET:
        raise RuntimeError("relay.forget_user: RELAY_URL is set but RELAY_SECRET is not")
    # A Spark User-Agent: workers.dev's Browser Integrity Check refuses some default library ones (error 1010).
    headers = {"X-Relay-Secret": settings.RELAY_SECRET, "User-Agent": "Spark-backend"}
    async with httpx.AsyncClient(timeout=_TIMEOUT_S) as client:
        r = await client.delete(
            f"{settings.RELAY_URL.rstrip('/')}/internal/users/{quote(user_id, safe='')}", headers=headers
        )
    if r.status_code != 204:
        raise RuntimeError(f"relay.forget_user failed: http_{r.status_code}")
