"""Calendar: read schedules and OOO, avoid conflicts, defer secretary reminders on leave.

    claudesec plugin calendar today [--json]
    claudesec plugin calendar range START [END] [--days N] [--json]
    claudesec plugin calendar ooo [--days N] [--json]
    claudesec plugin calendar freebusy [START] [END] [--work-hours HH:MM-HH:MM] [--min-minutes N] [--user-id ID] [--json]
    claudesec plugin calendar search QUERY [--start ...] [--end ...] [--days N] [--json]
    claudesec plugin calendar check [--dry-run] [--days N]
    claudesec plugin calendar create ...   (L3 reserved; disabled by default)

Config: $CLAUDESEC_HOME/calendar.json
    {"provider": "lark"}                 (uses local `lark-cli --as user`, read-only)
    {"provider": "ics", "ics": {"path": "~/calendar.ics"}}
    {"provider": "command", "command": {"events": ["/path/to/fetch.sh", "{start}", "{end}"]}}

Enable: ln -s <repo>/plugins/calendar ~/.claudesec/plugins/calendar
"""
import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

DEFAULT_WORKDAYS = (1, 2, 3, 4, 5)
DEFAULT_LOOKAHEAD_DAYS = 14
DEFAULT_SYNC_MINUTES = 30
DEFAULT_CACHE_TTL_SECS = 300
DEFAULT_WORK_HOURS = "09:30-18:30"
DEFAULT_MIN_SLOT_MINUTES = 30
MAX_DEFER_SEARCH_DAYS = 60
DAILY_CONTEXT_MAX_CHARS = 1400

NATIVE_OOO_TYPES = frozenset({
    "ooo", "outofoffice", "out_of_office", "out-of-office",
    "leave", "time_off", "timeoff", "time-off", "vacation", "holiday", "pto",
})
NATIVE_OOO_ICS_CATEGORIES = frozenset({
    "ooo", "out of office", "leave", "time off", "vacation", "holiday", "pto",
    "休假", "请假", "年假", "公共假期", "法定假日",
})
LARK_LEAVE_DESC_MARKERS = (
    "请假系统中的休假申请",
    "leave request in the time off system",
)
DEFAULT_OOO_KEYWORDS = (
    "休假", "请假", "年假", "病假", "事假", "公共假期", "法定假日", "调休",
    "ooo", "out of office", "time off", "public holiday", "pto", "vacation", "annual leave",
)
WEEKDAY_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
WEEKDAY_EN = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
ICS_WEEKDAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}


class Failed(Exception):
    pass


def tr(zh, en):
    return cs.tr(zh, en)


def conf_path():
    return cs.HOME / "calendar.json"


def state_path():
    return cs.HOME / "calendar-state.json"


def cache_path():
    return cs.HOME / "calendar-cache.json"


def atomic_write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        tmp.replace(path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def read_json(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def resolve_tz(name=""):
    if name and ZoneInfo is not None:
        try:
            return ZoneInfo(str(name))
        except Exception:
            pass
    return dt.datetime.now().astimezone().tzinfo


def now_local(conf=None, now_t=None):
    tz = resolve_tz((conf or {}).get("timezone", ""))
    base = now_t or dt.datetime.now().astimezone()
    if base.tzinfo is None:
        return base.replace(tzinfo=tz)
    return base.astimezone(tz)


def weekday_label(d):
    return tr(WEEKDAY_ZH[d.weekday()], WEEKDAY_EN[d.weekday()])


def setup_text(path):
    return tr(
        f"""日历插件还没配置（{path} 不存在）。写入配置后运行 `claudesec plugin calendar check` 验证：
1. 飞书（调用本机 `lark-cli --as user`，只读）：
   cat > {path} <<'EOF'
   {{"provider": "lark"}}
   EOF
2. 通用 ICS 文件或只读订阅链接：
   cat > {path} <<'EOF'
   {{"provider": "ics", "ics": {{"path": "~/calendar.ics"}}}}
   EOF
3. 自定义命令后端（脚本输出事件 JSON 数组）：
   cat > {path} <<'EOF'
   {{"provider": "command", "command": {{"events": ["/path/to/cal.sh", "{{start}}", "{{end}}"]}}}}
   EOF""",
        f"""Calendar plugin is not configured ({path} does not exist). Create the config and run `claudesec plugin calendar check`:
1. Lark (uses local `lark-cli --as user`, read-only):
   cat > {path} <<'EOF'
   {{"provider": "lark"}}
   EOF
2. Generic ICS file or read-only URL:
   cat > {path} <<'EOF'
   {{"provider": "ics", "ics": {{"path": "~/calendar.ics"}}}}
   EOF
3. Custom command backend (script printing a JSON array of events):
   cat > {path} <<'EOF'
   {{"provider": "command", "command": {{"events": ["/path/to/cal.sh", "{{start}}", "{{end}}"]}}}}
   EOF""",
    )


def _positive_int(val, default, lo=1, hi=3650):
    try:
        n = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def load_conf(required=True):
    path = conf_path()
    if not path.exists():
        if required:
            raise Failed(setup_text(path))
        return None
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise Failed(tr(f"{path} 读取失败：{e}", f"failed to read {path}: {e}")) from None
    if not isinstance(raw, dict):
        raise Failed(tr(f"{path} 必须是 JSON 对象", f"{path} must be a JSON object"))
    provider = str(raw.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        choices = ", ".join(sorted(PROVIDERS))
        raise Failed(tr(f"{path} 的 provider 无效：{provider!r}（支持：{choices}）",
                        f"invalid provider in {path}: {provider!r} (supported: {choices})"))
    raw_workdays = raw.get("workdays", DEFAULT_WORKDAYS)
    if not isinstance(raw_workdays, (list, tuple)):
        workdays = list(DEFAULT_WORKDAYS)
    else:
        workdays = sorted({int(x) for x in raw_workdays if isinstance(x, int) and 1 <= x <= 7}) or list(DEFAULT_WORKDAYS)
    base_kw = raw.get("ooo_keywords")
    if isinstance(base_kw, list):
        ooo_keywords = [str(k).strip() for k in base_kw if str(k).strip()]
    else:
        ooo_keywords = list(DEFAULT_OOO_KEYWORDS)
    extra_kw = raw.get("extra_ooo_keywords") or []
    if isinstance(extra_kw, list):
        for k in extra_kw:
            ks = str(k).strip()
            if ks and ks not in ooo_keywords:
                ooo_keywords.append(ks)
    write_raw = raw.get("write") if isinstance(raw.get("write"), dict) else {}
    lark_raw = raw.get("lark") if isinstance(raw.get("lark"), dict) else {}
    ics_raw = raw.get("ics") if isinstance(raw.get("ics"), dict) else {}
    cmd_raw = raw.get("command") if isinstance(raw.get("command"), dict) else {}
    return {
        "provider": provider,
        "timezone": str(raw.get("timezone") or "").strip(),
        "workdays": tuple(workdays),
        "ooo_lookahead_days": _positive_int(raw.get("ooo_lookahead_days"), DEFAULT_LOOKAHEAD_DAYS, 1, 90),
        "sync_interval_minutes": _positive_int(raw.get("sync_interval_minutes"), DEFAULT_SYNC_MINUTES, 1, 1440),
        "cache_ttl_seconds": _positive_int(raw.get("cache_ttl_seconds"), DEFAULT_CACHE_TTL_SECS, 0, 86400),
        "auto_defer_secretary_reminders": bool(raw.get("auto_defer_secretary_reminders", True)),
        "conflict_window_minutes": _positive_int(raw.get("conflict_window_minutes"), 0, 0, 180),
        "ooo_keywords": tuple(ooo_keywords),
        "work_hours": str(raw.get("work_hours") or DEFAULT_WORK_HOURS).strip(),
        "write": {
            "enabled": bool(write_raw.get("enabled", False)),
            "require_confirmation": bool(write_raw.get("require_confirmation", True)),
        },
        "lark": {
            "bin": str(lark_raw.get("bin") or "lark-cli").strip(),
            "identity": str(lark_raw.get("identity") or "user").strip(),
            "calendar_id": str(lark_raw.get("calendar_id") or "primary").strip(),
            "timeout": _positive_int(lark_raw.get("timeout"), 20, 3, 120),
        },
        "ics": {
            "path": str(ics_raw.get("path") or "").strip(),
            "url": str(ics_raw.get("url") or "").strip(),
            "self_email": str(ics_raw.get("self_email") or "").strip().lower(),
            "timeout": _positive_int(ics_raw.get("timeout"), 15, 3, 120),
        },
        "command": {
            "events": list(cmd_raw.get("events") or []),
            "freebusy": list(cmd_raw.get("freebusy") or []),
            "search": list(cmd_raw.get("search") or []),
            "timeout": _positive_int(cmd_raw.get("timeout"), 20, 3, 120),
        },
    }


# ---------- unified event model & OOO classification ----------

def parse_dt_field(val, tz):
    """Parse a datetime / date / timestamp / Lark time object into (aware_dt, is_date_only, tz_name)."""
    tz_name = ""
    if isinstance(val, dt.datetime):
        d = val if val.tzinfo else val.replace(tzinfo=tz)
        return d.astimezone(tz), False, ""
    if isinstance(val, dt.date):
        return dt.datetime(val.year, val.month, val.day, tzinfo=tz), True, ""
    if isinstance(val, dict):
        tz_name = str(val.get("timezone") or val.get("timeZone") or "").strip()
        item_tz = resolve_tz(tz_name) if tz_name else tz
        if val.get("date") and not (val.get("datetime") or val.get("date_time") or val.get("dateTime")):
            d = dt.date.fromisoformat(str(val["date"]).strip()[:10])
            return dt.datetime(d.year, d.month, d.day, tzinfo=item_tz).astimezone(tz), True, tz_name
        for k in ("datetime", "date_time", "dateTime"):
            if val.get(k):
                d, date_only, _ = parse_dt_field(val[k], item_tz)
                return d.astimezone(tz), date_only, tz_name
        if val.get("timestamp") is not None and str(val["timestamp"]).strip():
            ts = float(val["timestamp"])
            if ts > 1e12:
                ts /= 1000.0
            return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).astimezone(tz), False, tz_name
        raise ValueError(f"unsupported time dict: {val!r}")
    if isinstance(val, (int, float)):
        ts = float(val)
        if ts > 1e12:
            ts /= 1000.0
        return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).astimezone(tz), False, ""
    s = str(val or "").strip()
    if not s:
        raise ValueError("empty datetime")
    if re.fullmatch(r"\d{10,13}", s):
        ts = float(s)
        if ts > 1e12:
            ts /= 1000.0
        return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).astimezone(tz), False, ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        d = dt.date.fromisoformat(s)
        return dt.datetime(d.year, d.month, d.day, tzinfo=tz), True, ""
    iso = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
    d = dt.datetime.fromisoformat(iso)
    if d.tzinfo is None:
        d = d.replace(tzinfo=tz)
    return d.astimezone(tz), False, tz_name


def is_all_day_span(start_dt, end_dt, start_date_only=False, end_date_only=False, explicit=None):
    if explicit is not None:
        return bool(explicit)
    if start_date_only or end_date_only:
        return True
    if start_dt.hour == 0 and start_dt.minute == 0 and start_dt.second == 0 and end_dt > start_dt:
        if end_dt.hour == 23 and end_dt.minute == 59:
            return True
        if end_dt.hour == 0 and end_dt.minute == 0 and end_dt.second == 0:
            return True
    return False


def effective_end(event):
    """Exclusive upper bound for interval overlap. Lark all-day / leave events end at 23:59:59;
    treat that as covering through 24:00:00 (next day 00:00:00) so there is no 1s gap."""
    end = event["end"]
    if event.get("all_day") and end.hour == 23 and end.minute == 59:
        nxt = end.date() + dt.timedelta(days=1)
        return dt.datetime(nxt.year, nxt.month, nxt.day, tzinfo=end.tzinfo)
    return end


def event_covers_dates(event):
    """Sorted list of local dates covered by an event."""
    start = event["start"]
    end_eff = effective_end(event)
    if end_eff <= start:
        return [start.date()]
    last = (end_eff - dt.timedelta(seconds=1)).date()
    days = []
    cur = start.date()
    while cur <= last and len(days) < 366:
        days.append(cur)
        cur += dt.timedelta(days=1)
    return days


def normalize_rsvp(val):
    s = str(val or "").strip().lower().replace("-", "_")
    mapping = {
        "accept": "accept", "accepted": "accept",
        "decline": "decline", "declined": "decline",
        "tentative": "tentative", "maybe": "tentative",
        "needs_action": "needs_action", "needsaction": "needs_action", "pending": "needs_action",
        "not_applicable": "none", "none": "none", "": "accept",
    }
    return mapping.get(s, s or "accept")


def classify_event(summary, *, all_day=False, rsvp="accept", raw_status="confirmed",
                   free_busy_status="busy", event_type="", description="", categories=(),
                   ms_busy_status="", ooo_keywords=DEFAULT_OOO_KEYWORDS):
    """Classify an event into (kind, ooo_reason) where kind is 'ooo' | 'busy' | 'free'.
    Native OOO/leave markers always take precedence; configurable keywords act as fallback for
    all-day events (so a 1-hour meeting mentioning 'leave' in its title won't trigger OOO)."""
    status_l = str(raw_status or "confirmed").strip().lower()
    rsvp_n = normalize_rsvp(rsvp)
    if status_l == "cancelled" or rsvp_n == "decline":
        return "free", ""
    et = str(event_type or "").strip().lower()
    if et in NATIVE_OOO_TYPES:
        return "ooo", f"native:event_type={et}"
    if str(ms_busy_status or "").strip().upper() == "OOF":
        return "ooo", "native:x-microsoft-cdo-busystatus=OOF"
    for cat in categories or ():
        cl = str(cat or "").strip().lower()
        if cl in NATIVE_OOO_ICS_CATEGORIES:
            return "ooo", f"native:category={cat}"
    desc = str(description or "")
    desc_l = desc.lower()
    for marker in LARK_LEAVE_DESC_MARKERS:
        if marker.lower() in desc_l:
            return "ooo", "native:lark_time_off"
    if all_day:
        title_l = str(summary or "").lower()
        for kw in ooo_keywords or ():
            kw_s = str(kw).strip()
            if not kw_s:
                continue
            if re.fullmatch(r"[A-Za-z0-9 ]+", kw_s):
                if re.search(rf"(?<![A-Za-z0-9]){re.escape(kw_s.lower())}(?![A-Za-z0-9])", title_l):
                    return "ooo", f"keyword:{kw_s}"
            elif kw_s.lower() in title_l:
                return "ooo", f"keyword:{kw_s}"
    fb = str(free_busy_status or "busy").strip().lower()
    if fb in ("free", "transparent"):
        return "free", ""
    return "busy", ""


def normalize_event(raw, source, conf, tz):
    """Convert a provider-specific event dict into the unified event model."""
    start_raw = raw.get("start_time") if raw.get("start_time") is not None else raw.get("start")
    end_raw = raw.get("end_time") if raw.get("end_time") is not None else raw.get("end")
    start_dt, s_date_only, tz_name = parse_dt_field(start_raw, tz)
    if end_raw is not None:
        end_dt, e_date_only, end_tz = parse_dt_field(end_raw, tz)
        tz_name = tz_name or end_tz
    else:
        end_dt = start_dt + (dt.timedelta(days=1) if s_date_only else dt.timedelta(hours=1))
        e_date_only = s_date_only
    explicit_all_day = raw.get("all_day") if "all_day" in raw else raw.get("allDay")
    all_day = is_all_day_span(start_dt, end_dt, s_date_only, e_date_only, explicit=explicit_all_day)
    summary = str(raw.get("summary") or raw.get("title") or tr("（无标题）", "(untitled)")).strip()
    rsvp = normalize_rsvp(raw.get("self_rsvp_status") or raw.get("rsvp_status") or raw.get("rsvp"))
    raw_status = str(raw.get("status") or raw.get("raw_status") or "confirmed").strip().lower()
    fb = str(raw.get("free_busy_status") or raw.get("freeBusy") or "busy").strip().lower()
    event_type = raw.get("event_type") or raw.get("eventType") or raw.get("kind") or raw.get("type") or ""
    if str(event_type).strip().lower() in ("default", "normal", "busy", "free", "meeting"):
        event_type = ""
    categories = raw.get("categories") or ()
    if isinstance(categories, str):
        categories = [c.strip() for c in categories.split(",") if c.strip()]
    kind, ooo_reason = classify_event(
        summary,
        all_day=all_day,
        rsvp=rsvp,
        raw_status=raw_status,
        free_busy_status=fb,
        event_type=event_type,
        description=raw.get("description") or "",
        categories=categories,
        ms_busy_status=raw.get("ms_busy_status") or "",
        ooo_keywords=conf.get("ooo_keywords", DEFAULT_OOO_KEYWORDS),
    )
    if str(raw.get("kind") or "").strip().lower() == "free" and not ooo_reason:
        kind = "free"
    organizer = raw.get("organizer") or raw.get("event_organizer") or ""
    if isinstance(organizer, dict):
        organizer = organizer.get("display_name") or organizer.get("name") or organizer.get("email") or ""
    return {
        "id": str(raw.get("event_id") or raw.get("id") or raw.get("uid") or ""),
        "summary": summary,
        "start": start_dt,
        "end": end_dt,
        "all_day": all_day,
        "kind": kind,
        "rsvp": rsvp,
        "ooo_reason": ooo_reason,
        "source": source,
        "timezone": tz_name or str(start_dt.tzinfo or ""),
        "organizer": str(organizer).strip(),
        "link": str(raw.get("app_link") or raw.get("link") or "").strip(),
        "raw_status": raw_status,
    }


def serialize_event(ev):
    return {
        **ev,
        "start": ev["start"].isoformat(timespec="seconds"),
        "end": ev["end"].isoformat(timespec="seconds"),
    }


def deserialize_event(raw, tz):
    out = dict(raw)
    out["start"], _, _ = parse_dt_field(raw["start"], tz)
    out["end"], _, _ = parse_dt_field(raw["end"], tz)
    return out


def sort_events(events):
    return sorted(events, key=lambda e: (e["start"], 0 if e["kind"] == "ooo" else 1, e["summary"]))


def filter_overlapping(events, start_dt, end_dt):
    return [e for e in events if effective_end(e) > start_dt and e["start"] < end_dt]


# ---------- backends ----------

class CalendarBackend:
    name = "base"

    def __init__(self, conf):
        self.conf = conf
        self.tz = resolve_tz(conf.get("timezone", ""))

    def list_events(self, start_dt, end_dt):
        raise NotImplementedError

    def freebusy(self, start_dt, end_dt, user_id=None):
        events = self.list_events(start_dt, end_dt)
        busy = []
        for e in events:
            if e["kind"] in ("busy", "ooo"):
                busy.append({
                    "start": max(e["start"], start_dt),
                    "end": min(effective_end(e), end_dt),
                    "rsvp": e["rsvp"],
                    "kind": e["kind"],
                    "summary": e["summary"],
                })
        return sorted(busy, key=lambda b: (b["start"], b["end"]))

    def search(self, query, start_dt, end_dt):
        q = str(query or "").strip().lower()
        events = self.list_events(start_dt, end_dt)
        if not q:
            return events
        return [e for e in events if q in e["summary"].lower() or q in e["organizer"].lower()]

    def check_health(self):
        return {"ok": True, "detail": self.name}


class LarkBackend(CalendarBackend):
    name = "lark"

    def _run_lark(self, sub_args):
        lc = self.conf["lark"]
        argv = [lc["bin"], "calendar", *sub_args, "--as", lc["identity"], "--format", "json"]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=lc["timeout"])
        except FileNotFoundError:
            raise Failed(tr(f"找不到 `{lc['bin']}`：请先安装并登录 lark-cli，或在 calendar.json 改用 ics/command 后端",
                            f"`{lc['bin']}` not found: install and authenticate lark-cli, or switch to ics/command in calendar.json")) from None
        except subprocess.TimeoutExpired:
            raise Failed(tr(f"lark-cli 调用超时（>{lc['timeout']}s）", f"lark-cli timed out (>{lc['timeout']}s)")) from None
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        try:
            payload = json.loads(stdout) if stdout else {}
        except ValueError:
            msg = stderr or stdout[:200] or f"exit {proc.returncode}"
            raise Failed(tr(f"lark-cli 返回非 JSON：{msg}", f"lark-cli returned non-JSON: {msg}")) from None
        if proc.returncode != 0 or payload.get("ok") is False:
            err = payload.get("error") or payload.get("msg") or payload.get("message") or stderr or f"exit {proc.returncode}"
            raise Failed(f"lark-cli: {err}")
        return payload

    def _extract_items(self, payload):
        data = payload.get("data")
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in ("events", "items", "list"):
                if isinstance(data.get(key), list):
                    return data[key]
        return []

    def list_events(self, start_dt, end_dt):
        lc = self.conf["lark"]
        args = [
            "+agenda",
            "--start", start_dt.astimezone(self.tz).isoformat(timespec="seconds"),
            "--end", end_dt.astimezone(self.tz).isoformat(timespec="seconds"),
        ]
        if lc["calendar_id"] and lc["calendar_id"] != "primary":
            args += ["--calendar-id", lc["calendar_id"]]
        payload = self._run_lark(args)
        events = [normalize_event(it, self.name, self.conf, self.tz) for it in self._extract_items(payload)]
        return sort_events(filter_overlapping(events, start_dt, end_dt))

    def freebusy(self, start_dt, end_dt, user_id=None):
        args = [
            "+freebusy",
            "--start", start_dt.astimezone(self.tz).isoformat(timespec="seconds"),
            "--end", end_dt.astimezone(self.tz).isoformat(timespec="seconds"),
        ]
        if user_id:
            args += ["--user-id", str(user_id).strip()]
        payload = self._run_lark(args)
        out = []
        for it in self._extract_items(payload):
            s_dt, _, _ = parse_dt_field(it.get("start_time") or it.get("start"), self.tz)
            e_dt, _, _ = parse_dt_field(it.get("end_time") or it.get("end"), self.tz)
            rsvp = normalize_rsvp(it.get("rsvp_status") or it.get("rsvp"))
            if rsvp == "decline":
                continue
            if e_dt.hour == 23 and e_dt.minute == 59:
                nxt = e_dt.date() + dt.timedelta(days=1)
                e_dt = dt.datetime(nxt.year, nxt.month, nxt.day, tzinfo=e_dt.tzinfo)
            out.append({"start": s_dt, "end": e_dt, "rsvp": rsvp, "kind": "busy", "summary": ""})
        return sorted(out, key=lambda b: (b["start"], b["end"]))

    def search(self, query, start_dt, end_dt):
        lc = self.conf["lark"]
        args = [
            "+search-event",
            "--query", str(query),
            "--start", start_dt.astimezone(self.tz).isoformat(timespec="seconds"),
            "--end", end_dt.astimezone(self.tz).isoformat(timespec="seconds"),
        ]
        if lc["calendar_id"] and lc["calendar_id"] != "primary":
            args += ["--calendar-id", lc["calendar_id"]]
        payload = self._run_lark(args)
        events = [normalize_event(it, self.name, self.conf, self.tz) for it in self._extract_items(payload)]
        return sort_events(events)

    def check_health(self):
        payload = self._run_lark(["calendars", "primary"])
        cals = (payload.get("data") or {}).get("calendars") or []
        if cals and isinstance(cals[0], dict):
            cal = cals[0].get("calendar") or {}
            summary = cal.get("summary") or cal.get("calendar_id") or "primary"
            return {"ok": True, "detail": f"lark primary calendar: {summary}"}
        return {"ok": True, "detail": "lark primary calendar ready"}


# ---------- ICS (RFC 5545) parser & backend ----------

def _ics_unescape(text):
    return (text.replace("\\n", "\n").replace("\\N", "\n")
            .replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\"))


def _parse_ics_dt(val, params, default_tz):
    s = val.strip()
    tzid = params.get("TZID", "").strip('"')
    tz = resolve_tz(tzid) if tzid else default_tz
    if params.get("VALUE", "").upper() == "DATE" or re.fullmatch(r"\d{8}", s):
        d = dt.date(int(s[0:4]), int(s[4:6]), int(s[6:8]))
        return dt.datetime(d.year, d.month, d.day, tzinfo=tz).astimezone(default_tz), True, tzid
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z?)", s)
    if not m:
        return parse_dt_field(s, default_tz)
    y, mo, da, hh, mm, ss, z = m.groups()
    base_tz = dt.timezone.utc if z == "Z" else tz
    d = dt.datetime(int(y), int(mo), int(da), int(hh), int(mm), int(ss), tzinfo=base_tz)
    return d.astimezone(default_tz), False, tzid or ("UTC" if z else "")


def _parse_ics_duration(val):
    m = re.fullmatch(r"([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", val.strip())
    if not m:
        return dt.timedelta(hours=1)
    sign = -1 if m.group(1) == "-" else 1
    w, d, h, mi, s = (int(x or 0) for x in m.groups()[1:])
    return sign * dt.timedelta(weeks=w, days=d, hours=h, minutes=mi, seconds=s)


def _expand_rrule(start_dt, duration, rrule_str, exdates, win_start, win_end, tz):
    """Expand common RRULEs (DAILY/WEEKLY/MONTHLY/YEARLY + INTERVAL/COUNT/UNTIL/BYDAY) within window."""
    parts = {}
    for seg in rrule_str.split(";"):
        if "=" in seg:
            k, v = seg.split("=", 1)
            parts[k.strip().upper()] = v.strip().upper()
    freq = parts.get("FREQ")
    if freq not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY"):
        return [(start_dt, start_dt + duration)]
    interval = max(1, int(parts.get("INTERVAL", "1") or 1))
    count = int(parts["COUNT"]) if parts.get("COUNT", "").isdigit() else None
    until = None
    if parts.get("UNTIL"):
        try:
            u_dt, u_date_only, _ = _parse_ics_dt(parts["UNTIL"], {}, tz)
            until = u_dt + dt.timedelta(days=1) - dt.timedelta(seconds=1) if u_date_only else u_dt
        except ValueError:
            until = None
    byday = [ICS_WEEKDAYS[d[-2:]] for d in parts.get("BYDAY", "").split(",") if len(d) >= 2 and d[-2:] in ICS_WEEKDAYS]
    hard_end = min(win_end, until) if until else win_end
    out = []
    emitted = 0
    steps = 0
    cur = start_dt

    def maybe_add(cand):
        nonlocal emitted
        if until and cand > until:
            return False
        if count is not None and emitted >= count:
            return False
        emitted += 1
        if cand in exdates or cand.date() in exdates:
            return True
        c_end = cand + duration
        if c_end > win_start and cand < win_end:
            out.append((cand, c_end))
        return True

    while steps < 2000 and cur <= hard_end:
        steps += 1
        if freq == "WEEKLY" and byday:
            week_mon = cur - dt.timedelta(days=cur.weekday())
            for wd in sorted(set(byday)):
                cand = week_mon + dt.timedelta(days=wd)
                if cand < start_dt:
                    continue
                if not maybe_add(cand):
                    return out
            cur = cur + dt.timedelta(weeks=interval)
            continue
        if not maybe_add(cur):
            break
        if freq == "DAILY":
            cur = cur + dt.timedelta(days=interval)
        elif freq == "WEEKLY":
            cur = cur + dt.timedelta(weeks=interval)
        elif freq == "MONTHLY":
            m_idx = (cur.month - 1) + interval
            y = cur.year + m_idx // 12
            mo = m_idx % 12 + 1
            day = cur.day
            while day > 28:
                try:
                    cur = cur.replace(year=y, month=mo, day=day)
                    break
                except ValueError:
                    day -= 1
            else:
                cur = cur.replace(year=y, month=mo, day=day)
        elif freq == "YEARLY":
            y = cur.year + interval
            day = cur.day
            while day > 28:
                try:
                    cur = cur.replace(year=y, day=day)
                    break
                except ValueError:
                    day -= 1
            else:
                cur = cur.replace(year=y, day=day)
    return out


def parse_ics(text, conf, tz, win_start, win_end):
    """Parse RFC 5545 VCALENDAR text into normalized events overlapping [win_start, win_end)."""
    unfolded = re.sub(r"\r?\n[ \t]", "", text)
    in_event = False
    props = []
    events = []
    self_email = (conf.get("ics") or {}).get("self_email", "").lower()

    def flush_event(items):
        by_name = {}
        attendees = []
        categories = []
        exdates = set()
        for name, params, val in items:
            if name == "ATTENDEE":
                attendees.append((params, val))
            elif name == "CATEGORIES":
                categories.extend(c.strip() for c in _ics_unescape(val).split(",") if c.strip())
            elif name == "EXDATE":
                for piece in val.split(","):
                    with contextlib.suppress(ValueError):
                        ex_dt, ex_do, _ = _parse_ics_dt(piece, params, tz)
                        exdates.add(ex_dt.date() if ex_do else ex_dt)
            elif name not in by_name:
                by_name[name] = (params, val)
        if "DTSTART" not in by_name:
            return
        s_dt, s_do, tz_name = _parse_ics_dt(by_name["DTSTART"][1], by_name["DTSTART"][0], tz)
        if "DTEND" in by_name:
            e_dt, e_do, _ = _parse_ics_dt(by_name["DTEND"][1], by_name["DTEND"][0], tz)
        elif "DURATION" in by_name:
            e_dt = s_dt + _parse_ics_duration(by_name["DURATION"][1])
            e_do = s_do
        else:
            e_dt = s_dt + (dt.timedelta(days=1) if s_do else dt.timedelta(hours=1))
            e_do = s_do
        all_day = is_all_day_span(s_dt, e_dt, s_do, e_do)
        rsvp = "accept"
        if self_email:
            for a_params, a_val in attendees:
                addr = a_val.lower().replace("mailto:", "").strip()
                if addr == self_email:
                    rsvp = normalize_rsvp(a_params.get("PARTSTAT", "ACCEPTED"))
                    break
        summary = _ics_unescape(by_name["SUMMARY"][1]) if "SUMMARY" in by_name else tr("（无标题）", "(untitled)")
        desc = _ics_unescape(by_name["DESCRIPTION"][1]) if "DESCRIPTION" in by_name else ""
        status = by_name["STATUS"][1].strip().lower() if "STATUS" in by_name else "confirmed"
        transp = by_name["TRANSP"][1].strip().upper() if "TRANSP" in by_name else "OPAQUE"
        ms_busy = by_name["X-MICROSOFT-CDO-BUSYSTATUS"][1].strip().upper() if "X-MICROSOFT-CDO-BUSYSTATUS" in by_name else ""
        uid = by_name["UID"][1].strip() if "UID" in by_name else ""
        organizer = ""
        if "ORGANIZER" in by_name:
            o_params, o_val = by_name["ORGANIZER"]
            organizer = o_params.get("CN", "").strip('"') or o_val.replace("mailto:", "").strip()
        duration = max(dt.timedelta(seconds=0), e_dt - s_dt)
        if "RRULE" in by_name:
            spans = _expand_rrule(s_dt, duration, by_name["RRULE"][1], exdates, win_start, win_end, tz)
        else:
            spans = [(s_dt, e_dt)]
        for sp_start, sp_end in spans:
            raw = {
                "id": uid,
                "summary": summary,
                "start": sp_start,
                "end": sp_end,
                "all_day": all_day,
                "rsvp": rsvp,
                "status": status,
                "free_busy_status": "free" if transp == "TRANSPARENT" else "busy",
                "description": desc,
                "categories": categories,
                "ms_busy_status": ms_busy,
                "organizer": organizer,
                "timezone": tz_name,
            }
            ev = normalize_event(raw, "ics", conf, tz)
            if effective_end(ev) > win_start and ev["start"] < win_end:
                events.append(ev)

    for raw_line in unfolded.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.upper() == "BEGIN:VEVENT":
            in_event = True
            props = []
            continue
        if line.upper() == "END:VEVENT":
            if in_event:
                flush_event(props)
            in_event = False
            props = []
            continue
        if not in_event or ":" not in line:
            continue
        head, val = line.split(":", 1)
        head_parts = head.split(";")
        name = head_parts[0].strip().upper()
        params = {}
        for p in head_parts[1:]:
            if "=" in p:
                pk, pv = p.split("=", 1)
                params[pk.strip().upper()] = pv.strip()
        props.append((name, params, val))
    return sort_events(events)


class IcsBackend(CalendarBackend):
    name = "ics"

    def _read_ics(self):
        ic = self.conf["ics"]
        if ic["path"]:
            p = Path(ic["path"]).expanduser()
            if not p.exists():
                raise Failed(tr(f"ICS 文件不存在：{p}", f"ICS file not found: {p}"))
            try:
                return p.read_text(encoding="utf-8", errors="replace"), str(p)
            except OSError as e:
                raise Failed(tr(f"读取 ICS 文件失败（{p}）：{e}", f"failed to read ICS ({p}): {e}")) from None
        if ic["url"]:
            parsed = urllib.parse.urlsplit(ic["url"])
            if parsed.scheme not in ("http", "https"):
                raise Failed(tr(f"ICS URL 只支持 http(s)：{parsed.scheme}://",
                                f"ICS URL must be http(s), got {parsed.scheme}://"))
            req = urllib.request.Request(ic["url"], headers={"User-Agent": "claudesec-calendar/1"})
            try:
                with urllib.request.urlopen(req, timeout=ic["timeout"]) as r:
                    return r.read().decode("utf-8", errors="replace"), f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
            except (urllib.error.URLError, OSError) as e:
                raise Failed(tr(f"拉取 ICS 订阅失败：{e}", f"failed to fetch ICS URL: {e}")) from None
        raise Failed(tr("calendar.json 的 ics 需要配置 path 或 url", "ics backend requires path or url in calendar.json"))

    def list_events(self, start_dt, end_dt):
        text, _ = self._read_ics()
        return parse_ics(text, self.conf, self.tz, start_dt, end_dt)

    def check_health(self):
        text, where = self._read_ics()
        if "BEGIN:VCALENDAR" not in text:
            raise Failed(tr(f"{where} 不是合法的 VCALENDAR (.ics) 文件", f"{where} is not a valid VCALENDAR (.ics) file"))
        return {"ok": True, "detail": f"ics source: {where}"}


class CommandBackend(CalendarBackend):
    name = "command"

    def _run_cmd(self, template, vars_map):
        if not template or not isinstance(template, list) or not all(isinstance(x, str) for x in template):
            raise Failed(tr("calendar.json 的 command.events 需要配置非空命令参数列表",
                            "command.events in calendar.json must be a non-empty list of argv strings"))
        argv = []
        for tok in template:
            out = tok
            for k, v in vars_map.items():
                out = out.replace("{" + k + "}", str(v))
            argv.append(out)
        timeout = self.conf["command"]["timeout"]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError:
            raise Failed(tr(f"找不到命令：{argv[0]}", f"command not found: {argv[0]}")) from None
        except subprocess.TimeoutExpired:
            raise Failed(tr(f"日历命令超时（>{timeout}s）", f"calendar command timed out (>{timeout}s)")) from None
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            raise Failed(f"command backend: {err[:300]}")
        try:
            data = json.loads(proc.stdout or "[]")
        except ValueError as e:
            raise Failed(tr(f"日历命令输出不是合法 JSON：{e}", f"calendar command output is not valid JSON: {e}")) from None
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for k in ("events", "items", "data"):
                if isinstance(data.get(k), list):
                    return data[k]
        raise Failed(tr("日历命令 JSON 须为数组或含 events/items/data 数组",
                        "calendar command JSON must be a list or contain events/items/data list"))

    def list_events(self, start_dt, end_dt):
        items = self._run_cmd(self.conf["command"]["events"], {
            "start": start_dt.astimezone(self.tz).isoformat(timespec="seconds"),
            "end": end_dt.astimezone(self.tz).isoformat(timespec="seconds"),
            "start_date": start_dt.astimezone(self.tz).date().isoformat(),
            "end_date": end_dt.astimezone(self.tz).date().isoformat(),
        })
        events = [normalize_event(it, self.name, self.conf, self.tz) for it in items]
        return sort_events(filter_overlapping(events, start_dt, end_dt))

    def freebusy(self, start_dt, end_dt, user_id=None):
        tpl = self.conf["command"].get("freebusy")
        if not tpl:
            return super().freebusy(start_dt, end_dt, user_id=user_id)
        items = self._run_cmd(tpl, {
            "start": start_dt.astimezone(self.tz).isoformat(timespec="seconds"),
            "end": end_dt.astimezone(self.tz).isoformat(timespec="seconds"),
            "start_date": start_dt.astimezone(self.tz).date().isoformat(),
            "end_date": end_dt.astimezone(self.tz).date().isoformat(),
            "user_id": user_id or "",
        })
        out = []
        for it in items:
            s_dt, _, _ = parse_dt_field(it.get("start") or it.get("start_time"), self.tz)
            e_dt, _, _ = parse_dt_field(it.get("end") or it.get("end_time"), self.tz)
            out.append({"start": s_dt, "end": e_dt, "rsvp": normalize_rsvp(it.get("rsvp")), "kind": "busy", "summary": ""})
        return sorted(out, key=lambda b: (b["start"], b["end"]))

    def search(self, query, start_dt, end_dt):
        tpl = self.conf["command"].get("search")
        if not tpl:
            return super().search(query, start_dt, end_dt)
        items = self._run_cmd(tpl, {
            "query": query,
            "start": start_dt.astimezone(self.tz).isoformat(timespec="seconds"),
            "end": end_dt.astimezone(self.tz).isoformat(timespec="seconds"),
            "start_date": start_dt.astimezone(self.tz).date().isoformat(),
            "end_date": end_dt.astimezone(self.tz).date().isoformat(),
        })
        return sort_events([normalize_event(it, self.name, self.conf, self.tz) for it in items])

    def check_health(self):
        tpl = self.conf["command"].get("events")
        if not tpl:
            raise Failed(tr("command.events 未配置", "command.events is not configured"))
        return {"ok": True, "detail": f"command: {tpl[0]}"}


PROVIDERS = {
    "lark": LarkBackend,
    "ics": IcsBackend,
    "command": CommandBackend,
}


def get_backend(conf):
    return PROVIDERS[conf["provider"]](conf)


# ---------- caching ----------

def fetch_events_cached(conf, start_dt, end_dt, *, backend=None, use_cache=True, now_ts=None):
    """Read events from local short-lived cache if covering [start_dt, end_dt], else fetch & store."""
    tz = resolve_tz(conf.get("timezone", ""))
    ttl = conf.get("cache_ttl_seconds", DEFAULT_CACHE_TTL_SECS)
    ts_now = time.time() if now_ts is None else now_ts
    if use_cache and ttl > 0:
        cached = read_json(cache_path(), None)
        if isinstance(cached, dict) and cached.get("provider") == conf["provider"]:
            fetched_at = float(cached.get("fetched_at") or 0)
            if ts_now - fetched_at <= ttl:
                with contextlib.suppress(ValueError, KeyError):
                    c_start, _, _ = parse_dt_field(cached["start"], tz)
                    c_end, _, _ = parse_dt_field(cached["end"], tz)
                    if c_start <= start_dt and c_end >= end_dt:
                        evs = [deserialize_event(x, tz) for x in cached.get("events", [])]
                        return sort_events(filter_overlapping(evs, start_dt, end_dt))
    be = backend or get_backend(conf)
    events = be.list_events(start_dt, end_dt)
    if use_cache and ttl > 0:
        with contextlib.suppress(OSError):
            atomic_write_json(cache_path(), {
                "provider": conf["provider"],
                "fetched_at": ts_now,
                "start": start_dt.isoformat(timespec="seconds"),
                "end": end_dt.isoformat(timespec="seconds"),
                "events": [serialize_event(e) for e in events],
            })
    return events


# ---------- L1: conflict detection & OOO reminder deferral ----------

def moment_hits_event(moment, event, margin_minutes=0):
    margin = dt.timedelta(minutes=margin_minutes) if margin_minutes else dt.timedelta(0)
    return (event["start"] - margin) <= moment < (effective_end(event) + margin)


def next_workday_after(due_dt, ooo_events, workdays=DEFAULT_WORKDAYS):
    """Next workday (same local HH:MM:SS & timezone) that is in `workdays` and not covered by any OOO event."""
    workday_set = set(workdays or DEFAULT_WORKDAYS)
    cur_date = due_dt.date() + dt.timedelta(days=1)
    for _ in range(MAX_DEFER_SEARCH_DAYS):
        cand = due_dt.replace(year=cur_date.year, month=cur_date.month, day=cur_date.day)
        if cur_date.isoweekday() in workday_set and not any(moment_hits_event(cand, e) for e in ooo_events):
            return cand
        cur_date += dt.timedelta(days=1)
    return due_dt + dt.timedelta(days=1)


def find_conflicts(due_dt, events, *, margin_minutes=0):
    """Return (ooo_hits, busy_hits) overlapping `due_dt`."""
    ooo = [e for e in events if e["kind"] == "ooo" and moment_hits_event(due_dt, e)]
    busy = [e for e in events if e["kind"] == "busy" and moment_hits_event(due_dt, e, margin_minutes=margin_minutes)]
    return ooo, busy


def defer_secretary_reminders(conf, *, backend=None, events=None, days=None, dry_run=False,
                              now_t=None, notify=True):
    """Scan pending `target == 'secretary'` reminders within the next `days` (default ooo_lookahead_days).
    Any colliding with an OOO event is moved (keeping its id) to the next workday at the same local time.
    Worker reminders are NEVER touched. Returns list of deferral records."""
    now_dt = now_local(conf, now_t)
    lookahead = days if days is not None else conf["ooo_lookahead_days"]
    scan_end = now_dt + dt.timedelta(days=lookahead)
    pending_sec = []
    for r in cs.read_reminders():
        if r.get("status") != "pending" or r.get("target") != "secretary":
            continue
        with contextlib.suppress(ValueError):
            due_dt = dt.datetime.fromisoformat(r["due"]).astimezone(now_dt.tzinfo)
            if now_dt - dt.timedelta(minutes=5) <= due_dt <= scan_end:
                pending_sec.append((r, due_dt))
    if events is None:
        fetch_start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        # Extra buffer beyond scan_end so consecutive leave/holidays at window edge resolve cleanly.
        fetch_end = scan_end + dt.timedelta(days=14)
        events = fetch_events_cached(conf, fetch_start, fetch_end, backend=backend, use_cache=False)
    ooo_events = [e for e in events if e["kind"] == "ooo"]
    if not ooo_events or not pending_sec:
        return []
    actions = []
    for r, due_dt in sorted(pending_sec, key=lambda x: x[1]):
        hits = [e for e in ooo_events if moment_hits_event(due_dt, e)]
        if not hits:
            continue
        new_due = next_workday_after(due_dt, ooo_events, conf["workdays"])
        # Preserve original timezone offset from stored due if different
        orig_tz = dt.datetime.fromisoformat(r["due"]).tzinfo
        new_due_orig = new_due.astimezone(orig_tz) if orig_tz else new_due
        rec = {
            "id": r["id"],
            "target": r["target"],
            "text": r["text"],
            "old_due": r["due"],
            "new_due": new_due_orig.isoformat(timespec="seconds"),
            "ooo_summary": hits[0]["summary"],
            "ooo_reason": hits[0]["ooo_reason"],
            "moved": False,
        }
        if not dry_run:
            old_due, updated = cs.move_reminder(
                r["id"], new_due_orig, reason=f"ooo: {hits[0]['summary']}", now_t=now_dt
            )
            rec["old_due"] = old_due
            rec["new_due"] = updated["due"]
            rec["moved"] = True
        actions.append(rec)
    if actions and not dry_run and notify:
        lines = []
        for a in actions:
            old_t = dt.datetime.fromisoformat(a["old_due"]).astimezone(now_dt.tzinfo)
            new_t = dt.datetime.fromisoformat(a["new_due"]).astimezone(now_dt.tzinfo)
            lines.append(tr(
                f"{a['id']}（{old_t:%m-%d %H:%M} → {new_t:%m-%d %H:%M}，撞「{a['ooo_summary']}」：{a['text'][:40]}）",
                f"{a['id']} ({old_t:%m-%d %H:%M} -> {new_t:%m-%d %H:%M}, hit \"{a['ooo_summary']}\": {a['text'][:40]})",
            ))
        msg = tr(
            "[日历] 休假自动顺延提醒（仅 secretary，worker 任务不动）：" + "；".join(lines),
            "[calendar] Auto-deferred secretary reminders on leave (worker reminders untouched): " + "; ".join(lines),
        )
        sig = "|".join(f"{a['id']}:{a['old_due']}->{a['new_due']}" for a in actions)
        key = "calendar-defer-" + hashlib.sha256(sig.encode()).hexdigest()[:24]
        with contextlib.suppress(Exception):
            cs.raise_alert(msg, key=key)
        with contextlib.suppress(Exception):
            cs.lifecycle_note(f"{cs.now()} calendar defer: " + "; ".join(f"{a['id']} {a['old_due']}->{a['new_due']}" for a in actions))
    return actions


# ---------- L3: freebusy slot finding & reserved write guard ----------

def parse_work_hours(spec):
    m = re.fullmatch(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})", str(spec or DEFAULT_WORK_HOURS).strip())
    if not m:
        raise Failed(tr(f"work-hours 格式不对：{spec!r}（用 HH:MM-HH:MM，例如 09:30-18:30）",
                        f"invalid work-hours {spec!r} (use HH:MM-HH:MM, e.g. 09:30-18:30)"))
    sh, sm, eh, em = (int(x) for x in m.groups())
    start_t, end_t = dt.time(sh, sm), dt.time(eh, em)
    if end_t <= start_t:
        raise Failed(tr(f"work-hours 结束时间必须晚于开始时间：{spec}", f"work-hours end must be after start: {spec}"))
    return start_t, end_t


def compute_free_slots(start_dt, end_dt, busy_blocks, *, work_hours=DEFAULT_WORK_HOURS,
                       workdays=DEFAULT_WORKDAYS, min_minutes=DEFAULT_MIN_SLOT_MINUTES):
    """Find free slots within working hours across [start_dt, end_dt) given busy intervals."""
    wh_start, wh_end = parse_work_hours(work_hours)
    min_delta = dt.timedelta(minutes=max(1, int(min_minutes)))
    workday_set = set(workdays or DEFAULT_WORKDAYS)
    tz = start_dt.tzinfo
    # Merge overlapping busy blocks
    merged = []
    for b in sorted(busy_blocks, key=lambda x: (x["start"], x["end"])):
        bs, be = b["start"].astimezone(tz), b["end"].astimezone(tz)
        if be <= bs:
            continue
        if merged and bs <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], be))
        else:
            merged.append((bs, be))
    slots = []
    cur_date = start_dt.date()
    end_date = (end_dt - dt.timedelta(seconds=1)).date() if end_dt > start_dt else start_dt.date()
    while cur_date <= end_date:
        if cur_date.isoweekday() in workday_set:
            day_s = max(start_dt, dt.datetime.combine(cur_date, wh_start, tzinfo=tz))
            day_e = min(end_dt, dt.datetime.combine(cur_date, wh_end, tzinfo=tz))
            if day_e > day_s:
                cursor = day_s
                for bs, be in merged:
                    if be <= cursor:
                        continue
                    if bs >= day_e:
                        break
                    if bs > cursor and (bs - cursor) >= min_delta:
                        slots.append({"start": cursor, "end": bs})
                    cursor = max(cursor, min(be, day_e))
                if day_e > cursor and (day_e - cursor) >= min_delta:
                    slots.append({"start": cursor, "end": day_e})
        cur_date += dt.timedelta(days=1)
    return slots


def guard_write_event(conf, *, title, start, end, attendees=(), confirmed_by_user=False):
    """L3 reserved write guard: disabled by default; even when enabled, requires explicit confirmation."""
    w = conf.get("write") or {}
    if not w.get("enabled", False):
        raise Failed(tr(
            "L3 写日程接口默认关闭（当前只读模式）。如需启用：\n"
            "1. 在 ~/.claudesec/calendar.json 中显式设置 \"write\": {\"enabled\": true, \"require_confirmation\": true}\n"
            "2. 为日历后端单独开通写权限（例如 lark-cli 需额外授权 calendar:calendar.event:create）\n"
            "3. 写日程前（尤其含其他参会人）必须先经用户确认标题、起止时间与参会人",
            "L3 calendar write is disabled by default (read-only mode). To enable in the future:\n"
            "1. Set \"write\": {\"enabled\": true, \"require_confirmation\": true} in ~/.claudesec/calendar.json\n"
            "2. Grant write scopes to the calendar backend separately\n"
            "3. Always confirm title, start/end time and attendees with the user before creating an event",
        ))
    if w.get("require_confirmation", True) and not confirmed_by_user:
        att = ", ".join(attendees) if attendees else tr("无", "none")
        raise Failed(tr(
            f"写日程需要用户明确确认（缺少 --confirmed-by-user）。待确认内容：标题「{title}」，时间 {start} – {end}，参会人：{att}",
            f"Creating an event requires explicit user confirmation (--confirmed-by-user). Preview: \"{title}\", {start} - {end}, attendees: {att}",
        ))
    raise Failed(tr(
        "L3 写日程接口目前仅预留护栏与配置位，尚未开放实际写入后端。",
        "L3 calendar write is currently a reserved guarded interface; backend write execution is not implemented yet.",
    ))


# ---------- formatting ----------

def format_event_line(ev, *, show_date=False):
    s, e = ev["start"], ev["end"]
    if ev["all_day"]:
        dates = event_covers_dates(ev)
        if len(dates) == 1:
            when = f"{dates[0]:%m-%d} " + tr("全天", "all-day") if show_date else tr("全天", "all-day")
        else:
            when = f"{dates[0]:%m-%d}–{dates[-1]:%m-%d} " + tr("全天", "all-day")
    else:
        when = f"{s:%m-%d %H:%M}–{e:%H:%M}" if show_date else f"{s:%H:%M}–{e:%H:%M}"
    tags = []
    if ev["kind"] == "ooo":
        tags.append("OOO")
    elif ev["kind"] == "free":
        tags.append(tr("已拒绝", "declined") if ev["rsvp"] == "decline" else tr("空闲", "free"))
    if ev["rsvp"] == "needs_action":
        tags.append(tr("待确认", "needs action"))
    elif ev["rsvp"] == "tentative":
        tags.append(tr("暂定", "tentative"))
    tag_s = (" [" + ", ".join(tags) + "]") if tags else ""
    return f"- {when} {ev['summary']}{tag_s}"


def format_daily_context(conf, events, now_dt):
    """Build compact L2 context: today's events + upcoming OOO within lookahead days."""
    today = now_dt.date()
    day_start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + dt.timedelta(days=1)
    today_events = [
        e for e in filter_overlapping(events, day_start, day_end)
        if e["rsvp"] != "decline" and e["raw_status"] != "cancelled"
    ]
    ooo_events = [e for e in events if e["kind"] == "ooo" and effective_end(e) > day_start]
    lines = [tr(
        f"[日历] 今日日程（{today:%Y-%m-%d} {weekday_label(today)}）：",
        f"[calendar] Today ({today:%Y-%m-%d} {weekday_label(today)}):",
    )]
    if today_events:
        for ev in today_events[:12]:
            lines.append(format_event_line(ev, show_date=False))
        if len(today_events) > 12:
            lines.append(tr(f"- （其余 {len(today_events) - 12} 条见 `claudesec plugin calendar today`）",
                            f"- ({len(today_events) - 12} more via `claudesec plugin calendar today`)"))
    else:
        lines.append(tr("- 今日无日程", "- No events today"))
    if ooo_events:
        lines.append(tr(
            f"未来 {conf['ooo_lookahead_days']} 天休假/不在岗：",
            f"Upcoming OOO (next {conf['ooo_lookahead_days']} days):",
        ))
        for ev in ooo_events[:8]:
            dates = event_covers_dates(ev)
            d_span = (tr(f"{dates[0]:%m-%d}（{weekday_label(dates[0])}）",
                         f"{dates[0]:%m-%d} ({weekday_label(dates[0])})")
                      if len(dates) == 1 else f"{dates[0]:%m-%d}–{dates[-1]:%m-%d}")
            anchor = dt.datetime.combine(dates[-1], dt.time(10, 0), tzinfo=now_dt.tzinfo)
            ret = next_workday_after(anchor, ooo_events, conf["workdays"])
            lines.append(tr(
                f"- {d_span} {ev['summary']}（复工：{ret:%m-%d} {weekday_label(ret.date())}）",
                f"- {d_span} {ev['summary']} (back: {ret:%m-%d} {weekday_label(ret.date())})",
            ))
    text = "\n".join(lines)
    if len(text) > DAILY_CONTEXT_MAX_CHARS:
        text = text[:DAILY_CONTEXT_MAX_CHARS - 20].rstrip() + "\n..."
    return text


# ---------- claudesec plugin hooks ----------

def remind_check(cfg, reminder):
    """L1 hook: check conflicts when scheduling or moving a `secretary` reminder (read-only advice)."""
    if reminder.get("target") != "secretary" or reminder.get("status") != "pending":
        return ""
    conf = load_conf(required=False)
    if conf is None:
        return ""
    tz = resolve_tz(conf.get("timezone", ""))
    due_dt = dt.datetime.fromisoformat(reminder["due"]).astimezone(tz)
    win_start = due_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    win_end = win_start + dt.timedelta(days=15)
    try:
        events = fetch_events_cached(conf, win_start, win_end, use_cache=True)
    except Exception:
        return ""
    ooo_hits, busy_hits = find_conflicts(due_dt, events, margin_minutes=conf["conflict_window_minutes"])
    notes = []
    if ooo_hits:
        all_ooo = [e for e in events if e["kind"] == "ooo"]
        nxt = next_workday_after(due_dt, all_ooo, conf["workdays"])
        notes.append(tr(
            f"[日历提示] {reminder['id']} 撞上休假「{ooo_hits[0]['summary']}」，建议改期到复工日："
            f"`claudesec remind --move {reminder['id']} \"{nxt:%Y-%m-%d %H:%M}\"`",
            f"[calendar] {reminder['id']} hits OOO \"{ooo_hits[0]['summary']}\"; suggested reschedule: "
            f"`claudesec remind --move {reminder['id']} \"{nxt:%Y-%m-%d %H:%M}\"`",
        ))
    elif busy_hits:
        ev = busy_hits[0]
        rsvp_note = (tr("，待确认", ", needs action") if ev["rsvp"] == "needs_action"
                     else tr("，暂定", ", tentative") if ev["rsvp"] == "tentative" else "")
        notes.append(tr(
            f"[日历提示] {reminder['id']} 撞上日程「{ev['summary']}」"
            f"（{ev['start']:%H:%M}–{ev['end']:%H:%M}{rsvp_note}），如需避开可用 `claudesec remind --move {reminder['id']} <时间>`。",
            f"[calendar] {reminder['id']} overlaps \"{ev['summary']}\" "
            f"({ev['start']:%H:%M}-{ev['end']:%H:%M}{rsvp_note}); reschedule with `claudesec remind --move {reminder['id']} <WHEN>` if needed.",
        ))
    return "\n".join(notes)


def daily_context(cfg, source):
    """L2 hook: inject today's schedule + upcoming OOO on first user message of the day or session start."""
    if source not in ("first_sight", "session_start"):
        return ""
    conf = load_conf(required=False)
    if conf is None:
        return ""
    now_dt = now_local(conf)
    win_start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    win_end = win_start + dt.timedelta(days=conf["ooo_lookahead_days"] + 14)
    try:
        events = fetch_events_cached(conf, win_start, win_end, use_cache=True)
    except Exception:
        return ""
    if source == "first_sight":
        st = read_json(state_path(), {})
        st["last_daily_inject_date"] = now_dt.date().isoformat()
        with contextlib.suppress(OSError):
            atomic_write_json(state_path(), st)
    return format_daily_context(conf, events, now_dt)


def watchdog_tick(cfg, *, backend=None, now_t=None, force=False):
    """L1 background hook: periodically scan upcoming OOO and auto-defer colliding secretary reminders."""
    conf = load_conf(required=False)
    if conf is None:
        return []
    now_dt = now_local(conf, now_t)
    now_ts = now_dt.timestamp()
    st = read_json(state_path(), {})
    interval_secs = conf["sync_interval_minutes"] * 60
    if not force and (now_ts - float(st.get("last_sync_ts") or 0)) < interval_secs:
        return []
    win_start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    win_end = win_start + dt.timedelta(days=conf["ooo_lookahead_days"] + 14)
    try:
        events = fetch_events_cached(conf, win_start, win_end, backend=backend, use_cache=False, now_ts=now_ts)
        actions = []
        if conf["auto_defer_secretary_reminders"]:
            actions = defer_secretary_reminders(
                conf, backend=backend, events=events, dry_run=False, now_t=now_dt, notify=True
            )
        st.update(last_sync_ts=now_ts, last_sync_at=now_dt.isoformat(timespec="seconds"), last_error="")
        with contextlib.suppress(OSError):
            atomic_write_json(state_path(), st)
        return actions
    except Exception as e:
        st.update(last_sync_ts=now_ts, last_sync_at=now_dt.isoformat(timespec="seconds"),
                  last_error=f"{type(e).__name__}: {e}")
        with contextlib.suppress(OSError):
            atomic_write_json(state_path(), st)
        print(f"claudesec plugin calendar: watchdog sync failed: {e}", file=sys.stderr)
        return []


def prompt(cfg, who):
    if who.get("role") != "secretary":
        return ""
    return tr(
        """## 日历与日程联动

已启用 `calendar` 插件（只读优先），查询命令：`claudesec plugin calendar today | range | ooo | freebusy | search | check`。
- **设 `secretary` 提醒前先看日程**：给用户本人（`target=secretary`）设提醒前先看今日/目标日日程与未来休假；撞会议或撞休假时主动避开，或用 `claudesec remind --move rN <时间>` 保留编号改期。给 worker 的后台定时任务不受用户休假影响。
- **休假自动顺延**：后台定期扫描未来 14 天休假，仅对 `target=secretary` 撞休假的提醒自动顺延到复工首个工作日同一时间并通知一行；收到顺延通知后顺手转告用户一行即可，无需反复弹窗确认。
- **只做「日程 × 手头任务」的关联提醒**：结合每日注入的今日日程与两周休假，只提醒与手头 worker / 决策队列 / 待办（notices）相关的事项（例如会前关联材料还没交卷、休假前有哪些待定队列需今天拍板）；**不要**复刻日历 App 自带的普通会前弹窗提醒。
- **写日程（L3）默认关闭**：不要擅自尝试创建/修改外部日程；即便未来开启写开关，也必须先向用户明确确认标题、起止时间与参会人。
""",
        """## Calendar Integration

The `calendar` plugin is enabled (read-only by default). Commands: `claudesec plugin calendar today | range | ooo | freebusy | search | check`.
- **Check before scheduling `secretary` reminders**: before setting a reminder for the user (`target=secretary`), check meetings and OOO; avoid conflicts or reschedule in place with `claudesec remind --move rN <WHEN>`. Worker background reminders are unaffected by the user's leave.
- **Auto-deferral on leave**: the background scanner checks upcoming OOO and automatically moves colliding `target=secretary` reminders to the next workday at the same time (leaving worker reminders intact), sending a one-line notice.
- **Only correlate schedule with active work**: use the daily schedule + upcoming OOO context to flag links with workers, decision queue, or notices (e.g. prep work not done before a review, or pending decisions before leave). Do **not** duplicate normal pre-meeting reminders that the calendar app already sends.
- **L3 write is disabled by default**: do not try to create or edit external calendar events unless explicitly enabled and confirmed with the user (title, time, attendees).
""",
    )


# ---------- CLI commands ----------

def _parse_bound(raw, tz, *, is_end=False):
    s = str(raw).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        d = dt.date.fromisoformat(s)
        if is_end:
            return dt.datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=tz)
        return dt.datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=tz)
    val, _, _ = parse_dt_field(s, tz)
    return val


def cmd_today(args):
    conf = load_conf()
    now_dt = now_local(conf)
    start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + dt.timedelta(days=1)
    events = fetch_events_cached(conf, start, end, use_cache=False)
    if args.json:
        print(json.dumps([serialize_event(e) for e in events], indent=2, ensure_ascii=False))
        return
    print(tr(f"今日日程（{start:%Y-%m-%d} {weekday_label(start.date())}）：",
             f"Today ({start:%Y-%m-%d} {weekday_label(start.date())}):"))
    if not events:
        print(tr("  （无日程）", "  (no events)"))
        return
    for ev in events:
        print(" " + format_event_line(ev, show_date=False))


def cmd_range(args):
    conf = load_conf()
    now_dt = now_local(conf)
    tz = now_dt.tzinfo
    start = _parse_bound(args.start, tz, is_end=False)
    if args.end:
        end = _parse_bound(args.end, tz, is_end=True)
    else:
        days = max(1, int(args.days or 7))
        end = start + dt.timedelta(days=days)
    if end <= start:
        raise Failed(tr("结束时间必须晚于开始时间", "end time must be after start time"))
    events = fetch_events_cached(conf, start, end, use_cache=False)
    if args.json:
        print(json.dumps([serialize_event(e) for e in events], indent=2, ensure_ascii=False))
        return
    print(tr(f"日程（{start:%Y-%m-%d} – {end:%Y-%m-%d}，共 {len(events)} 条）：",
             f"Events ({start:%Y-%m-%d} to {end:%Y-%m-%d}, {len(events)} total):"))
    if not events:
        print(tr("  （无日程）", "  (no events)"))
        return
    for ev in events:
        print(" " + format_event_line(ev, show_date=True))


def cmd_ooo(args):
    conf = load_conf()
    now_dt = now_local(conf)
    days = max(1, int(args.days or conf["ooo_lookahead_days"]))
    start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + dt.timedelta(days=days + 14)
    events = fetch_events_cached(conf, start, end, use_cache=False)
    window_end = start + dt.timedelta(days=days)
    all_ooo = [e for e in events if e["kind"] == "ooo"]
    in_window = [e for e in all_ooo if e["start"] < window_end and effective_end(e) > start]
    if args.json:
        out = []
        for ev in in_window:
            dates = event_covers_dates(ev)
            anchor = dt.datetime.combine(dates[-1], dt.time(10, 0), tzinfo=now_dt.tzinfo)
            ret = next_workday_after(anchor, all_ooo, conf["workdays"])
            row = serialize_event(ev)
            row["dates"] = [d.isoformat() for d in dates]
            row["next_workday"] = ret.date().isoformat()
            out.append(row)
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return
    print(tr(f"未来 {days} 天休假/不在岗：", f"Upcoming OOO (next {days} days):"))
    if not in_window:
        print(tr("  （无休假安排）", "  (no OOO scheduled)"))
        return
    for ev in in_window:
        dates = event_covers_dates(ev)
        span = f"{dates[0]:%Y-%m-%d} ({weekday_label(dates[0])})" if len(dates) == 1 else f"{dates[0]:%Y-%m-%d}–{dates[-1]:%Y-%m-%d}"
        anchor = dt.datetime.combine(dates[-1], dt.time(10, 0), tzinfo=now_dt.tzinfo)
        ret = next_workday_after(anchor, all_ooo, conf["workdays"])
        print(tr(
            f"  - {span}  {ev['summary']}  [{ev['ooo_reason']}] → 复工：{ret:%Y-%m-%d}（{weekday_label(ret.date())}）",
            f"  - {span}  {ev['summary']}  [{ev['ooo_reason']}] -> back: {ret:%Y-%m-%d} ({weekday_label(ret.date())})",
        ))


def cmd_freebusy(args):
    conf = load_conf()
    now_dt = now_local(conf)
    tz = now_dt.tzinfo
    start = _parse_bound(args.start, tz, is_end=False) if args.start else now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    end = _parse_bound(args.end, tz, is_end=True) if args.end else start + dt.timedelta(days=1)
    if end <= start:
        raise Failed(tr("结束时间必须晚于开始时间", "end time must be after start time"))
    be = get_backend(conf)
    busy = be.freebusy(start, end, user_id=args.user_id)
    work_hours = args.work_hours or conf["work_hours"]
    min_minutes = args.min_minutes or DEFAULT_MIN_SLOT_MINUTES
    free_slots = compute_free_slots(
        start, end, busy, work_hours=work_hours, workdays=conf["workdays"], min_minutes=min_minutes
    )
    if args.json:
        print(json.dumps({
            "start": start.isoformat(timespec="seconds"),
            "end": end.isoformat(timespec="seconds"),
            "busy": [{**b, "start": b["start"].isoformat(timespec="seconds"), "end": b["end"].isoformat(timespec="seconds")} for b in busy],
            "free_slots": [{"start": s["start"].isoformat(timespec="seconds"), "end": s["end"].isoformat(timespec="seconds")} for s in free_slots],
        }, indent=2, ensure_ascii=False))
        return
    print(tr(f"忙闲时段（{start:%Y-%m-%d %H:%M} – {end:%Y-%m-%d %H:%M}）：",
             f"Free/Busy ({start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M}):"))
    if busy:
        print(tr("  忙碌：", "  Busy:"))
        for b in busy:
            print(f"    - {b['start']:%m-%d %H:%M}–{b['end']:%H:%M} ({b.get('rsvp', 'busy')})")
    else:
        print(tr("  忙碌：（无）", "  Busy: (none)"))
    print(tr(f"  可用空档（工作时段 {work_hours}，≥{min_minutes}m）：",
             f"  Available slots (work hours {work_hours}, >= {min_minutes}m):"))
    if free_slots:
        for sl in free_slots:
            mins = int((sl["end"] - sl["start"]).total_seconds() // 60)
            print(f"    - {sl['start']:%m-%d} ({weekday_label(sl['start'].date())}) {sl['start']:%H:%M}–{sl['end']:%H:%M} ({mins}m)")
    else:
        print(tr("    （无可用空档）", "    (no available slots)"))


def cmd_search(args):
    conf = load_conf()
    now_dt = now_local(conf)
    tz = now_dt.tzinfo
    days = max(1, int(args.days or 30))
    start = _parse_bound(args.start, tz, is_end=False) if args.start else now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    end = _parse_bound(args.end, tz, is_end=True) if args.end else start + dt.timedelta(days=days)
    be = get_backend(conf)
    events = be.search(args.query, start, end)
    if args.json:
        print(json.dumps([serialize_event(e) for e in events], indent=2, ensure_ascii=False))
        return
    print(tr(f"搜索「{args.query}」（共 {len(events)} 条）：", f"Search \"{args.query}\" ({len(events)} matches):"))
    if not events:
        print(tr("  （无匹配日程）", "  (no matches)"))
        return
    for ev in events:
        print(" " + format_event_line(ev, show_date=True))


def cmd_check(args):
    conf = load_conf()
    now_dt = now_local(conf)
    be = get_backend(conf)
    health = be.check_health()
    days = max(1, int(args.days or conf["ooo_lookahead_days"]))
    win_start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    win_end = win_start + dt.timedelta(days=days + 14)
    events = fetch_events_cached(conf, win_start, win_end, backend=be, use_cache=False)
    today_end = win_start + dt.timedelta(days=1)
    today_evs = [e for e in filter_overlapping(events, win_start, today_end) if e["rsvp"] != "decline"]
    ooo_in_window = [e for e in events if e["kind"] == "ooo"
                     and e["start"] < win_start + dt.timedelta(days=days) and effective_end(e) > win_start]
    dry_run = bool(args.dry_run or not conf["auto_defer_secretary_reminders"])
    actions = defer_secretary_reminders(
        conf, backend=be, events=events, days=days, dry_run=dry_run, now_t=now_dt, notify=False
    )
    print(tr(
        f"日历后端正常：{health['detail']}（provider={conf['provider']}，写日程={'开启' if conf['write']['enabled'] else '关闭'}）",
        f"Calendar backend OK: {health['detail']} (provider={conf['provider']}, write={'enabled' if conf['write']['enabled'] else 'disabled'})",
    ))
    print(tr(
        f"今日日程：{len(today_evs)} 条；未来 {days} 天休假/不在岗：{len(ooo_in_window)} 条",
        f"Today's events: {len(today_evs)}; OOO in next {days} days: {len(ooo_in_window)}",
    ))
    for ev in ooo_in_window:
        dates = event_covers_dates(ev)
        span = dates[0].isoformat() if len(dates) == 1 else f"{dates[0].isoformat()}..{dates[-1].isoformat()}"
        print(f"  OOO: {span} {ev['summary']} [{ev['ooo_reason']}]")
    if actions:
        verb = tr("将顺延（dry-run 未改动）", "would defer (dry-run)") if dry_run else tr("已顺延", "deferred")
        print(tr(f"撞休假的 secretary 提醒（{verb}，worker 任务不动）：",
                 f"Secretary reminders hitting OOO ({verb}; worker reminders untouched):"))
        for a in actions:
            old_t = dt.datetime.fromisoformat(a["old_due"]).astimezone(now_dt.tzinfo)
            new_t = dt.datetime.fromisoformat(a["new_due"]).astimezone(now_dt.tzinfo)
            print(f"  - {a['id']}: {old_t:%Y-%m-%d %H:%M} → {new_t:%Y-%m-%d %H:%M} ({a['ooo_summary']}) | {a['text'][:60]}")
    else:
        print(tr("撞休假的 secretary 提醒：无", "Secretary reminders hitting OOO: none"))


def cmd_create(args):
    conf = load_conf()
    guard_write_event(
        conf,
        title=args.title,
        start=args.start,
        end=args.end,
        attendees=args.attendee or (),
        confirmed_by_user=args.confirmed_by_user,
    )


def run(fn):
    def go(args):
        try:
            fn(args)
        except Failed as e:
            print(f"claudesec plugin calendar: {e}", file=sys.stderr)
            sys.exit(1)
        except Exception as e:
            print(f"claudesec plugin calendar: {type(e).__name__}: {e}", file=sys.stderr)
            sys.exit(1)
    return go


def commands(sub):
    """claudesec plugin calendar today|range|ooo|freebusy|search|check|create"""
    s = sub.add_parser("today", help="today's schedule")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=run(cmd_today))

    s = sub.add_parser("range", help="schedule for a date/time range")
    s.add_argument("start", help="start date or ISO datetime (e.g. 2026-12-09)")
    s.add_argument("end", nargs="?", help="optional end date or ISO datetime")
    s.add_argument("--days", type=int, default=7, help="days from start when end is omitted (default 7)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=run(cmd_range))

    s = sub.add_parser("ooo", help="upcoming leave / out-of-office schedule")
    s.add_argument("--days", type=int, help="lookahead days (default from config, 14)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=run(cmd_ooo))

    s = sub.add_parser("freebusy", help="query busy periods and find free slots")
    s.add_argument("start", nargs="?", help="start date or ISO datetime (default today)")
    s.add_argument("end", nargs="?", help="end date or ISO datetime (default end of start day)")
    s.add_argument("--work-hours", help=f"working hours HH:MM-HH:MM (default {DEFAULT_WORK_HOURS})")
    s.add_argument("--min-minutes", type=int, default=DEFAULT_MIN_SLOT_MINUTES, help="minimum free slot minutes")
    s.add_argument("--user-id", help="optional target user id (provider-specific)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=run(cmd_freebusy))

    s = sub.add_parser("search", help="search calendar events")
    s.add_argument("query", help="search keyword")
    s.add_argument("--start", help="range start (default today)")
    s.add_argument("--end", help="range end (default +30d)")
    s.add_argument("--days", type=int, default=30, help="days from start when end is omitted")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=run(cmd_search))

    s = sub.add_parser("check", help="verify config/backend, show OOO, and check/defer colliding secretary reminders")
    s.add_argument("--dry-run", action="store_true", help="preview deferrals without modifying reminders.json")
    s.add_argument("--days", type=int, help="lookahead days (default from config, 14)")
    s.set_defaults(fn=run(cmd_check))

    s = sub.add_parser("create", help="L3 reserved: create a calendar event (disabled by default)")
    s.add_argument("--title", required=True)
    s.add_argument("--start", required=True)
    s.add_argument("--end", required=True)
    s.add_argument("--attendee", action="append", default=[])
    s.add_argument("--confirmed-by-user", action="store_true")
    s.set_defaults(fn=run(cmd_create))
