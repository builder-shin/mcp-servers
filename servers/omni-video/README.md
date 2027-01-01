# omni-video

구글 Gemini Omni Flash(`gemini-omni-1.2-flash`)로 소리가 있는 영상을 만드는 MCP 서버. Interactions API(`v1beta`)를 호출한다.

호출할 때마다 유료 API 요금이 나간다. 기본값(720p, 10초)은 한 번에 약 $0.70다(2027년 1월 기준, [가격표](https://aistudio.google.com/docs/pricing)에서 확인).

| 해상도 | 초당 요금(약) |
| --- | --- |
| 360p | $0.023 |
| 720p (기본) | $0.07 |
| 1080p (업스케일) | $0.104 |
| 4k (업스케일) | $0.209 |

## 도구

| 도구 | 하는 일 | 길이 |
| --- | --- | --- |
| `generate_video` | 텍스트로 생성, 첫·마지막 프레임 지정, 참조 이미지 최대 6장 | 3~15초 (마지막 프레임을 지정하면 10초까지) |
| `edit_video` | 이전 결과나 내 영상(15초 이하)의 내용 고치기 | 원본 기준 |
| `extend_video` | 이전 결과나 내 영상의 끝에 이어 붙이기 | 한 번에 3~10초, 전체 30초까지 |

결과는 mp4 파일로 저장하고 경로와 `interaction_id`를 돌려준다. 이 값을 `previous_interaction_id`로 넘기면 결과를 고치거나 늘릴 수 있다. 구글이 기록을 보관하는 동안(유료 등급 최대 55일)만 된다.

요금이 두 번 나가지 않도록 생성 요청은 실패해도 자동으로 다시 보내지 않는다. 만들어진 영상을 저장하지 못하면 오류에 `interaction_id`와 영상 주소를 남긴다.

## 설치

Node.js 22.18 이상이 필요하다. 아직 npm에 배포하지 않아서 저장소에서 실행한다.

```bash
cd servers/omni-video && npm install
```

### API 키

결제가 연결된 키를 [Google AI Studio](https://aistudio.google.com/apikey)에서 발급해 `~/.config/omni-video-mcp/.env`에 넣는다.

```bash
mkdir -p ~/.config/omni-video-mcp && echo 'GEMINI_API_KEY=여기에_키' > ~/.config/omni-video-mcp/.env
```

설정의 `env`에 `GEMINI_API_KEY`를 넣으면 그 값이 먼저 쓰인다.

### Claude Code

```bash
claude mcp add omni-video --scope user -- node "<저장소 절대 경로>/servers/omni-video/src/index.ts"
```

## 환경변수

| 이름 | 필수 | 설명 |
| --- | --- | --- |
| `GEMINI_API_KEY` | 예 | 유료 Gemini API 키. 없으면 `~/.config/omni-video-mcp/.env`에서 읽는다 |
| `OMNI_VIDEO_OUTPUT_DIR` | 아니요 | 결과 저장 폴더. 기본값은 작업 폴더의 `omni-video-output`이고, 작업 폴더가 `/`면 홈 폴더 아래에 만든다 |

## 개발

개발용 키는 `servers/omni-video/.env`에 둬도 된다.

```bash
npm test
```

```bash
npm run typecheck
```
