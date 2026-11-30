// A relay client for tests: connects through the Worker like the phone or the engine would, and records frames.
import { exports } from 'cloudflare:workers';
import { runInDurableObject } from 'cloudflare:test';
import { env } from 'cloudflare:workers';
import { token } from './tokens';

export const URL_ = 'https://relay.test';
let n = 0;
/** A user id no other test uses (tests share storage: WebSockets need --no-isolate). */
export const newUser = () => `user_${Date.now().toString(36)}_${++n}`;

export async function addDevice(user: string, id: string, kind = 'phone') {
  await runInDurableObject(env.USERS.getByName(user), async (_o, state) => {
    state.storage.sql.exec(
      'INSERT INTO devices (id, kind, name, public_key, updated_at) VALUES (?, ?, ?, ?, ?)',
      id, kind, id, 'key', Date.now(),
    );
  });
}

export async function upgrade(user: string | undefined, device: string, headers: Record<string, string> = {}) {
  const h: Record<string, string> = { Upgrade: 'websocket', 'X-Spark-Device': device, ...headers };
  if (user) h.Authorization = `Bearer ${await token({ sub: user })}`;
  return exports.default.fetch(`${URL_}/connect`, { headers: h });
}

export class Client {
  frames: unknown[] = [];
  closed: Promise<{ code: number; reason: string }>;
  private waiters: (() => void)[] = [];
  constructor(readonly ws: WebSocket) {
    ws.accept();
    ws.addEventListener('message', (e) => {
      this.frames.push(typeof e.data === 'string' ? JSON.parse(e.data) : e.data);
      for (const w of this.waiters.splice(0)) w();
    });
    this.closed = new Promise((r) => ws.addEventListener('close', (e) => r({ code: e.code, reason: e.reason })));
  }
  send(x: unknown) {
    this.ws.send(typeof x === 'string' ? x : JSON.stringify(x));
  }
  /** Resolves when at least `count` frames have arrived; rejects after `ms`. */
  async waitFor(count: number, ms = 2_000): Promise<unknown[]> {
    const end = Date.now() + ms;
    while (this.frames.length < count) {
      if (Date.now() > end) throw new Error(`waited for ${count} frames, got ${JSON.stringify(this.frames)}`);
      await new Promise<void>((r) => {
        this.waiters.push(r);
        setTimeout(r, 50);
      });
    }
    return this.frames;
  }
  /** Frames that arrive within `ms`, without waiting for any in particular. */
  async quiet(ms = 200): Promise<unknown[]> {
    await new Promise((r) => setTimeout(r, ms));
    return this.frames;
  }
}

export async function connect(user: string, device: string): Promise<Client> {
  const res = await upgrade(user, device);
  if (res.status !== 101 || !res.webSocket) throw new Error(`connect ${device}: ${res.status}`);
  return new Client(res.webSocket);
}
