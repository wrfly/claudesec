"""Cross-platform PTY SessionHost implementation (`PtyDaemonHost`, Phase 1).

Implements design.md §2.3–2.4:
- `PtyBackend` platform abstraction:
  - `PosixPtyBackend` (Linux / macOS via stdlib `pty`, `termios`, `fcntl`, `subprocess`)
  - `WindowsConPtyBackend` (Phase 2 ConPTY + Job Objects hook)
- `RingTerminalBuffer`: bounded raw byte ring for lossless reconnect snapshots +
  ANSI-stripped plain-text screen capture (`capture_screen` / `peek`)
- `PtySession`: managed PTY child process, non-blocking reader thread, live subscriber
  streaming (`attach` / `detach`), resize, bracketed paste, and process-group cleanup
- `PtyDaemonHost`: implements `core.host.SessionHost` (`backend = "daemon"`)
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections import deque
import contextlib
import errno
import os
import re
import select
import shlex
import signal
import struct
import subprocess
import sys
import threading
import time
import uuid
from typing import Any, Callable, Mapping, Optional, Sequence, Union

try:
    import fcntl
    import pty
    import termios
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
    pty = None  # type: ignore[assignment]
    termios = None  # type: ignore[assignment]

from core.host import SessionHandle, TargetLike, _target_id, register_session_host

DEFAULT_COLS = 120
DEFAULT_ROWS = 36
DEFAULT_RING_BYTES = 512 * 1024  # 512 KiB raw PTY scrollback buffer
PASTE_CHUNK_BYTES = 512

# Tmux-compatible key name -> terminal byte sequence mapping
KEY_SEQUENCES: dict[str, bytes] = {
    "Enter": b"\r",
    "Return": b"\r",
    "Escape": b"\x1b",
    "Esc": b"\x1b",
    "Tab": b"\t",
    "BSpace": b"\x7f",
    "Backspace": b"\x7f",
    "Space": b" ",
    "Up": b"\x1b[A",
    "Down": b"\x1b[B",
    "Right": b"\x1b[C",
    "Left": b"\x1b[D",
    "Home": b"\x1b[H",
    "End": b"\x1b[F",
    "C-c": b"\x03",
    "C-d": b"\x04",
    "C-l": b"\x0c",
    "C-u": b"\x15",
    "C-w": b"\x17",
    "C-z": b"\x1a",
}

_ANSI_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_SINGLE_RE = re.compile(r"\x1b[@-Z\\-_]")

PtyStreamCallback = Callable[[str, bytes], None]


def strip_ansi(text: str) -> str:
    """Strip ANSI CSI/OSC/ESC sequences from terminal output."""
    s = _ANSI_OSC_RE.sub("", text)
    s = _ANSI_CSI_RE.sub("", s)
    s = _ANSI_SINGLE_RE.sub("", s)
    return s


def render_plain_lines(raw_text: str) -> list[str]:
    """Convert raw PTY text into clean terminal lines (handling \\r, \\n, and backspace)."""
    cleaned = strip_ansi(raw_text)
    lines: list[str] = []
    cur: list[str] = []
    pos = 0
    for ch in cleaned:
        if ch == "\n":
            lines.append("".join(cur).rstrip())
            cur = []
            pos = 0
        elif ch == "\r":
            pos = 0
        elif ch == "\x08":
            if pos > 0:
                pos -= 1
        elif ch == "\x07":
            continue
        else:
            if pos < len(cur):
                cur[pos] = ch
            else:
                cur.append(ch)
            pos += 1
    if cur:
        lines.append("".join(cur).rstrip())
    return lines


class RingTerminalBuffer:
    """Thread-safe bounded byte ring buffer for PTY scrollback and screen snapshots."""

    def __init__(self, max_bytes: int = DEFAULT_RING_BYTES):
        self.max_bytes = max(4096, int(max_bytes))
        self._chunks: deque[bytes] = deque()
        self._total = 0
        self._lock = threading.Lock()

    def append(self, data: bytes) -> None:
        if not data:
            return
        if len(data) > self.max_bytes:
            data = data[-self.max_bytes:]
        with self._lock:
            self._chunks.append(data)
            self._total += len(data)
            while self._total > self.max_bytes and self._chunks:
                dropped = self._chunks.popleft()
                self._total -= len(dropped)

    def snapshot_bytes(self) -> bytes:
        with self._lock:
            return b"".join(self._chunks)

    def snapshot_text(self) -> str:
        return self.snapshot_bytes().decode("utf-8", errors="replace")

    def capture_lines(self, lines: int = 80) -> str:
        rendered = render_plain_lines(self.snapshot_text())
        if lines and lines > 0 and len(rendered) > lines:
            rendered = rendered[-lines:]
        return "\n".join(rendered)

    def clear(self) -> None:
        with self._lock:
            self._chunks.clear()
            self._total = 0


# ---------- Cross-Platform PTY Backend Abstraction ----------


class PtyBackend(ABC):
    """OS-specific PTY lifecycle backend (POSIX PTY now; Windows ConPTY in Phase 2)."""

    platform_name: str = "unknown"

    @abstractmethod
    def spawn_process(
        self,
        argv: Sequence[str],
        cwd: str,
        env: Mapping[str, str],
        cols: int,
        rows: int,
    ) -> tuple[subprocess.Popen[Any], int, Optional[int]]:
        """Spawn `argv` attached to a PTY. Returns `(proc, master_fd, pgid)`."""

    @abstractmethod
    def resize(self, master_fd: int, cols: int, rows: int) -> None:
        """Resize the PTY window dimensions."""

    @abstractmethod
    def kill_process_tree(self, proc: subprocess.Popen[Any], pgid: Optional[int], grace: float = 1.5) -> None:
        """Terminate the PTY child and its entire process group/job."""


class PosixPtyBackend(PtyBackend):
    """POSIX PTY backend for Linux and macOS using Python stdlib `pty`."""

    platform_name = "posix"

    def spawn_process(
        self,
        argv: Sequence[str],
        cwd: str,
        env: Mapping[str, str],
        cols: int,
        rows: int,
    ) -> tuple[subprocess.Popen[Any], int, Optional[int]]:
        if pty is None or fcntl is None or termios is None:
            raise RuntimeError("PosixPtyBackend requires POSIX pty/fcntl/termios modules")
        master_fd, slave_fd = pty.openpty()
        try:
            self.resize(master_fd, cols, rows)
            merged_env = os.environ.copy()
            merged_env.setdefault("TERM", "xterm-256color")
            merged_env.setdefault("PYTHONUTF8", "1")
            for k, v in env.items():
                merged_env[str(k)] = str(v)

            proc = subprocess.Popen(
                list(argv),
                cwd=str(cwd),
                env=merged_env,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                start_new_session=True,
                close_fds=True,
            )
        except Exception:
            with contextlib.suppress(OSError):
                os.close(master_fd)
            raise
        finally:
            with contextlib.suppress(OSError):
                os.close(slave_fd)

        with contextlib.suppress(OSError):
            os.set_blocking(master_fd, False)
        pgid: Optional[int] = None
        with contextlib.suppress(OSError):
            pgid = os.getpgid(proc.pid)
        return proc, master_fd, pgid

    def resize(self, master_fd: int, cols: int, rows: int) -> None:
        if fcntl is None or termios is None:
            return
        c = max(10, int(cols))
        r = max(4, int(rows))
        winsize = struct.pack("HHHH", r, c, 0, 0)
        with contextlib.suppress(OSError):
            fcntl.ioctl(master_fd, termios.TIOCSWINSZ, winsize)

    def kill_process_tree(self, proc: subprocess.Popen[Any], pgid: Optional[int], grace: float = 1.5) -> None:
        if proc.poll() is not None:
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=0.5)
            return
        # Prefer process group termination to clean up sub-processes cleanly
        if pgid is not None:
            with contextlib.suppress(OSError):
                os.killpg(pgid, signal.SIGTERM)
        else:
            with contextlib.suppress(OSError):
                proc.terminate()

        deadline = time.monotonic() + max(0.1, float(grace))
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    proc.wait(timeout=0.5)
                return
            time.sleep(0.05)

        if proc.poll() is None:
            if pgid is not None:
                with contextlib.suppress(OSError):
                    os.killpg(pgid, signal.SIGKILL)
            else:
                with contextlib.suppress(OSError):
                    proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=2.0)


class WindowsConPtyBackend(PtyBackend):
    """Phase 2 Windows ConPTY + Job Objects placeholder backend (design.md §2.5)."""

    platform_name = "win32-conpty"

    def spawn_process(
        self,
        argv: Sequence[str],
        cwd: str,
        env: Mapping[str, str],
        cols: int,
        rows: int,
    ) -> tuple[subprocess.Popen[Any], int, Optional[int]]:
        raise NotImplementedError("Windows ConPTY backend is scheduled for Phase 2")

    def resize(self, master_fd: int, cols: int, rows: int) -> None:
        raise NotImplementedError("Windows ConPTY resize is scheduled for Phase 2")

    def kill_process_tree(self, proc: subprocess.Popen[Any], pgid: Optional[int], grace: float = 1.5) -> None:
        raise NotImplementedError("Windows Job Object process-tree cleanup is scheduled for Phase 2")


def default_pty_backend() -> PtyBackend:
    if sys.platform == "win32":
        return WindowsConPtyBackend()
    return PosixPtyBackend()


# ---------- Managed PTY Session ----------


class PtySession:
    """Single live PTY session with ring buffer, reader thread, and stream subscribers."""

    def __init__(
        self,
        *,
        session_id: str,
        name: str,
        cwd: str,
        argv: list[str],
        env: Mapping[str, str],
        backend: PtyBackend,
        cols: int = DEFAULT_COLS,
        rows: int = DEFAULT_ROWS,
        ring_bytes: int = DEFAULT_RING_BYTES,
        on_exit: Optional[Callable[["PtySession"], None]] = None,
    ):
        self.id = session_id
        self.name = name
        self.cwd = str(cwd)
        self.argv = list(argv)
        self.cols = int(cols)
        self.rows = int(rows)
        self.created_at = time.time()
        self.exited_at: Optional[float] = None
        self.exit_code: Optional[int] = None
        self.last_output_at: float = self.created_at

        self._backend = backend
        self._on_exit = on_exit
        self._buffer = RingTerminalBuffer(max_bytes=ring_bytes)
        self._subscribers: list[PtyStreamCallback] = []
        self._sub_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._stop = threading.Event()
        self._closed = False

        self._proc, self._master_fd, self._pgid = self._backend.spawn_process(
            self.argv, self.cwd, env, self.cols, self.rows
        )
        self.pid = self._proc.pid
        self.pgid = self._pgid

        self._reader = threading.Thread(
            target=self._read_loop,
            name=f"pty-reader-{self.id}",
            daemon=True,
        )
        self._reader.start()

    def _read_loop(self) -> None:
        try:
            while not self._stop.is_set():
                fd = self._master_fd
                if fd < 0:
                    break
                try:
                    readable, _, _ = select.select([fd], [], [], 0.1)
                except (OSError, ValueError):
                    break
                if readable:
                    try:
                        chunk = os.read(fd, 4096)
                    except BlockingIOError:
                        continue
                    except OSError as exc:
                        if exc.errno in (errno.EIO, errno.EBADF):
                            break
                        break
                    if not chunk:
                        break
                    self.last_output_at = time.time()
                    self._buffer.append(chunk)
                    self._emit(chunk)
                else:
                    if self._proc.poll() is not None:
                        # Drain any final bytes before exiting loop
                        self._drain_remaining(fd)
                        break
        finally:
            rc = self._proc.poll()
            if rc is None:
                # Reap child if it exited right as the loop ended
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    rc = self._proc.wait(timeout=1.0)
            else:
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    self._proc.wait(timeout=0.2)
            self.exit_code = rc
            if self.exited_at is None:
                self.exited_at = time.time()
            self._close_master_fd()
            if self._on_exit is not None:
                with contextlib.suppress(Exception):
                    self._on_exit(self)

    def _drain_remaining(self, fd: int) -> None:
        while True:
            try:
                readable, _, _ = select.select([fd], [], [], 0.02)
                if not readable:
                    break
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                self.last_output_at = time.time()
                self._buffer.append(chunk)
                self._emit(chunk)
            except OSError:
                break

    def _close_master_fd(self) -> None:
        with self._write_lock:
            fd = self._master_fd
            if fd >= 0:
                self._master_fd = -1
                with contextlib.suppress(OSError):
                    os.close(fd)

    def _emit(self, chunk: bytes) -> None:
        with self._sub_lock:
            subs = list(self._subscribers)
        for cb in subs:
            with contextlib.suppress(Exception):
                cb(self.id, chunk)

    def attach(self, callback: PtyStreamCallback) -> Callable[[], None]:
        with self._sub_lock:
            self._subscribers.append(callback)

        def _detach() -> None:
            self.detach(callback)

        return _detach

    def detach(self, callback: PtyStreamCallback) -> None:
        with self._sub_lock:
            with contextlib.suppress(ValueError):
                self._subscribers.remove(callback)

    def is_alive(self) -> bool:
        return self._proc.poll() is None

    def write(self, data: Union[bytes, str], *, timeout: float = 5.0) -> None:
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        if not raw:
            return
        deadline = time.monotonic() + max(0.1, float(timeout))
        with self._write_lock:
            fd = self._master_fd
            if fd < 0 or self._stop.is_set() or self._proc.poll() is not None:
                raise RuntimeError(f"PTY session {self.id!r} is not alive")
            offset = 0
            while offset < len(raw):
                if self._stop.is_set() or self._master_fd < 0 or self._proc.poll() is not None:
                    raise RuntimeError(f"PTY session {self.id!r} closed during write")
                chunk = raw[offset : offset + PASTE_CHUNK_BYTES]
                try:
                    written = os.write(fd, chunk)
                    offset += max(1, written)
                except BlockingIOError:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise TimeoutError(f"PTY session {self.id!r} write timed out") from None
                    try:
                        _, writable, _ = select.select([], [fd], [], min(0.1, rem))
                    except (OSError, ValueError) as exc:
                        raise RuntimeError(f"PTY session {self.id!r} fd error: {exc}") from exc
                    if not writable and time.monotonic() >= deadline:
                        raise TimeoutError(f"PTY session {self.id!r} write timed out") from None
                    continue
                except OSError as exc:
                    raise RuntimeError(f"PTY session {self.id!r} write error: {exc}") from exc
                if offset < len(raw):
                    time.sleep(0.005)

    def send_input(
        self,
        text: str,
        *,
        bracketed_paste: bool = True,
        submit: bool = True,
        submit_delay: float = 0.05,
    ) -> None:
        payload = f"\x1b[200~{text}\x1b[201~" if bracketed_paste else str(text)
        self.write(payload.encode("utf-8"))
        if submit:
            if submit_delay > 0:
                time.sleep(submit_delay)
            self.write(b"\r")

    def send_key(self, key: str) -> None:
        seq = KEY_SEQUENCES.get(key)
        if seq is None:
            if len(key) == 3 and key.startswith("C-") and key[2].isalpha():
                ctrl_byte = ord(key[2].lower()) - ord("a") + 1
                seq = bytes([ctrl_byte])
            else:
                seq = key.encode("utf-8")
        self.write(seq)

    def resize(self, cols: int, rows: int) -> None:
        self.cols = max(10, int(cols))
        self.rows = max(4, int(rows))
        with self._write_lock:
            if self._master_fd >= 0:
                self._backend.resize(self._master_fd, self.cols, self.rows)

    def snapshot_bytes(self) -> bytes:
        return self._buffer.snapshot_bytes()

    def snapshot_text(self) -> str:
        return self._buffer.snapshot_text()

    def capture_screen(self, lines: int = 80) -> str:
        return self._buffer.capture_lines(lines=lines)

    def kill(self, grace: float = 1.5) -> None:
        # Strict teardown order to avoid closing master_fd while _reader holds it:
        # 1) signal stop, 2) terminate + reap process tree, 3) join reader, 4) close fd.
        self._stop.set()
        self._backend.kill_process_tree(self._proc, self._pgid, grace=grace)
        if self._reader.is_alive() and threading.current_thread() is not self._reader:
            self._reader.join(timeout=2.0)
        self._close_master_fd()
        if self.exit_code is None:
            self.exit_code = self._proc.poll()
            if self.exit_code is None:
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    self.exit_code = self._proc.wait(timeout=1.0)
        if self.exited_at is None:
            self.exited_at = time.time()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "cwd": self.cwd,
            "cmd": self.argv,
            "pid": self.pid,
            "pgid": self.pgid,
            "cols": self.cols,
            "rows": self.rows,
            "alive": self.is_alive(),
            "exit_code": self.exit_code,
            "created_at": self.created_at,
            "exited_at": self.exited_at,
            "last_output_at": self.last_output_at,
        }


# ---------- SessionHost Implementation ----------


def _normalize_cmd(cmd: Union[str, Sequence[str]]) -> list[str]:
    if isinstance(cmd, str):
        # Run shell string via /bin/sh -c on POSIX so compound commands work cleanly
        return ["/bin/sh", "-c", cmd]
    return [str(part) for part in cmd]


class PtyDaemonHost:
    """Native PTY implementation of `core.host.SessionHost` (`backend = "daemon"`)."""

    backend = "daemon"

    def __init__(
        self,
        cs: Any = None,
        *,
        pty_backend: Optional[PtyBackend] = None,
        on_change: Optional[Callable[[str, dict[str, Any]], None]] = None,
        ring_bytes: int = DEFAULT_RING_BYTES,
    ):
        self._cs = cs
        self._backend = pty_backend or default_pty_backend()
        self._on_change = on_change
        self._ring_bytes = int(ring_bytes)
        self._lock = threading.RLock()
        self._sessions: dict[str, PtySession] = {}
        self._by_name: dict[str, str] = {}
        self._focused_id: Optional[str] = None

    def _notify(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._on_change is not None:
            with contextlib.suppress(Exception):
                self._on_change(event_type, payload)

    def _resolve(self, handle: TargetLike) -> Optional[PtySession]:
        tid = _target_id(handle)
        with self._lock:
            sess = self._sessions.get(tid)
            if sess is not None:
                return sess
            mapped = self._by_name.get(tid)
            if mapped:
                return self._sessions.get(mapped)
        return None

    def _require(self, handle: TargetLike) -> PtySession:
        sess = self._resolve(handle)
        if sess is None:
            raise KeyError(f"unknown PTY session: {_target_id(handle)!r}")
        return sess

    def spawn(
        self,
        name: str,
        cwd: str,
        cmd: Union[str, Sequence[str]],
        env: Optional[Mapping[str, str]] = None,
        *,
        target: Optional[Sequence[str]] = None,
        cols: int = DEFAULT_COLS,
        rows: int = DEFAULT_ROWS,
    ) -> SessionHandle:
        name_str = str(name)
        with self._lock:
            existing_id = self._by_name.get(name_str)
            if existing_id is not None:
                existing = self._sessions.get(existing_id)
                if existing is not None and existing.is_alive():
                    raise ValueError(f"PTY session {name_str!r} is already running")
                self._sessions.pop(existing_id, None)
                self._by_name.pop(name_str, None)

        argv = _normalize_cmd(cmd)
        session_id = f"pty-{uuid.uuid4().hex[:8]}"

        def _on_exit(s: PtySession) -> None:
            self._notify("session_exit", s.to_dict())

        sess = PtySession(
            session_id=session_id,
            name=name_str,
            cwd=str(cwd),
            argv=argv,
            env=dict(env or {}),
            backend=self._backend,
            cols=cols,
            rows=rows,
            ring_bytes=self._ring_bytes,
            on_exit=_on_exit,
        )
        with self._lock:
            self._sessions[session_id] = sess
            self._by_name[name_str] = session_id
            if self._focused_id is None:
                self._focused_id = session_id
        self._notify("session_spawn", sess.to_dict())
        return SessionHandle(
            id=session_id,
            name=str(name),
            backend=self.backend,
            meta={"pid": sess.pid, "cwd": sess.cwd},
        )

    def send_input(
        self,
        handle: TargetLike,
        text: str,
        bracketed_paste: bool = True,
        submit: bool = True,
        submit_delay: float = 0.05,
    ) -> None:
        sess = self._require(handle)
        sess.send_input(
            text,
            bracketed_paste=bracketed_paste,
            submit=submit,
            submit_delay=submit_delay,
        )

    def write_raw(self, handle: TargetLike, data: Union[bytes, str]) -> None:
        sess = self._require(handle)
        sess.write(data)

    def send_key(self, handle: TargetLike, key: str) -> None:
        sess = self._require(handle)
        sess.send_key(key)

    def capture_screen(
        self,
        handle: TargetLike,
        lines: int = 80,
        *,
        suggestion: str = "mark",
        timeout: Optional[float] = None,
    ) -> str:
        sess = self._resolve(handle)
        if sess is None:
            return ""
        return sess.capture_screen(lines=lines)

    def peek(self, handle: TargetLike, lines: int = 40) -> str:
        return self.capture_screen(handle, lines=lines)

    def resize(self, handle: TargetLike, cols: int, rows: int) -> None:
        sess = self._require(handle)
        sess.resize(cols, rows)

    def focus(self, handle: TargetLike) -> None:
        sess = self._require(handle)
        with self._lock:
            self._focused_id = sess.id
        self._notify("session_focus", {"id": sess.id, "name": sess.name})

    @property
    def focused_id(self) -> Optional[str]:
        with self._lock:
            return self._focused_id

    def is_alive(self, handle: TargetLike) -> bool:
        sess = self._resolve(handle)
        return sess.is_alive() if sess is not None else False

    def alive(self, handle: TargetLike) -> bool:
        return self.is_alive(handle)

    def kill(self, handle: TargetLike) -> None:
        sess = self._resolve(handle)
        if sess is None:
            return
        sess.kill()
        self._notify("session_kill", sess.to_dict())

    def attach(self, handle: TargetLike, callback: PtyStreamCallback) -> Callable[[], None]:
        sess = self._require(handle)
        return sess.attach(callback)

    def detach(self, handle: TargetLike, callback: PtyStreamCallback) -> None:
        sess = self._resolve(handle)
        if sess is not None:
            sess.detach(callback)

    def get_session(self, handle: TargetLike) -> Optional[PtySession]:
        return self._resolve(handle)

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            return [s.to_dict() for s in self._sessions.values()]

    def shutdown_all(self, grace: float = 1.5) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
        for sess in sessions:
            with contextlib.suppress(Exception):
                sess.kill(grace=grace)


# Register 'daemon' host backend with core.host while keeping 'tmux' as default
register_session_host("daemon", PtyDaemonHost)
