import { render, screen, within } from "@testing-library/react";
import { renderToString } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";

const getSpark = vi.fn();
const getSparkCheckStatus = vi.fn();
const getSparkPerson = vi.fn();
const getSparkTraces = vi.fn();
const getSparkTools = vi.fn();
vi.mock("@clerk/nextjs/server", () => ({ auth: async () => ({ getToken: async () => "t" }) }));
vi.mock("../../_lib/api", () => ({
  getSpark: (...a: unknown[]) => getSpark(...a),
  getSparkCheckStatus: (...a: unknown[]) => getSparkCheckStatus(...a),
  getSparkPerson: (...a: unknown[]) => getSparkPerson(...a),
  getSparkTraces: (...a: unknown[]) => getSparkTraces(...a),
  getSparkTools: (...a: unknown[]) => getSparkTools(...a),
}));
vi.mock("../charts", () => ({ DoersChart: () => null, WeeklyPeopleChart: () => null }));
vi.mock(import("../sections"), async (importOriginal) => {
  const stub = (name: string) => {
    const C = () => <div>{name} ok</div>;
    C.displayName = name;
    return C;
  };
  return {
    ...(await importOriginal()),
    ...Object.fromEntries(
      ["Cohorts", "Headline", "Invites", "People"].map((n) => [n, stub(n)]),
    ),
  };
});

import AdminSparkPage from "../page";

describe("spark page", () => {
  beforeEach(() => getSpark.mockReset());

  it("defaults to Overview with the team filter off and explains the exclusive UTC cutoff", async () => {
    const metric = { value: 0, prev: 0 };
    getSpark.mockResolvedValue({
      data: {
        activity_through: "2026-11-30T14:00:00+00:00",
        overview: {
          days: 7,
          tiles: { users: metric, active: metric, new: metric, conversations: metric, voice_min: metric, trials: metric, paying: metric },
          w1: null,
          m1: null,
          weekly: [],
          cohorts: [],
          people: [],
          attention: [],
        },
      },
      source_state: "ok",
      errors: [],
    });
    render(await AdminSparkPage());
    expect(getSpark).toHaveBeenCalledWith("t", 7, false);
    expect(screen.getByRole("link", { name: "Overview" }).getAttribute("aria-current")).toBe("page");
    expect(screen.getByRole("switch", { name: "Show team" }).getAttribute("aria-checked")).toBe("false");
    expect(screen.getByText(/Activity times in UTC.*ends before/)).toBeTruthy();
    expect(screen.getByText("2026-11-30 14:00 UTC")).toBeTruthy();
    expect(screen.getByRole("region", { name: "Overview metrics" })).toBeTruthy();
    expect(screen.queryByText("Headline ok")).toBeNull();
  });

  it("shows the browser-local generated time alongside an explicit UTC time", async () => {
    const generatedAt = "2026-11-30T14:00:00+00:00";
    getSpark.mockResolvedValue({
      data: { generated_at: generatedAt, truncated: false },
      source_state: "ok",
      errors: [],
    });
    const page = await AdminSparkPage({ searchParams: Promise.resolve({ tab: "growth" }) });
    const container = document.createElement("div");
    container.innerHTML = renderToString(page);
    const view = within(container);
    expect(view.getByText("UTC 2026-11-30 14:00").getAttribute("datetime")).toBe(generatedAt);

    const onRecoverableError = vi.fn();
    render(page, { container, hydrate: true, onRecoverableError });
    const local = new Date(generatedAt).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
    expect(view.getByText(local).getAttribute("datetime")).toBe(generatedAt);
    expect(view.getByText(/Generated/).textContent).toContain("(UTC 2026-11-30 14:00)");
    expect(onRecoverableError).not.toHaveBeenCalled();
  });

  it("preserves tab and team when switching range", async () => {
    getSpark.mockResolvedValue({
      data: { generated_at: "now", truncated: false },
      source_state: "ok",
      errors: [],
    });
    render(await AdminSparkPage({ searchParams: Promise.resolve({ tab: "growth", days: "30", team: "1" }) }));
    expect(getSpark).toHaveBeenCalledWith("t", 30, true);
    expect(screen.queryByText(/Generated/)).toBeNull();
    expect(screen.getByRole("link", { name: "Last 90 days" }).getAttribute("href")).toBe("/spark?tab=growth&days=90&team=1");
    expect(screen.getByRole("link", { name: "Usage" }).getAttribute("href")).toBe("/spark?tab=usage&days=30&team=1");
    const toggle = screen.getByRole("switch", { name: "Show team" }) as HTMLButtonElement;
    expect(toggle.getAttribute("aria-checked")).toBe("true");
    expect(toggle.value).toBe("0");
    expect(toggle.form?.getAttribute("action")).toBe("/spark");
    expect(new FormData(toggle.form!).get("tab")).toBe("growth");
    expect(new FormData(toggle.form!).get("days")).toBe("30");
    for (const panel of ["Cohorts", "People", "Invites"]) {
      expect(screen.getByText(`${panel} ok`)).toBeTruthy();
    }
  });

  it("names unavailable growth stages and displays available counts for the selected range", async () => {
    getSpark.mockResolvedValue({
      data: {
        growth: {
          through: "2026-11-30T14:00:00+00:00",
          steps: [
            { label: "Website visitors", n: null, of_prev: null },
            { label: "Currently linked to an account", n: 2, of_prev: { k: 2, n: 5 } },
            { label: "First conversation", n: 4, of_prev: { k: 1, n: 2 } },
          ],
          channels: [{ channel: "referral", installs: 4 }],
        },
      },
      source_state: "partial",
      errors: [{ domain: "posthog:growth_web", reason: "timeout" }],
    });
    render(await AdminSparkPage({ searchParams: Promise.resolve({ tab: "growth", days: "30" }) }));
    expect(screen.getByText(/Last 30 days through 2026-11-30 14:00 UTC/)).toBeTruthy();
    expect(screen.getByRole("row", { name: /Website visitors Unavailable/ })).toBeTruthy();
    expect(screen.getByRole("row", { name: /Currently linked to an account 2/ })).toBeTruthy();
    expect(screen.getByText(/an install may have been linked after the cutoff/)).toBeTruthy();
    expect(screen.getByText(/Historical sign-in conversion is unavailable/)).toBeTruthy();
    expect(screen.getByRole("row", { name: /First conversation 4 1 \/ 2/ })).toBeTruthy();
    expect(screen.getByRole("row", { name: /referral 4/ })).toBeTruthy();
  });

  it("renders Quality from PostHog at the selected range with the team filter honored", async () => {
    getSpark.mockResolvedValue({
      data: {
        quality: {
          days: 30,
          by_version: [{ key: "1.2.3", success: { k: 4, n: 5 } }],
          by_platform: [{ key: "windows", success: { k: 2, n: 3 } }],
          by_provider: [{ key: "claude", success: { k: 3, n: 4 } }],
          failed_reasons: [{ key: "auth", count: 2 }],
          problem_kinds: [{ key: "permission.fullDiskAccess", count: 3 }],
          crashes: [{ version: "1.2.3", platform: "windows", people: 2, reports: 5 }],
          versions: [{ version: "1.2.3", platform: "windows", people: 6 }, { version: "1.2.0", platform: "mac", people: 0 }],
        },
      },
      source_state: "ok",
      errors: [],
    });
    render(await AdminSparkPage({ searchParams: Promise.resolve({ tab: "quality", days: "30", team: "1" }) }));
    expect(getSpark).toHaveBeenCalledWith("t", 30, true);
    const quality = within(screen.getByRole("region", { name: "Quality metrics" }));
    expect(quality.getByText(/PostHog.*Last 30 days/)).toBeTruthy();
    expect(quality.getByRole("row", { name: "1.2.3 4 / 5 (80%)" })).toBeTruthy();
    expect(quality.getByRole("row", { name: "Windows 2 / 3 (67%)" })).toBeTruthy();
    expect(quality.getByRole("row", { name: "Claude 3 / 4 (75%)" })).toBeTruthy();
    expect(quality.getByRole("row", { name: "Brain authentication failed 2" })).toBeTruthy();
    expect(quality.getByRole("row", { name: "Full Disk Access missing 3" })).toBeTruthy();
    expect(quality.getByRole("row", { name: "1.2.3 Windows 2 5" })).toBeTruthy();
    expect(quality.getByRole("row", { name: "1.2.3 Windows 6" })).toBeTruthy();
    expect(quality.queryByText("1.2.0")).toBeNull();
  });

  it("shows empty Quality data separately from an unavailable read", async () => {
    getSpark.mockResolvedValue({
      data: { quality: { days: 7, by_version: [], by_platform: [], by_provider: [], failed_reasons: [], problem_kinds: [], crashes: [], versions: [] } },
      source_state: "ok",
      errors: [],
    });
    render(await AdminSparkPage({ searchParams: Promise.resolve({ tab: "quality" }) }));
    expect(screen.getAllByText("Nothing in this period")).toHaveLength(7);
  });

  it("warns about the install cap on Growth", async () => {
    getSpark.mockResolvedValue({
      data: { generated_at: "now", truncated: true },
      source_state: "ok",
      errors: [],
    });
    render(await AdminSparkPage({ searchParams: Promise.resolve({ tab: "growth" }) }));
    expect(screen.getByText(/older installs are missing/)).toBeTruthy();
  });

  it("reports a partial read when the failed section is on another tab", async () => {
    getSpark.mockResolvedValue({
      data: { generated_at: "now", truncated: false, unavailable: ["money"] },
      source_state: "partial",
      errors: [{ domain: "posthog:subs", reason: "timeout" }],
    });
    render(await AdminSparkPage({ searchParams: Promise.resolve({ tab: "quality" }) }));
    expect(screen.getByRole("alert").textContent).toContain("posthog:subs: timeout");
    expect(screen.getByRole("alert").textContent).not.toContain("marked below");
    expect(screen.getByText("Quality metrics are unavailable.")).toBeTruthy();
  });

  it("shows the error banner and no figures when queries failed", async () => {
    getSpark.mockResolvedValue({
      data: null,
      source_state: "partial",
      errors: [{ domain: "posthog:installs", reason: "timeout" }],
    });
    render(await AdminSparkPage());
    expect(screen.getByText(/posthog:installs: timeout/)).toBeTruthy();
    expect(screen.queryByText("Headline")).toBeNull();
  });

  it("shows the banner when the read itself failed", async () => {
    getSpark.mockResolvedValue(null);
    render(await AdminSparkPage());
    expect(screen.getByText(/nothing below is trustworthy/)).toBeTruthy();
    expect(screen.queryByText("Headline")).toBeNull();
  });

  it("renders the Money tab at the selected range when legacy analytics are unavailable", async () => {
    const metric = { value: 0, prev: 0 };
    getSpark.mockResolvedValue({
      data: {
        unavailable: ["money", "trials"],
        money: {
          tiles: { mrr: metric, revenue: { value: 35, prev: 20 }, refunds: metric, paying: metric, voice_cost: metric, margin: metric },
          voice_cost_source: "sessions",
          voice_cost_estimate: false,
          monthly: [],
          per_user: [],
          trial_to_paid: { k: 1, n: 4 },
          checks: [],
        },
      },
      source_state: "partial",
      errors: [{ domain: "posthog:subs", reason: "timeout" }],
    });
    render(await AdminSparkPage({ searchParams: Promise.resolve({ tab: "money", days: "90" }) }));
    expect(getSpark).toHaveBeenCalledWith("t", 90, false);
    expect(screen.getByRole("link", { name: "Money" }).getAttribute("aria-current")).toBe("page");
    expect(screen.getByText(/Last 90 days .*compared/)).toBeTruthy();
    expect(screen.getByText("$35.00")).toBeTruthy();
    expect(screen.getByText("1 / 4 (25%)")).toBeTruthy();
    expect(screen.queryByText(/panels use their own reporting periods/)).toBeNull();
  });

  it("shows Money as unavailable when the API has no Money figures", async () => {
    getSpark.mockResolvedValue({
      data: { money: { subs: null, voice: null } },
      source_state: "ok",
      errors: [],
    });
    render(await AdminSparkPage({ searchParams: Promise.resolve({ tab: "money" }) }));
    expect(screen.getByText("Money metrics are unavailable.")).toBeTruthy();
  });
});

describe("Spark People page", () => {
  beforeEach(() => getSparkCheckStatus.mockReset());
  it("uses exact upload lookup for summary links and nearby lookup for timeline links", async () => {
    getSparkPerson.mockResolvedValue({
      account: { user_id: "user_Test", created: 0, status: "trialing", voice_s: 0 },
      stripe: null, next_before: null, events_error: null,
      timeline: [{ at: "2026-11-29T23:59:00Z", label: "Task started", task_id: "dlg_sample" }],
    });
    getSparkTraces.mockResolvedValue({ partial: false, tasks: [{
      task_id: "dlg_sample", upload_day: "2026-11-30", started: "2026-11-29T23:59:00Z",
      status: "done", duration_ms: 50,
    }] });
    const { unmount } = render(await AdminSparkPage({ searchParams: Promise.resolve({
      tab: "people", user: "user_Test", day: "2026-11-30",
    }) }));
    const [summary, timeline] = ["View task details", "View trace"].map((name) =>
      new URL(screen.getByRole("link", { name }).getAttribute("href")!, "https://example.test").searchParams
    );
    expect(summary.get("exact_upload")).toBe("1");
    expect(timeline.has("exact_upload")).toBe(false);
    unmount();

    await AdminSparkPage({ searchParams: Promise.resolve(Object.fromEntries(summary)) });
    expect(getSparkTraces).toHaveBeenLastCalledWith("t", "user_Test", "2026-11-30", "dlg_sample", false, true);
    await AdminSparkPage({ searchParams: Promise.resolve(Object.fromEntries(timeline)) });
    expect(getSparkTraces).toHaveBeenLastCalledWith("t", "user_Test", "2026-11-29", "dlg_sample", false, false);
  });

  it.each([true, false, null])("loads traces and displays nightly status when available (%s)", async (warning) => {
    getSpark.mockClear();
    getSparkCheckStatus.mockResolvedValue(warning === null ? null : { needs_attention: warning });
    getSparkPerson.mockResolvedValue({
      account: { user_id: "user_Test", email: "sample@example.test", created: 0, status: "trialing", trial_ends: null, voice_s: 0 },
      stripe: null, timeline: [], next_before: null, events_error: null,
    });
    getSparkTraces.mockResolvedValue({ tasks: [], partial: false });
    render(await AdminSparkPage({ searchParams: Promise.resolve({ tab: "people", user: "user_Test", day: "2026-11-30", team: "1" }) }));
    expect(getSpark).not.toHaveBeenCalled();
    expect(getSparkCheckStatus).toHaveBeenCalledWith("t");
    const status = screen.queryByRole("link", { name: "Nightly data checks need attention" });
    if (warning) expect(status).toHaveAttribute("href", "/spark?tab=money&days=7&team=1#data-checks");
    else expect(status).toBeNull();
    expect(getSparkPerson).toHaveBeenCalledWith("t", "user_Test", undefined, true);
    expect(getSparkTraces).toHaveBeenCalledWith("t", "user_Test", "2026-11-30", undefined, true, false);
    expect(screen.getByRole("heading", { name: "sample@example.test" })).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: "Show team" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByRole("button", { name: "Retry this page" })).toBeInTheDocument();
    expect(screen.getByText("No task traces read for this UTC upload day.")).toBeInTheDocument();
  });
});

describe("nightly Spark data checks", () => {
  const ran_at = "2026-11-30T07:00:00Z";
  const voice = { name: "Voice cost yesterday", ours: 3.7, theirs: 4.1 };
  const response = (report: unknown) => ({
    data: { checks_only: true, checks: report },
    source_state: "partial",
    errors: [{ domain: "dynamodb:accounts", reason: "timeout" }],
  });

  it("shows a header warning and the comparison in Overview even when metrics could not load", async () => {
    getSpark.mockResolvedValue(response({ ran_at, stale: false, checks: [{ ...voice, ok: false, detail: "raw source rows" }] }));
    render(await AdminSparkPage());
    expect(screen.getByRole("link", { name: "Nightly data checks need attention" })).toBeTruthy();
    expect(screen.getByText("Needs attention")).toBeTruthy();
    expect(screen.getByText("Voice cost: OpenAI $4.10, ours $3.70 (10% apart)")).toBeTruthy();
    expect(screen.queryByText("raw source rows")).toBeNull();
  });

  it("reports a stale run with its time instead of reading it as a current mismatch", async () => {
    getSpark.mockResolvedValue(response({ ran_at, stale: true, checks: [{ ...voice, ok: false }] }));
    render(await AdminSparkPage({ searchParams: Promise.resolve({ tab: "money" }) }));
    expect(screen.getByText("Data checks")).toBeTruthy();
    const status = screen.getByText(/The nightly check hasn't run since/);
    expect(within(status).getByRole("time").getAttribute("datetime")).toBe(ran_at);
    expect(screen.queryByText(/apart/)).toBeNull();
  });

  it("confirms the last successful check with a time in the browser's time zone", async () => {
    getSpark.mockResolvedValue(response({ ran_at, stale: false, checks: [{ ...voice, ours: 4.1, ok: true }] }));
    render(await AdminSparkPage({ searchParams: Promise.resolve({ tab: "money" }) }));
    const status = screen.getByText(/All numbers match \(checked/);
    const local = new Date(ran_at).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
    expect(within(status).getByText(local).getAttribute("datetime")).toBe(ran_at);
    expect(screen.queryByRole("link", { name: "Nightly data checks need attention" })).toBeNull();
  });

  it("shows different amounts for a sub-cent discrepancy against zero", async () => {
    getSpark.mockResolvedValue(response({ ran_at, stale: false, checks: [{ ...voice, ours: 0.004, theirs: 0, ok: false }] }));
    render(await AdminSparkPage({ searchParams: Promise.resolve({ tab: "money" }) }));
    expect(screen.getByText("Voice cost: OpenAI $0.00, ours $0.004")).toBeTruthy();
  });

  it("explains why voice billing could not be reconciled", async () => {
    const explanation = "OpenAI Costs API bucket unavailable. 2 voice closes lacked pricing from reported GPT-Live usage.";
    getSpark.mockResolvedValue(response({ ran_at, stale: false, checks: [{ ...voice, ok: null, explanation }] }));
    render(await AdminSparkPage({ searchParams: Promise.resolve({ tab: "money" }) }));
    expect(screen.getByText(explanation)).toBeTruthy();
  });

  it.each([
    [{ ran_at: null, stale: true, checks: [] }, "The nightly check hasn't run yet."],
    [{ ran_at: null, stale: true, checks: [], unavailable: true }, "The nightly check result is unavailable."],
    [{ ran_at, stale: false, checks: [{ ...voice, ok: null }] }, "Voice cost: comparison unavailable."],
  ])("distinguishes incomplete check states", async (report, copy) => {
    getSpark.mockResolvedValue(response(report));
    render(await AdminSparkPage({ searchParams: Promise.resolve({ tab: "money" }) }));
    expect(screen.getByText(copy)).toBeTruthy();
    expect(screen.queryByText(/All numbers match/)).toBeNull();
  });
});
