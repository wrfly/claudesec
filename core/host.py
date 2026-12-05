"""SessionHost abstraction and TmuxSessionHost implementation (Phase 0).

Encapsulates terminal multiplexer operations (window/pane lifecycle, input delivery,
screen capture, focus, dashboard/sidebar layout) behind a clean `SessionHost`
protocol so Phase 1 can plug in `PtyDaemonHost` without touching control-plane logic.
"""
from __future__ import annotations

from dataclasses import dataclass, field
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


_HOST_FACTORIES: dict[str, Any] = {
    "tmux": TmuxSessionHost,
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
