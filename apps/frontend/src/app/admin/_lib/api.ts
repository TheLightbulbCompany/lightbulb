import "server-only";

import { apiOrigin } from "@/lib/apiOrigin";

// Response shapes mirror apps/backend/routers/admin.py (GET /admin/me) and routers/ops.py (GET /ops/spark).

export interface AdminMe {
  user_id: string;
  email: string | null;
  is_admin: true;
}

export interface OpsEnvelope<T> {
  data: T;
  freshness_ts: string;
  source_state: "ok" | "degraded" | "stale" | "unavailable" | "partial";
  errors: { domain: string; reason: string }[];
}

/**
 * Authenticated GET. Network errors, non-2xx responses and empty bodies all
 * surface as `null` so Server Components can render an inline error banner
 * instead of blowing up the route (a 403 from `/admin/me` is the normal
 * "not an admin" signal). `no-store`: admin data must never be cached.
 */
async function adminFetch<T>(token: string, path: string): Promise<T | null> {
  try {
    const res = await fetch(`${apiOrigin()}/api/v1${path}`, {
      method: "GET",
      cache: "no-store",
      headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
    });
    const text = await res.text();
    let data: unknown = undefined;
    if (text) {
      try {
        data = JSON.parse(text);
      } catch {
        data = text;
      }
    }
    return res.ok ? ((data as T) ?? null) : null;
  } catch {
    return null;
  }
}

export async function getAdminMe(token: string): Promise<AdminMe | null> {
  return adminFetch<AdminMe>(token, "/admin/me");
}

/** k of n; n = 0 renders as a dash. */
export interface Kn {
  k: number;
  n: number;
}
export interface SparkPerson {
  installed: string;
  platform: string;
  version: string;
  provider: string;
  channel: string;
  furthest: string;
  last_task: string | null;
  email: string | null;
}

export type SparkDays = 7 | 30 | 90;

type OverviewTile = "users" | "active" | "new" | "conversations" | "voice_min" | "trials" | "paying";

export interface OverviewPerson {
  email: string | null;
  user_id: string | null;
  status: string | null;
  first: string | null;
  last: string | null;
  conversations: number;
  days_active: number;
  voice_min: number;
  trend: "new" | "up" | "down" | "flat";
}

export interface Overview {
  days: SparkDays;
  tiles: Record<OverviewTile, { value: number; prev: number | null }>;
  w1: Kn | null;
  m1: Kn | null;
  weekly: { week: string; new: number; returning: number; partial: boolean }[];
  cohorts: { week: string; size: number; people: string[]; cells: (Kn | null)[] }[];
  people: OverviewPerson[];
  attention: string[];
}

export interface Usage {
  days: SparkDays;
  weekly: { week: string; conversations: number; voice_min: number; typed: number; people: number }[];
  days_active: Record<string, number>;
  habit: number | null;
  by_hour: number[];
  voice_vs_typed: { voice: number; typed: number };
  comebacks: number;
}

export interface MoneyData {
  tiles: Record<"mrr" | "revenue" | "refunds" | "paying" | "voice_cost" | "margin", {
    value: number | null;
    prev: number | null;
  }>;
  voice_cost_source: "openai" | "sessions" | null;
  voice_cost_estimate: boolean;
  voice_cost_prev_estimate?: boolean;
  openai_project?: { reported_usd: number | null; reported_days: number | null; expected_days: number };
  monthly: {
    month: string;
    revenue: number | null;
    refunds: number | null;
    voice_cost: number | null;
    openai_cost: number | null;
    estimate: boolean | null;
  }[];
  per_user: {
    email: string;
    status: string;
    revenue: number | null;
    voice_min: number | null;
    cost: number | null;
    margin: number | null;
    estimate: boolean;
  }[];
  trial_to_paid: { k: number | null; n: number | null };
  checks: {
    name: string;
    ours: number | null;
    theirs: number | null;
    ok: boolean | null;
    scope?: "live_project";
    estimate?: boolean;
    difference_usd?: number | null;
    reason?: "team_excluded" | "billing_incomplete" | "sessions_unavailable" | "coverage_unverified" | null;
  }[];
}

export type SparkQuality = {
  days: number;
  by_version: { key: string; success: Kn }[];
  by_platform: { key: string; success: Kn }[];
  by_provider: { key: string; success: Kn }[];
  failed_reasons: { key: string; count: number }[];
  problem_kinds: { key: string; count: number }[];
  crashes: { version: string; platform: string; people: number; reports: number }[];
  versions: { version: string; platform: string; people: number }[];
};

export type GrowthData = {
  through: string;
  steps: { label: string; n: number | null; of_prev: Kn | null }[];
  channels: { channel: string; installs: number }[] | null;
  time_to_first_task?: ({ bucket: string } & Kn)[] | null;
};

export interface SparkData {
  growth?: GrowthData;
  quality?: SparkQuality;
  overview?: Overview | null;
  usage?: Usage | null;
  activity_through?: string;
  unavailable?: string[];
  generated_at: string;
  wad: { last7: number; prev7: number; weekly: { week: string; partial: boolean; doers: number }[] };
  cohorts: {
    week: string;
    partial: boolean;
    platform: string;
    installs: number;
    settled: number;
    activated_24h: Kn;
    activated_d7: Kn;
    /** null = too early. */
    w4: Kn | null;
  }[];
  success: {
    by_provider: { key: string; success: Kn }[];
    failed_reasons: { key: string; count: number }[];
    problem_kinds: { key: string; count: number }[];
  };
  brain_unavailable_installs_24h: number;
  funnel: { step: string; k: number; n: number }[];
  /** installs query hit its row cap; older installs are missing. */
  truncated: boolean;
  channels: { channel: string; activated_24h: Kn }[];
  people: SparkPerson[];
  money?: MoneyData;
  time_to_first_task: { bucket: string; k: number; n: number }[];
  /** null = nobody has answered "how did you hear" yet. */
  heard_from: { choice: string; installs: number; activated_24h: Kn }[] | null;
  /** null = no onboarding_step seen yet. */
  setup: {
    steps: { step: string; shown: number; completed: Kn; skipped: Kn }[];
    signin_failures: SparkCount[];
    permissions: { permission: string; prompted: number; denied: Kn }[];
    unfinished: Kn | null;
  } | null;
  /** Last 30 days. Each part is null until its events were seen. */
  signals: {
    /** k = task_stopped, n = human task_started; how = the split by pressed / said / other. */
    stopped: { k: number; n: number; how: SparkCount[] } | null;
    /** ok = the actions were started (not that the work finished). people_30d is a lower bound. */
    automations: { runs: number; ok: Kn; with_brain: Kn; people_30d: number } | null;
    /** people_7d null = no 7-day figure (full access). */
    features: { feature: string; people_30d: number; people_7d: number | null }[] | null;
    /** k = people with a crash in 7 days, n = people who opened the app in 7 days (about). */
    crash: Kn | null;
    versions: { version: string; people_7d: number }[] | null;
    updates: { to_version: string; installs_30d: number }[] | null;
  };
  /** Last 60 days. null = nothing seen yet. */
  invites: {
    /** people who copied their invite link */
    copied: number;
    credited_days: number;
    referrers_credited: number;
    invited: number;
    signed_in: Kn;
    first_task: Kn;
    subscribed: Kn;
    referrers: { email: string | null; copies: number; friends: number; tasks: number; paying: number }[];
  } | null;
}

export type SparkCount = { key: string; count: number };

export async function getSpark(token: string, days: SparkDays, team: boolean): Promise<OpsEnvelope<SparkData | null> | null> {
  return adminFetch<OpsEnvelope<SparkData | null>>(token, `/ops/spark?days=${days}&team=${team ? 1 : 0}`);
}

export type Account = {
  user_id: string;
  email: string;
  created: number;
  status: string;
  trial_ends: number | null;
  voice_s: number;
  paying: boolean;
};

export type PersonHistory = {
  account: Account;
  stripe: { status: string; since: string; payments: { at: number; amount_usd: number }[] } | null;
  timeline: { at: string; kind: string; label: string; detail: string; task_id?: string | null }[];
  next_before: string | null;
  events_error: string | null;
};

export type TopTools = { tools: { name: string; count: number }[]; partial: boolean };

export type TraceSpan = {
  name: string;
  kind: string;
  start_ms: number;
  duration_ms: number;
  tool: string | null;
  error: string | null;
};

type TraceSummary = {
  task_id: string;
  started: string;
  duration_ms: number;
  status: string;
  upload_day: string;
};

type TaskTrace = TraceSummary & {
  request: string | null;
  answer: string | null;
  spans: TraceSpan[];
  detail_partial: boolean;
};

export type Trace = TraceSummary | TaskTrace | { task_id: string; upload_day: string; error: "unreadable" | "missing" };
export type Traces = { tasks: Trace[]; partial: boolean };

export function searchSparkPeople(token: string, email: string, team: boolean) {
  return adminFetch<Account[]>(token, `/ops/spark/people?${new URLSearchParams({ email, team: team ? "1" : "0" })}`);
}

export function getSparkPerson(token: string, userId: string, before: string | undefined, team: boolean) {
  const query = new URLSearchParams({ team: team ? "1" : "0" });
  if (before) query.set("before", before);
  return adminFetch<PersonHistory>(token, `/ops/spark/people/${encodeURIComponent(userId)}?${query}`);
}

export function getSparkTraces(token: string, userId: string, day: string, task: string | undefined, team: boolean, exactUpload: boolean) {
  const query = new URLSearchParams({ team: team ? "1" : "0" });
  if (task) query.set("task", task);
  if (exactUpload) query.set("exact_upload", "1");
  return adminFetch<Traces>(token, `/ops/spark/traces/${encodeURIComponent(userId)}/${encodeURIComponent(day)}?${query}`);
}

export function getSparkTools(token: string, team: boolean) {
  return adminFetch<TopTools>(token, `/ops/spark/tools?team=${team ? 1 : 0}`);
}
