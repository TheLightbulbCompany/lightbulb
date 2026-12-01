import type { NightlyCheckName, NightlyChecks } from "../_lib/api";
import { LocalTime } from "./generated-time";

const labels = {
  "Paying people": { metric: "Paying people", source: "Stripe" },
  "Revenue yesterday": { metric: "Revenue", source: "Stripe", currency: true },
  "Voice cost yesterday": { metric: "Voice cost", source: "OpenAI", currency: true },
  "Voice seconds": { metric: "Voice seconds", source: "PostHog" },
  "Outside accounts": { metric: "Outside accounts", source: "PostHog" },
  "Dev leak": { metric: "Dev events in production", source: "Expected" },
} satisfies Record<NightlyCheckName, { metric: string; source: string; currency?: boolean }>;

const usd = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
const preciseUsd = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 8 });
const count = new Intl.NumberFormat("en-US", { maximumFractionDigits: 1 });
const percent = new Intl.NumberFormat("en-US", { style: "percent", maximumFractionDigits: 0 });

export function checksNeedAttention(report?: NightlyChecks) {
  return Boolean(report && (report.unavailable || report.stale || report.checks.some(({ ok }) => ok !== true)));
}

export function NightlyCheckMessages({ report }: { report: NightlyChecks }) {
  if (report.unavailable) return <li>The nightly check result is unavailable.</li>;
  if (!report.ran_at) return <li>The nightly check hasn&apos;t run yet.</li>;
  if (report.stale) return <li>The nightly check hasn&apos;t run since <LocalTime timestamp={report.ran_at} />.</li>;

  const problems = report.checks.filter(({ ok }) => ok !== true);
  if (!problems.length) return <li>All numbers match (checked <LocalTime timestamp={report.ran_at} />)</li>;

  return problems.map(({ name, ours, theirs, ok, explanation }) => {
    const label = labels[name];
    const format = "currency" in label
      ? (ours !== null && theirs !== null && ours !== theirs && usd.format(ours) === usd.format(theirs) ? preciseUsd : usd)
      : count;
    const difference = ours !== null && theirs && ours !== theirs
      ? ` (${percent.format(Math.abs(ours - theirs) / Math.abs(theirs))} apart)`
      : "";
    const comparison = ok === null || ours === null || theirs === null
      ? "comparison unavailable."
      : `${label.source} ${format.format(theirs)}, ours ${format.format(ours)}${difference}`;
    return (
      <li key={name}>
        {label.metric}: {comparison}
        {explanation ? <span className="block text-muted-foreground">{explanation}</span> : null}
      </li>
    );
  });
}
