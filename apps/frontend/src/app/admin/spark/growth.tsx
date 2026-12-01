import { Card } from "@/components/admin/Card";

import type { GrowthData } from "../_lib/api";
import { kn, Table } from "./sections";

const TASK_BUCKETS: Record<string, string> = {
  lt5m: "< 5 min",
  lt30m: "5 to < 30 min",
  lt2h: "30 min to < 2 h",
  lt24h: "2 to < 24 h",
  later: "24 h or more",
  unobserved: "No completion observed",
};

export function Growth({ data, days }: { data?: GrowthData; days: number }) {
  return (
    <div className="grid items-start gap-6 xl:grid-cols-2">
      <Card title="Funnel">
        {data ? (
          <>
            <p className="mb-3 text-sm text-muted-foreground">
              Event window · Last {days} days through {data.through.slice(0, 16).replace("T", " ")} UTC
            </p>
            <Table
              head={["Step", "Reached", "Overlap with prior step"]}
              rows={data.steps.map(({ label, n, of_prev }, i) => [
                label, n ?? "Unavailable", of_prev ? kn(of_prev) : i === 0 ? "—" : "Unavailable",
              ])}
            />
            <p className="mt-3 text-xs text-muted-foreground">
              Web counts cover Home and /os. Download clicks cannot be reliably linked to installs.
              Each released install counts separately. Overlap measures shared reach regardless of step order.
              Account links reflect a scan started at or after the reporting cutoff. The links have no timestamps,
              so an install may have been linked after the cutoff. Historical sign-in conversion is unavailable.
              Voice sessions, trial starts, and first paid Spark invoices are dated events attributed using current
              links to installs that had launched by the event.
            </p>
          </>
        ) : (
          <p className="text-sm text-muted-foreground">Funnel data is unavailable.</p>
        )}
      </Card>
      <Card title="Install channels">
        {data?.channels ? (
          <>
            <Table head={["Channel", "Installs"]} rows={data.channels.map(({ channel, installs }) => [channel, installs])} />
            <p className="mt-3 text-xs text-muted-foreground">
              Uses timestamped campaign, referral, and web first-touch data through the install’s first launch.
              Historical UTM attribution requires a matching production landing before launch.
              When no source qualifies, the channel uses the onboarding answer by the reporting cutoff or shows unknown.
            </p>
          </>
        ) : (
          <p className="text-sm text-muted-foreground">Channel data is unavailable.</p>
        )}
      </Card>
      <Card title="Time to first completed task">
        {data?.time_to_first_task ? (
          <>
            <Table
              head={["Elapsed time", "Installs"]}
              rows={data.time_to_first_task.map((row) => [TASK_BUCKETS[row.bucket] ?? row.bucket, kn(row)])}
            />
            <p className="mt-3 text-xs text-muted-foreground">
              Includes installs at least 24 hours old. Automated tasks are excluded.
            </p>
          </>
        ) : (
          <p className="text-sm text-muted-foreground">Task timing data is unavailable.</p>
        )}
      </Card>
    </div>
  );
}
