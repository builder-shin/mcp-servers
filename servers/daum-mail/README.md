# daum-mail

다음(Daum) 메일을 MCP 도구로 쓰게 해 주는 서버. IMAP으로 읽고 SMTP로 보낸다. 내 컴퓨터에서 stdio로 실행하거나, OAuth 로그인을 붙여 원격 서버로 배포할 수 있다.

## 도구

| 도구 | 하는 일 |
| --- | --- |
| `list_mailboxes` | 메일함 이름 목록 |
| `search_emails` | 제목·보낸 사람·날짜로 메일 찾기 |
| `read_email` | 메일 본문 읽기 (첨부는 이름만) |
| `save_draft` | 보내지 않고 임시보관함에 저장 |
| `send_email` | 텍스트 메일 보내기 |

다음 메일 설정에서 IMAP/SMTP 사용을 켜고 앱 비밀번호를 발급해야 한다.

## 로컬 실행 (stdio)

[uv](https://docs.astral.sh/uv/)가 필요하다. macOS에서는 메일 주소와 앱 비밀번호를 키체인에 넣는다.

```bash
security add-generic-password -s daum-mail-mcp -a <메일 주소> -w
```

```bash
claude mcp add daum-mail --scope user -- uv run -q --script <저장소 경로>/servers/daum-mail/server.py
```

```bash
codex mcp add daum-mail -- uv run -q --script <저장소 경로>/servers/daum-mail/server.py
```

`DAUM_USER`와 `DAUM_PASSWORD`를 환경변수로 주면 키체인 대신 그 값을 쓴다.

## 원격 실행 (HTTP + OAuth)

`remote.py`는 `/mcp`에서 같은 도구를 제공한다. 한 사람이 쓰는 서버이고, 연결할 때 브라우저에서 `LOGIN_PASSWORD`를 입력해야 한다. 돌아갈 주소가 `chatgpt.com`과 `platform.openai.com`인 클라이언트만 등록할 수 있다.

Railway에 배포하는 방법:

1. 이 저장소를 연결하고 Root Directory를 `/servers/daum-mail`로 정한다. `Dockerfile`로 빌드된다.
2. 볼륨을 `/data`에 붙인다. 로그인 정보가 재배포 뒤에도 남는다.
3. Settings > Networking에서 공개 도메인을 만든다. 이 주소를 `PUBLIC_URL`로 쓴다.
4. 아래 환경변수를 넣는다. 메일을 보내려면 SMTP가 열린 Pro 이상 요금제가 필요하다.
5. ChatGPT의 플러그인 > 추가 > 사용자 지정 MCP 서버 추가에 `<PUBLIC_URL>/mcp`를 넣고 인증을 OAuth로 고른다.

로그인 시도 횟수를 메모리에서 세므로 인스턴스는 하나만 띄운다. `LOGIN_PASSWORD`를 바꾸면 기존 연결이 모두 끊긴다.

## 환경변수

| 이름 | 필수 | 설명 |
| --- | --- | --- |
| `DAUM_USER` | 원격 | 다음 메일 주소 |
| `DAUM_PASSWORD` | 원격 | 앱 비밀번호 |
| `PUBLIC_URL` | 원격 | 서버의 https 주소. 경로 없이 쓴다 |
| `LOGIN_PASSWORD` | 원격 | 연결을 허용할 때 입력할 비밀번호. 8자 이상 |
| `PORT` | 원격 | 서버 포트 |
| `DATA_DIR` | 아니요 | 로그인 정보 저장 폴더. 기본값 `/data` |
| `DAUM_IMAP_HOST`, `DAUM_IMAP_PORT` | 아니요 | 기본값 `imap.daum.net`, `993` |
| `DAUM_SMTP_HOST`, `DAUM_SMTP_PORT` | 아니요 | 기본값 `smtp.daum.net`, `465` |

## 테스트

```bash
uv run --with-requirements requirements.txt python selftest.py
```

```bash
uv run --with-requirements requirements.txt python -m unittest test_remote
```
