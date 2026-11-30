// One Durable Object per user (named by the Clerk user id): the user's device rows in SQLite and their sockets,
// held with the Hibernation API. A frame goes only to a device row of this same object, so another user's device
// cannot be reached by construction. No timers or alarms: they would keep the object from hibernating.
import { DurableObject } from 'cloudflare:workers';
import { CLOSE, FLOOD_MAX, type In, parseOut, PING, PONG, tooBig } from './wire';

type Attachment = { device: string; kind: string };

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

  async fetch(req: Request): Promise<Response> {
    const device = req.headers.get('X-Spark-Device') ?? '';
    const row = this.row(device);
    if (!row) return new Response(null, { status: 403 });
    const older = this.ctx.getWebSockets(device);
    const [client, server] = Object.values(new WebSocketPair());
    this.ctx.acceptWebSocket(server, [device]);
    server.serializeAttachment({ device, kind: row.kind } satisfies Attachment);
    for (const s of older) s.close(CLOSE.REPLACED, 'replaced');
    const rows = this.ctx.storage.sql.exec<{ id: string }>('SELECT id FROM devices WHERE id != ?', device).toArray();
    for (const { id } of rows) this.tell([server], { presence: { device: id, online: this.open(id).length > 0 } });
    this.announce(device, true);
    return new Response(null, { status: 101, webSocket: client });
  }

  webSocketMessage(ws: WebSocket, m: string | ArrayBuffer): void {
    const now = Date.now();
    const c = this.counts.get(ws);
    if (!c || now - c.start >= 1000) this.counts.set(ws, { start: now, n: 1 });
    else if (++c.n > FLOOD_MAX) return this.shut(ws, CLOSE.FLOOD, 'flood');
    if (tooBig(m)) return this.shut(ws, CLOSE.TOO_BIG, 'too big', typeof m === 'string' ? m.length : m.byteLength);
    const from = this.att(ws)?.device;
    const out = typeof m === 'string' ? parseOut(m) : undefined;
    if (!from || !out || out.to === from || !this.row(out.to)) return; // dropped: nothing is sent
    const to = this.open(out.to);
    if (to.length === 0) return this.tell([ws], { offline: out.to });
    let sent = false;
    const text = JSON.stringify({ from, env: out.env } satisfies In);
    for (const s of to) {
      try {
        s.send(text);
        sent = true;
      } catch {}
    }
    if (!sent) this.tell([ws], { offline: out.to });
  }

  private shut(ws: WebSocket, code: number, reason: string, size?: number) {
    this.log('close', { device: this.att(ws)?.device, code, size });
    ws.close(code, reason);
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
