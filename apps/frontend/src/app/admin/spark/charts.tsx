"use client";

import { Bar, BarChart, CartesianGrid, Cell, ReferenceLine, XAxis, YAxis } from "recharts";

import { Card } from "@/components/admin/Card";
import { ChartConfig, ChartContainer, ChartTooltip, ChartTooltipContent } from "@/components/ui/chart";

import type { MoneyData, Overview, SparkData } from "../_lib/api";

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

const REVENUE = { label: "Net revenue", color: "var(--bulb)" };
const dollars = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 6 });

export function MonthlyMoneyChart({ monthly, billed }: { monthly: MoneyData["monthly"]; billed: boolean }) {
  const costKey = billed ? "openai_cost" : "voice_cost";
  const costLabel = billed ? "OpenAI billed cost" : "Tracked session cost";
  const config = { revenue: REVENUE, [costKey]: { color: "var(--cream)", label: costLabel } };
  return (
    <>
      <ul className="mb-3 flex flex-wrap gap-4 text-sm text-muted-foreground">
        <li className="flex items-center gap-2"><span aria-hidden="true" className="size-3 rounded-sm bg-bulb" />Net revenue</li>
        <li className="flex items-center gap-2"><span aria-hidden="true" className="size-3 rounded-sm bg-cream" />{costLabel}</li>
      </ul>
      <ChartContainer config={config} className="h-[240px] w-full text-sm">
        <BarChart data={monthly} margin={{ left: 4, right: 12, top: 4, bottom: 8 }}>
          <CartesianGrid vertical={false} stroke="var(--border)" />
          <XAxis dataKey="month" tickLine={false} axisLine={false} />
          <YAxis width={65} domain={[(min: number) => Math.min(0, min), (max: number) => Math.max(0, max)]}
            tickFormatter={(value: number) => dollars.format(value)} tickLine={false} axisLine={false} />
          <ReferenceLine y={0} stroke="var(--border)" />
          <ChartTooltip content={<ChartTooltipContent formatter={(value, _name, item) => {
            const revenue = item.dataKey === "revenue";
            const estimate = !revenue && !billed && item.payload?.estimate;
            return (
              <>
                <span>{revenue ? REVENUE.label : costLabel}</span>
                <span className="ml-auto tabular-nums">{dollars.format(Number(value))}{estimate ? " (estimate)" : ""}</span>
              </>
            );
          }} />} />
          <Bar dataKey="revenue" name={REVENUE.label} fill="var(--color-revenue)" isAnimationActive={false} />
          <Bar dataKey={costKey} name={costLabel} fill={`var(--color-${costKey})`} isAnimationActive={false} />
        </BarChart>
      </ChartContainer>
    </>
  );
}
