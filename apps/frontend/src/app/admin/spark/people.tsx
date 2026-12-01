import Link from "next/link";

import { Card } from "@/components/admin/Card";

import type { Account, PersonHistory, TopTools, Trace } from "../_lib/api";
import { TraceViewer } from "./trace";

const linkStyle = "text-foreground underline underline-offset-2";
const inputStyle = "rounded-md border border-border bg-background px-3 py-2";
const buttonStyle = "cursor-pointer rounded-md border border-border px-3 py-2 hover:bg-accent";

function peopleHref(user: string, day?: string, task?: string, before?: string) {
  const query = new URLSearchParams({ tab: "people", user });
  if (day) query.set("day", day);
  if (task) query.set("task", task);
  if (before) query.set("before", before);
  return `/spark?${query}`;
}

function utc(at: string) {
  return `${at.slice(0, 16).replace("T", " ")} UTC`;
}

function dateAt(epoch: number) {
  return new Date(epoch * 1000).toISOString();
}

export function People({
  email, matches, user, history, day, traces, selected,
}: {
  email?: string;
  matches: Account[] | null;
  user?: string;
  history: PersonHistory | null;
  day?: string;
  traces: Trace[] | null;
  selected?: string;
}) {
  const account = history?.account;
  return (
    <>
      <Card title="Find a Spark account">
        <form action="/spark" method="get" className="flex flex-wrap items-end gap-2 text-sm">
          <input type="hidden" name="tab" value="people" />
          <label className="grid gap-1">
            Email
            <input type="search" name="email" defaultValue={email} required maxLength={254} className={inputStyle} />
          </label>
          <button className={buttonStyle}>Search</button>
        </form>
        {email && matches === null ? <p className="mt-3 text-sm">Account search is unavailable.</p> : null}
        {email && matches?.length === 0 ? <p className="mt-3 text-sm">No matching Spark accounts.</p> : null}
        {matches?.length ? (
          <ul className="mt-3 space-y-1 text-sm">
            {matches.map((match) => (
              <li key={match.user_id}><Link href={peopleHref(match.user_id)} prefetch={false} className={linkStyle}>
                {match.email || match.user_id}
              </Link></li>
            ))}
          </ul>
        ) : null}
      </Card>
      {user && !account ? <Card><p className="text-sm">Spark account unavailable.</p></Card> : null}
      {account && history ? (
        <>
          <Card title={account.email || account.user_id}>
            <dl className="grid grid-cols-2 gap-3 text-sm sm:grid-cols-5">
              <div><dt className="text-muted-foreground">Account</dt><dd>{account.status}</dd></div>
              <div><dt className="text-muted-foreground">Created</dt><dd>{dateAt(account.created).slice(0, 10)}</dd></div>
              <div><dt className="text-muted-foreground">Trial ends</dt><dd>{account.trial_ends ? dateAt(account.trial_ends).slice(0, 10) : "—"}</dd></div>
              <div><dt className="text-muted-foreground">Voice minutes</dt><dd>{(account.voice_s / 60).toFixed(1)}</dd></div>
              <div><dt className="text-muted-foreground">Stripe</dt><dd>{history.stripe?.status ?? "Unavailable"}</dd></div>
            </dl>
          </Card>
          <Card title="Timeline">
            {!history.events_available ? <p className="text-sm text-muted-foreground">PostHog events are unavailable.</p> : null}
            {history.stripe === null ? <p className="text-sm text-muted-foreground">Stripe history is unavailable.</p> : null}
            {history.timeline.length === 0 ? <p className="text-sm text-muted-foreground">No activity in this page.</p> : null}
            <ol className="divide-y divide-border text-sm">
              {history.timeline.map((event, index) => (
                <li className="grid gap-x-3 gap-y-1 py-2 sm:grid-cols-[11rem_1fr_auto]" key={`${event.at}-${index}`}>
                  <time className="tabular-nums text-muted-foreground" dateTime={event.at}>{utc(event.at)}</time>
                  <div><span className="font-medium">{event.label}</span>{event.detail ? <p className="text-muted-foreground">{event.detail}</p> : null}</div>
                  {event.task_id ? (
                    <Link prefetch={false} className={linkStyle} href={peopleHref(account.user_id, event.at.slice(0, 10), event.task_id) + "#trace-viewer"}>View trace</Link>
                  ) : null}
                </li>
              ))}
            </ol>
            {history.next_before ? (
              <Link prefetch={false} className={`mt-3 inline-block text-sm ${linkStyle}`} href={peopleHref(account.user_id, day, selected, history.next_before)}>Older activity</Link>
            ) : null}
          </Card>
          <div id="trace-viewer" className="space-y-3">
            <form action="/spark" method="get" className="flex flex-wrap items-center gap-2 text-sm">
              <input type="hidden" name="tab" value="people" />
              <input type="hidden" name="user" value={account.user_id} />
              <label className="flex items-center gap-2">
                Trace day (UTC)
                <input type="date" name="day" defaultValue={day} required className={inputStyle} />
              </label>
              <button className={buttonStyle}>Load traces</button>
            </form>
            <TraceViewer traces={traces} selected={selected} />
          </div>
        </>
      ) : null}
    </>
  );
}

export function ToolUsage({ data }: { data: TopTools | null }) {
  return (
    <Card title="What people use Spark for">
      <p className="mb-2 text-sm text-muted-foreground">Tool calls in traces from the last seven UTC days.</p>
      {data === null ? <p className="text-sm">Tool usage is unavailable.</p> : (
        <>
          {data.partial ? <p className="mb-2 text-sm text-muted-foreground">Counts reflect a partial set of trace files.</p> : null}
          {data.tools.length ? (
            <ul className="divide-y divide-border text-sm">
              {data.tools.map(({ name, count }) => (
                <li className="flex justify-between gap-3 py-2" key={name}>
                  <span className="break-all">{name}</span><span className="tabular-nums">{count.toLocaleString("en-US")}</span>
                </li>
              ))}
            </ul>
          ) : <p className="text-sm">No tool calls in the trace files read.</p>}
        </>
      )}
    </Card>
  );
}
