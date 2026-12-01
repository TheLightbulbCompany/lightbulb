"use client";

import { useSyncExternalStore } from "react";

const subscribe = () => () => {};

export function GeneratedTime({ timestamp }: { timestamp: string }) {
  const date = new Date(timestamp);
  // Use the UTC fallback during SSR and hydration, then format in the browser's time zone.
  const local = useSyncExternalStore(
    subscribe,
    () => Number.isFinite(date.valueOf()) ? date.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : null,
    () => null,
  );
  if (!Number.isFinite(date.valueOf())) return null;
  const utc = `UTC ${date.toISOString().slice(0, 16).replace("T", " ")}`;

  return (
    <p className="text-sm text-muted-foreground">
      Generated <time dateTime={timestamp}>{local ?? utc}</time>{local ? ` (${utc})` : ""}.
    </p>
  );
}
