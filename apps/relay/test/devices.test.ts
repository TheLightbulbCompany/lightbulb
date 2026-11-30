import { exports } from 'cloudflare:workers';
import { describe, expect, it } from 'vitest';
import { connect, newUser, upgrade, URL_ } from './client';
import { token, WEB } from './tokens';
import { FRAME_MAX } from '../src/wire';

const A = 'device-aaaa';
const B = 'device-bbbb';
// base64url of a 65-byte uncompressed P-256 point (0x04 || X || Y)
const keyOf = (fill: number, first = 4) => {
  const b = new Uint8Array(65).fill(fill);
  b[0] = first;
  return btoa(String.fromCharCode(...b)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
};
const KEY = keyOf(7);
const body = (over: Record<string, unknown> = {}) => ({ kind: 'phone', name: 'My phone', publicKey: KEY, ...over });

async function api(user: string | undefined, method: string, path: string, json?: unknown, headers: Record<string, string> = {}) {
  const h: Record<string, string> = { ...headers };
  if (user) h.Authorization = `Bearer ${await token({ sub: user })}`;
  if (json !== undefined) h['Content-Type'] = 'application/json';
  return exports.default.fetch(`${URL_}${path}`, { method, headers: h, body: json === undefined ? undefined : typeof json === 'string' ? json : JSON.stringify(json) });
}
const put = (user: string, id: string, b: unknown = body()) => api(user, 'PUT', `/os/devices/${id}`, b);
const list = async (user: string) => ((await (await api(user, 'GET', '/os/devices')).json()) as { devices: Record<string, unknown>[] }).devices;

describe('devices', () => {
  it('the device routes need a session token (401)', async () => {
    expect((await api(undefined, 'GET', '/os/devices')).status).toBe(401);
    expect((await api(undefined, 'PUT', `/os/devices/${A}`, body())).status).toBe(401);
    expect((await api(undefined, 'POST', '/os/link/send', { from: A, to: B, env: 'x' })).status).toBe(401);
  });

  it('a website session (web-origin azp) is refused on the device routes (401)', async () => {
    const user = newUser();
    const h = { Authorization: `Bearer ${await token({ sub: user, azp: WEB })}`, 'Content-Type': 'application/json' };
    expect((await exports.default.fetch(`${URL_}/os/devices/${A}`, { method: 'PUT', headers: h, body: JSON.stringify(body()) })).status).toBe(401);
    expect((await exports.default.fetch(`${URL_}/os/devices`, { headers: h })).status).toBe(401);
    expect((await exports.default.fetch(`${URL_}/os/link/send`, { method: 'POST', headers: h, body: JSON.stringify({ from: A, to: B, env: 'x' }) })).status).toBe(401);
    expect(await list(user)).toEqual([]);
  });

  it('a malformed escape in a path → 422, not 500', async () => {
    const user = newUser();
    expect((await api(user, 'PUT', '/os/devices/%E0%A4%A', body())).status).toBe(422);
    expect((await api(user, 'DELETE', '/os/devices/%E0%A4%A')).status).toBe(422);
    expect((await api(undefined, 'DELETE', '/internal/users/%E0%A4%A', undefined, { 'X-Relay-Secret': 'test-relay-secret' })).status).toBe(422);
  });

  it('a body whose Content-Length is over the limit → 413 before it is read', async () => {
    const user = newUser();
    const res = await exports.default.fetch(`${URL_}/os/link/send`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${await token({ sub: user })}`, 'Content-Type': 'application/json', 'Content-Length': String(10_000_000) },
      body: '{}',
    });
    expect(res.status).toBe(413);
  });

  it('a body with no Content-Length (chunked) is counted as it is read: over the limit → 413 and the stream is cancelled; at the limit → accepted', async () => {
    const BODY_MAX = FRAME_MAX + 4_096;
    const chunked = (bytes: Uint8Array) => {
      let at = 0;
      const s = { cancelled: false, sent: 0 };
      const stream = new ReadableStream<Uint8Array>({
        pull(c) {
          if (at >= bytes.length) return c.close();
          const chunk = bytes.subarray(at, at + 16_384);
          at += chunk.length;
          s.sent = at;
          c.enqueue(chunk);
        },
        cancel() {
          s.cancelled = true;
        },
      });
      return { stream, s };
    };
    const send = async (user: string, method: string, path: string, stream: ReadableStream) =>
      exports.default.fetch(`${URL_}${path}`, { method, headers: { Authorization: `Bearer ${await token({ sub: user })}`, 'Content-Type': 'application/json' }, body: stream });

    const user = newUser();
    for (const [method, path] of [['PUT', `/os/devices/${A}`], ['POST', '/os/link/send']]) {
      const big = chunked(new Uint8Array(BODY_MAX * 8).fill(0x20));
      const res = await send(user, method, path, big.stream);
      expect(res.status).toBe(413);
      expect(big.s.cancelled).toBe(true);
      expect(big.s.sent).toBeLessThan(BODY_MAX * 8);
    }
    const json = JSON.stringify(body());
    const exact = chunked(new TextEncoder().encode(json + ' '.repeat(BODY_MAX - json.length)));
    expect((await send(user, 'PUT', `/os/devices/${A}`, exact.stream)).status).toBe(200);
  });

  it('two users registering the same device id do not affect each other', async () => {
    const u1 = newUser();
    const u2 = newUser();
    expect((await put(u1, A, body({ name: 'One' }))).status).toBe(200);
    expect((await put(u2, A, body({ name: 'Two', publicKey: keyOf(9) }))).status).toBe(200);
    expect(await list(u1)).toEqual([{ id: A, kind: 'phone', name: 'One', publicKey: KEY, online: false }]);
    expect(await list(u2)).toEqual([{ id: A, kind: 'phone', name: 'Two', publicKey: keyOf(9), online: false }]);
    const c1 = await connect(u1, A);
    await c1.quiet(50);
    expect((await list(u2))[0].online).toBe(false);
    expect((await api(u2, 'DELETE', `/os/devices/${A}`)).status).toBe(204);
    expect(await c1.quiet(100)).toEqual([]);
    expect(await list(u1)).toHaveLength(1);
  });

  it('PUT creates a device and a second PUT updates it', async () => {
    const user = newUser();
    const res = await put(user, A);
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ id: A });
    expect(await list(user)).toEqual([{ id: A, kind: 'phone', name: 'My phone', publicKey: KEY, online: false }]);
    expect((await put(user, A, body({ name: 'Renamed', pushToken: 'ab'.repeat(32), apnsEnv: 'sandbox' }))).status).toBe(200);
    expect(await list(user)).toEqual([{ id: A, kind: 'phone', name: 'Renamed', publicKey: KEY, online: false }]);
  });

  it('PUT validation 422', async () => {
    const user = newUser();
    const bad = [
      body({ kind: 'tablet' }),
      body({ publicKey: keyOf(7, 3) }),
      body({ publicKey: KEY.slice(1) }),
      body({ publicKey: `${KEY}A` }),
      body({ publicKey: KEY.replace(/^./, '+') }),
      body({ name: '' }),
      body({ name: 'n'.repeat(65) }),
      body({ name: 5 }),
      body({ pushToken: 'ab'.repeat(31) }),
      body({ pushToken: 'zz'.repeat(32) }),
      body({ pushToken: 'a'.repeat(201) }),
      body({ apnsEnv: 'staging' }),
      'not json',
      [],
    ];
    for (const b of bad) expect((await put(user, A, b)).status, JSON.stringify(b)).toBe(422);
    expect((await put(user, 'short', body())).status).toBe(422);
    expect((await put(user, 'bad_id_with_underscore', body())).status).toBe(422);
    expect((await put(user, A, body({ name: 'n'.repeat(64), pushToken: 'a'.repeat(200), apnsEnv: 'production', kind: 'windows' }))).status).toBe(200);
    expect(await list(user)).toHaveLength(1);
  });

  it('a 21st device → 409', async () => {
    const user = newUser();
    for (let i = 0; i < 20; i++) expect((await put(user, `device-${String(i).padStart(4, '0')}`)).status).toBe(200);
    const res = await put(user, 'device-0020');
    expect(res.status).toBe(409);
    expect(await res.json()).toEqual({ detail: 'too_many_devices' });
    expect((await put(user, 'device-0003', body({ name: 'still updatable' }))).status).toBe(200);
  });

  it('GET lists only this user\'s devices and online follows the live socket', async () => {
    const user = newUser();
    const other = newUser();
    await put(user, A);
    await put(user, B, body({ kind: 'mac', name: 'Mac' }));
    await put(other, 'device-cccc');
    expect((await list(user)).map((d) => d.id).sort()).toEqual([A, B]);
    const a = await connect(user, A);
    await a.waitFor(1);
    expect((await list(user)).find((d) => d.id === A)?.online).toBe(true);
    a.ws.close(1000);
    await a.closed;
    await a.quiet(50);
    expect((await list(user)).find((d) => d.id === A)?.online).toBe(false);
  });

  it('DELETE removes the row, closes its socket with 4003 and the other device sees presence offline', async () => {
    const user = newUser();
    await put(user, A);
    await put(user, B);
    const a = await connect(user, A);
    await a.waitFor(1);
    const b = await connect(user, B);
    await a.waitFor(2);
    a.frames.length = 0;
    expect((await api(user, 'DELETE', `/os/devices/${B}`)).status).toBe(204);
    expect(await b.closed).toMatchObject({ code: 4003 });
    expect(await a.waitFor(1)).toEqual([{ presence: { device: B, online: false } }]);
    expect(await a.quiet()).toHaveLength(1);
    expect((await list(user)).map((d) => d.id)).toEqual([A]);
  });

  it('a deleted device can no longer connect (403)', async () => {
    const user = newUser();
    await put(user, A);
    expect((await api(user, 'DELETE', `/os/devices/${A}`)).status).toBe(204);
    expect((await upgrade(user, A)).status).toBe(403);
  });
});

describe('link/send', () => {
  async function two() {
    const user = newUser();
    await put(user, A);
    await put(user, B, body({ kind: 'mac' }));
    return user;
  }

  it('link/send delivers to the live socket', async () => {
    const user = await two();
    const b = await connect(user, B);
    await b.waitFor(1);
    const res = await api(user, 'POST', '/os/link/send', { from: A, to: B, env: 'sealed' });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ sent: true });
    expect((await b.waitFor(2))[1]).toEqual({ from: A, env: 'sealed' });
  });

  it('link/send to another user\'s device → 403', async () => {
    const user = await two();
    const other = newUser();
    await put(other, 'device-cccc');
    const c = await connect(other, 'device-cccc');
    await c.quiet(50);
    expect((await api(user, 'POST', '/os/link/send', { from: A, to: 'device-cccc', env: 'x' })).status).toBe(403);
    expect(await c.quiet()).toEqual([]);
  });

  it('link/send from a device that is not mine → 403', async () => {
    const user = await two();
    expect((await api(user, 'POST', '/os/link/send', { from: 'device-zzzz', to: B, env: 'x' })).status).toBe(403);
  });

  it('link/send to a device with no socket → 409 offline', async () => {
    const user = await two();
    const res = await api(user, 'POST', '/os/link/send', { from: A, to: B, env: 'x', notify: 'alert-1' });
    expect(res.status).toBe(409);
    expect(await res.json()).toEqual({ detail: 'offline', notified: false }); // B has no push token
  });

  it('link/send with a bad body → 422', async () => {
    const user = await two();
    for (const b of [{ from: A, to: B }, { from: A, to: 'x', env: 'e' }, { from: A, to: B, env: 'e'.repeat(262_145) }, { from: A, to: B, env: 'e', notify: 'n'.repeat(65) }, 'junk']) {
      expect((await api(user, 'POST', '/os/link/send', b)).status).toBe(422);
    }
  });
});

describe('forgetting a user', () => {
  it('DELETE /internal/users with a wrong or missing secret → 403', async () => {
    const user = newUser();
    await put(user, A);
    expect((await api(undefined, 'DELETE', `/internal/users/${user}`)).status).toBe(403);
    expect((await api(undefined, 'DELETE', `/internal/users/${user}`, undefined, { 'X-Relay-Secret': 'wrong' })).status).toBe(403);
    expect((await api(undefined, 'DELETE', `/internal/users/${user}`, undefined, { 'X-Relay-Secret': 'test-relay-secret-and-more' })).status).toBe(403);
    // a Clerk session is not the secret
    expect((await api(user, 'DELETE', `/internal/users/${user}`)).status).toBe(403);
    expect(await list(user)).toHaveLength(1);
  });

  it('with the secret: sockets closed, then GET lists none and a connect is refused 403', async () => {
    const user = newUser();
    await put(user, A);
    await put(user, B);
    const a = await connect(user, A);
    const b = await connect(user, B);
    await b.waitFor(1);
    expect((await api(undefined, 'DELETE', `/internal/users/${user}`, undefined, { 'X-Relay-Secret': 'test-relay-secret' })).status).toBe(204);
    expect(await a.closed).toMatchObject({ code: 4003 });
    expect(await b.closed).toMatchObject({ code: 4003 });
    expect(await list(user)).toEqual([]);
    expect((await upgrade(user, A)).status).toBe(403);
    // and the user can start again
    expect((await put(user, A)).status).toBe(200);
  });
});
