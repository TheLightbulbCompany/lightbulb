"use client";

import { Bar, BarChart, CartesianGrid, Cell, XAxis, YAxis } from "recharts";

import { Card } from "@/components/admin/Card";
import { ChartConfig, ChartContainer, ChartTooltip, ChartTooltipContent } from "@/components/ui/chart";

import type { Overview, SparkData } from "../_lib/api";

const DOERS: ChartConfig = { doers: { label: "Weekly Active Doers", color: "var(--chart-1)" } };

/** North star by week; the unfinished week is drawn faded. */
export function DoersChart({ data }: { data: SparkData }) {
  return (
    <Card title="Weekly Active Doers (human tasks on 2+ days; faded = partial week)">
      <ChartContainer config={DOERS} className="h-[220px] w-full">
        <BarChart data={data.wad.weekly} margin={{ left: 0, right: 8, top: 8, bottom: 0 }}>
          <CartesianGrid vertical={false} stroke="var(--border)" />
          <XAxis dataKey="week" tickFormatter={(w: string) => w.slice(5).replace("-", "/")} tickLine={false} axisLine={false} className="text-2xs" />
          <YAxis width={32} allowDecimals={false} tickLine={false} axisLine={false} className="text-2xs" />
          <ChartTooltip content={<ChartTooltipContent />} />
          <Bar dataKey="doers" fill="var(--color-doers)" isAnimationActive={false}>
            {data.wad.weekly.map((w) => (
              <Cell key={w.week} fillOpacity={w.partial ? 0.35 : 1} />
            ))}
          </Bar>
        </BarChart>
      </ChartContainer>
    </Card>
  );
}

const WEEKLY_PEOPLE: ChartConfig = {
  returning: { label: "Returning", color: "var(--cream)" },
  new: { label: "New", color: "var(--bulb)" },
};

export function WeeklyPeopleChart({ weekly }: { weekly: Overview["weekly"] }) {
  return (
    <Card title={`Active people by week · Last ${weekly.length || 12} weeks (UTC)`}>
      {weekly.some((week) => week.new || week.returning) ? (
        <>
          <ul className="mb-3 flex flex-wrap gap-x-4 gap-y-1 text-sm text-muted-foreground">
            <li className="flex items-center gap-2"><span aria-hidden="true" className="size-3 rounded-sm bg-bulb" /> New</li>
            <li className="flex items-center gap-2"><span aria-hidden="true" className="size-3 rounded-sm bg-cream" /> Returning</li>
            <li>Faded bars show the week in progress.</li>
          </ul>
          <ChartContainer config={WEEKLY_PEOPLE} className="h-[240px] w-full text-sm">
            <BarChart data={weekly} margin={{ left: 0, right: 12, top: 4, bottom: 8 }}>
              <CartesianGrid vertical={false} stroke="var(--border)" />
              <XAxis dataKey="week" tickFormatter={(week: string) => week.slice(5).replace("-", "/")}
                minTickGap={18} tickLine={false} axisLine={false} />
              <YAxis width={32} allowDecimals={false} tickLine={false} axisLine={false} />
              <ChartTooltip content={<ChartTooltipContent />} />
              {(["returning", "new"] as const).map((key) => (
                <Bar key={key} dataKey={key} stackId="people" fill={`var(--color-${key})`} isAnimationActive={false}>
                  {weekly.map((week) => <Cell key={week.week} fillOpacity={week.partial ? 0.45 : 1} />)}
                </Bar>
              ))}
            </BarChart>
          </ChartContainer>
        </>
      ) : <p className="text-sm text-muted-foreground">No conversations in these weeks.</p>}
    </Card>
  );
}
