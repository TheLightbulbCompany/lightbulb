import { render, screen, within } from "@testing-library/react";
import { renderToString } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";

const getSpark = vi.fn();
vi.mock("@clerk/nextjs/server", () => ({ auth: async () => ({ getToken: async () => "t" }) }));
vi.mock("../../_lib/api", () => ({ getSpark: (...a: unknown[]) => getSpark(...a) }));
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
      ["Channels", "Cohorts", "Funnel", "Headline", "Invites", "People", "Reliability", "Setup", "Signals", "Sources"].map((n) => [n, stub(n)]),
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
    for (const panel of ["Funnel", "Cohorts", "Channels", "People", "Invites"]) {
      expect(screen.getByText(`${panel} ok`)).toBeTruthy();
    }
  });

  it("keeps the Quality panels available on their tab", async () => {
    getSpark.mockResolvedValue({
      data: { generated_at: "now", truncated: false },
      source_state: "ok",
      errors: [],
    });
    render(await AdminSparkPage({ searchParams: Promise.resolve({ tab: "quality" }) }));
    for (const panel of ["Reliability", "Signals", "Setup", "Sources"]) {
      expect(screen.getByText(`${panel} ok`)).toBeTruthy();
    }
  });

  it.each(["growth", "quality"])("warns about the install cap on %s", async (tab) => {
    getSpark.mockResolvedValue({
      data: { generated_at: "now", truncated: true },
      source_state: "ok",
      errors: [],
    });
    render(await AdminSparkPage({ searchParams: Promise.resolve({ tab }) }));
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
    expect(screen.getByText("Setup ok")).toBeTruthy();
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
