import { describe, afterEach, expect, it, vi } from "vitest";
import { render } from "@testing-library/react";

const props = vi.hoisted(() => ({ beforeSend: undefined as undefined | ((e: { url: string }) => { url: string } | null) }));
vi.mock("@vercel/analytics/next", () => ({
  Analytics: (p: { beforeSend: (e: { url: string }) => { url: string } | null }) => { props.beforeSend = p.beforeSend; return null; },
}));

import { VercelAnalytics } from "../VercelAnalytics";

describe("VercelAnalytics", () => {
  afterEach(() => {
    props.beforeSend = undefined;
    vi.unstubAllGlobals();
    window.history.replaceState(null, "", "/");
  });

  it("does not mount the SDK on the admin host", () => {
    vi.stubGlobal("location", { ...window.location, host: "admin.thelightbulb.company" });
    render(<VercelAnalytics />);
    expect(props.beforeSend).toBeUndefined();
  });

  it("does not mount the SDK on an admin path", () => {
    window.history.replaceState(null, "", "/admin/spark");
    render(<VercelAnalytics />);
    expect(props.beforeSend).toBeUndefined();
  });

  it("drops admin pageviews during navigation", () => {
    render(<VercelAnalytics />);
    expect(props.beforeSend!({ url: "https://thelightbulb.company/admin/spark" })).toBeNull();
  });

  it("never sends an invitation's ticket or the approval card it opens", () => {
    render(<VercelAnalytics />);
    const card = encodeURIComponent("/chat?panel=teams-approval-detail&detailId=ap-secret");
    const sent = props.beforeSend!({ url: `https://thelightbulb.company/sign-in?__clerk_ticket=t&redirect_url=${card}` });
    expect(sent?.url).toBe("https://thelightbulb.company/sign-in");
  });
});
