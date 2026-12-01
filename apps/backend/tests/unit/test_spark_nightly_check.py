import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from botocore.exceptions import ClientError, ReadTimeoutError

from core.dynamodb import table_name
from core.services.ops import spark_checks, spark_money

from lambdas import spark_nightly_check


def test_nightly_check_overwrites_utc_day_in_encrypted_s3(monkeypatch):
    s3 = MagicMock()
    monkeypatch.setenv("CHECK_BUCKET", "spark-store")
    monkeypatch.setenv("CHECK_KMS_KEY_ARN", "kms-key")
    monkeypatch.setattr(spark_nightly_check, "configure_sources", MagicMock())
    monkeypatch.setattr(spark_nightly_check.boto3, "client", MagicMock(return_value=s3))
    result = {"day": "2026-11-30", "ran_at": "2026-12-01T07:00:00+00:00", "checks": []}
    runner = AsyncMock(return_value=result)
    monkeypatch.setattr(spark_nightly_check, "run_checks", runner)

    spark_nightly_check.handler({}, None)
    spark_nightly_check.handler({}, None)

    assert runner.await_count == 2
    assert isinstance(runner.call_args.args[0], datetime)
    assert runner.call_args.args[0].tzinfo == UTC
    assert s3.put_object.call_count == 2
    for call in s3.put_object.call_args_list:
        assert call.kwargs == {
            "Bucket": "spark-store",
            "Key": "data/checks/2026-11-30.json",
            "Body": call.kwargs["Body"],
            "ContentType": "application/json",
            "ServerSideEncryption": "aws:kms",
            "SSEKMSKeyId": "kms-key",
        }
        assert json.loads(call.kwargs["Body"]) == result


def test_missing_source_is_disabled_and_its_error_is_redacted(monkeypatch, caplog):
    monkeypatch.delenv("CHECK_SECRET_CLERK_ISSUER", raising=False)
    monkeypatch.setenv("CHECK_SECRET_STRIPE_SECRET_KEY", "stripe")
    monkeypatch.setenv("CHECK_SECRET_POSTHOG_PROJECT_API_KEY", "posthog")
    monkeypatch.delenv("CHECK_SECRET_OPENAI_ADMIN_KEY", raising=False)
    secrets = MagicMock()
    secrets.get_secret_value.side_effect = [
        ClientError({"Error": {"Code": "Unavailable", "Message": "private diagnostic"}}, "GetSecretValue"),
        {"SecretString": "test-value"},
    ]
    monkeypatch.setattr(spark_nightly_check.boto3, "client", MagicMock(return_value=secrets))

    loaded = spark_nightly_check.load_secrets()

    assert loaded == {
        "POSTHOG_PROJECT_API_KEY": "test-value",
    }
    assert "STRIPE_SECRET_KEY" in caplog.text
    assert "private diagnostic" not in caplog.text


def test_stalled_dynamodb_scan_does_not_prevent_other_results(monkeypatch):
    s3 = MagicMock()
    scan = MagicMock(side_effect=ReadTimeoutError(endpoint_url="https://ddb.example"))
    dynamodb = MagicMock()
    dynamodb.Table.return_value.scan = scan
    create_resource = MagicMock(return_value=dynamodb)
    monkeypatch.setattr(spark_nightly_check.boto3, "resource", create_resource)
    monkeypatch.setattr(spark_nightly_check.boto3, "client", MagicMock(return_value=s3))
    monkeypatch.setattr(spark_nightly_check, "configure_sources", MagicMock())
    monkeypatch.setattr(spark_money, "stripe_facts", AsyncMock(return_value=None))
    monkeypatch.setattr(spark_money, "openai_costs", AsyncMock(return_value=None))

    async def query(sql):
        return [[0, 0]] if "explicit_dev" in sql else None

    monkeypatch.setattr(spark_checks.posthog_admin, "hogql", query)
    monkeypatch.setenv("CHECK_BUCKET", "spark-store")
    monkeypatch.setenv("CHECK_KMS_KEY_ARN", "kms-key")

    spark_nightly_check.handler({}, None)

    assert create_resource.call_count == 2
    for call in create_resource.call_args_list:
        config = call.kwargs["config"]
        assert config.connect_timeout <= 2
        assert config.read_timeout <= 3
        assert config.retries["total_max_attempts"] == 1
    assert {call.args[0] for call in dynamodb.Table.call_args_list} == {
        table_name("users"),
        table_name("containers"),
    }
    assert scan.call_args.kwargs["ConsistentRead"] is True
    s3.put_object.assert_called_once()
    checks = json.loads(s3.put_object.call_args.kwargs["Body"])["checks"]
    assert checks[0]["ok"] is None
    assert "DynamoDB unavailable" in checks[0]["detail"]
    assert checks[-1]["ok"] is True


def test_cold_lambda_config_can_boot_without_a_clerk_issuer():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os; "
            "from lambdas import spark_nightly_check as check; "
            "os.environ.pop('CLERK_ISSUER', None); "
            "check.load_secrets = dict; "
            "check.configure_sources()",
        ],
        cwd=Path(spark_nightly_check.__file__).parents[1],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
