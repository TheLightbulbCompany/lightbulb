import { parseAdminHosts } from "@/lib/domain";

const adminHosts = parseAdminHosts(process.env.NEXT_PUBLIC_ADMIN_HOSTS);

export function isAdminSurface({ host, pathname }: Pick<Location, "host" | "pathname">): boolean {
  return adminHosts.has(host.toLowerCase()) || /^\/admin(?:\/|$)/i.test(pathname);
}

export function isAdminBrowser(): boolean {
  return typeof window !== "undefined" && isAdminSurface(window.location);
}
