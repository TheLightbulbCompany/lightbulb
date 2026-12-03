"use client";

import { useState, useSyncExternalStore } from "react";

import { capture } from "@/lib/analytics";

import "./spark-phone.css";

// A Spark referral code: the referrer's Clerk user id without its `user_` prefix. Here, not in OsInvite,
// so the site menu can import this file without the invite's sign-up form.
export const CODE = /^[A-Za-z0-9]{1,64}$/;
// A creator channel code (`?c=yt-abc`); the backend validates the same pattern.
export const CHANNEL = /^[a-z0-9-]{2,32}$/;

// Hovering or focusing the button lights the page's bulb (decoration; no listener on the short page).
const light = (on: boolean) => window.dispatchEvent(new CustomEvent("spark:light", { detail: on }));

// Counts a click on any Spark download link. `source` names the placement: os_page (the short page),
// os_hero, os_closing, nav, os_other (the line under the button). Never the invite code itself: only whether
// the visit came from an invite.
export function trackSparkDownload(source: string, platform: "mac" | "windows" = "mac") {
  const ref = new URLSearchParams(window.location.search).get("ref") ?? "";
  capture("spark_download_clicked", { source, platform, ...(CODE.test(ref) && { has_referral: true }) });
}

// The site's download redirects (next.config.ts). x64 is the default Windows download: Windows 11 on ARM runs it too.
export const MAC_HREF = "/download/spark";
export const WIN_HREF = "/download/spark-windows";
export const WIN_ARM_HREF = "/download/spark-windows-arm64";
// The installers are not signed yet, so Windows shows SmartScreen once.
export const WIN_WARNING = "Windows may warn before it opens Spark: click More info, then Run anyway.";

export function isWindowsAgent(ua: string): boolean {
  return /Windows NT/.test(ua);
}

// A plain link (works with JavaScript off); the click is counted, never delayed. Mac in the server HTML
// (crawlers), then the visitor's own computer once in the browser.
export function SparkDownload({ source = "os_page" }: { source?: string }) {
  const win = useOnWindows();
  return (
    <a
      href={win ? WIN_HREF : MAC_HREF}
      className="lb-btn lb-btn-p lb-btn-xl"
      onMouseEnter={() => light(true)}
      onMouseLeave={() => light(false)}
      onFocus={() => light(true)}
      onBlur={() => light(false)}
      onClick={() => trackSparkDownload(source, win ? "windows" : "mac")}
    >
      {win ? "Download for Windows" : "Download for Mac"}
    </a>
  );
}

// Under the button: the other computer's download, and on Windows the warning and the ARM build.
function OtherDownloads() {
  const win = useOnWindows();
  const link = (href: string, text: string, platform: "mac" | "windows") => (
    <a href={href} className="underline underline-offset-[3px]" onClick={() => trackSparkDownload("os_other", platform)}>
      {text}
    </a>
  );
  return (
    <p className="mt-3 text-sm text-[var(--lb-ink-soft)]">
      {win ? (
        <>
          {WIN_WARNING} On an ARM PC? {link(WIN_ARM_HREF, "Download for ARM", "windows")}. Or {link(MAC_HREF, "download for Mac", "mac")}.
        </>
      ) : (
        <>Also for {link(WIN_HREF, "Windows", "windows")}.</>
      )}
    </p>
  );
}

// A phone or tablet cannot install a Mac app. iPadOS Safari calls itself a Mac, so a touch screen on a
// "Macintosh" counts too.
export function isPhoneAgent(ua: string, touchPoints: number): boolean {
  return /iPhone|iPad|iPod|Android/i.test(ua) || (/Macintosh/.test(ua) && touchPoints > 1);
}

const never = () => () => {};
// False on the server and while hydrating (crawlers get the Mac download in the HTML), then the real answer
// in the browser.
export function useOnWindows(): boolean {
  return useSyncExternalStore(never, () => isWindowsAgent(navigator.userAgent), () => false);
}

// The Mac wording in the server HTML, the PC wording once a Windows browser is seen. For the landing page's
// sentences that name the computer or its keys.
export function ForPc({ mac, pc }: { mac: React.ReactNode; pc: React.ReactNode }) {
  return <>{useOnWindows() ? pc : mac}</>;
}

export function useOnPhone(): boolean {
  return useSyncExternalStore(
    never,
    () => isPhoneAgent(navigator.userAgent, navigator.maxTouchPoints ?? 0),
    () => false,
  );
}

export const ON_PHONE = "Spark is a computer app. Open this page on your Mac or PC to download it.";

// The download button and the other downloads, or on a phone the line above with two ways to get the link
// to a computer.
export function SparkGet({ source }: { source?: string }) {
  if (useOnPhone()) return <SparkOnPhone />;
  return (
    <>
      <SparkDownload source={source} />
      <OtherDownloads />
    </>
  );
}

function SparkOnPhone() {
  const [copied, setCopied] = useState(false);
  // The page as opened, invite code included. Only rendered in the browser (useOnPhone is false on the server).
  const url = window.location.origin + window.location.pathname + window.location.search;
  return (
    <div className="os-phone">
      <p className="os-phone-line">{ON_PHONE}</p>
      <div className="os-phone-acts">
        <button
          type="button"
          className="lb-btn lb-btn-p"
          onClick={() => navigator.clipboard?.writeText(url).then(() => setCopied(true), () => undefined)}
        >
          {copied ? "Copied" : "Copy link"}
        </button>
        <a
          className="lb-btn lb-btn-s"
          href={`mailto:?subject=${encodeURIComponent("Spark")}&body=${encodeURIComponent(url)}`}
        >
          Email me the link
        </a>
      </div>
    </div>
  );
}
