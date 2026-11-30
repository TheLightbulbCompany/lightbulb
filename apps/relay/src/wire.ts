// The relay's frames. Hand copies of the relay shapes in lightbulb-os packages/daemon/src/remote/contract.ts
// (RelayOut, RelayIn, FRAME_MAX); change both together. The relay never opens `env`.

export const FRAME_MAX = 262_144; // bytes of one frame a client sends; a bigger one closes its socket (CLOSE.TOO_BIG)
export const PING = '{"action":"ping"}';
export const PONG = '{"pong":true}';
export const DEVICE_ID = /^[A-Za-z0-9-]{8,64}$/;
export const FLOOD_MAX = 100; // frames per socket per second; more closes it (CLOSE.FLOOD)

export const CLOSE = { REPLACED: 4000, SIGN_IN: 4001, REMOVED: 4003, FLOOD: 4008, TOO_BIG: 1009 } as const;
/** A socket outlives its token, so after this long it is closed (CLOSE.SIGN_IN) and the client reconnects signed in. */
export const SOCKET_MAX_AGE_MS = 3_600_000;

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

// The device routes' bodies (same shapes and rules as the backend's planned Task 2.1).
export const DEVICES_MAX = 20;
export type Device = { kind: 'phone' | 'mac' | 'windows'; name: string; publicKey: string; pushToken?: string; apnsEnv?: 'sandbox' | 'production' };
export type LinkSend = { from: string; to: string; env: string; notify?: string };

const KEY = /^[A-Za-z0-9_-]{87}$/; // base64url, no padding, of 65 bytes
const PUSH = /^[0-9a-fA-F]{64,200}$/;

function p256Point(s: unknown): boolean {
  if (typeof s !== 'string' || !KEY.test(s)) return false;
  const b = atob(s.replace(/-/g, '+').replace(/_/g, '/'));
  return b.length === 65 && b.charCodeAt(0) === 4;
}

const obj = (x: unknown): Record<string, unknown> | undefined =>
  typeof x === 'object' && x !== null && !Array.isArray(x) ? (x as Record<string, unknown>) : undefined;

/** A PUT /os/devices/{id} body, or undefined (422). */
export function parseDevice(x: unknown): Device | undefined {
  const b = obj(x);
  if (!b) return undefined;
  const { kind, name, publicKey, pushToken, apnsEnv } = b;
  if (kind !== 'phone' && kind !== 'mac' && kind !== 'windows') return undefined;
  if (typeof name !== 'string' || name.length < 1 || name.length > 64) return undefined;
  if (!p256Point(publicKey)) return undefined;
  if (pushToken !== undefined && (typeof pushToken !== 'string' || !PUSH.test(pushToken))) return undefined;
  if (apnsEnv !== undefined && apnsEnv !== 'sandbox' && apnsEnv !== 'production') return undefined;
  return { kind, name, publicKey: publicKey as string, pushToken, apnsEnv } as Device;
}

/** A POST /os/link/send body, or undefined (422). */
export function parseLinkSend(x: unknown): LinkSend | undefined {
  const b = obj(x);
  if (!b) return undefined;
  const { from, to, env, notify } = b;
  if (typeof from !== 'string' || !DEVICE_ID.test(from) || typeof to !== 'string' || !DEVICE_ID.test(to)) return undefined;
  if (typeof env !== 'string' || tooBig(env)) return undefined;
  if (notify !== undefined && (typeof notify !== 'string' || notify.length > 64)) return undefined;
  return { from, to, env, notify };
}
