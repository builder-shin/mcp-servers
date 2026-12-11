// 나노 바나나 3 Interactions API 요청을 만들고, 응답의 결과물을 파일로 저장한다.
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { extname, join, resolve } from "node:path";

export const MODEL = "gemini-nano-banana-3";

export const ASPECT_RATIOS = ["1:1", "1:4", "1:8", "2:3", "3:2", "3:4", "4:1", "4:3", "4:5", "5:4", "8:1", "9:16", "16:9", "21:9"] as const;
export const IMAGE_SIZES = ["1K", "2K", "4K", "8K"] as const;
export const THINKING_LEVELS = ["minimal", "medium", "high"] as const;

const INPUT_MIME: Record<string, string> = {
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".webp": "image/webp",
  ".heic": "image/heic",
  ".heif": "image/heif",
};

const OUTPUT_EXT: Record<string, string> = {
  "image/png": "png",
  "image/jpeg": "jpg",
  "image/webp": "webp",
  "image/svg+xml": "svg",
};

type Json = Record<string, unknown>;

export async function imagePart(path: string, referenceType?: "base_image" | "mask"): Promise<Json> {
  const mime = INPUT_MIME[extname(path).toLowerCase()];
  if (!mime) throw new Error(`지원하지 않는 이미지 형식: ${path} (png, jpg, webp, heic, heif만 가능)`);
  if (referenceType === "mask" && mime !== "image/png") throw new Error(`마스크는 PNG여야 한다: ${path}`);
  const part: Json = { type: "image", mime_type: mime, data: (await readFile(resolve(path))).toString("base64") };
  if (referenceType) part.annotations = [{ type: "image_metadata", reference_type: referenceType }];
  return part;
}

export function videoPart(uri: string): Json {
  return { type: "video", uri, mime_type: "video/mp4" };
}

// 입력 파트가 텍스트 하나뿐이면 문자열로 보낸다(문서의 기본 형태).
function input(prompt: string | undefined, parts: Json[]): string | Json[] | undefined {
  if (parts.length === 0) return prompt;
  return prompt ? [{ type: "text", text: prompt }, ...parts] : parts;
}

function generationConfig(thinking?: string, task?: string): Json | undefined {
  const config: Json = {};
  if (thinking) config.thinking_level = thinking;
  if (task) config.image_config = { task };
  return Object.keys(config).length ? config : undefined;
}

export interface GenerateArgs {
  prompt: string;
  images?: Json[];
  video?: string;
  aspect_ratio?: string;
  image_size?: string;
  format?: "png" | "jpeg";
  background?: "auto" | "transparent" | "opaque";
  thinking_level?: string;
  google_search?: "off" | "web" | "web_and_image";
  previous_interaction_id?: string;
}

export function generateRequest(a: GenerateArgs): Json {
  if (a.background === "transparent" && a.format === "jpeg") throw new Error("투명 배경은 PNG에서만 된다. format을 png로 두거나 비워라.");
  const parts = [...(a.images ?? []), ...(a.video ? [videoPart(a.video)] : [])];
  // 투명 배경은 PNG 필수, 나머지는 API 기본값(JPEG)을 따른다.
  const format = a.format ?? (a.background === "transparent" ? "png" : undefined);
  const tools =
    a.google_search === "web" ? [{ type: "google_search" }]
    : a.google_search === "web_and_image" ? [{ type: "google_search", search_types: ["web_search", "image_search"] }]
    : undefined;
  return clean({
    model: MODEL,
    input: input(a.prompt, parts),
    previous_interaction_id: a.previous_interaction_id,
    response_format: [
      { type: "text" },
      clean({ type: "image", mime_type: format && `image/${format}`, aspect_ratio: a.aspect_ratio, image_size: a.image_size, background: a.background }),
    ],
    generation_config: generationConfig(a.thinking_level),
    tools,
  });
}

export interface MaskEditArgs {
  prompt: string;
  base: Json;
  mask: Json;
  aspect_ratio?: string;
  image_size?: string;
  format?: "png" | "jpeg";
  thinking_level?: string;
}

export function maskEditRequest(a: MaskEditArgs): Json {
  return clean({
    model: MODEL,
    input: input(a.prompt, [a.base, a.mask]),
    response_modalities: ["text", "image"],
    response_format: clean({ type: "image", mime_type: a.format && `image/${a.format}`, aspect_ratio: a.aspect_ratio, image_size: a.image_size }),
    generation_config: generationConfig(a.thinking_level ?? "medium"),
  });
}

export interface UpscaleArgs {
  images?: Json[];
  previous_interaction_id?: string;
  image_size?: "2K" | "4K" | "8K";
}

export function upscaleRequest(a: UpscaleArgs): Json {
  if (!a.images?.length && !a.previous_interaction_id) throw new Error("images나 previous_interaction_id 중 하나는 필요하다.");
  // 업스케일은 텍스트 파트와 aspect_ratio를 넣으면 400이 난다.
  return clean({
    model: MODEL,
    input: a.images?.length ? a.images : undefined,
    previous_interaction_id: a.previous_interaction_id,
    response_format: clean({ type: "image", mime_type: "image/png", image_size: a.image_size }),
    generation_config: generationConfig(undefined, "upscale"),
  });
}

export interface SvgArgs {
  prompt: string;
  images?: Json[];
  aspect_ratio?: string;
  image_size?: string;
  thinking_level?: string;
}

export function svgRequest(a: SvgArgs): Json {
  return clean({
    model: MODEL,
    input: input(a.prompt, a.images ?? []),
    response_modalities: ["text", "image"],
    response_format: clean({ type: "image", aspect_ratio: a.aspect_ratio, image_size: a.image_size }),
    generation_config: generationConfig(a.thinking_level ?? "medium", "svg_layering"),
  });
}

function clean<T extends Json>(o: T): T {
  return Object.fromEntries(Object.entries(o).filter(([, v]) => v !== undefined)) as T;
}

export interface SavedFile {
  path: string;
  mime: string;
  data: string;
}

export interface Collected {
  id?: string;
  files: SavedFile[];
  uris: string[];
  texts: string[];
  searchSuggestions: string[]; // 저장한 HTML 파일 경로
}

// 응답의 model_output 단계에서 이미지·SVG를 파일로 저장하고 텍스트를 모은다. 생각(thought) 단계의 중간 이미지는 버린다.
export async function collectOutputs(interaction: Json, outDir: string): Promise<Collected> {
  const out: Collected = { id: interaction.id as string | undefined, files: [], uris: [], texts: [], searchSuggestions: [] };
  const stamp = new Date().toISOString().replace(/[:.]/g, "-");
  for (const step of (interaction.steps as Json[] | undefined) ?? []) {
    if (step.type === "google_search_result") {
      // 검색 제안 HTML은 CSS 포함 수 KB라서 대화에 싣지 않고 파일로 둔다.
      for (const r of (step.result as Json[] | undefined) ?? []) {
        if (!r.search_suggestions) continue;
        await mkdir(outDir, { recursive: true });
        const path = join(outDir, `nano-banana-${stamp}-search-${out.searchSuggestions.length + 1}.html`);
        await writeFile(path, r.search_suggestions as string);
        out.searchSuggestions.push(path);
      }
    }
    if (step.type !== "model_output") continue;
    if (step.error) throw new Error(`모델 오류: ${JSON.stringify(step.error)}`);
    for (const block of (step.content as Json[] | undefined) ?? []) {
      if (block.type === "text" && block.text) out.texts.push(block.text as string);
      if (block.type !== "image") continue;
      if (block.uri && !block.data) { out.uris.push(block.uri as string); continue; }
      const mime = (block.mime_type as string | undefined) ?? "image/png";
      const ext = OUTPUT_EXT[mime] ?? (mime.includes("svg") ? "svg" : "bin");
      await mkdir(outDir, { recursive: true });
      const path = join(outDir, `nano-banana-${stamp}-${out.files.length + 1}.${ext}`);
      await writeFile(path, Buffer.from(block.data as string, "base64"));
      out.files.push({ path, mime, data: block.data as string });
    }
  }
  return out;
}
