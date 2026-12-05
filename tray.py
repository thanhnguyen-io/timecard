"""Tray icon for Timecard.

Implements the StatusNotifierItem + com.canonical.dbusmenu D-Bus protocols directly with Gio, so no
AppIndicator library is needed. Shown by GNOME's AppIndicator extension (Ubuntu default), KDE, XFCE, etc.
"""
from __future__ import annotations

import os
import signal
from datetime import datetime
from pathlib import Path
from typing import Callable

import gi  # noqa: F401  (system package python3-gi)
from gi.repository import Gio, GLib

ICON_DIR = Path(__file__).resolve().parent / "static" / "icons"

SNI_XML = """<node><interface name="org.kde.StatusNotifierItem">
 <property name="Category" type="s" access="read"/>
 <property name="Id" type="s" access="read"/>
 <property name="Title" type="s" access="read"/>
 <property name="Status" type="s" access="read"/>
 <property name="WindowId" type="i" access="read"/>
 <property name="IconName" type="s" access="read"/>
 <property name="IconThemePath" type="s" access="read"/>
 <property name="AttentionIconName" type="s" access="read"/>
 <property name="OverlayIconName" type="s" access="read"/>
 <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
 <property name="ItemIsMenu" type="b" access="read"/>
 <property name="Menu" type="o" access="read"/>
 <property name="XAyatanaLabel" type="s" access="read"/>
 <property name="XAyatanaLabelGuide" type="s" access="read"/>
 <method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
 <method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
 <method name="ContextMenu"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
 <method name="Scroll"><arg type="i" direction="in"/><arg type="s" direction="in"/></method>
 <signal name="NewTitle"/>
 <signal name="NewIcon"/>
 <signal name="NewToolTip"/>
 <signal name="NewStatus"><arg type="s"/></signal>
 <signal name="XAyatanaNewLabel"><arg type="s"/><arg type="s"/></signal>
</interface></node>"""

MENU_XML = """<node><interface name="com.canonical.dbusmenu">
 <property name="Version" type="u" access="read"/>
 <property name="TextDirection" type="s" access="read"/>
 <property name="Status" type="s" access="read"/>
 <property name="IconThemePath" type="as" access="read"/>
 <method name="GetLayout">
  <arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="as" direction="in"/>
  <arg type="u" direction="out"/><arg type="(ia{sv}av)" direction="out"/>
 </method>
 <method name="GetGroupProperties">
  <arg type="ai" direction="in"/><arg type="as" direction="in"/><arg type="a(ia{sv})" direction="out"/>
 </method>
 <method name="GetProperty"><arg type="i" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="out"/></method>
 <method name="Event"><arg type="i" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="in"/><arg type="u" direction="in"/></method>
 <method name="EventGroup"><arg type="a(isvu)" direction="in"/><arg type="ai" direction="out"/></method>
 <method name="AboutToShow"><arg type="i" direction="in"/><arg type="b" direction="out"/></method>
 <method name="AboutToShowGroup"><arg type="ai" direction="in"/><arg type="ai" direction="out"/><arg type="ai" direction="out"/></method>
 <signal name="ItemsPropertiesUpdated"><arg type="a(ia{sv})"/><arg type="a(ias)"/></signal>
 <signal name="LayoutUpdated"><arg type="u"/><arg type="i"/></signal>
 <signal name="ItemActivationRequested"><arg type="i"/><arg type="u"/></signal>
</interface></node>"""

SNI_PATH = "/StatusNotifierItem"
MENU_PATH = "/MenuBar"
WATCHER = "org.kde.StatusNotifierWatcher"


def available() -> bool:
    """True when a session bus is present.

    The tray host (StatusNotifierWatcher) is deliberately not required: at login, autostart often runs
    before GNOME's AppIndicator extension has loaded. Tray.run() registers as soon as a host appears.
    """
    try:
        Gio.bus_get_sync(Gio.BusType.SESSION)
        return True
    except Exception:
        return False


def host_present() -> bool:
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        r = bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                          "NameHasOwner", GLib.Variant("(s)", (WATCHER,)), GLib.VariantType("(b)"),
                          Gio.DBusCallFlags.NONE, 2000, None)
        return bool(r.unpack()[0])
    except Exception:
        return False


def _fmt(ms: int) -> str:
    m = max(0, ms) // 60000
    return f"{m // 60}:{m % 60:02d}"


class Tray:
    def __init__(self, app, open_window: Callable[[], None], quit_app: Callable[[], None]):
        self.app = app
        self.open_window = open_window
        self.quit_app = quit_app
        self.loop = GLib.MainLoop()
        self.revision = 0
        self.items: list[dict] = []          # flat menu: [{id, props, action}]
        self.actions: dict[int, Callable[[], None]] = {}
        self.menu_key = None
        self.icon = str(ICON_DIR / "timecard-idle.svg")
        self.title = "Timecard"
        self.label = ""
        self.tooltip = ("Timecard", "Not tracking")
        self.bus: Gio.DBusConnection | None = None
        self.name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"

    # ------------------------------------------------------------------ lifecycle
    def run(self) -> None:
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        sni = Gio.DBusNodeInfo.new_for_xml(SNI_XML).interfaces[0]
        menu = Gio.DBusNodeInfo.new_for_xml(MENU_XML).interfaces[0]
        self.bus.register_object(SNI_PATH, sni, self._sni_call, self._sni_prop, None)
        self.bus.register_object(MENU_PATH, menu, self._menu_call, self._menu_prop, None)
        self.bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "RequestName",
                           GLib.Variant("(su)", (self.name, 0)), None, Gio.DBusCallFlags.NONE, -1, None)
        # (Re-)register whenever a tray host appears, e.g. after GNOME Shell restarts.
        Gio.bus_watch_name_on_connection(self.bus, WATCHER, Gio.BusNameWatcherFlags.NONE,
                                         lambda *a: self._register(), None)
        self.refresh()
        GLib.timeout_add_seconds(5, self._tick)
        for sig in (signal.SIGINT, signal.SIGTERM):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, self._on_signal)
        self.loop.run()

    def stop(self) -> None:
        GLib.idle_add(self.loop.quit)

    def _on_signal(self) -> bool:
        self.quit_app()
        return False

    def _register(self) -> None:
        self.bus.call(WATCHER, "/StatusNotifierWatcher", WATCHER, "RegisterStatusNotifierItem",
                      GLib.Variant("(s)", (self.name,)), None, Gio.DBusCallFlags.NONE, -1, None, None, None)

    def _tick(self) -> bool:
        try:
            self.refresh()
        except Exception as e:  # never kill the tray loop
            print("tray refresh failed:", e)
        return True

    # ------------------------------------------------------------------ state -> icon, label, menu
    def refresh(self) -> None:
        db, auto = self.app.db, self.app.auto
        s = db.settings()
        run = db.get_kv("running")
        now = int(datetime.now().timestamp() * 1000)
        day0 = int(datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
        today = sum(r["end_ms"] - r["start_ms"] for r in db.q(
            "select start_ms, end_ms from entries where start_ms >= ?", (day0,)))
        if run:
            today += now - max(run["start"], day0)
            what = run.get("desc") or db.project_name(run.get("projectId", "")) or "Timer"
            icon = str(ICON_DIR / "timecard-running.svg")
            label = _fmt(now - run["start"])
            tip = (f"{what} · {label}", ("Started automatically. " if run.get("auto") else "") + f"Today: {_fmt(today)}")
        else:
            what = ""
            icon = str(ICON_DIR / "timecard-idle.svg")
            label = ""
            tip = ("Timecard · not tracking", f"Today: {_fmt(today)}")

        if icon != self.icon:
            self.icon = icon
            self._emit_sni("NewIcon")
        if label != self.label:
            self.label = label
            self._emit_sni("XAyatanaNewLabel", GLib.Variant("(ss)", (label, "00:00")))
        if tip != self.tooltip:
            self.tooltip = tip
            self.title = tip[0]
            self._emit_sni("NewToolTip")
            self._emit_sni("NewTitle")

        # Skip the current timer, and when idle the auto entry (it already has its own "Start" item).
        current = (run.get("desc", ""), run.get("projectId", "")) if run else (s["autoDesc"], s["autoProjectId"])
        recent, seen = [], {current}
        for r in db.q("select description, project_id from entries where description != '' "
                      "order by start_ms desc limit 40"):
            key = (r["description"], r["project_id"])
            if key not in seen:
                seen.add(key)
                recent.append(key)
            if len(recent) == 3:
                break

        key = (what, label, bool(run), bool(run and run.get("auto")), _fmt(today), s["autoTrack"],
               s["autoDesc"], s["autoProjectId"], tuple(recent))
        if key != self.menu_key:
            self.menu_key = key
            self._build_menu(run, what, label, today, s, recent)

    def _build_menu(self, run, what, label, today, s, recent) -> None:
        items: list[dict] = []
        actions: dict[int, Callable[[], None]] = {}

        def add(label_text="", action=None, *, enabled=True, sep=False, toggle=None):
            iid = len(items) + 1
            props = {"type": GLib.Variant("s", "separator")} if sep else {
                "label": GLib.Variant("s", label_text.replace("_", "__")),
                "enabled": GLib.Variant("b", enabled),
            }
            if toggle is not None:
                props["toggle-type"] = GLib.Variant("s", "checkmark")
                props["toggle-state"] = GLib.Variant("i", 1 if toggle else 0)
            items.append({"id": iid, "props": props})
            if action:
                actions[iid] = action

        db = self.app.db
        if run:
            add(f"● {what} — {label}" + ("  (auto)" if run.get("auto") else ""), enabled=False)
            add("Stop timer", self._stop)
        else:
            add("Not tracking", enabled=False)
            auto_label = s["autoDesc"] or db.project_name(s["autoProjectId"]) or "timer"
            add(f"Start {auto_label}", lambda: self._start(s["autoDesc"], s["autoProjectId"]))
        for desc, pid in recent:
            proj = db.project_name(pid)
            add(("Switch to: " if run else "Resume: ") + desc + (f"  ({proj})" if proj else ""),
                lambda d=desc, p=pid: self._start(d, p))
        add(f"Today: {_fmt(today)} logged", enabled=False)
        add(sep=True)
        add("Open Timecard", self.open_window)
        add("Auto-track on wake/sleep", self._toggle_auto, toggle=bool(s["autoTrack"]))
        add(sep=True)
        add("Quit Timecard", self.quit_app)

        self.items, self.actions = items, actions
        self.revision += 1
        if self.bus:
            self.bus.emit_signal(None, MENU_PATH, "com.canonical.dbusmenu", "LayoutUpdated",
                                 GLib.Variant("(ui)", (self.revision, 0)))

    # ------------------------------------------------------------------ actions (run on the GLib thread)
    def _stop(self) -> None:
        self.app.stop_timer()
        self.refresh()

    def _start(self, desc: str, pid: str) -> None:
        if pid and not self.app.db.project_name(pid):
            pid = ""
        self.app.start_timer(desc, pid)
        self.refresh()

    def _toggle_auto(self) -> None:
        s = self.app.db.settings()
        s["autoTrack"] = not s["autoTrack"]
        self.app.db.set_kv("settings", s)
        self.refresh()

    # ------------------------------------------------------------------ D-Bus: StatusNotifierItem
    def _emit_sni(self, name: str, params: GLib.Variant | None = None) -> None:
        if self.bus:
            self.bus.emit_signal(None, SNI_PATH, "org.kde.StatusNotifierItem", name, params)

    def _sni_prop(self, conn, sender, path, iface, prop):
        v = {
            "Category": ("s", "ApplicationStatus"),
            "Id": ("s", "timecard"),
            "Title": ("s", self.title),
            "Status": ("s", "Active"),
            "WindowId": ("i", 0),
            "IconName": ("s", self.icon),
            "IconThemePath": ("s", str(ICON_DIR)),
            "AttentionIconName": ("s", ""),
            "OverlayIconName": ("s", ""),
            "ToolTip": ("(sa(iiay)ss)", ("", [], self.tooltip[0], self.tooltip[1])),
            "ItemIsMenu": ("b", False),
            "Menu": ("o", MENU_PATH),
            "XAyatanaLabel": ("s", self.label),
            "XAyatanaLabelGuide": ("s", "00:00"),
        }.get(prop)
        return GLib.Variant(*v) if v else None

    def _sni_call(self, conn, sender, path, iface, method, params, invocation):
        invocation.return_value(None)
        if method in ("Activate", "SecondaryActivate"):
            self.open_window()

    # ------------------------------------------------------------------ D-Bus: dbusmenu
    def _menu_prop(self, conn, sender, path, iface, prop):
        v = {"Version": ("u", 3), "TextDirection": ("s", "ltr"), "Status": ("s", "normal"),
             "IconThemePath": ("as", [])}.get(prop)
        return GLib.Variant(*v) if v else None

    def _item_variant(self, it: dict) -> GLib.Variant:
        return GLib.Variant("(ia{sv}av)", (it["id"], it["props"], []))

    def _menu_call(self, conn, sender, path, iface, method, params, invocation):
        if method == "GetLayout":
            parent = params.unpack()[0]
            if parent == 0:
                root = (0, {"children-display": GLib.Variant("s", "submenu")},
                        [self._item_variant(it) for it in self.items])
            else:
                it = next((i for i in self.items if i["id"] == parent), None)
                root = (parent, it["props"] if it else {}, [])
            invocation.return_value(GLib.Variant("(u(ia{sv}av))", (self.revision, root)))
        elif method == "GetGroupProperties":
            ids = params.unpack()[0]
            out = [(it["id"], it["props"]) for it in self.items if not ids or it["id"] in ids]
            invocation.return_value(GLib.Variant("(a(ia{sv}))", (out,)))
        elif method == "GetProperty":
            iid, name = params.unpack()
            it = next((i for i in self.items if i["id"] == iid), None)
            val = it["props"].get(name) if it else None
            invocation.return_value(GLib.Variant("(v)", (val or GLib.Variant("s", ""),)))
        elif method == "Event":
            iid, event_id = params.unpack()[:2]
            invocation.return_value(None)
            if event_id == "clicked" and iid in self.actions:
                GLib.idle_add(self._run_action, iid)
        elif method == "EventGroup":
            events = params.unpack()[0]
            for iid, event_id, _data, _ts in events:
                if event_id == "clicked" and iid in self.actions:
                    GLib.idle_add(self._run_action, iid)
            invocation.return_value(GLib.Variant("(ai)", ([],)))
        elif method == "AboutToShow":
            self.refresh()
            invocation.return_value(GLib.Variant("(b)", (False,)))
        elif method == "AboutToShowGroup":
            self.refresh()
            invocation.return_value(GLib.Variant("(aiai)", ([], [])))
        else:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)

    def _run_action(self, iid: int) -> bool:
        try:
            self.actions[iid]()
        except Exception as e:
            print("tray action failed:", e)
        return False
