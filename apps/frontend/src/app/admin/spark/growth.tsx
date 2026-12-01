import { Card } from "@/components/admin/Card";

import type { GrowthData } from "../_lib/api";
import { kn, Table } from "./sections";

export function Growth({ data, days }: { data?: GrowthData; days: number }) {
  return (
    <div className="grid items-start gap-6 xl:grid-cols-2">
      <Card title="Funnel">
        {data ? (
          <>
            <p className="mb-3 text-sm text-muted-foreground">
              Last {days} days through {data.through.slice(0, 16).replace("T", " ")} UTC
            </p>
            <Table
              head={["Step", "Reached", "Of previous step"]}
              rows={data.steps.map(({ label, n, of_prev }) => [label, n ?? "Unavailable", kn(of_prev)])}
            />
            <p className="mt-3 text-xs text-muted-foreground">
              Web counts cover people on Home and /os. Install steps follow first launches in the selected period.
              Rates use people observed at both adjacent steps. Download clicks and installs have separate counts.
            </p>
          </>
        ) : (
          <p className="text-sm text-muted-foreground">Funnel data is unavailable.</p>
        )}
      </Card>
      <Card title="Install channels">
        {data?.channels ? (
          <Table head={["Channel", "Installs"]} rows={data.channels.map(({ channel, installs }) => [channel, installs])} />
        ) : (
          <p className="text-sm text-muted-foreground">Channel data is unavailable.</p>
        )}
      </Card>
    </div>
  );
}
