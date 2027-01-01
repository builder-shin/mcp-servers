// Gemini Omni Flash Interactions API 요청을 만들고, 만들어진 영상을 파일로 저장한다.
import { createWriteStream } from "node:fs";
import { mkdir, readFile, rm, writeFile } from "node:fs/promises";
import { extname, join, resolve } from "node:path";
import { Readable } from "node:stream";
import { pipeline } from "node:stream/promises";
import type { GoogleGenAI } from "@google/genai";

export const MODEL = "gemini-omni-1.2-flash";

export const ASPECT_RATIOS = ["16:9", "9:16"] as const;
export const RESOLUTIONS = ["360p", "720p", "1080p", "4k"] as const;

const IMAGE_MIME: Record<string, string> = {
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".webp": "image/webp",
  ".heic": "image/heic",
  ".heif": "image/heif",
};

const VIDEO_MIME: Record<string, string> = {
  ".mp4": "video/mp4",
  ".mov": "video/mov",
  ".webm": "video/webm",
  ".mpeg": "video/mpeg",
  ".mpg": "video/mpg",
  ".avi": "video/avi",
};

type Json = Record<string, unknown>;

export async function imagePart(path: string): Promise<Json> {
  const mime = IMAGE_MIME[extname(path).toLowerCase()];
  if (!mime) throw new Error(`지원하지 않는 이미지 형식: ${path} (png, jpg, webp, heic, heif만 가능)`);
  return { type: "image", mime_type: mime, data: (await readFile(resolve(path))).toString("base64") };
}

function request(a: { previous_interaction_id?: string }, input: string | Json[], format: Json, task?: string): Json {
  return clean({
    model: MODEL,
    input,
    previous_interaction_id: a.previous_interaction_id,
    // 영상은 인라인 권장 한도(4MB)를 쉽게 넘으므로 항상 URI로 받는다.
    response_format: clean({ type: "video", delivery: "uri", ...format }),
    // previous_interaction_id와 task를 함께 보내면 400이 난다.
    generation_config: task && !a.previous_interaction_id ? { video_config: { task } } : undefined,
  });
}

export interface GenerateArgs {
  prompt: string;
  first_frame?: Json;
  last_frame?: Json;
  reference_images?: Json[];
  duration?: number;
  resolution?: string;
  aspect_ratio?: string;
}

// 잘못된 조합은 이미지를 읽거나 요금이 드는 호출을 하기 전에 거른다.
export function checkGenerate(a: { first_frame?: unknown; last_frame?: unknown; reference_images?: unknown[]; duration?: number }): void {
  if (a.last_frame && !a.first_frame) throw new Error("last_frame은 first_frame과 함께 써야 한다.");
  if (a.first_frame && a.reference_images?.length) throw new Error("first_frame과 reference_images는 함께 쓸 수 없다. 하나만 골라라.");
  if (a.last_frame && (a.duration ?? 0) > 10) throw new Error("last_frame을 지정하면 길이는 10초까지다.");
}

export function generateRequest(a: GenerateArgs): Json {
  checkGenerate(a);
  const images = [a.first_frame, a.last_frame, ...(a.reference_images ?? [])].filter((p) => p !== undefined);
  const task = a.first_frame ? "image_to_video" : images.length ? "reference_to_video" : undefined;
  return request({}, images.length ? [...images, { type: "text", text: a.prompt }] : a.prompt,
    { duration: seconds(a.duration), resolution: a.resolution, aspect_ratio: a.aspect_ratio }, task);
}

export interface SourceArgs {
  prompt: string;
  video_uri?: string;
  video_mime?: string;
  previous_interaction_id?: string;
  resolution?: string;
}

export function checkSource(a: { video?: string; previous_interaction_id?: string }): void {
  if (!a.video === !a.previous_interaction_id) throw new Error("video와 previous_interaction_id 중 하나만 넣어라.");
}

function sourceInput(a: SourceArgs): string | Json[] {
  return a.video_uri ? [{ type: "video", uri: a.video_uri, mime_type: a.video_mime }, { type: "text", text: a.prompt }] : a.prompt;
}

export function editRequest(a: SourceArgs): Json {
  return request(a, sourceInput(a), { resolution: a.resolution }, "edit");
}

export function extendRequest(a: SourceArgs & { duration?: number }): Json {
  // 이전 결과를 이어 갈 때는 task를 못 쓰므로, 편집이 아니라 연장이라는 것을 프롬프트로 알린다.
  const input = a.previous_interaction_id ? `Extend this video. ${a.prompt}` : sourceInput(a);
  return request(a, input, { duration: seconds(a.duration), resolution: a.resolution }, "extend");
}

function seconds(n: number | undefined): string | undefined {
  return n === undefined ? undefined : `${n}s`;
}

function clean(o: Json): Json {
  return Object.fromEntries(Object.entries(o).filter(([, v]) => v !== undefined));
}

// 생성 요청은 SDK 기본 재시도(4번)를 끈다. 시간 초과 뒤 다시 보내면 요금이 두 번 나갈 수 있다.
export async function create(ai: GoogleGenAI, body: Json): Promise<Json> {
  return (await ai.interactions.create(body as never, { maxRetries: 0, timeout: 300_000 })) as unknown as Json;
}

type Files = Pick<GoogleGenAI["files"], "get">;

export async function waitActive(files: Files, name: string, intervalMs = 5_000, timeoutMs = 600_000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const file = await files.get({ name });
    if (file.state === "ACTIVE") return;
    if (file.state === "FAILED") throw new Error(`파일 처리 실패: ${name} ${file.error?.message ?? ""}`);
    if (Date.now() >= deadline) throw new Error(`파일 처리가 ${timeoutMs / 1000}초 안에 끝나지 않았다: ${name}`);
    await new Promise((r) => setTimeout(r, intervalMs));
  }
}

// 편집·연장할 로컬 영상을 Files API에 올린다.
export async function uploadVideo(ai: GoogleGenAI, path: string): Promise<{ video_uri: string; video_mime: string }> {
  const mimeType = VIDEO_MIME[extname(path).toLowerCase()];
  if (!mimeType) throw new Error(`지원하지 않는 영상 형식: ${path} (mp4, mov, webm, mpeg, avi만 가능)`);
  const file = await ai.files.upload({ file: resolve(path), config: { mimeType } });
  if (!file.name || !file.uri) throw new Error(`영상 업로드 결과에 주소가 없다: ${path}`);
  await waitActive(ai.files, file.name);
  return { video_uri: file.uri, video_mime: mimeType };
}

export interface Saved {
  id?: string;
  paths: string[];
  texts: string[];
}

// 이미 요금이 나간 결과이므로, 저장에 실패하면 다시 받을 수 있게 interaction_id와 주소를 오류에 남긴다.
export async function saveVideos(interaction: Json, outDir: string, apiKey: string, files: Files, intervalMs?: number): Promise<Saved> {
  const id = interaction.id as string | undefined;
  const out: Saved = { id, paths: [], texts: [] };
  const videos: Json[] = [];
  for (const step of (interaction.steps as Json[] | undefined) ?? []) {
    if (step.type !== "model_output") continue;
    if (step.error) throw new Error(`모델 오류: ${JSON.stringify(step.error)} (interaction_id: ${id})`);
    for (const block of (step.content as Json[] | undefined) ?? []) {
      if (block.type === "text" && block.text) out.texts.push(block.text as string);
      if (block.type === "video") videos.push(block);
    }
  }
  if (!videos.length) {
    const why = [interaction.errors && JSON.stringify(interaction.errors), ...out.texts].filter(Boolean).join("\n");
    throw new Error(`영상이 나오지 않았다 (status: ${interaction.status}, interaction_id: ${id}). 안전 정책에 걸렸을 수 있다.${why ? `\n${why}` : ""}`);
  }
  await mkdir(outDir, { recursive: true });
  const stamp = new Date().toISOString().replace(/[:.]/g, "-");
  for (const [i, video] of videos.entries()) {
    const path = join(outDir, `omni-video-${stamp}-${i + 1}.mp4`);
    try {
      if (video.data) await writeFile(path, Buffer.from(video.data as string, "base64"));
      else await download(video.uri as string, path, apiKey, files, intervalMs);
    } catch (e) {
      await rm(path, { force: true });
      throw new Error(`영상은 만들어졌지만(요금 발생) 저장하지 못했다: ${e instanceof Error ? e.message : e}\ninteraction_id: ${id}\n주소(API 키 필요): ${video.uri ?? "(없음)"}`, { cause: e });
    }
    out.paths.push(path);
  }
  return out;
}

async function download(uri: string, path: string, apiKey: string, files: Files, intervalMs?: number): Promise<void> {
  const name = uri?.match(/files\/[a-zA-Z0-9_-]+/)?.[0];
  if (!name) throw new Error("응답에 영상 파일 주소가 없다.");
  await waitActive(files, name, intervalMs);
  // SDK의 files.download는 받는 도중 연결이 끊기면 끝나지 않아서 직접 받는다.
  const res = await fetch(`https://generativelanguage.googleapis.com/v1beta/${name}:download?alt=media`, {
    headers: { "x-goog-api-key": apiKey },
    signal: AbortSignal.timeout(300_000),
  });
  if (!res.ok || !res.body) throw new Error(`다운로드 실패: HTTP ${res.status}`);
  await pipeline(Readable.fromWeb(res.body as never), createWriteStream(path));
}
