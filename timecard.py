#!/usr/bin/env python3
"""Timecard: a local time tracker with optional Google Calendar and Google Sheets sync.

Standard library only. Run `python3 timecard.py` and it opens in an app window.
Data:   ~/.local/share/timecard/timecard.db   (override with TIMECARD_DATA)
Config: ~/.config/timecard/                   (override with TIMECARD_CONFIG)
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import os
import queue
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
APP_ICON = STATIC_DIR / "icons" / "timecard.svg"
_xdg_data = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
_xdg_conf = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
DATA_DIR = Path(os.environ.get("TIMECARD_DATA", _xdg_data / "timecard"))
CONF_DIR = Path(os.environ.get("TIMECARD_CONFIG", _xdg_conf / "timecard"))
DEFAULT_PORT = 8765
DAY_MS = 86_400_000

COLORS = ["#3b6fe0", "#1f9d8a", "#d9822b", "#b14fc5", "#e0517a", "#6b8e23", "#4a9ed6", "#8a6d5a"]
DEFAULT_PROJECTS = [
    ("p-deep", "Deep work", COLORS[0], 15),
    ("p-meet", "Meetings", COLORS[2], 8),
    ("p-admin", "Admin & email", COLORS[1], 4),
]
DEFAULT_SETTINGS = {
    "calendarPush": False,       # add finished entries to Google Calendar
    "calendarId": "primary",     # calendar that receives entries
    "importCalendarId": "primary",
    "sheetSync": False,          # keep a Google Sheet in sync with all entries
    "sheetId": "",
    # automation
    "autoTrack": True,           # start a timer on wake / login, stop it on sleep
    "autoStart": "08:00",        # tracking window (local time)
    "autoEnd": "20:00",          # also the time the day is logged to the sheet
    "autoProjectId": "p-deep",
    "autoDesc": "Deep work",
    "autoWeekdaysOnly": False,
    "dailySheetLog": True,       # write the "Daily" tab once a day at autoEnd
    "breakReminder": True,       # persistent notification after continuous work
    "breakMinutes": "45",        # minutes of continuous work before the reminder (repeats every N)
}
AUTOSTART_FILE = _xdg_conf / "autostart" / "timecard.desktop"

SCHEMA = """
create table if not exists projects(
  id text primary key, name text not null, color text not null,
  target real not null default 0, position integer not null default 0);
create table if not exists entries(
  id text primary key, description text not null default '', project_id text not null default '',
  start_ms integer not null, end_ms integer not null,
  source text not null default 'timer', source_ref text,
  gcal_calendar text, gcal_event_id text,
  created_ms integer, updated_ms integer);
create index if not exists entries_start on entries(start_ms);
create index if not exists entries_source_ref on entries(source_ref);
create table if not exists kv(key text primary key, value text not null);
"""


def now_ms() -> int:
    return int(time.time() * 1000)


def new_id() -> str:
    return f"{now_ms():x}{secrets.token_hex(3)}"


# --------------------------------------------------------------------------- storage

class DB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.c = sqlite3.connect(str(path), check_same_thread=False)
        self.c.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock, self.c:
            self.c.executescript(SCHEMA)
            if self.get_kv("seeded") is None:
                for i, (pid, name, color, target) in enumerate(DEFAULT_PROJECTS):
                    self.c.execute("insert or ignore into projects values (?,?,?,?,?)", (pid, name, color, target, i))
                self.set_kv("seeded", True)

    def q(self, sql: str, args=()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.c.execute(sql, args).fetchall()]

    def one(self, sql: str, args=()) -> dict | None:
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def x(self, sql: str, args=()) -> None:
        with self.lock, self.c:
            self.c.execute(sql, args)

    def get_kv(self, key: str, default=None):
        with self.lock:
            r = self.c.execute("select value from kv where key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def set_kv(self, key: str, value) -> None:
        with self.lock, self.c:
            self.c.execute("insert into kv(key,value) values(?,?) on conflict(key) do update set value=excluded.value",
                           (key, json.dumps(value)))

    # helpers
    def settings(self) -> dict:
        return {**DEFAULT_SETTINGS, **(self.get_kv("settings", {}) or {})}

    def projects(self) -> list[dict]:
        return self.q("select id, name, color, target from projects order by position, name")

    def project_name(self, pid: str) -> str:
        r = self.one("select name from projects where id=?", (pid,))
        return r["name"] if r else ""


def entry_json(r: dict) -> dict:
    return {
        "id": r["id"], "desc": r["description"], "projectId": r["project_id"],
        "start": r["start_ms"], "end": r["end_ms"], "source": r["source"],
        "onCalendar": bool(r["gcal_event_id"]),
    }


def check_entry(body: dict) -> tuple[str, str, int, int]:
    desc = str(body.get("desc", "")).strip()[:500]
    pid = str(body.get("projectId", "") or "")
    try:
        start, end = int(body["start"]), int(body["end"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("start and end are required (milliseconds since epoch)")
    if end <= start:
        raise ValueError("The end time must be after the start time.")
    if end - start > DAY_MS:
        raise ValueError("An entry can't be longer than 24 hours.")
    return desc, pid, start, end


# --------------------------------------------------------------------------- Google

class GoogleError(Exception):
    pass


AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
CAL = "https://www.googleapis.com/calendar/v3"
SHEETS = "https://sheets.googleapis.com/v4/spreadsheets"
SCOPES = [
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
    "https://www.googleapis.com/auth/spreadsheets",
]
SHEET_TAB = "Timecard"


def _write_private(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _http(method: str, url: str, *, data: bytes | None = None, headers: dict | None = None, timeout=30):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {"error": raw.decode("utf-8", "replace")[:300]}
        return e.code, payload
    except urllib.error.URLError as e:
        raise GoogleError(f"Can't reach Google ({e.reason}). Check your internet connection.")


def _err_text(payload) -> str:
    err = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(err, dict):
        return err.get("message") or json.dumps(err)[:300]
    desc = payload.get("error_description") if isinstance(payload, dict) else None
    return desc or str(err or payload)[:300]


class Google:
    def __init__(self, conf_dir: Path):
        self.client_path = conf_dir / "client_secret.json"
        self.token_path = conf_dir / "token.json"
        self.pending: dict[str, tuple[str, str]] = {}
        self.lock = threading.Lock()

    # -- client config
    def client(self) -> tuple[str, str] | None:
        try:
            d = json.loads(self.client_path.read_text())
        except (OSError, ValueError):
            return None
        d = d.get("installed") or d.get("web") or d
        if not d.get("client_id"):
            return None
        return d["client_id"], d.get("client_secret", "")

    def save_client(self, text: str) -> None:
        try:
            d = json.loads(text)
        except ValueError:
            raise ValueError("That isn't valid JSON. Paste the whole file you downloaded from Google Cloud.")
        inner = d.get("installed") or d.get("web") or d
        if not inner.get("client_id"):
            raise ValueError("No client_id found. Download the OAuth client JSON (type: Desktop app) and paste it here.")
        if "web" in d:
            raise ValueError("This is a Web application client. Create a Desktop app client instead.")
        _write_private(self.client_path, d)

    # -- tokens
    def token(self) -> dict | None:
        try:
            return json.loads(self.token_path.read_text())
        except (OSError, ValueError):
            return None

    def connected(self) -> bool:
        t = self.token()
        return bool(t and t.get("refresh_token"))

    def auth_url(self, redirect_uri: str) -> str:
        c = self.client()
        if not c:
            raise GoogleError("Add your Google OAuth client first.")
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(16)
        self.pending[state] = (verifier, redirect_uri)
        return AUTH_URL + "?" + urllib.parse.urlencode({
            "client_id": c[0], "redirect_uri": redirect_uri, "response_type": "code",
            "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent",
            "code_challenge": challenge, "code_challenge_method": "S256", "state": state,
        })

    def finish(self, state: str, code: str) -> None:
        if state not in self.pending:
            raise GoogleError("This sign-in link expired. Start the connection again.")
        verifier, redirect_uri = self.pending.pop(state)
        cid, secret = self.client() or ("", "")
        status, tok = _http("POST", TOKEN_URL, data=urllib.parse.urlencode({
            "code": code, "client_id": cid, "client_secret": secret, "redirect_uri": redirect_uri,
            "grant_type": "authorization_code", "code_verifier": verifier,
        }).encode(), headers={"Content-Type": "application/x-www-form-urlencoded"})
        if status != 200:
            raise GoogleError("Google refused the sign-in: " + _err_text(tok))
        tok["expires_at"] = time.time() + int(tok.get("expires_in", 3600)) - 60
        _write_private(self.token_path, tok)
        try:
            cals = self.calendars()
            primary = next((c for c in cals if c.get("primary")), None)
            if primary:
                t = self.token() or {}
                t["account"] = primary["id"]
                _write_private(self.token_path, t)
        except GoogleError:
            pass

    def access_token(self) -> str:
        with self.lock:
            t = self.token()
            if not t or not t.get("refresh_token"):
                raise GoogleError("Google isn't connected.")
            if t.get("expires_at", 0) > time.time() and t.get("access_token"):
                return t["access_token"]
            cid, secret = self.client() or ("", "")
            status, r = _http("POST", TOKEN_URL, data=urllib.parse.urlencode({
                "refresh_token": t["refresh_token"], "client_id": cid, "client_secret": secret,
                "grant_type": "refresh_token",
            }).encode(), headers={"Content-Type": "application/x-www-form-urlencoded"})
            if status != 200:
                if r.get("error") == "invalid_grant":
                    self.token_path.unlink(missing_ok=True)
                    raise GoogleError("Google access expired or was revoked. Connect your account again.")
                raise GoogleError("Couldn't refresh Google access: " + _err_text(r))
            t["access_token"] = r["access_token"]
            t["expires_at"] = time.time() + int(r.get("expires_in", 3600)) - 60
            _write_private(self.token_path, t)
            return t["access_token"]

    def disconnect(self) -> None:
        t = self.token()
        if t:
            tok = t.get("refresh_token") or t.get("access_token")
            try:
                _http("POST", REVOKE_URL + "?" + urllib.parse.urlencode({"token": tok}), data=b"",
                      headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=10)
            except GoogleError:
                pass
        self.token_path.unlink(missing_ok=True)

    def api(self, method: str, url: str, body=None, params: dict | None = None, ok=(200,)):
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"Authorization": "Bearer " + self.access_token()}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        status, payload = _http(method, url, data=data, headers=headers)
        if status in ok or (200 <= status < 300 and 200 in ok):
            return status, payload
        if status in (401, 403) and "insufficient" in _err_text(payload).lower():
            raise GoogleError("Timecard is missing a Google permission. Disconnect and connect again.")
        raise GoogleError(f"Google returned {status}: {_err_text(payload)}")

    # -- Calendar
    def calendars(self) -> list[dict]:
        _, d = self.api("GET", CAL + "/users/me/calendarList", params={"minAccessRole": "reader", "maxResults": 250})
        return [{"id": c["id"], "name": c.get("summaryOverride") or c.get("summary", c["id"]),
                 "primary": bool(c.get("primary")), "writable": c.get("accessRole") in ("owner", "writer")}
                for c in d.get("items", [])]

    @staticmethod
    def _cal_url(cal_id: str, event_id: str | None = None) -> str:
        u = CAL + "/calendars/" + urllib.parse.quote(cal_id, safe="") + "/events"
        return u + ("/" + urllib.parse.quote(event_id, safe="") if event_id else "")

    def upsert_event(self, cal_id: str, event_id: str | None, entry: dict, project: str) -> str:
        iso = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()
        body = {
            "summary": entry["description"] or project or "Time entry",
            "description": (f"Project: {project}\n" if project else "") + "Tracked with Timecard",
            "start": {"dateTime": iso(entry["start_ms"])},
            "end": {"dateTime": iso(entry["end_ms"])},
            "transparency": "transparent",
            "extendedProperties": {"private": {"timecard": "1", "entryId": entry["id"]}},
        }
        if event_id:
            status, d = self.api("PUT", self._cal_url(cal_id, event_id), body, ok=(200, 404, 410))
            if status == 200:
                return d["id"]
        _, d = self.api("POST", self._cal_url(cal_id), body)
        return d["id"]

    def delete_event(self, cal_id: str, event_id: str) -> None:
        self.api("DELETE", self._cal_url(cal_id, event_id), ok=(200, 204, 404, 410))

    def events(self, cal_id: str, start_ms: int, end_ms: int) -> list[dict]:
        iso = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()
        out, token = [], None
        while True:
            params = {"timeMin": iso(start_ms), "timeMax": iso(end_ms), "singleEvents": "true",
                      "orderBy": "startTime", "maxResults": 250}
            if token:
                params["pageToken"] = token
            _, d = self.api("GET", self._cal_url(cal_id), params=params)
            for ev in d.get("items", []):
                if ev.get("status") == "cancelled" or "dateTime" not in ev.get("start", {}):
                    continue  # all-day or cancelled
                if ev.get("extendedProperties", {}).get("private", {}).get("timecard") == "1":
                    continue  # one of ours
                me = next((a for a in ev.get("attendees", []) if a.get("self")), None)
                if me and me.get("responseStatus") == "declined":
                    continue
                s = int(datetime.fromisoformat(ev["start"]["dateTime"].replace("Z", "+00:00")).timestamp() * 1000)
                e = int(datetime.fromisoformat(ev["end"]["dateTime"].replace("Z", "+00:00")).timestamp() * 1000)
                if e <= s:
                    continue
                out.append({"id": ev["id"], "summary": ev.get("summary", "(No title)"), "start": s, "end": e})
            token = d.get("nextPageToken")
            if not token:
                return out

    # -- Sheets
    def create_sheet(self) -> str:
        _, d = self.api("POST", SHEETS, {
            "properties": {"title": "Timecard log"},
            "sheets": [{"properties": {"title": SHEET_TAB, "gridProperties": {"frozenRowCount": 1}}}],
        })
        return d["spreadsheetId"]

    def write_sheet(self, sheet_id: str, rows: list[list], tab: str = SHEET_TAB) -> None:
        """Replace the contents of one tab (created if missing) with rows."""
        base = SHEETS + "/" + urllib.parse.quote(sheet_id, safe="")
        _, meta = self.api("GET", base, params={"fields": "sheets.properties.title"})
        titles = [s["properties"]["title"] for s in meta.get("sheets", [])]
        if tab not in titles:
            self.api("POST", base + ":batchUpdate", {"requests": [{"addSheet": {"properties": {
                "title": tab, "gridProperties": {"frozenRowCount": 1}}}}]})
        rng = urllib.parse.quote(f"'{tab}'!A:ZZ", safe="")
        self.api("POST", f"{base}/values/{rng}:clear", {})
        rng = urllib.parse.quote(f"'{tab}'!A1", safe="")
        self.api("PUT", f"{base}/values/{rng}", {"values": rows}, params={"valueInputOption": "USER_ENTERED"})


def parse_sheet_id(s: str) -> str:
    s = (s or "").strip()
    m = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]+)", s)
    if m:
        return m.group(1)
    if s and not re.fullmatch(r"[A-Za-z0-9_-]{20,}", s):
        raise ValueError("That doesn't look like a Google Sheet link or ID.")
    return s


def _cell_text(s: str) -> str:
    # Stop descriptions from being read as formulas in the sheet.
    return "'" + s if s[:1] in ("=", "+", "-", "@") else s


# --------------------------------------------------------------------------- background sync

class Sync:
    def __init__(self, db: DB, g: Google):
        self.db, self.g = db, g
        self.jobs: queue.Queue = queue.Queue()
        self.sheet_due: float | None = None
        self.last_error: dict | None = None
        self.last_ok: dict = {}
        threading.Thread(target=self._run, daemon=True, name="sync").start()

    def entry_changed(self, entry_id: str) -> None:
        r = self.db.one("select source, gcal_event_id from entries where id=?", (entry_id,))
        if r and r["source"] != "gcal" and (self.db.settings()["calendarPush"] or r["gcal_event_id"]) and self.g.connected():
            self.jobs.put(("cal", entry_id))
        self.sheet_soon()

    def entry_deleted(self, row: dict) -> None:
        if row.get("gcal_event_id") and row.get("gcal_calendar") and self.g.connected():
            self.jobs.put(("caldel", row["gcal_calendar"], row["gcal_event_id"]))
        self.sheet_soon()

    def sheet_soon(self, delay: float = 3.0) -> None:
        s = self.db.settings()
        if s["sheetSync"] and s["sheetId"] and self.g.connected():
            self.sheet_due = time.time() + delay

    def pending(self) -> int:
        return self.jobs.qsize() + (1 if self.sheet_due else 0)

    def _fail(self, what: str, e: Exception) -> None:
        self.last_error = {"what": what, "message": str(e), "at": now_ms()}

    def _run(self) -> None:
        while True:
            try:
                job = self.jobs.get(timeout=1)
            except queue.Empty:
                job = None
            try:
                if job and job[0] == "cal":
                    self._push(job[1])
                elif job and job[0] == "caldel":
                    self.g.delete_event(job[1], job[2])
                    self.last_ok["calendar"] = now_ms()
                if self.sheet_due and time.time() >= self.sheet_due:
                    self.sheet_due = None
                    self.write_sheet_now()
            except GoogleError as e:
                self._fail("Calendar" if job else "Sheet", e)
            except Exception as e:  # keep the worker alive
                traceback.print_exc()
                self._fail("Sync", e)

    def _push(self, entry_id: str) -> None:
        r = self.db.one("select * from entries where id=?", (entry_id,))
        if not r or r["source"] == "gcal":
            return
        cal = r["gcal_calendar"] or self.db.settings()["calendarId"] or "primary"
        eid = self.g.upsert_event(cal, r["gcal_event_id"], r, self.db.project_name(r["project_id"]))
        self.db.x("update entries set gcal_calendar=?, gcal_event_id=? where id=?", (cal, eid, entry_id))
        self.last_ok["calendar"] = now_ms()
        if self.last_error and self.last_error["what"] == "Calendar":
            self.last_error = None

    def write_daily_now(self, through: str) -> None:
        """Write the "Daily" tab: one row per day up to and including `through` (YYYY-MM-DD)."""
        s = self.db.settings()
        if not s["sheetId"]:
            raise GoogleError("Choose a Google Sheet first.")
        projects = self.db.projects()
        days: dict[str, dict] = {}
        for r in self.db.q("select * from entries order by start_ms"):
            st = datetime.fromtimestamp(r["start_ms"] / 1000)
            key = st.strftime("%Y-%m-%d")
            if key > through:
                continue
            d = days.setdefault(key, {"by": {}, "n": 0, "first": r["start_ms"], "last": r["end_ms"], "dt": st})
            ms = r["end_ms"] - r["start_ms"]
            d["by"][r["project_id"]] = d["by"].get(r["project_id"], 0) + ms
            d["n"] += 1
            d["last"] = max(d["last"], r["end_ms"])
        known = {p["id"] for p in projects}
        h = lambda ms: round(ms / 3_600_000, 2)
        rows = [["Date", "Day", "Total hours"] + [_cell_text(p["name"]) + " (h)" for p in projects]
                + ["No project (h)", "Entries", "First start", "Last end"]]
        for key in sorted(days):
            d = days[key]
            other = sum(ms for pid, ms in d["by"].items() if pid not in known)
            rows.append([key, d["dt"].strftime("%a"), h(sum(d["by"].values()))]
                        + [h(d["by"].get(p["id"], 0)) for p in projects]
                        + [h(other), d["n"], datetime.fromtimestamp(d["first"] / 1000).strftime("%H:%M"),
                           datetime.fromtimestamp(d["last"] / 1000).strftime("%H:%M")])
        self.g.write_sheet(s["sheetId"], rows, tab="Daily")
        self.last_ok["sheet"] = now_ms()

    def write_sheet_now(self) -> None:
        s = self.db.settings()
        if not s["sheetId"]:
            raise GoogleError("Choose a Google Sheet first.")
        names = {p["id"]: p["name"] for p in self.db.projects()}
        rows = [["Date", "Start", "End", "Hours", "Project", "Description", "Source", "Entry ID"]]
        for r in self.db.q("select * from entries order by start_ms"):
            st, en = datetime.fromtimestamp(r["start_ms"] / 1000), datetime.fromtimestamp(r["end_ms"] / 1000)
            rows.append([st.strftime("%Y-%m-%d"), st.strftime("%H:%M"), en.strftime("%H:%M"),
                         round((r["end_ms"] - r["start_ms"]) / 3_600_000, 2),
                         _cell_text(names.get(r["project_id"], "")), _cell_text(r["description"]),
                         {"gcal": "Calendar", "manual": "Manual", "auto": "Auto"}.get(r["source"], "Timer"),
                         r["id"]])
        self.g.write_sheet(s["sheetId"], rows)
        self.last_ok["sheet"] = now_ms()
        if self.last_error and self.last_error["what"] == "Sheet":
            self.last_error = None


# --------------------------------------------------------------------------- automation

def boot_time_ms() -> int:
    try:
        for line in open("/proc/stat"):
            if line.startswith("btime "):
                return int(line.split()[1]) * 1000
    except OSError:
        pass
    return 0


def notify(title: str, body: str, persistent: bool = False) -> None:
    """Desktop notification. persistent=True uses critical urgency, which GNOME/KDE keep on
    screen until dismissed."""
    exe = shutil.which("notify-send")
    if exe:
        extra = ["-u", "critical", "-t", "0"] if persistent else []
        try:
            subprocess.Popen([exe, "-a", "Timecard", "-i", str(APP_ICON), *extra, title, body],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass


def set_autostart(enabled: bool) -> None:
    if enabled:
        AUTOSTART_FILE.parent.mkdir(parents=True, exist_ok=True)
        AUTOSTART_FILE.write_text(
            "[Desktop Entry]\nType=Application\nName=Timecard\nComment=Time tracker (background)\n"
            f"Exec={sys.executable} {Path(__file__).resolve()} --open none\nIcon={APP_ICON}\n"
            "Terminal=false\nX-GNOME-Autostart-enabled=true\nNoDisplay=false\n")
    else:
        AUTOSTART_FILE.unlink(missing_ok=True)


class AutoTracker:
    """Starts the auto timer on wake/startup inside the daily window, stops timers on sleep and at
    the window's end, and writes the day to the Google Sheet at the end time (or on the next run)."""
    TICK = 5            # seconds between checks
    SLEEP_GAP = 30      # wall-clock jump (s) beyond monotonic time that counts as a suspend
    STALE = 120_000     # ms without a heartbeat before a restart counts as "was not running"
    BREAK_GAP = 300_000  # ms without a timer that counts as a break (resets the work streak)

    def __init__(self, app: "App"):
        self.app = app
        self.events: list[dict] = []
        self.daily_retry_at = 0.0
        self.break_alert = (0, 0)  # (streak start ms, reminders sent for that streak)
        threading.Thread(target=self._run, daemon=True, name="auto").start()

    # -- time window helpers (local time)
    def _settings(self) -> dict:
        return self.app.db.settings()

    def window(self, t_ms: int) -> tuple[int, int]:
        s = self._settings()
        day = datetime.fromtimestamp(t_ms / 1000).replace(hour=0, minute=0, second=0, microsecond=0)
        mk = lambda hhmm: int(day.replace(hour=int(hhmm[:2]), minute=int(hhmm[3:5])).timestamp() * 1000)
        return mk(s["autoStart"]), mk(s["autoEnd"])

    def in_window(self, t_ms: int) -> bool:
        s = self._settings()
        if s["autoWeekdaysOnly"] and datetime.fromtimestamp(t_ms / 1000).weekday() >= 5:
            return False
        a, b = self.window(t_ms)
        return a <= t_ms < b

    def closed_through(self, t_ms: int) -> str:
        """The last date whose log is due: today once past the end time, otherwise yesterday."""
        _, end = self.window(t_ms)
        day = datetime.fromtimestamp(t_ms / 1000)
        if t_ms < end:
            day = datetime.fromtimestamp((t_ms - DAY_MS) / 1000)
        return day.strftime("%Y-%m-%d")

    def _log(self, kind: str, text: str) -> None:
        self.events.append({"at": now_ms(), "kind": kind, "text": text})
        del self.events[:-20]
        print(datetime.now().strftime("%H:%M:%S"), text, flush=True)

    def status(self) -> dict:
        return {"events": self.events[-5:][::-1], "lastDailyLog": self.app.db.get_kv("lastDailyLog", ""),
                "autostart": AUTOSTART_FILE.exists(), "notifications": bool(shutil.which("notify-send"))}

    # -- actions
    def _hm(self, ms: int) -> str:
        return datetime.fromtimestamp(ms / 1000).strftime("%H:%M")

    def _stop(self, at: int, why: str) -> None:
        r = self.app.db.get_kv("running")
        if not r:
            return
        e = self.app.stop_timer(end=max(r["start"], at))
        label = r.get("desc") or self.app.db.project_name(r.get("projectId", "")) or "Timer"
        dur = f" ({(e['end'] - e['start']) // 60000} min)" if e else ""
        self._log("stop", f"Stopped {label} at {self._hm(at)}{dur}: {why}")
        notify("Timecard: timer stopped", f"{label} stopped at {self._hm(at)}{dur}. {why.capitalize()}.")

    def _start(self, why: str) -> None:
        s = self._settings()
        if self.app.db.get_kv("running"):
            return
        pid = s["autoProjectId"] if self.app.db.project_name(s["autoProjectId"]) else ""
        self.app.start_timer(s["autoDesc"], pid, auto=True)
        label = s["autoDesc"] or self.app.db.project_name(pid) or "Timer"
        self._log("start", f"Started {label} at {self._hm(now_ms())}: {why}")
        notify("Timecard: tracking started", f"{label} started automatically ({why}).")

    def _startup(self) -> None:
        db = self.app.db
        s, r, hb, now = self._settings(), db.get_kv("running"), db.get_kv("heartbeat"), now_ms()
        if s["autoTrack"] and r and hb and now - hb > self.STALE:
            if boot_time_ms() > hb:
                self._stop(hb, "the computer was shut down")
            elif r.get("auto"):
                self._stop(hb, "Timecard wasn't running")
        db.set_kv("heartbeat", now)
        if s["autoTrack"] and self.in_window(now):
            self._start("Timecard started")

    def on_wake(self, slept_at: int, now: int) -> None:
        if not self._settings()["autoTrack"]:
            return
        self._stop(slept_at, "the computer went to sleep")
        if self.in_window(now):
            self._start("the computer woke up")

    def check_window_end(self, now: int) -> None:
        r = self.app.db.get_kv("running")
        if r and r.get("auto"):
            _, end = self.window(r["start"])
            if now >= end:
                self._stop(end, "end of the tracking day")

    def check_daily(self) -> None:
        s, g, db = self._settings(), self.app.g, self.app.db
        if not (s["dailySheetLog"] and s["sheetId"] and g.connected()) or time.time() < self.daily_retry_at:
            return
        through = self.closed_through(now_ms())
        if db.get_kv("lastDailyLog", "") >= through:
            return
        try:
            self.app.sync.write_daily_now(through)
            self.app.sync.write_sheet_now()
            db.set_kv("lastDailyLog", through)
            self._log("sheet", f"Logged days through {through} to Google Sheet")
            notify("Timecard: day logged", f"Your time through {through} is in the Google Sheet.")
        except GoogleError as e:
            self.app.sync._fail("Daily log", e)
            self.daily_retry_at = time.time() + 600

    def streak_start(self) -> int | None:
        """Start of the current continuous work stretch: the running timer, extended back through
        entries that ended less than BREAK_GAP before the next one began (task switches)."""
        r = self.app.db.get_kv("running")
        if not r:
            return None
        start = r["start"]
        for e in self.app.db.q("select start_ms, end_ms from entries where end_ms<=? and end_ms>=?"
                               " order by end_ms desc limit 100", (start, start - DAY_MS)):
            if start - e["end_ms"] >= self.BREAK_GAP:
                break
            start = min(start, e["start_ms"])
        return start

    def check_break(self, now: int) -> None:
        s = self._settings()
        if not s["breakReminder"]:
            return
        start = self.streak_start()
        if start is None:
            return
        try:
            every = max(1, int(s["breakMinutes"])) * 60_000
        except ValueError:
            every = 45 * 60_000
        due = (now - start) // every
        sent_start, sent = self.break_alert
        if sent_start != start:
            # New streak. On a fresh run don't fire for reminders already past, only the latest one.
            sent = 0
        if due > sent:
            self.break_alert = (start, due)
            mins = (now - start) // 60_000
            h, m = divmod(mins, 60)
            took = f"{h} h {m} min" if h else f"{m} min"
            self._log("break", f"Break reminder: working for {took} without a break")
            notify("Timecard: time for a break",
                   f"You've been working for {took} without a break. Step away for a few minutes.",
                   persistent=True)
        else:
            self.break_alert = (start, sent)

    def _run(self) -> None:
        time.sleep(1)  # let the server come up first
        try:
            self._startup()
        except Exception:
            traceback.print_exc()
        last_wall, last_mono, last_beat = time.time(), time.monotonic(), time.time()
        while True:
            time.sleep(self.TICK)
            wall, mono = time.time(), time.monotonic()
            try:
                if (wall - last_wall) - (mono - last_mono) > self.SLEEP_GAP:
                    self.on_wake(int(last_wall * 1000), int(wall * 1000))
                self.check_window_end(int(wall * 1000))
                self.check_break(int(wall * 1000))
                if wall - last_beat >= 30:
                    self.app.db.set_kv("heartbeat", int(wall * 1000))
                    last_beat = wall
                self.check_daily()
            except Exception:
                traceback.print_exc()
            last_wall, last_mono = wall, mono


# --------------------------------------------------------------------------- HTTP app

class App:
    def __init__(self, port: int):
        self.port = port
        self.db = DB(DATA_DIR / "timecard.db")
        self.g = Google(CONF_DIR)
        self.sync = Sync(self.db, self.g)
        self.timer_lock = threading.RLock()
        self.auto = AutoTracker(self)
        self.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.server: ThreadingHTTPServer | None = None
        self.tray = None

    def quit(self) -> None:
        """Stop the web server and, if present, the tray loop (safe to call from any thread)."""
        def _stop():
            if self.server:
                self.server.shutdown()
            if self.tray:
                self.tray.stop()
        threading.Thread(target=_stop, daemon=True).start()

    @property
    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    # -- state
    def state(self) -> dict:
        return {"projects": self.db.projects(), "running": self.db.get_kv("running"),
                "google": self.google_status(), "auto": self.auto.status()}

    def google_status(self) -> dict:
        t = self.g.token() or {}
        return {
            "hasClient": self.g.client() is not None,
            "connected": self.g.connected(),
            "account": t.get("account", ""),
            "settings": self.db.settings(),
            "lastError": self.sync.last_error,
            "lastOk": self.sync.last_ok,
            "pending": self.sync.pending(),
            "redirectUri": self.redirect_uri,
            "clientPath": str(self.g.client_path),
        }

    def add_entry(self, desc, pid, start, end, source, source_ref=None) -> dict:
        eid = new_id()
        self.db.x("insert into entries(id, description, project_id, start_ms, end_ms, source, source_ref, created_ms, updated_ms)"
                  " values (?,?,?,?,?,?,?,?,?)", (eid, desc, pid, start, end, source, source_ref, now_ms(), now_ms()))
        self.sync.entry_changed(eid)
        return entry_json(self.db.one("select * from entries where id=?", (eid,)))

    def stop_timer(self, end: int | None = None) -> dict | None:
        with self.timer_lock:
            r = self.db.get_kv("running")
            if not r:
                return None
            self.db.set_kv("running", None)
            end = min(end or now_ms(), now_ms())
            if end - r["start"] < 1000:
                return None
            start = max(r["start"], end - DAY_MS)
            return self.add_entry(str(r.get("desc", ""))[:500], r.get("projectId", "") or "", start, end,
                                  "auto" if r.get("auto") else "timer")

    def start_timer(self, desc: str, project_id: str, auto: bool = False) -> dict:
        with self.timer_lock:
            stopped = self.stop_timer()
            run = {"desc": desc[:500], "projectId": project_id, "start": now_ms()}
            if auto:
                run["auto"] = True
            self.db.set_kv("running", run)
            return {"running": run, "stopped": stopped}

    # -- routes
    def handle(self, h: "Handler", method: str, path: str, qs: dict, body):
        db, g, sync = self.db, self.g, self.sync

        if method == "GET" and path == "/api/ping":
            return {"app": "timecard"}
        if method == "GET" and path == "/api/state":
            return self.state()

        if method == "GET" and path == "/api/entries":
            a, b = int(qs.get("from", 0)), int(qs.get("to", now_ms() + DAY_MS))
            return {"entries": [entry_json(r) for r in db.q(
                "select * from entries where start_ms>=? and start_ms<? order by start_ms desc", (a, b))]}

        if method == "POST" and path == "/api/entries":
            desc, pid, start, end = check_entry(body)
            if end > now_ms() + 60_000:
                raise ValueError("The end time is in the future. Use the timer for ongoing work.")
            return self.add_entry(desc, pid, start, end, str(body.get("source") or "manual")[:20])

        m = re.fullmatch(r"/api/entries/([\w.-]+)", path)
        if m and method == "PUT":
            desc, pid, start, end = check_entry(body)
            if not db.one("select id from entries where id=?", (m[1],)):
                raise LookupError
            db.x("update entries set description=?, project_id=?, start_ms=?, end_ms=?, updated_ms=? where id=?",
                 (desc, pid, start, end, now_ms(), m[1]))
            sync.entry_changed(m[1])
            return entry_json(db.one("select * from entries where id=?", (m[1],)))
        if m and method == "DELETE":
            row = db.one("select * from entries where id=?", (m[1],))
            if not row:
                raise LookupError
            db.x("delete from entries where id=?", (m[1],))
            sync.entry_deleted(row)
            return {"deleted": entry_json(row)}

        if method == "POST" and path == "/api/timer/start":
            return self.start_timer(str(body.get("desc", "")), str(body.get("projectId", "") or ""))
        if method == "PATCH" and path == "/api/timer":
            r = db.get_kv("running")
            if r:
                if "desc" in body:
                    r["desc"] = str(body["desc"])[:500]
                if "projectId" in body:
                    r["projectId"] = str(body["projectId"] or "")
                db.set_kv("running", r)
            return {"running": r}
        if method == "POST" and path == "/api/timer/stop":
            if body.get("desc") is not None:
                r = db.get_kv("running")
                if r:
                    r["desc"] = str(body["desc"])[:500]
                    db.set_kv("running", r)
            return {"stopped": self.stop_timer()}

        if method == "PUT" and path == "/api/projects":
            items = body.get("projects")
            if not isinstance(items, list):
                raise ValueError("projects must be a list")
            with db.lock, db.c:
                db.c.execute("delete from projects")
                for i, p in enumerate(items):
                    pid = str(p.get("id") or "p-" + new_id())
                    color = p.get("color") if re.fullmatch(r"#[0-9a-fA-F]{6}", str(p.get("color", ""))) else COLORS[i % len(COLORS)]
                    db.c.execute("insert into projects values (?,?,?,?,?)",
                                 (pid, str(p.get("name") or "Untitled")[:80], color, max(0.0, float(p.get("target") or 0)), i))
            sync.sheet_soon()
            return {"projects": db.projects()}

        if method == "POST" and path == "/api/settings":
            s = db.settings()
            for k in DEFAULT_SETTINGS:
                if k in body:
                    s[k] = bool(body[k]) if isinstance(DEFAULT_SETTINGS[k], bool) else str(body[k])
            if "sheetId" in body:
                s["sheetId"] = parse_sheet_id(s["sheetId"])
            for k in ("autoStart", "autoEnd"):
                if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", s[k]):
                    raise ValueError("Times must look like 08:00.")
            if not re.fullmatch(r"\d{1,3}", s["breakMinutes"]) or not 5 <= int(s["breakMinutes"]) <= 480:
                raise ValueError("The break reminder must be between 5 and 480 minutes.")
            if s["autoStart"] >= s["autoEnd"]:
                raise ValueError("The end time must be later than the start time.")
            db.set_kv("settings", s)
            if body.get("sheetSync") or "sheetId" in body:
                sync.sheet_soon(0.5)
            return self.google_status()

        if method == "GET" and path == "/api/export.csv":
            a, b = int(qs.get("from", 0)), int(qs.get("to", now_ms() + DAY_MS))
            names = {p["id"]: p["name"] for p in db.projects()}
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["Date", "Start", "End", "Hours", "Project", "Description"])
            for r in db.q("select * from entries where start_ms>=? and start_ms<? order by start_ms", (a, b)):
                st, en = datetime.fromtimestamp(r["start_ms"] / 1000), datetime.fromtimestamp(r["end_ms"] / 1000)
                w.writerow([st.strftime("%Y-%m-%d"), st.strftime("%H:%M"), en.strftime("%H:%M"),
                            f"{(r['end_ms'] - r['start_ms']) / 3_600_000:.2f}", names.get(r["project_id"], ""), r["description"]])
            name = "timecard-" + datetime.fromtimestamp(a / 1000).strftime("%Y-%m-%d") + ".csv"
            return h.send_bytes(buf.getvalue().encode(), "text/csv; charset=utf-8",
                                {"Content-Disposition": f'attachment; filename="{name}"'})

        # -- Google
        if method == "GET" and path == "/api/google/status":
            return self.google_status()
        if method == "POST" and path == "/api/google/client":
            g.save_client(str(body.get("json", "")))
            return self.google_status()
        if method == "GET" and path == "/oauth/start":
            return h.redirect(g.auth_url(self.redirect_uri))
        if method == "POST" and path == "/api/google/disconnect":
            g.disconnect()
            return self.google_status()
        if method == "GET" and path == "/api/google/calendars":
            return {"calendars": g.calendars()}
        if method == "GET" and path == "/api/google/events":
            cal = qs.get("calendar") or db.settings()["importCalendarId"] or "primary"
            a, b = int(qs["from"]), int(qs["to"])
            evs = g.events(cal, a, b)
            have = {r["source_ref"] for r in db.q("select source_ref from entries where source='gcal' and source_ref like ?",
                                                    (cal + "|%",))}
            for ev in evs:
                ev["imported"] = f"{cal}|{ev['id']}" in have
            return {"calendar": cal, "events": evs}
        if method == "POST" and path == "/api/google/import":
            cal = str(body.get("calendar") or "primary")
            pid = str(body.get("projectId") or "")
            added = 0
            for ev in body.get("events", []):
                ref = f"{cal}|{ev['id']}"
                if db.one("select id from entries where source_ref=?", (ref,)):
                    continue
                desc, _, start, end = check_entry({"desc": ev.get("summary", ""), "start": ev["start"], "end": ev["end"]})
                self.add_entry(desc, pid, start, end, "gcal", ref)
                added += 1
            return {"added": added}
        if method == "POST" and path == "/api/google/push":
            since = now_ms() - int(body.get("days", 30)) * DAY_MS
            rows = db.q("select id from entries where source!='gcal' and (gcal_event_id is null or gcal_event_id='') and start_ms>=?", (since,))
            for r in rows:
                sync.jobs.put(("cal", r["id"]))
            return {"queued": len(rows)}
        if method == "POST" and path == "/api/google/sheet/create":
            sid = g.create_sheet()
            s = db.settings()
            s.update(sheetId=sid, sheetSync=True)
            db.set_kv("settings", s)
            sync.write_sheet_now()
            return self.google_status()
        if method == "POST" and path == "/api/google/sheet/sync":
            sync.write_sheet_now()
            return self.google_status()

        if method == "GET" and path == "/api/auto":
            return self.auto.status()
        if method == "POST" and path == "/api/autostart":
            set_autostart(bool(body.get("enabled")))
            return self.auto.status()
        if method == "POST" and path == "/api/daily/run":
            through = self.auto.closed_through(now_ms())
            sync.write_daily_now(through)
            sync.write_sheet_now()
            db.set_kv("lastDailyLog", through)
            return self.auto.status()

        if method == "POST" and path == "/api/quit":
            threading.Thread(target=lambda: (time.sleep(0.3), self.quit()), daemon=True).start()
            return {"bye": True}

        raise LookupError


APP: App | None = None


class Handler(BaseHTTPRequestHandler):
    server_version = "Timecard/1"
    verbose = False

    def log_message(self, fmt, *args):
        if self.verbose:
            super().log_message(fmt, *args)

    def send_bytes(self, data: bytes, ctype: str, extra: dict | None = None, code: int = 200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)
        return None

    def send_json(self, obj, code: int = 200):
        return self.send_bytes(json.dumps(obj).encode(), "application/json", code=code)

    def redirect(self, url: str):
        self.send_response(303)
        self.send_header("Location", url)
        self.send_header("Content-Length", "0")
        self.end_headers()
        return None

    def _dispatch(self, method: str):
        if self.headers.get("Host", "") not in APP.allowed_hosts:
            return self.send_json({"error": "Unknown host"}, 403)
        u = urllib.parse.urlsplit(self.path)
        qs = dict(urllib.parse.parse_qsl(u.query))
        path = u.path

        m = re.fullmatch(r"/icons/([\w-]+\.svg)", path)
        if method == "GET" and m and (STATIC_DIR / "icons" / m[1]).is_file():
            return self.send_bytes((STATIC_DIR / "icons" / m[1]).read_bytes(), "image/svg+xml",
                                   {"Cache-Control": "max-age=86400"})

        if method == "GET" and path in ("/", "/index.html"):
            if "code" in qs or "error" in qs:
                return self._oauth_callback(qs)
            html = (STATIC_DIR / "index.html").read_bytes()
            return self.send_bytes(html, "text/html; charset=utf-8", {
                "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                                           "style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'"})

        if method != "GET" and self.headers.get("X-Timecard") != "1":
            return self.send_json({"error": "Missing request header"}, 403)

        body = {}
        if method in ("POST", "PUT", "PATCH"):
            n = int(self.headers.get("Content-Length") or 0)
            if n > 2_000_000:
                return self.send_json({"error": "Request too large"}, 413)
            raw = self.rfile.read(n) if n else b""
            try:
                body = json.loads(raw) if raw else {}
            except ValueError:
                return self.send_json({"error": "Invalid JSON"}, 400)
            if not isinstance(body, dict):
                return self.send_json({"error": "Expected a JSON object"}, 400)
        try:
            out = APP.handle(self, method, path, qs, body)
            if out is not None:
                self.send_json(out)
        except LookupError:
            self.send_json({"error": "Not found"}, 404)
        except ValueError as e:
            self.send_json({"error": str(e)}, 400)
        except GoogleError as e:
            self.send_json({"error": str(e)}, 502)
        except Exception as e:
            traceback.print_exc()
            self.send_json({"error": f"Something went wrong: {e}"}, 500)

    def _oauth_callback(self, qs: dict):
        if "error" in qs:
            msg = "Google sign-in was cancelled." if qs["error"] == "access_denied" else "Google sign-in failed: " + qs["error"]
            return self.redirect("/?google_error=" + urllib.parse.quote(msg))
        try:
            APP.g.finish(qs.get("state", ""), qs["code"])
        except GoogleError as e:
            return self.redirect("/?google_error=" + urllib.parse.quote(str(e)))
        return self.redirect("/?google=connected")

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def do_DELETE(self):
        self._dispatch("DELETE")


# --------------------------------------------------------------------------- launcher

def open_window(url: str, mode: str) -> None:
    if mode == "none":
        return
    if mode == "app":
        for exe in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "brave-browser", "microsoft-edge"):
            path = shutil.which(exe)
            if path:
                subprocess.Popen([path, f"--app={url}", "--window-size=1200,860"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                return
    webbrowser.open(url)


def already_running(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=1) as r:
            return json.loads(r.read()).get("app") == "timecard"
    except Exception:
        return False


def install_desktop_entry() -> None:
    target = _xdg_data / "applications" / "timecard.desktop"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        "[Desktop Entry]\nType=Application\nName=Timecard\nComment=Track time, sync to Google Calendar and Sheets\n"
        f"Exec={sys.executable} {Path(__file__).resolve()}\nIcon={APP_ICON}\nTerminal=false\n"
        "Categories=Office;Utility;\nStartupNotify=false\n")
    print(f"Installed launcher: {target}\nLook for “Timecard” in your app menu.")


def main() -> None:
    global APP
    ap = argparse.ArgumentParser(description="Timecard: local time tracker with Google Calendar/Sheets sync")
    ap.add_argument("--port", type=int, default=int(os.environ.get("TIMECARD_PORT", DEFAULT_PORT)))
    ap.add_argument("--open", choices=["app", "browser", "none"], default="app",
                    help="app = Chrome/Chromium app window if available (default), browser = normal tab, none = don't open")
    ap.add_argument("--install-desktop", action="store_true", help="add Timecard to your app menu and exit")
    ap.add_argument("--autostart", choices=["on", "off"], help="start Timecard in the background at login, then exit")
    ap.add_argument("--tray", choices=["auto", "off"], default="auto",
                    help="show an icon in the system tray (default: when the desktop supports it)")
    ap.add_argument("--verbose", action="store_true", help="log every request")
    args = ap.parse_args()

    if args.install_desktop:
        install_desktop_entry()
        return
    if args.autostart:
        set_autostart(args.autostart == "on")
        print(f"Start at login: {args.autostart} ({AUTOSTART_FILE})")
        return
    url = f"http://127.0.0.1:{args.port}/"
    if already_running(args.port):
        print(f"Timecard is already running at {url}")
        open_window(url, args.open)
        return

    Handler.verbose = args.verbose
    APP = App(args.port)
    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    except OSError as e:
        sys.exit(f"Can't use port {args.port}: {e}. Try --port 8766.")
    server.daemon_threads = True
    APP.server = server
    print(f"Timecard running at {url}  (data: {DATA_DIR})  — Ctrl+C to quit")
    open_window(url, args.open)

    tray_mod = None
    if args.tray == "auto":
        try:
            import tray as tray_mod  # needs python3-gi and a tray host (GNOME AppIndicator extension, KDE, ...)
            if not tray_mod.available():
                print("No D-Bus session; running without a tray icon.")
                tray_mod = None
            elif not tray_mod.host_present():
                print("No system tray yet; the icon will appear when one starts.")
        except Exception as e:
            print(f"Tray icon unavailable ({e}); running without it.")
            tray_mod = None

    if tray_mod:
        threading.Thread(target=server.serve_forever, daemon=True, name="http").start()
        APP.tray = tray_mod.Tray(APP, open_window=lambda: open_window(url, "app"), quit_app=APP.quit)
        try:
            APP.tray.run()  # blocks until Quit
        finally:
            server.server_close()
        return
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
