import Link from "next/link";

import { Card } from "@/components/admin/Card";

import type { Traces, TraceSpan } from "../_lib/api";

const ms = (value: number) => `${value.toLocaleString("en-US", { maximumFractionDigits: 2 })} ms`;

export function TraceViewer({ traces, selected, exactUpload, taskHref }: {
  traces: Traces | null;
  selected?: string;
  exactUpload?: boolean;
  taskHref: (uploadDay: string, task: string) => string;
}) {
  const found = traces?.tasks.some((trace) => !("error" in trace) && trace.task_id === selected);
  return (
    <Card title="Task traces">
      {traces === null ? <p className="text-sm text-muted-foreground">Trace store unavailable.</p> : null}
      {traces?.partial ? <p className="text-sm text-muted-foreground">Trace results are partial. The read limit, missing files, or unreadable files may affect coverage.</p> : null}
      {traces && selected && !found ? (
        <p className="text-sm text-muted-foreground">This task was not found {exactUpload ? "on this UTC upload day" : "in the nearby upload days checked"}.</p>
      ) : null}
      {traces?.tasks.length === 0 && !selected ? (
        <p className="text-sm text-muted-foreground">No task traces read for this UTC upload day.</p>
      ) : null}
      <div className="divide-y divide-border">
        {traces?.tasks.map((trace) => "error" in trace ? (
          <p className="py-2 text-sm text-muted-foreground" key={trace.task_id}>{trace.error === "missing" ? "Trace file was removed" : "Unreadable trace file"} {trace.task_id}</p>
        ) : (
          <div className="py-2 text-sm" key={trace.task_id}>
            <div className="break-words">
              <time dateTime={trace.started}>{trace.started.slice(0, 19).replace("T", " ")} UTC</time>
              {" · "}{trace.task_id}{" · "}{ms(trace.duration_ms)}{" · "}
              <span className={trace.status === "failed" ? "text-destructive" : undefined}>{trace.status}</span>
              {" · Uploaded "}{trace.upload_day}
            </div>
            {"spans" in trace ? (
              <div className="mt-3 space-y-3">
                {([["Request", trace.request], ["Answer", trace.answer]] as const).map(([label, value]) => value ? (
                  <div key={label}>
                    <h3 className="font-semibold">{label}</h3>
                    <p className="whitespace-pre-wrap break-words">{value}</p>
                  </div>
                ) : null)}
                {trace.detail_partial ? <p className="text-muted-foreground">Trace detail was shortened.</p> : null}
                <Waterfall spans={trace.spans} duration={trace.duration_ms} />
              </div>
            ) : (
              <Link className="underline underline-offset-2" prefetch={false} href={taskHref(trace.upload_day, trace.task_id)}>
                View task details
              </Link>
            )}
          </div>
        ))}
      </div>
    </Card>
  );
}

function Waterfall({ spans, duration }: { spans: TraceSpan[]; duration: number }) {
  const start = Math.min(0, ...spans.map((span) => span.start_ms));
  const end = Math.max(duration, ...spans.map((span) => span.start_ms + span.duration_ms));
  const range = Math.max(1, end - start);
  return (
    <ol className="space-y-2" aria-label="Trace step timings">
      {spans.map((span, index) => (
        <li key={index} className="grid items-center gap-x-3 gap-y-1 sm:grid-cols-[minmax(0,1fr)_minmax(0,2fr)_auto]">
          <span className="break-words">{span.tool ?? span.name}</span>
          <span aria-hidden="true" className="relative h-2 rounded-sm bg-muted">
            <span
              className={`absolute h-2 min-w-0.5 rounded-sm ${span.error ? "bg-destructive" : "bg-brass"}`}
              style={{ left: `${(span.start_ms - start) / range * 100}%`, width: `${span.duration_ms / range * 100}%` }}
            />
          </span>
          <span className="text-xs tabular-nums text-muted-foreground">{ms(span.start_ms)} · {ms(span.duration_ms)}</span>
          {span.error ? <p className="break-words text-destructive sm:col-span-3">{span.error}</p> : null}
        </li>
      ))}
    </ol>
  );
}
