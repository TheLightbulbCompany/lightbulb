import { describe, it, expect, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";

vi.mock("next/navigation", () => ({ useRouter: () => ({ back: vi.fn(), push: vi.fn() }), usePathname: () => "/" }));

import PrivacyPage from "@/app/privacy/page";
import TermsPage from "@/app/terms/page";
import EulaPage from "@/app/eula/page";
import AccessibilityPage from "@/app/accessibility/page";
import DisclaimerPage from "@/app/disclaimer/page";
import CookiesPage from "@/app/cookies/page";
import AcceptableUsePage from "@/app/acceptable-use/page";

// Each legal route's server markup carries the policy text itself: no script, no third-party fetch.
const pages: [string, () => React.ReactElement, string[]][] = [
  ["/privacy", PrivacyPage, ["Last updated November 30, 2026", "16. SPARK (MAC, WINDOWS AND IPHONE)", "Spark on iPhone.", "What Autocomplete sends."]],
  ["/terms", TermsPage, ["Last updated November 28, 2026", "30. SPARK SUBSCRIPTION AND FREE TRIAL", "your first Autocomplete suggestion"]],
  ["/eula", EulaPage, ["END USER LICENSE AGREEMENT".toLowerCase(), "17. MISCELLANEOUS"]],
  ["/accessibility", AccessibilityPage, ["Accessibility Statement", "WCAG 2.2 Level AA"]],
  ["/disclaimer", DisclaimerPage, ["Disclaimer", "support@thelightbulb.company"]],
  ["/cookies", CookiesPage, ["Cookie Policy", "support@thelightbulb.company"]],
  ["/acceptable-use", AcceptableUsePage, ["Acceptable Use Policy", "support@thelightbulb.company"]],
];

describe("legal pages", () => {
  it.each(pages)("%s renders its text on the server", (_route, Page, expected) => {
    const html = renderToStaticMarkup(<Page />);
    for (const text of expected) expect(html.toLowerCase()).toContain(text.toLowerCase().replaceAll("'", "&#x27;"));
    expect(html).toContain("<h1>");
    expect(html.toLowerCase()).not.toContain("termly");
    expect(html).not.toContain("data subject access request");
  });
});
