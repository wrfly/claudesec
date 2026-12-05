"""Remote worker event bridge: local UDS RPC server, SSH -R reverse UDS tunnel,
and self-contained remote Python 3 stdlib `claudesec` shim.

Security model:
- Each remote worker gets its own local Unix domain socket under
  `~/.claudesec/remote-bridge/<worker>.sock` (dir 0700, sock 0600) and a
  per-worker random bearer token (`secrets.token_urlsafe(32)`).
- The socket is reverse-forwarded to `~/.claudesec-remote/<worker>/bridge.sock`
  (dir 0700) via `ssh -R`, never binding any TCP port on 127.0.0.1.
- The local RPC server enforces constant-time token verification, binds the
  worker identity to the socket (remote callers cannot impersonate another
  worker), and whitelists ONLY `report`, `hook` (only `agent-start`,
  `agent-prompt`, `agent-stop`, `agent-exit`), and `watch_wait`. No arbitrary
  command execution is ever exposed.
"""
from __future__ import annotations

import contextlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import select
import shlex
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Mapping, Optional

ALLOWED_METHODS = frozenset({"report", "hook", "watch_wait"})
ALLOWED_HOOK_EVENTS = frozenset({"agent-start", "agent-prompt", "agent-stop", "agent-exit"})
MAX_REQUEST_BYTES = 2 * 1024 * 1024  # 2 MiB hard cap per RPC request
WORKER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
DEFAULT_MAX_CONNECTIONS = 32
DEFAULT_READ_TIMEOUT = 10.0


def validate_worker_name(worker: str) -> str:
    """Ensure `worker` is a safe single path component (no traversal, slashes, or special chars)."""
    s = str(worker or "")
    if not WORKER_NAME_RE.match(s):
        raise ValueError(f"invalid worker name {worker!r}: must match {WORKER_NAME_RE.pattern}")
    return s


def _write_secret_file(path: Path, content: str, mode: int = 0o600) -> None:
    """Atomically write a secret file with `mode` from creation (no umask race window)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with contextlib.suppress(OSError):
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def bridge_dir(home: Path) -> Path:
    d = Path(home) / "remote-bridge"
    d.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(d, 0o700)
    return d


def bridge_socket_path(home: Path, worker: str) -> Path:
    return bridge_dir(home) / f"{validate_worker_name(worker)}.sock"


def bridge_token_path(home: Path, worker: str) -> Path:
    return bridge_dir(home) / f"{validate_worker_name(worker)}.token"


def bridge_pid_path(home: Path, worker: str) -> Path:
    return bridge_dir(home) / f"{validate_worker_name(worker)}.pid"


def bridge_tunnel_pid_path(home: Path, worker: str) -> Path:
    return bridge_dir(home) / f"{validate_worker_name(worker)}.tunnel.pid"


def ensure_bridge_token(home: Path, worker: str, *, rotate: bool = False) -> str:
    validate_worker_name(worker)
    p = bridge_token_path(home, worker)
    if not rotate and p.exists():
        existing = p.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    token = secrets.token_urlsafe(32)
    _write_secret_file(p, token + "\n", mode=0o600)
    return token


def _subprocess_dispatch(
    home: Path,
    claudesec_bin: Path,
    worker: str,
    method: str,
    params: Mapping[str, Any],
    conn: Optional[socket.socket] = None,
    proc_tracker: Optional[tuple[set[subprocess.Popen[Any]], threading.Lock, threading.Event]] = None,
) -> dict[str, Any]:
    """Execute a whitelisted RPC against the local `claudesec` CLI."""
    env = dict(os.environ)
    env["CLAUDESEC_HOME"] = str(home)
    env["CLAUDESEC_WORKER"] = worker
    # Strip host-local tmux & agy conversation vars so remote RPCs never inherit local session identity.
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    env.pop("ANTIGRAVITY_CONVERSATION_ID", None)

    stdin_data: Optional[str] = None
    timeout: Optional[float] = 60.0

    if method == "report":
        text = str(params.get("text") or "")
        argv = [sys.executable, str(claudesec_bin), "report", worker]
        stdin_data = text
        conv = params.get("conv")
        if conv:
            env["ANTIGRAVITY_CONVERSATION_ID"] = str(conv)
    elif method == "hook":
        event = str(params.get("event") or "").strip()
        if event not in ALLOWED_HOOK_EVENTS:
            return {"ok": False, "error": f"hook event not allowed: {event!r}"}
        if event == "agent-exit":
            argv = [sys.executable, str(claudesec_bin), "hook", "agent-exit", worker]
            rc_val = params.get("rc")
            if rc_val is not None:
                env["CLAUDESEC_RC"] = str(rc_val)
        else:
            protocol = str(params.get("protocol") or "agy").strip()
            if not protocol or not all(c.isalnum() or c in "-_" for c in protocol):
                return {"ok": False, "error": f"invalid protocol: {protocol!r}"}
            argv = [sys.executable, str(claudesec_bin), "hook", event, protocol]
            stdin_data = str(params.get("stdin") or "")
    elif method == "watch_wait":
        argv = [sys.executable, str(claudesec_bin), "watch"]
        req_timeout = params.get("timeout")
        if req_timeout is not None:
            t = max(1, min(int(req_timeout), 86400))
            argv += ["--timeout", str(t)]
            timeout = t + 30.0
        else:
            timeout = None
        if params.get("once"):
            argv.append("--once")
        if params.get("batch"):
            argv.append("--batch")
        if params.get("coalesce_ms") is not None:
            argv += ["--coalesce-ms", str(max(0, int(params["coalesce_ms"])))]
        conv = params.get("conv")
        if conv:
            env["ANTIGRAVITY_CONVERSATION_ID"] = str(conv)
    else:
        return {"ok": False, "error": f"method not allowed: {method!r}"}

    if method == "watch_wait" and conn is not None:
        return _run_watch_interruptible(argv, env, conn, timeout=timeout, proc_tracker=proc_tracker)

    try:
        proc = subprocess.run(
            argv,
            input=stdin_data,
            stdin=None if stdin_data is not None else subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
        )
        return {
            "ok": True,
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "local command timed out", "returncode": 124}
    except OSError as exc:
        return {"ok": False, "error": f"local execution failed: {exc}", "returncode": 1}


def _terminate_proc(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    with contextlib.suppress(OSError):
        proc.terminate()
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=3)
    if proc.poll() is None:
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=2)


def _run_watch_interruptible(
    argv: list[str],
    env: dict[str, str],
    conn: socket.socket,
    *,
    timeout: Optional[float] = None,
    proc_tracker: Optional[tuple[set[subprocess.Popen[Any]], threading.Lock, threading.Event]] = None,
) -> dict[str, Any]:
    """Run local `claudesec watch` and terminate it promptly if the remote peer disconnects or server stops."""
    if proc_tracker is not None and proc_tracker[2].is_set():
        return {"ok": False, "error": "bridge stopping", "returncode": 1}
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    if proc_tracker is not None:
        with proc_tracker[1]:
            proc_tracker[0].add(proc)
    deadline = (time.monotonic() + timeout) if timeout is not None else None
    try:
        while proc.poll() is None:
            if proc_tracker is not None and proc_tracker[2].is_set():
                _terminate_proc(proc)
                return {"ok": False, "error": "bridge stopping", "returncode": 1}
            if deadline is not None and time.monotonic() >= deadline:
                _terminate_proc(proc)
                return {"ok": False, "error": "watch timed out", "returncode": 124}
            # Detect client disconnect (EOF on socket); consume any unexpected trailing bytes
            # so a noisy client cannot trigger a 100% CPU MSG_PEEK spin loop.
            try:
                rlist, _, _ = select.select([conn], [], [], 0.25)
                if rlist:
                    chunk = conn.recv(64)
                    if chunk == b"":
                        _terminate_proc(proc)
                        return {"ok": False, "error": "client disconnected", "returncode": 1}
            except OSError:
                _terminate_proc(proc)
                return {"ok": False, "error": "client disconnected", "returncode": 1}
        out, err = proc.communicate(timeout=5)
        return {
            "ok": True,
            "returncode": proc.returncode,
            "stdout": out,
            "stderr": err,
        }
    finally:
        _terminate_proc(proc)
        if proc_tracker is not None:
            with proc_tracker[1]:
                proc_tracker[0].discard(proc)


class _ThreadingUnixStreamServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


class RemoteBridgeServer:
    """Per-worker local UDS RPC server receiving forwarded events from a remote host."""

    def __init__(
        self,
        worker: str,
        socket_path: Path,
        token: str,
        *,
        home: Optional[Path] = None,
        claudesec_bin: Optional[Path] = None,
        dispatch: Optional[Callable[[str, str, Mapping[str, Any]], dict[str, Any]]] = None,
        max_connections: int = DEFAULT_MAX_CONNECTIONS,
        read_timeout: float = DEFAULT_READ_TIMEOUT,
    ):
        self.worker = validate_worker_name(worker)
        self.socket_path = Path(socket_path)
        self.token = str(token)
        self.home = Path(home) if home is not None else self.socket_path.parent.parent
        self.claudesec_bin = Path(claudesec_bin) if claudesec_bin is not None else None
        self._custom_dispatch = dispatch
        self.max_connections = max(1, int(max_connections))
        self.read_timeout = float(read_timeout)
        self._conn_sem = threading.BoundedSemaphore(self.max_connections)
        self._active_procs: set[subprocess.Popen[Any]] = set()
        self._procs_lock = threading.Lock()
        self._stopping = threading.Event()
        self._server: Optional[_ThreadingUnixStreamServer] = None
        self._thread: Optional[threading.Thread] = None

    def handle_rpc(
        self,
        req: Any,
        conn: Optional[socket.socket] = None,
    ) -> dict[str, Any]:
        if not isinstance(req, dict):
            return {"ok": False, "error": "invalid request payload"}
        tok = req.get("token")
        if not isinstance(tok, str) or not hmac.compare_digest(tok, self.token):
            return {"ok": False, "error": "unauthorized"}
        method = req.get("method")
        if not isinstance(method, str) or method not in ALLOWED_METHODS:
            return {"ok": False, "error": f"method not allowed: {method!r}"}
        params = req.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return {"ok": False, "error": "params must be an object"}
        # Enforce worker binding: if caller specifies a worker name, it must match this bridge.
        claimed = params.get("name")
        if claimed is not None and str(claimed) != self.worker:
            return {"ok": False, "error": f"worker mismatch: expected {self.worker!r}"}
        if method == "hook":
            ev = str(params.get("event") or "").strip()
            if ev not in ALLOWED_HOOK_EVENTS:
                return {"ok": False, "error": f"hook event not allowed: {ev!r}"}

        if self._custom_dispatch is not None:
            return self._custom_dispatch(self.worker, method, params)
        if self.claudesec_bin is None:
            return {"ok": False, "error": "claudesec_bin not configured"}
        tracker = (self._active_procs, self._procs_lock, self._stopping)
        return _subprocess_dispatch(
            self.home, self.claudesec_bin, self.worker, method, params, conn=conn, proc_tracker=tracker
        )

    def _make_handler(self):
        bridge = self

        class _Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                if not bridge._conn_sem.acquire(blocking=False):
                    resp = {"ok": False, "error": "too many concurrent connections"}
                    with contextlib.suppress(OSError):
                        self.wfile.write((json.dumps(resp) + "\n").encode("utf-8"))
                        self.wfile.flush()
                    return
                try:
                    self.connection.settimeout(bridge.read_timeout)
                    try:
                        raw = self.rfile.readline(MAX_REQUEST_BYTES + 1)
                    except socket.timeout:
                        resp = {"ok": False, "error": "request read timeout"}
                    else:
                        if not raw:
                            return
                        if len(raw) > MAX_REQUEST_BYTES:
                            resp = {"ok": False, "error": "request too large"}
                        else:
                            try:
                                req = json.loads(raw.decode("utf-8"))
                            except (UnicodeDecodeError, ValueError):
                                resp = {"ok": False, "error": "malformed json"}
                            else:
                                # Clear read timeout before potentially long-blocking `watch_wait`.
                                self.connection.settimeout(None)
                                try:
                                    resp = bridge.handle_rpc(req, conn=self.connection)
                                except Exception as exc:
                                    resp = {"ok": False, "error": f"internal error: {exc}"}
                    payload = (json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8")
                    with contextlib.suppress(OSError):
                        self.wfile.write(payload)
                        self.wfile.flush()
                finally:
                    bridge._conn_sem.release()

        return _Handler

    def start(self, *, background: bool = True) -> None:
        self._stopping.clear()
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(self.socket_path.parent, 0o700)
        if self.socket_path.exists():
            with contextlib.suppress(OSError):
                self.socket_path.unlink()
        old_umask = os.umask(0o077)
        try:
            self._server = _ThreadingUnixStreamServer(str(self.socket_path), self._make_handler())
        finally:
            os.umask(old_umask)
        with contextlib.suppress(OSError):
            os.chmod(self.socket_path, 0o600)
        if background:
            self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
            self._thread.start()
        else:
            try:
                self._server.serve_forever()
            finally:
                self.stop()

    def stop(self) -> None:
        self._stopping.set()
        with self._procs_lock:
            procs = list(self._active_procs)
        for p in procs:
            _terminate_proc(p)
        if self._server is not None:
            with contextlib.suppress(Exception):
                self._server.shutdown()
            with contextlib.suppress(Exception):
                self._server.server_close()
            self._server = None
        if self._thread is not None:
            with contextlib.suppress(Exception):
                self._thread.join(timeout=2.0)
            self._thread = None
        with contextlib.suppress(OSError):
            self.socket_path.unlink(missing_ok=True)


# ---------- Self-contained remote Python 3 stdlib shim ----------

REMOTE_SHIM_SCRIPT = r'''#!/usr/bin/env python3
"""Lightweight remote claudesec shim (Python 3 stdlib only).

Forwards `report`, `watch`, and `hook agent-start|agent-prompt|agent-stop|agent-exit`
over the SSH `-R` forwarded private Unix domain socket back to the local claudesec host.
"""
import argparse
import json
import os
from pathlib import Path
import socket
import sys


def _resolve_worker(explicit=None):
    return explicit or os.environ.get("CLAUDESEC_WORKER") or ""


def _resolve_socket(worker):
    sock = os.environ.get("CLAUDESEC_BRIDGE_SOCK")
    if sock:
        return sock
    if worker:
        return str(Path.home() / ".claudesec-remote" / worker / "bridge.sock")
    return ""


def _resolve_token(worker):
    tok = os.environ.get("CLAUDESEC_BRIDGE_TOKEN")
    if tok:
        return tok.strip()
    if worker:
        p = Path.home() / ".claudesec-remote" / worker / "token"
        if p.is_file():
            return p.read_text(encoding="utf-8").strip()
    return ""


def _rpc(sock_path, token, method, params, timeout=None):
    if not sock_path:
        sys.stderr.write("claudesec-shim: CLAUDESEC_BRIDGE_SOCK not set and worker unknown\n")
        return 1
    if not token:
        sys.stderr.write("claudesec-shim: CLAUDESEC_BRIDGE_TOKEN not set\n")
        return 1
    req = json.dumps({"token": token, "method": method, "params": params}, ensure_ascii=False) + "\n"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    if timeout is not None:
        s.settimeout(timeout)
    try:
        s.connect(sock_path)
        s.sendall(req.encode("utf-8"))
        buf = bytearray()
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if b"\n" in chunk:
                break
    except OSError as exc:
        sys.stderr.write(f"claudesec-shim: bridge connection failed ({sock_path}): {exc}\n")
        return 1
    finally:
        try:
            s.close()
        except OSError:
            pass
    if not buf:
        sys.stderr.write("claudesec-shim: empty response from bridge\n")
        return 1
    try:
        resp = json.loads(buf.decode("utf-8"))
    except ValueError as exc:
        sys.stderr.write(f"claudesec-shim: invalid bridge response: {exc}\n")
        return 1
    if not resp.get("ok"):
        sys.stderr.write(f"claudesec-shim: {resp.get('error', 'unknown error')}\n")
        return int(resp.get("returncode", 1) or 1)
    out = resp.get("stdout") or ""
    err = resp.get("stderr") or ""
    if out:
        sys.stdout.write(out)
        sys.stdout.flush()
    if err:
        sys.stderr.write(err)
        sys.stderr.flush()
    return int(resp.get("returncode", 0))


def main(argv=None):
    p = argparse.ArgumentParser(prog="claudesec")
    sub = p.add_subparsers(dest="cmd", required=True)

    s_rep = sub.add_parser("report")
    s_rep.add_argument("name")

    s_watch = sub.add_parser("watch")
    s_watch.add_argument("--timeout", type=int, default=600)
    s_watch.add_argument("--once", action="store_true")
    s_watch.add_argument("--batch", action="store_true")
    s_watch.add_argument("--coalesce-ms", type=int, default=None)

    s_hook = sub.add_parser("hook")
    s_hook.add_argument("event", choices=["agent-start", "agent-prompt", "agent-stop", "agent-exit"])
    s_hook.add_argument("target", nargs="?")

    args = p.parse_args(argv)

    if args.cmd == "report":
        worker = _resolve_worker(args.name)
        text = sys.stdin.read()
        return _rpc(
            _resolve_socket(worker),
            _resolve_token(worker),
            "report",
            {
                "name": args.name,
                "text": text,
                "conv": os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "",
            },
            timeout=65.0,
        )

    if args.cmd == "watch":
        worker = _resolve_worker()
        params = {
            "timeout": args.timeout,
            "once": bool(args.once),
            "batch": bool(args.batch),
            "coalesce_ms": args.coalesce_ms,
            "conv": os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "",
        }
        return _rpc(
            _resolve_socket(worker),
            _resolve_token(worker),
            "watch_wait",
            params,
            timeout=args.timeout + 45.0 if args.timeout else None,
        )

    if args.cmd == "hook":
        if args.event == "agent-exit":
            worker = _resolve_worker(args.target)
            params = {
                "event": "agent-exit",
                "name": worker,
                "rc": os.environ.get("CLAUDESEC_RC", ""),
            }
        else:
            worker = _resolve_worker()
            stdin_text = "" if sys.stdin.isatty() else sys.stdin.read()
            params = {
                "event": args.event,
                "protocol": args.target or "agy",
                "stdin": stdin_text,
            }
        return _rpc(
            _resolve_socket(worker),
            _resolve_token(worker),
            "hook",
            params,
            timeout=65.0,
        )

    return 2


if __name__ == "__main__":
    sys.exit(main())
'''


# ---------- Remote deployment & tunnel lifecycle ----------

_REMOTE_HOOKS_INSTALLER = r'''
import fcntl, json, os, shlex, sys, tempfile, time
from pathlib import Path

shim = shlex.quote(sys.argv[1])
cfg_dir = Path(os.environ.get("AGY_CONFIG_DIR") or (Path.home() / ".gemini" / "config"))
cfg_dir.mkdir(parents=True, exist_ok=True)
lock_path = cfg_dir / ".hooks.json.claudesec.lock"
path = cfg_dir / "hooks.json"

with open(lock_path, "a+", encoding="utf-8") as lock_f:
    fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
    try:
        old = path.read_text(encoding="utf-8") if path.exists() else ""
        conf = json.loads(old) if old.strip() else {}
        if not isinstance(conf, dict):
            conf = {}
        spec = {}
        for event, kind in (("SessionStart", "start"), ("PreInvocation", "prompt"), ("Stop", "stop")):
            cmd = f'[ -z "${{CLAUDESEC_WORKER:-}}" ] || {shim} hook agent-{kind} agy'
            spec[event] = [{"type": "command", "command": cmd}]
        conf["claudesec-worker"] = spec
        new = json.dumps(conf, indent=2, ensure_ascii=False) + "\n"
        if new != old:
            if old:
                bak = path.parent / f"{path.name}.bak-claudesec-{int(time.time())}-{os.getpid()}"
                bak.write_text(old, encoding="utf-8")
            fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".hooks.claudesec-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as tmp_f:
                    tmp_f.write(new)
                os.replace(tmp_name, path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
    finally:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
'''


def remote_worker_paths(remote_home: str, worker: str) -> dict[str, str]:
    worker = validate_worker_name(worker)
    base = f"{remote_home.rstrip('/')}/.claudesec-remote"
    wdir = f"{base}/{worker}"
    return {
        "base_dir": base,
        "bin_dir": f"{base}/bin",
        "claudesec_bin": f"{base}/bin/claudesec",
        "worker_dir": wdir,
        "bridge_sock": f"{wdir}/bridge.sock",
        "token_file": f"{wdir}/token",
        "initial_md": f"{wdir}/initial.md",
        "work_dir": f"{base}/work/{worker}",
    }


def cleanup_remote_worker_files(host: Any, worker: str) -> None:
    """Best-effort removal of remote per-worker bridge socket, token, and initial.md."""
    worker = validate_worker_name(worker)
    try:
        rhome = host.remote_home()
        paths = remote_worker_paths(rhome, worker)
        targets = " ".join(
            shlex.quote(paths[k]) for k in ("bridge_sock", "token_file", "initial_md")
        )
        host.run_remote(f"rm -f {targets}", check=False, timeout=min(host.connect_timeout + 5, 10))
    except Exception:
        pass


def deploy_remote_worker_files(
    host: Any,
    worker: str,
    initial_text: str,
    token: str,
    *,
    install_agy_hooks: bool = True,
) -> dict[str, str]:
    """Deploy the Python3 stdlib shim, private worker dir, token, initial.md, and remote agy hooks."""
    rhome = host.remote_home()
    paths = remote_worker_paths(rhome, worker)
    host.ensure_remote_dir(paths["base_dir"], mode="0700")
    host.ensure_remote_dir(paths["bin_dir"], mode="0700")
    host.ensure_remote_dir(paths["worker_dir"], mode="0700")
    host.upload_text(paths["claudesec_bin"], REMOTE_SHIM_SCRIPT, mode="0755", dir_mode="0700")
    host.upload_text(paths["token_file"], token + "\n", mode="0600", dir_mode="0700")
    host.upload_text(paths["initial_md"], initial_text, mode="0600", dir_mode="0700")
    if install_agy_hooks:
        q_shim = shlex.quote(paths["claudesec_bin"])
        host.run_remote(
            f"python3 - {q_shim}",
            stdin_text=_REMOTE_HOOKS_INSTALLER,
            check=True,
            timeout=host.connect_timeout + 15,
        )
    return paths


def _terminate_pid_file(pid_path: Path) -> None:
    if not pid_path.exists():
        return
    try:
        pid = int(pid_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        pid = 0
    if pid > 0:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGTERM)
        for _ in range(15):
            try:
                os.kill(pid, 0)
            except OSError:
                break
            time.sleep(0.1)
        else:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        pid_path.unlink(missing_ok=True)


def stop_remote_bridge(home: Path, worker: str) -> None:
    """Stop the local UDS bridge process and SSH -R reverse tunnel for `worker`."""
    _terminate_pid_file(bridge_tunnel_pid_path(home, worker))
    _terminate_pid_file(bridge_pid_path(home, worker))
    with contextlib.suppress(OSError):
        bridge_socket_path(home, worker).unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        bridge_token_path(home, worker).unlink(missing_ok=True)


def start_remote_bridge(
    home: Path,
    claudesec_bin: Path,
    host: Any,
    worker: str,
    remote_sock: str,
    token: str,
) -> Path:
    """Start detached local UDS bridge server + dedicated SSH -R reverse UDS tunnel for `worker`."""
    worker = validate_worker_name(worker)
    stop_remote_bridge(home, worker)
    # Re-write the token atomically with 0600 permissions (no umask race).
    tok_path = bridge_token_path(home, worker)
    _write_secret_file(tok_path, token + "\n", mode=0o600)

    local_sock = bridge_socket_path(home, worker)
    env = dict(os.environ)
    env["CLAUDESEC_HOME"] = str(home)

    bridge_proc = subprocess.Popen(
        [sys.executable, str(claudesec_bin), "remote-bridge", worker],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        start_new_session=True,
    )
    bridge_pid_path(home, worker).write_text(f"{bridge_proc.pid}\n", encoding="utf-8")

    # Wait briefly for the local UDS socket to bind before opening SSH -R.
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if local_sock.exists():
            break
        if bridge_proc.poll() is not None:
            raise RuntimeError(f"local remote-bridge for {worker} exited early (rc {bridge_proc.returncode})")
        time.sleep(0.05)
    if not local_sock.exists():
        stop_remote_bridge(home, worker)
        raise RuntimeError(f"local remote-bridge socket {local_sock} did not appear in time")

    # Remove any stale remote socket and launch a dedicated SSH -R reverse UDS tunnel.
    # Explicitly disable ControlMaster/ControlPath so killing tunnel_proc immediately tears down the forward.
    host.run_remote(f"rm -f {shlex.quote(remote_sock)}", check=False, timeout=host.connect_timeout + 5)
    tunnel_argv = [
        *host.ssh_base_args(
            control_master=False,
            extra_opts=(
                "-N",
                "-T",
                "-o", "ExitOnForwardFailure=yes",
                "-o", "StreamLocalBindUnlink=yes",
                "-R", f"{remote_sock}:{local_sock}",
            ),
        ),
        "--",
        host.ssh_target,
    ]
    tunnel_proc = subprocess.Popen(
        tunnel_argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    bridge_tunnel_pid_path(home, worker).write_text(f"{tunnel_proc.pid}\n", encoding="utf-8")
    # Brief check that the tunnel didn't die immediately (e.g. auth / bind failure).
    time.sleep(0.2)
    if tunnel_proc.poll() is not None:
        stop_remote_bridge(home, worker)
        raise RuntimeError(
            f"SSH -R tunnel for {worker} ({host.ssh_target}) exited early (rc {tunnel_proc.returncode})"
        )
    return local_sock


# ---------- Host diagnostics (`claudesec host-check`) ----------

_HOST_CHECK_SCRIPT = r'''
import json, os, shutil, subprocess, sys
from pathlib import Path

home = Path.home()
local_bin = str(home / ".local" / "bin")
cur_path = os.environ.get("PATH") or ""
if local_bin not in cur_path.split(os.pathsep):
    os.environ["PATH"] = f"{local_bin}{os.pathsep}{cur_path}" if cur_path else local_bin

def tool_ver(cmd):
    p = shutil.which(cmd)
    if not p:
        return {"found": False, "path": "", "version": ""}
    ver = ""
    for flag in ("--version", "-V"):
        try:
            r = subprocess.run([p, flag], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
            out = (r.stdout or r.stderr or "").strip().splitlines()
            if out and r.returncode == 0:
                ver = out[0].strip()
                break
        except Exception:
            pass
    return {"found": True, "path": p, "version": ver}

res = {
    "user": os.environ.get("USER") or "",
    "home": str(home),
    "home_writable": os.access(home, os.W_OK),
    "tools": {t: tool_ver(t) for t in ("tmux", "python3", "git", "agy")},
}
if len(sys.argv) > 1 and sys.argv[1]:
    d = Path(sys.argv[1]).expanduser()
    res["dir"] = {
        "path": str(d),
        "exists": d.is_dir(),
        "writable": os.access(d, os.W_OK) if d.is_dir() else False,
    }
print(json.dumps(res, ensure_ascii=False))
'''


def remote_host_check(host: Any, remote_dir: Optional[str] = None) -> dict[str, Any]:
    """Run a single read-only SSH probe checking tmux, python3, git, agy, and directory permissions."""
    arg = shlex.quote(str(remote_dir)) if remote_dir else "''"
    proc = host.run_remote(
        f"python3 - {arg}",
        stdin_text=_HOST_CHECK_SCRIPT,
        check=False,
        timeout=host.connect_timeout + 15,
    )
    if proc.returncode != 0:
        return {
            "ok": False,
            "ssh_target": host.ssh_target,
            "error": (proc.stderr or proc.stdout or f"ssh exited {proc.returncode}").strip(),
        }
    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        return {
            "ok": False,
            "ssh_target": host.ssh_target,
            "error": f"invalid probe output: {exc}",
        }
    tools = data.get("tools") or {}
    missing = [t for t in ("tmux", "python3", "git", "agy") if not (tools.get(t) or {}).get("found")]
    dir_info = data.get("dir")
    dir_ok = True if not dir_info else bool(dir_info.get("exists") and dir_info.get("writable"))
    ok = (not missing) and bool(data.get("home_writable")) and dir_ok
    return {
        "ok": ok,
        "ssh_target": host.ssh_target,
        "missing": missing,
        **data,
    }
