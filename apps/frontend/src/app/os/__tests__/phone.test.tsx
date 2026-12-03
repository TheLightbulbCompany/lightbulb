// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { renderToString } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import OsPage from "../page";
import { DownloadBlock } from "../OsInvite";
import { ON_PHONE, isPhoneAgent } from "../SparkDownload";

const s = vi.hoisted(() => ({ query: "", signedIn: false }));
vi.mock("next/navigation", () => ({ useSearchParams: () => new URLSearchParams(s.query) }));
const capture = vi.hoisted(() => vi.fn());
vi.mock("@/lib/analytics", () => ({ capture }));
vi.mock("@/components/landing/Navbar", () => ({ Navbar: () => null }));
vi.mock("@/components/landing/Footer", () => ({ Footer: () => null }));
vi.mock("next/font/google", () => ({ Bricolage_Grotesque: () => ({ variable: "" }), Silkscreen: () => ({ variable: "" }) }));
vi.mock("@clerk/nextjs", () => ({
  useAuth: () => ({ isLoaded: true, isSignedIn: s.signedIn }),
  SignUp: () => <div data-testid="clerk-sign-up" />,
}));
const api = vi.hoisted(() => ({ post: vi.fn(async () => ({})), get: vi.fn() }));
vi.mock("@/lib/api", () => ({ useApi: () => api }));

const IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1";
const MAC = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/18.0 Safari/605.1.15";
const CODE = "0TestCodeNotARealPerson0000";

const ua = (value: string) => vi.spyOn(navigator, "userAgent", "get").mockReturnValue(value);

beforeEach(() => {
  vi.clearAllMocks();
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) =>
      url.endsWith("/os/config") ? { ok: true, json: async () => ({ priceText: "$20/month", trialDays: 3 }) } : { status: 302 },
    ),
  );
  s.query = "";
  s.signedIn = false;
  window.history.replaceState(null, "", "/os");
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("isPhoneAgent", () => {
  it("phones and tablets, including an iPad that calls itself a Mac", () => {
    expect(isPhoneAgent(IPHONE, 5)).toBe(true);
    expect(isPhoneAgent("Mozilla/5.0 (Linux; Android 14; Pixel 8)", 5)).toBe(true);
    expect(isPhoneAgent(MAC, 5)).toBe(true);
    expect(isPhoneAgent(MAC, 0)).toBe(false);
  });
});

describe("/os on a phone", () => {
  it("replaces both download buttons with the Mac line, a copy and an email of the link", async () => {
    ua(IPHONE);
    const writeText = vi.fn(async () => undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    render(await OsPage());
    expect(screen.queryByRole("link", { name: "Download for Mac" })).toBeNull();
    expect(screen.getAllByText(ON_PHONE)).toHaveLength(2);
    const mail = screen.getAllByRole("link", { name: "Email me the link" })[0];
    expect(mail.getAttribute("href")).toBe(
      `mailto:?subject=Spark&body=${encodeURIComponent(`${window.location.origin}/os`)}`,
    );
    fireEvent.click(screen.getAllByRole("button", { name: "Copy link" })[0]);
    await waitFor(() => expect(screen.getByRole("button", { name: "Copied" })).toBeInTheDocument());
    expect(writeText).toHaveBeenCalledWith(`${window.location.origin}/os`);
  });

  it("an invite keeps its code in the link, and the sign-up form stays without a download", async () => {
    ua(IPHONE);
    s.query = `ref=${CODE}`;
    window.history.replaceState(null, "", `/os?ref=${CODE}`);
    render(await OsPage());
    expect(screen.getByTestId("clerk-sign-up")).toBeInTheDocument();
    expect(screen.queryByText("Skip, just download")).toBeNull();
    const mail = screen.getAllByRole("link", { name: "Email me the link" })[0];
    expect(decodeURIComponent(mail.getAttribute("href") ?? "")).toContain(`/os?ref=${CODE}`);
  });

  it("after signing up on the phone: the Mac line, not a download", async () => {
    ua(IPHONE);
    s.query = `ref=${CODE}`;
    s.signedIn = true;
    render(await OsPage());
    await waitFor(() => expect(screen.getAllByText(ON_PHONE)).toHaveLength(2));
    expect(screen.queryByRole("link", { name: "Download for Mac" })).toBeNull();
  });

  it("a Windows PC gets the Windows installer, the warning, ARM and Mac links", async () => {
    ua("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/142.0 Safari/537.36");
    render(await OsPage());
    const win = screen.getAllByRole("link", { name: "Download for Windows" });
    expect(win.map((a) => a.getAttribute("href"))).toEqual(["/download/spark-windows", "/download/spark-windows"]);
    expect(screen.getAllByText(/click More info, then Run anyway/)).toHaveLength(2);
    expect(screen.getAllByRole("link", { name: "Download for ARM" })[0]).toHaveAttribute("href", "/download/spark-windows-arm64");
    expect(screen.getAllByRole("link", { name: "download for Mac" })[0]).toHaveAttribute("href", "/download/spark");
    fireEvent.click(win[0]);
    expect(capture).toHaveBeenCalledWith("spark_download_clicked", { source: "os_hero", platform: "windows" });
  });

  it("a Windows PC reads PC wording and the Ctrl+Win key", async () => {
    ua("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/142.0 Safari/537.36");
    s.signedIn = false;
    vi.stubEnv("SPARK_SHORT_PAGE", "");
    const { container } = render(await OsPage());
    const text = container.textContent ?? "";
    expect(text).toContain("Talk to your PC.");
    expect(text).toContain("Hold Ctrl+Win, say it, and Spark does it.");
    expect(text).toContain("stay on your PC.");
    expect(text).not.toMatch(/your Mac|Hold fn/);
    expect(container.querySelector("#fnkey")?.textContent).toBe("ctrl + win");
    vi.unstubAllEnvs();
  });

  it("a Mac still gets the downloads", async () => {
    ua(MAC);
    render(await OsPage());
    expect(screen.getAllByRole("link", { name: "Download for Mac" })).toHaveLength(2);
    expect(screen.queryByText(ON_PHONE)).toBeNull();
  });

  it("the server HTML always carries the download (crawlers; the hero's Suspense fallback)", () => {
    ua(IPHONE);
    const html = renderToString(<DownloadBlock ready source="os_hero" />);
    expect(html).toContain('href="/download/spark"');
    expect(html).not.toContain(ON_PHONE);
  });
});
