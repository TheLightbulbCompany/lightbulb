"use client";

import { useEffect, useState } from "react";
import { usePathname } from "next/navigation";
import { Analytics } from "@vercel/analytics/next";
import { isAdminBrowser, isAdminSurface } from "@/lib/adminAnalytics";
import { withoutChatQuery } from "@/lib/analytics";

/** Vercel Web Analytics (T23): a cookieless visitor count beside PostHog. /chat and /s keep
 *  their query out of it, as they do out of PostHog (file paths, a share link's port). */
export function VercelAnalytics() {
  const pathname = usePathname();
  const [enabled, setEnabled] = useState(false);
  useEffect(() => setEnabled(!isAdminBrowser()), [pathname]);
  if (!enabled) return null;

  return <Analytics beforeSend={(event) => {
    const url = new URL(event.url, window.location.href);
    if (isAdminBrowser() || isAdminSurface(url)) return null;
    return { ...event, url: withoutChatQuery(event.url) };
  }} />;
}
