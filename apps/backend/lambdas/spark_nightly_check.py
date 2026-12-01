"""Run the daily Spark reconciliation and publish one encrypted result per UTC day."""

import asyncio
import json
import logging
import os
from datetime import UTC, datetime

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger(__name__)
_SECRET_SETTINGS = ("STRIPE_SECRET_KEY", "POSTHOG_PROJECT_API_KEY", "OPENAI_ADMIN_KEY")
_AWS_CONFIG = Config(connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 1})


def load_secrets() -> dict[str, str]:
    client = boto3.client("secretsmanager", config=_AWS_CONFIG)
    values: dict[str, str] = {}
    for setting in _SECRET_SETTINGS:
        secret_name = os.environ.get(f"CHECK_SECRET_{setting}")
        if not secret_name:
            continue
        try:
            values[setting] = client.get_secret_value(SecretId=secret_name)["SecretString"]
        except (BotoCoreError, ClientError, KeyError) as exc:
            logger.warning("Nightly Spark check could not read %s: %s", setting, type(exc).__name__)
    return values


def _bounded_table(short_name: str):
    from core.dynamodb import table_name

    # An asyncio timeout cannot stop boto3's worker thread. Bound the socket and
    # retries so asyncio.run can finish draining its executor and publish the report.
    dynamodb = boto3.resource("dynamodb", config=_AWS_CONFIG)
    return dynamodb.Table(table_name(short_name))


async def read_account_rows() -> list[dict]:
    from core.services.ops.spark_accounts import account_rows

    return await account_rows(consistent=True, table=_bounded_table("users"))


async def read_voice_sessions(start: int, end: int) -> list[dict] | None:
    from core.services.ops.spark_checks import read_voice_session_rows

    return await read_voice_session_rows(start, end, table=_bounded_table("containers"))


async def run_checks(now: datetime) -> dict:
    from core.services.ops.spark_checks import run_checks as reconcile

    return await reconcile(now, read_account_rows=read_account_rows, read_voice_sessions=read_voice_sessions)


def configure_sources() -> None:
    # Core config also serves the web backend and requires an issuer at import.
    # This Lambda never calls Clerk. Use a reserved, non-routable domain locally.
    os.environ.setdefault("CLERK_ISSUER", "https://unused.invalid")
    from core.config import settings

    values = load_secrets()

    # Refresh the sources on warm invocations too, including a source becoming unavailable.
    for setting in _SECRET_SETTINGS:
        setattr(settings, setting, values.get(setting, ""))


def handler(event, context) -> None:
    configure_sources()
    result = asyncio.run(run_checks(datetime.now(UTC)))
    boto3.client("s3", config=_AWS_CONFIG).put_object(
        Bucket=os.environ["CHECK_BUCKET"],
        Key=f"data/checks/{result['day']}.json",
        Body=json.dumps(result, allow_nan=False).encode(),
        ContentType="application/json",
        ServerSideEncryption="aws:kms",
        SSEKMSKeyId=os.environ["CHECK_KMS_KEY_ARN"],
    )
