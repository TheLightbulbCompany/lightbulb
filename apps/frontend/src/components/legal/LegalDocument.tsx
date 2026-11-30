import fs from "node:fs";
import path from "node:path";

import Link from "next/link";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

import { Logo } from "@/components/Logo";
import { BackButton } from "@/components/legal/BackButton";

export type LegalSlug =
  | "privacy"
  | "terms"
  | "eula"
  | "disclaimer"
  | "acceptable-use"
  | "accessibility"
  | "cookies";

/** The policy's Markdown, read at build time from `src/content/legal`. The literal
 * prefix keeps Turbopack's file tracing scoped to that folder. */
export function readPolicy(slug: LegalSlug): string {
  return fs.readFileSync(path.join(process.cwd(), "src/content/legal", `${slug}.md`), "utf8");
}

/** A legal page: the policy text, rendered on the server, inside the legal-page chrome. */
export function LegalDocument({ slug }: { slug: LegalSlug }) {
  return (
    <div className="legal-page">
      <header className="legal-topbar">
        <Logo size="md" />
        <BackButton />
      </header>

      <hr className="legal-divider" />

      <main className="legal-content">
        <ReactMarkdown remarkPlugins={[remarkGfm]}>{readPolicy(slug)}</ReactMarkdown>
      </main>

      <footer className="legal-footer">
        <p>&copy; {new Date().getFullYear()} Isol8 Inc., doing business as Lightbulb AI. All rights reserved.</p>
        <nav className="legal-footer-links">
          <Link href="/privacy">Privacy Policy</Link>
          <Link href="/terms">Terms of Service</Link>
          <Link href="/support">Support</Link>
        </nav>
      </footer>
    </div>
  );
}
