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
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def connect(mailbox: str | None = None) -> imaplib.IMAP4_SSL:
    user, pw = credentials()
    conn = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, ssl_context=ssl.create_default_context(), timeout=30)
    conn.login(user, pw)
    if mailbox is not None:
        typ, data = conn.select(quote(mutf7_encode(mailbox)), readonly=True)
        if typ != "OK":
            conn.logout()
            raise RuntimeError(f"메일함을 열 수 없습니다: {mailbox} ({data})")
    return conn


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
        typ, data = conn.list()
        names = []
        for line in data or []:
            raw = line.decode() if isinstance(line, bytes) else str(line)
            m = re.search(r'\) "[^"]*" (.+)$', raw) or re.search(r"\) NIL (.+)$", raw)
            if m:
                names.append(mutf7_decode(m.group(1).strip().strip('"')))
        return names
    finally:
        conn.logout()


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
        conn.logout()


def read_email(uid: str, mailbox: str = "INBOX") -> dict:
    """uid로 메일 하나를 읽는다(본문은 텍스트로, 첨부는 이름만). 읽음 표시는 바꾸지 않는다."""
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
        conn.logout()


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
        conn.logout()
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


def register_tools(server: MCPServer) -> None:
    for tool in (list_mailboxes, search_emails, read_email):
        server.add_tool(tool, annotations=ToolAnnotations(read_only_hint=True))
    server.add_tool(save_draft, annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False))
    server.add_tool(send_email, annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, open_world_hint=True,
    ))


mcp = MCPServer("daum-mail")
register_tools(mcp)

if __name__ == "__main__":
    mcp.run()
