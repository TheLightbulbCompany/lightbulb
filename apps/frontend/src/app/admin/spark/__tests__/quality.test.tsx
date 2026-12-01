import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { Quality } from "../quality";

describe("Quality", () => {
  it("labels crash counts as 30 days when other metrics show 7 days", () => {
    render(<Quality days={7} data={{
      days: 7, by_version: [], by_platform: [], by_provider: [], failed_reasons: [], problem_kinds: [],
      crashes: [{ version: "1.2.3", platform: "windows", people: 2, reports: 5 }],
      versions: [],
    }} />);

    expect(screen.getByText("PostHog · Last 7 days")).toBeTruthy();
    const heading = screen.getByText("Reported crashes by app version (last 30 days)");
    expect(within(heading.parentElement!.parentElement!).getByRole("row", { name: "1.2.3 Windows 2 5" })).toBeTruthy();
  });
});
