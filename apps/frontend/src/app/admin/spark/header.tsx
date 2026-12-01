import Link from "next/link";

import type { SparkDays } from "../_lib/api";
import { GeneratedTime } from "./generated-time";

const tabs = ["overview", "usage", "growth", "money", "quality", "people"] as const;
export type SparkTab = (typeof tabs)[number];

export function Header({
  tab,
  days,
  team,
  generatedAt,
  activityThrough,
  checksWarning,
  peopleQuery,
}: {
  tab: SparkTab;
  days: SparkDays;
  team: boolean;
  generatedAt?: string;
  activityThrough?: string;
  checksWarning?: boolean;
  peopleQuery?: Record<string, string | undefined>;
}) {
  const href = (nextTab: SparkTab, nextDays: SparkDays) =>
    `/spark?tab=${nextTab}&days=${nextDays}&team=${team ? 1 : 0}`;
  const cutoff = activityThrough ? new Date(activityThrough) : null;

  return (
    <header className="space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="space-y-1">
          <div className="flex items-center gap-2">
            <h1 className="text-2xl font-semibold text-foreground">Spark</h1>
            {checksWarning ? (
              <Link href={`${href("money", days)}#data-checks`} prefetch={false} className="flex size-6 items-center justify-center"
                aria-label="Nightly data checks need attention" title="Nightly data checks need attention">
                <span aria-hidden="true" className="size-2.5 rounded-full bg-destructive" />
              </Link>
            ) : null}
          </div>
          <p className="text-sm text-muted-foreground">
            Activity times in UTC. Weeks start Monday.
            {cutoff && !Number.isNaN(cutoff.valueOf()) ? (
              <> Rolling activity ends before <time dateTime={activityThrough}>{cutoff.toISOString().slice(0, 16).replace("T", " ")} UTC</time>.</>
            ) : null}
          </p>
          {generatedAt ? <GeneratedTime timestamp={generatedAt} /> : null}
        </div>
        <div className="flex flex-wrap items-center gap-3 text-sm">
          {tab !== "people" ? <nav aria-label="Date range" className="flex flex-wrap gap-1 rounded-lg border border-border bg-card p-1">
            {([7, 30, 90] as const).map((range) => (
              <Link key={range} href={href(tab, range)} prefetch={false} aria-label={`Last ${range} days`}
                aria-current={range === days ? "true" : undefined}
                className={`rounded-md px-3 py-2 ${range === days ? "bg-bulb font-semibold text-midnight" : "hover:bg-accent"}`}>
                {range} days
              </Link>
            ))}
          </nav> : null}
          <form action="/spark" method="get">
            <input type="hidden" name="tab" value={tab} />
            <input type="hidden" name="days" value={days} />
            {Object.entries(peopleQuery ?? {}).map(([name, value]) => value ? (
              <input key={name} type="hidden" name={name} value={value} />
            ) : null)}
            <button type="submit" role="switch" aria-checked={team} name="team" value={team ? "0" : "1"}
              className="flex cursor-pointer items-center gap-2 rounded-lg border border-border bg-card px-3 py-2 hover:bg-accent">
              <span aria-hidden="true" className={`flex h-4 w-7 items-center rounded-full border border-current px-0.5 ${team ? "justify-end bg-bulb text-midnight" : "justify-start text-muted-foreground"}`}>
                <span className="size-2.5 rounded-full bg-current" />
              </span>
              Show team
            </button>
          </form>
        </div>
      </div>
      <nav aria-label="Spark metrics" className="flex flex-wrap gap-x-2 border-b border-border text-sm">
        {tabs.map((item) => (
          <Link key={item} href={href(item, days)} prefetch={false} aria-current={item === tab ? "page" : undefined}
            className={`border-b-2 px-3 py-2.5 ${item === tab ? "border-bulb font-semibold text-foreground" : "border-transparent text-muted-foreground hover:text-foreground"}`}>
            {item[0].toUpperCase() + item.slice(1)}
          </Link>
        ))}
      </nav>
    </header>
  );
}
