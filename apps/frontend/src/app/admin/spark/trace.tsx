import { Card } from "@/components/admin/Card";

import type { Trace, TraceSpan } from "../_lib/api";

const ms = (value: number) => `${value.toLocaleString("en-US", { maximumFractionDigits: 2 })} ms`;

export function TraceViewer({ traces, selected }: { traces: Trace[] | null; selected?: string }) {
  return (
    <Card title="Task traces">
      {traces === null || (selected && !traces.some((trace) => trace.task_id === selected)) ? (
        <p className="text-sm text-muted-foreground">Trace unavailable.</p>
      ) : null}
      {traces?.length === 0 && !selected ? (
        <p className="text-sm text-muted-foreground">No task traces for this UTC day.</p>
      ) : null}
      <div className="divide-y divide-border">
        {traces?.map((trace) => "error" in trace ? (
          <p className="py-2 text-sm text-muted-foreground" key={trace.task_id}>Trace unavailable. {trace.task_id}</p>
        ) : (
          <details className="py-2 text-sm" key={trace.task_id} open={trace.task_id === selected}>
            <summary className="cursor-pointer break-words">
              <time dateTime={trace.started}>{trace.started.slice(11, 19)} UTC</time>
              {" · "}{trace.task_id}{" · "}{ms(trace.duration_ms)}
            </summary>
            <div className="mt-3 space-y-3">
              {([["Request", trace.request], ["Answer", trace.answer]] as const).map(([label, value]) => value ? (
                <div key={label}>
                  <h3 className="font-semibold">{label}</h3>
                  <p className="whitespace-pre-wrap break-words">{value}</p>
                </div>
              ) : null)}
              <Waterfall spans={trace.spans} duration={trace.duration_ms} />
            </div>
          </details>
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
