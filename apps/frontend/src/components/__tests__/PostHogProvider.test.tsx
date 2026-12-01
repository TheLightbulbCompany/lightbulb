import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen } from "@testing-library/react";
import React from "react";

// Mock posthog-js before any imports that use it
const mockInit = vi.fn();
const mockCapture = vi.fn();
const mockCaptureException = vi.fn();
const mockIdentify = vi.fn();
const mockOptedOut = vi.fn(() => false);
const mockReset = vi.fn();
const mockOptOut = vi.fn();
const mockOptIn = vi.fn();
const mockRegister = vi.fn();
const mockSetConfig = vi.fn();
const mockStopRecording = vi.fn();
const mockStartRecording = vi.fn();
const mockRouterState = vi.hoisted(() => ({
  pathname: "/",
  search: "",
}));
const mockClerkState = vi.hoisted(() => ({
  isSignedIn: false,
  userId: null as string | null,
  user: null as null | {
    primaryEmailAddress?: { emailAddress?: string };
    firstName?: string | null;
    lastName?: string | null;
  },
}));

vi.mock("posthog-js", () => {
  const posthog = {
    __loaded: true,
    init: mockInit,
    capture: mockCapture,
    captureException: mockCaptureException,
    identify: mockIdentify,
    has_opted_out_capturing: mockOptedOut,
    reset: mockReset,
    opt_out_capturing: mockOptOut,
    opt_in_capturing: mockOptIn,
    register: mockRegister,
    set_config: mockSetConfig,
    stopSessionRecording: mockStopRecording,
    startSessionRecording: mockStartRecording,
  };
  return { default: posthog };
});

vi.mock("posthog-js/react", () => ({
  PostHogProvider: ({ children }: { children: React.ReactNode }) => (
    <div data-testid="ph-provider">{children}</div>
  ),
}));

vi.mock("@clerk/nextjs", () => ({
  useAuth: () => ({ isLoaded: true, isSignedIn: mockClerkState.isSignedIn, userId: mockClerkState.userId }),
  useUser: () => ({ user: mockClerkState.user }),
}));

const mockParamsCache = vi.hoisted(() => new Map<string, URLSearchParams>());
vi.mock("next/navigation", () => ({
  usePathname: () => mockRouterState.pathname,
  // Stable per search string, like the real hook between navigations —
  // otherwise every render hands the effect a new object and the double-
  // fire regression test would pass for the wrong reason.
  useSearchParams: () => {
    let p = mockParamsCache.get(mockRouterState.search);
    if (!p) {
      p = new URLSearchParams(mockRouterState.search);
      mockParamsCache.set(mockRouterState.search, p);
    }
    return p;
  },
}));

describe("PostHogProvider", () => {
  function navigate(path: string) {
    window.history.replaceState({}, "", path);
    const { pathname, search } = new URL(path, "https://thelightbulb.company");
    vi.stubGlobal("location", { ...window.location, host: "thelightbulb.company", hostname: "thelightbulb.company", pathname, search });
  }

  beforeEach(() => window.sessionStorage.clear());
  const originalKey = process.env.NEXT_PUBLIC_POSTHOG_KEY;

  afterEach(() => {
    vi.unstubAllGlobals();
    if (originalKey === undefined) {
      delete process.env.NEXT_PUBLIC_POSTHOG_KEY;
    } else {
      process.env.NEXT_PUBLIC_POSTHOG_KEY = originalKey;
    }
  });

  beforeEach(() => {
    vi.resetModules();
    mockInit.mockClear();
    mockCapture.mockClear();
    mockCaptureException.mockClear();
    mockIdentify.mockClear();
    mockOptedOut.mockReset().mockReturnValue(false);
    mockReset.mockClear();
    mockRegister.mockClear();
    mockSetConfig.mockClear();
    mockStopRecording.mockClear();
    mockStartRecording.mockClear();
    document.body.classList.remove("ph-no-capture");
    navigate("/");
    mockRouterState.pathname = "/";
    mockRouterState.search = "";
    mockClerkState.isSignedIn = false;
    mockClerkState.userId = null;
    mockClerkState.user = null;
    window.localStorage.clear();
    delete process.env.NEXT_PUBLIC_POSTHOG_KEY;
  });

  it("does NOT initialize PostHog when NEXT_PUBLIC_POSTHOG_KEY is not set", async () => {
    delete process.env.NEXT_PUBLIC_POSTHOG_KEY;

    const mod = await import("../PostHogProvider");
    render(
      <mod.PostHogProvider>
        <div>child content</div>
      </mod.PostHogProvider>
    );

    expect(mockInit).not.toHaveBeenCalled();
  });

  it.each(["admin.thelightbulb.company", "dev.thelightbulb.company", "admin.dev.thelightbulb.company", "preview.vercel.app", "localhost"])(
    "renders children without initializing or identifying on %s even when a key is present",
    async (hostname) => {
      process.env.NEXT_PUBLIC_POSTHOG_KEY = "phc_test_key_123";
      vi.stubGlobal("location", { ...window.location, host: hostname, hostname });
      mockClerkState.isSignedIn = true;
      mockClerkState.userId = "user_test_123";

      const mod = await import("../PostHogProvider");
      render(<mod.PostHogProvider><div>child content</div></mod.PostHogProvider>);

      expect(screen.getByText("child content")).toBeInTheDocument();
      expect(mockInit).not.toHaveBeenCalled();
      expect(mockIdentify).not.toHaveBeenCalled();
      window.dispatchEvent(new ErrorEvent("error", { message: "Synthetic error" }));
      expect(mockCaptureException).not.toHaveBeenCalled();
    },
  );

  it("skips initialization on a direct admin path", async () => {
    process.env.NEXT_PUBLIC_POSTHOG_KEY = "phc_test_key_123";
    navigate("/admin/spark");
    const { PostHogProvider } = await import("../PostHogProvider");
    render(<PostHogProvider><div /></PostHogProvider>);
    expect(mockInit).not.toHaveBeenCalled();
  });

  it("drops events during navigation and disables replay on admin paths", async () => {
    process.env.NEXT_PUBLIC_POSTHOG_KEY = "phc_test_key_123";
    const { PostHogProvider } = await import("../PostHogProvider");
    const { rerender } = render(<PostHogProvider><div /></PostHogProvider>);
    const { before_send: send } = mockInit.mock.calls[0][1];
    navigate("/admin/spark");
    expect(send({ event: "$pageview", properties: {} })).toBeNull();
    expect(send({ event: "$snapshot", properties: {} })).toBeNull();
    mockRouterState.pathname = "/admin/spark";
    rerender(<PostHogProvider><div /></PostHogProvider>);
    expect(mockSetConfig).toHaveBeenCalledWith({ disable_session_recording: true });

    navigate("/os");
    mockRouterState.pathname = "/os";
    rerender(<PostHogProvider><div /></PostHogProvider>);
    expect(mockSetConfig).toHaveBeenLastCalledWith({ disable_session_recording: false });
    expect(send({ event: "$pageview", properties: {} })).not.toBeNull();
  });

  it("initializes PostHog with session_recording + same-origin api_host when key is set", async () => {
    process.env.NEXT_PUBLIC_POSTHOG_KEY = "phc_test_key_123";

    const mod = await import("../PostHogProvider");
    render(
      <mod.PostHogProvider>
        <div>child content</div>
      </mod.PostHogProvider>
    );

    expect(mockInit).toHaveBeenCalledTimes(1);
    const [key, opts] = mockInit.mock.calls[0] as [string, Record<string, unknown>];
    expect(key).toBe("phc_test_key_123");
    // Same-origin proxy (see the next.config.ts /ingest rewrite) — not
    // the env-var driven host from the old test.
    expect(opts.api_host).toBe("/ingest");
    expect(opts.ui_host).toBe("https://us.posthog.com");
    expect(opts.person_profiles).toBe("identified_only");
    expect(opts.capture_pageview).toBe("history_change"); // the SDK's own page views: on load and on each navigation
    expect(opts.capture_pageleave).toBe(false);
    expect(opts.autocapture).toBe(false);
    // Session replay masking defaults.
    const recording = opts.session_recording as {
      sampleRate: number;
      maskAllInputs: boolean;
      blockSelector: string;
      maskCapturedNetworkRequestFn: (request: { name: string; requestBody?: string }) => { name: string; requestBody?: string };
    };
    // Every session is recorded while signups are few (2026-09-30).
    expect(recording.sampleRate).toBe(1);
    expect(recording.maskAllInputs).toBe(true);
    expect(recording.blockSelector).toBe("[data-private]");
    expect(recording.maskCapturedNetworkRequestFn({ name: "https://thelightbulb.company/chat?path=/private", requestBody: "secret" }))
      .toMatchObject({ name: "https://thelightbulb.company/chat", requestBody: undefined });
    type Capture = { event?: string; properties: Record<string, unknown>; $set?: Record<string, unknown>; $set_once?: Record<string, unknown> };
    const beforeSend = opts.before_send as (event: Capture) => Capture | null;
    expect(beforeSend({ properties: { $current_url: "/sign-in?__clerk_ticket=t" } })?.properties.$current_url)
      .toBe("/sign-in");
    const person = beforeSend({
      event: "$identify",
      properties: {
        $session_entry_url: "/sign-in?__clerk_ticket=t",
        $set_once: { $initial_current_url: "/sign-in?__clerk_ticket=t" },
      },
      $set: { $current_url: "/sign-in?__clerk_ticket=t" },
      $set_once: { $initial_current_url: "/sign-in?__clerk_ticket=t", $initial_referrer: "/sign-in?__clerk_ticket=t" },
    });
    expect(person?.properties.$session_entry_url).toBe("/sign-in");
    expect(person?.properties.$set_once).toEqual({ $initial_current_url: "/sign-in" });
    expect(person?.$set).toEqual({ $current_url: "/sign-in" });
    expect(person?.$set_once).toEqual({ $initial_current_url: "/sign-in", $initial_referrer: "/sign-in" });
    const replay = beforeSend({ event: "$snapshot", properties: { $snapshot_data: [
      { type: 4, data: { href: "https://thelightbulb.company/sign-in?__clerk_ticket=t" } },
      { type: 5, data: { tag: "$url_changed", payload: { href: "/sign-in?__clerk_ticket=t" } } },
    ] } });
    expect(replay?.properties.$snapshot_data).toEqual([
      { type: 4, data: { href: "https://thelightbulb.company/sign-in" } },
      { type: 5, data: { tag: "$url_changed", payload: { href: "/sign-in" } } },
    ]);
  });

  it("renders children when NEXT_PUBLIC_POSTHOG_KEY is not set", async () => {
    delete process.env.NEXT_PUBLIC_POSTHOG_KEY;

    const mod = await import("../PostHogProvider");
    render(
      <mod.PostHogProvider>
        <div data-testid="child">Hello</div>
      </mod.PostHogProvider>
    );

    expect(screen.getByTestId("child")).toBeTruthy();
    expect(screen.getByText("Hello")).toBeTruthy();
  });

  it("renders children when NEXT_PUBLIC_POSTHOG_KEY is set", async () => {
    process.env.NEXT_PUBLIC_POSTHOG_KEY = "phc_test_key_123";

    const mod = await import("../PostHogProvider");
    render(
      <mod.PostHogProvider>
        <div data-testid="child">Hello</div>
      </mod.PostHogProvider>
    );

    expect(screen.getByTestId("child")).toBeTruthy();
    expect(screen.getByText("Hello")).toBeTruthy();
  });

  it("identifies the signed-in person with their email only", async () => {
    process.env.NEXT_PUBLIC_POSTHOG_KEY = "phc_test_key_123";
    mockClerkState.isSignedIn = true;
    mockClerkState.userId = "user_123";
    navigate("/sign-in");
    mockClerkState.user = {
      primaryEmailAddress: { emailAddress: "user@example.com" },
      firstName: "A",
      lastName: "User",
    };

    const mod = await import("../PostHogProvider");
    render(<mod.PostHogProvider><div>child</div></mod.PostHogProvider>);

    expect(mockIdentify).toHaveBeenCalledTimes(1);
    expect(mockIdentify).toHaveBeenCalledWith("user_123", { email: "user@example.com" });
  });

  it("sets original Spark landing attribution once on identify", async () => {
    process.env.NEXT_PUBLIC_POSTHOG_KEY = "phc_test_key_123";
    navigate("/os?utm_source=launch&utm_campaign=first");
    const referrer = vi.spyOn(document, "referrer", "get").mockReturnValue("https://example.com/private?q=ticket");
    try {
      const { PostHogProvider } = await import("../PostHogProvider");
      const { rerender } = render(<PostHogProvider><div /></PostHogProvider>);

      navigate("/sign-in?utm_source=later");
      mockClerkState.isSignedIn = true;
      mockClerkState.userId = "user_123";
      rerender(<PostHogProvider><div /></PostHogProvider>);

      expect(mockIdentify).toHaveBeenCalledWith(
        "user_123", { email: undefined },
        { spark_first_touch: expect.any(String) },
      );
      expect(JSON.parse(mockIdentify.mock.calls[0][2].spark_first_touch)).toEqual({
        at: expect.any(String), version: 1, utm_source: "launch", utm_campaign: "first", referrer: "https://example.com",
      });
    } finally {
      referrer.mockRestore();
    }
  });

  it("does not carry a landing from when PostHog capture was opted out", async () => {
    process.env.NEXT_PUBLIC_POSTHOG_KEY = "phc_test_key_123";
    mockOptedOut.mockReturnValue(true);
    navigate("/os?utm_source=private");
    const { PostHogProvider } = await import("../PostHogProvider");
    const { rerender } = render(<PostHogProvider><div /></PostHogProvider>);

    mockOptedOut.mockReturnValue(false);
    navigate("/sign-in");
    mockClerkState.isSignedIn = true;
    mockClerkState.userId = "user_123";
    rerender(<PostHogProvider><div /></PostHogProvider>);

    expect(mockIdentify).toHaveBeenCalledWith("user_123", { email: undefined });
  });

  it("forgets a pending landing when consent is withdrawn on a different route", async () => {
    process.env.NEXT_PUBLIC_POSTHOG_KEY = "phc_test_key_123";
    navigate("/os?utm_source=private");
    const { PostHogProvider } = await import("../PostHogProvider");
    const { client } = await import("@/lib/analytics");
    const { rerender } = render(<PostHogProvider><div /></PostHogProvider>);

    navigate("/sign-in");
    rerender(<PostHogProvider><div /></PostHogProvider>);
    mockOptOut.mockImplementationOnce(() => mockOptedOut.mockReturnValue(true));
    client.opt_out_capturing();
    expect(mockOptOut).toHaveBeenCalled();
    mockOptIn.mockImplementationOnce(() => mockOptedOut.mockReturnValue(false));
    client.opt_in_capturing();
    mockClerkState.isSignedIn = true;
    mockClerkState.userId = "user_123";
    rerender(<PostHogProvider><div /></PostHogProvider>);

    expect(mockIdentify).toHaveBeenCalledWith("user_123", { email: undefined });
  });

  it("forgets a pending landing when another tab withdraws consent", async () => {
    process.env.NEXT_PUBLIC_POSTHOG_KEY = "phc_test_key_123";
    navigate("/os?utm_source=private");
    const { PostHogProvider } = await import("../PostHogProvider");
    const { rerender } = render(<PostHogProvider><div /></PostHogProvider>);

    window.dispatchEvent(new StorageEvent("storage", { key: "__ph_opt_in_out_phc_test_key_123", newValue: "0" }));
    navigate("/sign-in");
    mockClerkState.isSignedIn = true;
    mockClerkState.userId = "user_123";
    rerender(<PostHogProvider><div /></PostHogProvider>);

    expect(mockIdentify).toHaveBeenCalledWith("user_123", { email: undefined });
  });

  it("ignores a new campaign on an already signed-in landing", async () => {
    process.env.NEXT_PUBLIC_POSTHOG_KEY = "phc_test_key_123";
    navigate("/os?utm_source=later");
    mockClerkState.isSignedIn = true;
    mockClerkState.userId = "user_123";
    const { PostHogProvider } = await import("../PostHogProvider");
    render(<PostHogProvider><div /></PostHogProvider>);
    expect(mockIdentify).toHaveBeenCalledWith("user_123", { email: undefined });
  });

  it("sends an atomic first-touch record even for a direct landing", async () => {
    process.env.NEXT_PUBLIC_POSTHOG_KEY = "phc_test_key_123";
    const { PostHogProvider } = await import("../PostHogProvider");
    navigate("/os");
    const { rerender } = render(<PostHogProvider><div /></PostHogProvider>);
    navigate("/os?utm_source=later");
    rerender(<PostHogProvider><div /></PostHogProvider>);
    mockClerkState.isSignedIn = true;
    mockClerkState.userId = "user_123";
    rerender(<PostHogProvider><div /></PostHogProvider>);

    expect(JSON.parse(mockIdentify.mock.calls[0][2].spark_first_touch)).toEqual({
      at: expect.any(String), version: 1,
    });
  });

  it("sends no $pageview and no landing event of its own", async () => {
    process.env.NEXT_PUBLIC_POSTHOG_KEY = "phc_test_key_123";
    const mod = await import("../PostHogProvider");
    render(<mod.PostHogProvider><div /></mod.PostHogProvider>);
    expect(mockCapture).not.toHaveBeenCalled();
  });

  it("forwards uncaught window errors to posthog.captureException", async () => {
    process.env.NEXT_PUBLIC_POSTHOG_KEY = "phc_test_key_123";

    const mod = await import("../PostHogProvider");
    render(
      <mod.PostHogProvider>
        <div>child</div>
      </mod.PostHogProvider>
    );

    const err = new Error("kaboom");
    const ev = new ErrorEvent("error", { error: err, message: "kaboom" });
    window.dispatchEvent(ev);

    expect(mockCaptureException).toHaveBeenCalledTimes(1);
    expect(mockCaptureException).toHaveBeenCalledWith(err);
  });

  describe("resolveEnvironment", () => {
    it("is prod only on the product hosts", async () => {
      const { resolveEnvironment } = await import("../PostHogProvider");
      expect(resolveEnvironment("thelightbulb.company")).toBe("prod");
      expect(resolveEnvironment("www.thelightbulb.company")).toBe("prod");
      expect(resolveEnvironment("admin.thelightbulb.company")).toBe("prod");
    });

    it("is launch on flickmeon.ai", async () => {
      const { resolveEnvironment } = await import("../PostHogProvider");
      expect(resolveEnvironment("flickmeon.ai")).toBe("launch");
      expect(resolveEnvironment("dev.flickmeon.ai")).toBe("launch");
    });

    it("is dev for dev hosts, the dev admin, localhost, and an unknown host", async () => {
      const { resolveEnvironment } = await import("../PostHogProvider");
      expect(resolveEnvironment("dev.thelightbulb.company")).toBe("dev");
      expect(resolveEnvironment("admin.dev.thelightbulb.company")).toBe("dev");
      expect(resolveEnvironment("localhost")).toBe("dev");
      expect(resolveEnvironment(undefined)).toBe("dev");
    });
  });

  it("registers the production environment and re-registers it after reset() on sign-out", async () => {
    process.env.NEXT_PUBLIC_POSTHOG_KEY = "phc_test_key_123";
    mockClerkState.isSignedIn = true;
    mockClerkState.userId = "user_123";

    const mod = await import("../PostHogProvider");
    const { rerender } = render(<mod.PostHogProvider><div>child</div></mod.PostHogProvider>);
    expect(mockRegister).toHaveBeenCalledWith(expect.objectContaining({ environment: "prod" }));
    mockRegister.mockClear();

    // reset() clears super properties on sign-out — environment must be re-registered.
    mockClerkState.isSignedIn = false;
    mockClerkState.userId = null;
    rerender(<mod.PostHogProvider><div>child</div></mod.PostHogProvider>);
    expect(mockReset).toHaveBeenCalledTimes(1);
    expect(mockRegister).toHaveBeenCalledWith(expect.objectContaining({ environment: "prod" }));
  });
});
