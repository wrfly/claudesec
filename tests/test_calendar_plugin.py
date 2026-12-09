"""Calendar plugin (plugins/calendar) + core remind --move and plugin hooks tests.

    env -u ANTIGRAVITY_CONVERSATION_ID -u CLAUDESEC_WORKER python3 -m unittest tests/test_calendar_plugin.py
"""
import argparse
import contextlib
import datetime as dt
import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_external_sessions import load

REPO = Path(__file__).resolve().parent.parent
CAL_PLUGIN_DIR = REPO / "plugins" / "calendar"
TZ_SG = dt.timezone(dt.timedelta(hours=8))
CJK = re.compile(r"[　-〿一-鿿＀-￯]")


def fake_lark_agenda_payload():
    """Realistic lark-cli calendar +agenda --as user --format json payload."""
    return {
        "ok": True,
        "identity": "user",
        "data": [
            {
                "event_id": "evt-meet-1",
                "summary": "Orbit Sharing and self regression workshop",
                "start_time": {"datetime": "2026-12-09T16:00:00+08:00", "timezone": "Asia/Singapore"},
                "end_time": {"datetime": "2026-12-09T17:00:00+08:00", "timezone": "Asia/Singapore"},
                "free_busy_status": "busy",
                "self_rsvp_status": "needs_action",
                "event_organizer": {"display_name": "Henry Li"},
                "description": "",
            },
            {
                "event_id": "evt-discuss-leave",
                "summary": "休假排班讨论会",
                "start_time": {"datetime": "2026-12-10T10:00:00+08:00", "timezone": "Asia/Singapore"},
                "end_time": {"datetime": "2026-12-10T11:00:00+08:00", "timezone": "Asia/Singapore"},
                "free_busy_status": "busy",
                "self_rsvp_status": "accept",
                "description": "",
            },
            {
                "event_id": "evt-ooo-1214",
                "summary": "休假中（上午）/ 0.5-Days Time off",
                "start_time": {"datetime": "2026-12-14T00:00:00+08:00", "timezone": "Asia/Singapore"},
                "end_time": {"datetime": "2026-12-14T23:59:59+08:00", "timezone": "Asia/Singapore"},
                "free_busy_status": "busy",
                "self_rsvp_status": "accept",
                "description": "若删除此日程，请假系统中的休假申请不会被撤销。If the event is deleted, the leave request in the time off system won't be revoked. ",
            },
            {
                "event_id": "evt-declined",
                "summary": "EOY Party",
                "start_time": {"datetime": "2026-12-21T17:00:00+08:00", "timezone": "Asia/Singapore"},
                "end_time": {"datetime": "2026-12-21T22:00:00+08:00", "timezone": "Asia/Singapore"},
                "free_busy_status": "busy",
                "self_rsvp_status": "decline",
                "description": "",
            },
            {
                "event_id": "evt-holiday-1225",
                "summary": "公共假期中（1天）/ 1-Days on public holiday 00:00 - 23:59",
                "start_time": {"datetime": "2026-12-25T00:00:00+08:00", "timezone": "Asia/Singapore"},
                "end_time": {"datetime": "2026-12-25T23:59:59+08:00", "timezone": "Asia/Singapore"},
                "free_busy_status": "busy",
                "self_rsvp_status": "accept",
                "description": "",
            },
            {
                "event_id": "evt-ooo-eoy",
                "summary": "休假中（4 天）/ 4-Days Time off",
                "start_time": {"datetime": "2026-12-28T00:00:00+08:00", "timezone": "Asia/Singapore"},
                "end_time": {"datetime": "2026-12-31T23:59:59+08:00", "timezone": "Asia/Singapore"},
                "free_busy_status": "busy",
                "self_rsvp_status": "accept",
                "description": "若删除此日程，请假系统中的休假申请不会被撤销。",
            },
        ],
        "meta": {"count": 6},
    }


def fake_lark_freebusy_payload():
    return {
        "ok": True,
        "identity": "user",
        "data": [
            {"start_time": "2026-12-09T10:30:00+08:00", "end_time": "2026-12-09T12:00:00+08:00", "rsvp_status": "accept"},
            {"start_time": "2026-12-09T16:00:00+08:00", "end_time": "2026-12-09T17:00:00+08:00", "rsvp_status": "needs_action"},
        ],
    }


def fake_lark_primary_payload():
    return {
        "ok": True,
        "identity": "user",
        "data": {
            "calendars": [{
                "calendar": {
                    "calendar_id": "feishu.cn_primary@group.calendar.feishu.cn",
                    "summary": "Shaun",
                    "type": "primary",
                }
            }]
        },
    }


def fake_lark_search_payload():
    return {
        "ok": True,
        "identity": "user",
        "data": [
            {
                "event_id": "evt-ooo-1214",
                "summary": "休假中（上午）/ 0.5-Days Time off",
                "start": {"date_time": "2026-12-14T00:00:00+08:00", "timezone": "Asia/Singapore"},
                "end": {"date_time": "2026-12-14T23:59:59+08:00", "timezone": "Asia/Singapore"},
            }
        ],
    }


class FakeBackend:
    """In-memory backend for unit tests."""

    def __init__(self, plugin_ns, raw_events, conf, freebusy_blocks=None):
        self.plugin = plugin_ns
        self.raw_events = raw_events
        self.conf = conf
        self.tz = plugin_ns["resolve_tz"](conf.get("timezone", ""))
        self.freebusy_blocks = freebusy_blocks
        self.calls = []

    def list_events(self, start_dt, end_dt):
        self.calls.append(("list_events", start_dt, end_dt))
        norm = [self.plugin["normalize_event"](r, "fake", self.conf, self.tz) for r in self.raw_events]
        return self.plugin["sort_events"](self.plugin["filter_overlapping"](norm, start_dt, end_dt))

    def freebusy(self, start_dt, end_dt, user_id=None):
        self.calls.append(("freebusy", start_dt, end_dt, user_id))
        if self.freebusy_blocks is not None:
            return list(self.freebusy_blocks)
        evs = self.list_events(start_dt, end_dt)
        return [
            {"start": max(e["start"], start_dt), "end": min(self.plugin["effective_end"](e), end_dt),
             "rsvp": e["rsvp"], "kind": e["kind"], "summary": e["summary"]}
            for e in evs if e["kind"] in ("busy", "ooo")
        ]

    def search(self, query, start_dt, end_dt):
        self.calls.append(("search", query, start_dt, end_dt))
        q = query.lower()
        return [e for e in self.list_events(start_dt, end_dt) if q in e["summary"].lower()]

    def check_health(self):
        self.calls.append(("check_health",))
        return {"ok": True, "detail": "fake calendar"}


class CalendarBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def load_with_calendar(self, cal_conf=None, lang="zh"):
        (self.home / "config.json").write_text(json.dumps({"language": lang}))
        (self.home / "plugins").mkdir(parents=True, exist_ok=True)
        os.symlink(CAL_PLUGIN_DIR, self.home / "plugins" / "calendar")
        if cal_conf is not None:
            (self.home / "calendar.json").write_text(json.dumps(cal_conf))
        cs = load(self.home)
        cs.lang.cache_clear()
        cs.external_sessions = lambda: []
        cs.alive_windows = lambda: set()
        cs.spend_today_line = lambda **kw: ""
        cs.worker_usage = lambda workers: {n: None for n in workers}
        cs.worker_moneys = lambda workers: {n: "" for n in workers}
        plugin = next(ns for ns in cs.PLUGINS if ns["__plugin__"] == "calendar")
        return cs, plugin

    def run_cli(self, cs, *argv):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with mock.patch("sys.argv", ["claudesec", *argv]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cs.main()
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else 1
                if isinstance(e.code, str):
                    err.write(e.code)
        return code, out.getvalue(), err.getvalue()


class RemindMoveAndZeroOverhead(CalendarBase):
    def test_no_plugin_zero_overhead_and_behavior_unchanged(self):
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        cs = load(self.home)
        self.assertEqual(cs.PLUGINS, [])
        with mock.patch.object(cs, "plugin_calls") as pc:
            self.assertEqual(cs.plugin_remind_check({"id": "r1", "target": "secretary"}), [])
            self.assertEqual(cs.plugin_daily_context("first_sight"), [])
            cs.check_plugins()
            pc.assert_not_called()
        # Watchdog loop without plugins does not invoke check_plugins
        for name in ("fire_due_reminders", "check_watch", "check_stuck", "check_runaway",
                     "check_stale", "check_leftovers", "check_idle", "check_plugins"):
            setattr(cs, name, mock.Mock(return_value=None))
        cs.current_run = mock.Mock(side_effect=[77, None])
        with mock.patch.object(cs.time, "sleep"), contextlib.redirect_stdout(io.StringIO()):
            cs.check_reminders(77)
        cs.check_plugins.assert_not_called()

    def test_remind_move_preserves_id_and_clears_outbox(self):
        cs = load(self.home)
        (self.home / "reminders.json").write_text(json.dumps({
            "next_id": 275,
            "items": [
                {"id": "r262", "due": "2099-12-14T10:00:00+08:00", "target": "secretary",
                 "text": "review duty policy", "every": None, "status": "pending", "created_at": "2026-12-07T10:00:00+08:00"},
                {"id": "r200", "due": "2099-12-14T10:00:00+08:00", "target": "secretary",
                 "text": "already fired", "every": None, "status": "fired"},
            ],
            "outbox": [{"id": "r262", "due": "2099-12-14T10:00:00+08:00"}],
        }))
        code, out, err = self.run_cli(cs, "remind", "--move", "r262", "2099-12-15 10:00")
        self.assertEqual(code, 0, err)
        self.assertIn("r262", out)
        saved = json.loads((self.home / "reminders.json").read_text())
        self.assertEqual(saved["next_id"], 275)  # no new id consumed
        r262 = next(x for x in saved["items"] if x["id"] == "r262")
        self.assertTrue(r262["due"].startswith("2099-12-15T10:00:00"))
        self.assertEqual(r262["moved_from"], "2099-12-14T10:00:00+08:00")
        self.assertEqual(r262["target"], "secretary")
        self.assertEqual(r262["text"], "review duty policy")
        self.assertEqual(saved["outbox"], [])

        # Unquoted two-word date+time also works
        code, out, err = self.run_cli(cs, "remind", "--move", "r262", "2099-12-16", "11:30")
        self.assertEqual(code, 0, err)
        r262 = next(x for x in cs.read_reminders() if x["id"] == "r262")
        self.assertTrue(r262["due"].startswith("2099-12-16T11:30:00"))

        # Fired or missing id fails cleanly
        code, _, err = self.run_cli(cs, "remind", "--move", "r200", "2099-12-17 10:00")
        self.assertNotEqual(code, 0)
        self.assertIn("no pending reminder r200", err)

        # Past time fails cleanly
        code, _, err = self.run_cli(cs, "remind", "--move", "r262", "2020-01-01 10:00")
        self.assertNotEqual(code, 0)
        self.assertIn("already past", err)


class ClassificationAndDeferral(CalendarBase):
    def test_ooo_classification_native_first_and_keyword_fallback(self):
        cs, cal = self.load_with_calendar({"provider": "lark"})
        classify = cal["classify_event"]

        # Native Lark leave description beats everything, even non-all-day
        kind, reason = classify("0.5-Days Time off", all_day=False,
                                description="若删除此日程，请假系统中的休假申请不会被撤销。")
        self.assertEqual(kind, "ooo")
        self.assertEqual(reason, "native:lark_time_off")

        # Native event_type (e.g. Google outOfOffice)
        kind, reason = classify("Dentist", all_day=False, event_type="outOfOffice")
        self.assertEqual(kind, "ooo")
        self.assertIn("native:event_type", reason)

        # Native ICS OOF / categories
        kind, reason = classify("Away", all_day=False, ms_busy_status="OOF")
        self.assertEqual(kind, "ooo")
        self.assertIn("OOF", reason)
        kind, reason = classify("Personal", all_day=False, categories=["OOO"])
        self.assertEqual(kind, "ooo")

        # All-day keyword fallback hits public holiday & Chinese leave
        kind, reason = classify("公共假期中（1天）/ 1-Days on public holiday", all_day=True)
        self.assertEqual(kind, "ooo")
        self.assertTrue(reason.startswith("keyword:"))

        # Short meeting mentioning "休假" in title is NOT classified as OOO (prevents false positive!)
        kind, reason = classify("休假排班讨论会", all_day=False)
        self.assertEqual(kind, "busy")
        self.assertEqual(reason, "")

        # Declined or cancelled events are free (never block or defer)
        self.assertEqual(classify("休假", all_day=True, rsvp="decline")[0], "free")
        self.assertEqual(classify("休假", all_day=True, raw_status="cancelled")[0], "free")

    def test_defer_only_secretary_skips_worker_and_multi_day_holidays(self):
        cs, cal = self.load_with_calendar({"provider": "lark", "timezone": "Asia/Shanghai"})
        alerts = []
        cs.raise_alert = lambda msg, key=None: alerts.append((msg, key))
        (self.home / "reminders.json").write_text(json.dumps({
            "next_id": 300,
            "items": [
                {"id": "r262", "due": "2026-12-14T10:00:00+08:00", "target": "secretary",
                 "text": "Duty policy 1-week review", "every": None, "status": "pending"},
                {"id": "r274", "due": "2026-12-14T15:00:00+08:00", "target": "secretary",
                 "text": "Ask DBA for RDS resize", "every": None, "status": "pending"},
                {"id": "r211", "due": "2026-12-14T03:00:00+08:00", "target": "tcedaily",
                 "text": "Daily TCE check", "every": 86400, "status": "pending"},
                {"id": "r280", "due": "2026-12-25T11:00:00+08:00", "target": "secretary",
                 "text": "Year-end check", "every": None, "status": "pending"},
                {"id": "r281", "due": "2026-12-10T10:30:00+08:00", "target": "secretary",
                 "text": "Regular day reminder", "every": None, "status": "pending"},
            ],
        }))
        conf = cal["load_conf"]()
        fb = FakeBackend(cal, fake_lark_agenda_payload()["data"], conf)
        now_t = dt.datetime(2026, 12, 9, 15, 0, tzinfo=TZ_SG)

        # Dry-run previews without touching reminders.json or alerting
        plan = cal["defer_secretary_reminders"](conf, backend=fb, days=20, dry_run=True, now_t=now_t)
        self.assertEqual([(a["id"], a["new_due"], a["moved"]) for a in plan], [
            ("r262", "2026-12-15T10:00:00+08:00", False),
            ("r274", "2026-12-15T15:00:00+08:00", False),
            ("r280", "2027-01-01T11:00:00+08:00", False),  # skips 12-25 holiday + weekend + 12-28..31 4-day leave!
        ])
        self.assertEqual(alerts, [])
        still_r262 = next(x for x in cs.read_reminders() if x["id"] == "r262")
        self.assertEqual(still_r262["due"], "2026-12-14T10:00:00+08:00")

        # Real run moves only secretary reminders, preserves ids, leaves r211 (worker) and r281 untouched
        done = cal["defer_secretary_reminders"](conf, backend=fb, days=20, dry_run=False, now_t=now_t)
        self.assertEqual([a["id"] for a in done], ["r262", "r274", "r280"])
        self.assertTrue(all(a["moved"] for a in done))
        by_id = {x["id"]: x for x in cs.read_reminders()}
        self.assertEqual(by_id["r262"]["due"], "2026-12-15T10:00:00+08:00")
        self.assertEqual(by_id["r274"]["due"], "2026-12-15T15:00:00+08:00")
        self.assertEqual(by_id["r280"]["due"], "2027-01-01T11:00:00+08:00")
        self.assertEqual(by_id["r211"]["due"], "2026-12-14T03:00:00+08:00")  # worker untouched!
        self.assertEqual(by_id["r281"]["due"], "2026-12-10T10:30:00+08:00")  # non-OOO day untouched!
        self.assertEqual(len(alerts), 1)
        self.assertIn("r262", alerts[0][0])
        self.assertIn("r274", alerts[0][0])
        self.assertTrue(alerts[0][1].startswith("calendar-defer-"))

    def test_remind_check_conflict_advice_on_create_and_move(self):
        cs, cal = self.load_with_calendar({"provider": "lark", "timezone": "Asia/Shanghai"})
        conf = cal["load_conf"]()
        fb = FakeBackend(cal, fake_lark_agenda_payload()["data"], conf)
        cal["get_backend"] = lambda c: fb

        # Meeting overlap on secretary reminder
        note = cal["remind_check"](cs.config(), {
            "id": "r1", "due": "2026-12-09T16:30:00+08:00", "target": "secretary", "status": "pending", "text": "ping"
        })
        self.assertIn("Orbit Sharing", note)
        self.assertIn("待确认", note)
        self.assertIn("remind --move r1", note)

        # OOO overlap suggests next workday
        note_ooo = cal["remind_check"](cs.config(), {
            "id": "r2", "due": "2026-12-14T10:00:00+08:00", "target": "secretary", "status": "pending", "text": "ping"
        })
        self.assertIn("休假", note_ooo)
        self.assertIn("2026-12-15 10:00", note_ooo)

        # Worker reminder gets no conflict advice
        note_w = cal["remind_check"](cs.config(), {
            "id": "r3", "due": "2026-12-14T10:00:00+08:00", "target": "tcedaily", "status": "pending", "text": "ping"
        })
        self.assertEqual(note_w, "")

        # End-to-end via `claudesec remind` CLI prints conflict advice after saving
        future_ooo = {
            "id": "ooo-2099", "summary": "Annual Leave",
            "start": "2099-12-14T00:00:00+08:00", "end": "2099-12-14T23:59:59+08:00",
            "all_day": True, "event_type": "outOfOffice",
        }
        cal["get_backend"] = lambda c: FakeBackend(cal, [future_ooo], conf)
        code, out, err = self.run_cli(cs, "remind", "2099-12-14 10:00", "secretary", "check", "metrics")
        self.assertEqual(code, 0, err)
        self.assertIn("r1:", out)
        self.assertIn("撞上休假", out)
        self.assertIn("remind --move r1", out)

        # `claudesec plugin` lists calendar hooks and commands
        code, out, err = self.run_cli(cs, "plugin")
        self.assertEqual(code, 0, err)
        self.assertIn("calendar", out)
        for h in ("prompt", "commands", "remind_check", "daily_context", "watchdog_tick"):
            self.assertIn(h, out)
        self.assertIn("claudesec plugin calendar today|range|ooo|freebusy|search|check|create", out)


class DailyContextPromptAndWatchdog(CalendarBase):
    def test_l2_daily_context_injection_first_sight_and_session_start(self):
        cs, cal = self.load_with_calendar({"provider": "lark", "timezone": "Asia/Shanghai"})
        conf = cal["load_conf"]()
        fb = FakeBackend(cal, fake_lark_agenda_payload()["data"], conf)
        cal["get_backend"] = lambda c: fb
        fixed_now = dt.datetime(2026, 12, 9, 9, 0, tzinfo=TZ_SG)
        cal["now_local"] = lambda c=None, now_t=None: fixed_now

        # Suppress review_due so first_sight_today only tests calendar injection cleanly
        cs.review_due = lambda today=None: False
        cs.stale_items = lambda: []

        first = cs.first_sight_today()
        self.assertIsNotNone(first)
        self.assertIn("[日历] 今日日程（2026-12-09 周三）", first)
        self.assertIn("Orbit Sharing", first)
        self.assertIn("未来 14 天休假/不在岗", first)
        self.assertIn("12-14", first)
        self.assertIn("复工：12-15 周二", first)
        # Second call same day returns None
        self.assertIsNone(cs.first_sight_today())

        # Startup briefing also carries daily calendar context
        brief = cs.secretary_startup_briefing()
        self.assertIn("Orbit Sharing", brief)
        self.assertIn("12-14", brief)
        self.assertLess(len(brief), 9500)

    def test_english_daily_context_has_no_chinese_from_plugin(self):
        cs, cal = self.load_with_calendar({"provider": "lark", "timezone": "Asia/Shanghai"}, lang="en")
        conf = cal["load_conf"]()
        en_events = [
            {
                "id": "e1", "summary": "Weekly Sync",
                "start": "2026-12-09T14:00:00+08:00", "end": "2026-12-09T15:00:00+08:00",
                "rsvp": "accept",
            },
            {
                "id": "e2", "summary": "Annual Leave",
                "start": "2026-12-14", "end": "2026-12-15",
                "all_day": True, "event_type": "outOfOffice",
            },
        ]
        fb = FakeBackend(cal, en_events, conf)
        cal["get_backend"] = lambda c: fb
        cal["now_local"] = lambda c=None, now_t=None: dt.datetime(2026, 12, 9, 9, 0, tzinfo=TZ_SG)

        brief = cs.secretary_startup_briefing()
        self.assertIn("[calendar] Today", brief)
        self.assertIn("Weekly Sync", brief)
        self.assertIn("Annual Leave", brief)
        self.assertEqual([l for l in brief.splitlines() if CJK.search(l)], [])

    def test_prompt_only_for_secretary_and_covers_rules(self):
        cs, cal = self.load_with_calendar({"provider": "lark"})
        sec_p = cal["prompt"](cs.config(), {"role": "secretary"})
        self.assertIn("claudesec plugin calendar", sec_p)
        self.assertIn("remind --move", sec_p)
        self.assertIn("日程 × 手头任务", sec_p)
        self.assertIn("L3", sec_p)
        self.assertEqual(cal["prompt"](cs.config(), {"role": "worker", "name": "w", "agent": "claude", "discuss": False}), "")

    def test_watchdog_tick_throttling_and_checker_integration(self):
        cs, cal = self.load_with_calendar({"provider": "lark", "sync_interval_minutes": 30, "timezone": "Asia/Shanghai"})
        conf = cal["load_conf"]()
        fb = FakeBackend(cal, fake_lark_agenda_payload()["data"], conf)
        cal["get_backend"] = lambda c: fb
        cs.raise_alert = mock.Mock()
        (self.home / "reminders.json").write_text(json.dumps({
            "next_id": 270,
            "items": [{
                "id": "r262", "due": "2026-12-14T10:00:00+08:00", "target": "secretary",
                "text": "Duty check", "every": None, "status": "pending",
            }],
        }))
        t0 = dt.datetime(2026, 12, 9, 15, 0, tzinfo=TZ_SG)
        actions = cal["watchdog_tick"](cs.config(), backend=fb, now_t=t0)
        self.assertEqual(len(actions), 1)
        self.assertEqual(len(fb.calls), 1)

        # Within 30 minutes: throttled, no backend call
        t1 = t0 + dt.timedelta(minutes=10)
        self.assertEqual(cal["watchdog_tick"](cs.config(), backend=fb, now_t=t1), [])
        self.assertEqual(len(fb.calls), 1)

        # After 30 minutes: sync runs again
        t2 = t0 + dt.timedelta(minutes=31)
        cal["watchdog_tick"](cs.config(), backend=fb, now_t=t2)
        self.assertEqual(len(fb.calls), 2)

        # In check_reminders loop, plugins tick is invoked when PLUGINS is non-empty
        for name in ("fire_due_reminders", "check_watch", "check_stuck", "check_runaway",
                     "check_stale", "check_leftovers", "check_idle"):
            setattr(cs, name, mock.Mock(return_value=None))
        cs.check_plugins = mock.Mock(return_value=None)
        cs.current_run = mock.Mock(side_effect=[99, None])
        with mock.patch.object(cs.time, "sleep"), contextlib.redirect_stdout(io.StringIO()):
            cs.check_reminders(99)
        cs.check_plugins.assert_called_once()

    def test_unconfigured_calendar_hooks_are_silent_and_cli_prints_setup(self):
        cs, cal = self.load_with_calendar(cal_conf=None)  # no calendar.json
        self.assertEqual(cal["remind_check"](cs.config(), {"id": "r1", "target": "secretary", "status": "pending", "due": "2026-12-14T10:00:00+08:00"}), "")
        self.assertEqual(cal["daily_context"](cs.config(), "first_sight"), "")
        self.assertEqual(cal["watchdog_tick"](cs.config()), [])
        code, _, err = self.run_cli(cs, "plugin", "calendar", "today")
        self.assertNotEqual(code, 0)
        self.assertIn("calendar.json", err)


class BackendsAndCliCommands(CalendarBase):
    def test_lark_backend_cli_today_ooo_freebusy_search_check(self):
        cs, cal = self.load_with_calendar({"provider": "lark", "timezone": "Asia/Shanghai"})
        cal["now_local"] = lambda c=None, now_t=None: dt.datetime(2026, 12, 9, 14, 0, tzinfo=TZ_SG)
        (self.home / "reminders.json").write_text(json.dumps({
            "next_id": 280,
            "items": [
                {"id": "r262", "due": "2026-12-14T10:00:00+08:00", "target": "secretary",
                 "text": "Duty review", "every": None, "status": "pending"},
                {"id": "r211", "due": "2026-12-14T03:00:00+08:00", "target": "tcedaily",
                 "text": "Worker job", "every": 86400, "status": "pending"},
            ],
        }))

        seen_argvs = []

        def fake_subproc(argv, **kw):
            seen_argvs.append(argv)
            sub = argv[2]
            if sub == "+agenda":
                out = json.dumps(fake_lark_agenda_payload())
            elif sub == "+freebusy":
                out = json.dumps(fake_lark_freebusy_payload())
            elif sub == "+search-event":
                out = json.dumps(fake_lark_search_payload())
            elif sub == "calendars":
                out = json.dumps(fake_lark_primary_payload())
            else:
                raise AssertionError(f"unexpected lark-cli call: {argv}")
            return mock.Mock(returncode=0, stdout=out, stderr="")

        with mock.patch.object(cal["subprocess"], "run", side_effect=fake_subproc):
            code, out, err = self.run_cli(cs, "plugin", "calendar", "today", "--json")
            self.assertEqual(code, 0, err)
            today_items = json.loads(out)
            self.assertEqual(len(today_items), 1)
            self.assertEqual(today_items[0]["summary"], "Orbit Sharing and self regression workshop")
            self.assertEqual(today_items[0]["rsvp"], "needs_action")

            code, out, err = self.run_cli(cs, "plugin", "calendar", "ooo", "--json")
            self.assertEqual(code, 0, err)
            ooo_items = json.loads(out)
            self.assertEqual([x["dates"] for x in ooo_items], [["2026-12-14"]])
            self.assertEqual(ooo_items[0]["next_workday"], "2026-12-15")

            code, out, err = self.run_cli(cs, "plugin", "calendar", "freebusy", "2026-12-09", "--json")
            self.assertEqual(code, 0, err)
            fb_res = json.loads(out)
            # Work hours 09:30-18:30 minus 10:30-12:00 and 16:00-17:00 => 3 slots: 09:30-10:30, 12:00-16:00, 17:00-18:30
            self.assertEqual([(s["start"][11:16], s["end"][11:16]) for s in fb_res["free_slots"]],
                             [("09:30", "10:30"), ("12:00", "16:00"), ("17:00", "18:30")])

            code, out, err = self.run_cli(cs, "plugin", "calendar", "search", "休假")
            self.assertEqual(code, 0, err)
            self.assertIn("0.5-Days Time off", out)

            # check --dry-run does not modify reminders.json
            code, out, err = self.run_cli(cs, "plugin", "calendar", "check", "--dry-run")
            self.assertEqual(code, 0, err)
            self.assertIn("Shaun", out)
            self.assertIn("r262", out)
            self.assertIn("2026-12-15 10:00", out)
            self.assertEqual(next(x for x in cs.read_reminders() if x["id"] == "r262")["due"], "2026-12-14T10:00:00+08:00")

            # check (live) defers r262 and leaves worker r211 intact
            code, out, err = self.run_cli(cs, "plugin", "calendar", "check")
            self.assertEqual(code, 0, err)
            by_id = {x["id"]: x for x in cs.read_reminders()}
            self.assertEqual(by_id["r262"]["due"], "2026-12-15T10:00:00+08:00")
            self.assertEqual(by_id["r211"]["due"], "2026-12-14T03:00:00+08:00")

        # Confirm every lark-cli call was strictly read-only with --as user
        for argv in seen_argvs:
            self.assertIn("--as", argv)
            self.assertEqual(argv[argv.index("--as") + 1], "user")
            self.assertNotIn("+create", argv)
            self.assertNotIn("+update", argv)

    def test_ics_backend_parsing_rrule_exdate_oof_and_declined(self):
        ics_file = self.home / "sample.ics"
        ics_file.write_text(
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:standup-1\r\n"
            "SUMMARY:Daily Stan\r\n"
            " dup\r\n"
            "DTSTART;TZID=Asia/Shanghai:20261209T100000\r\n"
            "DURATION:PT30M\r\n"
            "RRULE:FREQ=DAILY;COUNT=3\r\n"
            "EXDATE;TZID=Asia/Shanghai:20261210T100000\r\n"
            "END:VEVENT\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:leave-1\r\n"
            "SUMMARY:Annual Leave\r\n"
            "DTSTART;VALUE=DATE:20261214\r\n"
            "DTEND;VALUE=DATE:20261215\r\n"
            "X-MICROSOFT-CDO-BUSYSTATUS:OOF\r\n"
            "END:VEVENT\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:declined-1\r\n"
            "SUMMARY:Optional Sync\r\n"
            "DTSTART:20261209T080000Z\r\n"
            "DTEND:20261209T090000Z\r\n"
            "ATTENDEE;PARTSTAT=DECLINED:mailto:me@example.com\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        cs, cal = self.load_with_calendar({
            "provider": "ics",
            "timezone": "Asia/Shanghai",
            "ics": {"path": str(ics_file), "self_email": "me@example.com"},
        })
        code, out, err = self.run_cli(cs, "plugin", "calendar", "range", "2026-12-09", "2026-12-15", "--json")
        self.assertEqual(code, 0, err)
        items = json.loads(out)
        # Daily Standup unfolded + RRULE COUNT=3 minus 12-10 EXDATE => 2 instances (12-09, 12-11)
        standups = [x for x in items if x["summary"] == "Daily Standup"]
        self.assertEqual([x["start"][:10] for x in standups], ["2026-12-09", "2026-12-11"])
        # Leave recognized as OOO via X-MICROSOFT-CDO-BUSYSTATUS
        leaves = [x for x in items if x["kind"] == "ooo"]
        self.assertEqual(len(leaves), 1)
        self.assertTrue(leaves[0]["all_day"])
        self.assertEqual(leaves[0]["ooo_reason"], "native:x-microsoft-cdo-busystatus=OOF")
        # Declined attendee marked free
        declined = next(x for x in items if x["summary"] == "Optional Sync")
        self.assertEqual(declined["rsvp"], "decline")
        self.assertEqual(declined["kind"], "free")

    def test_command_backend_runs_external_script_safely(self):
        script = self.home / "fake_cal.py"
        script.write_text(
            "import json, sys\n"
            "print(json.dumps([\n"
            "  {'id': 'c1', 'title': 'Design Review', 'start': '2026-12-09T11:00:00+08:00', 'end': '2026-12-09T12:00:00+08:00'},\n"
            "  {'id': 'c2', 'title': 'PTO', 'start': '2026-12-14', 'end': '2026-12-15', 'all_day': True}\n"
            "]))\n"
        )
        cs, cal = self.load_with_calendar({
            "provider": "command",
            "timezone": "Asia/Shanghai",
            "command": {"events": [sys.executable, str(script), "{start}", "{end}"]},
        })
        code, out, err = self.run_cli(cs, "plugin", "calendar", "range", "2026-12-09", "2026-12-15", "--json")
        self.assertEqual(code, 0, err)
        items = json.loads(out)
        self.assertEqual([(x["summary"], x["kind"]) for x in items], [("Design Review", "busy"), ("PTO", "ooo")])

        # Fallback freebusy and search work without configuring separate commands
        code, out, err = self.run_cli(cs, "plugin", "calendar", "search", "Design", "--start", "2026-12-09", "--end", "2026-12-15", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual([x["summary"] for x in json.loads(out)], ["Design Review"])


class L3WriteGuard(CalendarBase):
    def test_l3_create_disabled_by_default_and_confirmation_guarded(self):
        cs, cal = self.load_with_calendar({"provider": "lark"})
        code, _, err = self.run_cli(
            cs, "plugin", "calendar", "create",
            "--title", "Sync", "--start", "2026-12-10T10:00:00+08:00", "--end", "2026-12-10T11:00:00+08:00",
        )
        self.assertNotEqual(code, 0)
        self.assertIn("默认关闭", err)

        # Even if write.enabled is explicitly turned on, missing --confirmed-by-user is refused with preview
        (self.home / "calendar.json").write_text(json.dumps({
            "provider": "lark",
            "write": {"enabled": True, "require_confirmation": True},
        }))
        code, _, err = self.run_cli(
            cs, "plugin", "calendar", "create",
            "--title", "Sync", "--start", "2026-12-10T10:00:00+08:00", "--end", "2026-12-10T11:00:00+08:00",
            "--attendee", "alice@example.com",
        )
        self.assertNotEqual(code, 0)
        self.assertIn("--confirmed-by-user", err)
        self.assertIn("alice@example.com", err)

        # Even with --confirmed-by-user, reserved interface does not perform writes yet
        code, _, err = self.run_cli(
            cs, "plugin", "calendar", "create",
            "--title", "Sync", "--start", "2026-12-10T10:00:00+08:00", "--end", "2026-12-10T11:00:00+08:00",
            "--confirmed-by-user",
        )
        self.assertNotEqual(code, 0)
        self.assertIn("预留", err)


if __name__ == "__main__":
    unittest.main()
