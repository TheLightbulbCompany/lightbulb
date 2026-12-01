import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { People, ToolUsage } from "../people";
import { TraceViewer } from "../trace";

describe("Spark People", () => {
  it("links an email match to its account", () => {
    render(<People team={true} days={30} email="example" history={null} traces={null} matches={[{
      user_id: "user_Test", email: "sample@example.test", created: 0, status: "trialing",
      trial_ends: null, voice_s: 0, paying: false,
    }]} />);
    expect(screen.getByRole("link", { name: "sample@example.test" })).toHaveAttribute("href", "/spark?tab=people&user=user_Test&team=1&days=30");
  });

  it("shows available traces alongside missing and corrupt ones", () => {
    render(<TraceViewer selected="dlg_missing" taskHref={() => "/spark"} traces={{ partial: true, tasks: [
      { task_id: "expired-object", error: "missing", upload_day: "2026-12-01" },
      { task_id: "corrupt", error: "unreadable", upload_day: "2026-12-01" },
      {
        task_id: "dlg_fixture", status: "failed", upload_day: "2026-12-01", detail_partial: false, started: "2026-11-30T00:00:00Z", duration_ms: 50,
        request: "Open the sample app", answer: null,
        spans: [{ name: "execute_tool open_app", kind: "tool", start_ms: 10, duration_ms: 20, tool: "open_app", error: "Tool failed" }],
      },
    ] }} />);
    expect(screen.getByText(/nearby upload days checked/)).toBeInTheDocument();
    expect(screen.getByText("Trace file was removed expired-object")).toBeInTheDocument();
    expect(screen.getByText(/Unreadable trace file/)).toBeInTheDocument();
    expect(screen.getByText(/Trace results are partial/)).toBeInTheDocument();
    expect(screen.getByText("failed")).toHaveClass("text-destructive");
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
