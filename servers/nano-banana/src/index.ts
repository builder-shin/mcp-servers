#!/usr/bin/env node
// 나노 바나나 3(gemini-nano-banana-3)의 기능을 MCP 도구로 노출하는 stdio 서버.
import { homedir } from "node:os";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { GoogleGenAI } from "@google/genai";
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { z } from "zod";
import {
  ASPECT_RATIOS, IMAGE_SIZES, THINKING_LEVELS, MODEL,
  collectOutputs, generateRequest, imagePart, maskEditRequest, svgRequest, upscaleRequest,
} from "./nano.ts";

// 키는 MCP 설정의 env, 서버 폴더의 .env(개발용), ~/.config/nano-banana-mcp/.env(npx 설치용) 순으로 찾는다.
// 이미 있는 환경변수는 덮어쓰지 않으므로 앞쪽이 이긴다.
const ENV_FILE = join(homedir(), ".config", "nano-banana-mcp", ".env");
for (const file of [fileURLToPath(new URL("../.env", import.meta.url)), ENV_FILE]) {
  try {
    process.loadEnvFile(file);
  } catch {
    // 파일이 없으면 넘어간다.
  }
}

// 이보다 큰 결과는 대화에 이미지로 싣지 않고 파일 경로만 돌려준다.
const INLINE_LIMIT = 1_500_000;

// Claude Desktop처럼 작업 폴더가 /인 클라이언트에서는 홈 폴더에 저장한다.
function defaultDir(): string {
  return join(process.cwd() === "/" ? homedir() : process.cwd(), "nano-banana-output");
}

let client: GoogleGenAI | undefined;
function ai(): GoogleGenAI {
  const apiKey = process.env.GEMINI_API_KEY;
  if (!apiKey) throw new Error(`GEMINI_API_KEY가 없다. ${ENV_FILE}에 GEMINI_API_KEY=키 한 줄을 넣거나 MCP 설정의 env에 유료 API 키를 넣어라.`);
  // 투명 배경·레이어·업스케일·SVG·8K는 v1beta 전용이고, 큰 작업은 수 분 걸린다.
  return (client ??= new GoogleGenAI({ apiKey, httpOptions: { apiVersion: "v1beta", timeout: 300_000 } }));
}

const outputDir = z.string().optional().describe("결과 저장 폴더. 기본값: 환경변수 NANO_BANANA_OUTPUT_DIR, 없으면 작업 폴더(작업 폴더가 /면 홈)의 nano-banana-output");
const aspectRatio = z.enum(ASPECT_RATIOS).optional().describe("가로세로 비율. 생략하면 입력 이미지에 맞추고, 입력이 없으면 1:1");
const imageSize = z.enum(IMAGE_SIZES).optional().describe("해상도. 기본 1K. 8K는 비싸다");
const format = z.enum(["png", "jpeg"]).optional().describe("출력 형식. 생략하면 JPEG(투명 배경이면 PNG)");
const thinking = z.enum(THINKING_LEVELS).optional().describe("생각 깊이. 기본 medium. 복잡한 레이아웃·레이어 분리·분할 맵은 high");
const imagePaths = (max: number) => z.array(z.string()).min(1).max(max);

async function run(request: Record<string, unknown>, dir: string | undefined) {
  const interaction = await ai().interactions.create(request as never);
  const out = await collectOutputs(interaction as unknown as Record<string, unknown>, resolve(dir ?? process.env.NANO_BANANA_OUTPUT_DIR ?? defaultDir()));
  const lines = [
    `interaction_id: ${out.id ?? "(없음)"}  ← 이어서 고치려면 previous_interaction_id로 넘긴다`,
    ...out.files.map((f) => `저장: ${f.path} (${f.mime})`),
    ...out.uris.map((u) => `URI: ${u}`),
    ...(out.texts.length ? ["", "모델 응답:", ...out.texts] : []),
    ...(out.searchSuggestions.length ? ["", "구글 검색 제안 HTML (구글 정책상 사용자에게 보여줘야 함):", ...out.searchSuggestions.map((p) => `저장: ${p}`)] : []),
  ];
  if (!out.files.length && !out.uris.length) lines.push("", "이미지가 나오지 않았다. 프롬프트가 안전 정책에 걸렸거나 모델이 텍스트만 돌려줬을 수 있다.");
  const previews = out.files
    .filter((f) => /^image\/(png|jpeg|webp)$/.test(f.mime) && f.data.length <= INLINE_LIMIT)
    .map((f) => ({ type: "image" as const, data: f.data, mimeType: f.mime }));
  return { content: [{ type: "text" as const, text: lines.join("\n") }, ...previews] };
}

// 도구 오류를 예외 대신 결과로 돌려줘야 AI가 읽고 고칠 수 있다.
function safe<A>(fn: (a: A) => Promise<{ content: unknown[] }>) {
  return async (a: A) => {
    try {
      return (await fn(a)) as never;
    } catch (e) {
      return { isError: true, content: [{ type: "text" as const, text: e instanceof Error ? e.message : String(e) }] } as never;
    }
  };
}

const server = new McpServer({ name: "nano-banana", version: "0.1.0" });
const paid = { readOnlyHint: false, destructiveHint: false, openWorldHint: true };

server.registerTool(
  "generate_image",
  {
    title: "이미지 생성·편집 (나노 바나나 3)",
    description: [
      `${MODEL}로 이미지를 만들거나 고친다. 호출마다 비용이 든다. 결과는 파일로 저장하고 경로를 돌려준다.`,
      "- 텍스트로 생성: prompt만 준다.",
      "- 편집: images에 원본을 넣고 prompt에 바꿀 내용을 쓴다.",
      "- 합성: images에 참조 이미지를 최대 14장(사물 10장, 인물 4장) 넣는다.",
      "- 이어서 고치기: 이전 결과의 interaction_id를 previous_interaction_id로 넘긴다.",
      "- 투명 배경 / 물체 잘라내기: background=transparent (PNG로 나온다). 프롬프트에 체커보드나 흰 배경을 쓰지 않는다.",
      "- 레이어 분리: 원본을 images에 넣고 prompt에 레이어 이름을 나열한다. format=png, thinking_level=high, background는 비운다. 3~6장의 PNG가 나온다(0번은 배경).",
      "- 분할 마스크·깊이 맵·표면 법선 맵: prompt로 요청한다. format=png, thinking_level=high.",
      "- 최신 정보·실제 대상 반영: google_search를 켠다.",
      "- 동영상에서 이미지 만들기: video에 YouTube URL이나 Files API URI를 넣는다.",
    ].join("\n"),
    inputSchema: {
      prompt: z.string().min(1).describe("만들거나 바꿀 내용"),
      images: imagePaths(14).optional().describe("입력 이미지 파일 경로(편집 원본이나 참조). png, jpg, webp, heic, heif"),
      video: z.string().optional().describe("입력 동영상 URI (YouTube URL 또는 Files API URI, mp4)"),
      aspect_ratio: aspectRatio,
      image_size: imageSize,
      format,
      background: z.enum(["auto", "transparent", "opaque"]).optional().describe("배경. transparent면 RGBA PNG"),
      thinking_level: thinking,
      google_search: z.enum(["off", "web", "web_and_image"]).optional().describe("구글 검색 근거 사용. 기본 off"),
      previous_interaction_id: z.string().optional().describe("이전 결과를 이어서 고칠 때 그 interaction_id"),
      output_dir: outputDir,
    },
    annotations: paid,
  },
  safe(async (a) => {
    const images = await Promise.all((a.images ?? []).map((p) => imagePart(p)));
    return run(generateRequest({ ...a, images }), a.output_dir);
  }),
);

server.registerTool(
  "edit_with_mask",
  {
    title: "마스크 영역만 편집 (나노 바나나 3)",
    description: `${MODEL}로 마스크의 흰 부분만 고친다. 마스크는 원본과 크기가 같은 PNG이고, 흰색(밝기 127 초과)이 편집할 곳이다. 원본은 최소 512x512. 비용이 든다.`,
    inputSchema: {
      prompt: z.string().min(1).describe("마스크 영역을 어떻게 바꿀지"),
      image: z.string().describe("원본 이미지 경로"),
      mask: z.string().describe("마스크 PNG 경로"),
      aspect_ratio: aspectRatio,
      image_size: imageSize,
      format,
      thinking_level: thinking,
      output_dir: outputDir,
    },
    annotations: paid,
  },
  safe(async (a) => {
    const [base, mask] = await Promise.all([imagePart(a.image, "base_image"), imagePart(a.mask, "mask")]);
    return run(maskEditRequest({ ...a, base, mask }), a.output_dir);
  }),
);

server.registerTool(
  "upscale_image",
  {
    title: "업스케일 (나노 바나나 3)",
    description: `${MODEL}로 이미지를 2K·4K·8K로 키운다. 한 번에 최대 14장, 입력 순서대로 한 장씩 나온다. 8K는 2K급 이상 입력만 된다. 각 변 16~16384px, 비율 1:8~8:1. 프롬프트는 받지 않는다. 비용이 든다.`,
    inputSchema: {
      images: imagePaths(14).optional().describe("키울 이미지 경로. 비우면 previous_interaction_id의 결과를 키운다"),
      previous_interaction_id: z.string().optional().describe("이전 결과를 키울 때 그 interaction_id"),
      image_size: z.enum(["2K", "4K", "8K"]).optional().describe("목표 해상도. 기본 2K"),
      output_dir: outputDir,
    },
    annotations: paid,
  },
  safe(async (a) => {
    const images = await Promise.all((a.images ?? []).map((p) => imagePart(p)));
    return run(upscaleRequest({ ...a, images }), a.output_dir);
  }),
);

server.registerTool(
  "generate_svg",
  {
    title: "편집 가능한 레이어 SVG 생성 (나노 바나나 3)",
    description: `${MODEL}로 글자를 고칠 수 있는 레이어 SVG(<text>, <g> 그룹)와 미리보기 PNG를 만든다. 로고·포스터·인포그래픽에 맞다. 한 번에 끝나는 작업이라 이어서 고치기는 안 된다. 수 분 걸릴 수 있고 비용이 든다.`,
    inputSchema: {
      prompt: z.string().min(1).describe("만들 디자인"),
      images: imagePaths(14).optional().describe("참조 이미지 경로"),
      aspect_ratio: aspectRatio,
      image_size: imageSize,
      thinking_level: thinking,
      output_dir: outputDir,
    },
    annotations: paid,
  },
  safe(async (a) => {
    const images = await Promise.all((a.images ?? []).map((p) => imagePart(p)));
    return run(svgRequest({ ...a, images }), a.output_dir);
  }),
);

await server.connect(new StdioServerTransport());
