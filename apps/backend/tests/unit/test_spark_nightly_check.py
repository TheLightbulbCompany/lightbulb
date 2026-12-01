import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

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
    from botocore.exceptions import ClientError

    monkeypatch.setenv("CHECK_SECRET_CLERK_ISSUER", "clerk")
    monkeypatch.setenv("CHECK_SECRET_STRIPE_SECRET_KEY", "stripe")
    monkeypatch.setenv("CHECK_SECRET_POSTHOG_PROJECT_API_KEY", "posthog")
    monkeypatch.delenv("CHECK_SECRET_OPENAI_ADMIN_KEY", raising=False)
    secrets = MagicMock()
    secrets.get_secret_value.side_effect = [
        {"SecretString": "https://example.clerk.accounts.dev"},
        ClientError({"Error": {"Code": "Unavailable", "Message": "private diagnostic"}}, "GetSecretValue"),
        {"SecretString": "test-value"},
    ]
    monkeypatch.setattr(spark_nightly_check.boto3, "client", MagicMock(return_value=secrets))

    loaded = spark_nightly_check.load_secrets()

    assert loaded == {
        "CLERK_ISSUER": "https://example.clerk.accounts.dev",
        "POSTHOG_PROJECT_API_KEY": "test-value",
    }
    assert "STRIPE_SECRET_KEY" in caplog.text
    assert "private diagnostic" not in caplog.text
