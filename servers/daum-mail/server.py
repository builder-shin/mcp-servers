#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=2,<3"]
# ///
"""다음(Daum) 메일 MCP 서버: IMAP으로 읽고 SMTP로 보낸다.

DAUM_USER와 DAUM_PASSWORD 중 하나라도 없으면 macOS 키체인에서 읽는다.
  security add-generic-password -s daum-mail-mcp -a <메일 주소> -w
"""
import base64
from datetime import date
import email
import email.header
import email.utils
import html
import imaplib
import os
import re
import smtplib
import ssl
import subprocess
from email.message import EmailMessage
from email.policy import SMTP

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

SERVICE = "daum-mail-mcp"
# 스마트워크 등 서버가 다르면 환경 변수로 바꾼다.
IMAP_HOST = os.environ.get("DAUM_IMAP_HOST", "imap.daum.net")
IMAP_PORT = int(os.environ.get("DAUM_IMAP_PORT", "993"))
SMTP_HOST = os.environ.get("DAUM_SMTP_HOST", "smtp.daum.net")
SMTP_PORT = int(os.environ.get("DAUM_SMTP_PORT", "465"))
DRAFTS = "Drafts"
BODY_LIMIT = 20000
SCAN = 500  # 검색어로 거를 때 훑어보는 최근 메일 수


def credentials() -> tuple[str, str]:
    user, password = os.getenv("DAUM_USER"), os.getenv("DAUM_PASSWORD")
    if user and password:
        return user, password
    try:
        meta = subprocess.run(["security", "find-generic-password", "-s", SERVICE],
                              capture_output=True, text=True, check=True).stdout
        pw = subprocess.run(["security", "find-generic-password", "-s", SERVICE, "-w"],
                            capture_output=True, text=True, check=True).stdout.rstrip("\n")
    except subprocess.CalledProcessError:
        raise RuntimeError(f"키체인에 '{SERVICE}' 항목이 없습니다. "
                           f"security add-generic-password -s {SERVICE} -a <메일 주소> -w 로 등록하세요.")
    m = re.search(r'"acct"<blob>="([^"]+)"', meta)
    if not m:
        raise RuntimeError("키체인 항목에 계정(메일 주소)이 없습니다.")
    return m.group(1), pw


# IMAP 폴더 이름은 modified UTF-7(RFC 3501)로 오므로 한글 폴더를 위해 변환한다.
def mutf7_decode(s: str) -> str:
    def dec(m):
        b = m.group(1)
        if not b:
            return "&"
        b = b.replace(",", "/")
        return base64.b64decode(b + "=" * (-len(b) % 4)).decode("utf-16-be")
    return re.sub(r"&([A-Za-z0-9+,]*)-", dec, s)


def mutf7_encode(s: str) -> str:
    out, buf = [], []

    def flush():
        if buf:
            b = base64.b64encode("".join(buf).encode("utf-16-be")).decode().rstrip("=")
            out.append("&" + b.replace("/", ",") + "-")
            buf.clear()
    for ch in s:
        if 0x20 <= ord(ch) <= 0x7E:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            buf.append(ch)
    flush()
    return "".join(out)


def quote(s: str) -> str:
    if any(c in s for c in ("\r", "\n", "\x00")):
        raise ValueError("IMAP 인수에 제어 문자를 넣을 수 없습니다.")
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def connect(mailbox: str | None = None, *, readonly: bool = True) -> imaplib.IMAP4_SSL:
    user, pw = credentials()
    conn = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, ssl_context=ssl.create_default_context(), timeout=30)
    conn.login(user, pw)
    if mailbox is not None:
        typ, data = conn.select(mailbox_arg(mailbox), readonly=readonly)
        if typ != "OK":
            logout_quietly(conn)
            raise RuntimeError(f"메일함을 열 수 없습니다: {mailbox} ({data})")
    return conn


def logout_quietly(conn) -> None:
    try:
        conn.logout()
    except (imaplib.IMAP4.error, OSError):
        pass


def header(value) -> str:
    if value is None:
        return ""
    return str(email.header.make_header(email.header.decode_header(value)))


def text_body(msg: email.message.Message) -> str:
    plain, rich = None, None
    for part in msg.walk():
        if part.is_multipart() or part.get_content_disposition() == "attachment":
            continue
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html"):
            continue
        payload = part.get_payload(decode=True) or b""
        text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        if ctype == "text/plain" and plain is None:
            plain = text
        elif ctype == "text/html" and rich is None:
            rich = text
    if plain is not None:
        return plain
    if rich is not None:
        rich = re.sub(r"(?is)<(script|style).*?</\1>", "", rich)
        rich = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", rich)
        return re.sub(r"\n{3,}", "\n\n", html.unescape(re.sub(r"<[^>]+>", "", rich))).strip()
    return ""


def list_mailboxes() -> list[str]:
    """다음 메일의 메일함(폴더) 이름 목록. 받은편지함은 INBOX."""
    conn = connect()
    try:
        data = checked(conn.list(), "메일함 목록 조회")
        names = []
        for line in data or []:
            raw = line.decode() if isinstance(line, bytes) else str(line)
            m = re.search(r'\) "[^"]*" (.+)$', raw) or re.search(r"\) NIL (.+)$", raw)
            if m:
                names.append(mutf7_decode(m.group(1).strip().strip('"')))
        return names
    finally:
        logout_quietly(conn)


def search_emails(mailbox: str = "INBOX", text: str | None = None, from_addr: str | None = None,
                  since: str | None = None, unseen_only: bool = False, limit: int = 20) -> list[dict]:
    """메일을 찾아 최신순으로 돌려준다(본문 제외, 읽음 표시 안 바꿈).

    text: 제목·보낸 사람에 들어 있는 검색어(한글 가능). 본문은 찾지 않는다.
    from_addr: 보낸 사람 주소 일부. since: 이 날짜 이후(YYYY-MM-DD). limit: 최대 개수(1~100).
    """
    limit = max(1, min(limit, 100))
    needle = (text or "").casefold()
    crit: list[str] = []
    if from_addr:
        crit += ["FROM", quote(from_addr)]
    if since:
        y, mo, da = (int(x) for x in since.split("-"))
        months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
        crit += ["SINCE", f"{da:02d}-{months[mo - 1]}-{y}"]
    if unseen_only:
        crit.append("UNSEEN")
    conn = connect(mailbox)
    try:
        typ, data = conn.uid("SEARCH", *(crit or ["ALL"]))
        if typ != "OK":
            raise RuntimeError(f"검색 실패: {data}")
        # shortcut: 다음 IMAP은 SUBJECT/TEXT 검색을 무시해서 검색어는 최근 SCAN개의 제목·보낸 사람에서만 거른다.
        # 더 오래된 메일까지 찾아야 하면 since나 from_addr로 범위를 먼저 좁힌다.
        uids = (data[0] or b"").split()[-(SCAN if needle else limit):][::-1]
        if not uids:
            return []
        typ, rows = conn.uid("FETCH", b",".join(uids).decode(),
                             "(FLAGS BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE)])")
        if typ != "OK":
            raise RuntimeError("메일 헤더 조회 실패")
        result = {}
        for i, row in enumerate(rows):
            if not isinstance(row, tuple):
                continue
            # UID와 FLAGS는 헤더 뒤에 별도 항목으로 올 수도 있다.
            tail = rows[i + 1] if i + 1 < len(rows) and isinstance(rows[i + 1], bytes) else b""
            meta = (row[0] + b" " + tail).decode()
            uid = re.search(r"UID (\d+)", meta).group(1)
            h = email.message_from_bytes(row[1])
            result[uid] = {
                "uid": uid,
                "date": h.get("Date", ""),
                "from": header(h.get("From")),
                "to": header(h.get("To")),
                "subject": header(h.get("Subject")),
                "seen": "\\Seen" in meta,
            }
        found = [result[u.decode()] for u in uids if u.decode() in result]
        if needle:
            found = [m for m in found if needle in (m["subject"] + " " + m["from"]).casefold()]
        return found[:limit]
    finally:
        logout_quietly(conn)


def read_email(uid: str, mailbox: str = "INBOX") -> dict:
    """uid로 메일 하나를 읽는다(본문은 텍스트로, 첨부는 이름만). 읽음 표시는 바꾸지 않는다."""
    uid = single_uid(uid)
    conn = connect(mailbox)
    try:
        typ, rows = conn.uid("FETCH", uid, "(BODY.PEEK[])")
        raw = next((r[1] for r in rows or [] if isinstance(r, tuple)), None)
        if typ != "OK" or raw is None:
            raise RuntimeError(f"메일을 찾을 수 없습니다: uid {uid}")
        msg = email.message_from_bytes(raw)
        body = text_body(msg)
        return {
            "uid": uid,
            "date": msg.get("Date", ""),
            "from": header(msg.get("From")),
            "to": header(msg.get("To")),
            "cc": header(msg.get("Cc")),
            "subject": header(msg.get("Subject")),
            "body": body[:BODY_LIMIT],
            "body_truncated": len(body) > BODY_LIMIT,
            "attachments": [header(p.get_filename()) for p in msg.walk() if p.get_filename()],
        }
    finally:
        logout_quietly(conn)


def compose(user: str, to: list[str], subject: str, body: str, cc: list[str] | None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = user
    if to:
        msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Subject"] = subject
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg["Message-ID"] = email.utils.make_msgid(domain=user.split("@")[-1])
    msg.set_content(body)
    return msg


def save_draft(subject: str, body: str, to: list[str] | None = None, cc: list[str] | None = None) -> str:
    """텍스트 메일을 보내지 않고 임시보관함(Drafts)에 저장한다. 받는 사람은 비워 둘 수 있다."""
    user, _ = credentials()
    msg = compose(user, to or [], subject, body, cc)
    conn = connect()
    try:
        typ, data = conn.append(DRAFTS, r"(\Draft \Seen)", None, msg.as_bytes(policy=SMTP))
        if typ != "OK":
            raise RuntimeError(f"임시보관함에 저장하지 못했습니다: {data}")
    finally:
        logout_quietly(conn)
    return f"임시보관함에 저장했습니다: {subject}"


def send_email(to: list[str], subject: str, body: str, cc: list[str] | None = None) -> str:
    """다음 메일 계정으로 텍스트 메일을 보낸다. 보내기 전에 사용자에게 받는 사람·제목·본문을 확인받을 것."""
    if not to:
        raise ValueError("받는 사람이 없습니다.")
    user, pw = credentials()
    msg = compose(user, to, subject, body, cc)
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30, context=ssl.create_default_context()) as s:
        s.login(user, pw)
        refused = s.send_message(msg)
    if refused:
        return f"일부에게만 보냈습니다. 메일 서버가 거부한 주소: {', '.join(refused)}. 나머지에게는 이미 보냈으니 다시 보내지 마세요."
    return f"보냈습니다: {', '.join(to + (cc or []))}"


MAX_BATCH = 500
MAX_ATTACHMENT_BYTES = 2 * 1024 * 1024
PROTECTED_FOLDERS = {"inbox", "drafts", "sent", "sent messages", "trash", "deleted messages", "spam", "junk",
                     "받은편지함", "보낸편지함", "임시보관함", "스팸편지함", "휴지통", "삭제함"}


def mailbox_arg(mailbox: str) -> str:
    if not mailbox.strip() or len(mailbox) > 255:
        raise ValueError("메일함 이름은 1~255자여야 합니다.")
    # 검사한 원본을 인코딩해도 제어 문자가 허용되지 않도록 한다.
    quote(mailbox)
    return quote(mutf7_encode(mailbox))


def single_uid(uid: str) -> str:
    if not isinstance(uid, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", uid) or int(uid) > 4294967295:
        raise ValueError("UID는 단일 양의 정수 문자열이어야 합니다.")
    return uid


def uid_set(uids: list[str]) -> list[str]:
    if not uids or len(uids) > MAX_BATCH:
        raise ValueError(f"UID를 1~{MAX_BATCH}개 지정하세요.")
    return list(dict.fromkeys(single_uid(uid) for uid in uids))


def checked(result, operation: str):
    typ, data = result
    if typ != "OK":
        # 원문 응답 대신 작업명만 노출해 서버 응답에 포함될 개인정보를 보호한다.
        raise RuntimeError(f"{operation} 실패. 재시도 전에 실제 메일함 상태를 확인하세요.")
    return data or []


def uidvalidity_of(conn) -> int | None:
    _, values = conn.response("UIDVALIDITY")
    for value in values or []:
        if isinstance(value, bytes) and value.isdigit():
            return int(value)
    return None


def check_uidvalidity(conn, expected: int) -> None:
    if expected <= 0 or uidvalidity_of(conn) != expected:
        raise RuntimeError("UIDVALIDITY가 일치하지 않습니다. 메일 검색/상태 조회부터 다시 하세요.")


def assert_uids_exist(conn, uids: list[str]) -> None:
    actual = checked(conn.uid("SEARCH", "UID", ",".join(uids)), "UID 확인")
    found = set(b" ".join(v for v in actual if isinstance(v, bytes)).decode().split())
    if set(uids) != found:
        raise RuntimeError("일부 UID를 찾지 못했습니다. 변경하지 않았으니 다시 검색하세요.")


def mailbox_status(mailbox: str = "INBOX") -> dict:
    """메일함의 전체/읽지 않은 메일 수와 UIDVALIDITY(쓰기 작업에 필요), UIDNEXT를 조회한다."""
    arg = mailbox_arg(mailbox)
    conn = connect()
    try:
        data = checked(conn.status(arg, "(MESSAGES UNSEEN UIDNEXT UIDVALIDITY)"), "메일함 상태 조회")
        # 마지막 괄호에 실제 STATUS 항목이 들어 있다 (메일함 이름에 괄호가 있을 수 있음).
        raw = b" ".join(v for v in data if isinstance(v, bytes))
        match = re.search(rb"\(([^()]*)\)\s*$", raw)
        fields = dict(re.findall(rb"(MESSAGES|UNSEEN|UIDNEXT|UIDVALIDITY)\s+(\d+)", match.group(1) if match else b"", re.I))
        result = {"mailbox": mailbox}
        result.update({name.lower().decode(): int(value) for name, value in fields.items()})
        if not all(k in result for k in ("messages", "unseen", "uidnext", "uidvalidity")):
            raise RuntimeError("서버가 메일함 상태 항목을 모두 돌려주지 않았습니다.")
        return result
    finally:
        logout_quietly(conn)


def list_mailbox_details() -> list[dict]:
    """모든 메일함의 전체/미확인 수와 UIDVALIDITY를 조회한다; 상태를 못 읽는 폴더는 오류 표시."""
    result = []
    for mailbox in list_mailboxes():
        try:
            result.append(mailbox_status(mailbox))
        except (RuntimeError, imaplib.IMAP4.error):
            result.append({"mailbox": mailbox, "error": "상태 조회 불가"})
    return result


def create_mailbox(mailbox: str) -> dict:
    """새 메일함을 만든다. 같은 이름이 이미 있으면 새로 만들지 않는다."""
    arg = mailbox_arg(mailbox)
    if mailbox in list_mailboxes():
        return {"mailbox": mailbox, "created": False}
    conn = connect()
    try:
        checked(conn.create(arg), "메일함 생성")
        return {"mailbox": mailbox, "created": True}
    finally:
        logout_quietly(conn)


def rename_mailbox(mailbox: str, new_name: str) -> dict:
    """사용자 메일함 이름을 바꾼다. 시스템 메일함은 변경하지 않는다."""
    if mailbox.casefold() in PROTECTED_FOLDERS:
        raise ValueError("시스템 메일함은 이름을 바꿀 수 없습니다.")
    old, new = mailbox_arg(mailbox), mailbox_arg(new_name)
    if new_name.casefold() in PROTECTED_FOLDERS or mailbox == new_name:
        raise ValueError("대상 메일함 이름을 확인하세요.")
    conn = connect()
    try:
        checked(conn.rename(old, new), "메일함 이름 변경")
        return {"mailbox": mailbox, "new_name": new_name}
    finally:
        logout_quietly(conn)


def copy_emails(uids: list[str], destination: str, uidvalidity: int, mailbox: str = "INBOX") -> dict:
    """명시한 UID(최대 500개)를 기존 메일함으로 복사한다. 원본/읽음 상태는 유지한다."""
    values, dest = uid_set(uids), mailbox_arg(destination)
    if mailbox.casefold() == destination.casefold():
        raise ValueError("원본과 대상 메일함이 같습니다.")
    conn = connect(mailbox)
    try:
        check_uidvalidity(conn, uidvalidity)
        assert_uids_exist(conn, values)
        checked(conn.uid("COPY", ",".join(values), dest), "메일 복사")
        return {"mailbox": mailbox, "destination": destination, "requested": len(values)}
    finally:
        logout_quietly(conn)


def move_emails(uids: list[str], destination: str, uidvalidity: int, mailbox: str = "INBOX") -> dict:
    """명시한 UID(최대 500개)를 기존 메일함으로 이동한다. 전체 삭제를 하지 않는다.

    UIDVALIDITY는 최근 검색/메일함 상태에서 확인한다. 서버가 안전한 MOVE 또는 UIDPLUS를
    지원하지 않으면 원본을 변경하지 않는다. 오류 후 무작정 재시도하지 않는다.
    """
    values, dest = uid_set(uids), mailbox_arg(destination)
    if mailbox.casefold() == destination.casefold():
        raise ValueError("원본과 대상 메일함이 같습니다.")
    conn = connect(mailbox, readonly=False)
    try:
        check_uidvalidity(conn, uidvalidity)
        caps = {c.decode().upper() if isinstance(c, bytes) else c.upper() for c in conn.capabilities}
        if "MOVE" not in caps and "UIDPLUS" not in caps:
            raise RuntimeError("서버가 안전한 MOVE/UIDPLUS를 지원하지 않아 이동하지 않았습니다.")
        assert_uids_exist(conn, values)
        seq = ",".join(values)
        if "MOVE" in caps:
            checked(conn.uid("MOVE", seq, dest), "메일 이동")
            method = "MOVE"
        else:
            # COPY 성공 후에만 원본 UID를 삭제 표시하고 해당 UID만 EXPUNGE한다.
            checked(conn.uid("COPY", seq, dest), "이동용 복사")
            try:
                checked(conn.uid("STORE", seq, "+FLAGS.SILENT", r"(\Deleted)"), "원본 삭제 표시")
                checked(conn.uid("EXPUNGE", seq), "선택 UID 제거")
            except (RuntimeError, imaplib.IMAP4.error, OSError) as exc:
                raise RuntimeError("대상에 복사됐지만 원본 제거 확인에 실패했습니다. 양쪽 메일함을 확인하세요.") from exc
            method = "COPY+UIDPLUS"
        return {"mailbox": mailbox, "destination": destination, "requested": len(values), "method": method}
    finally:
        logout_quietly(conn)


def set_email_flags(uids: list[str], uidvalidity: int, mailbox: str = "INBOX",
                    seen: bool | None = None, flagged: bool | None = None) -> dict:
    """메일 읽음/안 읽음 및 별표 표시를 변경한다. 지정하지 않은 플래그는 유지한다."""
    values = uid_set(uids)
    if seen is None and flagged is None:
        raise ValueError("seen 또는 flagged를 지정하세요.")
    conn = connect(mailbox, readonly=False)
    try:
        check_uidvalidity(conn, uidvalidity)
        assert_uids_exist(conn, values)
        for value, flag in ((seen, r"\Seen"), (flagged, r"\Flagged")):
            if value is not None:
                checked(conn.uid("STORE", ",".join(values), "+FLAGS.SILENT" if value else "-FLAGS.SILENT",
                                 f"({flag})"), "메일 플래그 변경")
        return {"mailbox": mailbox, "requested": len(values), "seen": seen, "flagged": flagged}
    finally:
        logout_quietly(conn)


def archive_emails(uids: list[str], uidvalidity: int, mailbox: str = "INBOX",
                   destination: str = "Archive") -> dict:
    """메일을 보관용 메일함으로 이동한다. 대상이 없으면 먼저 create_mailbox로 생성한다."""
    return move_emails(uids, destination, uidvalidity, mailbox)


def trash_emails(uids: list[str], uidvalidity: int, mailbox: str = "INBOX",
                 destination: str = "Deleted Messages") -> dict:
    """메일을 휴지통으로 이동한다. 영구 삭제는 하지 않는다. 휴지통 이름은 list_mailboxes에서 확인."""
    if destination.casefold() not in {"deleted messages", "trash", "휴지통", "삭제함"}:
        raise ValueError("실제 휴지통 메일함을 지정하세요.")
    return move_emails(uids, destination, uidvalidity, mailbox)


def _date_arg(value: str) -> str:
    d = date.fromisoformat(value)
    return f"{d.day:02d}-{'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()[d.month-1]}-{d.year}"


def _search_headers(conn, uids: list[str]) -> dict[str, dict]:
    if not uids:
        return {}
    rows = checked(conn.uid("FETCH", ",".join(uids),
                      "(FLAGS RFC822.SIZE BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT DATE MESSAGE-ID)])"),
                   "메일 헤더 조회")
    result = {}
    for i, row in enumerate(rows):
        if not isinstance(row, tuple):
            continue
        tail = rows[i+1] if i+1 < len(rows) and isinstance(rows[i+1], bytes) else b""
        meta = row[0] + b" " + tail
        match = re.search(rb"\bUID (\d+)", meta)
        if not match:
            continue
        uid = match.group(1).decode()
        h = email.message_from_bytes(row[1])
        flags = re.search(rb"\bFLAGS \(([^)]*)\)", meta)
        tokens = set(flags.group(1).lower().split()) if flags else set()
        size = re.search(rb"\bRFC822\.SIZE (\d+)", meta)
        result[uid] = {"uid": uid, "date": h.get("Date", ""), "from": header(h.get("From")),
                       "to": header(h.get("To")), "cc": header(h.get("Cc")),
                       "subject": header(h.get("Subject")), "message_id": h.get("Message-ID", ""),
                       "seen": b"\\seen" in tokens, "flagged": b"\\flagged" in tokens,
                       "size_bytes": int(size.group(1)) if size else None}
    return result


def search_emails_page(mailbox: str = "INBOX", text: str | None = None, from_addr: str | None = None,
                       subject: str | None = None, to_addr: str | None = None,
                       since: str | None = None, before: str | None = None,
                       unseen_only: bool = False, flagged_only: bool = False,
                       body_text: str | None = None, has_attachment: bool | None = None,
                       limit: int = 100, scan_limit: int = 500, before_uid: str | None = None,
                       uidvalidity: int | None = None) -> dict:
    """페이지 검색(한글 제목/발신/수신자 지원). 메일은 읽음 변경 없이 조회한다.

    날짜는 YYYY-MM-DD, since 포함/before 제외. next_before_uid가 있으면 UIDVALIDITY와 함께
    다음 페이지를 요청한다. 결과가 비어도 다음 페이지가 있을 수 있다. UID 최신순; 최대 500개 헤더 스캔.
    body_text/has_attachment 지정 시 페이지당 최대 25개 메시지를 확인하고 20MB 초과 또는 크기 불명은 body_skipped_uids로 반환한다.
    """
    limit = max(1, min(limit, 100))
    scan_limit = max(1, min(scan_limit, 25 if body_text or has_attachment is not None else MAX_BATCH))
    boundary = int(single_uid(before_uid)) if before_uid is not None else None
    crit = []
    if since:
        crit += ["SINCE", _date_arg(since)]
    if before:
        crit += ["BEFORE", _date_arg(before)]
    if unseen_only:
        crit.append("UNSEEN")
    if flagged_only:
        crit.append("FLAGGED")
    # 다음 IMAP SUBJECT/TEXT 검색은 신뢰하기 어렵다. 제목/주소는 헤더를 로컬에서 비교한다.
    conn = connect(mailbox)
    try:
        validity = uidvalidity_of(conn)
        if uidvalidity is not None and (uidvalidity <= 0 or validity != uidvalidity):
            raise RuntimeError("UIDVALIDITY가 일치하지 않습니다. 메일 검색/상태 조회부터 다시 하세요.")
        data = checked(conn.uid("SEARCH", *(crit or ["ALL"])), "메일 검색")
        ids = sorted({int(v) for raw in data if isinstance(raw, bytes) for v in raw.split() if v.isdigit()
                      and 0 < int(v) <= 4294967295 and (boundary is None or int(v) < boundary)}, reverse=True)
        batch = [str(v) for v in ids[:scan_limit]]
        rows = _search_headers(conn, batch)
        emails = []
        scanned = 0
        body_skipped = []
        for uid in batch:
            scanned += 1
            if uid not in rows:
                continue
            row = rows[uid]
            if any(needle and needle.casefold() not in haystack.casefold() for needle, haystack in (
                (text, row["subject"] + " " + row["from"]), (subject, row["subject"]),
                (from_addr, row["from"]), (to_addr, row["to"] + " " + row["cc"]),
            )):
                continue
            if unseen_only and row["seen"] or flagged_only and not row["flagged"]:
                continue
            if body_text or has_attachment is not None:
                if row["size_bytes"] is None or row["size_bytes"] > 20 * 1024 * 1024:
                    body_skipped.append(uid)
                    continue
                message = _fetch_message(conn, uid)
                if body_text and body_text.casefold() not in text_body(message).casefold():
                    continue
                if has_attachment is not None and bool(_attachment_parts(message)) != has_attachment:
                    continue
            if validity is not None:
                row["uidvalidity"] = validity
            emails.append(row)
            if len(emails) == limit:
                break
        return {"mailbox": mailbox, "uidvalidity": validity, "emails": emails,
                "scanned": scanned, "body_skipped_uids": body_skipped, "next_before_uid": batch[scanned-1] if scanned and len(ids) > scanned else None}
    finally:
        logout_quietly(conn)


def _fetch_message(conn, uid: str) -> email.message.Message:
    rows = checked(conn.uid("FETCH", uid, "(BODY.PEEK[])"), "메일 조회")
    raw = next((r[1] for r in rows if isinstance(r, tuple)), None)
    if raw is None:
        raise RuntimeError("메일이 없습니다.")
    return email.message_from_bytes(raw)


def _read_message(uid: str, mailbox: str) -> email.message.Message:
    uid = single_uid(uid)
    conn = connect(mailbox)
    try:
        return _fetch_message(conn, uid)
    finally:
        logout_quietly(conn)


def _attachment_parts(msg):
    return [part for part in msg.walk() if not part.is_multipart() and
            (part.get_filename() or part.get_content_disposition() == "attachment")]


def list_attachments(uid: str, mailbox: str = "INBOX") -> list[dict]:
    """메일 첨부파일의 번호(1부터), 이름, MIME 타입, 디코딩된 크기를 조회한다."""
    return [{"attachment_id": i, "filename": header(part.get_filename()) or f"attachment-{i}",
             "mime_type": part.get_content_type(), "size_bytes": len(part.get_payload(decode=True) or b"")}
            for i, part in enumerate(_attachment_parts(_read_message(uid, mailbox)), 1)]


def read_attachment(uid: str, attachment_id: int, mailbox: str = "INBOX",
                    max_bytes: int = 512 * 1024) -> dict:
    """첨부파일을 Base64로 읽는다(기본 512KB, 최대 2MB). 목록 번호를 사용한다. 읽음은 변경하지 않는다."""
    if not 1 <= max_bytes <= MAX_ATTACHMENT_BYTES or attachment_id < 1:
        raise ValueError("첨부파일 번호/최대 크기를 확인하세요.")
    parts = _attachment_parts(_read_message(uid, mailbox))
    if attachment_id > len(parts):
        raise ValueError("첨부파일을 찾을 수 없습니다.")
    part = parts[attachment_id-1]
    payload = part.get_payload(decode=True) or b""
    if len(payload) > max_bytes:
        raise ValueError("첨부파일이 읽기 크기 한도를 초과합니다.")
    return {"attachment_id": attachment_id, "filename": header(part.get_filename()) or f"attachment-{attachment_id}",
            "mime_type": part.get_content_type(), "size_bytes": len(payload),
            "content_base64": base64.b64encode(payload).decode("ascii")}


def _append_draft(conn, msg: EmailMessage) -> dict:
    data = checked(conn.append(mailbox_arg(DRAFTS), r"(\Draft \Seen)", None, msg.as_bytes(policy=SMTP)),
                   "초안 저장")
    raw = b" ".join(v for v in data if isinstance(v, bytes))
    match = re.search(rb"APPENDUID\s+(\d+)\s+(\d+)", raw, re.I)
    if not match:
        _, response = conn.response("APPENDUID")
        raw = b" ".join(v for v in response or [] if isinstance(v, bytes))
        match = re.fullmatch(rb"\s*(\d+)\s+(\d+)\s*", raw)
    return {"mailbox": DRAFTS, "subject": str(msg["Subject"] or ""),
            "new_uid": match.group(2).decode() if match else None,
            "uidvalidity": int(match.group(1)) if match else None}


def list_drafts(limit: int = 100, before_uid: str | None = None,
                uidvalidity: int | None = None) -> dict:
    """임시보관함을 페이지 단위로 조회한다. 메일을 발송하지 않는다."""
    return search_emails_page(DRAFTS, limit=limit, before_uid=before_uid, uidvalidity=uidvalidity)


def _draft_message(conn, uid: str, uidvalidity: int) -> email.message.Message:
    check_uidvalidity(conn, uidvalidity)
    assert_uids_exist(conn, [uid])
    rows = checked(conn.uid("FETCH", uid, "(FLAGS BODY.PEEK[])"), "초안 조회")
    for i, row in enumerate(rows):
        if not isinstance(row, tuple):
            continue
        tail = rows[i+1] if i+1 < len(rows) and isinstance(rows[i+1], bytes) else b""
        flags = re.search(rb"\bFLAGS \(([^)]*)\)", row[0] + b" " + tail)
        if not flags or b"\\draft" not in flags.group(1).lower().split():
            raise RuntimeError("초안 플래그가 없는 메일은 변경할 수 없습니다.")
        return email.message_from_bytes(row[1], policy=email.policy.default)
    raise RuntimeError("초안을 찾을 수 없습니다.")


def _require_uidplus(conn) -> None:
    caps = {c.decode().upper() if isinstance(c, bytes) else c.upper() for c in conn.capabilities}
    if "UIDPLUS" not in caps:
        raise RuntimeError("서버가 안전한 UIDPLUS를 지원하지 않아 기존 초안을 변경하지 않았습니다.")


def _remove_draft(conn, uid):
    checked(conn.uid("STORE", uid, "+FLAGS.SILENT", r"(\Deleted)"), "기존 초안 삭제 표시")
    checked(conn.uid("EXPUNGE", uid), "기존 초안 제거")


def update_draft(uid: str, uidvalidity: int, subject: str, body: str,
                 to: list[str] | None = None, cc: list[str] | None = None) -> dict:
    """텍스트 초안을 편집한다. 생략한 수신자/참조는 유지한다. 첨부 초안은 변경하지 않는다.
    IMAP 초안은 새 UID로 대체된다. 새 초안 저장 성공 후에만 기존 UID를 제거한다.
    """
    uid = single_uid(uid)
    conn = connect(DRAFTS, readonly=False)
    try:
        _require_uidplus(conn)
        original = _draft_message(conn, uid, uidvalidity)
        if original.is_multipart() or _attachment_parts(original) or original.get_content_type() != "text/plain":
            raise ValueError("텍스트 전용 초안만 편집할 수 있습니다. 기존 첨부/HTML은 변경하지 않았습니다.")
        user, _ = credentials()
        recipients = to if to is not None else [addr for _, addr in email.utils.getaddresses(original.get_all("To", [])) if addr]
        copies = cc if cc is not None else [addr for _, addr in email.utils.getaddresses(original.get_all("Cc", [])) if addr]
        msg = compose(user, recipients, subject, body, copies)
        for name in ("In-Reply-To", "References"):
            if original.get(name):
                msg[name] = str(original[name])
        result = _append_draft(conn, msg)
        if not result["new_uid"] or result["new_uid"] == uid or result["uidvalidity"] != uidvalidity:
            raise RuntimeError("새 초안은 저장했으나 APPENDUID를 확인할 수 없어 기존 초안은 유지했습니다. 초안 목록을 확인하세요.")
        try:
            _remove_draft(conn, uid)
        except (RuntimeError, imaplib.IMAP4.error, OSError) as exc:
            raise RuntimeError("새 초안은 저장했으나 기존 초안 제거에 실패했습니다. 초안 목록을 확인하세요.") from exc
        return result
    finally:
        logout_quietly(conn)


def save_reply_draft(uid: str, body: str, mailbox: str = "INBOX",
                     to: list[str] | None = None, cc: list[str] | None = None) -> dict:
    """원문에 답장할 초안을 저장한다. Reply-To/From과 스레드 헤더를 사용하며 발송하지 않는다."""
    original = _read_message(uid, mailbox)
    recipients = to if to is not None else [addr for _, addr in email.utils.getaddresses(
        original.get_all("Reply-To", []) or original.get_all("From", [])) if addr]
    if not recipients:
        raise ValueError("답장 수신자를 명시하세요.")
    user, _ = credentials()
    subject = header(original.get("Subject"))
    msg = compose(user, recipients, subject if subject.lower().startswith("re:") else "Re: " + subject, body, cc)
    message_id = original.get("Message-ID")
    if message_id:
        msg["In-Reply-To"] = message_id
        msg["References"] = " ".join(filter(None, [original.get("References"), message_id]))
    conn = connect()
    try:
        return _append_draft(conn, msg)
    finally:
        logout_quietly(conn)


def save_forward_draft(uid: str, to: list[str], body: str = "", mailbox: str = "INBOX",
                       cc: list[str] | None = None) -> dict:
    """원문과 첨부파일을 .eml 첨부로 보존하는 전달 초안을 저장한다. 발송하지 않는다."""
    if not to:
        raise ValueError("전달 수신자를 명시하세요.")
    original = _read_message(uid, mailbox)
    user, _ = credentials()
    subject = header(original.get("Subject"))
    msg = compose(user, to, subject if subject.lower().startswith(("fw:", "fwd:")) else "Fwd: " + subject, body, cc)
    # MIME 원문을 .eml로 첨부해 원래 첨부와 헤더를 보존한다.
    original_bytes = original.as_bytes(policy=SMTP)
    if len(original_bytes) > 20 * 1024 * 1024:
        raise ValueError("원문이 20MB를 초과합니다.")
    msg.add_attachment(original_bytes, maintype="application", subtype="octet-stream", filename="forwarded.eml")
    conn = connect()
    try:
        return _append_draft(conn, msg)
    finally:
        logout_quietly(conn)


def send_draft(uid: str, uidvalidity: int) -> dict:
    """사용자가 이미 검토 및 발송을 승인한 초안을 보낸다. 발송 전에 수신자·제목·본문을 확인받는다.
    전체 발송 성공 후 해당 초안만 제거한다. 일부 발송이나 제거 실패 시 중복 발송하지 않는다.
    """
    uid = single_uid(uid)
    conn = connect(DRAFTS, readonly=False)
    try:
        _require_uidplus(conn)
        original = _draft_message(conn, uid, uidvalidity)
        user, password = credentials()
        recipients = [addr for _, addr in email.utils.getaddresses(
            original.get_all("To", []) + original.get_all("Cc", []) + original.get_all("Bcc", [])) if addr]
        if not recipients:
            raise ValueError("수신자가 없습니다.")
        if original.get("From"):
            original.replace_header("From", user)
        else:
            original["From"] = user
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30, context=ssl.create_default_context()) as smtp:
            smtp.login(user, password)
            refused = smtp.send_message(original, from_addr=user, to_addrs=recipients)
        if refused:
            return {"status": "partial", "refused": list(refused), "draft_removed": False,
                    "message": "일부 주소에 이미 발송되었습니다. 같은 초안을 다시 보내지 마세요."}
        try:
            _remove_draft(conn, uid)
        except (RuntimeError, imaplib.IMAP4.error, OSError):
            return {"status": "sent", "draft_removed": False,
                    "message": "메일은 이미 발송됐지만 초안 삭제가 실패했습니다. 다시 발송하지 마세요."}
        return {"status": "sent", "draft_removed": True}
    finally:
        logout_quietly(conn)


def register_tools(server: MCPServer) -> None:
    for tool in (list_mailboxes, search_emails, read_email, mailbox_status, list_mailbox_details,
                 search_emails_page, list_attachments, read_attachment, list_drafts):
        server.add_tool(tool, annotations=ToolAnnotations(read_only_hint=True))
    for tool in (save_draft, create_mailbox, copy_emails, set_email_flags, save_reply_draft, save_forward_draft):
        server.add_tool(tool, annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False))
    for tool in (rename_mailbox, move_emails, archive_emails, trash_emails, update_draft):
        server.add_tool(tool, annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True))
    for tool in (send_email, send_draft):
        server.add_tool(tool, annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=True, open_world_hint=True,
        ))


mcp = MCPServer("daum-mail")
register_tools(mcp)

if __name__ == "__main__":
    mcp.run()
