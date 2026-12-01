import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

// Merging to main must never deploy prod: only a person running the workflow does.
const yaml = readFileSync(join(__dirname, "../../../.github/workflows/deploy.yml"), "utf8");
const job = (name: string) => {
  const start = yaml.indexOf(`\n  ${name}:\n`);
  expect(start, `job ${name}`).toBeGreaterThan(-1);
  const rest = yaml.slice(start + 1);
  const next = rest.slice(1).search(/\n {2}\S/);
  return next === -1 ? rest : rest.slice(0, next + 1);
};

describe("deploy.yml", () => {
  it("deploys prod only on workflow_dispatch, after dev", () => {
    const prod = job("prod");
    expect(prod).toMatch(/^ {4}if: github\.event_name == 'workflow_dispatch'$/m);
    expect(prod).toMatch(/^ {4}needs: dev$/m);
    expect(prod).toContain("cdk deploy 'prod/*'");
    expect(prod).not.toContain("'dev/*'");
  });

  it("only starts the production deployment with two distinct configured test IDs", () => {
    const deploy = [...job("prod").matchAll(/^ {6}- run: (.*)((?:\n {10}[^\n]*)*)/gm)]
      .find(([step]) => step.includes("cdk deploy 'prod/*'"));
    expect(deploy).toBeDefined();
    const script = deploy![1] === "|" ? deploy![2] : deploy![1];
    const run = (ids: string) => spawnSync("bash", ["--noprofile", "--norc", "-e", "-o", "pipefail", "-c", `npx() { echo 'deploy started'; }\n${script}`], {
      env: { PATH: process.env.PATH, SPARK_ADDITIONAL_INTERNAL_USER_IDS_PROD: ids },
      encoding: "utf8",
    });

    const first = "user_" + "A".repeat(27);
    const second = "user_" + "b".repeat(27);
    for (const ids of ["", first, `${first},wrong`, `${first},${first}`, `${first},${second},${first}`]) {
      const result = run(ids);
      expect(result.status).not.toBe(0);
      expect(result.stdout).toBe("");
      expect(result.stderr.trim()).toBe("Configure SPARK_ADDITIONAL_INTERNAL_USER_IDS_PROD with two distinct Clerk user IDs.");
    }
    const result = run(`${first},${second}`);
    expect(result.status).toBe(0);
    expect(result.stdout.trim()).toBe("deploy started");
  });

  it("dev never deploys a prod stack", () => {
    const dev = job("dev");
    expect(dev).toContain("cdk deploy 'dev/*'");
    expect(dev).not.toContain("prod/");
  });

  it("only these two jobs exist, and runs queue instead of evicting each other", () => {
    const jobs = yaml.slice(yaml.indexOf("\njobs:\n"));
    expect([...jobs.matchAll(/^ {2}([A-Za-z0-9_-]+):$/gm)].map((m) => m[1])).toEqual(["dev", "prod"]);
    expect(yaml).toMatch(/group: lightbulb-deploy\n {2}cancel-in-progress: false\n {2}queue: max/);
  });
});
