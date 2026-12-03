import * as cdk from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import * as kms from "aws-cdk-lib/aws-kms";
import { vi } from "vitest";
import { ContainerStack } from "../lib/stacks/container-stack";
import { NetworkStack } from "../lib/stacks/network-stack";
import { ServiceStack } from "../lib/stacks/service-stack";

/** A real ServiceStack wired to real upstream stacks, as lightbulb-stage.ts wires it. */
function buildServiceStack(environment: "dev" | "prod"): Template {
  const app = new cdk.App();
  const env = { account: "877352799272", region: "us-east-1" };
  const supportStack = new cdk.Stack(app, `Support-${environment}`, { env });
  const kmsKey = new kms.Key(supportStack, "KmsKey");
  const network = new NetworkStack(app, `Network-${environment}`, { env, environment });
  const container = new ContainerStack(app, `Container-${environment}`, { env, environment, vpc: network.vpc });
  const service = new ServiceStack(app, `Service-${environment}`, {
    env,
    environment,
    vpc: network.vpc,
    targetGroup: network.targetGroup,
    albSecurityGroup: network.albSecurityGroup,
    secretNames: {
      clerkIssuer: `lightbulb/${environment}/clerk_issuer`,
      clerkSecretKey: `lightbulb/${environment}/clerk_secret_key`,
      clerkWebhookSecret: `lightbulb/${environment}/clerk_webhook_secret`,
      stripeSecretKey: `lightbulb/${environment}/stripe_secret_key`,
      stripeWebhookSecret: `lightbulb/${environment}/stripe_webhook_secret`,
      posthogProjectApiKey: `lightbulb/${environment}/posthog_project_api_key`,
      paperclipServiceTokenKey: `lightbulb/${environment}/paperclip_service_token_key`,
      openaiApiKey: `lightbulb/${environment}/openai_api_key`,
      aiGatewayKey: `lightbulb/${environment}/ai_gateway_key`,
      openrouterManagementKey: `lightbulb/${environment}/openrouter_management_key`,
      apnsKey: `lightbulb/${environment}/apns_key`,
      relaySecret: `lightbulb/${environment}/relay_secret`,
    },
    kmsKeyArn: kmsKey.keyArn,
    cluster: container.cluster,
  });
  return Template.fromStack(service);
}

const SERVICE_TEMPLATE_DEV = buildServiceStack("dev");
const SERVICE_TEMPLATE_PROD = buildServiceStack("prod");

function backendContainer(template: Template): any {
  return Object.values(template.findResources("AWS::ECS::TaskDefinition"))
    .flatMap((td: any) => td.Properties.ContainerDefinitions)
    .find((c: any) => c.Name === "backend");
}

describe("ServiceStack — the Spark backend", () => {
  test.each([
    ["dev", SERVICE_TEMPLATE_DEV, 1],
    ["prod", SERVICE_TEMPLATE_PROD, 2],
  ] as const)("%s runs one backend service (%s tasks) on a public IP behind the ALB", (_env, template, count) => {
    template.resourceCountIs("AWS::ECS::Service", 1);
    template.hasResourceProperties("AWS::ECS::Service", {
      DesiredCount: count,
      NetworkConfiguration: { AwsvpcConfiguration: Match.objectLike({ AssignPublicIp: "ENABLED" }) },
      LoadBalancers: [Match.objectLike({ ContainerPort: 8000 })],
    });
    template.resourceCountIs("AWS::Lambda::Function", 0);
    template.resourceCountIs("AWS::StepFunctions::StateMachine", 0);
  });

  test.each([
    ["dev", SERVICE_TEMPLATE_DEV],
    ["prod", SERVICE_TEMPLATE_PROD],
  ] as const)("%s backend task can scan only its stage's users table", (env, template) => {
    const [taskDefinition] = Object.values(template.findResources("AWS::ECS::TaskDefinition"));
    const [taskRoleId] = taskDefinition.Properties.TaskRoleArn["Fn::GetAtt"];
    const scanStatements = ["AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"]
      .flatMap((type) => Object.values(template.findResources(type)))
      .filter(({ Properties }) => Properties.Roles?.some((role: { Ref?: string }) => role.Ref === taskRoleId))
      .flatMap(({ Properties }) => Properties.PolicyDocument.Statement)
      .filter(({ Action }) => [Action].flat().includes("dynamodb:Scan"));

    expect(scanStatements).toEqual([
      expect.objectContaining({
        Action: "dynamodb:Scan",
        Effect: "Allow",
        Resource: `arn:aws:dynamodb:us-east-1:877352799272:table/lightbulb-${env}-users`,
      }),
    ]);
  });

  test("only the production backend reads nightly results", () => {
    const policy = (template: Template) => Object.values(template.findResources("AWS::IAM::ManagedPolicy"))
      .find(({ Properties }) => Properties.ManagedPolicyName.endsWith("backend-spark-store"));
    const reads = (template: Template) => policy(template)?.Properties.PolicyDocument.Statement
      .filter(({ Action }: { Action: string }) => Action === "s3:GetObject")
      .flatMap(({ Resource }: { Resource: string | string[] }) => Resource);
    expect(reads(SERVICE_TEMPLATE_DEV)).toEqual(["arn:aws:s3:::lightbulb-dev-spark-store/data/traces/*"]);
    expect(reads(SERVICE_TEMPLATE_PROD)).toEqual([
      "arn:aws:s3:::lightbulb-prod-spark-store/data/traces/*",
      "arn:aws:s3:::lightbulb-prod-spark-store/data/checks/*",
    ]);
  });

  test("the backend gets exactly the Spark secrets", () => {
    const names = backendContainer(SERVICE_TEMPLATE_DEV).Secrets.map((s: any) => s.Name).sort();
    expect(names).toEqual(
      [
        "AI_GATEWAY_API_KEY",
        "APNS_KEY",
        "CLERK_ISSUER",
        "CLERK_SECRET_KEY",
        "CLERK_WEBHOOK_SECRET",
        "OPENAI_API_KEY",
        "OPENROUTER_MANAGEMENT_KEY",
        "PAPERCLIP_SERVICE_TOKEN_KEY",
        "POSTHOG_PROJECT_API_KEY",
        "RELAY_SECRET",
        "STRIPE_SECRET_KEY",
        "STRIPE_WEBHOOK_SECRET",
      ].sort(),
    );
  });

  test("only configured production can read Spark live voice costs", () => {
    vi.stubEnv("OPENAI_LIVE_PROJECT_ID", "proj_test_live");
    vi.stubEnv("OPENAI_LIVE_VOICE_LINE_ITEMS", '["voice, active","voice standby"]');
    vi.stubEnv("OPENAI_ADMIN_KEY_READY", "1");
    try {
      const provisioned = buildServiceStack("prod");
      const prod = backendContainer(provisioned);
      expect(prod.Environment).toEqual(expect.arrayContaining([
        { Name: "OPENAI_LIVE_PROJECT_ID", Value: "proj_test_live" },
        { Name: "OPENAI_LIVE_VOICE_LINE_ITEMS", Value: '["voice, active","voice standby"]' },
      ]));
      expect(prod.Secrets).toEqual(expect.arrayContaining([
        expect.objectContaining({ Name: "OPENAI_ADMIN_KEY" }),
        expect.objectContaining({ Name: "OPENAI_API_KEY" }),
      ]));
      provisioned.resourceCountIs("AWS::SecretsManager::Secret", 0);

      const secretArn = (suffix: string) => ({
        "Fn::Join": ["", [
          "arn:", { Ref: "AWS::Partition" },
          `:secretsmanager:us-east-1:877352799272:secret:lightbulb/prod/openai_admin_key${suffix}`,
        ]],
      });
      expect(prod.Secrets.find(({ Name }: { Name: string }) => Name === "OPENAI_ADMIN_KEY").ValueFrom)
        .toEqual(secretArn(""));
      const [taskDefinition] = Object.values(provisioned.findResources("AWS::ECS::TaskDefinition"));
      const [executionRoleId] = taskDefinition.Properties.ExecutionRoleArn["Fn::GetAtt"];
      const adminPolicies = Object.values(provisioned.findResources("AWS::IAM::Policy"))
        .filter(({ Properties }) => JSON.stringify(Properties.PolicyDocument).includes("openai_admin_key"));
      expect(adminPolicies).toHaveLength(1);
      expect(adminPolicies[0].Properties.Roles).toEqual([{ Ref: executionRoleId }]);
      const adminStatements = adminPolicies[0].Properties.PolicyDocument.Statement
        .filter(({ Resource }: { Resource: unknown }) => JSON.stringify(Resource).includes("openai_admin_key"));
      expect(adminStatements).toEqual([{
        Action: ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"],
        Effect: "Allow",
        Resource: secretArn("-??????"),
      }]);

      const dev = buildServiceStack("dev");
      vi.stubEnv("OPENAI_ADMIN_KEY_READY", "");
      const unprovisioned = buildServiceStack("prod");
      for (const template of [dev, unprovisioned]) {
        expect(backendContainer(template).Environment.map(({ Name }: { Name: string }) => Name))
          .not.toContain("OPENAI_LIVE_PROJECT_ID");
        expect(JSON.stringify(template.toJSON())).not.toContain("openai_admin_key");
        expect(backendContainer(template).Secrets.map(({ Name }: { Name: string }) => Name))
          .toContain("OPENAI_API_KEY");
      }
    } finally {
      vi.unstubAllEnvs();
    }
  });

  test("only production receives the PostHog ingestion key", () => {
    const key = (template: Template) => backendContainer(template).Environment.find(
      (entry: { Name: string }) => entry.Name === "POSTHOG_PROJECT_WRITE_KEY",
    )?.Value;
    expect(key(SERVICE_TEMPLATE_DEV) === "").toBe(true);
    expect(Boolean(key(SERVICE_TEMPLATE_PROD))).toBe(true);
  });

  test("the backend env carries the Spark settings", () => {
    const envNames = backendContainer(SERVICE_TEMPLATE_DEV).Environment.map((e: any) => e.Name);
    for (const name of [
      "PLATFORM_ADMIN_USER_IDS",
      "SPARK_INTERNAL_USER_IDS",
      "STRIPE_SPARK_PRICE_ID",
      "SPARK_TRANSCRIPTS_ENABLED",
      "SPARK_STORE_ENABLED",
      "SPARK_WORKLOG_SCOPE",
      "SPARK_MIN_VERSION_MAC",
      "SPARK_MIN_VERSION_WINDOWS",
      "WEBHOOK_DEDUP_TABLE",
      "PUBLIC_API_BASE",
      "APNS_TOPIC",
      "RELAY_URL",
    ]) {
      expect(envNames).toContain(name);
    }
  });

  test.each([["dev", SERVICE_TEMPLATE_DEV], ["prod", SERVICE_TEMPLATE_PROD]] as const)(
    "%s: phone alerts go to the iPhone app's topic, and the relay URL is a workers.dev origin or empty until it is deployed",
    (_env, template) => {
      const env = backendContainer(template).Environment;
      const value = (n: string) => env.find((e: any) => e.Name === n).Value;
      expect(value("APNS_TOPIC")).toBe("co.isol8.mobile");
      expect(value("RELAY_URL")).toMatch(new RegExp(`^(|https://spark-relay-${_env}\\.[a-z0-9-]+\\.workers\\.dev)$`));
    },
  );

  // Clerk: "explicitly set authorizedParties", the origins allowed to mint session tokens. The Windows app signs in from
  // its own page, served at <scheme>://renderer, so that origin is one of ours (the Mac's native tokens carry no origin).
  test.each([
    ["dev", SERVICE_TEMPLATE_DEV, "spark-dev://renderer", "spark://renderer"],
    ["prod", SERVICE_TEMPLATE_PROD, "spark://renderer", "spark-dev://renderer"],
  ] as const)("%s accepts sign-in tokens minted by its own desktop app's origin, and not the other flavour's", (_env, template, ours, theirs) => {
    const env = backendContainer(template).Environment;
    const parties: string[] = env.find((e: any) => e.Name === "CLERK_AUTHORIZED_PARTIES").Value.split(",");
    expect(parties).toContain(ours);
    expect(parties).not.toContain(theirs);
  });

  // Production rejects a token minted by an origin off the list (Clerk's documented check); dev only logs, because
  // Vercel preview deployments sign in from per-PR origins that no fixed list can name.
  test.each([
    ["dev", SERVICE_TEMPLATE_DEV, "audit"],
    ["prod", SERVICE_TEMPLATE_PROD, "enforce"],
  ] as const)("%s checks the sign-in token's origin in %s mode", (_env, template, mode) => {
    const env = backendContainer(template).Environment;
    expect(env.find((e: any) => e.Name === "CLERK_AZP_MODE").Value).toBe(mode);
  });

  test("production accepts no localhost origin", () => {
    const env = backendContainer(SERVICE_TEMPLATE_PROD).Environment;
    expect(env.find((e: any) => e.Name === "CLERK_AUTHORIZED_PARTIES").Value).not.toMatch(/localhost|127\.0\.0\.1/);
  });

  test.each([
    ["dev", SERVICE_TEMPLATE_DEV, "1"],
    ["prod", SERVICE_TEMPLATE_PROD, "1"],
  ] as const)("%s backend sets SPARK_STORE_ENABLED=%s and no SPARK_STORE_DELETES", (_env, template, value) => {
    const env = backendContainer(template).Environment;
    expect(env).toContainEqual({ Name: "SPARK_STORE_ENABLED", Value: value });
    expect(env.map((e: any) => e.Name)).not.toContain("SPARK_STORE_DELETES");
  });

  // The autocomplete routes are on in dev and production; "0" is the kill switch (both routes answer 404).
  test.each([
    ["dev", SERVICE_TEMPLATE_DEV, "1"],
    ["prod", SERVICE_TEMPLATE_PROD, "1"],
  ] as const)("%s backend sets SPARK_AUTOCOMPLETE_ENABLED=%s", (_env, template, value) => {
    expect(backendContainer(template).Environment).toContainEqual({ Name: "SPARK_AUTOCOMPLETE_ENABLED", Value: value });
  });

  test.each([
    ["dev", SERVICE_TEMPLATE_DEV, "512", "2048"],
    ["prod", SERVICE_TEMPLATE_PROD, "512", "1024"],
  ] as const)("%s task size is %s CPU / %s MiB", (_env, template, cpu, memory) => {
    template.hasResourceProperties("AWS::ECS::TaskDefinition", { Cpu: cpu, Memory: memory });
  });

  test("SparkStoreAccess: writes and deletes data, reads traces, lists only data", () => {
    const doc = Object.values(SERVICE_TEMPLATE_DEV.findResources("AWS::IAM::ManagedPolicy")).find(
      (r: any) => r.Properties.ManagedPolicyName === "lightbulb-dev-backend-spark-store",
    ) as any;
    expect(doc).toBeDefined();
    expect(JSON.stringify(doc.Properties.Roles)).toContain("TaskRole");
    const stmts = doc.Properties.PolicyDocument.Statement as any[];
    expect(stmts).toEqual([
      expect.objectContaining({
        Action: ["s3:PutObject", "s3:DeleteObject"],
        Resource: "arn:aws:s3:::lightbulb-dev-spark-store/data/*",
      }),
      expect.objectContaining({
        Action: "s3:GetObject",
        Resource: "arn:aws:s3:::lightbulb-dev-spark-store/data/traces/*",
      }),
      expect.objectContaining({
        Action: "s3:ListBucket",
        Resource: "arn:aws:s3:::lightbulb-dev-spark-store",
        Condition: { StringLike: { "s3:prefix": ["data/*"] } },
      }),
    ]);
  });

  test("the task role has no Firehose, Athena or Glue action anywhere", () => {
    const rendered = JSON.stringify(SERVICE_TEMPLATE_DEV.findResources("AWS::IAM::Policy")) +
      JSON.stringify(SERVICE_TEMPLATE_DEV.findResources("AWS::IAM::ManagedPolicy"));
    expect(rendered).not.toMatch(/"(firehose|athena|glue):/);
  });
});
