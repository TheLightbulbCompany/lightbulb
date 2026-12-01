"use client";

import Link from "next/link";
import { useState, type FormEvent } from "react";

import { Card } from "@/components/admin/Card";
import { useApi } from "@/lib/api";

import type { Account, SparkDays } from "../_lib/api";

type SearchResult = Pick<Account, "user_id" | "email">;

export function PeopleSearch({ team, days }: { team: boolean; days: SparkDays }) {
  const api = useApi();
  const [matches, setMatches] = useState<SearchResult[] | null>();
  const [pending, setPending] = useState(false);

  async function search(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const email = new FormData(event.currentTarget).get("email")?.toString().trim();
    if (!email || pending) return;
    setMatches(undefined);
    setPending(true);
    try {
      setMatches(await api.post("/ops/spark/people", { email, team: team ? "1" : "0" }) as SearchResult[]);
    } catch {
      setMatches(null);
    } finally {
      setPending(false);
    }
  }

  return (
    <Card title="Find a Spark account">
      <form method="post" onSubmit={search} className="flex flex-wrap items-end gap-2 text-sm">
        <label className="grid gap-1">
          Email
          <input type="search" name="email" required maxLength={254} className="rounded-md border border-border bg-background px-3 py-2" />
        </label>
        <button disabled={pending} className="cursor-pointer rounded-md border border-border px-3 py-2 hover:bg-accent">
          {pending ? "Searching…" : "Search"}
        </button>
      </form>
      {matches === null ? <p role="status" className="mt-3 text-sm">Account search is unavailable.</p> : null}
      {matches?.length === 0 ? <p role="status" className="mt-3 text-sm">No matching Spark accounts.</p> : null}
      {matches?.length ? (
        <ul className="mt-3 space-y-1 text-sm">
          {matches.map((match) => {
            const query = new URLSearchParams({ tab: "people", user: match.user_id, team: team ? "1" : "0", days: String(days) });
            return (
              <li key={match.user_id}>
                <Link href={`/spark?${query}`} prefetch={false} className="text-foreground underline underline-offset-2">
                  {match.email || match.user_id}
                </Link>
              </li>
            );
          })}
        </ul>
      ) : null}
    </Card>
  );
}
