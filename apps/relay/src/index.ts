// The Worker: checks the Clerk session token before anything reaches a Durable Object (requests to an object are
// billed, and the object trusts X-Spark-User), then hands the request to the user's own object.
import { verifySession } from './auth';
import { DEVICE_ID } from './wire';

export { UserRelay } from './user';

const parties = (env: Env) => env.CLERK_AUTHORIZED_PARTIES.split(',').map((s) => s.trim()).filter(Boolean);

async function signedIn(req: Request, env: Env): Promise<string | undefined> {
  const m = /^Bearer (\S+)$/.exec(req.headers.get('Authorization') ?? '');
  if (!m) return undefined;
  return (await verifySession(m[1], { issuer: env.CLERK_ISSUER, parties: parties(env) }))?.userId;
}

export default {
  async fetch(req, env): Promise<Response> {
    const url = new URL(req.url);
    if (url.pathname === '/connect' && req.method === 'GET') {
      const userId = await signedIn(req, env);
      if (!userId) return new Response(null, { status: 401 });
      if (!DEVICE_ID.test(req.headers.get('X-Spark-Device') ?? '')) return new Response(null, { status: 400 });
      if (req.headers.get('Upgrade')?.toLowerCase() !== 'websocket') return new Response(null, { status: 426 });
      const headers = new Headers(req.headers);
      headers.delete('Authorization');
      headers.set('X-Spark-User', userId); // replaces any copy the client sent
      return env.USERS.getByName(userId).fetch(new Request(req, { headers }));
    }
    return new Response(null, { status: 404 });
  },
} satisfies ExportedHandler<Env>;
