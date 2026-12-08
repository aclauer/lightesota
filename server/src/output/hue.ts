import https from "node:https";
import type { PeerCertificate } from "node:tls";
import type { HueLightInfo } from "../../../shared/src/index.js";
import { requirePhysicalOutput } from "./policy.js";
import { channelColors, closeStream, connectStream, ensureArea, streamPackets, type StreamArea, type StreamColors } from "./hue-stream.js";

/**
 * Signify's private CA for Hue bridges, as published in the Hue developer documentation. Bridges
 * on current firmware (and the BSB003 Bridge Pro) serve the v1 API over https only, with a
 * certificate issued by this CA whose common name is the bridge id. Requests verify the chain
 * against this CA and, once the bridge id is known, require the certificate's CN to match it.
 */
const HUE_ROOT_CA = `-----BEGIN CERTIFICATE-----
MIICMjCCAdigAwIBAgIUO7FSLbaxikuXAljzVaurLXWmFw4wCgYIKoZIzj0EAwIw
OTELMAkGA1UEBhMCTkwxFDASBgNVBAoMC1BoaWxpcHMgSHVlMRQwEgYDVQQDDAty
b290LWJyaWRnZTAiGA8yMDE3MDEwMTAwMDAwMFoYDzIwMzgwMTE5MDMxNDA3WjA5
MQswCQYDVQQGEwJOTDEUMBIGA1UECgwLUGhpbGlwcyBIdWUxFDASBgNVBAMMC3Jv
b3QtYnJpZGdlMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEjNw2tx2AplOf9x86
aTdvEcL1FU65QDxziKvBpW9XXSIcibAeQiKxegpq8Exbr9v6LBnYbna2VcaK0G22
jOKkTqOBuTCBtjAPBgNVHRMBAf8EBTADAQH/MA4GA1UdDwEB/wQEAwIBhjAdBgNV
HQ4EFgQUZ2ONTFrDT6o8ItRnKfqWKnHFGmQwdAYDVR0jBG0wa4AUZ2ONTFrDT6o8
ItRnKfqWKnHFGmShPaQ7MDkxCzAJBgNVBAYTAk5MMRQwEgYDVQQKDAtQaGlsaXBz
IEh1ZTEUMBIGA1UEAwwLcm9vdC1icmlkZ2WCFDuxUi22sYpLlwJY81Wrqy11phcO
MAoGCCqGSM49BAMCA0gAMEUCIEBYYEOsa07TH7E5MJnGw557lVkORgit2Rm1h3B2
sFgDAiEA1Fj/C3AN5psFMjo0//mrQebo0eKd3aWRx+pQY08mk48=
-----END CERTIFICATE-----`;

function hueRequest(ip: string, method: string, path: string, body: unknown, expectBridgeId: string | null, timeoutMs = 4000, extraHeaders: Record<string, string> = {}, signal?: AbortSignal): Promise<{ body: unknown; cn: string }> {
  return new Promise((resolve, reject) => {
    signal?.throwIfAborted();
    const data = body === undefined ? undefined : JSON.stringify(body);
    const checkServerIdentity = (_host: string, cert: PeerCertificate) => {
      const cn = String(cert.subject?.CN ?? "").toLowerCase();
      if (expectBridgeId && cn !== expectBridgeId.toLowerCase()) return new Error(`bridge certificate is for ${cn || "?"}, expected ${expectBridgeId}`);
      return undefined;
    };
    const req = https.request({
      host: ip, port: 443, method, path, ca: HUE_ROOT_CA, checkServerIdentity, timeout: timeoutMs, signal,
      headers: { "content-type": "application/json", ...extraHeaders, ...(data ? { "content-length": Buffer.byteLength(data) } : {}) },
    }, (res) => {
      const chunks: Buffer[] = [];
      const cn = String((res.socket as import("node:tls").TLSSocket).getPeerCertificate?.()?.subject?.CN ?? "");
      res.on("data", (c) => chunks.push(c));
      res.on("end", () => { try { resolve({ body: JSON.parse(Buffer.concat(chunks).toString("utf8")), cn }); } catch { reject(new Error(`bridge sent a non-JSON reply (${res.statusCode})`)); } });
    });
    req.on("timeout", () => req.destroy(new Error("bridge did not answer in time")));
    req.on("error", reject);
    if (data) req.write(data);
    req.end();
  });
}

/**
 * Hue Bridge client with v1 pairing/colors, v2 gradients and a rate-limited updater, plus
 * Entertainment API streaming (every light's segments in one message per frame) once paired with a
 * client key.
 */
export class HueBridge {
  private queue = new Map<string, { xy: [number, number]; bri: number; on: boolean; points?: [number, number][] }>();
  private lastSent = new Map<string, { xy: [number, number]; bri: number; on: boolean; points?: [number, number][]; at: number }>();
  /** v1 light id -> v2 resource id and gradient capability, learned on first use. */
  private v2: Map<string, { rid: string; points: number }> | null = null;
  private timer: NodeJS.Timeout | null = null;
  private epoch = 0;
  private pending = new Set<AbortController>();
  lastError: string | undefined;
  connected = false;
  /** PSK for Entertainment streaming, returned only by a pairing that asked for it. */
  clientKey = "";
  streamState: "off" | "starting" | "on" | "stopping" = "off";
  private stream: { socket: Awaited<ReturnType<typeof connectStream>>; area: StreamArea; lights: string; seq: number; watch: NodeJS.Timeout } | null = null;
  private streamEpoch = 0;
  private streamRetryAt = 0;
  lightCount = 0;

  /** Learned from /api/0/config on the first request; every later request must present a certificate for it. */
  bridgeId: string | null = null;

  constructor(public ip: string, public username: string, public rateHz: number) {}

  private path(path: string) { return `/api/${this.username}${path}`; }

  /** Read the bridge id over a chain-verified connection and pin it for the rest of the session. */
  private async ensureBridgeId(signal?: AbortSignal) {
    signal?.throwIfAborted();
    if (this.bridgeId) return;
    const { body, cn } = await hueRequest(this.ip, "GET", "/api/0/config", undefined, null, 4000, {}, signal);
    signal?.throwIfAborted();
    const id = String((body as { bridgeid?: string })?.bridgeid ?? "");
    if (!id) throw new Error("bridge did not report an id");
    if (cn.toLowerCase() !== id.toLowerCase()) throw new Error(`bridge certificate (${cn}) does not match its id (${id})`);
    this.bridgeId = id;
  }
  private async call(method: string, path: string, body?: unknown, timeoutMs = 4000, signal?: AbortSignal): Promise<unknown> {
    await this.ensureBridgeId(signal);
    signal?.throwIfAborted();
    return (await hueRequest(this.ip, method, path, body, this.bridgeId, timeoutMs, {}, signal)).body;
  }
  /** CLIP v2 call; the app key travels in a header instead of the path. */
  private async callV2(method: string, path: string, body?: unknown, timeoutMs = 4000, signal?: AbortSignal): Promise<unknown> {
    await this.ensureBridgeId(signal);
    signal?.throwIfAborted();
    const res = (await hueRequest(this.ip, method, path, body, this.bridgeId, timeoutMs, { "hue-application-key": this.username }, signal)).body as { errors?: { description: string }[]; data?: unknown[] };
    signal?.throwIfAborted();
    if (res?.errors?.length) throw new Error(res.errors.map((e) => e.description).join("; "));
    return res?.data ?? [];
  }
  /** Map v1 ids to v2 resource ids and gradient point counts. */
  private async ensureV2(signal?: AbortSignal): Promise<Map<string, { rid: string; points: number }>> {
    signal?.throwIfAborted();
    if (this.v2) return this.v2;
    const data = (await this.callV2("GET", "/clip/v2/resource/light", undefined, 4000, signal)) as Array<{ id: string; id_v1?: string; gradient?: { points_capable?: number } }>;
    signal?.throwIfAborted();
    const m = new Map<string, { rid: string; points: number }>();
    for (const l of data) { const v1 = /\/lights\/(\d+)$/.exec(l.id_v1 ?? "")?.[1]; if (v1) m.set(v1, { rid: l.id, points: l.gradient?.points_capable ?? 0 }); }
    this.v2 = m;
    return m;
  }

  /** Pair (the bridge's link button must have been pressed in the last 30 s); also asks for a streaming key. */
  async pair(): Promise<{ username: string; clientKey: string }> {
    requirePhysicalOutput();
    const body = (await this.call("POST", "/api", { devicetype: "lightesota#server", generateclientkey: true })) as Array<{ success?: { username: string; clientkey?: string }; error?: { type: number; description: string } }>;
    const first = body[0];
    if (first?.success?.username) {
      this.username = first.success.username;
      this.clientKey = first.success.clientkey ?? "";
      return { username: this.username, clientKey: this.clientKey };
    }
    throw new Error(first?.error?.description ?? "unexpected bridge response");
  }

  get canStream() { return !!(this.username && this.clientKey); }
  /** Lights the live stream drives; everything else keeps using the rate-limited updater. */
  get streamedLights(): Set<string> {
    return new Set(this.stream?.area.channels.flatMap((c) => c.members.map((m) => m.lightId)) ?? []);
  }

  /**
   * Keep a stream running to exactly these lights. Returns true when it is live; while it starts
   * (or after a failure, retried every 10 s) the caller keeps using the rate-limited updater.
   */
  streamTo(lightIds: string[]): boolean {
    requirePhysicalOutput();
    const key = [...lightIds].sort().join(",");
    if (this.streamState === "on" && this.stream?.lights === key) return true;
    if (this.streamState === "on") void this.stopStream();
    else if (this.streamState === "off" && Date.now() >= this.streamRetryAt) void this.startStream(lightIds, key);
    return false;
  }

  sendStream(colors: StreamColors) {
    requirePhysicalOutput();
    const s = this.stream;
    if (!s) return;
    for (const packet of streamPackets(s.area.id, s.seq++, channelColors(s.area.channels, colors))) s.socket.send(packet);
  }

  private async startStream(lightIds: string[], key: string) {
    this.streamState = "starting";
    const epoch = this.streamEpoch;
    const stale = () => epoch !== this.streamEpoch;
    let area: StreamArea | null = null;
    try {
      area = await ensureArea((method, path, body) => this.callV2(method, path, body), lightIds);
      if (stale()) return;
      await this.callV2("PUT", `/clip/v2/resource/entertainment_configuration/${area.id}`, { action: "start" });
      const socket = await connectStream(this.ip, this.username, this.clientKey);
      if (stale()) { closeStream(socket); await this.callV2("PUT", `/clip/v2/resource/entertainment_configuration/${area.id}`, { action: "stop" }).catch(() => {}); return; }
      const lost = (why: string) => {
        if (this.stream?.socket !== socket) return;
        clearInterval(this.stream.watch); closeStream(socket);
        this.stream = null; this.streamState = "off"; this.streamRetryAt = Date.now() + 10_000; this.lastSent.clear();
        this.lastError = `Hue streaming stopped: ${why}`;
      };
      socket.on("close", () => lost("the bridge closed the connection"));
      socket.on("error", (e: Error) => lost(e.message));
      // UDP has no hang-up: if the Hue app or another sync app takes the area over, packets just
      // stop landing. Check the area every 10 s and restart the stream when it is no longer ours.
      const areaId = area.id;
      const watch = setInterval(() => {
        this.callV2("GET", `/clip/v2/resource/entertainment_configuration/${areaId}`, undefined, 4000)
          .then((data) => { if ((data as { status?: string }[])[0]?.status !== "active") lost("the bridge ended the stream (another app may have taken the strips)"); })
          .catch(() => { /* A missed check is retried; real outages surface as socket errors. */ });
      }, 10_000);
      // Drop queued per-light updates so a late one cannot land on top of the stream.
      this.cancelPending();
      this.stream = { socket, area, lights: key, seq: 0, watch };
      this.streamState = "on"; this.connected = true; this.lastError = undefined;
    } catch (e) {
      // Leave no half-started area holding the strips (e.g. the handshake failed after "start").
      if (area) void this.callV2("PUT", `/clip/v2/resource/entertainment_configuration/${area.id}`, { action: "stop" }).catch(() => {});
      if (stale()) return;
      this.streamState = "off"; this.streamRetryAt = Date.now() + 10_000;
      this.lastError = `Hue streaming unavailable: ${(e as Error).message}`;
    }
  }

  /** End the stream and hand the lights back to the per-light updater, the Hue app and the dial. */
  async stopStream() {
    this.streamEpoch++;
    if (this.streamState === "off" || this.streamState === "stopping") return;
    const s = this.stream;
    this.stream = null;
    // A start still in flight sees the new epoch and tears itself down.
    if (!s) { this.streamState = "off"; return; }
    this.streamState = "stopping";
    clearInterval(s.watch);
    try {
      closeStream(s.socket);
      await this.callV2("PUT", `/clip/v2/resource/entertainment_configuration/${s.area.id}`, { action: "stop" }, 2000);
    } catch (e) { this.lastError = `Hue streaming stop: ${(e as Error).message}`; }
    finally { this.streamState = "off"; this.lastSent.clear(); }
  }

  async listLights(): Promise<HueLightInfo[]> {
    requirePhysicalOutput();
    if (!this.username) throw new Error("Hue bridge is not paired yet");
    const body = (await this.call("GET", this.path("/lights"))) as Record<string, { name: string; type: string; state: { on: boolean; reachable: boolean } }> | Array<{ error: { description: string } }>;
    if (Array.isArray(body)) throw new Error(body[0]?.error?.description ?? "bridge error");
    let caps: Map<string, { rid: string; points: number }> | null = null;
    try { this.v2 = null; caps = await this.ensureV2(); } catch { /* older bridges have no v2; gradient info is optional */ }
    const lights = Object.entries(body).map(([id, l]) => ({ id, name: l.name, type: l.type, reachable: l.state?.reachable ?? true, on: l.state?.on ?? false, ...(caps?.get(id)?.points ? { gradientPoints: caps.get(id)!.points } : {}) }));
    this.connected = true;
    this.lastError = undefined;
    this.lightCount = lights.length;
    return lights;
  }

  /** Queue a color for a light; the flush loop sends at most rateHz commands per second. */
  setColor(lightId: string, r: number, g: number, b: number, dim: number) {
    requirePhysicalOutput();
    const bri = Math.round(Math.max(0, Math.min(1, Math.max(r, g, b) * dim)) * 254);
    const on = bri > 0;
    const xy = rgbToXy(r, g, b);
    this.queue.set(lightId, { xy, bri: Math.max(1, bri), on });
    this.ensureLoop();
  }

  /**
   * Queue a gradient for a strip: one color per point along its length (first point = start of the
   * strip). The bridge blends between points; extra points are resampled to what it accepts.
   */
  setGradient(lightId: string, colors: [number, number, number][], dim: number) {
    requirePhysicalOutput();
    const bri = Math.round(Math.max(0, Math.min(1, Math.max(...colors.map((c) => Math.max(c[0], c[1], c[2]))) * dim)) * 254);
    const points = colors.map(([r, g, b]) => rgbToXy(r, g, b));
    this.queue.set(lightId, { xy: points[Math.floor(points.length / 2)] ?? [0.3127, 0.329], bri: Math.max(1, bri), on: bri > 0, points });
    this.ensureLoop();
  }

  private ensureLoop() {
    if (this.timer) return;
    this.timer = setInterval(() => void this.flushOne(), 1000 / Math.max(1, this.rateHz));
  }

  cancelPending() {
    this.epoch++; this.queue.clear(); this.lastSent.clear();
    for (const controller of this.pending) controller.abort();
    this.pending.clear();
  }
  stop() { if (this.timer) clearInterval(this.timer); this.timer = null; this.cancelPending(); void this.stopStream(); }

  private async flushOne() {
    requirePhysicalOutput();
    if (!this.username) return;
    // Lights coming off a stream get their next command only once the bridge has ended it.
    if (this.streamState === "stopping") return;
    // Pick the queued light whose change is largest / oldest.
    let bestId: string | null = null, bestScore = -1;
    const now = Date.now();
    for (const [id, s] of this.queue) {
      const last = this.lastSent.get(id);
      let score = 1;
      if (last) {
        let d = Math.abs(last.bri - s.bri) / 254 + Math.hypot(last.xy[0] - s.xy[0], last.xy[1] - s.xy[1]) * 4 + (last.on !== s.on ? 1 : 0);
        if (s.points && last.points && s.points.length === last.points.length) for (let i = 0; i < s.points.length; i++) d += Math.hypot(last.points[i][0] - s.points[i][0], last.points[i][1] - s.points[i][1]) * 4 / s.points.length;
        else if (!!s.points !== !!last.points) d += 1;
        const age = (now - last.at) / 1000;
        if (d < 0.02 && age < 10) { this.queue.delete(id); continue; }
        score = d + age * 0.05;
      } else score = 10;
      if (score > bestScore) { bestScore = score; bestId = id; }
    }
    if (!bestId) return;
    const s = this.queue.get(bestId)!;
    this.queue.delete(bestId);
    const epoch = this.epoch;
    const controller = new AbortController(); this.pending.add(controller);
    try {
      if (s.points) {
        const cap = (await this.ensureV2(controller.signal)).get(bestId);
        if (epoch !== this.epoch) return;
        if (!cap || cap.points < 2) throw new Error(`light ${bestId} is not a gradient light`);
        const pts = resample(s.points, cap.points);
        const bodyV2 = s.on
          ? { on: { on: true }, dimming: { brightness: Math.max(1, Math.round((s.bri / 254) * 100)) }, gradient: { points: pts.map(([x, y]) => ({ color: { xy: { x, y } } })) }, dynamics: { duration: 100 } }
          : { on: { on: false }, dynamics: { duration: 100 } };
        await this.callV2("PUT", `/clip/v2/resource/light/${cap.rid}`, bodyV2, 2000, controller.signal);
        if (epoch !== this.epoch) return;
        this.lastSent.set(bestId, { ...s, at: now });
        this.connected = true;
        this.lastError = undefined;
        return;
      }
      const body = s.on ? { on: true, xy: s.xy, bri: s.bri, transitiontime: 1 } : { on: false, transitiontime: 1 };
      const out = (await this.call("PUT", this.path(`/lights/${bestId}/state`), body, 2000, controller.signal)) as Array<{ error?: { description: string } }>;
      if (epoch !== this.epoch) return;
      const err = out.find((o) => o.error)?.error?.description;
      if (err) throw new Error(err);
      this.lastSent.set(bestId, { ...s, at: now });
      this.connected = true;
      this.lastError = undefined;
    } catch (e) {
      if (epoch !== this.epoch) return;
      this.lastError = (e as Error).message;
      this.connected = false;
    } finally { this.pending.delete(controller); }
  }
}

/** Resample a list of xy points to exactly n points (linear interpolation along the strip). */
export function resample(points: [number, number][], n: number): [number, number][] {
  if (points.length === n || points.length === 0) return points;
  if (points.length === 1) return Array.from({ length: n }, () => points[0]);
  const out: [number, number][] = [];
  for (let i = 0; i < n; i++) {
    const t = (i / (n - 1)) * (points.length - 1);
    const a = Math.floor(t), b = Math.min(points.length - 1, a + 1), k = t - a;
    out.push([round4(points[a][0] + (points[b][0] - points[a][0]) * k), round4(points[a][1] + (points[b][1] - points[a][1]) * k)]);
  }
  return out;
}

/** sRGB -> CIE xy (Hue "wide gamut" friendly). */
export function rgbToXy(r: number, g: number, b: number): [number, number] {
  const lin = (c: number) => (c > 0.04045 ? Math.pow((c + 0.055) / 1.055, 2.4) : c / 12.92);
  r = lin(r); g = lin(g); b = lin(b);
  const X = r * 0.664511 + g * 0.154324 + b * 0.162028;
  const Y = r * 0.283881 + g * 0.668433 + b * 0.047685;
  const Z = r * 0.000088 + g * 0.072310 + b * 0.986039;
  const sum = X + Y + Z;
  if (sum === 0) return [0.3127, 0.329];
  return [round4(X / sum), round4(Y / sum)];
}
const round4 = (v: number) => Math.round(v * 10000) / 10000;
