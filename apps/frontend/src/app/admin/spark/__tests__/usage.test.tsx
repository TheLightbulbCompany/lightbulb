import { fireEvent, render, screen, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import type { Usage } from "../../_lib/api";
import AdminSparkPage from "../page";

const getSpark = vi.hoisted(() => vi.fn());
vi.mock("@clerk/nextjs/server", () => ({ auth: async () => ({ getToken: async () => "t" }) }));
vi.mock("../../_lib/api", () => ({
  getSpark,
  getSparkTools: async () => ({ tools: [{ name: "open_app", count: 3 }], partial: false }),
}));

const usage: Usage = {
  days: 7,
  weekly: [{ week: "2026-11-23", conversations: 12, voice_min: 5, typed: 3, people: 2 }],
  days_active: { "2": 1, "3": 1 },
  habit: 2.5,
  by_hour: Array.from({ length: 24 }, (_, hour) => hour === 14 ? 12 : 0),
  voice_vs_typed: { voice: 9, typed: 3 },
  comebacks: 2,
};

const features = [{ feature: "Full access", people_30d: 64, people_7d: null }];
const providers = [{ key: "Example", success: { k: 3, n: 4 } }];

async function renderUsage(activity: Usage | null, unavailable: string[] = [], failingQueries: string[] = []) {
  getSpark.mockResolvedValue({
    data: { usage: activity, signals: { features }, success: { by_provider: providers }, unavailable },
    source_state: failingQueries.length ? "partial" : "ok",
    errors: failingQueries.map((query) => ({ domain: `posthog:${query}`, reason: "timeout" })),
  });
  render(await AdminSparkPage({ searchParams: Promise.resolve({ tab: "usage" }) }));
}

it("shows conversation activity in the selected range and labels the fixed reporting windows", async () => {
  await renderUsage(usage);

  expect(screen.getByRole("heading", { name: "What people use Spark for" })).toBeTruthy();
  expect(screen.getByText("open_app")).toBeTruthy();
  expect(screen.getByRole("heading", { name: "Weekly conversations" })).toBeTruthy();
  expect(within(screen.getByRole("list", { name: "Weekly conversations" })).getByText("2026-11-23")).toBeTruthy();
  expect(screen.getByRole("link", { name: "Usage" }).getAttribute("aria-current")).toBe("page");
  expect(screen.getByRole("heading", { name: "Days a week people talk to Spark" })).toBeTruthy();
  const distribution = within(screen.getByRole("list", { name: /Days a week/ }));
  expect(distribution.getAllByRole("listitem")).toHaveLength(7);
  expect(distribution.getByText("7 days")).toBeTruthy();
  expect(screen.getByText("2.5 days")).toBeTruthy();
  expect(screen.getByText(/partial weeks.*selected range/i)).toBeTruthy();

  fireEvent.click(screen.getByText("Show hourly counts"));
  const hours = within(screen.getByRole("list", { name: "Conversations by hour (UTC)" }));
  expect(hours.getAllByRole("listitem")).toHaveLength(24);
  expect(hours.getByText("14:00").parentElement?.textContent).toContain("12");
  expect(hours.getByText("23:00")).toBeVisible();
  expect(screen.getByText("9 (75%)")).toBeTruthy();
  expect(screen.getByText("3 (25%)")).toBeTruthy();
  expect(screen.getByText("Comebacks").parentElement?.textContent).toContain("2");
  expect(screen.getByText(/last full UTC week/i)).toBeTruthy();

  expect(screen.getByRole("heading", { name: "Features" })).toBeTruthy();
  expect(screen.getByRole("columnheader", { name: "People, last 7 days" })).toBeTruthy();
  expect(screen.getByRole("columnheader", { name: "People, last 30 days" })).toBeTruthy();
  expect(screen.getByRole("cell", { name: "Full access" })).toBeTruthy();
  expect(screen.getByRole("heading", { name: "Brains" })).toBeTruthy();
  expect(screen.getByText(/Tasks in the last 30 days/)).toBeTruthy();
  expect(screen.getByText(/brain choice in the last 180 days/)).toBeTruthy();
  expect(screen.getByRole("cell", { name: "3 / 4 (75%)" })).toBeTruthy();
});

it("keeps the fixed-window panels when the selected range is empty", async () => {
  await renderUsage({
    ...usage,
    weekly: [{ ...usage.weekly[0], conversations: 0, voice_min: 0, typed: 0, people: 0 }],
    days_active: {},
    habit: null,
    by_hour: Array<number>(24).fill(0),
    voice_vs_typed: { voice: 0, typed: 0 },
  });

  expect(screen.getByText("No conversations in this period")).toBeTruthy();
  expect(screen.queryByRole("list", { name: "Weekly conversations" })).toBeNull();
  expect(screen.queryByRole("list", { name: /Days a week/ })).toBeNull();
  expect(screen.queryByRole("list", { name: /Conversations by hour/ })).toBeNull();
  expect(screen.queryByRole("heading", { name: "Voice vs typed" })).toBeNull();
  expect(screen.getByText("Comebacks").parentElement?.textContent).toContain("2");
  expect(screen.getByRole("cell", { name: "Full access" })).toBeTruthy();
  expect(screen.getByRole("cell", { name: "Example" })).toBeTruthy();
});

it.each([
  ["conversations", "usage", "Couldn't load conversation activity.", "Full access", "Example"],
  ["signals", "signals", "Couldn't load features.", "Weekly conversations", "Example"],
  ["success_provider", "success", "Couldn't load brains.", "Weekly conversations", "Full access"],
])("keeps other Usage sections when %s fails", async (query, section, message, first, second) => {
  await renderUsage(section === "usage" ? null : usage, [section], [query]);

  expect(screen.getByText(message)).toBeTruthy();
  expect(screen.getByText(first)).toBeTruthy();
  expect(screen.getByText(second)).toBeTruthy();
});

it("keeps Brains when another reliability query fails", async () => {
  await renderUsage(usage, ["success"], ["success_weekly"]);

  expect(screen.getByRole("cell", { name: "Example" })).toBeTruthy();
});

it("explains that comebacks count people returning after a gap", async () => {
  await renderUsage(usage);

  expect(screen.getByText(/after a full week away.*had talked before/i)).toBeTruthy();
});
