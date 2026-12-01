import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { People, ToolUsage } from "../people";
import { TraceViewer } from "../trace";

describe("Spark People", () => {
  it("links an email match to its account", () => {
    render(<People email="example" history={null} traces={null} matches={[{
      user_id: "user_Test", email: "sample@example.test", created: 0, status: "trialing",
      trial_ends: null, voice_s: 0, paying: false,
    }]} />);
    expect(screen.getByRole("link", { name: "sample@example.test" })).toHaveAttribute("href", "/spark?tab=people&user=user_Test");
  });

  it("shows available traces alongside missing and corrupt ones", () => {
    render(<TraceViewer selected="dlg_missing" traces={[
      { task_id: "corrupt", error: "unreadable" },
      {
        task_id: "dlg_fixture", started: "2026-11-30T00:00:00Z", duration_ms: 50,
        request: "Open the sample app", answer: null,
        spans: [{ name: "execute_tool open_app", kind: "tool", start_ms: 10, duration_ms: 20, tool: "open_app", error: "Tool failed" }],
      },
    ]} />);
    expect(screen.getAllByText(/Trace unavailable/)).toHaveLength(2);
    expect(screen.getByText("Open the sample app")).toBeInTheDocument();
    expect(screen.getByText("open_app")).toBeInTheDocument();
    expect(screen.getByText("Tool failed")).toHaveClass("text-destructive");
    expect(screen.getByText("10 ms · 20 ms")).toBeInTheDocument();
  });

  it("labels tool counts from a capped scan", () => {
    render(<ToolUsage data={{ tools: [{ name: "open_app", count: 12 }], partial: true }} />);
    expect(screen.getByText(/partial set/)).toBeInTheDocument();
    expect(screen.getByText("12")).toBeInTheDocument();
  });
});
