"""Unified Messaging Bus (UMB), Event-Driven Doorbell, Coalescing, and Claude UDS Send (Phase 0).

Implements design.md §1.2 and §1.4:
1. Envelope v2 enrichment (100% backward-compatible with existing `events/NNNNNN.json`)
2. Large payload offload (>32 KiB -> `blobs/<id:06d>.md` pointer, avoiding agy 48 KiB truncation)
3. Event-driven Doorbell (AF_UNIX SOCK_DGRAM + select) eliminating `sleep(1)` polling in `watch`
4. Micro-window batch coalescing (150-300ms window, <=36 KiB per batch)
5. Direct UDS peer messaging (`messagingSocketPath`) for Agy Secretary -> Claude Code Worker
6. Hub-and-Spoke ACL (`check_acl`) enforcing worker isolation except directed delegation
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import select
import socket
import tempfile
import time
from typing import Any, Callable, Mapping, Optional, Sequence

ENVELOPE_VERSION = 2
BLOB_OFFLOAD_BYTES = 32 * 1024       # 32 KiB: offload larger payloads to blobs/<id>.md
COALESCE_MAX_BYTES = 36 * 1024       # 36 KiB: stay safely below agy 48 KiB hook/tool truncation
COALESCE_DEFAULT_MS = 200            # 150-300ms micro-window
DOORBELL_FALLBACK_POLL_SECS = 30.0   # Safety fallback poll in case a datagram is missed

WAKE_POLICIES = ("immediate", "coalesce", "silent_batch")
PRIORITIES = ("urgent", "normal", "low")


# ---------- Envelope v2 & Large Payload Offload ----------

def offload_large_payload(
    text: str,
    event_home: Path,
    event_id: int,
    *,
    limit_bytes: int = BLOB_OFFLOAD_BYTES,
    zh: bool = True,
) -> tuple[str, Optional[str], str]:
    """If `text` exceeds `limit_bytes`, write full text atomically to `blobs/<id:06d>.md`.

    Returns `(inline_text, payload_ref, summary)`.
    When under the limit, returns `(text, None, summary)` unchanged.
    """
    raw = str(text)
    first_line = next((line.strip() for line in raw.splitlines() if line.strip()), "")
    summary = first_line[:200]
    encoded = raw.encode("utf-8")
    if len(encoded) <= limit_bytes:
        return raw, None, summary

    blobs_dir = Path(event_home) / "blobs"
    blobs_dir.mkdir(parents=True, exist_ok=True)
    blob_path = blobs_dir / f"{event_id:06d}.md"
    tmp = blob_path.with_name(f".{blob_path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(raw, encoding="utf-8")
        tmp.replace(blob_path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)

    # Keep a concise preview (<= 2 KiB) + pointer so the receiver immediately sees context
    preview_chars = 1500
    preview = raw[:preview_chars].rstrip()
    kb = len(encoded) / 1024.0
    if zh:
        note = (
            f"\n\n[claudesec UMB] 正文共 {kb:.1f} KiB，超过 {limit_bytes // 1024} KiB 上限，已完整落盘：{blob_path}\n"
            f"请按需读取该文件查看全文。"
        )
    else:
        note = (
            f"\n\n[claudesec UMB] Full payload ({kb:.1f} KiB) exceeded {limit_bytes // 1024} KiB and was saved to: {blob_path}\n"
            f"Read that file for the complete content."
        )
    return preview + note, str(blob_path), summary


def build_envelope(
    event_id: int,
    *,
    at: str,
    kind: str,
    fp: str,
    text: str,
    event_home: Optional[Path] = None,
    source: str = "system",
    target: str = "secretary",
    subtype: str = "",
    priority: str = "normal",
    wake_policy: Optional[str] = None,
    limit_bytes: int = BLOB_OFFLOAD_BYTES,
    zh: bool = True,
) -> dict[str, Any]:
    """Construct a backward-compatible Envelope v2 dict for `events/NNNNNN.json`."""
    if priority not in PRIORITIES:
        priority = "normal"
    if wake_policy not in WAKE_POLICIES:
        wake_policy = "immediate" if (kind == "error" or priority == "urgent") else "coalesce"

    inline_text = text
    payload_ref = None
    first_line = next((line.strip() for line in str(text).splitlines() if line.strip()), "")
    summary = first_line[:200]
    if event_home is not None and limit_bytes > 0:
        inline_text, payload_ref, summary = offload_large_payload(
            text, event_home, event_id, limit_bytes=limit_bytes, zh=zh
        )

    return {
        # Legacy v1 fields (100% preserved for existing readers & tests)
        "id": event_id,
        "at": at,
        "kind": kind,
        "status": "new",
        "fp": fp,
        "text": inline_text,
        # UMB Envelope v2 fields (design.md §1.2.1)
        "envelope_version": ENVELOPE_VERSION,
        "from": source,
        "to": target,
        "subtype": subtype,
        "priority": priority,
        "wake_policy": wake_policy,
        "summary": summary,
        "payload_ref": payload_ref,
        "retry_count": 0,
    }


# ---------- Hub-and-Spoke ACL (design.md §1.4) ----------

def check_acl(
    sender: str,
    target: str,
    *,
    delegator_of_sender: Optional[str] = None,
    delegator_of_target: Optional[str] = None,
    allow_peer: bool = False,
) -> tuple[bool, str]:
    """Enforce default Hub-and-Spoke worker communication boundaries.

    Allowed by default:
    - system -> any
    - secretary <-> worker:*
    - worker:sub -> worker:boss (when delegator_of_sender == boss)
    - worker:boss -> worker:sub (when delegator_of_target == boss)
    Denied by default:
    - peer worker:A <-> worker:B (unless allow_peer=True)
    """
    s = str(sender or "").strip()
    t = str(target or "").strip()
    if not s or not t:
        return False, "empty sender or target"
    if s == "system" or s.startswith("system:"):
        return True, "system"
    if s == "secretary" or t == "secretary":
        return True, "hub"
    if s.startswith("worker:") and t.startswith("worker:"):
        s_name = s.split(":", 1)[1]
        t_name = t.split(":", 1)[1]
        if s_name == t_name:
            return True, "self"
        if delegator_of_sender and delegator_of_sender == t_name:
            return True, "delegated_report"
        if delegator_of_target and delegator_of_target == s_name:
            return True, "delegator_send"
        if allow_peer:
            return True, "peer_allowed"
        return False, f"peer worker-to-worker messaging denied by Hub-and-Spoke ACL ({s} -> {t})"
    return True, "default"


# ---------- Event-Driven Doorbell (AF_UNIX SOCK_DGRAM) ----------

def doorbell_path(event_home: Path) -> Path:
    """Unix datagram socket path for `event_home`, staying safely under the 108-byte AF_UNIX limit."""
    resolved = Path(event_home).resolve()
    candidate = resolved / ".umb.doorbell.sock"
    if len(str(candidate).encode("utf-8")) < 100:
        return candidate
    uid = os.getuid() if hasattr(os, "getuid") else 0
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:20]
    return Path(tempfile.gettempdir()) / f"claudesec-db-{uid}-{digest}.sock"


def ring_doorbell(event_home: Path) -> bool:
    """Wake any `claudesec watch` waiting on `event_home` in <1ms. Safe no-op if none listening."""
    if not hasattr(socket, "AF_UNIX"):
        return False
    sock_path = doorbell_path(event_home)
    if not sock_path.exists():
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.setblocking(False)
            s.sendto(b"1", str(sock_path))
        return True
    except OSError:
        return False


class DoorbellListener:
    """Context manager that binds an AF_UNIX SOCK_DGRAM socket for zero-poll watch wakeups."""

    def __init__(self, event_home: Path):
        self._event_home = Path(event_home)
        self._path = doorbell_path(self._event_home)
        self._sock: Optional[socket.socket] = None

    @property
    def active(self) -> bool:
        return self._sock is not None

    def __enter__(self) -> "DoorbellListener":
        if not hasattr(socket, "AF_UNIX"):
            return self
        s: Optional[socket.socket] = None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(OSError):
                self._path.unlink()
            s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            s.bind(str(self._path))
            with contextlib.suppress(OSError):
                os.chmod(self._path, 0o600)
            s.setblocking(False)
            self._sock = s
        except OSError:
            if s is not None:
                with contextlib.suppress(OSError):
                    s.close()
            self._sock = None
        return self

    def wait(self, timeout: float) -> bool:
        """Wait up to `timeout` seconds for a doorbell ring. Returns True if rung."""
        if timeout <= 0:
            return False
        if self._sock is None:
            time.sleep(timeout)
            return False
        try:
            readable, _, _ = select.select([self._sock], [], [], timeout)
        except (OSError, ValueError):
            time.sleep(min(timeout, 0.2))
            return False
        if not readable:
            return False
        # Drain all queued datagrams
        while True:
            try:
                self._sock.recv(64)
            except BlockingIOError:
                break
            except OSError:
                break
        return True

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.close()
            self._sock = None
            with contextlib.suppress(OSError):
                self._path.unlink()


# ---------- Micro-Window Batch Coalescing ----------

def select_coalesced_batch(
    unread_events: Sequence[dict[str, Any]],
    *,
    max_bytes: int = COALESCE_MAX_BYTES,
) -> tuple[list[dict[str, Any]], int]:
    """Pick a contiguous prefix of unread events fitting within `max_bytes`.

    Always takes at least the first event so an oversized single event never stalls the queue.
    Returns `(batch, remaining_count)`.
    """
    if not unread_events:
        return [], 0
    batch: list[dict[str, Any]] = []
    total_bytes = 0
    for ev in unread_events:
        size = len(str(ev.get("text", "")).encode("utf-8")) + 128
        if batch and total_bytes + size > max_bytes:
            break
        batch.append(ev)
        total_bytes += size
    return batch, len(unread_events) - len(batch)


# ---------- Direct UDS Send: Agy Secretary -> Claude Code Worker (design.md §1.2.3) ----------

def send_via_claude_uds(
    session_info: Mapping[str, Any],
    text: str,
    *,
    sender: str = "secretary",
    claude_dir_path: Optional[Path] = None,
    socket_fn: Optional[Callable[[str, list[dict[str, Any]]], None]] = None,
) -> tuple[bool, str]:
    """Deliver a peer message directly to a live Claude Code worker via its `messagingSocketPath`.

    Avoids tmux bracketed paste when an agy (or Path B) secretary messages a Claude Code worker.
    Falls back cleanly (returns `(False, reason)`) when the socket is absent or errors out.
    """
    sock_path = session_info.get("messagingSocketPath") if isinstance(session_info, Mapping) else None
    if not sock_path:
        return False, "no messagingSocketPath in session info"

    frames: list[dict[str, Any]] = []
    pid = session_info.get("pid")
    if claude_dir_path is not None and pid is not None:
        with contextlib.suppress(OSError, ValueError, StopIteration, AttributeError):
            key_file = next((Path(claude_dir_path) / "sessions").glob(f"{pid}.*.key"))
            token = json.loads(key_file.read_text()).get("peerToken")
            if token:
                frames.append({"type": "auth", "token": token})

    frame: dict[str, Any] = {
        "type": "message",
        "from": sender,
        "text": text,
    }
    if session_info.get("sessionId"):
        frame["session_id"] = session_info["sessionId"]
    frames.append(frame)

    def _default_socket_write(path: str, payload_frames: list[dict[str, Any]]) -> None:
        with socket.socket(socket.AF_UNIX) as c:
            c.settimeout(5)
            c.connect(path)
            c.sendall("".join(json.dumps(f) + "\n" for f in payload_frames).encode("utf-8"))

    writer = socket_fn or _default_socket_write
    try:
        writer(str(sock_path), frames)
        return True, "uds"
    except OSError as e:
        return False, f"messaging socket error: {e}"
