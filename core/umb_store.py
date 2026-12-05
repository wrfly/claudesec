"""SQLite WAL Unified Messaging Bus (UMB) persistent store (Phase 1).

Implements design.md §1.2:
- SQLite WAL storage (`<home>/umb.db`) for durable, concurrent event persistence
- Full backward compatibility with existing `events/NNNNNN.json` file queues
- Large payload offload (>32 KiB -> `blobs/`) via `core.umb.offload_large_payload`
- Hub-and-Spoke ACL enforcement via `core.umb.check_acl`
- 0ms in-process pub-sub callbacks for Daemon WebSocket & Path B Direct Secretary
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Callable, Mapping, Optional, Sequence, Union

from core.umb import (
    BLOB_OFFLOAD_BYTES,
    ENVELOPE_VERSION,
    PRIORITIES,
    WAKE_POLICIES,
    check_acl,
    offload_large_payload,
    ring_doorbell,
)

EventCallback = Callable[[dict[str, Any]], None]

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'system',
    kind TEXT NOT NULL DEFAULT 'report',
    subtype TEXT NOT NULL DEFAULT '',
    priority TEXT NOT NULL DEFAULT 'normal',
    wake_policy TEXT NOT NULL DEFAULT 'coalesce',
    fp TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'new',
    summary TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    payload_ref TEXT,
    conv_id TEXT NOT NULL DEFAULT '',
    retry_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    delivered_at TEXT,
    acked_at TEXT,
    legacy_file_id INTEGER,
    meta_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_events_target_status ON events(target, status, id);
CREATE INDEX IF NOT EXISTS idx_events_target_fp ON events(target, fp);
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_target_legacy ON events(target, legacy_file_id)
    WHERE legacy_file_id IS NOT NULL;
"""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _fingerprint(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()[:24]


class UmbSqliteStore:
    """Thread-safe SQLite WAL event store with legacy `events/*.json` compatibility."""

    def __init__(
        self,
        home: Path,
        *,
        db_path: Optional[Path] = None,
        blob_limit_bytes: int = BLOB_OFFLOAD_BYTES,
    ):
        self.home = Path(home)
        self.db_path = Path(db_path) if db_path else (self.home / "umb.db")
        self.blob_limit_bytes = int(blob_limit_bytes)
        self._lock = threading.RLock()
        self._subscribers: list[tuple[Optional[str], EventCallback]] = []
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.executescript(_SCHEMA_SQL)
                conn.commit()
            finally:
                conn.close()

    def journal_mode(self) -> str:
        """Return active SQLite journal mode (expected: 'wal')."""
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("PRAGMA journal_mode").fetchone()
                return str(row[0]).lower() if row else ""
            finally:
                conn.close()

    # ---------- Pub/Sub (0ms in-process wakeup) ----------

    def subscribe(self, callback: EventCallback, *, target: Optional[str] = None) -> Callable[[], None]:
        """Register an in-process listener invoked immediately on new events.

        If `target` is given (e.g. 'secretary'), only events for that target are delivered.
        Returns an unsubscribe callable.
        """
        entry = (target, callback)
        with self._lock:
            self._subscribers.append(entry)

        def _unsubscribe() -> None:
            with self._lock:
                with contextlib.suppress(ValueError):
                    self._subscribers.remove(entry)

        return _unsubscribe

    def _notify_subscribers(self, event: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subscribers)
        ev_target = event.get("to")
        for sub_target, cb in subs:
            if sub_target is not None and sub_target != ev_target:
                continue
            with contextlib.suppress(Exception):
                cb(dict(event))

    # ---------- Event Write & Dedup ----------

    @staticmethod
    def _row_to_envelope(row: sqlite3.Row) -> dict[str, Any]:
        meta: dict[str, Any] = {}
        with contextlib.suppress(ValueError, TypeError):
            parsed = json.loads(row["meta_json"] or "{}")
            if isinstance(parsed, dict):
                meta = parsed
        return {
            "id": int(row["id"]),
            "at": row["created_at"],
            "created_at": row["created_at"],
            "kind": row["kind"],
            "status": row["status"],
            "fp": row["fp"],
            "text": row["text"],
            "envelope_version": ENVELOPE_VERSION,
            "from": row["source"],
            "to": row["target"],
            "subtype": row["subtype"],
            "priority": row["priority"],
            "wake_policy": row["wake_policy"],
            "summary": row["summary"],
            "payload_ref": row["payload_ref"],
            "conv_id": row["conv_id"],
            "retry_count": int(row["retry_count"]),
            "delivered_at": row["delivered_at"],
            "acked_at": row["acked_at"],
            "legacy_file_id": row["legacy_file_id"],
            "meta": meta,
        }

    def publish(
        self,
        text: str,
        *,
        source: str = "system",
        target: str = "secretary",
        kind: str = "report",
        subtype: str = "",
        priority: str = "normal",
        wake_policy: Optional[str] = None,
        key: Optional[str] = None,
        conv_id: str = "",
        meta: Optional[Mapping[str, Any]] = None,
        enforce_acl: bool = True,
        delegator_of_sender: Optional[str] = None,
        delegator_of_target: Optional[str] = None,
        allow_peer: bool = False,
        ring: bool = True,
    ) -> dict[str, Any]:
        """Persist one event in SQLite WAL, deduplicate, ring doorbell, and notify subscribers."""
        if enforce_acl:
            ok, why = check_acl(
                source,
                target,
                delegator_of_sender=delegator_of_sender,
                delegator_of_target=delegator_of_target,
                allow_peer=allow_peer,
            )
            if not ok:
                raise PermissionError(why)

        if priority not in PRIORITIES:
            priority = "normal"
        if wake_policy not in WAKE_POLICIES:
            wake_policy = "immediate" if (kind == "error" or priority == "urgent") else "coalesce"

        fp = key or _fingerprint(text)
        created_at = _utc_now_iso()
        meta_json = json.dumps(dict(meta or {}), ensure_ascii=False)

        event: dict[str, Any]
        inserted = False
        with self._lock:
            conn = self._connect()
            try:
                # Dedup matching existing record_event semantics:
                # - keyed events never re-fire once recorded (even if acked)
                # - unkeyed events dedup while status in ('new', 'delivered')
                if key:
                    dup = conn.execute(
                        "SELECT * FROM events WHERE target = ? AND fp = ? ORDER BY id DESC LIMIT 1",
                        (target, fp),
                    ).fetchone()
                else:
                    dup = conn.execute(
                        "SELECT * FROM events WHERE target = ? AND fp = ? AND status IN ('new', 'delivered') "
                        "ORDER BY id DESC LIMIT 1",
                        (target, fp),
                    ).fetchone()
                if dup is not None:
                    return self._row_to_envelope(dup)

                cur = conn.execute(
                    """
                    INSERT INTO events (
                        target, source, kind, subtype, priority, wake_policy, fp,
                        status, summary, text, payload_ref, conv_id, retry_count,
                        created_at, meta_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'new', '', ?, NULL, ?, 0, ?, ?)
                    """,
                    (
                        target,
                        source,
                        kind,
                        subtype,
                        priority,
                        wake_policy,
                        fp,
                        str(text),
                        conv_id,
                        created_at,
                        meta_json,
                    ),
                )
                ev_id = int(cur.lastrowid)
                inline_text, payload_ref, summary = offload_large_payload(
                    str(text),
                    self.home,
                    ev_id,
                    limit_bytes=self.blob_limit_bytes,
                )
                conn.execute(
                    "UPDATE events SET text = ?, payload_ref = ?, summary = ? WHERE id = ?",
                    (inline_text, payload_ref, summary, ev_id),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM events WHERE id = ?", (ev_id,)).fetchone()
                event = self._row_to_envelope(row)
                inserted = True
            finally:
                conn.close()

        if inserted:
            if ring:
                with contextlib.suppress(Exception):
                    event_dir = self.home if target == "secretary" else (self.home / "workers" / target.split(":", 1)[-1])
                    ring_doorbell(event_dir)
            self._notify_subscribers(event)
        return event

    # ---------- Query & State Transitions ----------

    def get_event(self, event_id: int) -> Optional[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM events WHERE id = ?", (int(event_id),)).fetchone()
                return self._row_to_envelope(row) if row is not None else None
            finally:
                conn.close()

    def list_events(
        self,
        *,
        target: Optional[str] = None,
        status: Optional[Union[str, Sequence[str]]] = None,
        since_id: int = 0,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses = ["id > ?"]
        params: list[Any] = [int(since_id)]
        if target is not None:
            clauses.append("target = ?")
            params.append(target)
        if status is not None:
            if isinstance(status, str):
                clauses.append("status = ?")
                params.append(status)
            else:
                st_list = [str(s) for s in status]
                if st_list:
                    placeholders = ",".join("?" for _ in st_list)
                    clauses.append(f"status IN ({placeholders})")
                    params.extend(st_list)
        sql = f"SELECT * FROM events WHERE {' AND '.join(clauses)} ORDER BY id ASC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(sql, params).fetchall()
                return [self._row_to_envelope(r) for r in rows]
            finally:
                conn.close()

    def mark_delivered(self, event_ids: Sequence[int], *, conv_id: str = "") -> int:
        ids = [int(i) for i in event_ids]
        if not ids:
            return 0
        ts = _utc_now_iso()
        placeholders = ",".join("?" for _ in ids)
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    f"UPDATE events SET status = 'delivered', delivered_at = ?, conv_id = COALESCE(NULLIF(?, ''), conv_id) "
                    f"WHERE id IN ({placeholders}) AND status = 'new'",
                    [ts, conv_id, *ids],
                )
                conn.commit()
                return cur.rowcount
            finally:
                conn.close()

    def mark_acked(self, event_ids: Sequence[int]) -> int:
        ids = [int(i) for i in event_ids]
        if not ids:
            return 0
        ts = _utc_now_iso()
        placeholders = ",".join("?" for _ in ids)
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    f"UPDATE events SET status = 'acked', acked_at = ? "
                    f"WHERE id IN ({placeholders}) AND status IN ('new', 'delivered')",
                    [ts, *ids],
                )
                conn.commit()
                return cur.rowcount
            finally:
                conn.close()

    def requeue(self, event_ids: Sequence[int]) -> int:
        """Roll delivered events back to 'new' and increment retry_count (e.g. after turn error)."""
        ids = [int(i) for i in event_ids]
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    f"UPDATE events SET status = 'new', delivered_at = NULL, retry_count = retry_count + 1 "
                    f"WHERE id IN ({placeholders}) AND status = 'delivered'",
                    ids,
                )
                conn.commit()
                return cur.rowcount
            finally:
                conn.close()

    # ---------- Compatibility with legacy `events/NNNNNN.json` ----------

    def sync_from_legacy_events(self, event_home: Optional[Path] = None, *, target: str = "secretary") -> int:
        """Import any legacy `events/NNNNNN.json` files not yet present in SQLite WAL.

        Safe to call repeatedly (idempotent via `(target, legacy_file_id)` unique index).
        """
        root = Path(event_home) if event_home else self.home
        ev_dir = root / "events"
        if not ev_dir.is_dir():
            return 0
        imported = 0
        files = sorted(p for p in ev_dir.glob("*.json") if p.stem.isdigit())
        if not files:
            return 0
        with self._lock:
            conn = self._connect()
            try:
                for path in files:
                    legacy_id = int(path.stem)
                    try:
                        rec = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    if not isinstance(rec, dict):
                        continue
                    ev_target = str(rec.get("to") or target)
                    exists = conn.execute(
                        "SELECT 1 FROM events WHERE target = ? AND legacy_file_id = ?",
                        (ev_target, legacy_id),
                    ).fetchone()
                    if exists is not None:
                        continue
                    text = str(rec.get("text") or "")
                    first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO events (
                            target, source, kind, subtype, priority, wake_policy, fp,
                            status, summary, text, payload_ref, conv_id, retry_count,
                            created_at, delivered_at, acked_at, legacy_file_id, meta_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}')
                        """,
                        (
                            ev_target,
                            str(rec.get("from") or "system"),
                            str(rec.get("kind") or "report"),
                            str(rec.get("subtype") or ""),
                            str(rec.get("priority") or "normal"),
                            str(rec.get("wake_policy") or "coalesce"),
                            str(rec.get("fp") or _fingerprint(text)),
                            str(rec.get("status") or "new"),
                            str(rec.get("summary") or first_line[:200]),
                            text,
                            rec.get("payload_ref"),
                            str(rec.get("conv") or rec.get("conv_id") or ""),
                            int(rec.get("retry_count") or 0),
                            str(rec.get("at") or _utc_now_iso()),
                            rec.get("delivered_at"),
                            rec.get("acked_at"),
                            legacy_id,
                        ),
                    )
                    if cur.rowcount > 0:
                        imported += 1
                if imported:
                    conn.commit()
            finally:
                conn.close()
        return imported
