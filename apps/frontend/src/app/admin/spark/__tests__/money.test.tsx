import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { MoneyData } from "../../_lib/api";
import { Money } from "../money";

const MONEY: MoneyData = {
  tiles: {
    mrr: { value: 40, prev: 20 },
    revenue: { value: 35, prev: 20 },
    refunds: { value: 5, prev: 0 },
    paying: { value: 2, prev: 1 },
    voice_cost: { value: 6, prev: 5 },
    margin: { value: 29, prev: 15 },
  },
  voice_cost_source: "openai",
  voice_cost_estimate: false,
  monthly: [],
  per_user: [],
  trial_to_paid: { k: 1, n: 4 },
  checks: [],
};

describe("Spark Money", () => {
  it("shows all six metrics and their change from the previous period", () => {
    render(<Money data={MONEY} days={30} team />);
    const metrics = within(screen.getByRole("region", { name: "Money metrics" }));
    for (const [label, value, comparison] of [
      ["MRR", "$40.00", "+$20.00 vs previous period"],
      ["Revenue", "$35.00", "+$15.00 vs previous period"],
      ["Refunds", "$5.00", "+$5.00 vs previous period"],
      ["Paying", "2", "+1 vs previous period"],
      ["Voice cost", "$6.00", "+$1.00 vs previous period"],
      ["Margin", "$29.00", "+$14.00 vs previous period"],
    ]) {
      const tile = within(metrics.getByText(label).parentElement!);
      expect(tile.getByText(value)).toBeTruthy();
      expect(tile.getByText(comparison)).toBeTruthy();
    }
    expect(metrics.getByText(/Last 30 days/)).toBeTruthy();
    expect(metrics.getByText(/Spark live/)).toBeTruthy();
  });

  it("keeps Stripe figures and trial counts visible when billing and comparisons are unavailable", () => {
    render(<Money days={7} team data={{
      ...MONEY,
      tiles: { ...MONEY.tiles,
        mrr: { value: 40, prev: null },
        voice_cost: { value: null, prev: 5 },
        margin: { value: null, prev: 15 },
      },
      voice_cost_source: null,
      trial_to_paid: { k: null, n: 4 },
    }} />);
    const metrics = within(screen.getByRole("region", { name: "Money metrics" }));
    expect(metrics.getByText("$40.00")).toBeTruthy();
    expect(metrics.getByText("$35.00")).toBeTruthy();
    expect(metrics.getAllByText("unavailable")).toHaveLength(2);
    expect(metrics.getAllByText("Comparison unavailable")).toHaveLength(3);
    expect(screen.getByText("Trials ended").parentElement?.textContent).toContain("4");
    expect(screen.getByText("Trial → paid").parentElement?.textContent).toContain("unavailable");
  });

  it("distinguishes tracked estimates from project billing and sorts people by voice cost", () => {
    render(<Money days={90} team={false} data={{
      ...MONEY,
      voice_cost_source: "sessions",
      voice_cost_estimate: true,
      voice_cost_prev_estimate: true,
      openai_project: { reported_usd: 8, reported_days: 89, expected_days: 90 },
      per_user: [
        { email: "low@example.test", status: "active", revenue: 20, voice_min: 10, cost: 0.75, margin: 19.25, estimate: false },
        { email: "high@example.test", status: "trial", revenue: 0, voice_min: 100, cost: 5.25, margin: -5.25, estimate: true },
      ],
    }} />);
    const [highest, lowest] = screen.getAllByRole("row").slice(1);
    expect(within(highest).getByText("high@example.test")).toBeTruthy();
    expect(within(highest).getByText("-$5.25")).toBeTruthy();
    expect(within(highest).getAllByText("estimate")).toHaveLength(2);
    expect(within(lowest).queryByText("estimate")).toBeNull();
    expect(screen.getByText(/89 of 90 UTC days/)).toBeTruthy();
    expect(screen.getByText(/from people sharing usage data/)).toBeTruthy();
    expect(within(screen.getByRole("region", { name: "Money metrics" })).getByText("Tracked voice cost")).toBeTruthy();
    expect(screen.getByText(/\+\$1\.00 vs previous period \(estimate\)/)).toBeTruthy();
    expect(screen.getByText("1 / 4 (25%)")).toBeTruthy();
  });

  it("shows monthly net revenue beside billing, including a refund-only month and missing billing", () => {
    const layout = vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue(new DOMRect(0, 0, 672, 240));
    try {
      render(<Money days={30} team data={{
        ...MONEY,
        monthly: [
          { month: "2026-10", revenue: -5, refunds: 5, voice_cost: 2.1, openai_cost: null, estimate: true },
          { month: "2026-11", revenue: 40, refunds: 0, voice_cost: 3.5, openai_cost: 3.9, estimate: false },
        ],
      }} />);
    } finally {
      layout.mockRestore();
    }
    const month = within(screen.getByRole("region", { name: "Monthly revenue and voice cost" }));
    expect(month.getByText(/Last 30 days/)).toBeTruthy();
    expect(month.getByRole("application")).toBeTruthy();
    const october = within(month.getByRole("row", { name: /2026-10/ }));
    expect(october.getByText("-$5.00")).toBeTruthy();
    expect(october.getByText("estimate")).toBeTruthy();
    expect(october.getByText("unavailable")).toBeTruthy();
    expect(month.getByRole("row", { name: /2026-11/ }).textContent).toContain("$3.90");
  });

  it("shows matches, currency differences and why a comparison could not be made", () => {
    render(<Money days={7} team data={{
      ...MONEY,
      checks: [
        { name: "OpenAI voice cost", ours: 0.015, theirs: 0.0225, ok: false, scope: "live_project", estimate: true, difference_usd: -0.0075, reason: "coverage_unverified" },
        { name: "Stripe live subscriptions", ours: 2, theirs: 2, ok: true },
      ],
    }} />);
    const openAi = within(screen.getByRole("row", { name: /OpenAI voice cost/ }));
    expect(openAi.getByText("differs by $0.0075 (estimate)")).toBeTruthy();
    expect(openAi.getByText("estimate")).toBeTruthy();
    expect(openAi.getByText(/Full project coverage/)).toBeTruthy();
    expect(screen.getByText(/A difference of up to 5% of the OpenAI billed total counts as a match/)).toBeTruthy();
    expect(screen.getByText("matches")).toBeTruthy();
  });

  it("explains why project billing cannot be reconciled with a team-filtered session total", () => {
    render(<Money days={7} team={false} data={{
      ...MONEY,
      checks: [
        { name: "OpenAI voice cost", ours: null, theirs: 6, ok: null, scope: "live_project", reason: "team_excluded" },
      ],
    }} />);
    expect(screen.getByText("couldn't check")).toBeTruthy();
    expect(screen.getByText(/includes the team/)).toBeTruthy();
  });
});
