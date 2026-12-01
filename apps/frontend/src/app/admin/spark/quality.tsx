import { Card } from "@/components/admin/Card";

import type { SparkQuality } from "../_lib/api";
import { kn, Table } from "./sections";

const labels: Readonly<Record<string, string>> = {
  mac: "Mac",
  windows: "Windows",
  chatgpt: "ChatGPT",
  claude: "Claude",
  unknown: "Unknown",
  auth: "Brain authentication failed",
  quota: "Brain usage quota reached",
  rate: "Brain rate limit reached",
  unreachable: "Brain unreachable",
  brain_timeout: "Brain timed out",
  signed_out: "Signed out of the brain",
  other: "Other",
  "permission.accessibility": "Accessibility permission missing",
  "permission.screenRecording": "Screen Recording permission missing",
  "permission.microphone": "Microphone permission missing",
  "permission.fullDiskAccess": "Full Disk Access missing",
  "permission.other": "Other permission issue",
  "brain.unavailable": "Brain unavailable",
  "voice.limit": "Voice limit reached",
  "voice.connection": "Voice connection issue",
  "hands.helper": "Full access helper issue",
  "disk.low": "Low disk space",
  dock: "Dock issue",
  daemon: "Background process issue",
  crash: "App crash",
  "automation.missed": "Automation missed",
  "automation.blocked": "Automation blocked",
  "automation.budget": "Automation budget reached",
  "automation.notifications": "Automation notification issue",
  "automation.watch": "Automation watch issue",
  "automation.failed": "Automation failed",
  "app.version": "App version issue",
  account: "Account issue",
};

const label = (key: string) => Object.hasOwn(labels, key) ? labels[key] : "Unrecognized";

function QualityTable({ title, head, rows }: { title: string; head: string[]; rows: React.ReactNode[][] }) {
  return (
    <Card title={title}>
      {rows.length ? <Table head={head} rows={rows} /> : (
        <p className="text-sm text-muted-foreground">Nothing in this period</p>
      )}
    </Card>
  );
}

export function Quality({ data, days }: { data: SparkQuality | null; days: number }) {
  return (
    <section aria-label="Quality metrics" className="space-y-6">
      <p className="text-sm text-muted-foreground">PostHog · Last {data?.days ?? days} days</p>
      {data ? (
        <>
          <p className="text-sm text-muted-foreground">
            Task success uses reported completions and failures from signed-in accounts, excluding tasks identified as
            automation. Brain is Unknown when the task outcome has no provider.
          </p>
          <div className="grid gap-6 lg:grid-cols-3">
            <QualityTable title="Task success by app version" head={["Version", "Completed / total"]}
              rows={data.by_version.map(({ key, success }) => [key === "unknown" ? label(key) : key, kn(success)])} />
            <QualityTable title="Task success by platform" head={["Platform", "Completed / total"]}
              rows={data.by_platform.map(({ key, success }) => [label(key), kn(success)])} />
            <QualityTable title="Task success by brain" head={["Brain", "Completed / total"]}
              rows={data.by_provider.map(({ key, success }) => [label(key), kn(success)])} />
          </div>
          <div className="grid gap-6 lg:grid-cols-2">
            <QualityTable title="Task failure reasons" head={["Reported reason", "Failures"]}
              rows={data.failed_reasons.map(({ key, count }) => [label(key), count])} />
            <QualityTable title="Problems raised" head={["Reported problem", "Reports"]}
              rows={data.problem_kinds.map(({ key, count }) => [label(key), count])} />
          </div>
          <p className="text-sm text-muted-foreground">
            Crash figures cover the last 30 days by reporting app version. Versions in use count people who opened or
            updated to each version in the selected period.
          </p>
          <div className="grid gap-6 lg:grid-cols-2">
            <QualityTable title="Reported crashes by app version (last 30 days)" head={["Version", "Platform", "People", "Crash reports"]}
              rows={data.crashes.map(({ version, platform, people, reports }) => [version === "unknown" ? label(version) : version, label(platform), people, reports])} />
            <QualityTable title="Versions in use" head={["Version", "Platform", "People"]}
              rows={data.versions.filter(({ people }) => people > 0).map(({ version, platform, people }) => [version === "unknown" ? label(version) : version, label(platform), people])} />
          </div>
        </>
      ) : <Card title="Quality"><p className="text-sm text-muted-foreground">Quality metrics are unavailable.</p></Card>}
    </section>
  );
}
