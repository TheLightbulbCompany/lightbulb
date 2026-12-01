import { Card } from "@/components/admin/Card";

import type { Kn, Overview as OverviewData } from "../_lib/api";
import { WeeklyPeopleChart } from "./charts";
import { OverviewPeople } from "./overview-people";

const tiles = [
  { key: "users", label: "Users", definition: "Current Spark accounts" },
  { key: "active", label: "Active", definition: "People with at least one conversation" },
  { key: "new", label: "New", definition: "People having their first conversation" },
  { key: "conversations", label: "Conversations", definition: "Voice sessions and typed requests" },
  { key: "voice_min", label: "Voice minutes", definition: "Total time in voice sessions" },
  { key: "trials", label: "Trials", definition: "Accounts currently in trial" },
  { key: "paying", label: "Paying", definition: "Accounts with active or past-due subscriptions" },
] as const;

const count = new Intl.NumberFormat("en-US", { maximumFractionDigits: 1 });
const signed = new Intl.NumberFormat("en-US", { maximumFractionDigits: 1, signDisplay: "exceptZero" });
const percent = new Intl.NumberFormat("en-US", { style: "percent", maximumFractionDigits: 0 });

function retention(value: Kn | null) {
  return value?.n ? `${value.k} of ${value.n} (${percent.format(value.k / value.n)})` : "—";
}

export function Overview({ data }: { data: OverviewData }) {
  return (
    <>
      <section aria-label="Overview metrics" className="space-y-3">
        <p className="text-sm text-muted-foreground">
          Activity over the last {data.days} days. Users, trials and paying are current account totals.
        </p>
        <dl className="grid grid-cols-[repeat(auto-fit,minmax(min(100%,11rem),1fr))] gap-3">
          {tiles.map(({ key, label, definition }) => {
            const { value, prev } = data.tiles[key];
            return (
              <div key={key} className="rounded-lg border border-border bg-card p-4">
                <dt title={definition} className="text-sm font-semibold text-muted-foreground">{label}</dt>
                <dd className="mt-1 text-3xl font-semibold tabular-nums">{count.format(value)}</dd>
                {prev !== null ? (
                  <dd className="mt-1 text-sm text-muted-foreground">
                    {signed.format(Number((value - prev).toFixed(1)))} vs previous {data.days} days
                  </dd>
                ) : null}
              </div>
            );
          })}
          <div className="rounded-lg border border-border bg-card p-4">
            <dt title="People who returned in the first full week after their first conversation" className="text-sm font-semibold text-muted-foreground">Week 1 retention</dt>
            <dd className="mt-1 text-2xl font-semibold tabular-nums">{retention(data.w1)}</dd>
          </div>
          <div className="rounded-lg border border-border bg-card p-4">
            <dt title="People who returned four weeks after their first conversation" className="text-sm font-semibold text-muted-foreground">Month 1 retention</dt>
            <dd className="mt-1 text-2xl font-semibold tabular-nums">{retention(data.m1)}</dd>
          </div>
        </dl>
      </section>

      <WeeklyPeopleChart weekly={data.weekly} />
      <Card title="Retention by first conversation">
        {data.cohorts.length ? (
          <>
            <p className="mb-3 text-sm text-muted-foreground">People who returned in each week after their first conversation. Select a start week to see who was in the cohort.</p>
            <div className="overflow-x-auto rounded-sm" tabIndex={0} role="region" aria-label="Retention grid">
              <table className="w-full min-w-max border-collapse text-sm tabular-nums">
                <thead>
                  <tr className="border-b border-border text-left text-muted-foreground">
                    <th scope="col" className="px-3 py-2">Start week (UTC)</th>
                    <th scope="col" className="px-3 py-2">People</th>
                    {data.cohorts[0].cells.map((_, week) => (
                      <th scope="col" className="px-3 py-2 text-center" key={week}>Week {week}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {data.cohorts.map((cohort) => (
                    <tr className="border-b border-border align-top" key={cohort.week}>
                      <th scope="row" className="px-3 py-2 text-left font-medium">
                        <details>
                          <summary className="cursor-pointer" title={cohort.people.join(", ")}>{cohort.week}</summary>
                          <ul className="mt-2 max-h-40 max-w-52 overflow-auto font-normal">
                            {cohort.people.map((person, index) => <li key={index} className="break-all">{person}</li>)}
                          </ul>
                        </details>
                      </th>
                      <td className="px-3 py-2">{cohort.size}</td>
                      {cohort.cells.map((cell, week) => (
                        <td key={week} className="px-3 py-2 text-center whitespace-nowrap"
                          style={cell?.n ? { backgroundColor: `color-mix(in srgb, var(--bulb) ${34 * cell.k / cell.n}%, transparent)` } : undefined}>
                          {cell ? `${cell.k} of ${cell.n}` : <span className="text-muted-foreground">too early</span>}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </>
        ) : <p className="text-sm text-muted-foreground">No first conversations in the last {data.weekly.length || 12} weeks.</p>}
      </Card>

      <OverviewPeople people={data.people} days={data.days} />

      {data.attention.length ? (
        <Card title="Needs attention">
          <ul className="list-disc space-y-1 pl-5 text-sm">
            {data.attention.map((notice, index) => <li key={index}>{notice}</li>)}
          </ul>
        </Card>
      ) : null}
    </>
  );
}
