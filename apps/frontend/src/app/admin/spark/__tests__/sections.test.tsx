import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { SparkData } from "../../_lib/api";
import { Cohorts, Headline, Invites, People, kn } from "../sections";

const DATA: SparkData = {
  generated_at: "2026-11-24T12:00:00Z",
  wad: { last7: 5, prev7: 3, weekly: [{ week: "2026-11-23", partial: true, doers: 2 }] },
  cohorts: [
    {
      week: "2026-11-23",
      partial: true,
      platform: "mac",
      installs: 4,
      settled: 3,
      activated_24h: { k: 2, n: 3 },
      activated_d7: { k: 0, n: 0 },
      w4: null,
    },
  ],
  brain_unavailable_installs_24h: 2,
  truncated: false,
  people: [
    { installed: "2026-11-22", platform: "mac", version: "1.0", provider: "claude", channel: "referral", furthest: "first task", last_task: null, email: "a@b.co" },
  ],
  signals: {
    stopped: { k: 3, n: 12, how: [{ key: "pressed", count: 2 }, { key: "said", count: 1 }, { key: "other", count: 0 }] },
    automations: { runs: 10, ok: { k: 8, n: 10 }, with_brain: { k: 7, n: 10 }, people_30d: 3 },
    features: [
      { feature: "push to talk", people_30d: 4, people_7d: 3 },
      { feature: "full access", people_30d: 2, people_7d: null },
    ],
    crash: { k: 2, n: 7 },
    versions: [{ version: "1.0", people_7d: 4 }],
    updates: [{ to_version: "1.1", installs_30d: 3 }],
  },
  invites: {
    copied: 6,
    credited_days: 3,
    referrers_credited: 2,
    invited: 5,
    signed_in: { k: 5, n: 5 },
    first_task: { k: 3, n: 5 },
    subscribed: { k: 1, n: 5 },
    referrers: [{ email: "ref@x.co", copies: 4, friends: 2, tasks: 1, paying: 1 }],
  },
};

const EMPTY: SparkData = {
  ...DATA,
  signals: { stopped: null, automations: null, features: null, crash: null, versions: null, updates: null },
  invites: null,
};

describe("spark sections", () => {
  it("renders invites and its no-data state", () => {
    const { rerender } = render(<Invites data={DATA} />);
    expect(screen.getByText("ref@x.co")).toBeTruthy();
    expect(screen.getByText(/did a first task 3 \/ 5 \(60%\)/)).toBeTruthy();
    rerender(<Invites data={EMPTY} />);
    expect(screen.getByText("no data yet")).toBeTruthy();
  });

  it("renders k / n (p%) and a dash without a denominator", () => {
    expect(kn({ k: 1, n: 2 })).toBe("1 / 2 (50%)");
    expect(kn({ k: 0, n: 0 })).toBe("—");
    expect(kn(null)).toBe("—");
  });

  it("renders overview sections, marks partial weeks and immature cohorts", () => {
    render(
      <>
        <Headline data={DATA} />
        <Cohorts data={DATA} />
        <People data={DATA} />
      </>,
    );
    expect(screen.getAllByText("2026-11-23 (partial)").length).toBeGreaterThan(0);
    expect(screen.getByText("too early")).toBeTruthy();
    expect(screen.getByText("2 / 3 (67%)")).toBeTruthy();
    expect(screen.getByText("a@b.co")).toBeTruthy();
  });
});
