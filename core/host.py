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
import shlex
import subprocess
import time
from typing import Any, Mapping, Optional, Protocol, Sequence, Union, runtime_checkable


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
        prefix = " ".join(f"{k}={shlex.quote(str(v))}" for k, v in env.items())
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


class RemoteSessionHost:
    """SSH ControlMaster + remote tmux implementation of SessionHost.

    Runs all tmux operations on a remote SSH host over a multiplexed
    ControlMaster socket stored under `~/.claudesec/ssh/` (mode 0700).
    All remote shell arguments are strictly escaped via `shlex.quote`, and
    `send_input` pipes text over stdin to `tmux load-buffer -` to prevent
    shell escaping corruption or command injection.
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
    ):
        self.ssh_target = str(ssh_target).strip()
        if not self.ssh_target:
            raise ValueError("ssh_target must not be empty")
        self.remote_session = str(remote_session or DEFAULT_REMOTE_TMUX_SESSION).strip()
        self._cs = cs
        self.ssh_bin = ssh_bin
        self.control_persist = str(control_persist)
        self.connect_timeout = int(connect_timeout)
        self.server_alive_interval = int(server_alive_interval)
        self.server_alive_count_max = int(server_alive_count_max)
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
        digest = hashlib.sha256(self.ssh_target.encode("utf-8")).hexdigest()[:16]
        return self.control_dir / f"cm-{digest}.sock"

    def ensure_control_dir(self) -> Path:
        self.control_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.control_dir, 0o700)
        except OSError:
            pass
        return self.control_dir

    def ssh_base_args(self, *, extra_opts: Sequence[str] = ()) -> list[str]:
        self.ensure_control_dir()
        args = [
            self.ssh_bin,
            "-o", "ControlMaster=auto",
            "-o", f"ControlPath={self.control_path}",
            "-o", f"ControlPersist={self.control_persist}",
            "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={self.connect_timeout}",
            "-o", f"ServerAliveInterval={self.server_alive_interval}",
            "-o", f"ServerAliveCountMax={self.server_alive_count_max}",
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
        argv = [*self.ssh_base_args(extra_opts=extra_opts), self.ssh_target, remote_cmd]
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
            [self.ssh_bin, "-o", f"ControlPath={self.control_path}", "-O", "check", self.ssh_target],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
        )
        return res.returncode == 0

    def close_control(self) -> None:
        """Gracefully close the SSH ControlMaster connection and remove any stale socket."""
        if self.control_path.exists():
            subprocess.run(
                [self.ssh_bin, "-o", f"ControlPath={self.control_path}", "-O", "exit", self.ssh_target],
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
        cmd = f"mkdir -p {q}"
        if mode:
            cmd += f" && chmod {shlex.quote(mode)} {q}"
        self.run_remote(cmd, check=True, timeout=self.connect_timeout + 5)

    def upload_text(self, remote_path: str, content: str, *, mode: str = "0600", dir_mode: str = "0700") -> None:
        """Write UTF-8 text to `remote_path` via stdin pipe (no shell escaping of content)."""
        rp = str(remote_path)
        parent = os.path.dirname(rp)
        parts = []
        if parent:
            parts.append(f"mkdir -p {shlex.quote(parent)}")
            if dir_mode:
                parts.append(f"chmod {shlex.quote(dir_mode)} {shlex.quote(parent)}")
        tmp = f"{rp}.claudesec-tmp"
        parts.append(
            f"cat > {shlex.quote(tmp)} && chmod {shlex.quote(mode)} {shlex.quote(tmp)} "
            f"&& mv -f {shlex.quote(tmp)} {shlex.quote(rp)}"
        )
        self.run_remote(" && ".join(parts), stdin_text=content, check=True, timeout=self.connect_timeout + 15)

    @staticmethod
    def _format_cmd(cmd: Union[str, Sequence[str]], env: Optional[Mapping[str, str]] = None) -> str:
        return TmuxSessionHost._format_cmd(cmd, env)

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
        q_sess = shlex.quote(self.remote_session)
        q_sess_eq = shlex.quote(f"={self.remote_session}")
        q_sess_target = shlex.quote(f"={self.remote_session}:")
        q_name = shlex.quote(str(name))
        q_cwd = shlex.quote(str(cwd))
        q_cmd = shlex.quote(cmd_str)
        remote_script = (
            f"if tmux has-session -t {q_sess_eq} 2>/dev/null; then "
            f"tmux new-window -d -t {q_sess_target} -P -F '#{{window_id}}' -n {q_name} -c {q_cwd} {q_cmd}; "
            f"else "
            f"tmux new-session -d -s {q_sess} -P -F '#{{window_id}}' -n {q_name} -c {q_cwd} {q_cmd}; "
            f"fi"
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
        if bracketed_paste:
            # Pipe arbitrary text over stdin to `tmux load-buffer -` so Chinese, newlines,
            # quotes, and shell metacharacters are never interpreted by the remote shell.
            remote_cmd = (
                f"tmux load-buffer -b claudesec-send - && "
                f"tmux paste-buffer -p -d -b claudesec-send -t {q_target}"
            )
            self.run_remote(remote_cmd, stdin_text=text, check=True)
        else:
            remote_cmd = (
                f"tmux load-buffer -b claudesec-send - && "
                f"tmux paste-buffer -d -b claudesec-send -t {q_target}"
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


_HOST_FACTORIES: dict[str, Any] = {
    "tmux": TmuxSessionHost,
    "ssh-tmux": RemoteSessionHost,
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
