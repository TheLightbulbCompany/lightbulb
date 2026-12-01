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
_secret_settings = ("CLERK_ISSUER", "STRIPE_SECRET_KEY", "POSTHOG_PROJECT_API_KEY", "OPENAI_ADMIN_KEY")


def load_secrets() -> dict[str, str]:
    client = boto3.client(
        "secretsmanager", config=Config(connect_timeout=2, read_timeout=3, retries={"max_attempts": 1})
    )
    values: dict[str, str] = {}
    for setting in _secret_settings:
        secret_name = os.environ.get(f"CHECK_SECRET_{setting}")
        if not secret_name:
            continue
        try:
            values[setting] = client.get_secret_value(SecretId=secret_name)["SecretString"]
        except (BotoCoreError, ClientError, KeyError) as exc:
            logger.warning("Nightly Spark check could not read %s: %s", setting, type(exc).__name__)
    # Core settings are created on first import and require a valid issuer. The check
    # performs no Clerk calls. Fail explicitly if deployment configuration is missing.
    if not values.get("CLERK_ISSUER"):
        raise RuntimeError("Nightly Spark check requires the configured Clerk issuer")
    return values


async def run_checks(now: datetime) -> dict:
    from core.services.ops.spark_checks import run_checks as reconcile

    return await reconcile(now)


def configure_sources() -> None:
    values = load_secrets()
    os.environ["CLERK_ISSUER"] = values["CLERK_ISSUER"]
    from core.config import settings

    # Refresh the sources on warm invocations too, including a source becoming unavailable.
    for setting in _secret_settings[1:]:
        setattr(settings, setting, values.get(setting, ""))


def handler(event, context) -> None:
    configure_sources()
    result = asyncio.run(run_checks(datetime.now(UTC)))
    boto3.client("s3").put_object(
        Bucket=os.environ["CHECK_BUCKET"],
        Key=f"data/checks/{result['day']}.json",
        Body=json.dumps(result, allow_nan=False).encode(),
        ContentType="application/json",
        ServerSideEncryption="aws:kms",
        SSEKMSKeyId=os.environ["CHECK_KMS_KEY_ARN"],
    )
