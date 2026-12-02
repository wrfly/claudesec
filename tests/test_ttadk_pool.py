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
import socketserver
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


class IsolatedLoginCliTests(unittest.TestCase):
    def test_login_isolates_home_xdg_suppresses_browser_and_blocks_duplicate_email(self):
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
                "print('\\x1b[36mLogging in... visit: https://sso.bytedance.com/oauth2/device?user_code=ABCD-1234\\x1b[0m', flush=True)\n"
                "h = pathlib.Path(os.environ['HOME'])\n"
                "(h / '.ttadk').mkdir(parents=True, exist_ok=True)\n"
                "(h / '.ttadk' / 'auth.json').write_text(json.dumps({\n"
                "  'version': 1,\n"
                "  'credentials': {'BYTEDANCE_SSO_TOKEN': {'value': 'tok_colleague', 'expires_at': '2099-01-01T00:00:00Z', 'source': 'builtin'}},\n"
                "  'user_profile': {'user': {'email': 'alice@bytedance.com'}}\n"
                "}))\n"
            )
            fake_ttadk.chmod(0o755)

            env = dict(os.environ)
            env["TTADK_POOL_HOME"] = str(pool_home)
            env["TTADK_BIN"] = str(fake_ttadk)
            env["TTADK_POOL_UPSTREAM"] = "http://127.0.0.1:9/"  # fast local fail, no external network in test
            env["DISPLAY"] = ":99"  # must be stripped so local Chrome is never opened
            r = subprocess.run([sys.executable, str(POOL_BIN), "login", "--env", "TT"],
                               env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("https://sso.bytedance.com/oauth2/device?user_code=ABCD-1234", r.stdout)
            self.assertIn("Saved account 'alice'", r.stdout)

            seen_env = json.loads(env_dump.read_text())
            self.assertTrue(seen_env["HOME"].startswith(str(pool_home)))
            self.assertEqual(seen_env["XDG_CONFIG_HOME"], str(Path(seen_env["HOME"]) / ".config"))
            self.assertIsNone(seen_env["DISPLAY"])
            self.assertEqual(seen_env["BROWSER"], "/bin/true")
            self.assertEqual(seen_env["TTADK_SSO_ENV"], "TT")
            self.assertTrue((pool_home / "accounts" / "alice" / ".ttadk" / "auth.json").exists())

            # Logging in the same email under another alias must be rejected to catch cookie reuse
            r2 = subprocess.run([sys.executable, str(POOL_BIN), "login", "bob"],
                                env=env, capture_output=True, text=True, timeout=15)
            self.assertNotEqual(r2.returncode, 0)
            self.assertIn("alice@bytedance.com", r2.stderr)
            self.assertFalse((pool_home / "accounts" / "bob").exists())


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
        self.saved_env = os.environ.get("TTADK_POOL_PORT")
        os.environ["TTADK_POOL_PORT"] = str(self.port)
        self.cs = load_claudesec(self.state)

    def tearDown(self):
        if self.saved_env is None:
            os.environ.pop("TTADK_POOL_PORT", None)
        else:
            os.environ["TTADK_POOL_PORT"] = self.saved_env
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


if __name__ == "__main__":
    unittest.main()
