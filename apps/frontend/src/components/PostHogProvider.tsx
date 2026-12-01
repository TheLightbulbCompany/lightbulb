"use client";

import { useEffect, useLayoutEffect, useRef } from "react";
import { usePathname } from "next/navigation";
import { useAuth, useUser } from "@clerk/nextjs";

import { isAdminBrowser } from "@/lib/adminAnalytics";

import {
  Provider as AnalyticsProvider,
  captureException,
  client as posthogClient,
  identify,
  init as initAnalytics,
  recordSparkFirstTouch,
  register,
  reset,
  watchCaptureConsent,
  withoutChatQuery,
} from "@/lib/analytics";

const POSTHOG_KEY = process.env.NEXT_PUBLIC_POSTHOG_KEY;
// Route PostHog through our own domain via the Next rewrite in
// next.config.ts ("/ingest/*" → us.i.posthog.com). Same-origin requests
// bypass ad-blockers / privacy extensions that otherwise drop every
// posthog call with ERR_BLOCKED_BY_CLIENT and flood the console with
// retries. `ui_host` keeps links in the PostHog dashboard pointed at
// the real PostHog UI.
const POSTHOG_API_HOST = "/ingest";
const POSTHOG_UI_HOST = "https://us.posthog.com";
const POSTHOG_URL_KEYS = [
  "$current_url", "$referrer", "$session_entry_url", "$session_entry_referrer",
  "$initial_current_url", "$initial_referrer",
  "first_touch_landing_path", "last_touch_landing_path",
  "first_touch_referrer", "last_touch_referrer",
] as const;

/**
 * Client events carry the page's environment. The host also determines whether
 * analytics runs: Vercel can serve a production bundle on a dev host.
 */
export function resolveEnvironment(hostname: string | undefined): "prod" | "launch" | "dev" {
  const host = (hostname ?? "").toLowerCase();
  if (host === "thelightbulb.company" || host === "www.thelightbulb.company" || host === "admin.thelightbulb.company") {
    return "prod";
  }
  // The launch site and its dev twin (LAUNCH_HOSTS): its own line, never the product funnel.
  if (host === "flickmeon.ai" || host.endsWith(".flickmeon.ai")) return "launch";
  return "dev";
}

const currentEnvironment = () =>
  resolveEnvironment(typeof window === "undefined" ? undefined : window.location.hostname);

// Dev, preview and local hosts may receive a bundle with the production key.
const currentKey = () => isAdminBrowser() || currentEnvironment() === "dev" ? "" : POSTHOG_KEY;

function PostHogInit() {
  const pathname = usePathname();
  const initializedRef = useRef(false);
  const replayDisabled = useRef(false);
  useLayoutEffect(() => {
    const admin = isAdminBrowser();
    if (initializedRef.current && admin !== replayDisabled.current) {
      replayDisabled.current = admin;
      posthogClient.set_config({ disable_session_recording: admin });
    }
  }, [pathname]);

  useEffect(() => {
    const key = currentKey();
    if (initializedRef.current || !key) return;
    initializedRef.current = true;
    initAnalytics(key, {
      api_host: POSTHOG_API_HOST,
      ui_host: POSTHOG_UI_HOST,
      person_profiles: "identified_only",
      // Page views are the website's traffic record (visits by page and source), sent by posthog-js itself on
      // load and on each client-side navigation; before_send below scrubs their URLs. This replaces the
      // hand-rolled $pageview this file used to send.
      capture_pageview: "history_change",
      // Nothing reads $autocapture or $pageleave. $initial_utm_source needs neither: posthog-js keeps the
      // landing URL's UTM params in its persistence store and sends them on identify
      // (posthog.com/docs/data/anonymous-vs-identified-events).
      autocapture: false,
      capture_pageleave: false,
      // Replay masks all typed input.
      session_recording: {
        // 0-1. Every session, since 2026-09-30: at this traffic level replay
        // earns its keep through individual sessions watched end-to-end, and
        // the 0.25 sample recorded one or two of the week's seven signups and
        // missed the one that mattered. Drop it back when volume justifies.
        // Set here rather than in the PostHog project settings because a
        // client-side value takes precedence over the remote config: this
        // literal is the rate, and moving the dashboard slider will not
        // change it.
        sampleRate: 1,
        maskAllInputs: true,
        blockSelector: "[data-private]",
        maskCapturedNetworkRequestFn: (request) => ({
          ...request,
          name: request.name.split(/[?#]/, 1)[0],
          requestHeaders: undefined,
          requestBody: undefined,
          responseHeaders: undefined,
          responseBody: undefined,
        }),
      },
      before_send: (event) => {
        if (!event || isAdminBrowser() || replayDisabled.current) return null;
        // The SDK adds entry URLs to event props and initial URLs to person
        // props ($set_once, including on $identify). Cover both wire shapes.
        for (const candidate of [event.properties, event.$set, event.$set_once,
          event.properties.$set, event.properties.$set_once]) {
          if (!candidate || typeof candidate !== "object" || Array.isArray(candidate)) continue;
          const fields = candidate as Record<string, unknown>;
          for (const key of POSTHOG_URL_KEYS) {
            const value = fields[key];
            if (typeof value === "string") fields[key] = withoutChatQuery(value);
          }
        }
        // Replay batches carry their own rrweb URLs. Top-level property
        // redaction does not touch Meta (4) or URL custom (5) frames.
        const snapshots = event.properties.$snapshot_data;
        if (event.event === "$snapshot" && Array.isArray(snapshots)) {
          for (const item of snapshots) {
            if (!item || typeof item !== "object") continue;
            const frame = item as {
              type?: number;
              data?: { href?: string; tag?: string; payload?: { href?: string } };
            };
            if (frame.type === 4 && typeof frame.data?.href === "string") {
              frame.data.href = withoutChatQuery(frame.data.href);
            }
            if (frame.type === 5 && (frame.data?.tag === "$url_changed" || frame.data?.tag === "$pageview")
              && typeof frame.data.payload?.href === "string") {
              frame.data.payload.href = withoutChatQuery(frame.data.payload.href);
            }
          }
        }
        return event;
      },
    });
    // `environment` is a super property because the dashboard's queries filter on it. Must come after
    // init(): register() no-ops until the SDK has loaded.
    register({ environment: currentEnvironment() });
  }, [pathname]);
  const key = currentKey();
  useEffect(() => {
    if (key) return watchCaptureConsent(key);
  }, [key]);
  return null;
}

function PostHogIdentify() {
  const { isLoaded, isSignedIn, userId } = useAuth();
  const { user } = useUser();
  const pathname = usePathname();
  const identifiedRef = useRef<string | null>(null);
  const trackedPathRef = useRef<string | null>(null);

  useEffect(() => {
    if (!currentKey() || !isLoaded) return;

    if (identifiedRef.current && (!isSignedIn || identifiedRef.current !== userId)) {
      reset();
      identifiedRef.current = null;
      // reset() clears super properties.
      register({ environment: currentEnvironment() });
    }
    if (trackedPathRef.current !== window.location.pathname) {
      if (!isSignedIn) recordSparkFirstTouch();
      trackedPathRef.current = window.location.pathname;
    }
    if (isSignedIn && userId && identifiedRef.current !== userId) {
      identify(userId, { email: user?.primaryEmailAddress?.emailAddress });
      identifiedRef.current = userId;
    }
  }, [isLoaded, isSignedIn, userId, user, pathname]);

  return null;
}

/**
 * Passive forwarder for uncaught client-side errors and unhandled promise
 * rejections. Does NOT replace the Next.js error page / React error
 * boundary — it just makes sure we see the exception in PostHog so we
 * don't rely on users sending us screenshots. `captureException` in
 * @/lib/analytics already no-ops when PostHog isn't initialised, so this
 * is safe even without NEXT_PUBLIC_POSTHOG_KEY.
 */
function PostHogErrorForwarder() {
  const key = currentKey();
  useEffect(() => {
    if (!key) return;

    const onError = (event: ErrorEvent) => {
      if (currentKey()) captureException(event.error ?? new Error(event.message));
    };
    const onUnhandledRejection = (event: PromiseRejectionEvent) => {
      if (currentKey()) captureException(event.reason ?? new Error("unhandledrejection"));
    };

    window.addEventListener("error", onError);
    window.addEventListener("unhandledrejection", onUnhandledRejection);
    return () => {
      window.removeEventListener("error", onError);
      window.removeEventListener("unhandledrejection", onUnhandledRejection);
    };
  }, [key]);

  return null;
}

export function PostHogProvider({ children }: { children: React.ReactNode }) {
  if (!POSTHOG_KEY) {
    return <>{children}</>;
  }

  return (
    <AnalyticsProvider client={posthogClient}>
      <PostHogInit />
      <PostHogIdentify />
      <PostHogErrorForwarder />
      {children}
    </AnalyticsProvider>
  );
}
