// The alert hand-off: Workers cannot speak HTTP/2 to Apple, so the backend sends the push (apps/backend
// core/services/apns.py) and answers what happened. One try, no retry: an alert only nudges, and the question still
// shows on the computer. The envelope stays sealed; nothing here is logged. No timer of our own (a pending one keeps the
// object from hibernating): API Gateway ends a backend request at 30 s, and the backend gives Apple 10 s.

export type AlertResult = 'sent' | 'gone' | 'failed' | 'unconfigured';
const RESULTS: readonly string[] = ['sent', 'gone', 'failed', 'unconfigured'];

export async function handOff(
  env: Env,
  d: { token: string; apnsEnv: string; alertId: string; env: string; from: string },
): Promise<AlertResult> {
  try {
    const res = await fetch(`${env.BACKEND_URL}/api/v1/os/relay/push`, {
      method: 'POST',
      headers: { 'X-Relay-Secret': env.RELAY_SECRET, 'Content-Type': 'application/json', 'User-Agent': 'Spark-relay' },
      body: JSON.stringify(d),
    });
    const result = ((await res.json()) as { result?: unknown }).result; // 200, or 503 {result:"unconfigured"}
    return typeof result === 'string' && RESULTS.includes(result) ? (result as AlertResult) : 'failed';
  } catch {
    return 'failed';
  }
}
