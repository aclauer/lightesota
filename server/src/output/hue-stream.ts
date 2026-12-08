import { dtls } from "node-dtls-client";

/** Name of the entertainment area Lightesota creates on the bridge and streams to. */
export const AREA_NAME = "Lightesota";
/** The v2 HueStream format allows at most 20 channels per message. */
const MAX_CHANNELS_PER_PACKET = 20;

/** One entertainment channel: the strip points it covers, as (v1 light id, position 0..1 along the strip). */
export interface StreamChannel { id: number; members: { lightId: string; t: number }[] }
export interface StreamArea { id: string; channels: StreamChannel[] }
/** Per light: final (already dimmed) colors along it, first = start of the strip. One color for plain bulbs. */
export type StreamColors = Map<string, [number, number, number][]>;

type V2 = (method: string, path: string, body?: unknown) => Promise<unknown>;
type Ref = { rid: string; rtype: string };
interface V2Light { id: string; id_v1?: string; owner: Ref }
type Point = { x: number; y: number; z: number };
interface V2Entertainment { id: string; owner: Ref; renderer: boolean; segments?: { segments?: { start: number; length: number }[] } }
interface V2Area {
  id: string; metadata?: { name?: string }; status?: string;
  channels?: { channel_id: number; members?: { service: Ref; index: number }[] }[];
  locations?: { service_locations?: { service: Ref; positions?: Point[] }[] };
}

/**
 * Where each light sits in the area. The bridge ignores the layout we ask for beyond picking, for
 * every segment, the nearest of 14 fixed channel anchors (measured on the office Bridge Pro,
 * 2026-12-07): 5 across the front top (z > 0), 3 across front middle and front bottom, 3 across the
 * back (height ignored there). Lights placed near the same anchor share a channel and show one
 * color, so each strip gets its own row. Five strips split the top row (3 + 2 channels); a sixth
 * and later strip has to share.
 */
export function areaLayout(n: number): Point[][] {
  const row = (x0: number, x1: number, y: number, z: number): Point[] => [{ x: x0, y, z }, { x: x1, y, z }];
  const rows = [row(-1, 1, 1, 1), row(-1, 1, 1, 0), row(-1, 1, 1, -1), row(-1, 1, -1, 0)];
  if (n >= 5) rows[0] = row(-1, 0.05, 1, 1);
  return Array.from({ length: n }, (_, k) => (k === 4 ? row(0.15, 1, 1, 1) : rows[k > 4 ? 1 + ((k - 5) % 3) : k]));
}

/**
 * Find or create the Lightesota entertainment area holding exactly these lights in the layout of
 * areaLayout, and read which strip segments each of its channels drives.
 */
export async function ensureArea(v2: V2, lightIds: string[]): Promise<StreamArea> {
  const [lights, services] = await Promise.all([
    v2("GET", "/clip/v2/resource/light") as Promise<V2Light[]>,
    v2("GET", "/clip/v2/resource/entertainment") as Promise<V2Entertainment[]>,
  ]);
  const serviceOf = new Map<string, V2Entertainment>(); // v1 light id -> entertainment service
  const lightOf = new Map<string, string>(); // entertainment service id -> v1 light id
  for (const l of lights) {
    const v1 = /\/lights\/(\d+)$/.exec(l.id_v1 ?? "")?.[1];
    const svc = services.find((s) => s.renderer && s.owner.rid === l.owner.rid);
    if (v1 && svc && lightIds.includes(v1)) { serviceOf.set(v1, svc); lightOf.set(svc.id, v1); }
  }
  // Bridge light number order keeps every strip in the same slot however the rig lists them.
  const wanted = lightIds.filter((id) => serviceOf.has(id)).sort((a, b) => Number(a) - Number(b) || a.localeCompare(b));
  if (!wanted.length) throw new Error("none of the rig's Hue lights can stream (no entertainment service on the bridge)");
  const layout = areaLayout(wanted.length);
  const locations = {
    service_locations: wanted.map((id, k) => ({ service: { rid: serviceOf.get(id)!.id, rtype: "entertainment" }, positions: layout[k], equalization_factor: 1 })),
  };
  const sameLayout = (a: V2Area) => {
    const have = a.locations?.service_locations ?? [];
    return have.length === locations.service_locations.length && locations.service_locations.every((want) => {
      const got = have.find((h) => h.service.rid === want.service.rid)?.positions ?? [];
      return got.length === want.positions.length && got.every((p, i) => Math.abs(p.x - want.positions[i].x) + Math.abs(p.y - want.positions[i].y) + Math.abs(p.z - want.positions[i].z) < 0.01);
    });
  };
  const find = async () => ((await v2("GET", "/clip/v2/resource/entertainment_configuration")) as V2Area[]).find((a) => a.metadata?.name === AREA_NAME);
  let area = await find();
  if (!area) {
    await v2("POST", "/clip/v2/resource/entertainment_configuration", { type: "entertainment_configuration", metadata: { name: AREA_NAME }, configuration_type: "3dspace", locations });
    area = await find();
    if (!area) throw new Error("bridge did not keep the new entertainment area");
  } else if (!sameLayout(area)) {
    if (area.status === "active") await v2("PUT", `/clip/v2/resource/entertainment_configuration/${area.id}`, { action: "stop" });
    await v2("PUT", `/clip/v2/resource/entertainment_configuration/${area.id}`, { locations });
    area = await find();
    if (!area) throw new Error("entertainment area disappeared while updating it");
  }
  return { id: area.id, channels: channelMap(area, lightOf, services) };
}

/**
 * Map each channel's members (entertainment service + segment index) to strip positions: the
 * middle of that segment along the strip. Segments differ in length (a Flux strip's middle three
 * are twice as long as its end ones), so positions come from the bridge's segment table.
 */
export function channelMap(area: V2Area, lightOf: Map<string, string>, services: V2Entertainment[]): StreamChannel[] {
  const segments = new Map(services.map((s) => [s.id, s.segments?.segments ?? []]));
  return (area.channels ?? []).map((c) => ({
    id: c.channel_id,
    members: (c.members ?? []).flatMap((m) => {
      const lightId = lightOf.get(m.service.rid);
      if (!lightId) return [];
      const segs = segments.get(m.service.rid) ?? [];
      const total = segs.length ? segs[segs.length - 1].start + segs[segs.length - 1].length : 0;
      const seg = segs[m.index];
      return [{ lightId, t: seg && total > 0 ? (seg.start + seg.length / 2) / total : 0.5 }];
    }),
  }));
}

/** Color at position t (0..1) along a light's points, interpolated linearly. */
export function sample(colors: [number, number, number][], t: number): [number, number, number] {
  if (colors.length <= 1) return colors[0] ?? [0, 0, 0];
  const x = Math.max(0, Math.min(1, t)) * (colors.length - 1);
  const a = Math.floor(x), b = Math.min(colors.length - 1, a + 1), k = x - a;
  return [0, 1, 2].map((c) => colors[a][c] + (colors[b][c] - colors[a][c]) * k) as [number, number, number];
}

/** Average color for each channel; channels on lights missing from `colors` are sent dark. */
export function channelColors(channels: StreamChannel[], colors: StreamColors): { id: number; rgb: [number, number, number] }[] {
  return channels.map((c) => {
    const sum: [number, number, number] = [0, 0, 0];
    let n = 0;
    for (const m of c.members) {
      const pts = colors.get(m.lightId);
      if (!pts) continue;
      const s = sample(pts, m.t);
      sum[0] += s[0]; sum[1] += s[1]; sum[2] += s[2]; n++;
    }
    return { id: c.id, rgb: n ? [sum[0] / n, sum[1] / n, sum[2] / n] : [0, 0, 0] };
  });
}

/** HueStream v2 messages (RGB, 16 bits per component), split into packets of at most 20 channels. */
export function streamPackets(areaId: string, seq: number, channels: { id: number; rgb: [number, number, number] }[]): Buffer[] {
  const out: Buffer[] = [];
  for (let start = 0; start < channels.length; start += MAX_CHANNELS_PER_PACKET) {
    const part = channels.slice(start, start + MAX_CHANNELS_PER_PACKET);
    const buf = Buffer.alloc(52 + part.length * 7);
    buf.write("HueStream", 0, "ascii");
    buf[9] = 2; buf[10] = 0; // version 2.0
    buf[11] = seq & 0xff;
    // 12-13 reserved, 14 color space (0 = RGB), 15 reserved
    buf.write(areaId, 16, 36, "ascii");
    part.forEach((c, i) => {
      const o = 52 + i * 7;
      buf[o] = c.id;
      for (let k = 0; k < 3; k++) buf.writeUInt16BE(Math.round(Math.max(0, Math.min(1, c.rgb[k])) * 65535), o + 1 + k * 2);
    });
    out.push(buf);
  }
  return out;
}

/** Close a stream socket; the library throws if its UDP socket is already gone (e.g. the bridge hung up). */
export function closeStream(socket: dtls.Socket) {
  try { socket.close(); } catch { /* already closed */ }
}

/** Open the DTLS session the bridge expects on UDP 2100 once an area has been started. */
export function connectStream(ip: string, username: string, clientKey: string, port = 2100): Promise<dtls.Socket> {
  return new Promise((resolve, reject) => {
    const socket = dtls.createSocket({
      type: "udp4", address: ip, port, timeout: 3000,
      psk: { [username]: Buffer.from(clientKey, "hex") },
      ciphers: ["TLS_PSK_WITH_AES_128_GCM_SHA256"],
    });
    let done = false;
    socket.once("connected", () => { done = true; resolve(socket); });
    socket.once("error", (e: Error) => { if (!done) { done = true; reject(e); } });
  });
}
