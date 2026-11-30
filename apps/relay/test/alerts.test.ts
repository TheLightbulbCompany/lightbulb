// Alerts: when the target device has no socket and the sender asked for an alert (`notify`, the alert id), the object
// hands it to the backend, which sends it through Apple's push service. The backend is msw here.
import { exports } from 'cloudflare:workers';
import { env } from 'cloudflare:workers';
import { runInDurableObject } from 'cloudflare:test';
import { http, HttpResponse } from 'msw';
import { describe, expect, it } from 'vitest';
import { connect, newUser, URL_ } from './client';
import { network, token } from './tokens';

const A = 'device-mac-aaaa';
const B = 'device-phone-bbbb';
const PUSH = 'ab'.repeat(32);
const BACKEND = 'https://api-dev.thelightbulb.company/api/v1/os/relay/push'; // BACKEND_URL of env.dev in wrangler.jsonc

type Seen = { headers: Headers; body: unknown };

/** The backend answers `result` (status 200, or 503 for unconfigured) and records each call. */
function backend(result: string | 'unreachable'): Seen[] {
  const seen: Seen[] = [];
  network.use(
    http.post(BACKEND, async ({ request }) => {
      seen.push({ headers: request.headers, body: await request.json() });
      if (result === 'unreachable') return HttpResponse.error();
      return HttpResponse.json({ result }, { status: result === 'unconfigured' ? 503 : 200 });
    }),
  );
  return seen;
}

async function rows(user: string, pushToken: string | null = PUSH) {
  await runInDurableObject(env.USERS.getByName(user), async (_o, state) => {
    const ins = 'INSERT INTO devices (id, kind, name, public_key, push_token, apns_env, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)';
    state.storage.sql.exec(ins, A, 'mac', A, 'key', null, null, Date.now());
    state.storage.sql.exec(ins, B, 'phone', B, 'key', pushToken, pushToken ? 'sandbox' : null, Date.now());
  });
}

async function phoneRow(user: string) {
  return runInDurableObject(env.USERS.getByName(user), async (_o, state) =>
    state.storage.sql.exec<{ push_token: string | null; apns_env: string | null }>('SELECT push_token, apns_env FROM devices WHERE id = ?', B).one(),
  );
}

/** A connected, B (the phone) away; A sends one frame. */
async function sendFromMac(user: string, frame: Record<string, unknown>) {
  const a = await connect(user, A);
  await a.waitFor(1); // B's presence: offline
  a.send({ action: 'send', to: B, env: 'SEALED', ...frame });
  return a;
}

describe('alerts', () => {
  it('offline target with notify and a push token → one POST to BACKEND_URL with the secret header and the alert; sender gets {offline, notified:true}', async () => {
    const user = newUser();
    await rows(user);
    const seen = backend('sent');
    const a = await sendFromMac(user, { notify: 'alert-1' });
    expect((await a.waitFor(2))[1]).toEqual({ offline: B, notified: true });
    expect(seen).toHaveLength(1);
    expect(seen[0].headers.get('X-Relay-Secret')).toBe('test-relay-secret');
    expect(seen[0].headers.get('User-Agent')).toBe('Spark-relay');
    expect(seen[0].body).toEqual({ token: PUSH, apnsEnv: 'sandbox', alertId: 'alert-1', env: 'SEALED', from: A });
  });

  it('without notify → no POST and {offline}', async () => {
    const user = newUser();
    await rows(user);
    const seen = backend('sent');
    const a = await sendFromMac(user, {});
    expect((await a.waitFor(2))[1]).toEqual({ offline: B });
    expect(seen).toHaveLength(0);
  });

  it('no push token → no POST and {offline}', async () => {
    const user = newUser();
    await rows(user, null);
    const seen = backend('sent');
    const a = await sendFromMac(user, { notify: 'alert-1' });
    expect((await a.waitFor(2))[1]).toEqual({ offline: B });
    expect(seen).toHaveLength(0);
  });

  it('backend answers gone → push_token cleared, sender gets {offline}', async () => {
    const user = newUser();
    await rows(user);
    backend('gone');
    const a = await sendFromMac(user, { notify: 'alert-1' });
    expect((await a.waitFor(2))[1]).toEqual({ offline: B });
    expect(await phoneRow(user)).toEqual({ push_token: null, apns_env: null });
  });

  it('backend answers unconfigured (503) → {offline}, the push token kept', async () => {
    const user = newUser();
    await rows(user);
    backend('unconfigured');
    const a = await sendFromMac(user, { notify: 'alert-1' });
    expect((await a.waitFor(2))[1]).toEqual({ offline: B });
    expect(await phoneRow(user)).toEqual({ push_token: PUSH, apns_env: 'sandbox' });
  });

  it('backend unreachable → {offline} without notified, socket open', async () => {
    const user = newUser();
    await rows(user);
    const seen = backend('unreachable');
    const a = await sendFromMac(user, { notify: 'alert-1' });
    expect((await a.waitFor(2))[1]).toEqual({ offline: B });
    expect(seen).toHaveLength(1); // one try, no retry
    expect(a.ws.readyState).toBe(WebSocket.OPEN);
    expect(await phoneRow(user)).toEqual({ push_token: PUSH, apns_env: 'sandbox' });
  });

  it('link/send offline with notify → 409 notified true; without a push token → notified false', async () => {
    const user = newUser();
    await rows(user);
    const seen = backend('sent');
    const send = async (b: Record<string, unknown>) =>
      exports.default.fetch(`${URL_}/os/link/send`, {
        method: 'POST',
        headers: { Authorization: `Bearer ${await token({ sub: user })}`, 'Content-Type': 'application/json' },
        body: JSON.stringify(b),
      });
    const res = await send({ from: A, to: B, env: 'SEALED', notify: 'alert-2' });
    expect(res.status).toBe(409);
    expect(await res.json()).toEqual({ detail: 'offline', notified: true });
    expect(seen.map((s) => s.body)).toEqual([{ token: PUSH, apnsEnv: 'sandbox', alertId: 'alert-2', env: 'SEALED', from: A }]);
    const plain = await send({ from: A, to: B, env: 'SEALED' });
    expect(await plain.json()).toEqual({ detail: 'offline', notified: false });
    expect(seen).toHaveLength(1);
  });
});
