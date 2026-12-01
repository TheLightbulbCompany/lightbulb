"use client";

import { useState } from "react";

import { Card } from "@/components/admin/Card";

import type { OverviewPerson, SparkDays } from "../_lib/api";

const name = (person: OverviewPerson) => person.email || person.user_id || "Unnamed person";
const trend = { new: "New", up: "Up", down: "Down", flat: "Steady" };
const minutes = new Intl.NumberFormat("en-US", { maximumFractionDigits: 1 });

const columns = [
  { label: "Person", sort: name },
  { label: "Account status", sort: (p: OverviewPerson) => p.status },
  { label: "First conversation", sort: (p: OverviewPerson) => p.first },
  { label: "Last conversation", sort: (p: OverviewPerson) => p.last },
  { label: "Conversations", sort: (p: OverviewPerson) => p.conversations },
  { label: "Days active", sort: (p: OverviewPerson) => p.days_active },
  { label: "Voice minutes", sort: (p: OverviewPerson) => p.voice_min },
  { label: "Trend", sort: (p: OverviewPerson) => trend[p.trend] },
] as const;

export function OverviewPeople({ people, days }: { people: OverviewPerson[]; days: SparkDays }) {
  const [sort, setSort] = useState<{ label: string; descending: boolean }>({ label: "Conversations", descending: true });
  const readValue = columns.find((column) => column.label === sort.label)?.sort ?? name;
  const rows = people.map((person, index) => ({ person, index })).sort((a, b) => {
    const left = readValue(a.person);
    const right = readValue(b.person);
    if (left === null || right === null) return Number(left === null) - Number(right === null);
    const comparison = typeof left === "number" && typeof right === "number"
      ? left - right
      : String(left).localeCompare(String(right));
    return comparison * (sort.descending ? -1 : 1);
  });

  return (
    <Card title="People">
      {rows.length ? (
        <>
          <p className="mb-3 text-sm text-muted-foreground">Activity in the last {days} days. Trend compares conversation counts with the previous {days} days.</p>
          <div className="overflow-x-auto rounded-sm" tabIndex={0} role="region" aria-label="People table">
            <table aria-label="People" className="w-full min-w-max text-left text-sm tabular-nums">
              <thead className="text-muted-foreground">
                <tr className="border-b border-border">
                  {columns.map(({ label }) => (
                    <th scope="col" key={label} className="px-3 py-2"
                      aria-sort={sort.label === label ? (sort.descending ? "descending" : "ascending") : undefined}>
                      <button type="button" className="cursor-pointer rounded-sm text-left hover:text-foreground"
                        onClick={() => setSort({ label, descending: sort.label === label && !sort.descending })}>
                        {label}{sort.label === label ? <span aria-hidden="true"> {sort.descending ? "↓" : "↑"}</span> : null}
                      </button>
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {rows.map(({ person, index }) => (
                  <tr key={index} className="border-b border-border last:border-b-0">
                    <th scope="row" className="max-w-64 break-all px-3 py-2 font-medium">{name(person)}</th>
                    <td className="px-3 py-2">{person.status?.replaceAll("_", " ") ?? "—"}</td>
                    <td className="px-3 py-2 whitespace-nowrap">{person.first ?? "never talked"}</td>
                    <td className="px-3 py-2 whitespace-nowrap">{person.last ?? "—"}</td>
                    <td className="px-3 py-2">{person.conversations}</td>
                    <td className="px-3 py-2">{person.days_active}</td>
                    <td className="px-3 py-2">{minutes.format(person.voice_min)}</td>
                    <td className="px-3 py-2">{trend[person.trend]}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      ) : <p className="text-sm text-muted-foreground">No accounts or conversations to show.</p>}
    </Card>
  );
}
