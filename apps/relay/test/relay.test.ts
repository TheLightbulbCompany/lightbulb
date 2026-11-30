import { evictAllDurableObjects, evictDurableObject, listDurableObjectIds, runInDurableObject } from 'cloudflare:test';
import { env, exports } from 'cloudflare:workers';
import { describe, expect, it } from 'vitest';
import { FRAME_MAX } from '../src/wire';
import { addDevice, Client, connect, newUser, upgrade, URL_ } from './client';
import { token } from './tokens';

const A = 'device-aaaa';
const B = 'device-bbbb';
const presence = (device: string, online: boolean) => ({ presence: { device, online } });

/** A user with devices A and B, both connected, past their first presence frames. */
async function pair() {
  const user = newUser();
  await addDevice(user, A, 'phone');
  await addDevice(user, B, 'mac');
  const a = await connect(user, A);
  await a.waitFor(1); // B offline
  const b = await connect(user, B);
  await b.waitFor(1); // A online
  await a.waitFor(2); // B online
  a.frames.length = 0;
  b.frames.length = 0;
  return { user, a, b };
}

describe('connect', () => {
  it('connect without a token → 401 and no Durable Object exists', async () => {
    const before = (await listDurableObjectIds(env.USERS)).length;
    const res = await upgrade(undefined, A);
    expect(res.status).toBe(401);
    expect(res.webSocket).toBeNull();
    const bad = await upgrade(undefined, A, { Authorization: 'Bearer not-a-token' });
    expect(bad.status).toBe(401);
    expect((await listDurableObjectIds(env.USERS)).length).toBe(before);
  });

  it('connect with an expired token → 401', async () => {
    const res = await exports.default.fetch(`${URL_}/connect`, {
      headers: { Upgrade: 'websocket', 'X-Spark-Device': A, Authorization: `Bearer ${await token({ exp: Math.floor(Date.now() / 1000) - 60 })}` },
    });
    expect(res.status).toBe(401);
  });

  it('a bad device id → 400, no upgrade → 426', async () => {
    const user = newUser();
    expect((await upgrade(user, 'short')).status).toBe(400);
    expect((await upgrade(user, 'has space in it')).status).toBe(400);
    const res = await exports.default.fetch(`${URL_}/connect`, {
      headers: { 'X-Spark-Device': A, Authorization: `Bearer ${await token({ sub: user })}` },
    });
    expect(res.status).toBe(426);
  });

  it('connect with a device that is not a row of this user → 403', async () => {
    const user = newUser();
    const other = newUser();
    await addDevice(other, A);
    expect((await upgrade(user, A)).status).toBe(403);
  });

  it('a client X-Spark-User header is ignored: the token decides the user', async () => {
    const user = newUser();
    const victim = newUser();
    await addDevice(victim, A);
    expect((await upgrade(user, A, { 'X-Spark-User': victim })).status).toBe(403);
  });

  it('connect with a good token and device → 101', async () => {
    const user = newUser();
    await addDevice(user, A);
    const res = await upgrade(user, A);
    expect(res.status).toBe(101);
    new Client(res.webSocket!).ws.close(1000);
  });
});

describe('routing', () => {
  it('a frame to the other device arrives as {from, env} with env unchanged', async () => {
    const { a, b } = await pair();
    const env_ = 'c2VhbGVk.ZW52ZWxvcGU_-' + '"\\ü';
    a.send({ action: 'send', to: B, env: env_ });
    expect(await b.waitFor(1)).toEqual([{ from: A, env: env_ }]);
    expect(await a.quiet()).toEqual([]);
  });

  it('a frame naming another user\'s device reaches nobody', async () => {
    const { a } = await pair();
    const other = newUser();
    await addDevice(other, 'device-cccc');
    const c = await connect(other, 'device-cccc');
    await c.quiet(50);
    c.frames.length = 0;
    a.send({ action: 'send', to: 'device-cccc', env: 'x' });
    expect(await c.quiet()).toEqual([]);
    expect(a.frames).toEqual([]);
  });

  it('a frame to itself is dropped', async () => {
    const { a, b } = await pair();
    a.send({ action: 'send', to: A, env: 'x' });
    expect(await a.quiet()).toEqual([]);
    expect(b.frames).toEqual([]);
  });

  it('a frame to a device with no socket → {offline} to the sender', async () => {
    const user = newUser();
    await addDevice(user, A);
    await addDevice(user, B);
    const a = await connect(user, A);
    await a.waitFor(1);
    a.send({ action: 'send', to: B, env: 'x' });
    expect((await a.waitFor(2))[1]).toEqual({ offline: B });
  });
});

describe('presence', () => {
  it('a new socket gets the other devices\' presence at once', async () => {
    const user = newUser();
    await addDevice(user, A);
    await addDevice(user, B);
    await addDevice(user, 'device-cccc');
    const c = await connect(user, 'device-cccc');
    await c.waitFor(2);
    const a = await connect(user, A);
    const got = await a.waitFor(2);
    expect(got).toEqual(expect.arrayContaining([presence(B, false), presence('device-cccc', true)]));
    expect(got).toHaveLength(2);
  });

  it('when B connects, A gets presence online; when B closes, A gets presence offline', async () => {
    const user = newUser();
    await addDevice(user, A);
    await addDevice(user, B);
    const a = await connect(user, A);
    expect(await a.waitFor(1)).toEqual([presence(B, false)]);
    const b = await connect(user, B);
    expect((await a.waitFor(2))[1]).toEqual(presence(B, true));
    expect(await b.waitFor(1)).toEqual([presence(A, true)]);
    b.ws.close(1000, 'bye');
    expect((await a.waitFor(3))[2]).toEqual(presence(B, false));
  });

  it('a second socket for the same device closes the first with 4000 and sends no offline presence', async () => {
    const { user, a, b } = await pair();
    const b2 = await connect(user, B);
    expect(await b.closed).toMatchObject({ code: 4000, reason: 'replaced' });
    await b2.waitFor(1);
    expect(await a.quiet(300)).toEqual([presence(B, true)]);
    a.send({ action: 'send', to: B, env: 'to the new one' });
    expect((await b2.waitFor(2))[1]).toEqual({ from: A, env: 'to the new one' });
  });
});

describe('keepalive and limits', () => {
  it('{"action":"ping"} gets {"pong":true} from the auto-response, without waking the object', async () => {
    const { user, a } = await pair();
    const stub = env.USERS.getByName(user);
    await evictAllDurableObjects(); // hibernate: the sockets stay open, the object leaves memory
    a.send('{"action":"ping"}');
    expect(await a.waitFor(1)).toEqual([{ pong: true }]);
    // Not running: the ping was answered by the runtime, not by the object (evict rejects a stopped object).
    await expect(evictDurableObject(stub)).rejects.toThrow();
    const stamp = await runInDurableObject(stub, (_o, state) => state.getWebSocketAutoResponseTimestamp(state.getWebSockets(A)[0]));
    expect(stamp).toBeInstanceOf(Date);
  });

  it('a frame of FRAME_MAX bytes is forwarded; one byte more closes the sender with 1009', async () => {
    const { a, b } = await pair();
    const head = `{"action":"send","to":"${B}","env":"`;
    const env_ = 'e'.repeat(FRAME_MAX - head.length - 2);
    a.send(`${head}${env_}"}`);
    const [got] = (await b.waitFor(1)) as { env: string }[];
    expect(got.env).toBe(env_);
    a.send(`${head}${env_}e"}`);
    expect(await a.closed).toMatchObject({ code: 1009 });
    expect(await b.quiet()).toHaveLength(2); // the first frame, then A's offline presence
    expect(b.frames[1]).toEqual(presence(A, false));
  });

  it('a malformed frame is dropped and the socket stays open', async () => {
    const { a, b } = await pair();
    for (const junk of ['not json', '{}', '[]', 'null', '{"action":"send","to":"device-bbbb"}', '{"action":"send","to":"x","env":"e"}', '{"action":"send","to":"device-bbbb","env":5}']) a.send(junk);
    a.ws.send(new Uint8Array([1, 2, 3]));
    a.send({ action: 'send', to: B, env: 'after' });
    expect(await b.waitFor(1)).toEqual([{ from: A, env: 'after' }]);
    expect(a.frames).toEqual([]);
  });

  it('100 frames arrive in the order sent', async () => {
    const { a, b } = await pair();
    for (let i = 0; i < 100; i++) a.send({ action: 'send', to: B, env: String(i) });
    const got = (await b.waitFor(100)) as { env: string }[];
    expect(got.map((f) => f.env)).toEqual(Array.from({ length: 100 }, (_, i) => String(i)));
  });

  it('101 frames within one second close the sender with 4008', async () => {
    const { a, b } = await pair();
    for (let i = 0; i < 101; i++) a.send({ action: 'send', to: B, env: String(i) });
    expect(await a.closed).toMatchObject({ code: 4008 });
    await b.waitFor(101);
    expect(await b.quiet()).toHaveLength(101); // 100 routed, then A's offline presence once
    expect(b.frames[100]).toEqual(presence(A, false));
  });

  it('after evictAllDurableObjects a frame still routes (attachments survive hibernation)', async () => {
    const { a, b } = await pair();
    await evictAllDurableObjects();
    a.send({ action: 'send', to: B, env: 'woke' });
    expect(await b.waitFor(1)).toEqual([{ from: A, env: 'woke' }]);
    b.send({ action: 'send', to: A, env: 'back' });
    expect(await a.waitFor(1)).toEqual([{ from: B, env: 'back' }]);
  });
});
