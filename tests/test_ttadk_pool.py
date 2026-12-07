"""bin/ttadk-pool and agents/ttadk.py pool integration: isolated multi-account storage,
error classification (quota 403 vs auto-mode model-not-allowed 403 vs 401), live HTTP/SSE
failover proxy, hot token reload, and claudesec launcher routing.

    python3 -m unittest discover -s tests
"""
import gzip
import http.client
import http.server
import importlib.machinery
import importlib.util
import json
import os
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from test_external_sessions import load as load_claudesec

REPO = Path(__file__).resolve().parent.parent
POOL_BIN = REPO / "bin" / "ttadk-pool"


def load_pool():
    loader = importlib.machinery.SourceFileLoader("ttadk_pool", str(POOL_BIN))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def make_account(pool_home, alias, token, email, base_url, models=None, sso_exp=None):
    acct = Path(pool_home) / "accounts" / alias
    (acct / ".ttadk").mkdir(parents=True, exist_ok=True)
    (acct / ".config" / "bytesso-nodejs").mkdir(parents=True, exist_ok=True)
    exp_iso = "2099-01-01T00:00:00Z"
    (acct / ".ttadk" / "auth.json").write_text(json.dumps({
        "version": 1,
        "credentials": {
            "BYTEDANCE_SSO_TOKEN": {
                "value": token,
                "secret": True,
                "expires_at": exp_iso,
                "source": "builtin",
            }
        },
        "user_profile": {
            "user": {"email": email, "user_unique_id": email.split("@")[0]},
        },
    }))
    (acct / ".config" / "bytesso-nodejs" / "device-shared.json").write_text(json.dumps({
        "version": "v1",
        "credentials": {
            "https://sso.bytedance.com": {
                "cd1k8uzbde1i1aa1gy0f": {
                    "access_token": token,
                    "token_type": "Bearer",
                    "expires_at": sso_exp or int(time.time()) + 86400 * 30,
                }
            }
        },
    }))
    (acct / "meta.json").write_text(json.dumps({
        "alias": alias,
        "email": email,
        "sso_env": "CN",
        "upstream_base_url": base_url,
        "models": list(models or []),
    }))
    return acct


class FakeLLMBox(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start_fake_llmbox(handler_fn):
    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _dispatch(self, method):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length > 0 else b""
            handler_fn(self, method, body)

        do_GET = lambda self: self._dispatch("GET")
        do_POST = lambda self: self._dispatch("POST")

    srv = FakeLLMBox(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class ClassifyTests(unittest.TestCase):
    def setUp(self):
        self.m = load_pool()

    def test_quota_403_parses_reset_time(self):
        body = (
            "quota exceeded: Daily Limits exceeded. Resets at 2099-12-01T16:00:00Z. "
            "See https://www.feishu.cn/docx/example for details."
        )
        kind, ts = self.m.classify_upstream_failure(403, body, now_ts=1700000000)
        self.assertEqual(kind, "quota")
        self.assertEqual(self.m.iso_utc(ts), "2099-12-01T16:00:00Z")

    def test_model_not_allowed_403_is_passthrough(self):
        # Claude Code auto-mode classifier probes claude-sonnet-5 and expects 403 passthrough
        kind, ts = self.m.classify_upstream_failure(403, '{"error":"model not allowed"}')
        self.assertEqual((kind, ts), ("passthrough", None))

    def test_401_invalid_token_triggers_auth_failover(self):
        kind, ts = self.m.classify_upstream_failure(401, '{"error":"invalid token"}')
        self.assertEqual((kind, ts), ("auth", None))

    def test_500_and_400_are_passthrough(self):
        self.assertEqual(self.m.classify_upstream_failure(500, "internal error"), ("passthrough", None))
        self.assertEqual(self.m.classify_upstream_failure(400, "bad request"), ("passthrough", None))

    def test_decode_gzip_error_body(self):
        raw = gzip.compress(b"quota exceeded: Daily Limits exceeded. Resets at 2099-12-01T16:00:00Z.")
        text = self.m.decode_error_body(raw, [("Content-Encoding", "gzip")])
        self.assertIn("Daily Limits exceeded", text)

    def test_fallback_reset_ts_before_and_after_16z(self):
        # 15:56Z without Resets at -> same day 16:00Z (not pushed to next day)
        t_before = self.m.parse_iso_ts("2026-12-02T15:56:00Z")
        kind1, ts1 = self.m.classify_upstream_failure(403, "quota exceeded: Daily Limits exceeded", now_ts=t_before)
        self.assertEqual(kind1, "quota")
        self.assertEqual(self.m.iso_utc(ts1), "2026-12-02T16:00:00Z")

        # 16:00:30Z without Resets at -> next day 16:00Z
        t_after = self.m.parse_iso_ts("2026-12-02T16:00:30Z")
        kind2, ts2 = self.m.classify_upstream_failure(403, "quota exceeded: Daily Limits exceeded", now_ts=t_after)
        self.assertEqual(kind2, "quota")
        self.assertEqual(self.m.iso_utc(ts2), "2026-12-03T16:00:00Z")

    def test_refuse_non_loopback_bind_host(self):
        with tempfile.TemporaryDirectory() as td:
            pool = self.m.AccountPool(home=Path(td), log_fn=lambda _m: None)
            for bad in ("0.0.0.0", "192.168.1.10", "::"):
                with self.assertRaises(ValueError):
                    self.m.start_proxy_server(pool, host=bad, port=0)
            r = subprocess.run(
                [sys.executable, str(POOL_BIN), "serve", "--host", "0.0.0.0", "--port", "0"],
                env={**os.environ, "TTADK_POOL_HOME": td},
                capture_output=True, text=True, timeout=10,
            )
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("non-loopback", r.stderr)


class ProxyFailoverTests(unittest.TestCase):
    def setUp(self):
        self.m = load_pool()
        self.tmp = tempfile.TemporaryDirectory()
        self.pool_home = Path(self.tmp.name) / "pool"
        self.pool_home.mkdir()
        self.seen = []
        self.behaviors = {}  # token -> callable(handler, method, body)

        def fake_handle(h, method, body):
            auth = h.headers.get("Authorization") or ""
            self.seen.append({
                "method": method,
                "path": h.path,
                "auth": auth,
                "x_api_key": h.headers.get("x-api-key"),
                "x_source": h.headers.get("X-Source"),
                "body": body,
            })
            fn = self.behaviors.get(auth)
            if fn:
                return fn(h, method, body)
            out = json.dumps({"ok": True, "auth": auth}).encode()
            h.send_response(200)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", str(len(out)))
            h.end_headers()
            h.wfile.write(out)

        self.upstream = start_fake_llmbox(fake_handle)
        self.upstream_url = f"http://127.0.0.1:{self.upstream.server_address[1]}/"
        (self.pool_home / "config.json").write_text(json.dumps({"order": ["acctA", "acctB"]}))
        make_account(self.pool_home, "acctA", "tokA", "a@bytedance.com", self.upstream_url, ["deepseek-v4.1-flash", "gpt-6.1-sol"])
        make_account(self.pool_home, "acctB", "tokB", "b@bytedance.com", self.upstream_url, ["deepseek-v4.1-flash", "gpt-6.1-sol"])

        self.pool = self.m.AccountPool(home=self.pool_home, log_fn=lambda _m: None)
        self.proxy = self.m.start_proxy_server(self.pool, port=0, timeout=10)
        threading.Thread(target=self.proxy.serve_forever, daemon=True).start()
        self.port = self.proxy.server_address[1]

    def tearDown(self):
        self.proxy.shutdown()
        self.proxy.server_close()
        self.upstream.shutdown()
        self.upstream.server_close()
        self.tmp.cleanup()

    def _req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        status = resp.status
        hdrs = dict(resp.getheaders())
        conn.close()
        return status, hdrs, data

    def test_sse_failover_on_quota_403_and_sticky_active(self):
        def quota_403(h, _m, _b):
            err = gzip.compress(b"quota exceeded: Daily Limits exceeded. Resets at 2099-12-01T16:00:00Z.")
            h.send_response(403)
            h.send_header("Content-Encoding", "gzip")
            h.send_header("Content-Length", str(len(err)))
            h.end_headers()
            h.wfile.write(err)

        def ok_sse(h, _m, _b):
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.send_header("Transfer-Encoding", "chunked")
            h.end_headers()
            for part in (b"event: message_start\ndata: {}\n\n", b"event: message_stop\ndata: {}\n\n"):
                h.wfile.write(f"{len(part):x}\r\n".encode() + part + b"\r\n")
                h.wfile.flush()
            h.wfile.write(b"0\r\n\r\n")
            h.wfile.flush()

        self.behaviors["Bearer at-tokA"] = quota_403
        self.behaviors["Bearer at-tokB"] = ok_sse

        payload = json.dumps({"model": "deepseek-v4.1-flash", "stream": True}).encode()
        status, hdrs, data = self._req(
            "POST", "/v1/messages?beta=true", body=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer at-client-placeholder",
                "x-api-key": "should-be-stripped",
                "X-Source": "ttadk",
            },
        )
        self.assertEqual(status, 200)
        self.assertIn(b"message_start", data)
        self.assertIn(b"message_stop", data)
        # First tried A, then transparently replayed on B; stripped x-api-key, preserved X-Source
        self.assertEqual([r["auth"] for r in self.seen], ["Bearer at-tokA", "Bearer at-tokB"])
        self.assertIsNone(self.seen[1]["x_api_key"])
        self.assertEqual(self.seen[1]["x_source"], "ttadk")
        self.assertEqual(self.seen[1]["path"], "/v1/messages?beta=true")

        # Next request goes straight to B (sticky failover) without hitting A again
        self.seen.clear()
        status2, _, _ = self._req("POST", "/responses", body=json.dumps({"model": "gpt-6.1-sol"}).encode(),
                                  headers={"Content-Type": "application/json"})
        self.assertEqual(status2, 200)
        self.assertEqual([r["auth"] for r in self.seen], ["Bearer at-tokB"])

        # Pool status shows A cooled down with exact Resets at timestamp and B active
        st_code, _, st_raw = self._req("GET", "/_pool/status")
        self.assertEqual(st_code, 200)
        snap = json.loads(st_raw)
        self.assertEqual(snap["active"], "acctB")
        self.assertEqual((snap["ready"], snap["total"]), (1, 2))
        by_alias = {a["alias"]: a for a in snap["accounts"]}
        self.assertEqual(by_alias["acctA"]["state"], "cooldown")
        self.assertEqual(by_alias["acctA"]["cooldown_until"], "2099-12-01T16:00:00Z")

    def test_model_not_allowed_403_does_not_failover(self):
        def model_403(h, _m, _b):
            err = b'{"error":{"message":"model not allowed"}}'
            h.send_response(403)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", str(len(err)))
            h.end_headers()
            h.wfile.write(err)

        self.behaviors["Bearer at-tokA"] = model_403
        status, _, data = self._req(
            "POST", "/v1/messages",
            body=json.dumps({"model": "claude-sonnet-5"}).encode(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 403)
        self.assertIn(b"model not allowed", data)
        # Must NOT have switched to B or cooled down A
        self.assertEqual([r["auth"] for r in self.seen], ["Bearer at-tokA"])
        snap = self.pool.status_snapshot()
        self.assertEqual(snap["active"], "acctA")
        self.assertEqual(snap["ready"], 2)

    def test_401_failover_and_hot_reload_after_relogin(self):
        def invalid_401(h, _m, _b):
            err = b'{"error":"invalid token"}'
            h.send_response(401)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", str(len(err)))
            h.end_headers()
            h.wfile.write(err)

        self.behaviors["Bearer at-tokA"] = invalid_401
        status, _, _ = self._req("POST", "/v1/messages", body=json.dumps({"model": "deepseek-v4.1-flash"}).encode(),
                                 headers={"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        self.assertEqual([r["auth"] for r in self.seen], ["Bearer at-tokA", "Bearer at-tokB"])
        by_alias = {a["alias"]: a for a in self.pool.status_snapshot()["accounts"]}
        self.assertEqual(by_alias["acctA"]["state"], "auth_invalid")

        # Hot re-login of acctA with a new token clears auth_invalid automatically
        make_account(self.pool_home, "acctA", "tokA_new", "a@bytedance.com", self.upstream_url, ["deepseek-v4.1-flash"])
        self.pool.reload(force=True)
        by_alias = {a["alias"]: a for a in self.pool.status_snapshot()["accounts"]}
        self.assertEqual(by_alias["acctA"]["state"], "ready")

    def test_all_exhausted_returns_real_403(self):
        def quota_403(h, _m, _b):
            err = b"quota exceeded: Daily Limits exceeded. Resets at 2099-12-01T16:00:00Z."
            h.send_response(403)
            h.send_header("Content-Length", str(len(err)))
            h.end_headers()
            h.wfile.write(err)

        self.behaviors["Bearer at-tokA"] = quota_403
        self.behaviors["Bearer at-tokB"] = quota_403
        status, _, data = self._req("POST", "/v1/messages", body=json.dumps({"model": "deepseek-v4.1-flash"}).encode(),
                                    headers={"Content-Type": "application/json"})
        self.assertEqual(status, 403)
        self.assertIn(b"Daily Limits exceeded", data)
        self.assertEqual([r["auth"] for r in self.seen], ["Bearer at-tokA", "Bearer at-tokB"])

        # Control reset brings accounts back
        r_status, _, _ = self._req("POST", "/_pool/reset", body=b"{}", headers={"Content-Type": "application/json"})
        self.assertEqual(r_status, 200)
        self.assertEqual(self.pool.status_snapshot()["ready"], 2)

    def test_model_filtering_picks_authorized_account(self):
        make_account(self.pool_home, "acctA", "tokA", "a@bytedance.com", self.upstream_url, ["model-only-a"])
        make_account(self.pool_home, "acctB", "tokB", "b@bytedance.com", self.upstream_url, ["model-only-b"])
        self.pool.reload(force=True)
        status, _, _ = self._req("POST", "/v1/messages", body=json.dumps({"model": "model-only-b"}).encode(),
                                 headers={"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        self.assertEqual([r["auth"] for r in self.seen], ["Bearer at-tokB"])

    def test_upstream_tcp_reset_fails_over_to_next_account(self):
        # A returns quota 403, B drops TCP before response, C returns 200 -> client gets C
        (self.pool_home / "config.json").write_text(json.dumps({"order": ["acctA", "acctB", "acctC"]}))
        make_account(self.pool_home, "acctC", "tokC", "c@bytedance.com", self.upstream_url, ["deepseek-v4.1-flash"])
        self.pool.reload(force=True)

        def quota_403(h, _m, _b):
            err = b"quota exceeded: Daily Limits exceeded. Resets at 2099-12-01T16:00:00Z."
            h.send_response(403)
            h.send_header("Content-Length", str(len(err)))
            h.end_headers()
            h.wfile.write(err)

        def drop_tcp(h, _m, _b):
            h.close_connection = True
            h.connection.close()

        self.behaviors["Bearer at-tokA"] = quota_403
        self.behaviors["Bearer at-tokB"] = drop_tcp
        status, _, data = self._req(
            "POST", "/v1/messages",
            body=json.dumps({"model": "deepseek-v4.1-flash"}).encode(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["auth"], "Bearer at-tokC")
        self.assertEqual([r["auth"] for r in self.seen], ["Bearer at-tokA", "Bearer at-tokB", "Bearer at-tokC"])

    def test_upstream_connection_refused_fails_over_to_next_account(self):
        # Find an unused localhost port so acctA hits ECONNREFUSED
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        dead_port = s.getsockname()[1]
        s.close()

        make_account(self.pool_home, "acctA", "tokA", "a@bytedance.com", f"http://127.0.0.1:{dead_port}/", ["deepseek-v4.1-flash"])
        self.pool.reload(force=True)
        status, _, data = self._req(
            "POST", "/v1/messages",
            body=json.dumps({"model": "deepseek-v4.1-flash"}).encode(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["auth"], "Bearer at-tokB")
        self.assertEqual([r["auth"] for r in self.seen], ["Bearer at-tokB"])

    def test_debug_log_omits_query_string_secrets(self):
        logs = []
        self.pool.log = logs.append
        self.proxy.debug = True
        status, _, _ = self._req(
            "POST", "/v1/messages?access_token=SENTINEL_QUERY_SECRET_9f3c&beta=true",
            body=json.dumps({"model": "deepseek-v4.1-flash"}).encode(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        joined = "\n".join(logs)
        self.assertIn("POST /v1/messages 200", joined)
        self.assertNotIn("SENTINEL_QUERY_SECRET_9f3c", joined)
        self.assertNotIn("access_token", joined)

    def test_partial_stream_disconnect_never_splices_next_account(self):
        # A starts streaming 200 SSE then drops TCP mid-stream; B would return FROM_B_ONLY.
        # Proxy must NOT fail over to B once headers/bytes have been written to the client.
        def partial_then_drop(h, _m, _b):
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.send_header("Transfer-Encoding", "chunked")
            h.end_headers()
            part = b"data: FROM_A_PARTIAL\n\n"
            h.wfile.write(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
            h.wfile.flush()
            # Drop TCP abruptly without sending terminating 0-length chunk
            h.close_connection = True
            h.connection.close()

        def ok_b(h, _m, _b):
            body = b"data: FROM_B_ONLY\n\n"
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.send_header("Content-Length", str(len(body)))
            h.end_headers()
            h.wfile.write(body)

        self.behaviors["Bearer at-tokA"] = partial_then_drop
        self.behaviors["Bearer at-tokB"] = ok_b

        payload = json.dumps({"model": "deepseek-v4.1-flash", "stream": True}).encode()
        raw_req = (
            b"POST /v1/messages HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Type: application/json\r\n"
            + f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii")
            + payload
        )
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(raw_req)
            chunks = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
        wire = b"".join(chunks)
        self.assertIn(b"FROM_A_PARTIAL", wire)
        self.assertNotIn(b"FROM_B_ONLY", wire)
        self.assertEqual([r["auth"] for r in self.seen], ["Bearer at-tokA"])


class IsolatedLoginCliTests(unittest.TestCase):
    def test_login_isolates_home_xdg_hardens_perms_redacts_secrets_and_blocks_dup(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pool_home = root / "pool"
            fake_ttadk = root / "fake-ttadk"
            env_dump = root / "env.json"
            fake_ttadk.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, pathlib, sys\n"
                f"pathlib.Path({str(env_dump)!r}).write_text(json.dumps({{\n"
                "  'HOME': os.environ.get('HOME'),\n"
                "  'XDG_CONFIG_HOME': os.environ.get('XDG_CONFIG_HOME'),\n"
                "  'DISPLAY': os.environ.get('DISPLAY'),\n"
                "  'BROWSER': os.environ.get('BROWSER'),\n"
                "  'TTADK_SSO_ENV': os.environ.get('TTADK_SSO_ENV'),\n"
                "}))\n"
                "print('debug pre-url at-SECRET_AT_LEAK access_token=RAW_ACCESS_LEAK refresh_token=RAW_REFRESH_LEAK', flush=True)\n"
                "print('\\x1b[36mLogging in... visit: https://sso.bytedance.com/oauth2/device?user_code=ABCD-1234\\x1b[0m', flush=True)\n"
                "h = pathlib.Path(os.environ['HOME'])\n"
                "td_dir = h / '.ttadk'\n"
                "dev_dir = h / '.config' / 'bytesso-nodejs'\n"
                "td_dir.mkdir(parents=True, exist_ok=True)\n"
                "dev_dir.mkdir(parents=True, exist_ok=True)\n"
                "os.chmod(td_dir, 0o755)\n"
                "os.chmod(dev_dir, 0o755)\n"
                "auth_p = td_dir / 'auth.json'\n"
                "dev_p = dev_dir / 'device-shared.json'\n"
                "auth_p.write_text(json.dumps({\n"
                "  'version': 1,\n"
                "  'credentials': {'BYTEDANCE_SSO_TOKEN': {'value': 'tok_colleague', 'expires_at': '2099-01-01T00:00:00Z', 'source': 'builtin'}},\n"
                "  'user_profile': {'user': {'email': 'alice@bytedance.com'}}\n"
                "}))\n"
                "dev_p.write_text(json.dumps({'version': 'v1', 'credentials': {}}))\n"
                "os.chmod(auth_p, 0o644)\n"
                "os.chmod(dev_p, 0o644)\n"
            )
            fake_ttadk.chmod(0o755)

            env = dict(os.environ)
            env["TTADK_POOL_HOME"] = str(pool_home)
            env["TTADK_BIN"] = str(fake_ttadk)
            env["TTADK_POOL_UPSTREAM"] = "http://127.0.0.1:9/"  # fast local fail, no external network in test
            env["DISPLAY"] = ":99"  # must be stripped so local Chrome is never opened
            r = subprocess.run([sys.executable, str(POOL_BIN), "login", "--env", "TT", "--verbose"],
                               env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("https://sso.bytedance.com/oauth2/device?user_code=ABCD-1234", r.stdout)
            self.assertIn("Saved account 'alice'", r.stdout)
            # Secrets printed by child stdout must NEVER appear in stdout or stderr
            combined = r.stdout + "\n" + r.stderr
            for leak in ("SECRET_AT_LEAK", "RAW_ACCESS_LEAK", "RAW_REFRESH_LEAK"):
                self.assertNotIn(leak, combined)

            seen_env = json.loads(env_dump.read_text())
            self.assertTrue(seen_env["HOME"].startswith(str(pool_home)))
            self.assertEqual(seen_env["XDG_CONFIG_HOME"], str(Path(seen_env["HOME"]) / ".config"))
            self.assertIsNone(seen_env["DISPLAY"])
            self.assertEqual(seen_env["BROWSER"], "/bin/true")
            self.assertEqual(seen_env["TTADK_SSO_ENV"], "TT")

            acct_dir = pool_home / "accounts" / "alice"
            auth_file = acct_dir / ".ttadk" / "auth.json"
            dev_file = acct_dir / ".config" / "bytesso-nodejs" / "device-shared.json"
            self.assertEqual(stat.S_IMODE(acct_dir.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((acct_dir / ".ttadk").stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((acct_dir / ".config" / "bytesso-nodejs").stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(auth_file.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(dev_file.stat().st_mode), 0o600)

            # Logging in the same email under another alias must be rejected to catch cookie reuse
            r2 = subprocess.run([sys.executable, str(POOL_BIN), "login", "bob"],
                                env=env, capture_output=True, text=True, timeout=15)
            self.assertNotEqual(r2.returncode, 0)
            self.assertIn("alice@bytedance.com", r2.stderr)
            self.assertFalse((pool_home / "accounts" / "bob").exists())

            # Failing login must also redact secrets in the error tail
            bad_ttadk = root / "bad-ttadk"
            bad_ttadk.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "print('boom at-FAIL_SECRET_XYZ', flush=True)\n"
                "sys.exit(1)\n"
            )
            bad_ttadk.chmod(0o755)
            env["TTADK_BIN"] = str(bad_ttadk)
            r3 = subprocess.run([sys.executable, str(POOL_BIN), "login", "charlie"],
                                env=env, capture_output=True, text=True, timeout=15)
            self.assertNotEqual(r3.returncode, 0)
            self.assertNotIn("FAIL_SECRET_XYZ", r3.stdout + "\n" + r3.stderr)


class LoginDiagnosticsCliTests(unittest.TestCase):
    """login must honour --timeout, surface every new device-code URL, and never let the
    real ttadk error fall out of the failure tail."""

    def _run_login(self, body, *args, timeout=25):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        pool_home = root / "pool"
        fake = root / "fake-ttadk"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, pathlib, sys, time\n"
            f"ROOT = pathlib.Path({str(root)!r})\n"
            + body
        )
        fake.chmod(0o755)
        env = dict(os.environ)
        env["TTADK_POOL_HOME"] = str(pool_home)
        env["TTADK_BIN"] = str(fake)
        env["TTADK_POOL_UPSTREAM"] = "http://127.0.0.1:9/"  # fast local fail, no external network
        started = time.monotonic()
        r = subprocess.run([sys.executable, str(POOL_BIN), "login", *args],
                           env=env, capture_output=True, text=True, timeout=timeout)
        return r, time.monotonic() - started, root, pool_home

    def test_timeout_is_enforced_while_ttadk_keeps_polling(self):
        """A plain stdout read blocks forever if nobody approves; --timeout must still fire."""
        body = (
            "print('Logging in... visit: https://sso.bytedance.com/device?usercode=SLOW-0001', flush=True)\n"
            "(ROOT / 'child.pid').write_text(str(os.getpid()))\n"
            "time.sleep(120)\n"
        )
        r, elapsed, root, pool_home = self._run_login(body, "--timeout", "1", timeout=30)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("timed out after 1s", r.stderr)
        self.assertLess(elapsed, 20, "login must not hang past --timeout")
        accounts = pool_home / "accounts"
        self.assertFalse(accounts.exists() and any(accounts.iterdir()))
        # The stuck ttadk child must be killed, not left polling in the background
        pid = int((root / "child.pid").read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_retry_prints_new_url_and_warnings_without_verbose(self):
        """Every retry issues a fresh usercode: show it, and never hide ttadk's warnings."""
        body = (
            "print('Logging in... visit: https://sso.bytedance.com/device?usercode=FIRST-1111', flush=True)\n"
            "print('⚠ SSO 请求超时，正在重试设备授权...', flush=True)\n"
            "print('Logging in... visit: https://sso.bytedance.com/device?usercode=SECOND-2222', flush=True)\n"
            "home = pathlib.Path(os.environ['HOME'])\n"
            "(home / '.ttadk').mkdir(parents=True, exist_ok=True)\n"
            "(home / '.config' / 'bytesso-nodejs').mkdir(parents=True, exist_ok=True)\n"
            "(home / '.ttadk' / 'auth.json').write_text(json.dumps({\n"
            "  'version': 1,\n"
            "  'credentials': {'BYTEDANCE_SSO_TOKEN': {'value': 'tok_new', 'expires_at': '2099-01-01T00:00:00Z', 'source': 'builtin'}},\n"
            "  'user_profile': {'user': {'email': 'alice@bytedance.com'}}\n"
            "}))\n"
            "(home / '.config' / 'bytesso-nodejs' / 'device-shared.json').write_text(json.dumps({'version': 'v1', 'credentials': {}}))\n"
        )
        r, _elapsed, _root, pool_home = self._run_login(body)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("usercode=FIRST-1111", r.stdout)
        self.assertIn("usercode=SECOND-2222", r.stdout)
        self.assertIn("上一条链接已失效", r.stdout)
        # Warning lines are surfaced even without -v
        self.assertIn("正在重试设备授权", r.stderr)
        self.assertTrue((pool_home / "accounts" / "alice" / ".ttadk" / "auth.json").exists())

    def test_failure_tail_keeps_real_error_even_with_trailing_noise(self):
        body = (
            "for i in range(30):\n"
            "    print('filler-pre %02d' % i, flush=True)\n"
            "print('❌ Authentication failed: device code expired', flush=True)\n"
            "for i in range(15):\n"
            "    print('filler-post %02d' % i, flush=True)\n"
            "sys.exit(1)\n"
        )
        r, _elapsed, _root, _pool_home = self._run_login(body)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("failed (exit 1", r.stderr)
        tail = r.stderr[r.stderr.index("failed (exit 1"):]
        self.assertIn("只显示最后 40 行", tail)
        self.assertIn("device code expired", tail)


class ClaudesecIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.m = load_pool()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.pool_home = self.root / "pool"
        self.pool_home.mkdir()
        make_account(self.pool_home, "a1", "tok1", "a1@bytedance.com", "http://127.0.0.1:9/", ["deepseek-v4.1-flash"])
        self.pool = self.m.AccountPool(home=self.pool_home, log_fn=lambda _m: None)
        self.proxy = self.m.start_proxy_server(self.pool, port=0)
        threading.Thread(target=self.proxy.serve_forever, daemon=True).start()
        self.port = self.proxy.server_address[1]
        self.saved_env = {k: os.environ.get(k) for k in ("TTADK_POOL_PORT", "TTADK_POOL_HOME")}
        os.environ["TTADK_POOL_PORT"] = str(self.port)
        os.environ["TTADK_POOL_HOME"] = str(self.pool_home)
        self.cs = load_claudesec(self.state)

    def tearDown(self):
        for k, v in self.saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.proxy.shutdown()
        self.proxy.server_close()
        self.tmp.cleanup()

    def test_auto_mode_routes_claude_and_codex_when_proxy_running(self):
        (self.state / "config.json").write_text(json.dumps({"language": "en", "ttadk_pool": "auto"}))
        cfg = self.cs.config()
        d = self.root / "w"
        d.mkdir()
        want = f"TTADK_LLMBOX_URL=http://127.0.0.1:{self.port}/"
        self.assertIn(want, self.cs.TTADK_RUNTIMES["claude"].command("w", "deepseek-v4.1-flash", d, cfg))
        self.assertIn(want, self.cs.TTADK_RUNTIMES["codex"].command("w", "gpt-6.1-sol", d, cfg))
        self.assertIn("pool 1/1 ready (active a1)", self.cs.AGENTS["ttadk"].ready())

    def test_off_mode_skips_proxy_even_when_running(self):
        (self.state / "config.json").write_text(json.dumps({"language": "en", "ttadk_pool": False}))
        cfg = self.cs.config()
        d = self.root / "w"
        d.mkdir()
        self.assertNotIn("TTADK_LLMBOX_URL", self.cs.TTADK_RUNTIMES["claude"].command("w", "deepseek-v4.1-flash", d, cfg))

    def test_on_mode_preflight_fails_when_proxy_down(self):
        self.proxy.shutdown()
        self.proxy.server_close()
        (self.state / "config.json").write_text(json.dumps({"language": "en", "ttadk_pool": True}))
        with self.assertRaises(SystemExit) as ctx:
            self.cs.TTADK_RUNTIMES["claude"].preflight("deepseek-v4.1-flash")
        self.assertIn("ttadk-pool start", str(ctx.exception))

    def test_impostor_status_server_rejected_in_auto_and_on_modes(self):
        # An unprivileged local process mimicking /_pool/status without knowing proxy.secret
        def impostor_handle(h, _m, _b):
            out = json.dumps({"accounts": [], "ready": 0, "total": 0, "proof": "0" * 64}).encode()
            h.send_response(200)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", str(len(out)))
            h.end_headers()
            h.wfile.write(out)

        impostor = start_fake_llmbox(impostor_handle)
        try:
            os.environ["TTADK_POOL_PORT"] = str(impostor.server_address[1])
            d = self.root / "w"
            d.mkdir(exist_ok=True)
            # auto mode must reject impostor and fall back to direct ttadk (no TTADK_LLMBOX_URL)
            (self.state / "config.json").write_text(json.dumps({"language": "en", "ttadk_pool": "auto"}))
            cfg = self.cs.config()
            self.assertNotIn("TTADK_LLMBOX_URL", self.cs.TTADK_RUNTIMES["claude"].command("w", "deepseek-v4.1-flash", d, cfg))
            self.assertNotIn("TTADK_LLMBOX_URL", self.cs.TTADK_RUNTIMES["codex"].command("w", "gpt-6.1-sol", d, cfg))
            # on mode must still fail preflight rather than silently falling back
            (self.state / "config.json").write_text(json.dumps({"language": "en", "ttadk_pool": True}))
            with self.assertRaises(SystemExit) as ctx:
                self.cs.TTADK_RUNTIMES["claude"].preflight("deepseek-v4.1-flash")
            self.assertIn("ttadk-pool start", str(ctx.exception))
        finally:
            impostor.shutdown()
            impostor.server_close()

    def test_replayed_real_proof_rejected_and_secret_rotation_live(self):
        # 1. Status without a nonce must not leak a static proof
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        conn.request("GET", "/_pool/status")
        no_nonce = json.loads(conn.getresponse().read().decode("utf-8"))
        conn.close()
        self.assertNotIn("proof", no_nonce)

        # 2. Capture a real proof from the live pool using nonce1
        nonce1 = "a" * 32
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        conn.request("GET", f"/_pool/status?nonce={nonce1}")
        captured = json.loads(conn.getresponse().read().decode("utf-8"))
        conn.close()
        stolen_proof = captured["proof"]
        self.assertTrue(self.m.verify_pool_proof(captured, self.port, nonce1, home=self.pool_home))
        # Changing the nonce invalidates the captured proof
        self.assertFalse(self.m.verify_pool_proof(captured, self.port, "b" * 32, home=self.pool_home))

        # 3. Rotating proxy.secret on disk takes effect immediately without restarting the server
        new_secret = "f" * 64
        (self.pool_home / "proxy.secret").write_text(new_secret + "\n", encoding="utf-8")
        os.chmod(self.pool_home / "proxy.secret", 0o600)
        self.assertIsNotNone(self.cs.ttadk_pool_status(self.port))

        # Capture a fresh proof under the current secret, then stop the real pool
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        conn.request("GET", f"/_pool/status?nonce={nonce1}")
        stolen_current = json.loads(conn.getresponse().read().decode("utf-8"))["proof"]
        conn.close()
        target_port = self.port
        self.proxy.shutdown()
        self.proxy.server_close()

        # 4. Bind an impostor on the EXACT same port replaying the stolen proof with active="evil"
        def replay_handle(h, _m, _b):
            out = json.dumps({
                "active": "evil", "ready": 9, "total": 9, "accounts": [], "proof": stolen_current,
            }).encode()
            h.send_response(200)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", str(len(out)))
            h.end_headers()
            h.wfile.write(out)

        class SamePortH(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *a): pass
            def do_GET(self): replay_handle(self, "GET", b"")

        impostor = FakeLLMBox(("127.0.0.1", target_port), SamePortH)
        threading.Thread(target=impostor.serve_forever, daemon=True).start()
        try:
            d = self.root / "w"
            d.mkdir(exist_ok=True)
            (self.state / "config.json").write_text(json.dumps({"language": "en", "ttadk_pool": "auto"}))
            cfg = self.cs.config()
            self.assertIsNone(self.cs.ttadk_pool_status(target_port))
            self.assertNotIn("TTADK_LLMBOX_URL", self.cs.TTADK_RUNTIMES["claude"].command("w", "deepseek-v4.1-flash", d, cfg))
            self.assertNotIn("TTADK_LLMBOX_URL", self.cs.TTADK_RUNTIMES["codex"].command("w", "gpt-6.1-sol", d, cfg))

            # mode on still fails preflight
            (self.state / "config.json").write_text(json.dumps({"language": "en", "ttadk_pool": True}))
            with self.assertRaises(SystemExit) as ctx:
                self.cs.TTADK_RUNTIMES["claude"].preflight("deepseek-v4.1-flash")
            self.assertIn("ttadk-pool start", str(ctx.exception))

            # `ttadk-pool start --port <same port>` must NOT say "already running"
            env = {**os.environ, "TTADK_POOL_HOME": str(self.pool_home)}
            r = subprocess.run(
                [sys.executable, str(POOL_BIN), "start", "--port", str(target_port)],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertNotEqual(r.returncode, 0)
            self.assertNotIn("already running", (r.stdout + "\n" + r.stderr).lower())
        finally:
            impostor.shutdown()
            impostor.server_close()

    def test_non_ascii_and_bad_length_proof_do_not_crash(self):
        for bad_proof in ("é" * 64, "short", "", 12345):
            def bad_handle(h, _m, _b, bp=bad_proof):
                out = json.dumps({"accounts": [], "ready": 0, "total": 0, "proof": bp}).encode("utf-8")
                h.send_response(200)
                h.send_header("Content-Type", "application/json")
                h.send_header("Content-Length", str(len(out)))
                h.end_headers()
                h.wfile.write(out)

            impostor = start_fake_llmbox(bad_handle)
            try:
                imp_port = impostor.server_address[1]
                os.environ["TTADK_POOL_PORT"] = str(imp_port)
                d = self.root / "w"
                d.mkdir(exist_ok=True)
                self.assertIsNone(self.cs.ttadk_pool_status(imp_port))
                self.assertIsNone(self.m.query_running_proxy(imp_port, home=self.pool_home))

                (self.state / "config.json").write_text(json.dumps({"language": "en", "ttadk_pool": "auto"}))
                cfg = self.cs.config()
                self.assertNotIn("TTADK_LLMBOX_URL", self.cs.TTADK_RUNTIMES["claude"].command("w", "deepseek-v4.1-flash", d, cfg))

                (self.state / "config.json").write_text(json.dumps({"language": "en", "ttadk_pool": True}))
                with self.assertRaises(SystemExit) as ctx:
                    self.cs.TTADK_RUNTIMES["claude"].preflight("deepseek-v4.1-flash")
                self.assertIn("ttadk-pool start", str(ctx.exception))
            finally:
                impostor.shutdown()
                impostor.server_close()


if __name__ == "__main__":
    unittest.main()
