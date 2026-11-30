// One Durable Object per user (named by the Clerk user id): the user's device rows in SQLite and their sockets,
// held with the Hibernation API. A frame goes only to a device row of this same object, so another user's device
// cannot be reached by construction. No timers or alarms: they would keep the object from hibernating.
import { DurableObject } from 'cloudflare:workers';
import { handOff } from './alerts';
import { CLOSE, type Device, DEVICES_MAX, FLOOD_MAX, type In, type LinkSend, parseOut, PING, PONG, SOCKET_MAX_AGE_MS, tooBig } from './wire';

type Attachment = { device: string; kind: string; at: number }; // at = connect time, ms

export class UserRelay extends DurableObject<Env> {
  private counts = new WeakMap<WebSocket, { start: number; n: number }>(); // flood guard, in memory only
  private ended = new WeakSet<WebSocket>(); // sockets whose end was already announced (a lost copy only repeats it)

  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    ctx.setWebSocketAutoResponse(new WebSocketRequestResponsePair(PING, PONG));
    this.schema();
  }

  private schema() {
    this.ctx.storage.sql.exec(
      'CREATE TABLE IF NOT EXISTS devices (id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, public_key TEXT NOT NULL, push_token TEXT, apns_env TEXT, updated_at INTEGER NOT NULL)',
    );
  }

  private row(id: string): { kind: string } | undefined {
    return this.ctx.storage.sql.exec<{ kind: string }>('SELECT kind FROM devices WHERE id = ?', id).toArray()[0];
  }

  /** Open sockets of one device, or of every device. */
  private open(device?: string, except?: WebSocket): WebSocket[] {
    return this.ctx.getWebSockets(device).filter((s) => s !== except && s.readyState === WebSocket.OPEN);
  }

  private tell(to: WebSocket[], m: In) {
    const text = JSON.stringify(m);
    for (const s of to) {
      try {
        s.send(text);
      } catch {
        // closing under us; its close handler tells the others
      }
    }
  }

  private announce(device: string, online: boolean) {
    this.tell(this.open().filter((s) => this.att(s)?.device !== device), { presence: { device, online } });
  }

  private att(ws: WebSocket): Attachment | undefined {
    return ws.deserializeAttachment() as Attachment | undefined;
  }

  private log(ev: string, f: Record<string, unknown>) {
    // ids and sizes only: never an envelope, a token or a key
    console.warn(JSON.stringify({ ev, user: this.ctx.id.toString().slice(0, 16), ...f }));
  }

  /**
   * Close every socket older than SOCKET_MAX_AGE_MS (4001 "sign in again"). Runs at each event of the object; an
   * auto-response runs no code, so a socket that only pings is closed at the object's next event, whoever causes it.
   */
  private expire() {
    const now = Date.now();
    for (const s of this.open()) {
      const a = this.att(s);
      if (a && now - a.at > SOCKET_MAX_AGE_MS) this.shut(s, CLOSE.SIGN_IN, 'sign in again');
    }
  }

  async fetch(req: Request): Promise<Response> {
    this.expire();
    const device = req.headers.get('X-Spark-Device') ?? '';
    const row = this.row(device);
    if (!row) return new Response(null, { status: 403 });
    const older = this.ctx.getWebSockets(device);
    const [client, server] = Object.values(new WebSocketPair());
    this.ctx.acceptWebSocket(server, [device]);
    server.serializeAttachment({ device, kind: row.kind, at: Date.now() } satisfies Attachment);
    for (const s of older) s.close(CLOSE.REPLACED, 'replaced');
    const rows = this.ctx.storage.sql.exec<{ id: string }>('SELECT id FROM devices WHERE id != ?', device).toArray();
    for (const { id } of rows) this.tell([server], { presence: { device: id, online: this.open(id).length > 0 } });
    this.announce(device, true);
    return new Response(null, { status: 101, webSocket: client });
  }

  // The device records and the one-shot send (RPC from the Worker, which has checked the token and the body).

  /** false when the user already has DEVICES_MAX devices and this is a new one. */
  putDevice(id: string, d: Device): boolean {
    this.expire();
    const sql = this.ctx.storage.sql;
    if (!this.row(id) && sql.exec<{ n: number }>('SELECT COUNT(*) AS n FROM devices').one().n >= DEVICES_MAX) return false;
    sql.exec(
      `INSERT INTO devices (id, kind, name, public_key, push_token, apns_env, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)
       ON CONFLICT(id) DO UPDATE SET kind = excluded.kind, name = excluded.name, public_key = excluded.public_key,
         push_token = excluded.push_token, apns_env = excluded.apns_env, updated_at = excluded.updated_at`,
      id, d.kind, d.name, d.publicKey, d.pushToken ?? null, d.apnsEnv ?? null, Date.now(),
    );
    return true;
  }

  listDevices(): { id: string; kind: string; name: string; publicKey: string; online: boolean }[] {
    this.expire();
    return this.ctx.storage.sql
      .exec<{ id: string; kind: string; name: string; public_key: string }>('SELECT id, kind, name, public_key FROM devices ORDER BY id')
      .toArray()
      .map((r) => ({ id: r.id, kind: r.kind, name: r.name, publicKey: r.public_key, online: this.open(r.id).length > 0 }));
  }

  deleteDevice(id: string): void {
    this.expire();
    this.ctx.storage.sql.exec('DELETE FROM devices WHERE id = ?', id);
    for (const s of this.ctx.getWebSockets(id)) this.shut(s, CLOSE.REMOVED, 'removed');
  }

  async linkSend(m: LinkSend): Promise<'sent' | 'forbidden' | { notified: boolean }> {
    this.expire();
    if (!this.row(m.from) || !this.row(m.to)) return 'forbidden';
    if (this.deliver(m.from, m.to, m.env)) return 'sent';
    return { notified: await this.alert(m.from, m.to, m.env, m.notify) };
  }

  /**
   * `to` has no socket: when the sender asked for an alert (`notify`, its id) and `to` has a push token, hand it to
   * the backend for Apple's push service. True when Apple took it; on "gone" the dead push token is cleared (unless
   * the device registered a new one meanwhile).
   */
  private async alert(from: string, to: string, env: string, notify?: string): Promise<boolean> {
    if (notify === undefined) return false;
    const r = this.ctx.storage.sql
      .exec<{ push_token: string | null; apns_env: string | null }>('SELECT push_token, apns_env FROM devices WHERE id = ?', to)
      .toArray()[0];
    if (!r?.push_token || !r.apns_env) return false;
    const result = await handOff(this.env, { token: r.push_token, apnsEnv: r.apns_env, alertId: notify, env, from });
    if (result === 'gone') {
      this.ctx.storage.sql.exec('UPDATE devices SET push_token = NULL, apns_env = NULL WHERE id = ? AND push_token = ?', to, r.push_token);
    }
    if (result !== 'sent') this.log('alert', { device: to, result }); // ids and the result only
    return result === 'sent';
  }

  /** Forget the user: every socket closed, every row gone (deleteAll is atomic for SQLite-backed objects). */
  async forget(): Promise<void> {
    for (const s of this.ctx.getWebSockets()) {
      this.ended.add(s);
      try {
        s.close(CLOSE.REMOVED, 'removed');
      } catch {}
    }
    await this.ctx.storage.deleteAll();
    this.schema(); // an empty table, so the object still answers (403 to a connect, [] to a list)
    this.log('forget', {});
  }

  /** {from, env} to `to`'s open sockets; false when none took it. */
  private deliver(from: string, to: string, env: string): boolean {
    const text = JSON.stringify({ from, env } satisfies In);
    let sent = false;
    for (const s of this.open(to)) {
      try {
        s.send(text);
        sent = true;
      } catch {}
    }
    return sent;
  }

  async webSocketMessage(ws: WebSocket, m: string | ArrayBuffer): Promise<void> {
    this.expire();
    if (ws.readyState !== WebSocket.OPEN) return; // just closed for its age: its frame is not sent
    const now = Date.now();
    const c = this.counts.get(ws);
    if (!c || now - c.start >= 1000) this.counts.set(ws, { start: now, n: 1 });
    else if (++c.n > FLOOD_MAX) return this.shut(ws, CLOSE.FLOOD, 'flood');
    if (tooBig(m)) return this.shut(ws, CLOSE.TOO_BIG, 'too big', typeof m === 'string' ? m.length : m.byteLength);
    const from = this.att(ws)?.device;
    const out = typeof m === 'string' ? parseOut(m) : undefined;
    if (!from || !out || out.to === from || !this.row(out.to)) return; // dropped: nothing is sent
    if (this.deliver(from, out.to, out.env)) return;
    const notified = await this.alert(from, out.to, out.env, out.notify);
    this.tell([ws], notified ? { offline: out.to, notified } : { offline: out.to });
  }

  private shut(ws: WebSocket, code: number, reason: string, size?: number) {
    this.log('close', { device: this.att(ws)?.device, code, size });
    try {
      ws.close(code, reason);
    } catch {}
    this.gone(ws);
  }

  /** A socket ended: offline presence unless its device still has another open socket. */
  private gone(ws: WebSocket) {
    if (this.ended.has(ws)) return;
    this.ended.add(ws);
    const device = this.att(ws)?.device;
    if (device && this.open(device, ws).length === 0) this.announce(device, false);
  }

  webSocketClose(ws: WebSocket, code: number, reason: string): void {
    // Reply to complete the closing handshake (Cloudflare's hibernation example), unless we closed it already.
    try {
      if (code >= 1000 && code < 5000 && ![1004, 1005, 1006, 1015].includes(code)) ws.close(code, reason);
      else ws.close();
    } catch {}
    this.gone(ws);
  }

  webSocketError(ws: WebSocket): void {
    this.webSocketClose(ws, 1006, '');
  }
}
