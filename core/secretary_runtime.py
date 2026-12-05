"""SecretaryRuntime abstraction (Phase 0).

Isolates secretary engine differences (Claude Code, ttadk Claude, Antigravity,
and future Path B direct-API model-agnostic secretary engines from design.md §6.3)
behind a single symmetrical interface instead of scattering `if secretary_agent() == "agy"`.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence, runtime_checkable


@runtime_checkable
class SecretaryRuntime(Protocol):
    """Unified runtime interface for the Secretary session (design.md §1.2.4 & §6)."""

    name: str
    is_claude_code: bool
    uses_event_queue: bool
    supports_native_send_message: bool

    def start_cmd(
        self,
        cfg: Mapping[str, Any],
        resume: Optional[str] = None,
        extra_args: Sequence[str] = (),
    ) -> list[str]: ...

    def build_env(self, cfg: Mapping[str, Any]) -> dict[str, str]: ...

    def run_loop(
        self,
        new: bool = False,
        extra_args: Sequence[str] = (),
        wait_pids: Sequence[str] = (),
        replace: bool = False,
    ) -> Any: ...

    def deliver_event(
        self,
        text: str,
        *,
        kind: Optional[str] = None,
        key: Optional[str] = None,
        priority: str = "normal",
        wake_policy: str = "immediate",
        source: str = "system",
    ) -> Any: ...

    def inject_turn_context(self, items: Sequence[str]) -> dict[str, Any]: ...

    def idle_since(self) -> Optional[float]: ...

    def ask_user_gate(self) -> str: ...

    def on_switch_from(self, previous: str) -> None: ...

    def cleanup(self) -> None: ...


class ClaudeCodeSecretaryRuntime:
    """SecretaryRuntime for Claude Code (`claude` and `ttadk`)."""

    is_claude_code = True
    uses_event_queue = False
    supports_native_send_message = True

    def __init__(self, name: str = "claude", cs: Any = None):
        self.name = name
        self._cs = cs

    def start_cmd(
        self,
        cfg: Mapping[str, Any],
        resume: Optional[str] = None,
        extra_args: Sequence[str] = (),
    ) -> list[str]:
        cs = self._cs
        if self.name == "ttadk":
            model = cs.ttadk_secretary_model(cfg) if cs else str(cfg.get("ttadk_secretary_model") or cfg.get("secretary_model") or "gemini-4-neon")
            cmd = ["ttadk", "claude", "-m", model, "--", "-n", cfg.get("secretary_name", "secretary")]
        else:
            cmd = ["claude", "-n", cfg.get("secretary_name", "secretary")]
        if resume:
            cmd += ["--resume", resume]
        cmd += list(extra_args)
        return cmd

    def build_env(self, cfg: Mapping[str, Any]) -> dict[str, str]:
        if self._cs is not None:
            return dict(self._cs.secretary_env())
        return {"CLAUDESEC_SECRETARY": "1"}

    def run_loop(
        self,
        new: bool = False,
        extra_args: Sequence[str] = (),
        wait_pids: Sequence[str] = (),
        replace: bool = False,
    ) -> Any:
        if self._cs is None:
            raise RuntimeError("ClaudeCodeSecretaryRuntime requires bound claudesec module to run_loop")
        args = SimpleNamespace(
            new=new,
            replace=replace,
            secretary_agent=self.name,
            wait_pid=list(wait_pids),
            extra_args=list(extra_args),
        )
        return self._cs.run_secretary(args)

    def deliver_event(
        self,
        text: str,
        *,
        kind: Optional[str] = None,
        key: Optional[str] = None,
        priority: str = "normal",
        wake_policy: str = "immediate",
        source: str = "system",
    ) -> Any:
        if self._cs is None:
            return None
        if wake_policy == "silent_batch":
            # PROGRESS goes to progress-inbox.jsonl (picked up on UserPromptSubmit)
            return None
        return self._cs.raise_alert_file(text, key=key)

    def inject_turn_context(self, items: Sequence[str]) -> dict[str, Any]:
        parts = [str(x) for x in items if x]
        if not parts:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": "\n\n".join(parts),
            }
        }

    def idle_since(self) -> Optional[float]:
        if self._cs is None:
            return None
        mins = self._cs.secretary_idle_minutes()
        if mins is None:
            return None
        import time
        return time.time() - mins * 60.0

    def ask_user_gate(self) -> str:
        return "AskUserQuestion"

    def on_switch_from(self, previous: str) -> None:
        if self._cs is not None and previous == "agy":
            self._cs.events_to_alerts()

    def cleanup(self) -> None:
        if self._cs is not None:
            self._cs.stop_stale_event_watches()


class AgySecretaryRuntime:
    """SecretaryRuntime for Antigravity (`agy`)."""

    name = "agy"
    is_claude_code = False
    uses_event_queue = True
    supports_native_send_message = False

    def __init__(self, cs: Any = None):
        self._cs = cs

    def start_cmd(
        self,
        cfg: Mapping[str, Any],
        resume: Optional[str] = None,
        extra_args: Sequence[str] = (),
    ) -> list[str]:
        if self._cs is not None:
            _exe, argv = self._cs.agy_secretary_argv(cfg, sid=resume, extra_args=extra_args)
            return list(argv)
        cmd = ["agy"]
        if resume:
            cmd += ["--resume", resume]
        cmd += list(extra_args)
        return cmd

    def build_env(self, cfg: Mapping[str, Any]) -> dict[str, str]:
        if self._cs is not None:
            return dict(self._cs.agy_secretary_env())
        return {"CLAUDESEC_SECRETARY": "1"}

    def run_loop(
        self,
        new: bool = False,
        extra_args: Sequence[str] = (),
        wait_pids: Sequence[str] = (),
        replace: bool = False,
    ) -> Any:
        if self._cs is None:
            raise RuntimeError("AgySecretaryRuntime requires bound claudesec module to run_loop")
        args = SimpleNamespace(
            new=new,
            replace=replace,
            secretary_agent=self.name,
            wait_pid=list(wait_pids),
            extra_args=list(extra_args),
        )
        return self._cs.run_agy_secretary(args, self._cs.config())

    def deliver_event(
        self,
        text: str,
        *,
        kind: Optional[str] = None,
        key: Optional[str] = None,
        priority: str = "normal",
        wake_policy: str = "immediate",
        source: str = "system",
    ) -> Any:
        if self._cs is None:
            return None
        return self._cs.record_event(
            text, kind=kind, key=key,
            priority=priority, wake_policy=wake_policy, source=source,
        )

    def inject_turn_context(self, items: Sequence[str]) -> dict[str, Any]:
        parts = [str(x) for x in items if x]
        if not parts:
            return {}
        if self._cs is not None and hasattr(self._cs, "agy_inject_steps"):
            return self._cs.agy_inject_steps(*parts)
        return {"injectSteps": [{"systemMessage": {"systemMessage": p}} for p in parts]}

    def idle_since(self) -> Optional[float]:
        if self._cs is None:
            return None
        st = self._cs.read_agy_secretary_state()
        if st.get("status") == "idle" and isinstance(st.get("updated_at"), (int, float)):
            return float(st["updated_at"])
        return None

    def ask_user_gate(self) -> str:
        return "ask_question"

    def on_switch_from(self, previous: str) -> None:
        if self._cs is not None and previous != "agy":
            self._cs.alerts_to_events()

    def cleanup(self) -> None:
        if self._cs is not None:
            self._cs.stop_stale_event_watches()


class DirectApiSecretaryRuntimeBase:
    """Base contract for Path B direct-API model-agnostic lightweight secretary engines (design.md §6.3).

    Phase 1/2 implementations (e.g., Gemini API / Anthropic API / OpenAI-compatible
    ModelProvider) subclass this to get:
    - 0ms UMB doorbell wakeup directly into the in-process event loop (no PTY paste,
      no background `claudesec watch`, no `asyncRewake`)
    - Unbounded structured turn context injection (no 48 KiB hook truncation)
    - Native `ask_user` tool routing to TUI / Desktop Cockpit decision cards.
    """

    name = "api"
    is_claude_code = False
    uses_event_queue = True
    supports_native_send_message = False

    def __init__(self, cs: Any = None, on_event: Optional[Callable[[dict[str, Any]], None]] = None):
        self._cs = cs
        self._on_event = on_event
        self._last_idle_at: Optional[float] = None

    def start_cmd(
        self,
        cfg: Mapping[str, Any],
        resume: Optional[str] = None,
        extra_args: Sequence[str] = (),
    ) -> list[str]:
        return []  # Runs in-process inside the Daemon; no external CLI subprocess.

    def build_env(self, cfg: Mapping[str, Any]) -> dict[str, str]:
        return {"CLAUDESEC_SECRETARY": "1"}

    def run_loop(
        self,
        new: bool = False,
        extra_args: Sequence[str] = (),
        wait_pids: Sequence[str] = (),
        replace: bool = False,
    ) -> Any:
        raise NotImplementedError("DirectApiSecretaryRuntimeBase.run_loop is implemented in Phase 1 Daemon")

    def deliver_event(
        self,
        text: str,
        *,
        kind: Optional[str] = None,
        key: Optional[str] = None,
        priority: str = "normal",
        wake_policy: str = "immediate",
        source: str = "system",
    ) -> Any:
        ev_id = None
        if self._cs is not None:
            ev_id = self._cs.record_event(
                text, kind=kind, key=key,
                priority=priority, wake_policy=wake_policy, source=source,
            )
        if self._on_event is not None:
            self._on_event({
                "id": ev_id, "text": text, "kind": kind, "key": key,
                "priority": priority, "wake_policy": wake_policy, "source": source,
            })
        return ev_id

    def inject_turn_context(self, items: Sequence[str]) -> dict[str, Any]:
        return {"messages": [{"role": "system", "content": str(x)} for x in items if x]}

    def idle_since(self) -> Optional[float]:
        return self._last_idle_at

    def ask_user_gate(self) -> str:
        return "ask_user"

    def on_switch_from(self, previous: str) -> None:
        if self._cs is not None and previous != self.name:
            self._cs.alerts_to_events()

    def cleanup(self) -> None:
        pass


_RUNTIME_FACTORIES: dict[str, Callable[..., SecretaryRuntime]] = {
    "claude": lambda cs=None: ClaudeCodeSecretaryRuntime(name="claude", cs=cs),
    "ttadk": lambda cs=None: ClaudeCodeSecretaryRuntime(name="ttadk", cs=cs),
    "agy": lambda cs=None: AgySecretaryRuntime(cs=cs),
}


def register_secretary_runtime(name: str, factory: Callable[..., SecretaryRuntime]) -> None:
    """Register a custom SecretaryRuntime (e.g. Path B direct API engine)."""
    _RUNTIME_FACTORIES[str(name).strip().lower()] = factory


def get_secretary_runtime(
    agent_name: Optional[str] = None,
    cfg: Optional[Mapping[str, Any]] = None,
    cs: Any = None,
) -> SecretaryRuntime:
    """Resolve the SecretaryRuntime for the active or requested secretary engine."""
    if agent_name is None:
        if cs is not None:
            agent_name = cs.secretary_agent(cfg)
        else:
            agent_name = str((cfg or {}).get("secretary_agent") or "claude").strip().lower()
    key = str(agent_name).strip().lower()
    factory = _RUNTIME_FACTORIES.get(key)
    if factory is None:
        known = ", ".join(sorted(_RUNTIME_FACTORIES))
        raise ValueError(f"unsupported secretary runtime {agent_name!r}; expected one of: {known}")
    return factory(cs=cs)
