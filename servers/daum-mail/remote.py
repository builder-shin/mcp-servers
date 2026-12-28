"""다음 메일 MCP의 단일 프로세스 HTTP 서버."""
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from collections import deque
from contextlib import closing
from dataclasses import dataclass
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from mcp.server.auth.provider import (
    AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError,
    OAuthAuthorizationServerProvider, RefreshToken, RegistrationError,
    TokenError, construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import RequestBodyLimitMiddleware, TransportSecuritySettings
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

import server

CALLBACK_HOSTS = ("chatgpt.com", "platform.openai.com")
MAX_CLIENTS = 64
MAX_LOGINS = 100
ACCESS_TTL = 3600
REFRESH_TTL = 90 * 86400


def configuration():
    required = ("PUBLIC_URL", "LOGIN_PASSWORD", "PORT", "DAUM_USER", "DAUM_PASSWORD")
    missing = [name for name in required if not os.getenv(name, "").strip()]
    if missing:
        raise SystemExit(", ".join(missing))
    if len(os.environ["LOGIN_PASSWORD"]) < 8:
        raise SystemExit("LOGIN_PASSWORD")
    try:
        port = int(os.environ["PORT"])
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise SystemExit("PORT") from None
    raw_url = os.environ["PUBLIC_URL"]
    try:
        url = AnyHttpUrl(raw_url)
    except ValueError:
        raise SystemExit("PUBLIC_URL") from None
    if not re.fullmatch(r"https://[^/?#@\\\s]+/?", raw_url, re.I):
        raise SystemExit("PUBLIC_URL")
    return str(url).removesuffix("/"), port


def digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


@dataclass
class Login:
    client_id: str
    name: str
    params: AuthorizationParams
    deadline: float
    failures: int = 0


class Provider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    def __init__(self, issuer: str, directory: Path, password: str):
        self.issuer = issuer
        self.resource = issuer + "/mcp"
        self.password = password.encode()
        self.logins: dict[str, Login] = {}
        self.failures = deque()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = directory / "oauth.sqlite3"
        self.path.touch(mode=0o600)
        self.path.chmod(0o600)
        with closing(self.database()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS password (salt BLOB, verifier BLOB);
                CREATE TABLE IF NOT EXISTS clients (id TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS tokens (
                    hash BLOB PRIMARY KEY, kind TEXT, family BLOB,
                    client_id TEXT REFERENCES clients(id), expires INTEGER,
                    resource TEXT, data TEXT
                );
                CREATE INDEX IF NOT EXISTS family_idx ON tokens(family);
            """)
            row = db.execute("SELECT * FROM password").fetchone()
            salt = row["salt"] if row else secrets.token_bytes(16)
            verifier = hashlib.scrypt(self.password, salt=salt, n=2**16, r=8, p=2, maxmem=128 << 20)
            if not row or not hmac.compare_digest(row["verifier"], verifier):
                db.execute("DELETE FROM tokens")
                db.execute("DELETE FROM password")
                db.execute("INSERT INTO password VALUES (?, ?)", (salt, verifier))
            db.execute("DELETE FROM tokens WHERE expires <= ? OR resource != ?", (time.time(), self.resource))

    def database(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    async def get_client(self, client_id):
        with closing(self.database()) as db:
            row = db.execute("SELECT data FROM clients WHERE id = ?", (client_id,)).fetchone()
            return OAuthClientInformationFull.model_validate_json(row["data"]) if row else None

    async def register_client(self, client_info):
        if not client_info.redirect_uris or any(
            uri.scheme != "https" or uri.host not in CALLBACK_HOSTS or uri.port != 443
            or uri.username or uri.password or uri.fragment is not None
            for uri in client_info.redirect_uris
        ):
            raise RegistrationError("invalid_redirect_uri")
        with closing(self.database()) as db, db:
            db.execute("DELETE FROM tokens WHERE expires <= ?", (time.time(),))
            if db.execute("SELECT count(*) FROM clients").fetchone()[0] >= MAX_CLIENTS:
                deleted = db.execute("""
                    DELETE FROM clients WHERE id = (
                        SELECT id FROM clients WHERE id NOT IN (SELECT client_id FROM tokens)
                        ORDER BY rowid LIMIT 1
                    )
                """)
                if not deleted.rowcount:
                    raise RegistrationError("invalid_client_metadata", "등록 한도에 도달했습니다.")
            db.execute("INSERT INTO clients VALUES (?, ?)", (client_info.client_id, client_info.model_dump_json()))

    async def authorize(self, client, params):
        if params.resource not in (None, self.resource):
            raise AuthorizeError("invalid_target")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{43}", params.code_challenge):
            raise AuthorizeError("invalid_request")
        now = time.monotonic()
        self.logins = {key: item for key, item in self.logins.items() if item.deadline > now}
        if len(self.logins) >= MAX_LOGINS:
            raise AuthorizeError("temporarily_unavailable")
        tx = secrets.token_urlsafe(32)
        self.logins[tx] = Login(client.client_id, client.client_name or "이름 없는 클라이언트", params, now + 600)
        return f"{self.issuer}/login?tx={tx}"

    async def login(self, request: Request):
        form = await request.form() if request.method == "POST" else None
        tx = request.query_params.get("tx", "")
        item = self.logins.get(tx)
        now = time.monotonic()
        if not item or item.deadline <= now or not await self.get_client(item.client_id):
            self.logins.pop(tx, None)
            return PlainTextResponse("연결 요청이 만료되었습니다. 다시 시작해 주세요.", 400, headers=HEADERS)
        if form is None:
            return login_page(item)
        while self.failures and self.failures[0] <= now - 900:
            self.failures.popleft()
        if len(self.failures) >= 10:
            return PlainTextResponse("시도 횟수를 초과했습니다. 잠시 후 다시 연결해 주세요.", 429, headers=HEADERS)
        password = form.get("password", "")
        if not isinstance(password, str) or not hmac.compare_digest(password.encode(), self.password):
            self.failures.append(now)
            item.failures += 1
            if item.failures >= 5:
                del self.logins[tx]
                return PlainTextResponse("연결 요청이 취소되었습니다. 다시 시작해 주세요.", 429, headers=HEADERS)
            return login_page(item, "비밀번호가 일치하지 않습니다.")
        del self.logins[tx]
        params = item.params
        code = secrets.token_urlsafe(32)
        data = params.model_dump(mode="json", exclude={"state", "resource"})
        data["scopes"] = params.scopes or []
        with closing(self.database()) as db, db:
            db.execute("DELETE FROM tokens WHERE expires <= ?", (time.time(),))
            db.execute("INSERT INTO tokens VALUES (?, 'code', ?, ?, ?, ?, ?)", (
                digest(code), secrets.token_bytes(16), item.client_id, int(time.time()) + 300,
                self.resource, json.dumps(data)
            ))
        url = construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)
        return RedirectResponse(url, 303, headers=HEADERS)

    def load(self, value, kind, client_id=None):
        with closing(self.database()) as db, db:
            row = db.execute("SELECT * FROM tokens WHERE hash = ? AND resource = ? AND expires > ?",
                             (digest(value), self.resource, time.time())).fetchone()
            if not row or (client_id is not None and row["client_id"] != client_id):
                return None
            if kind == "refresh" and row["kind"] == "spent":
                db.execute("DELETE FROM tokens WHERE family = ?", (row["family"],))
            if row["kind"] != kind:
                return None
            return dict(client_id=row["client_id"], expires_at=row["expires"],
                        resource=row["resource"], **json.loads(row["data"]))

    async def load_authorization_code(self, client, authorization_code):
        data = self.load(authorization_code, "code", client.client_id)
        return AuthorizationCode(code=authorization_code, **data) if data else None

    async def load_access_token(self, token):
        data = self.load(token, "access")
        return AccessToken(token=token, **data) if data else None

    async def load_refresh_token(self, client, refresh_token):
        data = self.load(refresh_token, "refresh", client.client_id)
        return RefreshToken(token=refresh_token, **data) if data else None

    async def exchange_authorization_code(self, client, authorization_code):
        return self.issue(client, authorization_code.code, "code", authorization_code.scopes, authorization_code.scopes)

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        return self.issue(client, refresh_token.token, "refresh", scopes, refresh_token.scopes)

    def issue(self, client, value, kind, scopes, granted):
        now, client_id = int(time.time()), client.client_id
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        consume = "DELETE FROM tokens" if kind == "code" else "UPDATE tokens SET kind = 'spent'"
        with closing(self.database()) as db, db:
            row = db.execute(consume + """
                WHERE hash = ? AND kind = ? AND client_id = ?
                    AND resource = ? AND expires > ? RETURNING family
            """, (digest(value), kind, client_id, self.resource, now)).fetchone()
            if not row:
                raise TokenError("invalid_grant")
            family = row["family"]
            db.execute("DELETE FROM tokens WHERE family = ? AND kind = 'access'", (family,))
            db.execute("DELETE FROM tokens WHERE expires <= ?", (now,))
            issued = [(access, "access", ACCESS_TTL, scopes)]
            if "refresh_token" in client.grant_types:
                issued.append((refresh, "refresh", REFRESH_TTL, granted))
            else:
                refresh = None
            for token, name, ttl, scope in issued:
                db.execute("INSERT INTO tokens VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (digest(token), name, family, client_id, now + ttl, self.resource,
                            json.dumps({"scopes": scope})))
        return OAuthToken(access_token=access, expires_in=ACCESS_TTL, refresh_token=refresh,
                          scope=" ".join(scopes) or None)

    async def revoke_token(self, token):
        with closing(self.database()) as db, db:
            db.execute("DELETE FROM tokens WHERE family = (SELECT family FROM tokens WHERE hash = ?)",
                       (digest(token.token),))


STYLE = """
* {box-sizing:border-box}
body {margin:0; padding:24px 16px; background:#f4f6fa; color:#17243a;
       font:16px/1.6 system-ui,sans-serif; word-break:keep-all; overflow-wrap:anywhere}
main {max-width:440px; margin:6vh auto; padding:clamp(22px,6vw,38px);
       background:white; border:1px solid #e2e7ef; border-radius:20px}
h1 {font-size:25px; margin:12px 0 20px}
p {color:#48566d}
label {display:block; margin-top:24px; font-weight:600}
input,button {width:100%; font:inherit; padding:11px 14px; border:1px solid #a4afc2;
               border-radius:10px; margin-top:8px}
button {background:#1856ce; color:white; border:0; font-weight:700; cursor:pointer; margin-top:18px}
[role=alert] {color:#b32222; margin:6px 0 0; font-size:14px}
"""
HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
        f"style-src 'sha256-{base64.b64encode(digest(STYLE)).decode()}'; "
        "form-action 'self' " + " ".join("https://" + host for host in CALLBACK_HOSTS)
    ),
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def login_page(item: Login, error=""):
    name = escape(item.name)
    host = escape(item.params.redirect_uri.host)
    return HTMLResponse(f"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>다음 메일 연결</title>
<style>{STYLE}</style></head><body><main>
<svg width="42" height="42" viewBox="0 0 42 42" aria-hidden="true">
<rect width="42" height="42" rx="12" fill="#eaf1ff"/>
<g stroke="#1856ce" stroke-width="2" fill="none" stroke-linejoin="round">
<rect x="9" y="12" width="24" height="18" rx="3"/><path d="M10 14l11 8 11-8"/></g></svg>
<h1>다음 메일 연결</h1>
<p><strong><bdi>{name}</bdi></strong>에서 연결을 요청했습니다.
승인하면 이 앱이 메일을 읽고, 초안을 저장하고, 메일을 보낼 수 있습니다.</p>
<p>연결 후 <strong>{host}</strong>으로 돌아갑니다.</p>
<form method="post">
<label for="password">서버 연결 비밀번호</label>
<input id="password" name="password" type="password" autocomplete="current-password" required>
<p role="alert">{escape(error)}</p>
<button type="submit">연결 허용</button>
</form></main></body></html>""", status_code=401 if error else 200, headers=HEADERS)


def create_app():
    issuer, port = configuration()
    # SDK는 도구 예외에 인수나 메일 서버 응답을 포함할 수 있다.
    logging.disable(logging.CRITICAL)
    host = urlsplit(issuer).netloc
    hosts = [host] if urlsplit(issuer).port else [host, host + ":443"]
    directory = Path(os.getenv("DATA_DIR") or "/data")
    provider = Provider(issuer, directory, os.environ["LOGIN_PASSWORD"])
    auth = AuthSettings(
        issuer_url=issuer, resource_server_url=provider.resource, validate_token_resource=True,
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=True),
    )
    mcp = MCPServer("daum-mail", auth=auth, auth_server_provider=provider, log_level=None)
    server.register_tools(mcp)
    mcp.custom_route("/login", methods=["GET", "POST"])(provider.login)

    @mcp.custom_route("/health", methods=["GET"])
    async def health(request):
        return PlainTextResponse("ok")

    app = mcp.streamable_http_app(
        stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=[issuer]),
    )
    app.state.port = port
    app.router.redirect_slashes = False

    async def check_request(request, call_next):
        path = request.scope["path"].removeprefix(request.scope.get("root_path", ""))
        sent = request.headers.getlist("host")
        if len(sent) != 1 or sent[0].lower() not in hosts:
            return PlainTextResponse("Invalid Host", 421)
        resources = request.query_params.getlist("resource")
        if request.method == "POST" and path in ("/authorize", "/token", "/login", "/revoke"):
            content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
            if content_type != "application/x-www-form-urlencoded":
                return PlainTextResponse("Invalid Content-Type", 415, headers=HEADERS)
            # SDK가 /token의 resource를 제공자에게 넘기지 않아 본문을 보존한 채 먼저 검사한다.
            await request.body()
            form = await request.form()
            resources.extend(form.getlist("resource"))
            if path == "/token" and form.get("grant_type") == "authorization_code":
                if not re.fullmatch(r"[a-zA-Z0-9._~-]{43,128}", form.get("code_verifier", "")):
                    return JSONResponse({"error": "invalid_grant"}, 400, headers=HEADERS)
        if any(resource != provider.resource for resource in resources):
            return JSONResponse({"error": "invalid_target"}, 400, headers=HEADERS)
        return await call_next(request)

    # 인증 요청만 작게 제한하고 MCP 본문 크기와 스트리밍은 SDK에 맡긴다.
    for route in app.routes:
        if route.path not in ("/mcp", "/health"):
            guarded = BaseHTTPMiddleware(route.app, dispatch=check_request)
            route.app = RequestBodyLimitMiddleware(guarded, max_body_size=64 << 10)
    return app


if __name__ == "__main__":
    app = create_app()
    uvicorn.run(app, host="0.0.0.0", port=app.state.port, workers=1, access_log=False, proxy_headers=False)
