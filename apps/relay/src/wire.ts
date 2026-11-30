// The relay's frames. Hand copies of the relay shapes in lightbulb-os packages/daemon/src/remote/contract.ts
// (RelayOut, RelayIn, FRAME_MAX); change both together. The relay never opens `env`.

export const FRAME_MAX = 262_144; // bytes of one frame a client sends; a bigger one closes its socket (CLOSE.TOO_BIG)
export const PING = '{"action":"ping"}';
export const PONG = '{"pong":true}';
export const DEVICE_ID = /^[A-Za-z0-9-]{8,64}$/;
export const FLOOD_MAX = 100; // frames per socket per second; more closes it (CLOSE.FLOOD)

export const CLOSE = { REPLACED: 4000, REMOVED: 4003, FLOOD: 4008, TOO_BIG: 1009 } as const;

export type Out = { action: 'send'; to: string; env: string; notify?: string };
export type In = { from: string; env: string } | { presence: { device: string; online: boolean } } | { offline: string; notified?: boolean };

const enc = new TextEncoder();
/** Bytes of a frame, counting only when the length alone does not decide it. */
export function tooBig(m: string | ArrayBuffer): boolean {
  if (typeof m !== 'string') return m.byteLength > FRAME_MAX;
  return m.length > FRAME_MAX || (m.length * 3 > FRAME_MAX && enc.encode(m).length > FRAME_MAX);
}

/** A send frame, or undefined for anything else (including over FRAME_MAX). Extra fields are ignored. */
export function parseOut(text: string): Out | undefined {
  if (tooBig(text)) return undefined;
  let x: unknown;
  try {
    x = JSON.parse(text);
  } catch {
    return undefined;
  }
  if (typeof x !== 'object' || x === null) return undefined;
  const { action, to, env, notify } = x as Record<string, unknown>;
  if (action !== 'send' || typeof to !== 'string' || !DEVICE_ID.test(to) || typeof env !== 'string') return undefined;
  if (notify !== undefined && (typeof notify !== 'string' || notify.length > 64)) return undefined;
  return notify === undefined ? { action, to, env } : { action, to, env, notify };
}
