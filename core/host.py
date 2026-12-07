"""SessionHost abstraction and TmuxSessionHost implementation (Phase 0).

Encapsulates terminal multiplexer operations (window/pane lifecycle, input delivery,
screen capture, focus, dashboard/sidebar layout) behind a clean `SessionHost`
protocol so Phase 1 can plug in `PtyDaemonHost` without touching control-plane logic.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import time
from typing import Any, Mapping, Optional, Protocol, Sequence, Union, runtime_checkable

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SSH_TARGET_BAD_RE = re.compile(r"[\s\x00-\x1f\x7f]")


def validate_env_map(env: Optional[Mapping[str, Any]]) -> dict[str, str]:
    """Validate an optional {ENV_KEY: VALUE} mapping against `_ENV_KEY_RE`; returns a clean str->str dict."""
    if env is None:
        return {}
    if not isinstance(env, Mapping):
        raise ValueError("host env must be a JSON object/dict")
    clean: dict[str, str] = {}
    for k, v in env.items():
        if not isinstance(k, str) or not _ENV_KEY_RE.match(k):
            raise ValueError(f"invalid environment variable name: {k!r}")
        if not isinstance(v, str) or "\x00" in v:
            raise ValueError(f"invalid environment variable value for {k!r}: must be a string without NUL")
        clean[k] = v
    return clean


@dataclass
class SessionHandle:
    """Opaque handle to a hosted terminal session (tmux window/pane or future PTY id)."""
    id: str
    name: str = ""
    backend: str = "tmux"
    meta: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        return self.id


TargetLike = Union[SessionHandle, str]


def _target_id(handle: TargetLike) -> str:
    return handle.id if isinstance(handle, SessionHandle) else str(handle)


@runtime_checkable
class SessionHost(Protocol):
    """Pluggable terminal session host interface (design.md §2.4)."""

    backend: str

    def spawn(
        self,
        name: str,
        cwd: str,
        cmd: Union[str, Sequence[str]],
        env: Optional[Mapping[str, str]] = None,
        *,
        target: Optional[Sequence[str]] = None,
    ) -> SessionHandle: ...

    def send_input(
        self,
        handle: TargetLike,
        text: str,
        bracketed_paste: bool = True,
        submit: bool = True,
        submit_delay: float = 0.5,
    ) -> None: ...

    def send_key(self, handle: TargetLike, key: str) -> None: ...

    def capture_screen(
        self,
        handle: TargetLike,
        lines: int = 80,
        *,
        suggestion: str = "mark",
        timeout: Optional[float] = None,
    ) -> str: ...

    def focus(self, handle: TargetLike) -> None: ...

    def is_alive(self, handle: TargetLike) -> bool: ...

    def kill(self, handle: TargetLike) -> None: ...


class TmuxSessionHost:
    """Lossless tmux implementation of SessionHost.

    When bound to the `claudesec` module (`cs`), all low-level tmux calls route
    through `cs.tmux` / `cs.pane_text` / `cs.resolve_worker_pane` so existing
    CLI behavior, sidebar safety, and test monkeypatches remain 100% intact.
    """

    backend = "tmux"

    def __init__(self, cs: Any = None):
        self._cs = cs

    def _tmux(self, *args: str, check: bool = True, timeout: Optional[float] = None) -> str:
        if self._cs is not None:
            kw: dict[str, Any] = {}
            if not check:
                kw["check"] = False
            if timeout is not None:
                kw["timeout"] = timeout
            return self._cs.tmux(*args, **kw)
        return subprocess.run(
            ["tmux", *args], capture_output=True, text=True, check=check, timeout=timeout
        ).stdout

    def _resolve_target(self, handle: TargetLike) -> str:
        tid = _target_id(handle)
        if self._cs is not None:
            return self._cs.resolve_worker_pane(tid)
        return tid

    @staticmethod
    def _format_cmd(cmd: Union[str, Sequence[str]], env: Optional[Mapping[str, str]] = None) -> str:
        if isinstance(cmd, str):
            base = cmd
        else:
            base = " ".join(shlex.quote(str(part)) for part in cmd)
        if not env:
            return base
        parts = []
        for k, v in env.items():
            ks = str(k)
            if not _ENV_KEY_RE.match(ks):
                raise ValueError(f"invalid environment variable name: {ks!r}")
            vs = str(v)
            if "\x00" in vs:
                raise ValueError(f"invalid environment variable value for {ks!r}: contains NUL")
            parts.append(f"{ks}={shlex.quote(vs)}")
        prefix = " ".join(parts)
        return f"{prefix} {base}".strip()

    def spawn(
        self,
        name: str,
        cwd: str,
        cmd: Union[str, Sequence[str]],
        env: Optional[Mapping[str, str]] = None,
        *,
        target: Optional[Sequence[str]] = None,
    ) -> SessionHandle:
        cmd_str = self._format_cmd(cmd, env)
        target_args = list(target) if target else []
        win_id = self._tmux(
            "new-window", "-d", *target_args,
            "-P", "-F", "#{window_id}",
            "-n", name, "-c", str(cwd), cmd_str,
        ).strip()
        return SessionHandle(id=win_id, name=name, backend=self.backend)

    def send_input(
        self,
        handle: TargetLike,
        text: str,
        bracketed_paste: bool = True,
        submit: bool = True,
        submit_delay: float = 0.5,
    ) -> None:
        target = self._resolve_target(handle)
        if bracketed_paste:
            subprocess.run(
                ["tmux", "load-buffer", "-b", "claudesec-send", "-"],
                input=text, text=True, check=True,
            )
            self._tmux("paste-buffer", "-p", "-d", "-b", "claudesec-send", "-t", target)
        else:
            self._tmux("send-keys", "-t", target, "-l", text)
        if submit:
            if submit_delay > 0:
                time.sleep(submit_delay)
            self._tmux("send-keys", "-t", target, "Enter")

    def send_key(self, handle: TargetLike, key: str) -> None:
        target = self._resolve_target(handle)
        self._tmux("send-keys", "-t", target, key)

    def capture_screen(
        self,
        handle: TargetLike,
        lines: int = 80,
        *,
        suggestion: str = "mark",
        timeout: Optional[float] = None,
    ) -> str:
        tid = _target_id(handle)
        if self._cs is not None:
            if timeout is not None:
                text = self._cs.pane_text(tid, suggestion=suggestion, timeout=timeout)
            else:
                text = self._cs.pane_text(tid, suggestion=suggestion)
        else:
            text = self._tmux("capture-pane", "-p", "-t", tid, check=False, timeout=timeout)
        if lines and lines > 0:
            split = text.splitlines()
            if len(split) > lines:
                return "\n".join(split[-lines:])
        return text

    def focus(self, handle: TargetLike) -> None:
        tid = _target_id(handle)
        if self._cs is not None:
            self._cs.jump_window(tid)
        else:
            self._tmux("select-window", "-t", tid, check=False)

    def is_alive(self, handle: TargetLike) -> bool:
        tid = _target_id(handle)
        if not tid:
            return False
        if tid.startswith("%"):
            out = self._tmux("display-message", "-p", "-t", tid, "#{pane_dead}", check=False).strip()
            return out == "0"
        return tid in self.alive_windows()

    def kill(self, handle: TargetLike) -> None:
        tid = _target_id(handle)
        if not tid:
            return
        if tid.startswith("%"):
            self._tmux("kill-pane", "-t", tid, check=False)
        else:
            self._tmux("kill-window", "-t", tid, check=False)

    # ---------- Tmux-specific layout & session helpers (lossless delegation) ----------

    def has_session(self, sess: str) -> bool:
        if self._cs is not None:
            return self._cs.has_session(sess)
        return subprocess.run(["tmux", "has-session", "-t", f"={sess}"], capture_output=True).returncode == 0

    def alive_windows(self) -> set[str]:
        if self._cs is not None:
            return self._cs.alive_windows()
        out = self._tmux("list-windows", "-a", "-F", "#{window_id}", check=False)
        return set(out.split())

    def window_panes(self, target: str) -> list[tuple[str, str, str]]:
        if self._cs is not None:
            return self._cs.window_panes(target)
        out = self._tmux("list-panes", "-t", target, "-F", "#{pane_id}|#{@claudesec-role}|#{pane_index}", check=False)
        panes = []
        for line in out.splitlines():
            parts = line.split("|", 2)
            if len(parts) == 3:
                panes.append((parts[0], parts[1], parts[2]))
        return panes

    def resolve_worker_pane(self, target: str) -> str:
        return self._resolve_target(target)

    def worker_pane(self, w: Any) -> Optional[str]:
        if self._cs is not None:
            return self._cs.worker_pane(w)
        win = w.get("window") if isinstance(w, dict) else w
        return self._resolve_target(win) if win else None

    def secretary_pane(self, sess: str) -> Optional[str]:
        if self._cs is not None:
            return self._cs.secretary_pane(sess)
        return None

    def in_secretary_pane(self, sess: str) -> bool:
        if self._cs is not None:
            return self._cs.in_secretary_pane(sess)
        return False

    def session_windows(self, sess: str) -> list[tuple[int, str, str]]:
        if self._cs is not None:
            return self._cs.session_windows(sess)
        return []

    def keep_secretary_first(self, sess: str) -> None:
        if self._cs is not None:
            self._cs.keep_secretary_first(sess)

    def window_place(self, sess: str, window: str) -> Optional[dict[str, Any]]:
        if self._cs is not None:
            return self._cs.window_place(sess, window)
        return None

    def window_target(self, sess: str, place: Optional[dict[str, Any]] = None) -> list[str]:
        if self._cs is not None:
            return self._cs.window_target(sess, place)
        return []

    def arrange_dashboard(self, sess: str) -> None:
        if self._cs is not None:
            self._cs.arrange_dashboard(sess)

    def arrange_worker_sidebar(self, name: str, w: Optional[dict[str, Any]] = None) -> None:
        if self._cs is not None:
            self._cs.arrange_worker_sidebar(name, w)

    def arrange_all_worker_sidebars(self) -> None:
        if self._cs is not None:
            self._cs.arrange_all_worker_sidebars()


DEFAULT_REMOTE_TMUX_SESSION = "claudesec-remote"


def _validate_ssh_target(target: str) -> str:
    """Validate an SSH target string to prevent option injection (leading '-') or control/whitespace chars."""
    s = str(target or "").strip()
    if not s:
        raise ValueError("ssh_target must not be empty")
    if s.startswith("-"):
        raise ValueError(f"invalid ssh_target (must not start with '-'): {s!r}")
    if _SSH_TARGET_BAD_RE.search(s):
        raise ValueError(f"invalid ssh_target (contains whitespace or control characters): {s!r}")
    return s


class RemoteSessionHost:
    """SSH ControlMaster + remote tmux implementation of SessionHost.

    Runs all tmux operations on a remote SSH host over a multiplexed
    ControlMaster socket stored under `~/.claudesec/ssh/` (mode 0700).
    All remote shell arguments are strictly escaped via `shlex.quote`,
    `ssh_target` is validated and separated with `--`, and `send_input`
    pipes text over stdin to a per-call random tmux buffer to prevent
    shell escaping corruption, command injection, or concurrent buffer races.
    """

    backend = "ssh-tmux"

    def __init__(
        self,
        ssh_target: str,
        remote_session: str = DEFAULT_REMOTE_TMUX_SESSION,
        control_dir: Optional[Union[str, Path]] = None,
        *,
        cs: Any = None,
        ssh_bin: str = "ssh",
        control_persist: str = "10m",
        connect_timeout: int = 10,
        server_alive_interval: int = 15,
        server_alive_count_max: int = 3,
        identity_file: Optional[Union[str, Path]] = None,
        port: Optional[int] = None,
        ssh_options: Sequence[str] = (),
    ):
        self.ssh_target = _validate_ssh_target(ssh_target)
        self.remote_session = str(remote_session or DEFAULT_REMOTE_TMUX_SESSION).strip()
        self._cs = cs
        self.ssh_bin = ssh_bin
        self.control_persist = str(control_persist)
        self.connect_timeout = int(connect_timeout)
        self.server_alive_interval = int(server_alive_interval)
        self.server_alive_count_max = int(server_alive_count_max)
        self.identity_file: Optional[str] = None
        if identity_file:
            id_path = str(Path(str(identity_file)).expanduser())
            if id_path.startswith("-") or _SSH_TARGET_BAD_RE.search(id_path):
                raise ValueError(f"invalid identity_file: {identity_file!r}")
            self.identity_file = id_path
        self.port: Optional[int] = None
        if port is not None:
            p = int(port)
            if not (1 <= p <= 65535):
                raise ValueError(f"invalid ssh port: {port!r}")
            self.port = p
        self.ssh_options = tuple(str(o) for o in (ssh_options or ()) if str(o).strip())
        if control_dir is not None:
            self.control_dir = Path(control_dir)
        elif cs is not None and hasattr(cs, "HOME"):
            self.control_dir = Path(cs.HOME) / "ssh"
        else:
            self.control_dir = Path.home() / ".claudesec" / "ssh"
        self._remote_home_cache: Optional[str] = None

    @property
    def control_path(self) -> Path:
        """Short, deterministic Unix socket path under `control_dir` (stays well under 104-byte sun_path limit)."""
        key = f"{self.ssh_target}|{self.port or ''}|{self.identity_file or ''}"
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
        return self.control_dir / f"cm-{digest}.sock"

    def ensure_control_dir(self) -> Path:
        self.control_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.control_dir, 0o700)
        except OSError:
            pass
        return self.control_dir

    def _ssh_conn_opts(self) -> list[str]:
        opts: list[str] = []
        if self.identity_file:
            opts += ["-i", self.identity_file]
        if self.port is not None:
            opts += ["-p", str(self.port)]
        for opt in self.ssh_options:
            opts += ["-o", opt]
        return opts

    def ssh_base_args(self, *, extra_opts: Sequence[str] = (), control_master: bool = True) -> list[str]:
        args = [self.ssh_bin]
        if control_master:
            self.ensure_control_dir()
            args += [
                "-o", "ControlMaster=auto",
                "-o", f"ControlPath={self.control_path}",
                "-o", f"ControlPersist={self.control_persist}",
            ]
        else:
            args += [
                "-o", "ControlMaster=no",
                "-o", "ControlPath=none",
            ]
        args += [
            "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={self.connect_timeout}",
            "-o", f"ServerAliveInterval={self.server_alive_interval}",
            "-o", f"ServerAliveCountMax={self.server_alive_count_max}",
            *self._ssh_conn_opts(),
        ]
        if extra_opts:
            args.extend(extra_opts)
        return args

    def run_remote(
        self,
        remote_cmd: str,
        *,
        stdin_text: Optional[str] = None,
        check: bool = True,
        timeout: Optional[float] = None,
        extra_opts: Sequence[str] = (),
    ) -> subprocess.CompletedProcess[str]:
        argv = [*self.ssh_base_args(extra_opts=extra_opts), "--", self.ssh_target, remote_cmd]
        run_kw: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "check": check,
            "timeout": timeout,
        }
        if stdin_text is not None:
            run_kw["input"] = stdin_text
        else:
            run_kw["stdin"] = subprocess.DEVNULL
        try:
            return subprocess.run(argv, **run_kw)
        except subprocess.CalledProcessError:
            # If a stale ControlMaster socket caused an immediate failure, clean it up and retry once.
            if self.control_path.exists() and not self.check_control():
                self.close_control()
                return subprocess.run(argv, **run_kw)
            raise

    def check_control(self) -> bool:
        """Return True if the SSH ControlMaster connection is alive."""
        if not self.control_path.exists():
            return False
        res = subprocess.run(
            [self.ssh_bin, *self._ssh_conn_opts(), "-o", f"ControlPath={self.control_path}",
             "-O", "check", "--", self.ssh_target],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
        )
        return res.returncode == 0

    def close_control(self) -> None:
        """Gracefully close the SSH ControlMaster connection and remove any stale socket."""
        if self.control_path.exists():
            subprocess.run(
                [self.ssh_bin, *self._ssh_conn_opts(), "-o", f"ControlPath={self.control_path}",
                 "-O", "exit", "--", self.ssh_target],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
            )
            try:
                self.control_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _remote_tmux(
        self,
        *args: str,
        stdin_text: Optional[str] = None,
        check: bool = True,
        timeout: Optional[float] = None,
    ) -> str:
        remote_cmd = "tmux " + " ".join(shlex.quote(str(a)) for a in args)
        res = self.run_remote(remote_cmd, stdin_text=stdin_text, check=check, timeout=timeout)
        return res.stdout

    def remote_home(self) -> str:
        """Resolve and cache the remote user's $HOME directory."""
        if self._remote_home_cache is None:
            res = self.run_remote("printf '%s' \"$HOME\"", check=True, timeout=self.connect_timeout + 5)
            self._remote_home_cache = res.stdout.strip()
        return self._remote_home_cache

    def remote_dir_exists(self, path: str) -> bool:
        res = self.run_remote(f"test -d {shlex.quote(str(path))}", check=False, timeout=self.connect_timeout + 5)
        return res.returncode == 0

    def ensure_remote_dir(self, path: str, mode: Optional[str] = None) -> None:
        q = shlex.quote(str(path))
        cmd = f"umask 077 && mkdir -p {q}"
        if mode:
            cmd += f" && chmod {shlex.quote(mode)} {q}"
        self.run_remote(cmd, check=True, timeout=self.connect_timeout + 5)

    def upload_text(self, remote_path: str, content: str, *, mode: str = "0600", dir_mode: str = "0700") -> None:
        """Atomically write UTF-8 text to `remote_path` via stdin pipe with umask 077 and a unique temp file."""
        rp = str(remote_path)
        parent = os.path.dirname(rp)
        parts = ["umask 077"]
        if parent:
            parts.append(f"mkdir -p {shlex.quote(parent)}")
            if dir_mode:
                parts.append(f"chmod {shlex.quote(dir_mode)} {shlex.quote(parent)}")
        tmp = f"{rp}.claudesec-{secrets.token_hex(8)}.tmp"
        parts.append(
            f"cat > {shlex.quote(tmp)} && chmod {shlex.quote(mode)} {shlex.quote(tmp)} "
            f"&& mv -f {shlex.quote(tmp)} {shlex.quote(rp)}"
        )
        self.run_remote(" && ".join(parts), stdin_text=content, check=True, timeout=self.connect_timeout + 15)

    @staticmethod
    def _format_cmd(cmd: Union[str, Sequence[str]], env: Optional[Mapping[str, str]] = None) -> str:
        return TmuxSessionHost._format_cmd(cmd, env)

    @staticmethod
    def _clipboard_forwarding_script() -> str:
        """Shell that puts the remote tmux server at `set-clipboard on`, for the same reason as the
        local clipboard_forwarding(): tmux 3.5's default `external` drops the bare OSC 52 a pane's
        copy-on-select emits, so copying a remote worker's output would leave the clipboard empty.
        Server option, so one call serves every window in the session; set only when it is not
        already on, and `allow-passthrough` is not involved (a bare OSC 52 needs no \\ePtmux;
        wrapper). Runs after the first session exists — a tmux server with no sessions has no
        options to show — prints nothing (spawn's return is the window id) and cannot fail the
        spawn: a tmux too old to know the option just errors, tolerated here."""
        return (
            "if [ \"$(tmux show-options -sv set-clipboard 2>/dev/null)\" != on ]; then "
            "tmux set-option -s set-clipboard on 2>/dev/null || true; fi"
        )

    # ---------- SessionHost interface ----------

    def spawn(
        self,
        name: str,
        cwd: str,
        cmd: Union[str, Sequence[str]],
        env: Optional[Mapping[str, str]] = None,
        *,
        target: Optional[Sequence[str]] = None,
    ) -> SessionHandle:
        cmd_str = self._format_cmd(cmd, env)
        # Ensure ~/.local/bin is in PATH inside non-login remote tmux shells (e.g. for `agy`).
        wrapped_cmd = f'export PATH="$HOME/.local/bin:$PATH"; {cmd_str}'
        q_sess = shlex.quote(self.remote_session)
        q_sess_eq = shlex.quote(f"={self.remote_session}")
        q_sess_target = shlex.quote(f"={self.remote_session}:")
        q_name = shlex.quote(str(name))
        q_cwd = shlex.quote(str(cwd))
        q_cmd = shlex.quote(wrapped_cmd)
        remote_script = (
            f"if tmux has-session -t {q_sess_eq} 2>/dev/null; then "
            f"win=$(tmux new-window -d -t {q_sess_target} -P -F '#{{window_id}}' -n {q_name} -c {q_cwd} {q_cmd}); "
            f"else "
            f"win=$(tmux new-session -d -s {q_sess} -P -F '#{{window_id}}' -n {q_name} -c {q_cwd} {q_cmd}); "
            f"fi || exit $?; "
            # Only now is there a server to hold the option; a no-op when it is already on.
            + self._clipboard_forwarding_script()
            + "; "
            + "printf '%s\\n' \"$win\""
        )
        win_id = self.run_remote(remote_script, check=True).stdout.strip()
        return SessionHandle(
            id=win_id,
            name=name,
            backend=self.backend,
            meta={"host": self.ssh_target, "session": self.remote_session},
        )

    def send_input(
        self,
        handle: TargetLike,
        text: str,
        bracketed_paste: bool = True,
        submit: bool = True,
        submit_delay: float = 0.5,
    ) -> None:
        target = self.resolve_worker_pane(_target_id(handle))
        q_target = shlex.quote(target)
        buf_name = f"claudesec-{secrets.token_hex(6)}"
        q_buf = shlex.quote(buf_name)
        paste_flags = "-p -d" if bracketed_paste else "-d"
        # Pipe arbitrary text over stdin to a per-call unique tmux buffer so Chinese, newlines,
        # quotes, and shell metacharacters are never interpreted and concurrent sends never collide.
        remote_cmd = (
            f"tmux load-buffer -b {q_buf} - && "
            f"tmux paste-buffer {paste_flags} -b {q_buf} -t {q_target}"
        )
        self.run_remote(remote_cmd, stdin_text=text, check=True)
        if submit:
            if submit_delay > 0:
                time.sleep(submit_delay)
            self.send_key(target, "Enter")

    def send_key(self, handle: TargetLike, key: str) -> None:
        target = self.resolve_worker_pane(_target_id(handle))
        self._remote_tmux("send-keys", "-t", target, key, check=False)

    def capture_screen(
        self,
        handle: TargetLike,
        lines: int = 80,
        *,
        suggestion: str = "mark",
        timeout: Optional[float] = None,
    ) -> str:
        tid = _target_id(handle)
        text = self._remote_tmux("capture-pane", "-p", "-t", tid, check=False, timeout=timeout)
        if lines and lines > 0:
            split = text.splitlines()
            if len(split) > lines:
                return "\n".join(split[-lines:])
        return text

    def focus(self, handle: TargetLike) -> None:
        tid = _target_id(handle)
        if tid:
            self._remote_tmux("select-window", "-t", tid, check=False)

    def attach_command(self, handle: TargetLike) -> list[str]:
        """Build an interactive `ssh -t` argv that attaches to `handle` via an ephemeral grouped
        tmux view session (`destroy-unattached on`, `status off`, `aggressive-resize on`) so each
        local mirror tab views its own remote worker independently without nested status bars."""
        tid = _target_id(handle)
        if not tid:
            raise ValueError("window handle must not be empty")
        q_sess = shlex.quote(self.remote_session)
        q_win = shlex.quote(tid)
        remote_cmd = (
            f"tmux new-session -t {q_sess} "
            f"\\; set-option destroy-unattached on "
            f"\\; set-option status off "
            f"\\; set-window-option aggressive-resize on "
            f"\\; select-window -t {q_win}"
        )
        return [
            *self.ssh_base_args(control_master=False, extra_opts=("-t",)),
            "--",
            self.ssh_target,
            remote_cmd,
        ]

    def is_alive(self, handle: TargetLike) -> bool:
        tid = _target_id(handle)
        if not tid:
            return False
        if tid.startswith("%"):
            out = self._remote_tmux("display-message", "-p", "-t", tid, "#{pane_dead}", check=False).strip()
            return out == "0"
        return tid in self.alive_windows()

    def kill(self, handle: TargetLike) -> None:
        tid = _target_id(handle)
        if not tid:
            return
        if tid.startswith("%"):
            self._remote_tmux("kill-pane", "-t", tid, check=False)
        else:
            self._remote_tmux("kill-window", "-t", tid, check=False)

    # ---------- Remote tmux helpers ----------

    def alive_windows(self) -> set[str]:
        out = self._remote_tmux(
            "list-windows", "-t", f"={self.remote_session}", "-F", "#{window_id}", check=False
        )
        return set(out.split())

    def resolve_worker_pane(self, target: str) -> str:
        tid = str(target or "")
        if not tid or tid.startswith("%"):
            return tid
        out = self._remote_tmux(
            "list-panes", "-t", tid, "-F", "#{pane_id}|#{@claudesec-role}|#{pane_index}", check=False
        )
        for line in out.splitlines():
            parts = line.split("|", 2)
            if len(parts) == 3 and parts[1] != "sidebar":
                return parts[0]
        return tid

    def worker_pane(self, w: Any) -> Optional[str]:
        win = w.get("window") if isinstance(w, dict) else w
        return self.resolve_worker_pane(win) if win else None


def _ssh_tmux_factory(cs: Any = None) -> SessionHost:
    raise ValueError("host 'ssh-tmux' requires a per-worker SSH target; use `claudesec spawn --host <target>`")


_HOST_FACTORIES: dict[str, Any] = {
    "tmux": TmuxSessionHost,
    "ssh-tmux": _ssh_tmux_factory,
}


def register_session_host(name: str, factory: Any) -> None:
    """Register an alternative SessionHost backend (e.g. Phase 1 'daemon')."""
    _HOST_FACTORIES[str(name).strip().lower()] = factory


def get_session_host(cfg: Optional[Mapping[str, Any]] = None, cs: Any = None) -> SessionHost:
    """Resolve the configured SessionHost backend (defaults to 'tmux')."""
    name = str((cfg or {}).get("host") or "tmux").strip().lower()
    factory = _HOST_FACTORIES.get(name)
    if factory is None:
        known = ", ".join(sorted(_HOST_FACTORIES))
        raise ValueError(f"unsupported session host {name!r}; expected one of: {known}")
    return factory(cs=cs)
