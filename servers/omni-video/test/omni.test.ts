import assert from "node:assert/strict";
import { mkdtemp, readdir, readFile, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { GoogleGenAI } from "@google/genai";
import { checkSource, create, editRequest, extendRequest, generateRequest, imagePart, saveVideos, waitActive } from "../src/omni.ts";

const img = (data: string) => ({ type: "image", mime_type: "image/png", data });
const active = { get: async () => ({ state: "ACTIVE" }) } as never;
const uri = "https://generativelanguage.googleapis.com/v1beta/files/abc123:download?alt=media";
const result = (...content: object[]) => ({ id: "int-1", status: "completed", steps: [{ type: "thought" }, { type: "model_output", content }] });

test("텍스트만 주면 input은 문자열이고 지정하지 않은 값은 빠진다", () => {
  assert.deepEqual(generateRequest({ prompt: "고양이" }), {
    model: "gemini-omni-1.2-flash",
    input: "고양이",
    response_format: { type: "video", delivery: "uri" },
  });
});

test("첫·마지막 프레임은 순서대로 넣고 image_to_video로 보낸다", () => {
  const r = generateRequest({ prompt: "x", first_frame: img("A"), last_frame: img("B"), duration: 10, resolution: "1080p", aspect_ratio: "9:16" });
  assert.deepEqual(r.input, [img("A"), img("B"), { type: "text", text: "x" }]);
  assert.deepEqual(r.generation_config, { video_config: { task: "image_to_video" } });
  assert.deepEqual(r.response_format, { type: "video", delivery: "uri", duration: "10s", resolution: "1080p", aspect_ratio: "9:16" });
});

test("참조 이미지는 reference_to_video로 보낸다", () => {
  const r = generateRequest({ prompt: "x", reference_images: [img("A")] });
  assert.deepEqual(r.generation_config, { video_config: { task: "reference_to_video" } });
});

test("허용되지 않는 프레임 조합은 거부한다", () => {
  assert.throws(() => generateRequest({ prompt: "x", last_frame: img("B") }));
  assert.throws(() => generateRequest({ prompt: "x", first_frame: img("A"), reference_images: [img("B")] }));
  assert.throws(() => generateRequest({ prompt: "x", first_frame: img("A"), last_frame: img("B"), duration: 11 }));
});

test("편집·연장은 이전 결과나 올린 영상 중 하나를 쓴다", () => {
  const e = editRequest({ prompt: "지워", previous_interaction_id: "prev" });
  assert.equal(e.input, "지워");
  assert.equal(e.previous_interaction_id, "prev");
  assert.ok(!("generation_config" in e), "이전 결과와 task를 함께 보내면 API가 거부한다");
  assert.deepEqual(editRequest({ prompt: "지워", video_uri: "u", video_mime: "video/mp4" }).generation_config, { video_config: { task: "edit" } });
  const p = extendRequest({ prompt: "계속", previous_interaction_id: "prev" });
  assert.equal(p.input, "Extend this video. 계속");
  assert.ok(!("generation_config" in p));
  const x = extendRequest({ prompt: "계속", video_uri: "u", video_mime: "video/mp4", duration: 3 });
  assert.deepEqual(x.input, [{ type: "video", uri: "u", mime_type: "video/mp4" }, { type: "text", text: "계속" }]);
  assert.deepEqual(x.generation_config, { video_config: { task: "extend" } });
  assert.throws(() => checkSource({}));
  assert.throws(() => checkSource({ video: "a.mp4", previous_interaction_id: "prev" }));
});

test("지원하지 않는 이미지 형식은 거부한다", async () => {
  const dir = await mkdtemp(join(tmpdir(), "omni-"));
  await writeFile(join(dir, "a.jpg"), "hi");
  assert.deepEqual(await imagePart(join(dir, "a.jpg")), { type: "image", mime_type: "image/jpeg", data: "aGk=" });
  await assert.rejects(imagePart(join(dir, "a.gif")));
});

test("생성 요청은 실패해도 다시 보내지 않는다", async () => {
  let calls = 0;
  const server = createServer((_, res) => {
    calls++;
    res.writeHead(503, { "content-type": "application/json" }).end('{"error":{"code":"service_unavailable","message":"busy"}}');
  }).listen(0, "127.0.0.1");
  await new Promise((r) => server.once("listening", r));
  const ai = new GoogleGenAI({ apiKey: "test", httpOptions: { baseUrl: `http://127.0.0.1:${(server.address() as AddressInfo).port}`, apiVersion: "v1beta" } });
  await assert.rejects(create(ai, generateRequest({ prompt: "x" })));
  server.close();
  assert.equal(calls, 1);
});

test("파일이 준비될 때까지 기다리고, 실패 상태면 멈춘다", async () => {
  const states = ["PROCESSING", "ACTIVE"];
  await waitActive({ get: async () => ({ state: states.shift() }) } as never, "files/a", 1);
  assert.equal(states.length, 0);
  await assert.rejects(waitActive({ get: async () => ({ state: "FAILED" }) } as never, "files/a", 1), /실패/);
  await assert.rejects(waitActive({ get: async () => ({ state: "PROCESSING" }) } as never, "files/a", 1, 5), /끝나지 않았다/);
});

test("URI 영상은 키를 헤더로 보내 내려받아 저장한다", async (t) => {
  const dir = await mkdtemp(join(tmpdir(), "omni-"));
  const mock = t.mock.method(globalThis, "fetch", async () => new Response("mp4"));
  const out = await saveVideos(result({ type: "video", uri }), dir, "KEY", active);
  assert.equal(out.id, "int-1");
  assert.equal(await readFile(out.paths[0], "utf8"), "mp4");
  const [url, init] = mock.mock.calls[0].arguments as unknown as [string, RequestInit];
  assert.equal(url, uri);
  assert.deepEqual(init.headers, { "x-goog-api-key": "KEY" });
});

test("내려받다 끊기면 덜 받은 파일을 지우고 interaction_id와 주소를 알려 준다", async (t) => {
  const dir = await mkdtemp(join(tmpdir(), "omni-"));
  t.mock.method(globalThis, "fetch", async () => new Response(new ReadableStream({
    start(c) { c.enqueue(new TextEncoder().encode("mp")); },
    pull(c) { c.error(new Error("끊김")); },
  })));
  await assert.rejects(saveVideos(result({ type: "video", uri }), dir, "KEY", active), (e: Error) => {
    assert.match(e.message, /int-1/);
    assert.ok(e.message.includes(uri) && !e.message.includes("KEY"));
    return true;
  });
  assert.deepEqual(await readdir(dir), []);
});

test("영상이 없으면 모델 응답과 함께 오류를 낸다", async () => {
  await assert.rejects(saveVideos(result({ type: "text", text: "만들 수 없음" }), tmpdir(), "KEY", active), /만들 수 없음/);
});
