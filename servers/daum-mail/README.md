# daum-mail

다음(Daum) 메일을 MCP 도구로 쓰게 해 주는 서버. IMAP으로 읽고 SMTP로 보낸다. 내 컴퓨터에서 stdio로 실행하거나, OAuth 로그인을 붙여 원격 서버로 배포할 수 있다.

## 도구

기존 5개 도구와 호환되며, 로컬/원격에서 동일한 22개 도구를 제공한다.

| 도구 | 하는 일 |
| --- | --- |
| `list_mailboxes`, `list_mailbox_details`, `mailbox_status` | 메일함 목록, 전체/안 읽은 메일 수, UIDVALIDITY |
| `search_emails` | 기존 제목·보낸 사람·날짜 검색 (최근 결과 1~100개) |
| `search_emails_page` | 제목, 발신자, 수신자, 본문, 첨부 유무, 날짜 범위, 안 읽음/별표 기준 검색, 페이지 이동 |
| `read_email`, `list_attachments`, `read_attachment` | 본문 및 첨부 목록/첨부 Base64 조회 (기본 512KB, 최대 2MB) |
| `create_mailbox`, `rename_mailbox` | 메일함 생성/이름 변경 |
| `copy_emails`, `move_emails` | 명시한 UID 최대 500개를 다른 메일함에 복사/이동 |
| `set_email_flags` | 읽음/안 읽음, 별표 추가/해제 |
| `archive_emails`, `trash_emails` | 보관함/휴지통으로 이동 (영구 삭제 없음) |
| `save_draft`, `list_drafts`, `update_draft` | 초안 저장, 페이지 조회, 텍스트 초안 수정 |
| `save_reply_draft`, `save_forward_draft` | 답장·전달 초안 저장 (전달은 원문을 .eml 첨부로 보존) |
| `send_email`, `send_draft` | 사용자 승인 후 발송 |

### 대량 분류 사용 순서

1. `list_mailboxes`와 `mailbox_status`로 원본/대상 메일함을 확인한다.
2. 필요한 경우 `create_mailbox`로 대상 메일함을 만든다.
3. `search_emails_page`로 원본 메일함을 검색한다. `next_before_uid`가 있으면 같은 검색 조건과 `uidvalidity`, `before_uid=next_before_uid`로 이어서 조회한다. 본문/첨부 검색은 페이지당 최대 25개를 조회하고 20MB 초과/크기 불명은 `body_skipped_uids`에 보고한다. 결과가 비어도 다음 페이지가 있을 수 있다.
4. 검색 결과의 해당 UID와 `uidvalidity`를 사용해 `move_emails` 또는 `copy_emails`를 호출한다. 메일의 UID는 메일함 별로 다르므로 이동 후 필요한 경우 대상 메일함을 다시 조회한다.
5. 원본/대상 상태와 검색 결과를 다시 확인한다. 쓰기 실패 후 무작정 재시도하면 복사 중복 등이 생길 수 있으므로 실제 상태를 먼저 확인한다.

다음 메일은 Gmail의 복수 라벨과 달리 IMAP 폴더 방식이다. 원본을 유지하려면 복사를 사용한다.
이동은 IMAP 서버에서 MOVE를 지원할 때만 직접 실행하고, UIDPLUS를 지원하면 COPY 후 지정 UID만 제거한다. 둘 다 지원하지 않으면 원본을 변경하지 않고 오류로 종료한다. 전체 EXPUNGE는 호출하지 않는다. 보관함/휴지통 이름은 계정별 차이가 있을 수 있으니 목록에서 확인한다.

쓰기 작업은 지정 메일함/UID/UIDVALIDITY에 한정된다. 모든 조회는 읽음 표시를 바꾸지 않는다. 첨부/HTML 초안의 편집은 기존 내용을 잃지 않도록 제한한다. 실제 다음 메일의 MOVE/UIDPLUS 지원 여부는 계정별 실서버에서 확인해야 한다.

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
uv run --with-requirements requirements.txt python -m unittest -v
```
