import { execFileSync } from "node:child_process";
import { cpSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import * as cdk from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import * as scheduler from "aws-cdk-lib/aws-scheduler";
import * as targets from "aws-cdk-lib/aws-scheduler-targets";
import { Construct } from "constructs";
import { sparkStoreNames, tableName, tablePrefix } from "../table-names";

interface SparkNightlyCheckStackProps extends cdk.StackProps {
  kmsKeyArn: string;
  metricsEnvironment: Record<string, string>;
  openaiAdminReady: boolean;
  code?: lambda.Code;
}

const backend = resolve(__dirname, "../../../backend");

function reconciliationCode(): lambda.Code {
  return lambda.Code.fromAsset(backend, {
    // Native wheels and copied sources are deterministic. Fingerprint the packaged
    // output so changes to the local bundler also change the deployed asset.
    assetHashType: cdk.AssetHashType.OUTPUT,
    bundling: {
      image: lambda.Runtime.PYTHON_3_12.bundlingImage,
      local: {
        tryBundle(outputDir) {
          const scratch = mkdtempSync(join(tmpdir(), "spark-check-"));
          try {
            const requirements = join(scratch, "requirements.txt");
            execFileSync("uv", [
              "export", "--frozen", "--no-dev", "--no-emit-project", "--output-file", requirements,
            ], { cwd: backend, stdio: "pipe" });
            execFileSync("uv", [
              "pip", "install", "--python-version", "3.12", "--python-platform", "aarch64-manylinux_2_34",
              "--only-binary", ":all:", "--require-hashes", "--target", outputDir, "-r", requirements,
            ], { cwd: backend, stdio: "pipe" });
            for (const directory of ["core", "lambdas"]) {
              cpSync(join(backend, directory), join(outputDir, directory), {
                recursive: true,
                filter: path => !path.endsWith("/__pycache__"),
              });
            }
          } finally {
            rmSync(scratch, { recursive: true, force: true });
          }
          return true;
        },
      },
    },
  });
}

export class SparkNightlyCheckStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: SparkNightlyCheckStackProps) {
    super(scope, id, props);
    const bucket = sparkStoreNames("prod").bucket;
    const bucketArn = `arn:${this.partition}:s3:::${bucket}`;
    const secretNames: Record<string, string> = {
      CHECK_SECRET_STRIPE_SECRET_KEY: "lightbulb/prod/stripe_secret_key",
      CHECK_SECRET_POSTHOG_PROJECT_API_KEY: "lightbulb/prod/posthog_project_api_key",
    };
    if (props.openaiAdminReady) {
      secretNames.CHECK_SECRET_OPENAI_ADMIN_KEY = "lightbulb/prod/openai_admin_key";
    }
    const secretArns = Object.values(secretNames).map(name =>
      this.formatArn({ service: "secretsmanager", resource: "secret", resourceName: `${name}-??????`, arnFormat: cdk.ArnFormat.COLON_RESOURCE_NAME }),
    );
    const check = new lambda.Function(this, "Check", {
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      handler: "lambdas.spark_nightly_check.handler",
      code: props.code ?? reconciliationCode(),
      memorySize: 256,
      timeout: cdk.Duration.seconds(60),
      retryAttempts: 1,
      maxEventAge: cdk.Duration.hours(1),
      logGroup: new logs.LogGroup(this, "CheckLogs", { retention: logs.RetentionDays.TWO_WEEKS }),
      environment: {
        ENVIRONMENT: "prod",
        DYNAMODB_TABLE_PREFIX: tablePrefix("prod"),
        CHECK_BUCKET: bucket,
        CHECK_KMS_KEY_ARN: props.kmsKeyArn,
        ...props.metricsEnvironment,
        ...secretNames,
      },
    });
    const tables = ["users", "containers"].map(name => tableName("prod", name));
    for (const statement of [
      new iam.PolicyStatement({
        actions: ["s3:PutObject"],
        resources: [`${bucketArn}/data/checks/*`],
      }),
      new iam.PolicyStatement({
        actions: ["dynamodb:Scan"],
        resources: tables.map(name =>
          this.formatArn({ service: "dynamodb", resource: "table", resourceName: name }),
        ),
      }),
      new iam.PolicyStatement({
        actions: ["secretsmanager:GetSecretValue"],
        resources: secretArns,
      }),
      new iam.PolicyStatement({
        actions: ["kms:Decrypt"],
        resources: [props.kmsKeyArn],
        conditions: {
          StringEquals: { "kms:ViaService": `secretsmanager.${this.region}.${this.urlSuffix}` },
          StringLike: { "kms:EncryptionContext:SecretARN": secretArns },
        },
      }),
      new iam.PolicyStatement({
        actions: ["kms:Decrypt"],
        resources: [props.kmsKeyArn],
        // DynamoDB decrypts customer-managed table keys on behalf of the reader.
        conditions: { StringEquals: {
          "kms:ViaService": `dynamodb.${this.region}.${this.urlSuffix}`,
          "kms:EncryptionContext:aws:dynamodb:tableName": tables,
          "kms:EncryptionContext:aws:dynamodb:subscriberId": this.account,
        } },
      }),
      new iam.PolicyStatement({
        actions: ["kms:GenerateDataKey"],
        resources: [props.kmsKeyArn],
        // S3 Bucket Keys use the bucket ARN; the PutObject statement restricts the object prefix.
        conditions: { StringEquals: {
          "kms:ViaService": `s3.${this.region}.${this.urlSuffix}`,
          "kms:EncryptionContext:aws:s3:arn": bucketArn,
        } },
      }),
    ]) {
      check.addToRolePolicy(statement);
    }

    new scheduler.Schedule(this, "Daily", {
      schedule: scheduler.ScheduleExpression.cron({ minute: "0", hour: "7", timeZone: cdk.TimeZone.of("UTC") }),
      target: new targets.LambdaInvoke(check, { retryAttempts: 1, maxEventAge: cdk.Duration.hours(1) }),
    });
  }
}
