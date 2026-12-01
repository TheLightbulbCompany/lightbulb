import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import * as cdk from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { LightbulbStage } from "../lib/lightbulb-stage";
import { HOSTED_ZONE_CONTEXT } from "./helpers";
import { SparkNightlyCheckStack } from "../lib/stacks/spark-nightly-check-stack";

const arn = (suffix: string) => ({ "Fn::Join": ["", ["arn:", { Ref: "AWS::Partition" }, suffix]] });

function build(openaiAdminReady: boolean) {
  const stack = new SparkNightlyCheckStack(new cdk.App(), "NightlyCheck", {
    env: { account: "123456789012", region: "us-east-1" },
    kmsKeyArn: "arn:aws:kms:us-east-1:123456789012:key/test",
    code: lambda.Code.fromInline("def handler(event, context): pass"),
    metricsEnvironment: { PLATFORM_ADMIN_USER_IDS: "admin", SPARK_INTERNAL_USER_IDS: "internal" },
    openaiAdminReady,
  });
  return Template.fromStack(stack);
}

test("the nightly Lambda runs daily and accesses only its result prefix and read sources", () => {
  const template = build(false);
  const [fn] = Object.keys(template.findResources("AWS::Lambda::Function"));
  template.resourceCountIs("AWS::Scheduler::Schedule", 1);
  template.hasResourceProperties("AWS::Scheduler::Schedule", {
    ScheduleExpression: "cron(0 7 * * ? *)",
    ScheduleExpressionTimezone: "UTC",
    FlexibleTimeWindow: { Mode: "OFF" },
    Target: { Arn: { "Fn::GetAtt": [fn, "Arn"] } },
  });
  template.hasResourceProperties("AWS::Lambda::Function", {
    Runtime: "python3.12",
    Architectures: ["arm64"],
    VpcConfig: Match.absent(),
    Environment: { Variables: Match.objectLike({
      DYNAMODB_TABLE_PREFIX: "lightbulb-prod-",
      PLATFORM_ADMIN_USER_IDS: "admin",
      SPARK_INTERNAL_USER_IDS: "internal",
      CHECK_SECRET_OPENAI_ADMIN_KEY: Match.absent(),
      CHECK_SECRET_CLERK_ISSUER: Match.absent(),
    }) },
  });
  const statements = Object.values(template.findResources("AWS::IAM::Policy"))
    .flatMap(policy => policy.Properties.PolicyDocument.Statement);
  expect(statements.filter(statement => String(statement.Action).includes("s3:"))).toEqual([
    expect.objectContaining({
      Action: "s3:PutObject",
      Resource: arn(":s3:::lightbulb-prod-spark-store/data/checks/*"),
    }),
  ]);
  expect(statements.filter(statement => String(statement.Action).includes("dynamodb:"))).toEqual([
    expect.objectContaining({
      Action: "dynamodb:Scan",
      Resource: [
        arn(":dynamodb:us-east-1:123456789012:table/lightbulb-prod-users"),
        arn(":dynamodb:us-east-1:123456789012:table/lightbulb-prod-containers"),
      ],
    }),
  ]);
  expect(statements.filter(statement => String(statement.Action).includes("secretsmanager:"))).toEqual([
    expect.objectContaining({
      Action: "secretsmanager:GetSecretValue",
      Resource: [
        arn(":secretsmanager:us-east-1:123456789012:secret:lightbulb/prod/stripe_secret_key-??????"),
        arn(":secretsmanager:us-east-1:123456789012:secret:lightbulb/prod/posthog_project_api_key-??????"),
      ],
    }),
  ]);
  expect(statements).toContainEqual({
    Action: "kms:Decrypt",
    Effect: "Allow",
    Resource: "arn:aws:kms:us-east-1:123456789012:key/test",
    Condition: { StringEquals: {
      "kms:ViaService": { "Fn::Join": ["", ["dynamodb.us-east-1.", { Ref: "AWS::URLSuffix" }]] },
      "kms:EncryptionContext:aws:dynamodb:tableName": ["lightbulb-prod-users", "lightbulb-prod-containers"],
      "kms:EncryptionContext:aws:dynamodb:subscriberId": "123456789012",
    } },
  });
  expect(statements).toContainEqual(expect.objectContaining({
    Action: "kms:GenerateDataKey",
    Condition: { StringEquals: {
      "kms:ViaService": { "Fn::Join": ["", ["s3.us-east-1.", { Ref: "AWS::URLSuffix" }]] },
      "kms:EncryptionContext:aws:s3:arn": arn(":s3:::lightbulb-prod-spark-store"),
    } },
  }));
});

test("the OpenAI admin secret is scoped to production when the source is ready", () => {
  const template = build(true);
  template.hasResourceProperties("AWS::Lambda::Function", {
    Environment: { Variables: Match.objectLike({
      CHECK_SECRET_OPENAI_ADMIN_KEY: "lightbulb/prod/openai_admin_key",
    }) },
  });
  template.hasResourceProperties("AWS::IAM::Policy", {
    PolicyDocument: { Statement: Match.arrayWith([Match.objectLike({
      Action: "secretsmanager:GetSecretValue",
      Resource: Match.arrayWith([
        arn(":secretsmanager:us-east-1:123456789012:secret:lightbulb/prod/openai_admin_key-??????"),
      ]),
    })]) },
  });
});

test("only the production stage owns a nightly check", () => {
  const app = new cdk.App({ context: HOSTED_ZONE_CONTEXT });
  const env = { account: "123456789012", region: "us-east-1" };
  const dev = new LightbulbStage(app, "dev", { env, environment: "dev" });
  const prod = new LightbulbStage(app, "prod", { env, environment: "prod" });

  expect(dev.node.children.some(child => child instanceof SparkNightlyCheckStack)).toBe(false);
  expect(prod.node.children.filter(child => child instanceof SparkNightlyCheckStack)).toHaveLength(1);
});


test("backend changes trigger the workflow that validates the Lambda ZIP", () => {
  const workflow = readFileSync(resolve(__dirname, "../../../.github/workflows/infra-ci.yml"), "utf8");
  expect(workflow).toContain('- "apps/backend/**"');
  expect(workflow).toContain("cdk synth");
});
