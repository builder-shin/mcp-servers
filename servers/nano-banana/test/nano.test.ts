import assert from "node:assert/strict";
import { mkdtemp, readFile, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { collectOutputs, generateRequest, imagePart, maskEditRequest, svgRequest, upscaleRequest } from "../src/nano.ts";

const img = { type: "image", mime_type: "image/png", data: "AAAA" };

test("텍스트만 주면 input은 문자열이고 v1beta 전용 필드는 빠진다", () => {
  const r = generateRequest({ prompt: "고양이" });
  assert.equal(r.model, "gemini-nano-banana-3");
  assert.equal(r.input, "고양이");
  assert.deepEqual(r.response_format, [{ type: "text" }, { type: "image" }]);
  assert.ok(!("tools" in r) && !("generation_config" in r));
});

test("투명 배경은 PNG로 강제하고 JPEG와 함께 쓰면 거부한다", () => {
  const r = generateRequest({ prompt: "x", background: "transparent" });
  assert.deepEqual((r.response_format as object[])[1], { type: "image", mime_type: "image/png", background: "transparent" });
  assert.throws(() => generateRequest({ prompt: "x", background: "transparent", format: "jpeg" }));
});

test("이미지·동영상·검색·이어 고치기를 함께 넣는다", () => {
  const r = generateRequest({ prompt: "합쳐", images: [img], video: "https://youtu.be/x", google_search: "web_and_image", previous_interaction_id: "prev", thinking_level: "high" });
  assert.deepEqual(r.input, [{ type: "text", text: "합쳐" }, img, { type: "video", uri: "https://youtu.be/x", mime_type: "video/mp4" }]);
  assert.deepEqual(r.tools, [{ type: "google_search", search_types: ["web_search", "image_search"] }]);
  assert.equal(r.previous_interaction_id, "prev");
  assert.deepEqual(r.generation_config, { thinking_level: "high" });
});

test("업스케일은 텍스트와 비율 없이 task=upscale, 입력이 없으면 거부", () => {
  const r = upscaleRequest({ images: [img], image_size: "4K" });
  assert.deepEqual(r.input, [img]);
  assert.deepEqual(r.response_format, { type: "image", mime_type: "image/png", image_size: "4K" });
  assert.deepEqual(r.generation_config, { image_config: { task: "upscale" } });
  assert.throws(() => upscaleRequest({}));
});

test("SVG와 마스크 편집 요청 형태", () => {
  const s = svgRequest({ prompt: "로고" });
  assert.deepEqual(s.generation_config, { thinking_level: "medium", image_config: { task: "svg_layering" } });
  assert.deepEqual(s.response_modalities, ["text", "image"]);
  const m = maskEditRequest({ prompt: "하늘을 바꿔", base: img, mask: img });
  assert.equal((m.input as unknown[]).length, 3);
});

test("이미지 파일을 읽어 파트로 만들고, 마스크는 PNG만 받는다", async () => {
  const dir = await mkdtemp(join(tmpdir(), "nb-"));
  await writeFile(join(dir, "a.jpg"), "hi");
  const p = await imagePart(join(dir, "a.jpg"), "base_image");
  assert.deepEqual(p, { type: "image", mime_type: "image/jpeg", data: "aGk=", annotations: [{ type: "image_metadata", reference_type: "base_image" }] });
  await assert.rejects(imagePart(join(dir, "a.jpg"), "mask"));
  await assert.rejects(imagePart(join(dir, "a.gif")));
});

test("model_output의 이미지·SVG만 저장하고 생각 단계 이미지는 버린다", async () => {
  const dir = await mkdtemp(join(tmpdir(), "nb-"));
  const out = await collectOutputs({
    id: "int-1",
    steps: [
      { type: "thought", summary: [{ type: "image", mime_type: "image/png", data: "AAAA" }] },
      { type: "google_search_result", call_id: "c", result: [{ search_suggestions: "<div/>" }] },
      { type: "model_output", content: [
        { type: "text", text: "레이어 0: 배경" },
        { type: "image", mime_type: "image/png", data: Buffer.from("png").toString("base64") },
        { type: "image", mime_type: "image/svg+xml", data: Buffer.from("<svg/>").toString("base64") },
      ] },
    ],
  }, dir);
  assert.equal(out.id, "int-1");
  assert.deepEqual(out.texts, ["레이어 0: 배경"]);
  assert.equal(await readFile(out.searchSuggestions[0], "utf8"), "<div/>");
  assert.deepEqual(out.files.map((f) => f.path.split(".").pop()), ["png", "svg"]);
  assert.equal(await readFile(out.files[1].path, "utf8"), "<svg/>");
});
