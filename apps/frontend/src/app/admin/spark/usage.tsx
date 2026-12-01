import { Card } from "@/components/admin/Card";

import type { SparkData, SparkQuality, Usage as UsageData } from "../_lib/api";
import { kn, Table } from "./sections";

const count = new Intl.NumberFormat("en-US");
const average = new Intl.NumberFormat("en-US", { maximumFractionDigits: 1 });
const percent = new Intl.NumberFormat("en-US", { style: "percent", maximumFractionDigits: 1 });

const weeklyTitle = "Weekly conversations";
const habitTitle = "Days a week people talk to Spark";
const hourTitle = "Conversations by hour (UTC)";

function HorizontalBars({ label, rows }: { label: string; rows: { label: string; value: number }[] }) {
  const max = Math.max(1, ...rows.map((row) => row.value));
  return (
    <ul aria-label={label} role="list" className="space-y-2 text-sm tabular-nums">
      {rows.map(({ label, value }) => (
        <li key={label} className="grid grid-cols-[6rem_1fr_4rem] items-center gap-2">
          <span>{label}</span>
          <span aria-hidden="true" className="h-3 overflow-hidden rounded-sm bg-muted">
            <span className="block h-full bg-foreground" style={{ width: `${100 * value / max}%` }} />
          </span>
          <span className="text-right">{count.format(value)}</span>
        </li>
      ))}
    </ul>
  );
}

function HourlyBars({ hours }: { hours: number[] }) {
  const max = Math.max(1, ...hours);
  const rows = hours.map((value, hour) => ({ time: `${String(hour).padStart(2, "0")}:00`, value }));
  return (
    <>
      <div aria-hidden="true" className="grid grid-cols-[repeat(24,minmax(0,1fr))] gap-px pb-6 sm:gap-1">
        {rows.map(({ time, value }, hour) => (
          <div key={time} className="relative" title={`${time} UTC · ${count.format(value)} conversations`}>
            <div className="flex h-32 items-end border-b border-border">
              <span className="w-full rounded-t-sm bg-foreground" style={{ height: `${100 * value / max}%` }} />
            </div>
            {hour % 6 === 0 || hour === 23 ? (
              <span className={`absolute mt-1 text-sm tabular-nums ${hour === 23 ? "right-0 hidden sm:block" : ""}`}>{time}</span>
            ) : null}
          </div>
        ))}
      </div>
      <details className="mt-3 text-sm">
        <summary className="w-fit cursor-pointer">Show hourly counts</summary>
        <ul aria-label={hourTitle} role="list" className="mt-2 grid grid-cols-2 gap-x-6 tabular-nums sm:grid-cols-4">
          {rows.map(({ time, value }) => (
            <li key={time} className="flex justify-between gap-2 border-b border-border py-1">
              <span>{time}</span>
              <span>{count.format(value)}</span>
            </li>
          ))}
        </ul>
      </details>
    </>
  );
}

function ConversationCharts({ data }: { data: UsageData }) {
  const { voice, typed } = data.voice_vs_typed;
  const total = voice + typed;
  return (
    <>
      <p className="text-sm text-muted-foreground">Conversation activity over the last {data.days} days.</p>
      <div className="grid gap-6 xl:grid-cols-2">
        <Card title={weeklyTitle}>
          <p className="mb-3 text-sm text-muted-foreground">Weeks start on Monday (UTC). Counts include only conversations in the selected range.</p>
          <HorizontalBars label={weeklyTitle} rows={data.weekly.map(({ week, conversations }) => ({ label: week, value: conversations }))} />
        </Card>
        <Card title={habitTitle}>
          <p className="mb-3 text-sm text-muted-foreground">
            Each person counts once per UTC week they talked. Partial weeks count only days within the selected range.
          </p>
          {data.habit !== null ? (
            <dl className="mb-4">
              <dt className="text-sm text-muted-foreground">Average per active person per week</dt>
              <dd className="text-2xl font-semibold tabular-nums">{average.format(data.habit)} days</dd>
            </dl>
          ) : null}
          <HorizontalBars label={`${habitTitle} (active person-weeks)`} rows={Array.from({ length: 7 }, (_, index) => ({
            label: index === 0 ? "1 day" : `${index + 1} days`,
            value: data.days_active[String(index + 1)] ?? 0,
          }))} />
        </Card>
        <Card title={hourTitle} className="min-w-0">
          <HourlyBars hours={data.by_hour} />
        </Card>
        <Card title="Voice vs typed">
          <div aria-hidden="true" className="mb-3 flex h-4 overflow-hidden rounded-sm border border-border">
            <span className="bg-bulb" style={{ width: percent.format(voice / total) }} />
            <span className="grow bg-foreground" />
          </div>
          <dl className="flex flex-wrap gap-x-6 gap-y-2 text-sm tabular-nums">
            <div className="flex items-baseline gap-2">
              <dt className="flex items-center gap-2"><span aria-hidden="true" className="size-3 rounded-sm border border-border bg-bulb" />Voice</dt>
              <dd className="font-semibold">{count.format(voice)} ({percent.format(voice / total)})</dd>
            </div>
            <div className="flex items-baseline gap-2">
              <dt className="flex items-center gap-2"><span aria-hidden="true" className="size-3 rounded-sm bg-foreground" />Typed</dt>
              <dd className="font-semibold">{count.format(typed)} ({percent.format(typed / total)})</dd>
            </div>
          </dl>
        </Card>
      </div>
    </>
  );
}

export function Usage({
  activity,
  features,
  quality,
}: {
  activity: UsageData | null;
  features: SparkData["signals"]["features"] | undefined;
  quality: SparkQuality | undefined;
}) {
  return (
    <>
      {activity && activity.voice_vs_typed.voice + activity.voice_vs_typed.typed > 0 ? (
        <ConversationCharts data={activity} />
      ) : (
        <Card title="Conversation activity">
          <p className="text-sm text-muted-foreground">{activity ? "No conversations in this period" : "Couldn't load conversation activity."}</p>
        </Card>
      )}
      {activity ? (
        <Card>
          <dl>
            <dt className="text-sm font-semibold text-muted-foreground">Comebacks</dt>
            <dd className="mt-1 text-3xl font-semibold tabular-nums">{count.format(activity.comebacks)}</dd>
          </dl>
          <p className="mt-2 text-sm text-muted-foreground">
            People who returned in the last full UTC week after a full week away and had talked before that gap.
          </p>
        </Card>
      ) : null}
      <div className="grid gap-6 xl:grid-cols-2">
        <Card title="Features" className="min-w-0 [&_table]:text-sm">
          <p className="mb-3 text-sm text-muted-foreground">People who used each feature over the last 7 or 30 days.</p>
          {features?.length ? (
            <Table head={["Feature", "People, last 30 days", "People, last 7 days"]}
              rows={features.map((feature) => [feature.feature, count.format(feature.people_30d),
                feature.people_7d === null ? "—" : count.format(feature.people_7d)])} />
          ) : <p className="text-sm text-muted-foreground">{features === undefined ? "Couldn't load features." : "No feature activity in these periods."}</p>}
        </Card>
        <Card title="Brains" className="min-w-0 [&_table]:text-sm">
          {quality ? (
            <p className="mb-3 text-sm text-muted-foreground">
              Last {quality.days} days. Success uses the provider recorded on each task outcome, as in Quality.
            </p>
          ) : null}
          {quality?.by_provider.length ? (
            <Table head={["Provider", "Task success"]} rows={quality.by_provider.map((provider) => [provider.key, kn(provider.success)])} />
          ) : <p className="text-sm text-muted-foreground">{quality === undefined ? "Couldn't load brains." : "No task activity in this period."}</p>}
        </Card>
      </div>
    </>
  );
}
