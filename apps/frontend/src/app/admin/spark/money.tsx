import { Card } from "@/components/admin/Card";
import { MetricStat } from "@/components/admin/MetricStat";

import type { MoneyData, SparkDays } from "../_lib/api";
import { MonthlyMoneyChart } from "./charts";
import { kn, Table } from "./sections";

const usd = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
  maximumFractionDigits: 6,
});
const count = new Intl.NumberFormat("en-US");
const minutes = new Intl.NumberFormat("en-US", { maximumFractionDigits: 2 });

const METRICS: [keyof MoneyData["tiles"], string][] = [
  ["mrr", "MRR"],
  ["revenue", "Revenue"],
  ["refunds", "Refunds"],
  ["paying", "Paying"],
  ["voice_cost", "Voice cost"],
  ["margin", "Margin"],
];

function Amount({ value, estimate }: { value: number | null; estimate?: boolean | null }) {
  if (value === null) return "unavailable";
  return (
    <>
      {usd.format(value)}
      {estimate ? <span className="ml-2 inline-block rounded border border-border px-1 align-middle text-xs font-normal">estimate</span> : null}
    </>
  );
}

function MonthlyMoney({ monthly, days, billed }: { monthly: MoneyData["monthly"]; days: SparkDays; billed: boolean }) {
  const hasChartData = monthly.some((row) => row.revenue !== null || (billed ? row.openai_cost : row.voice_cost) !== null);
  return (
    <section aria-label="Monthly revenue and voice cost">
      <Card title="Monthly revenue and voice cost" className="min-w-0">
        <p className="mb-3 text-sm text-muted-foreground">
          Last {days} days (UTC). Each month includes only days in this range.
          {!billed && monthly.some((row) => row.estimate) ? " Tracked session cost includes estimates." : ""}
        </p>
        {hasChartData ? <MonthlyMoneyChart monthly={monthly} billed={billed} /> : null}
        <Table
          head={["Month", "Net revenue", "Refunds", "Tracked session cost", ...(billed ? ["OpenAI billed cost"] : [])]}
          rows={monthly.map((row) => [
            row.month, <Amount key="revenue" value={row.revenue} />, <Amount key="refunds" value={row.refunds} />,
            <Amount key="session-cost" value={row.voice_cost} estimate={row.estimate} />,
            ...(billed ? [<Amount key="billed-cost" value={row.openai_cost} />] : []),
          ])}
        />
      </Card>
    </section>
  );
}

const CHECK_REASONS = {
  team_excluded: "OpenAI billing includes the team. Turn on Show team to see the project comparison.",
  billing_incomplete: "OpenAI billing is missing days in this range.",
  sessions_unavailable: "Tracked session costs are unavailable.",
  coverage_unverified: "Tracked sessions cover people sharing usage data. Full project coverage could not be verified.",
} satisfies Record<NonNullable<MoneyData["checks"][number]["reason"]>, string>;

function Reconciliation({ checks }: { checks: MoneyData["checks"] }) {
  return (
    <Card title="Reconciliation">
      <p className="mb-3 text-sm text-muted-foreground">
        A difference of up to 5% of the OpenAI billed total counts as a match.
        Live subscription counts from Spark account records and Stripe must agree exactly.
      </p>
      <Table
        head={["Check", "Ours", "Source", "Result"]}
        rows={checks.map(({ name, ours, theirs, ok, scope, estimate, reason, difference_usd }) => {
          const currency = scope === "live_project" || name === "OpenAI voice cost";
          const difference = ours === null || theirs === null ? null : Math.abs(difference_usd ?? (ours - theirs));
          const format = currency ? usd : count;
          const formatSource = (value: number | null) => value === null ? "unavailable" : format.format(value);
          const discrepancy = `differs by ${difference === null ? "—" : format.format(difference)}${estimate ? " (estimate)" : ""}`;
          return [
            name,
            currency ? <Amount value={ours} estimate={estimate} /> : formatSource(ours),
            formatSource(theirs),
            <>
              {ok === null || difference === null ? "couldn't check" : ok ? "matches" : discrepancy}
              {reason ? <p className="mt-0.5 text-muted-foreground">{CHECK_REASONS[reason]}</p> : null}
            </>,
          ];
        })}
      />
    </Card>
  );
}

function PeopleCosts({ people }: { people: MoneyData["per_user"] }) {
  const sorted = [...people].sort((a, b) => (b.cost ?? -1) - (a.cost ?? -1));
  return (
    <Card title="Money by person">
      <p className="mb-3 text-sm text-muted-foreground">
        Revenue comes from Stripe. Usage and cost cover tracked voice sessions. Margin uses that session cost.
      </p>
      <Table
        head={["Email", "Status", "Revenue", "Voice minutes", "Voice cost", "Margin"]}
        rows={sorted.map(({ email, status, revenue, voice_min, cost, margin, estimate }) => [
          email || "—", status, <Amount key="revenue" value={revenue} />, voice_min === null ? "unavailable" : minutes.format(voice_min),
          <Amount key="cost" value={cost} estimate={estimate} />, <Amount key="margin" value={margin} estimate={estimate} />,
        ])}
      />
    </Card>
  );
}

export function Money({ data, days, team }: { data: MoneyData; days: SparkDays; team: boolean }) {
  const { k, n } = data.trial_to_paid;
  const project = data.openai_project;
  const usesBilling = data.voice_cost_source === "openai" || (data.voice_cost_source === null && team);
  return (
    <>
      <section aria-label="Money metrics">
        <Card title="Money">
          <p className="mb-3 text-sm text-muted-foreground">
            Last {days} days (UTC), compared with the preceding {days} days. MRR and Paying include active and past-due Stripe subscriptions.
            Revenue is Stripe payments less refunds. Margin is revenue less voice cost.
          </p>
          <p className="mb-4 text-sm text-muted-foreground">
            {usesBilling
              ? "Total voice cost uses OpenAI billing for Spark live, including the team."
              : "With the team hidden, voice cost covers tracked voice sessions from people sharing usage data."}
          </p>
          <div className="grid grid-cols-2 gap-4 md:grid-cols-3 xl:grid-cols-6">
            {METRICS.map(([key, label]) => {
              const { value, prev } = data.tiles[key];
              const format = key === "paying" ? count : usd;
              const delta = value === null || prev === null ? null : Number((value - prev).toFixed(6));
              const usesVoiceCost = key === "voice_cost" || key === "margin";
              const estimate = usesVoiceCost && data.voice_cost_estimate;
              const comparisonEstimate = estimate || (usesVoiceCost && data.voice_cost_prev_estimate);
              return (
                <MetricStat key={key} label={key === "voice_cost" && !usesBilling ? "Tracked voice cost" : label}
                  value={key === "paying" && value !== null ? count.format(value) : <Amount value={value} estimate={estimate} />}
                  tone={value === null ? "unknown" : "default"}
                  hint={delta === null
                    ? "Comparison unavailable"
                    : `${delta > 0 ? "+" : ""}${format.format(delta)} vs previous period${comparisonEstimate ? " (estimate)" : ""}`}
                />
              );
            })}
          </div>
          {project && (!usesBilling || project.reported_days !== project.expected_days) ? (
            <p className="mt-4 text-sm text-muted-foreground">
              {project.reported_days === null
                ? "OpenAI billing for Spark live is unavailable."
                : <>OpenAI billing for all of Spark live (including the team) reported <Amount value={project.reported_usd} />
                  {" "}across {project.reported_days} of {project.expected_days} UTC days.</>}
            </p>
          ) : null}
        </Card>
      </section>
      {data.monthly.length ? <MonthlyMoney monthly={data.monthly} days={days} billed={usesBilling} /> : null}
      {data.per_user.length ? <PeopleCosts people={data.per_user} /> : null}
      {data.checks.length ? <Reconciliation checks={data.checks} /> : null}
      <Card title="Trials">
        <div className="grid grid-cols-2 gap-4">
          <MetricStat label="Trials ended" value={n === null ? "unavailable" : count.format(n)} hint={`Last ${days} days (UTC) · Spark accounts`} />
          <MetricStat label="Trial → paid" value={k === null || n === null ? "unavailable" : kn({ k, n })}
            hint="Accounts whose trial ended in range and have a Stripe subscription" />
        </div>
      </Card>
    </>
  );
}
