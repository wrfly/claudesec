"""Four-stage multi-engine task router & quota/error circuit breaker (Phase 0).

Implements design.md §1.3:
- Stage 1: Hard constraints & explicit `--agent` / `--model` / `--discuss` / sensitive-task guards
- Stage 2: Semantic task profile (`interactive` | `autonomous` | `deep_reason` | `fast_cheap`)
- Stage 3: Real-time availability, concurrency, quota (>10% remaining), and 3-in-10m / 5m circuit breaker
- Auditable `RouteDecision` explaining why candidate X was chosen and why earlier candidates were skipped.
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Mapping, Optional, Sequence

ROUTING_PROFILES = ("interactive", "autonomous", "deep_reason", "fast_cheap")
DISCUSS_CAPABLE_AGENTS = frozenset({"claude", "ttadk", "ferry", "ark", "agy"})
TRUSTED_PRIMARY_AGENTS = frozenset({"claude", "agy", "ttadk", "ferry"})

# Default candidate chains per tier (design.md §1.3.1); None model uses the agent's configured default.
DEFAULT_PROFILE_CHAINS: dict[str, list[tuple[str, Optional[str]]]] = {
    "interactive": [
        ("ttadk", None),
        ("agy", None),
        ("ferry", None),
        ("claude", None),
    ],
    "autonomous": [
        ("cursor", None),
        ("agy", None),
        ("codex", None),
        ("ttadk", None),
        ("claude", None),
    ],
    "deep_reason": [
        ("claude", "claude-opus-4-6"),
        ("agy", None),
        ("codex", None),
        ("ferry", None),
    ],
    "fast_cheap": [
        ("ttadk", None),
        ("ark", None),
        ("ferry", None),
        ("claude", "claude-haiku-4-5"),
    ],
}

# Lightweight deterministic keyword heuristics for Stage 2 when auto_route is enabled without --profile
_DEEP_REASON_RE = re.compile(
    r"架构|重构设计|并发\s*bug|死锁|安全审计|根因|疑难|architecture|deadlock|race condition|security audit|root cause",
    re.IGNORECASE,
)
_FAST_CHEAP_RE = re.compile(
    r"初审|盘点|整理日志|grep|只读调研|小\s*bug|typo|lint|format|review mr|review pr|read-only",
    re.IGNORECASE,
)
_AUTONOMOUS_RE = re.compile(
    r"单测|全量测试|实现.*并跑测|按设计稿|unittest|pytest|cargo test|go test|acceptance|end-to-end",
    re.IGNORECASE,
)


@dataclass
class RouteDecision:
    """Auditable result of multi-engine routing."""
    agent: Optional[str]          # None means plain Claude Code ("claude")
    model: Optional[str]
    profile: Optional[str]
    reason: str
    skipped: list[str] = field(default_factory=list)


class CircuitBreaker:
    """Per-(engine, model) sliding-window circuit breaker (design.md §1.3.2).

    Default policy: >= 3 failures within 600s (10 min) trips the circuit for 300s (5 min).
    State is persisted atomically in `<home>/router-health.json`.
    """

    def __init__(
        self,
        state_path: Path,
        *,
        failure_threshold: int = 3,
        window_secs: float = 600.0,
        cooldown_secs: float = 300.0,
    ):
        self.path = Path(state_path)
        self.failure_threshold = max(1, int(failure_threshold))
        self.window_secs = float(window_secs)
        self.cooldown_secs = float(cooldown_secs)

    @staticmethod
    def key(engine: str, model: Optional[str] = None) -> str:
        eng = str(engine or "claude").strip().lower()
        mod = str(model or "*").strip().lower()
        return f"{eng}:{mod}"

    def _load(self) -> dict[str, Any]:
        with contextlib.suppress(OSError, ValueError):
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        return {}

    def _save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)

    @contextlib.contextmanager
    def _locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        with open(lock_path, "a", encoding="utf-8") as lock_file:
            if fcntl is not None:
                fcntl.flock(lock_file, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if fcntl is not None:
                    with contextlib.suppress(OSError):
                        fcntl.flock(lock_file, fcntl.LOCK_UN)

    def record_failure(
        self,
        engine: str,
        model: Optional[str] = None,
        reason: str = "",
        *,
        now_ts: Optional[float] = None,
    ) -> bool:
        """Record one failure; returns True if the circuit is now open (tripped)."""
        ts = time.time() if now_ts is None else float(now_ts)
        k = self.key(engine, model)
        with self._locked():
            data = self._load()
            entry = data.get(k) if isinstance(data.get(k), dict) else {}
            cutoff = ts - self.window_secs
            failures = [t for t in (entry.get("failures") or []) if isinstance(t, (int, float)) and t >= cutoff]
            failures.append(ts)
            tripped_until = float(entry.get("tripped_until") or 0.0)
            if len(failures) >= self.failure_threshold:
                tripped_until = max(tripped_until, ts + self.cooldown_secs)
            data[k] = {
                "failures": failures[-20:],
                "tripped_until": tripped_until,
                "last_reason": str(reason or "")[:200],
                "updated_at": ts,
            }
            self._save(data)
            return tripped_until > ts

    def record_success(
        self,
        engine: str,
        model: Optional[str] = None,
        *,
        now_ts: Optional[float] = None,
    ) -> None:
        """Clear failure history and close the circuit for `(engine, model)`."""
        k = self.key(engine, model)
        with self._locked():
            data = self._load()
            if k in data:
                data.pop(k, None)
                self._save(data)

    def is_open(
        self,
        engine: str,
        model: Optional[str] = None,
        *,
        now_ts: Optional[float] = None,
    ) -> tuple[bool, str]:
        """Return `(True, reason)` if `(engine, model)` or `(engine, '*')` is currently tripped."""
        ts = time.time() if now_ts is None else float(now_ts)
        data = self._load()
        keys = [self.key(engine, model)]
        wild = self.key(engine, None)
        if wild not in keys:
            keys.append(wild)
        for k in keys:
            entry = data.get(k)
            if not isinstance(entry, dict):
                continue
            until = float(entry.get("tripped_until") or 0.0)
            if until > ts:
                rem = int(until - ts)
                why = entry.get("last_reason") or "recent errors"
                return True, f"circuit open for {rem}s ({why})"
        return False, ""


def infer_profile(task: str, *, discuss: bool = False) -> str:
    """Deterministically infer a routing tier from task text (0 LLM tokens)."""
    if discuss:
        return "interactive"
    text = str(task or "")
    if _DEEP_REASON_RE.search(text):
        return "deep_reason"
    if _FAST_CHEAP_RE.search(text):
        return "fast_cheap"
    if _AUTONOMOUS_RE.search(text):
        return "autonomous"
    return "interactive"


def profile_candidates(profile: str, cfg: Optional[Mapping[str, Any]] = None) -> list[tuple[str, Optional[str]]]:
    """Resolve candidate `(engine, model)` chain for `profile` from config or defaults."""
    routing_cfg = (cfg or {}).get("routing")
    if isinstance(routing_cfg, Mapping):
        profiles = routing_cfg.get("profiles")
        if isinstance(profiles, Mapping) and profile in profiles:
            raw = profiles[profile]
            parsed: list[tuple[str, Optional[str]]] = []
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, str):
                        parsed.append((item.strip().lower(), None))
                    elif isinstance(item, Mapping) and item.get("agent"):
                        parsed.append((str(item["agent"]).strip().lower(), item.get("model")))
                    elif isinstance(item, (list, tuple)) and len(item) >= 1:
                        parsed.append((str(item[0]).strip().lower(), item[1] if len(item) > 1 else None))
            if parsed:
                return parsed
    return list(DEFAULT_PROFILE_CHAINS.get(profile, DEFAULT_PROFILE_CHAINS["interactive"]))


def route_task(
    *,
    task: str,
    cfg: Mapping[str, Any],
    agents: Mapping[str, Any],
    explicit_agent: Optional[str] = None,
    explicit_model: Optional[str] = None,
    profile: Optional[str] = None,
    discuss: bool = False,
    sensitive: bool = False,
    breaker: Optional[CircuitBreaker] = None,
    quota_check: Optional[Callable[[str, Optional[str]], tuple[bool, str]]] = None,
    room_check: Optional[Callable[[Any], tuple[bool, str]]] = None,
    fallback_default: Optional[Callable[[Mapping[str, Any], Optional[str]], Optional[str]]] = None,
    now_ts: Optional[float] = None,
) -> RouteDecision:
    """Execute the 4-stage routing pipeline (Stages 1-3 at spawn time).

    Respects existing config.json:
    - If `explicit_agent` is set: always honor it (Stage 1).
    - If neither `profile` nor `cfg['routing']['auto_route']` is active: delegate to
      `fallback_default(cfg, explicit_model)` for 100% backward compatibility.
    """
    # Stage 1: Explicit user/secretary specification always wins
    if explicit_agent:
        return RouteDecision(
            agent=explicit_agent,
            model=explicit_model,
            profile=profile,
            reason=f"explicit --agent {explicit_agent}",
        )

    routing_cfg = cfg.get("routing") if isinstance(cfg.get("routing"), Mapping) else {}
    auto_route = bool(routing_cfg.get("auto_route", False))

    if not profile and not auto_route:
        legacy = fallback_default(cfg, explicit_model) if fallback_default else cfg.get("spawn_agent")
        if legacy == "claude":
            legacy = None
        return RouteDecision(
            agent=legacy,
            model=explicit_model,
            profile=None,
            reason="legacy default (spawn_agent / claude)",
        )

    # Stage 2: Determine profile tier
    chosen_profile = str(profile or infer_profile(task, discuss=discuss)).strip().lower()
    if chosen_profile not in ROUTING_PROFILES:
        raise ValueError(f"unknown routing profile {chosen_profile!r}; expected one of {', '.join(ROUTING_PROFILES)}")

    candidates = profile_candidates(chosen_profile, cfg)
    skipped: list[str] = []

    # Stage 3: Health, constraint, quota, concurrency & circuit-breaker filtering
    for eng, cand_model in candidates:
        effective_model = explicit_model or cand_model
        if discuss and eng not in DISCUSS_CAPABLE_AGENTS:
            skipped.append(f"{eng}: does not support discuss mode")
            continue
        if sensitive and eng not in TRUSTED_PRIMARY_AGENTS:
            skipped.append(f"{eng}: excluded for sensitive task")
            continue
        agent_obj = agents.get(eng)
        if agent_obj is None:
            skipped.append(f"{eng}: agent not registered")
            continue
        try:
            avail_ok, avail_why = agent_obj.available()
        except Exception as e:
            avail_ok, avail_why = False, str(e)
        if not avail_ok:
            skipped.append(f"{eng}: unavailable ({avail_why or 'not installed'})")
            continue

        if breaker is not None:
            opened, open_why = breaker.is_open(eng, effective_model, now_ts=now_ts)
            if opened:
                skipped.append(f"{eng}({effective_model or 'default'}): {open_why}")
                continue

        if room_check is not None:
            room_ok, room_why = room_check(agent_obj)
            if not room_ok:
                skipped.append(f"{eng}: {room_why}")
                continue

        if quota_check is not None:
            q_ok, q_why = quota_check(eng, effective_model)
            if not q_ok:
                skipped.append(f"{eng}: {q_why}")
                continue

        return RouteDecision(
            agent=None if eng == "claude" else eng,
            model=effective_model,
            profile=chosen_profile,
            reason=f"profile={chosen_profile} selected {eng}"
                   + (f" ({effective_model})" if effective_model else "")
                   + (f"; skipped {len(skipped)}" if skipped else ""),
            skipped=skipped,
        )

    # All candidates filtered out -> fall back to legacy default with full audit trail
    legacy = fallback_default(cfg, explicit_model) if fallback_default else None
    if legacy == "claude":
        legacy = None
    return RouteDecision(
        agent=legacy,
        model=explicit_model,
        profile=chosen_profile,
        reason=f"profile={chosen_profile} all candidates filtered; fallback to {legacy or 'claude'}",
        skipped=skipped,
    )
