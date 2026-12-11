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

Node.js 22 이상이 필요하다. npm에서 받아 `npx`로 실행하므로 따로 설치하지 않아도 된다.

### API 키

결제가 연결된 키를 [Google AI Studio](https://aistudio.google.com/apikey)에서 발급해 `~/.config/nano-banana-mcp/.env`에 넣는다.

```bash
mkdir -p ~/.config/nano-banana-mcp && echo 'GEMINI_API_KEY=여기에_키' > ~/.config/nano-banana-mcp/.env
```

이 파일을 쓰면 MCP 설정에 키를 적지 않아도 된다. 설정의 `env`에 `GEMINI_API_KEY`를 넣으면 그 값이 먼저 쓰인다.

### Claude Code

```bash
claude mcp add nano-banana --scope user -- npx -y @builder-shin/nano-banana-mcp
```

### Claude 데스크톱 앱 등 다른 클라이언트

설정 파일(macOS의 Claude 앱은 `~/Library/Application Support/Claude/claude_desktop_config.json`)에 넣는다.

```json
{
  "mcpServers": {
    "nano-banana": {
      "command": "npx",
      "args": ["-y", "@builder-shin/nano-banana-mcp"]
    }
  }
}
```

앱이 `npx`를 못 찾으면 `command`에 `which npx`로 확인한 절대 경로를 넣고, `"env": { "PATH": "<node가 있는 폴더>:/usr/bin:/bin" }`를 더한다.

## 환경변수

| 이름 | 필수 | 설명 |
| --- | --- | --- |
| `GEMINI_API_KEY` | 예 | 유료 Gemini API 키. 없으면 `~/.config/nano-banana-mcp/.env`에서 읽는다 |
| `NANO_BANANA_OUTPUT_DIR` | 아니요 | 결과 저장 폴더. 기본값은 작업 폴더의 `nano-banana-output`이고, 작업 폴더가 `/`면 홈 폴더 아래에 만든다 |

## 개발

저장소에서는 빌드 없이 TypeScript를 바로 실행한다(Node 22.18 이상). 개발용 키는 `servers/nano-banana/.env`에 둬도 된다.

```bash
npm install && npm start
```

```bash
npm test
```

```bash
npm run typecheck
```

배포는 `npm publish`로 한다. `prepublishOnly`가 타입 검사, 테스트, 빌드(`dist/`)를 차례로 돌린다.
