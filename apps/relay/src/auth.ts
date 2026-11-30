// Clerk session tokens, verified in the Worker before anything reaches a Durable Object. Mirrors the backend's
// core/auth.py: RS256 only, key by kid from `${issuer}/.well-known/jwks.json` (cached 5 minutes, served stale up to
// 15 minutes more when Clerk cannot be reached), iss equal, exp/nbf with 30 s leeway, a first-party session token
// (sid present, typ not at+jwt, no client_id), azp absent or in the list. When no usable key set can be had, it
// throws AuthUnavailable (the Worker answers 503, as the backend does) instead of refusing. Never logs a token.

const FRESH_MS = 5 * 60_000;
const STALE_MS = 15 * 60_000;
const REFETCH_MS = 30_000; // an unknown kid refetches, and a failed fetch is retried, at most this often
const FETCH_TIMEOUT_MS = 3_000;
const LEEWAY_S = 30;
const MAX_TOKEN = 8_192;

type Keys = { at: number; keys: Map<string, CryptoKey> };
const cache = new Map<string, Keys>(); // by issuer, per isolate
const failed = new Map<string, number>(); // by issuer: when the last fetch failed

export class AuthUnavailable extends Error {}

const b64u = (s: string) => Uint8Array.from(atob(s.replace(/-/g, '+').replace(/_/g, '/')), (c) => c.charCodeAt(0));
const json = (s: string) => JSON.parse(new TextDecoder().decode(b64u(s)));

/** A fresh key set, or undefined when the fetch fails or a recent failure says to wait. */
async function fetchKeys(issuer: string, now: number): Promise<Keys | undefined> {
  if (now - (failed.get(issuer) ?? -Infinity) < REFETCH_MS) return undefined;
  try {
    const res = await fetch(`${issuer}/.well-known/jwks.json`, { signal: AbortSignal.timeout(FETCH_TIMEOUT_MS) });
    if (!res.ok) throw new Error(`jwks ${res.status}`);
    const keys = new Map<string, CryptoKey>();
    for (const k of ((await res.json()) as { keys?: JsonWebKey[] & { kid?: string }[] }).keys ?? []) {
      const { kid, kty, n, e } = k as JsonWebKey & { kid?: string };
      if (kty !== 'RSA' || !kid || !n || !e) continue;
      keys.set(kid, await crypto.subtle.importKey('jwk', { kty, n, e }, { name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256' }, false, ['verify']));
    }
    const got = { at: now, keys };
    cache.set(issuer, got);
    failed.delete(issuer);
    return got;
  } catch {
    failed.set(issuer, now);
    return undefined;
  }
}

async function keyFor(issuer: string, kid: string, now: number): Promise<CryptoKey | undefined> {
  let c = cache.get(issuer);
  if (!c || now - c.at >= FRESH_MS) {
    const got = await fetchKeys(issuer, now);
    if (got) c = got;
    else if (!c || now - c.at >= FRESH_MS + STALE_MS) throw new AuthUnavailable();
  }
  if (!c.keys.has(kid) && now - c.at >= REFETCH_MS) c = (await fetchKeys(issuer, now)) ?? c;
  return c.keys.get(kid);
}

export async function verifySession(
  token: string,
  o: { issuer: string; parties: string[]; now?: () => number },
): Promise<{ userId: string } | undefined> {
  const issuer = o.issuer.replace(/\/+$/, ''); // a configured trailing slash must not break the iss check
  try {
    const parts = token.length <= MAX_TOKEN ? token.split('.') : [];
    if (parts.length !== 3) return undefined;
    const [h, p, sig] = parts;
    const header = json(h);
    if (header.alg !== 'RS256' || typeof header.kid !== 'string') return undefined;
    if (['at+jwt', 'application/at+jwt'].includes(String(header.typ ?? '').toLowerCase())) return undefined;
    const now = (o.now ?? Date.now)();
    const key = await keyFor(issuer, header.kid, now);
    if (!key) return undefined;
    const ok = await crypto.subtle.verify('RSASSA-PKCS1-v1_5', key, b64u(sig), new TextEncoder().encode(`${h}.${p}`));
    if (!ok) return undefined;
    const c = json(p);
    const s = now / 1000;
    if (c.iss !== issuer) return undefined;
    if (typeof c.exp !== 'number' || s > c.exp + LEEWAY_S) return undefined;
    if (c.nbf !== undefined && (typeof c.nbf !== 'number' || s < c.nbf - LEEWAY_S)) return undefined;
    if (!c.sid || 'client_id' in c) return undefined;
    if (c.azp !== undefined && !o.parties.includes(c.azp)) return undefined;
    if (typeof c.sub !== 'string' || !c.sub) return undefined;
    return { userId: c.sub };
  } catch (e) {
    if (e instanceof AuthUnavailable) throw e;
    return undefined;
  }
}
