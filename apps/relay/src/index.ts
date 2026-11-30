// The Worker: checks the Clerk session token of the desktop or phone app, never the website (or, for the backend's one route, the relay secret) before anything
// reaches a Durable Object (requests to an object are billed, and the object trusts what the Worker hands it), then
// makes one call on the user's own object.
import { AuthUnavailable, verifySession } from './auth';
import { DEVICE_ID, FRAME_MAX, parseDevice, parseLinkSend } from './wire';

export { UserRelay } from './user';

const parties = (env: Env) => env.RELAY_AUTHORIZED_PARTIES.split(',').map((s) => s.trim()).filter(Boolean);
const status = (s: number) => new Response(null, { status: s });
const json = (body: unknown, s = 200) => Response.json(body, { status: s });
const BODY_MAX = FRAME_MAX + 4_096; // a link/send body holds one envelope
const USER_ID = /^[A-Za-z0-9_-]{1,128}$/;

async function signedIn(req: Request, env: Env): Promise<string | undefined> {
  const m = /^Bearer (\S+)$/.exec(req.headers.get('Authorization') ?? '');
  if (!m) return undefined;
  return (await verifySession(m[1], { issuer: env.CLERK_ISSUER, parties: parties(env) }))?.userId;
}

/** A path segment decoded, or undefined for a malformed escape. */
function segment(s: string): string | undefined {
  try {
    return decodeURIComponent(s);
  } catch {
    return undefined;
  }
}

const TOO_BIG = Symbol('too big');

/** The JSON body (undefined when it is not JSON), or TOO_BIG: bytes are counted as they arrive, so a body with no Content-Length is bounded too. */
async function body(req: Request): Promise<unknown> {
  const chunks: Uint8Array[] = [];
  let size = 0;
  const reader = req.body?.getReader();
  for (let r = await reader?.read(); r && !r.done; r = await reader!.read()) {
    size += r.value.byteLength;
    if (size > BODY_MAX) {
      await reader!.cancel();
      return TOO_BIG;
    }
    chunks.push(r.value);
  }
  const text = await new Blob(chunks).text();
  try {
    return JSON.parse(text);
  } catch {
    return undefined;
  }
}

/** The relay secret, compared in constant time (both sides hashed first, so lengths match). */
async function relaySecret(req: Request, env: Env): Promise<boolean> {
  const got = req.headers.get('X-Relay-Secret');
  if (!got || !env.RELAY_SECRET) return false;
  const enc = new TextEncoder();
  const [a, b] = await Promise.all([got, env.RELAY_SECRET].map((s) => crypto.subtle.digest('SHA-256', enc.encode(s))));
  return crypto.subtle.timingSafeEqual(a, b);
}

export default {
  async fetch(req, env): Promise<Response> {
    const { pathname } = new URL(req.url);
    const forget = /^\/internal\/users\/([^/]+)$/.exec(pathname);
    if (forget && req.method === 'DELETE') {
      if (!(await relaySecret(req, env))) return status(403);
      const userId = segment(forget[1]);
      if (!userId || !USER_ID.test(userId)) return status(422);
      await env.USERS.getByName(userId).forget();
      return status(204);
    }

    const route = pathname === '/connect' || pathname === '/os/devices' || pathname === '/os/link/send' || pathname.startsWith('/os/devices/');
    if (!route) return status(404);
    if (Number(req.headers.get('Content-Length') ?? 0) > BODY_MAX) return status(413);
    let userId: string | undefined;
    try {
      userId = await signedIn(req, env);
    } catch (e) {
      if (e instanceof AuthUnavailable) return status(503); // Clerk's keys cannot be had: not the client's fault
      throw e;
    }
    if (!userId) return status(401);
    const user = env.USERS.getByName(userId);

    if (pathname === '/connect' && req.method === 'GET') {
      if (!DEVICE_ID.test(req.headers.get('X-Spark-Device') ?? '')) return status(400);
      if (req.headers.get('Upgrade')?.toLowerCase() !== 'websocket') return status(426);
      const headers = new Headers(req.headers);
      headers.delete('Authorization'); // the object needs only X-Spark-Device: it is already this user's object
      return user.fetch(new Request(req, { headers }));
    }
    if (pathname === '/os/devices' && req.method === 'GET') return json({ devices: await user.listDevices() });
    if (pathname === '/os/link/send' && req.method === 'POST') {
      const b = await body(req);
      if (b === TOO_BIG) return status(413);
      const m = parseLinkSend(b);
      if (!m) return status(422);
      const r = await user.linkSend(m);
      return r === 'sent' ? json({ sent: true }) : r === 'forbidden' ? status(403) : json({ detail: 'offline', notified: r.notified }, 409);
    }
    const one = /^\/os\/devices\/([^/]+)$/.exec(pathname);
    if (one && (req.method === 'PUT' || req.method === 'DELETE')) {
      const id = segment(one[1]);
      if (!id || !DEVICE_ID.test(id)) return status(422);
      if (req.method === 'DELETE') {
        await user.deleteDevice(id);
        return status(204);
      }
      const b = await body(req);
      if (b === TOO_BIG) return status(413);
      const d = parseDevice(b);
      if (!d) return status(422);
      return (await user.putDevice(id, d)) ? json({ id }) : json({ detail: 'too_many_devices' }, 409);
    }
    return status(405);
  },
} satisfies ExportedHandler<Env>;
