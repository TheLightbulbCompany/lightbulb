import { fireEvent, render, screen, within } from "@testing-library/react";
import { expect, it } from "vitest";

import type { Overview as OverviewData } from "../../_lib/api";
import { Overview } from "../overview";

const metric = { value: 1, prev: 0 };
const overview: OverviewData = {
  days: 7,
  tiles: {
    users: { value: 2, prev: 1 },
    active: metric,
    new: metric,
    conversations: { value: 4, prev: 2 },
    voice_min: { value: 2.5, prev: 0.5 },
    trials: { value: 1, prev: null },
    paying: { value: 0, prev: null },
  },
  w1: { k: 1, n: 2 },
  m1: null,
  weekly: [],
  cohorts: [{ week: "2026-11-02", size: 2, people: ["fixture@example.test", "Unnamed person"], cells: [{ k: 2, n: 2 }, { k: 1, n: 2 }, null] }],
  people: [
    { email: null, user_id: null, status: null, first: "2026-11-02", last: "2026-11-09", conversations: 4, days_active: 2, voice_min: 2.5, trend: "up" },
    { email: "fixture@example.test", user_id: "test-user", status: "trial", first: null, last: null, conversations: 0, days_active: 0, voice_min: 0, trend: "flat" },
  ],
  attention: [],
};

it("shows the Overview metrics and comparisons only where history is available", () => {
  render(<Overview data={overview} />);
  for (const label of ["Users", "Active", "New", "Conversations", "Voice minutes", "Trials", "Paying"]) {
    expect(within(screen.getByRole("region", { name: "Overview metrics" })).getByText(label)).toBeTruthy();
  }
  expect(screen.getAllByText("+1 vs previous 7 days")).toHaveLength(3);
  expect(screen.getByText("1 of 2 (50%)")).toBeTruthy();
  expect(screen.getByText("Month 1 retention").parentElement?.textContent).toContain("—");
});

it("names the cohort members and marks an immature retention cell", () => {
  render(<Overview data={overview} />);
  expect(screen.getByTitle("fixture@example.test, Unnamed person")).toBeTruthy();
  expect(screen.getByText("too early")).toBeTruthy();
});

it("lists people who have never talked and sorts by conversation count", () => {
  render(<Overview data={overview} />);
  const people = within(screen.getByRole("table", { name: "People" }));
  expect(people.getByText("never talked")).toBeTruthy();
  expect(people.getByText("Unnamed person")).toBeTruthy();
  const sort = people.getByRole("button", { name: "Conversations" });
  fireEvent.click(sort);
  expect(people.getAllByRole("row")[1].textContent).toContain("fixture@example.test");
});
