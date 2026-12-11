# nano-banana

구글 나노 바나나 3(`gemini-nano-banana-3`)를 MCP 도구로 쓰게 해 주는 서버. Interactions API(`v1beta`)를 호출한다.

호출할 때마다 유료 API 요금이 나간다. 1K 한 장에 약 $0.034, 8K 한 장에 약 $0.34다(2026년 12월 기준, [가격표](https://ai.google.dev/gemini-api/docs/pricing)에서 확인).

## 도구

| 도구 | 하는 일 |
| --- | --- |
| `generate_image` | 텍스트로 생성, 편집, 참조 이미지 최대 14장 합성, 이어서 고치기, 투명 배경과 물체 잘라내기, 레이어 분리, 분할·깊이·법선 맵, 구글 검색 근거, 동영상에서 이미지 만들기 |
| `edit_with_mask` | 마스크 PNG의 흰 영역만 편집 |
| `upscale_image` | 2K·4K·8K로 업스케일 (한 번에 최대 14장) |
| `generate_svg` | 글자를 고칠 수 있는 레이어 SVG와 미리보기 PNG 생성 |

결과는 파일로 저장하고 경로와 `interaction_id`를 돌려준다. 다음 호출에 `previous_interaction_id`로 이 값을 넘기면 결과를 이어서 고칠 수 있다. 1.5MB 이하의 PNG·JPEG·WebP는 대화에도 이미지로 보여 준다.

## 설치

Node.js 22.18 이상이 필요하다. TypeScript를 빌드 없이 바로 실행한다.

```bash
cd servers/nano-banana && npm install
```

```bash
cp .env.example .env
```

`.env`의 `GEMINI_API_KEY`에 결제가 연결된 키를 넣는다. 키는 [Google AI Studio](https://aistudio.google.com/apikey)에서 발급한다.

## MCP 클라이언트에 등록

Claude Code:

```bash
claude mcp add nano-banana --scope user -- node "/절대/경로/servers/nano-banana/src/index.ts"
```

다른 클라이언트(Claude Desktop 등) 설정 파일:

```json
{
  "mcpServers": {
    "nano-banana": {
      "command": "node",
      "args": ["/절대/경로/servers/nano-banana/src/index.ts"],
      "env": { "GEMINI_API_KEY": "..." }
    }
  }
}
```

`.env`를 만들었다면 `env` 항목은 빼도 된다.

## 환경변수

| 이름 | 필수 | 설명 |
| --- | --- | --- |
| `GEMINI_API_KEY` | 예 | 유료 Gemini API 키 |
| `NANO_BANANA_OUTPUT_DIR` | 아니요 | 결과 저장 폴더. 기본값은 작업 폴더의 `nano-banana-output`이고, 작업 폴더가 `/`면 홈 폴더 아래에 만든다 |

## 개발

```bash
npm test
```

```bash
npm run typecheck
```
