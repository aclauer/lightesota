import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { test } from "node:test";
import { defaultLasersState, engineFixtures } from "../../../shared/src/index.js";
import { defaultRig, defaultSettings } from "../defaults.js";
import type { Engine, EngineFrame } from "../engine/engine.js";
import type { HueBridge } from "./hue.js";
import { AREA_NAME, areaLayout, channelColors, ensureArea, sample, streamPackets, type StreamColors } from "./hue-stream.js";
import { OutputManager } from "./output.js";

const AREA_ID = "bed8e1fb-867e-4099-b93d-e27b7bba1425";

test("HueStream v2 packet: header, area id and 16-bit RGB per channel", () => {
  const [p] = streamPackets(AREA_ID, 258, [{ id: 3, rgb: [1, 0.5, 0] }, { id: 7, rgb: [0, 0, 2] }]);
  assert.equal(p.length, 52 + 2 * 7);
  assert.equal(p.subarray(0, 9).toString("ascii"), "HueStream");
  assert.deepEqual([...p.subarray(9, 16)], [2, 0, 2, 0, 0, 0, 0]); // version 2.0, seq wraps to 2, RGB
  assert.equal(p.subarray(16, 52).toString("ascii"), AREA_ID);
  assert.deepEqual([p[52], p.readUInt16BE(53), p.readUInt16BE(55), p.readUInt16BE(57)], [3, 65535, 32768, 0]);
  assert.deepEqual([p[59], p.readUInt16BE(60), p.readUInt16BE(62), p.readUInt16BE(64)], [7, 0, 0, 65535]);
  const many = streamPackets(AREA_ID, 0, Array.from({ length: 25 }, (_, id) => ({ id, rgb: [0, 0, 0] as [number, number, number] })));
  assert.deepEqual(many.map((b) => (b.length - 52) / 7), [20, 5]);
});

test("channels sample strip points by position and average shared members", () => {
  assert.deepEqual(sample([[0, 0, 0], [1, 1, 1]], 0.25), [0.25, 0.25, 0.25]);
  assert.deepEqual(sample([[0.2, 0.4, 0.6]], 0.9), [0.2, 0.4, 0.6]);
  const colors: StreamColors = new Map([["1", [[1, 0, 0], [0, 0, 0], [0, 0, 1]]], ["2", [[0, 1, 0]]]]);
  const out = channelColors([
    { id: 0, members: [{ lightId: "1", t: 0 }] },
    { id: 1, members: [{ lightId: "1", t: 0.5 }] },
    { id: 2, members: [{ lightId: "1", t: 1 }, { lightId: "2", t: 0.5 }] },
    { id: 3, members: [{ lightId: "9", t: 0 }] },
  ], colors);
  assert.deepEqual(out, [
    { id: 0, rgb: [1, 0, 0] },
    { id: 1, rgb: [0, 0, 0] }, // a dark segment stays dark
    { id: 2, rgb: [0, 0.5, 0.5] },
    { id: 3, rgb: [0, 0, 0] },
  ]);
});

function fakeBridge(areas: unknown[]) {
  const calls: Array<{ method: string; path: string; body?: unknown }> = [];
  // A Flux strip's segment table: the middle three are twice as long as the end ones.
  const seg7 = { segments: [[0, 3], [3, 3], [6, 6], [12, 6], [18, 6], [24, 3], [27, 3]].map(([start, length]) => ({ start, length })) };
  const lights = [{ id: "l1", id_v1: "/lights/1", owner: { rid: "d1", rtype: "device" } }, { id: "l2", id_v1: "/lights/2", owner: { rid: "d2", rtype: "device" } }, { id: "l3", id_v1: "/lights/3", owner: { rid: "d3", rtype: "device" } }];
  const services = [
    { id: "e1", owner: { rid: "d1", rtype: "device" }, renderer: true, segments: seg7 },
    { id: "e2", owner: { rid: "d2", rtype: "device" }, renderer: true, segments: seg7 },
    { id: "bridge", owner: { rid: "b", rtype: "device" }, renderer: false },
  ];
  const v2 = async (method: string, path: string, body?: unknown) => {
    calls.push({ method, path, body });
    if (path.endsWith("/light")) return lights;
    if (path.endsWith("/entertainment")) return services;
    if (method === "GET") return areas;
    if (method === "POST") {
      const locs = (body as { locations: { service_locations: { service: { rid: string } }[] } }).locations.service_locations;
      // The bridge splits each 7-segment strip into channels; mimic 3 per strip.
      const channels = locs.flatMap((l, k) => [[0, 1], [2, 3, 4], [5, 6]].map((idx, j) => ({ channel_id: k * 3 + j, members: idx.map((index) => ({ service: { rid: l.service.rid, rtype: "entertainment" }, index })) })));
      areas.push({ id: AREA_ID, metadata: { name: AREA_NAME }, status: "inactive", channels, locations: body && (body as { locations: unknown }).locations });
    }
    if (method === "PUT" && (body as { locations?: unknown }).locations) (areas.find((a) => (a as { id: string }).id === AREA_ID) as { locations: unknown }).locations = (body as { locations: unknown }).locations;
    return [];
  };
  return { v2, calls };
}

test("layout gives five strips 14 unshared anchors: one row each, the front top split 3 + 2", () => {
  const l = areaLayout(5).map((pts) => pts.map((p) => [p.x, p.y, p.z]));
  assert.deepEqual(l, [
    [[-1, 1, 1], [0.05, 1, 1]], [[-1, 1, 0], [1, 1, 0]], [[-1, 1, -1], [1, 1, -1]], [[-1, -1, 0], [1, -1, 0]], [[0.15, 1, 1], [1, 1, 1]],
  ]);
  assert.deepEqual(areaLayout(2)[0], [{ x: -1, y: 1, z: 1 }, { x: 1, y: 1, z: 1 }], "fewer strips keep whole rows");
  assert.equal(areaLayout(7).length, 7);
});

test("ensureArea creates the area, maps channels to segment middles, and re-lays out an old placement", async () => {
  const { v2, calls } = fakeBridge([
    { id: "other", metadata: { name: "Music area" }, channels: [] },
  ]);
  const area = await ensureArea(v2, ["2", "1", "3"]); // light 3 has no entertainment service
  const post = calls.find((c) => c.method === "POST")!.body as { configuration_type: string; locations: { service_locations: { service: { rid: string }; positions: { y: number; z: number }[] }[] } };
  assert.equal(post.configuration_type, "3dspace");
  assert.deepEqual(post.locations.service_locations.map((l) => [l.service.rid, l.positions[0].y, l.positions[0].z]), [["e1", 1, 1], ["e2", 1, 0]]);
  assert.equal(area.id, AREA_ID);
  assert.deepEqual(area.channels[0], { id: 0, members: [{ lightId: "1", t: 1.5 / 30 }, { lightId: "1", t: 4.5 / 30 }] });
  assert.deepEqual(area.channels[1].members.map((m) => m.t), [9 / 30, 15 / 30, 21 / 30]);
  assert.deepEqual(area.channels[5].members.map((m) => [m.lightId, m.t]), [["2", 25.5 / 30], ["2", 28.5 / 30]]);
  // Same strips in the same places: reused without writes, whatever order the rig lists them in.
  calls.length = 0;
  await ensureArea(v2, ["1", "2"]);
  assert.ok(calls.every((c) => c.method === "GET"));
  // An active area in an older placement is stopped and moved.
  const live = (await v2("GET", "/clip/v2/resource/entertainment_configuration") as { id: string; status: string; locations: { service_locations: { positions: { y: number }[] }[] } }[]).find((a) => a.id === AREA_ID)!;
  live.status = "active"; live.locations.service_locations[0].positions[0].y = 0.5;
  calls.length = 0;
  await ensureArea(v2, ["1", "2"]);
  assert.deepEqual(calls.filter((c) => c.method === "PUT").map((c) => Object.keys(c.body as object)[0]), ["action", "locations"]);
  await assert.rejects(ensureArea(v2, ["3"]), /none of the rig's Hue lights can stream/);
});

test("output streams every frame with per-segment brightness, falls back per light, and Stop ends the stream", () => {
  const rig = defaultRig();
  rig.fixtures.push({ id: "strip", name: "Strip", profileId: "hue-gradient-strip", hueLightId: "1", x: 5, y: 7, rotation: 0, tags: ["strip"], enabled: true });
  rig.fixtures.push({ id: "bulb", name: "Bulb", profileId: "hue-color-light", hueLightId: "2", x: 1, y: 1, rotation: 0, tags: [], enabled: true });
  const fixtures = engineFixtures(rig), engine = new EventEmitter() as Engine;
  const settings = defaultSettings(); settings.hue.enabled = true; settings.hue.username = "fake-test-only";
  const control = { lasers: defaultLasersState(), blackout: false, stopped: false, generation: 1 };
  const output = new OutputManager(engine, settings, rig, () => control);
  const ops: Array<{ kind: string; id?: string; colors?: StreamColors; dim?: number }> = [];
  let live = true;
  output.hue = {
    canStream: true, streamState: "on",
    streamTo(ids: string[]) { ops.push({ kind: "streamTo", id: ids.sort().join(",") }); return live; },
    sendStream(colors: StreamColors) { ops.push({ kind: "stream", colors }); },
    get streamedLights() { return new Set(["1"]); },
    stopStream() { ops.push({ kind: "stop" }); (output.hue as { streamState: string }).streamState = "stopping"; },
    cancelPending() { ops.push({ kind: "cancel" }); },
    setColor(id: string, _r: number, _g: number, _b: number, dim: number) { ops.push({ kind: "color", id, dim }); },
    setGradient(id: string, _c: unknown, dim: number) { ops.push({ kind: "gradient", id, dim }); },
  } as unknown as HueBridge;
  const frame: EngineFrame = { t: 0, fixtures, values: new Float32Array(fixtures.length * 8), colors: [] };
  // Strip: red, with brightness falling to zero along it. Bulb: blue at half.
  fixtures.forEach((f, i) => { frame.values[i * 8 + (f.id === "bulb" ? 2 : 0)] = 1; frame.values[i * 8 + 6] = f.id === "bulb" ? 0.5 : 1 - (f.segment ?? 0) / 4; });
  engine.emit("frame", frame);
  assert.equal(ops.find((o) => o.kind === "streamTo")!.id, "1,2");
  const sent = ops.find((o) => o.kind === "stream")!.colors!;
  assert.deepEqual(sent.get("1")!.map((c) => c[0]), [1, 0.75, 0.5, 0.25, 0]);
  assert.deepEqual(sent.get("2"), [[0, 0, 0.5]]);
  assert.deepEqual(ops.filter((o) => o.kind === "color" || o.kind === "gradient").map((o) => o.id), ["2"], "only the unstreamed light uses REST");
  // Every frame streams, not only every 100 ms.
  ops.length = 0; engine.emit("frame", frame);
  assert.deepEqual(ops.map((o) => o.kind), ["streamTo", "stream"]);
  // Stop: the stream ends and every light is sent dark through the per-light updater.
  ops.length = 0; control.stopped = true; control.generation++; engine.emit("frame", frame);
  assert.deepEqual(ops.map((o) => o.kind), ["cancel", "stop", "cancel", "gradient", "color"]);
  assert.ok(ops.filter((o) => o.dim !== undefined).every((o) => o.dim === 0));
  // While the stream is starting (or after it failed), strips keep the per-light updater.
  live = false; control.stopped = false; control.generation++; ops.length = 0; engine.emit("frame", frame);
  assert.deepEqual(ops.filter((o) => o.kind === "gradient").map((o) => o.dim), [0.5]);
});
