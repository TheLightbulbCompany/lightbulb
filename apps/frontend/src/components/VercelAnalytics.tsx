"use client";

import { useSyncExternalStore } from "react";
import { usePathname } from "next/navigation";
import { Analytics } from "@vercel/analytics/next";
import { isAdminBrowser, isAdminSurface } from "@/lib/adminAnalytics";
import { withoutChatQuery } from "@/lib/analytics";

// The browser host is fixed for this document. During SSR and hydration, keep the SDK unmounted.
const subscribe = () => () => {};
const browserHost = () => window.location.host;
const serverHost = () => "";

/** Vercel Web Analytics (T23): a cookieless visitor count beside PostHog. /chat and /s keep
 *  their query out of it, as they do out of PostHog (file paths, a share link's port). */
export function VercelAnalytics() {
  const pathname = usePathname();
  const host = useSyncExternalStore(subscribe, browserHost, serverHost);
  if (!host || isAdminBrowser() || isAdminSurface({ host, pathname: pathname ?? "" })) return null;

  return <Analytics beforeSend={(event) => {
    const url = new URL(event.url, window.location.href);
    if (isAdminBrowser() || isAdminSurface(url)) return null;
    return { ...event, url: withoutChatQuery(event.url) };
  }} />;
}
