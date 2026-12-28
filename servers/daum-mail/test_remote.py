import asyncio
import base64
import hashlib
import logging
import os
import sqlite3
import ssl
import tempfile
import time
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from starlette.testclient import TestClient

import remote
import server

URL = "https://mail.example"
RESOURCE = URL + "/mcp"
CALLBACK = "https://chatgpt.com/connector/oauth/test"
PASSWORD = "개인 메일 서버용 테스트 비밀번호"
VERIFIER = "a" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
ENV = dict(PUBLIC_URL=URL, PORT="8080", LOGIN_PASSWORD=PASSWORD,
           DAUM_USER="me@example.com", DAUM_PASSWORD="fake-app-password")


class ConfigurationTests(unittest.TestCase):
    def test_required(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(SystemExit) as error:
            remote.create_app()
        self.assertEqual(set(str(error.exception).split(", ")), set(ENV))
        for name, value in [("LOGIN_PASSWORD", "a" * 7), ("PORT", "bad"), ("PUBLIC_URL", "https:mail.example"),
                            ("PUBLIC_URL", "http://mail.example"), ("PUBLIC_URL", "https://a:b@mail.example")]:
            with self.subTest(name=name), patch.dict(os.environ, ENV | {name: value}, clear=True):
                with self.assertRaises(SystemExit) as error:
                    remote.create_app()
                self.assertEqual(str(error.exception), name)

    def test_credentials(self):
        with patch.dict(os.environ, ENV), patch("server.subprocess.run") as run:
            self.assertEqual(server.credentials(), (ENV["DAUM_USER"], ENV["DAUM_PASSWORD"]))
            run.assert_not_called()
            del os.environ["DAUM_PASSWORD"]
            run.return_value.stdout = '"acct"<blob>="local@example.com"'
            self.assertEqual(server.credentials()[0], "local@example.com")
            self.assertEqual(run.call_count, 2)


class MailTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, ENV))

    def assert_verified(self, context):
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)

    def test_send(self):
        with patch("server.smtplib.SMTP_SSL") as smtp:
            send = smtp.return_value.__enter__.return_value.send_message
            send.return_value = {}
            self.assertTrue(server.send_email(["a@example.com"], "제목", "본문").startswith("보냈습니다"))
            self.assert_verified(smtp.call_args.kwargs["context"])
            send.return_value = {"b@example.com": (550, b"No such recipient")}
            result = server.send_email(["a@example.com", "b@example.com"], "제목", "본문")
            self.assertTrue(result.startswith("일부에게만"))
            self.assertIn("b@example.com", result)

    def test_search_metadata_after_header(self):
        with patch("server.imaplib.IMAP4_SSL") as imap:
            conn = imap.return_value
            conn.select.return_value = ("OK", [])
            conn.uid.side_effect = [("OK", [b"42 43"]), ("OK", [
                (b"1 (UID 42 FLAGS () BODY[HEADER] {14}", b"Subject: old\r\n"), b")",
                (b"2 (BODY[HEADER] {14}", b"Subject: new\r\n"), rb" UID 43 FLAGS (\Seen))"])]
            found = server.search_emails()
            self.assert_verified(imap.call_args.kwargs["ssl_context"])
        self.assertEqual([(m["uid"], m["subject"], m["seen"]) for m in found],
                         [("43", "new", True), ("42", "old", False)])


class RemoteTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(dir=Path(__file__).parent))
        self.db = Path(directory) / "oauth.sqlite3"
        self.enterContext(patch.dict(os.environ, ENV | {"DATA_DIR": directory}, clear=True))
        self.addCleanup(logging.disable, logging.root.manager.disable)
        self.enterContext(patch("server.subprocess.run", side_effect=AssertionError("키체인 호출")))
        self.enterContext(patch("server.smtplib.SMTP_SSL", side_effect=AssertionError("SMTP 호출")))
        self.connect = self.enterContext(patch("server.connect"))
        self.apps = self.enterContext(ExitStack())
        self.start()

    def start(self):
        self.apps.close()
        self.http = self.apps.enter_context(TestClient(remote.create_app(), base_url=URL, follow_redirects=False))

    def register(self, redirect=CALLBACK, name="테스트 앱", method="none"):
        r = self.http.post("/register", json=dict(client_name=name, redirect_uris=[redirect],
                                                token_endpoint_auth_method=method))
        self.assertEqual(r.status_code, 201)
        return {k: v for k, v in r.json().items() if k in ("client_id", "client_secret")}

    def authorize(self, client, **kwargs):
        params = dict(response_type="code", client_id=client["client_id"], redirect_uri=CALLBACK,
                      code_challenge=CHALLENGE, code_challenge_method="S256", state="state +&한글")
        return self.http.get("/authorize", params=params | kwargs)

    def begin(self, client, **kwargs):
        r = self.authorize(client, **kwargs)
        self.assertEqual(r.status_code, 302)
        location = r.headers["location"]
        self.assertTrue(location.startswith(URL + "/login?"))
        return location

    def login(self, url, password=PASSWORD, **kwargs):
        return self.http.post(url, data={"password": password}, **kwargs)

    def code(self, client, **kwargs):
        url = self.begin(client, **kwargs)
        r = self.login(url)
        self.assertEqual(r.status_code, 303)
        self.assertTrue(r.headers["location"].startswith(kwargs.get("redirect_uri", CALLBACK) + "?"))
        query = parse_qs(urlsplit(r.headers["location"]).query)
        self.assertEqual(query["state"], ["state +&한글"])
        self.assertEqual(self.login(url).status_code, 400)
        return query["code"][0]

    def exchange(self, client, code, **kwargs):
        data = dict(grant_type="authorization_code", code=code, redirect_uri=CALLBACK, code_verifier=VERIFIER)
        return self.http.post("/token", data=client | data | kwargs)

    def tokens(self, client):
        r = self.exchange(client, self.code(client))
        self.assertEqual(r.status_code, 200)
        return r.json()

    def refresh(self, client, tokens, **kwargs):
        data = dict(grant_type="refresh_token", refresh_token=tokens["refresh_token"])
        return self.http.post("/token", data=client | data | kwargs)

    def rpc(self, tokens=None, method="tools/list", params=None, **headers):
        headers["Accept"] = "application/json, text/event-stream"
        if tokens:
            headers["Authorization"] = "Bearer " + tokens["access_token"]
        return self.http.post("/mcp", headers=headers,
                              json=dict(jsonrpc="2.0", id=1, method=method, params=params or {}))

    def test_discovery_and_auth(self):
        r = self.rpc()
        self.assertEqual(r.status_code, 401)
        metadata = URL + "/.well-known/oauth-protected-resource/mcp"
        self.assertIn(metadata, r.headers["www-authenticate"])
        self.assertEqual(self.http.get(metadata).json()["resource"], RESOURCE)
        info = self.http.get("/.well-known/oauth-authorization-server").json()
        self.assertEqual(info["issuer"], URL)
        self.assertEqual(info["revocation_endpoint"], URL + "/revoke")
        self.assertEqual(info["registration_endpoint"], URL + "/register")
        self.assertEqual(info["code_challenge_methods_supported"], ["S256"])
        self.assertEqual(self.http.get("/mcp").status_code, 401)
        self.assertEqual(self.rpc({"access_token": "unknown"}).status_code, 401)
        self.assertEqual(self.http.get("/health", headers={"Host": "internal"}).text, "ok")
        self.assertEqual(self.http.post("/register", content=b"x" * 65537).status_code, 413)
        self.assertEqual(self.http.get("/login", headers={"Host": "internal"}).status_code, 421)
        self.connect.assert_not_called()

    def test_flow_and_tools(self):
        client = self.register(method="client_secret_post")
        code = self.code(client, resource=RESOURCE)
        self.assertEqual(self.exchange(client | {"client_secret": "bad"}, code).status_code, 401)
        tokens = self.exchange(client, code, resource=RESOURCE).json()
        self.assertEqual(tokens["expires_in"], 3600)
        self.assertEqual(self.rpc(tokens, Host="internal").status_code, 421)
        self.assertEqual(self.rpc(tokens, Origin="https://other.example").status_code, 403)
        r = self.rpc(tokens)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("mcp-session-id", r.headers)
        tools = {t["name"]: t["annotations"] for t in r.json()["result"]["tools"]}
        self.assertEqual(tools, {
            "list_mailboxes": {"readOnlyHint": True},
            "search_emails": {"readOnlyHint": True},
            "read_email": {"readOnlyHint": True},
            "save_draft": {"readOnlyHint": False, "destructiveHint": False},
            "send_email": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
            **{name: {"readOnlyHint": True} for name in (
                "mailbox_status", "list_mailbox_details", "search_emails_page", "list_attachments",
                "read_attachment", "list_drafts",
            )},
            **{name: {"readOnlyHint": False, "destructiveHint": False} for name in (
                "create_mailbox", "copy_emails", "set_email_flags", "save_reply_draft", "save_forward_draft",
            )},
            **{name: {"readOnlyHint": False, "destructiveHint": True} for name in (
                "rename_mailbox", "move_emails", "archive_emails", "trash_emails", "update_draft",
            )},
            "send_draft": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
        })

        def fake_list():
            with self.assertRaises(RuntimeError):
                asyncio.get_running_loop()
            return "OK", [b'() "/" "INBOX"']

        self.connect.return_value.list.side_effect = fake_list
        call = self.rpc(tokens, "tools/call", {"name": "list_mailboxes", "arguments": {}})
        self.assertIn("INBOX", call.text)
        refreshed = self.refresh(client, tokens, resource=RESOURCE).json()
        for key in ("refresh_token", "access_token"):
            self.assertNotEqual(tokens[key], refreshed[key])
        self.assertEqual(self.rpc(refreshed).status_code, 200)
        self.assertEqual(self.rpc(tokens).status_code, 401)

    def test_no_sensitive_logs(self):
        with self.assertNoLogs(level=logging.DEBUG):
            client = self.register()
            tokens = self.tokens(client)
            self.connect.side_effect = RuntimeError("가짜 메일 본문")
            call = self.rpc(tokens, "tools/call", {"name": "list_mailboxes", "arguments": {}})
        self.assertTrue(call.json()["result"]["isError"])
        self.assertNotIn("가짜 메일 본문", call.text)

    def test_login(self):
        client = self.register(name='<b>"메일"</b>')
        first = self.begin(client)
        second = self.begin(client)
        self.assertNotEqual(first, second)
        page = self.http.get(first)
        for text in ("&lt;b&gt;&quot;메일&quot;", "chatgpt.com", 'for="password"', "viewport", "초안"):
            self.assertIn(text, page.text)
        self.assertNotIn('<b>"메일"', page.text)
        self.assertEqual(page.headers["referrer-policy"], "no-referrer")
        self.assertEqual(page.headers["cache-control"], "no-store")
        csp = page.headers["content-security-policy"]
        for directive in ("default-src 'none'", "frame-ancestors 'none'", "form-action 'self'", "https://chatgpt.com"):
            self.assertIn(directive, csp)
        self.assertEqual(self.login(first, "틀림").status_code, 401)
        self.assertEqual(self.login(first).status_code, 303)
        self.assertEqual(self.login(second).status_code, 303)

    def test_failure_limits(self):
        client = self.register()
        for n in range(2):
            url = self.begin(client)
            for i in range(5):
                r = self.login(url, "틀림", headers={"X-Forwarded-For": f"192.0.2.{n * 5 + i}"})
                self.assertEqual(r.status_code, 429 if i == 4 else 401)
            self.assertEqual(self.login(url).status_code, 400)
        self.assertEqual(self.login(self.begin(client)).status_code, 429)
        with patch("remote.time") as clock:
            clock.monotonic.return_value = time.monotonic() + 901
            clock.time.return_value = time.time() + 901
            self.assertEqual(self.login(self.begin(client)).status_code, 303)

    def test_redirects(self):
        for uri in ("http://chatgpt.com/oauth", "https://chatgpt.com.example/cb", "https://a.chatgpt.com/cb",
                    "https://chatgpt.com@other.example/", "https://user@chatgpt.com/", "https://chatgpt.com:8443/"):
            with self.subTest(uri=uri):
                r = self.http.post("/register", json={"redirect_uris": [CALLBACK, uri]})
                self.assertEqual(r.status_code, 400)
                self.assertEqual(r.json()["error"], "invalid_redirect_uri")
        redirect = "https://platform.openai.com/test"
        client = self.register(redirect)
        self.assertEqual(self.authorize(client).status_code, 400)
        self.code(client, redirect_uri=redirect)

    def test_code_binding_and_replay(self):
        client = self.register()
        self.assertIn("invalid_request", self.authorize(client, code_challenge="").headers["location"])
        code = self.code(client)
        self.assertEqual(self.exchange(self.register(), code).status_code, 400)
        self.assertEqual(self.exchange(client, code, redirect_uri=CALLBACK + "x").status_code, 400)
        self.assertEqual(self.exchange(client, code, code_verifier="b" * 64).json()["error"], "invalid_grant")
        self.assertEqual(self.exchange(client, code, code_verifier="").json()["error"], "invalid_grant")
        self.assertEqual(self.exchange(client, code).status_code, 200)
        self.assertEqual(self.exchange(client, code).json()["error"], "invalid_grant")

    def test_resource(self):
        other = "https://other.example/mcp"
        client = self.register()
        self.assertEqual(self.authorize(client, resource=other).json()["error"], "invalid_target")
        self.assertEqual(self.authorize(client, resource=[other, RESOURCE]).status_code, 400)
        code = self.code(client)
        for resource in (other, [other, RESOURCE]):
            r = self.exchange(client, code, resource=resource)
            self.assertEqual(r.json()["error"], "invalid_target")
        tokens = self.exchange(client, code).json()
        self.assertEqual(self.refresh(client, tokens, resource=other).json()["error"], "invalid_target")
        self.assertEqual(self.rpc(tokens).status_code, 200)
        with closing(sqlite3.connect(self.db)) as db, db:
            self.assertEqual(db.execute("SELECT DISTINCT resource FROM tokens").fetchall(), [(RESOURCE,)])
            db.execute("UPDATE tokens SET resource = ?", (other,))
        self.assertEqual(self.rpc(tokens).status_code, 401)
        self.assertEqual(self.refresh(client, tokens).status_code, 400)

    def test_refresh_replay(self):
        client = self.register()
        first = self.tokens(client)
        independent = self.tokens(client)
        self.assertEqual(self.refresh(self.register(), first).status_code, 400)
        second = self.refresh(client, first).json()
        third = self.refresh(client, second).json()
        self.start()
        self.assertEqual(self.refresh(client, first).json()["error"], "invalid_grant")
        self.assertEqual(self.rpc(third).status_code, 401)
        self.assertEqual(self.refresh(client, third).status_code, 400)
        self.assertEqual(self.rpc(independent).status_code, 200)

    def test_refresh_needs_grant(self):
        r = self.http.post("/register", json=dict(redirect_uris=[CALLBACK], grant_types=["authorization_code"],
                                                token_endpoint_auth_method="none"))
        self.assertEqual(r.status_code, 201)
        self.assertNotIn("refresh_token", self.tokens({"client_id": r.json()["client_id"]}))

    def test_refresh_keeps_scope(self):
        r = self.http.post("/register", json=dict(redirect_uris=[CALLBACK], scope="read write",
                                                token_endpoint_auth_method="none"))
        self.assertEqual(r.status_code, 201)
        client = {"client_id": r.json()["client_id"]}
        tokens = self.exchange(client, self.code(client, scope="read write")).json()
        narrow = self.refresh(client, tokens, scope="read").json()
        self.assertEqual(narrow["scope"], "read")
        wide = self.refresh(client, narrow, scope="read write")
        self.assertEqual((wide.status_code, wide.json()["scope"]), (200, "read write"))

    def test_default_port_host(self):
        tokens = self.tokens(self.register())
        self.assertEqual(self.rpc(tokens, Host="mail.example:443").status_code, 200)
        self.assertEqual(self.http.get("/.well-known/oauth-authorization-server",
                                      headers={"Host": "mail.example:443"}).status_code, 200)

    def test_revoke(self):
        client = self.register()
        for field in ("access_token", "refresh_token"):
            tokens = self.tokens(client)
            r = self.http.post("/revoke", data=client | {"token": tokens[field]})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(self.rpc(tokens).status_code, 401)
            self.assertEqual(self.refresh(client, tokens).status_code, 400)

    def test_restart_and_password_change(self):
        client = self.register(method="client_secret_post")
        code = self.code(client)
        tokens = self.exchange(client, code).json()
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o600)
        contents = self.db.read_bytes()
        for value in (code, tokens["access_token"], tokens["refresh_token"], PASSWORD, ENV["DAUM_PASSWORD"]):
            self.assertNotIn(value.encode(), contents)
        for key in ("access_token", "refresh_token"):
            self.assertIn(hashlib.sha256(tokens[key].encode()).digest(), contents)
        self.start()
        self.assertEqual(self.rpc(tokens).status_code, 200)
        rotated = self.refresh(client, tokens).json()
        self.assertEqual(self.rpc(rotated).status_code, 200)
        os.environ["LOGIN_PASSWORD"] = PASSWORD + "!"
        self.start()
        self.assertEqual(self.rpc(rotated).status_code, 401)
        self.assertEqual(self.refresh(client, rotated).status_code, 400)
        self.assertEqual(self.login(self.begin(client), PASSWORD + "!").status_code, 303)

    def test_all_clients_in_use(self):
        with patch("remote.MAX_CLIENTS", 1):
            client = self.register()
            tokens = self.tokens(client)
            r = self.http.post("/register", json={"redirect_uris": [CALLBACK]})
            self.assertEqual(r.status_code, 400)
            self.assertEqual(self.rpc(tokens).status_code, 200)

    def test_expiration_and_limits(self):
        client = self.register()
        tokens = self.tokens(client)
        code = self.code(client)
        with patch("remote.MAX_LOGINS", 1), patch("remote.MAX_CLIENTS", 2):
            old = self.register()
            new = self.register()
            self.assertEqual(self.authorize(old).status_code, 400)
            pending = self.begin(new)
            self.assertIn("temporarily_unavailable", self.authorize(client).headers["location"])
            self.assertEqual(self.rpc(tokens).status_code, 200)
            with patch("remote.time") as clock:
                clock.monotonic.return_value = time.monotonic() + 601
                clock.time.return_value = time.time() + 301
                self.assertEqual(self.login(pending).status_code, 400)
                self.begin(client)
                self.assertEqual(self.exchange(client, code).status_code, 400)
                self.assertEqual(self.rpc(tokens).status_code, 200)
                clock.time.return_value = time.time() + 3601
                self.assertEqual(self.rpc(tokens).status_code, 401)
                clock.time.return_value = time.time() + 90 * 86400 + 1
                self.assertEqual(self.refresh(client, tokens).status_code, 400)
                self.register()
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM tokens").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
