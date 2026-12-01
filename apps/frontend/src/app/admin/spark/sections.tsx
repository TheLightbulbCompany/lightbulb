import { Card } from "@/components/admin/Card";
import { MetricStat } from "@/components/admin/MetricStat";

import type { Kn, SparkData } from "../_lib/api";

export function Table({ head, rows }: { head: string[]; rows: React.ReactNode[][] }) {
  if (rows.length === 0) return <div className="text-xs text-muted-foreground">none</div>;
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-xs">
        <thead>
          <tr className="text-left text-muted-foreground">
            {head.map((h) => (
              <th key={h} className="pb-1 pr-4 font-normal">{h}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={i} className="border-t border-border text-foreground">
              {r.map((c, j) => (
                <td key={j} className="py-1 pr-4 tabular-nums">{c}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** "k / n (p%)"; a dash when there is nothing to divide by (never a fake 0%). */
export const kn = (v: Kn | null | undefined) =>
  !v || v.n === 0 ? "—" : `${v.k} / ${v.n} (${Math.round((v.k / v.n) * 100)}%)`;

const weekLabel = (w: string, partial: boolean) => (partial ? `${w} (partial)` : w);

export function Headline({ data }: { data: SparkData }) {
  const unavailable = data.brain_unavailable_installs_24h;
  return (
    <Card title="Headline">
      <div className="grid grid-cols-2 gap-4 md:grid-cols-3">
        <MetricStat label="Weekly Active Doers" value={data.wad.last7} hint="last 7 days, human tasks on 2+ days" />
        <MetricStat label="previous 7 days" value={data.wad.prev7} />
        <MetricStat
          label="installs with brain.unavailable"
          value={unavailable}
          hint="last 24h"
          tone={unavailable > 0 ? "error" : "default"}
        />
      </div>
    </Card>
  );
}

export function Cohorts({ data }: { data: SparkData }) {
  return (
    <Card title="Install cohorts by week and platform">
      <Table
        head={["Week", "Platform", "Installs", "Activated 24h", "Activated d7", "Week-4 retained"]}
        rows={data.cohorts.map((c) => [
          weekLabel(c.week, c.partial),
          c.platform,
          c.installs,
          kn(c.activated_24h),
          kn(c.activated_d7),
          c.w4 ? kn(c.w4) : "too early",
        ])}
      />
    </Card>
  );
}

export function People({ data }: { data: SparkData }) {
  return (
    <Card title="People (installs in the last 60 days, newest first)">
      <Table
        head={["Installed", "Platform", "Version", "Brain", "Channel", "Furthest step", "Last task", "Email"]}
        rows={data.people.map((p) => [p.installed, p.platform, p.version, p.provider, p.channel, p.furthest, p.last_task ?? "—", p.email ?? "—"])}
      />
    </Card>
  );
}

const NO_DATA = <div className="text-xs text-muted-foreground">no data yet</div>;

export function Invites({ data }: { data: SparkData }) {
  const i = data.invites;
  return (
    <Card title="Invites (last 60 days)">
      {i ? (
        <div className="space-y-4">
          <div className="grid grid-cols-2 gap-4 md:grid-cols-4">
            <MetricStat label="Copied their link" value={i.copied} hint="people" />
            <MetricStat label="Credited a day" value={i.credited_days} hint={`${i.referrers_credited} referrers`} />
            <MetricStat label="Invited people" value={i.invited} />
            <MetricStat label="Invited, subscribed" value={kn(i.subscribed)} />
          </div>
          <p className="text-xs text-muted-foreground">
            Invited people who signed in {kn(i.signed_in)}; did a first task {kn(i.first_task)}.
          </p>
          <Table
            head={["Referrer", "Links copied", "Friends signed up", "Friends with a task", "Friends paying"]}
            rows={i.referrers.map((r) => [r.email ?? "—", r.copies, r.friends, r.tasks, r.paying])}
          />
        </div>
      ) : (
        NO_DATA
      )}
    </Card>
  );
}
