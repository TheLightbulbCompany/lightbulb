import { describe, expect, it } from 'vitest';
import { AuthUnavailable, verifySession } from '../src/auth';
import { fetchesOf, ISSUER, jwks, PARTY, token, WEB } from './tokens';

const parties = [PARTY];
let n = 0;
/** A fresh issuer per test, so each test starts with an empty JWKS cache. */
const fresh = () => `https://clerk-${++n}.relay.test`;
/** For the tests that move the clock: valid for an hour from now. */
const hour = Math.floor(Date.now() / 1000) + 3600;

describe('verifySession', () => {
  it('a good session token gives its user id', async () => {
    expect(await verifySession(await token(), { issuer: ISSUER, parties })).toEqual({ userId: 'user_a' });
  });

  it('a token expired 20 s ago passes and one expired 40 s ago is refused', async () => {
    const now = Math.floor(Date.now() / 1000);
    expect(await verifySession(await token({ exp: now - 20 }), { issuer: ISSUER, parties })).toEqual({ userId: 'user_a' });
    expect(await verifySession(await token({ exp: now - 40 }), { issuer: ISSUER, parties })).toBeUndefined();
  });

  it('a token not valid for another 40 s is refused, 20 s passes', async () => {
    const now = Math.floor(Date.now() / 1000);
    expect(await verifySession(await token({ nbf: now + 20 }), { issuer: ISSUER, parties })).toEqual({ userId: 'user_a' });
    expect(await verifySession(await token({ nbf: now + 40 }), { issuer: ISSUER, parties })).toBeUndefined();
  });

  it('a token without exp or sub is refused', async () => {
    expect(await verifySession(await token({ exp: undefined }), { issuer: ISSUER, parties })).toBeUndefined();
    expect(await verifySession(await token({ sub: undefined }), { issuer: ISSUER, parties })).toBeUndefined();
  });

  it('a wrong issuer is refused', async () => {
    const other = fresh();
    expect(await verifySession(await token({ iss: other }), { issuer: ISSUER, parties })).toBeUndefined();
    expect(await verifySession(await token(), { issuer: other, parties })).toBeUndefined();
  });

  it('a token without sid is refused', async () => {
    expect(await verifySession(await token({ sid: undefined }), { issuer: ISSUER, parties })).toBeUndefined();
  });

  it('a typ at+jwt token and one with client_id are refused', async () => {
    expect(await verifySession(await token({}, { typ: 'at+jwt' }), { issuer: ISSUER, parties })).toBeUndefined();
    expect(await verifySession(await token({}, { typ: 'application/at+jwt' }), { issuer: ISSUER, parties })).toBeUndefined();
    expect(await verifySession(await token({ client_id: 'oauth_app' }), { issuer: ISSUER, parties })).toBeUndefined();
  });

  it('an azp outside the list is refused and a missing azp passes', async () => {
    expect(await verifySession(await token({ azp: 'https://evil.example' }), { issuer: ISSUER, parties })).toBeUndefined();
    expect(await verifySession(await token({ azp: undefined }), { issuer: ISSUER, parties })).toEqual({ userId: 'user_a' });
  });

  it('HS256 and alg none are refused', async () => {
    expect(await verifySession(await token({}, { alg: 'HS256' }), { issuer: ISSUER, parties })).toBeUndefined();
    expect(await verifySession(await token({}, { alg: 'none' }), { issuer: ISSUER, parties })).toBeUndefined();
  });

  it('a bad signature and junk are refused', async () => {
    const t = await token();
    const [h, p] = t.split('.');
    const forged = `${h}.${btoa(JSON.stringify({ ...JSON.parse(atob(p.replace(/-/g, '+').replace(/_/g, '/'))), sub: 'user_b' })).replace(/=+$/, '')}.${t.split('.')[2]}`;
    expect(await verifySession(forged, { issuer: ISSUER, parties })).toBeUndefined();
    for (const junk of ['', 'a.b', 'a.b.c', '...', 'x'.repeat(10_000)]) {
      expect(await verifySession(junk, { issuer: ISSUER, parties })).toBeUndefined();
    }
  });

  it('an unknown kid fetches the JWKS again once, then refuses', async () => {
    const issuer = fresh();
    let t = Date.now();
    const now = () => t;
    expect(await verifySession(await token({ iss: issuer, exp: hour }), { issuer, parties, now })).toEqual({ userId: 'user_a' });
    expect(fetchesOf(issuer)).toBe(1);
    t += 60_000;
    expect(await verifySession(await token({ iss: issuer, exp: hour }, { kid: 'rotated' }), { issuer, parties, now })).toBeUndefined();
    expect(fetchesOf(issuer)).toBe(2);
    expect(await verifySession(await token({ iss: issuer, exp: hour }, { kid: 'rotated' }), { issuer, parties, now })).toBeUndefined();
    expect(fetchesOf(issuer)).toBe(2);
  });

  it('two tokens within 5 minutes fetch the JWKS once', async () => {
    const issuer = fresh();
    let t = Date.now();
    const now = () => t;
    expect(await verifySession(await token({ iss: issuer, exp: hour }), { issuer, parties, now })).toBeDefined();
    t += 4 * 60_000;
    expect(await verifySession(await token({ iss: issuer, exp: hour }), { issuer, parties, now })).toBeDefined();
    expect(fetchesOf(issuer)).toBe(1);
    t += 2 * 60_000;
    expect(await verifySession(await token({ iss: issuer, exp: hour }), { issuer, parties, now })).toBeDefined();
    expect(fetchesOf(issuer)).toBe(2);
  });

  it('with Clerk unreachable a cached JWKS is used up to 15 minutes past its 5, then the check is unavailable', async () => {
    const issuer = fresh();
    const start = Date.now();
    let t = start;
    const now = () => t;
    expect(await verifySession(await token({ iss: issuer, exp: hour }), { issuer, parties, now })).toBeDefined();
    jwks.down = true;
    t = start + 19 * 60_000;
    expect(await verifySession(await token({ iss: issuer, exp: hour }), { issuer, parties, now })).toBeDefined();
    t = start + 21 * 60_000;
    await expect(verifySession(await token({ iss: issuer, exp: hour }), { issuer, parties, now })).rejects.toBeInstanceOf(AuthUnavailable);
  });

  it('with Clerk unreachable and nothing cached the check is unavailable (not a refusal)', async () => {
    const issuer = fresh();
    jwks.down = true;
    await expect(verifySession(await token({ iss: issuer }), { issuer, parties })).rejects.toBeInstanceOf(AuthUnavailable);
  });

  it('failed refreshes back off: at most one fetch every 30 s', async () => {
    const issuer = fresh();
    let t = Date.now();
    const now = () => t;
    jwks.down = true;
    for (let i = 0; i < 3; i++) await expect(verifySession(await token({ iss: issuer, exp: hour }), { issuer, parties, now })).rejects.toBeInstanceOf(AuthUnavailable);
    expect(fetchesOf(issuer)).toBe(1);
    t += 31_000;
    jwks.down = false;
    expect(await verifySession(await token({ iss: issuer, exp: hour }), { issuer, parties, now })).toEqual({ userId: 'user_a' });
    expect(fetchesOf(issuer)).toBe(2);
  });

  it('an issuer configured with a trailing slash still works', async () => {
    expect(await verifySession(await token(), { issuer: `${ISSUER}/`, parties })).toEqual({ userId: 'user_a' });
  });

  it('a website azp is refused when the list holds only the app', async () => {
    expect(await verifySession(await token({ azp: WEB }), { issuer: ISSUER, parties })).toBeUndefined();
  });
});
