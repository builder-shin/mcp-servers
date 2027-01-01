#!/usr/bin/env node
// Gemini Omni Flash(gemini-omni-1.2-flash)의 영상 생성·편집·연장을 MCP 도구로 노출하는 stdio 서버.
import { homedir } from "node:os";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { GoogleGenAI } from "@google/genai";
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { z } from "zod";
import {
  ASPECT_RATIOS, MODEL, RESOLUTIONS,
  checkGenerate, checkSource, create, editRequest, extendRequest, generateRequest, imagePart, saveVideos, uploadVideo,
} from "./omni.ts";

// 키는 MCP 설정의 env, 서버 폴더의 .env(개발용), ~/.config/omni-video-mcp/.env 순으로 찾는다.
// 이미 있는 환경변수는 덮어쓰지 않으므로 앞쪽이 이긴다.
const ENV_FILE = join(homedir(), ".config", "omni-video-mcp", ".env");
for (const file of [fileURLToPath(new URL("../.env", import.meta.url)), ENV_FILE]) {
  try {
    process.loadEnvFile(file);
  } catch {
    // 파일이 없으면 넘어간다.
  }
}

// Claude Desktop처럼 작업 폴더가 /인 클라이언트에서는 홈 폴더에 저장한다.
function defaultDir(): string {
  return join(process.cwd() === "/" ? homedir() : process.cwd(), "omni-video-output");
}

function apiKey(): string {
  const key = process.env.GEMINI_API_KEY;
  if (!key) throw new Error(`GEMINI_API_KEY가 없다. ${ENV_FILE}에 GEMINI_API_KEY=키 한 줄을 넣거나 MCP 설정의 env에 유료 API 키를 넣어라.`);
  return key;
}

let client: GoogleGenAI | undefined;
function ai(): GoogleGenAI {
  return (client ??= new GoogleGenAI({ apiKey: apiKey(), httpOptions: { apiVersion: "v1beta" } }));
}

const outputDir = z.string().optional().describe("결과 저장 폴더. 기본값: 환경변수 OMNI_VIDEO_OUTPUT_DIR, 없으면 작업 폴더(작업 폴더가 /면 홈)의 omni-video-output");
const resolution = z.enum(RESOLUTIONS).optional().describe("해상도. 기본 720p. 1080p와 4k는 업스케일이고 더 비싸다");
const source = {
  video: z.string().optional().describe("내 영상 파일 경로(mp4, mov, webm, mpeg, avi). previous_interaction_id와 둘 중 하나만 넣는다"),
  previous_interaction_id: z.string().optional().describe("이 서버가 만든 영상을 이어서 다룰 때 그 interaction_id"),
};

async function run(request: Record<string, unknown>, dir: string | undefined) {
  const interaction = await create(ai(), request);
  const out = await saveVideos(interaction, resolve(dir ?? process.env.OMNI_VIDEO_OUTPUT_DIR ?? defaultDir()), apiKey(), ai().files);
  const lines = [
    `interaction_id: ${out.id ?? "(없음)"}  ← 고치거나 늘리려면 previous_interaction_id로 넘긴다`,
    ...out.paths.map((p) => `저장: ${p}`),
    ...(out.texts.length ? ["", "모델 응답:", ...out.texts] : []),
  ];
  return { content: [{ type: "text" as const, text: lines.join("\n") }] };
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

const server = new McpServer({ name: "omni-video", version: "0.1.0" });
const paid = { readOnlyHint: false, destructiveHint: false, openWorldHint: true };
const COST = "요금은 초당 약 $0.023(360p), $0.07(720p), $0.104(1080p), $0.209(4k)다. 수 분 걸릴 수 있다.";

server.registerTool(
  "generate_video",
  {
    title: "영상 생성 (Gemini Omni Flash)",
    description: [
      `${MODEL}로 소리가 있는 영상을 만든다. 결과는 mp4로 저장하고 경로를 돌려준다. ${COST}`,
      "- 텍스트로 생성: prompt만 준다. 대사, 효과음, 카메라 움직임, 빼고 싶은 것도 prompt에 쓴다.",
      "- 이미지를 움직이기: first_frame에 시작 장면을 넣는다. last_frame까지 넣으면 두 장면 사이를 잇는다(10초까지).",
      "- 인물·사물 유지: reference_images에 참조 이미지를 최대 6장 넣는다(인물은 2명까지, 한 명당 3장까지). first_frame과 함께 쓸 수 없다.",
    ].join("\n"),
    inputSchema: {
      prompt: z.string().min(1).describe("만들 영상의 내용"),
      first_frame: z.string().optional().describe("첫 장면 이미지 경로. png, jpg, webp, heic, heif"),
      last_frame: z.string().optional().describe("마지막 장면 이미지 경로. first_frame과 함께 쓴다"),
      reference_images: z.array(z.string()).min(1).max(6).optional().describe("참조 이미지 경로"),
      duration: z.number().int().min(3).max(15).optional().describe("길이(초). 3~15, 기본 10"),
      resolution,
      aspect_ratio: z.enum(ASPECT_RATIOS).optional().describe("가로세로 비율. 기본 16:9"),
      output_dir: outputDir,
    },
    annotations: paid,
  },
  safe(async (a) => {
    checkGenerate(a);
    const [first_frame, last_frame, reference_images] = await Promise.all([
      a.first_frame ? imagePart(a.first_frame) : undefined,
      a.last_frame ? imagePart(a.last_frame) : undefined,
      Promise.all((a.reference_images ?? []).map(imagePart)),
    ]);
    return run(generateRequest({ ...a, first_frame, last_frame, reference_images }), a.output_dir);
  }),
);

server.registerTool(
  "edit_video",
  {
    title: "영상 편집 (Gemini Omni Flash)",
    description: `${MODEL}로 영상의 내용을 고친다(물체 제거, 스타일 변경 등). 이전 결과나 15초 이하의 내 영상을 쓴다. 원본 파일은 그대로 두고 새 mp4를 저장한다. ${COST}`,
    inputSchema: {
      prompt: z.string().min(1).describe("무엇을 어떻게 바꿀지"),
      ...source,
      resolution,
      output_dir: outputDir,
    },
    annotations: paid,
  },
  safe(async (a) => {
    checkSource(a);
    return run(editRequest({ ...a, ...(a.video ? await uploadVideo(ai(), a.video) : {}) }), a.output_dir);
  }),
);

server.registerTool(
  "extend_video",
  {
    title: "영상 연장 (Gemini Omni Flash)",
    description: `${MODEL}로 영상의 끝에 장면을 이어 붙인다. 한 번에 3~10초, 전체 30초까지. 이전 결과나 내 영상을 쓴다. ${COST}`,
    inputSchema: {
      prompt: z.string().min(1).describe("이어질 내용"),
      ...source,
      duration: z.number().int().min(3).max(10).optional().describe("늘릴 길이(초). 3~10, 기본 10"),
      resolution,
      output_dir: outputDir,
    },
    annotations: paid,
  },
  safe(async (a) => {
    checkSource(a);
    return run(extendRequest({ ...a, ...(a.video ? await uploadVideo(ai(), a.video) : {}) }), a.output_dir);
  }),
);

await server.connect(new StdioServerTransport());
