import { auth } from "@clerk/nextjs/server";

import { Card } from "@/components/admin/Card";
import { ErrorBanner } from "@/components/admin/ErrorBanner";

import { getSpark } from "../_lib/api";
import { Header, type SparkTab } from "./header";
import { Money } from "./money";
import { Overview } from "./overview";
import { Usage } from "./usage";
import { DoersChart } from "./charts";
import { Channels, Cohorts, Funnel, Headline, Invites, People, Reliability, Setup, Signals, Sources } from "./sections";

export const dynamic = "force-dynamic";
// The backend may take up to 25 seconds (the first load after a query changes); the API gateway allows 30.
export const maxDuration = 60;

/** A section whose query failed shows a placeholder; the rest of the page still renders. */
function Section({ title, keys, off, children }: { title: string; keys: string[]; off: string[]; children: React.ReactNode }) {
  if (!keys.some((k) => off.includes(k))) return <>{children}</>;
  return (
    <Card title={title}>
      <div className="text-sm text-muted-foreground">couldn&apos;t load</div>
    </Card>
  );
}

type Query = Record<string, string | string[] | undefined>;

export default async function AdminSparkPage({ searchParams }: { searchParams?: Promise<Query> } = {}) {
  const query = await searchParams;
  const requestedTab = query?.tab;
  const tab: SparkTab =
    requestedTab === "usage" || requestedTab === "growth" || requestedTab === "money" || requestedTab === "quality"
      ? requestedTab
      : "overview";
  const days = query?.days === "30" ? 30 : query?.days === "90" ? 90 : 7;
  const team = query?.team === "1";
  const { getToken } = await auth();
  const token = await getToken();
  const env = token ? await getSpark(token, days, team) : null;
  const data = env?.data;
  const off = data?.unavailable ?? [];

  return (
    <div className="space-y-6">
      <Header tab={tab} days={days} team={team} generatedAt={data?.generated_at} activityThrough={data?.activity_through} />

      {!env || env.source_state !== "ok" ? (
        <ErrorBanner
          error={
            !env
              ? "Spark metrics read failed — nothing below is trustworthy."
              : `${env.source_state}: ${env.errors.map((e) => `${e.domain}: ${e.reason}`).join("; ") || "no detail"}.${data ? "" : " No figures are shown."}`
          }
        />
      ) : null}

      {data && (tab === "growth" || tab === "quality") ? (
        <p className="text-sm text-muted-foreground">These panels use their own reporting periods. The date range above applies to rolling Overview, Usage and Money metrics.</p>
      ) : null}

      {data?.truncated && (tab === "growth" || tab === "quality") ? (
        <p className="text-sm text-destructive">The install list reached 5,000 entries. Some older installs are missing from these metrics.</p>
      ) : null}

      {data && tab === "overview" ? (
        <Section title="Overview" keys={["overview"]} off={data.overview ? off : ["overview"]}>
          {data.overview ? <Overview data={data.overview} /> : null}
        </Section>
      ) : null}

      {data && tab === "growth" ? (
        <>
          <Section title="Headline" keys={["wad", "brain_unavailable_installs_24h"]} off={off}>
            <Headline data={data} />
          </Section>
          <div className="grid gap-6 xl:grid-cols-2">
            <Section title="Weekly Active Doers" keys={["wad"]} off={off}>
              <DoersChart data={data} />
            </Section>
            <Section title="Funnel" keys={["funnel", "downloads"]} off={off}>
              <Funnel data={data} />
            </Section>
          </div>
          <Section title="Install cohorts" keys={["cohorts"]} off={off}>
            <Cohorts data={data} />
          </Section>
          <Section title="Channels" keys={["channels"]} off={off}>
            <Channels data={data} />
          </Section>
          <Section title="People" keys={["people"]} off={off}>
            <People data={data} />
          </Section>
          <Section title="Invites" keys={["invites"]} off={off}>
            <Invites data={data} />
          </Section>
          <p className="text-sm text-muted-foreground">
            First launches include signed-out installs. A human task is a completed task outside automations.
            A Weekly Active Doer completes a human task on at least two UTC days. Activated in 24 hours means completing
            a human task within 24 hours of launch, for installs at least 24 hours old. Activated by day 7 means completing
            a human task on two or more days in the first week, for installs at least 7 days old. Week 4 retention counts
            activated installs with a human task on days 22–28 once the cohort is mature.
          </p>
        </>
      ) : null}

      {data && tab === "money" ? (
        data.money?.tiles ? (
          <Money data={data.money} days={days} team={team} />
        ) : (
          <Card title="Money">
            <p className="text-sm text-muted-foreground">Money metrics are unavailable.</p>
          </Card>
        )
      ) : null}

      {data && tab === "quality" ? (
        <>
          <Section title="Reliability" keys={["success"]} off={off}>
            <Reliability data={data} />
          </Section>
          <Section title="Signals" keys={["signals"]} off={off}>
            <Signals data={data} />
          </Section>
          <Section title="Setup" keys={["setup", "time_to_first_task"]} off={off}>
            <Setup data={data} />
          </Section>
          <Section title="Sources" keys={["heard_from"]} off={off}>
            <Sources data={data} />
          </Section>
        </>
      ) : null}

      {data && tab === "usage" ? (
        <Usage
          activity={off.includes("usage") ? null : data.usage ?? null}
          features={off.includes("signals") ? undefined : data.signals.features}
          providers={env.errors.some(({ domain }) => domain === "posthog:success_provider") ? undefined : data.success.by_provider}
        />
      ) : null}
    </div>
  );
}
