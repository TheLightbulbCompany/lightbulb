// Test sign-in: an RSA key pair made here with WebCrypto, its JWKS served by msw for any issuer, and token().
// No network: every JWKS fetch in a test is answered by `network` below.
import { setupNetwork } from '@msw/cloudflare';
import { http, HttpResponse } from 'msw';

export const network = setupNetwork();
export const ISSUER = 'https://clerk.relay.test'; // vitest.config.ts gives the Worker the same CLERK_ISSUER
export const PARTY = 'spark-dev://renderer'; // the desktop app's renderer: the only azp the dev relay takes
export const WEB = 'https://dev.thelightbulb.company'; // the website: refused by the relay
export const KID = 'test-kid';

const pair = (await crypto.subtle.generateKey(
  { name: 'RSASSA-PKCS1-v1_5', modulusLength: 2048, publicExponent: new Uint8Array([1, 0, 1]), hash: 'SHA-256' },
  true,
  ['sign', 'verify'],
)) as CryptoKeyPair;
const pub = (await crypto.subtle.exportKey('jwk', pair.publicKey)) as JsonWebKey;
export const JWKS = { keys: [{ kty: 'RSA', use: 'sig', alg: 'RS256', kid: KID, n: pub.n, e: pub.e }] };

/** JWKS fetches seen, by URL. `down` makes every fetch fail as a network error (Clerk unreachable). */
export const jwks = { fetches: new Map<string, number>(), down: false };
export const jwksHandler = http.get('*/.well-known/jwks.json', ({ request }) => {
  jwks.fetches.set(request.url, (jwks.fetches.get(request.url) ?? 0) + 1);
  return jwks.down ? HttpResponse.error() : HttpResponse.json(JWKS);
});
// Anything else a test's code fetches fails as a network error: tests never reach the network.
export const handlers = [jwksHandler, http.all('*', () => HttpResponse.error())];
export const fetchesOf = (issuer: string) => jwks.fetches.get(`${issuer}/.well-known/jwks.json`) ?? 0;

const b64u = (b: ArrayBuffer | Uint8Array | string) => {
  const bytes = typeof b === 'string' ? new TextEncoder().encode(b) : new Uint8Array(b);
  return btoa(String.fromCharCode(...bytes)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
};

/** A Clerk-like session token: sub user_a, sid, iss ISSUER, azp PARTY, valid for a minute. `undefined` drops a claim. */
export async function token(claims: Record<string, unknown> = {}, header: Record<string, unknown> = {}): Promise<string> {
  const now = Math.floor(Date.now() / 1000);
  const body = Object.fromEntries(
    Object.entries({ sub: 'user_a', sid: 'sess_1', iss: ISSUER, azp: PARTY, iat: now, nbf: now - 5, exp: now + 60, ...claims })
      .filter(([, v]) => v !== undefined),
  );
  const h = { alg: 'RS256', typ: 'JWT', kid: KID, ...header };
  const input = `${b64u(JSON.stringify(h))}.${b64u(JSON.stringify(body))}`;
  if (h.alg === 'none') return `${input}.`;
  if (h.alg === 'HS256') {
    // The classic confusion: an HMAC keyed with the public key's bytes.
    const k = await crypto.subtle.importKey('raw', new TextEncoder().encode(JSON.stringify(JWKS.keys[0])), { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
    return `${input}.${b64u(await crypto.subtle.sign('HMAC', k, new TextEncoder().encode(input)))}`;
  }
  return `${input}.${b64u(await crypto.subtle.sign('RSASSA-PKCS1-v1_5', pair.privateKey, new TextEncoder().encode(input)))}`;
}
