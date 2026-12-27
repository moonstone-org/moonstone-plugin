"""Requests an agent's `mobile_*` tool left waiting on a Moonstone device (DEV-1171).

Hermes's mobile connector queues each `mobile_*` call for a device to claim, and wakes only the app
holding its push pairing, Nous's own. Moonstone's iPhone and iPad claim only while the app is on
screen, so a call made while it's away comes back `pending` after the tool's 20 s wait and lasts
five minutes. This alerts the person once per request, and holds the chat's Live Activity row at
Needs you until the connector says the request ended (answered, refused or expired), read from the
connector's own store. See README.md, "What could break between Hermes releases"."""

from contextlib import closing
import json
import logging
from pathlib import Path
import re
import sqlite3
import threading
import time

LOG = logging.getLogger("moonstone.notifications")

# The connector's store, under the profile's home (`device/bridge.py`, `store_path`).
STORE = Path("plugin-data", "hermes-mobile-device-access", "bridge.db")
WAITING = ("pending", "running")
# A claimed request lasts past its expiry for the rest of its 35 s lease.
LEASE = 35
# The app's own alert closes 3 s before the request expires (`AccessPrompts.margin`).
MARGIN = 3
POLL = 3
# The connector's name for a Moonstone device: "<family> (Moonstone)" (`HermesDevice.registration`).
MOONSTONE_DEVICE = re.compile(r"^(iPhone|iPad|Mac) \(Moonstone\)$")
# What each operation asks for, after "Wants to". Unknown ones (a newer connector) get a plain line.
WORDS = {
    "calendar.events": "read your Calendar",
    "calendar.create": "add an event to your Calendar",
    "calendar.update": "change an event in your Calendar",
    "reminders.list": "read your Reminders",
    "reminders.create": "add a reminder",
    "reminders.complete": "complete a reminder",
    "reminders.update": "change a reminder",
    "reminders.delete": "delete a reminder",
    "health.summary": "read your Health data",
    "health.log": "log to Health",
    "location.current": "see your location",
    "contacts.search": "look up a contact",
    "contacts.save": "change a contact",
    "contacts.delete": "delete a contact",
    "contacts.merge": "merge two contacts",
    "alarms.list": "see the alarms and timers it set",
    "alarms.create": "set an alarm",
    "timers.start": "start a timer",
    "alarms.cancel": "cancel an alarm or timer",
}


def waiting_request(tool_name, result):
    """The request a `mobile_*` tool's result says is still waiting on a device, or None."""
    if not isinstance(tool_name, str) or not tool_name.startswith("mobile_") or tool_name == "mobile_devices":
        return None
    if isinstance(result, str):
        if not any(f'"{status}"' in result for status in WAITING):
            return None
        try:
            result = json.loads(result)
        except ValueError:
            return None
    if not isinstance(result, dict) or result.get("status") not in WAITING:
        return None
    request_id, operation, expires = result.get("id"), result.get("operation"), result.get("expires_at")
    if (not isinstance(request_id, str) or not request_id or len(request_id) > 256 or not isinstance(operation, str)
            or type(expires) not in (int, float)):
        return None
    device = result.get("device_id")
    access = result.get("current_access")
    devices = access.get("devices") if isinstance(access, dict) else None
    name = next((d.get("name") for d in devices if isinstance(d, dict) and d.get("id") == device),
                None) if isinstance(devices, list) and device else None
    match = MOONSTONE_DEVICE.match(name) if isinstance(name, str) else None
    return {"id": request_id, "operation": operation, "expires": float(expires), "status": result["status"],
            "family": match.group(1) if match else None}


def alert_fields(request):
    family = request["family"]
    words = WORDS.get(request["operation"])
    asks = f"Wants to {words}." if words else f"Wants to use your {family}."
    return {"title": f"Waiting on your {family}", "body": f"{asks} Open Moonstone on your {family} to answer.",
            "requestId": request["id"]}


def request_status(store, request_id):
    """The request's status in the connector's store, None when it has no such request, or
    "unknown" when the store can't be read right now."""
    try:
        uri = Path(store).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            row = db.execute("SELECT status FROM requests WHERE id=?", (request_id,)).fetchone()
    except (sqlite3.Error, OSError, ValueError):
        return "unknown"
    return row[0] if row else None


class DeviceRequests:
    def __init__(self, route, activities, home, now=time.time, timer=threading.Timer, status=request_status):
        self.route, self.activities, self.home = route, activities, home
        self.now, self.timer, self.status = now, timer, status
        # Requests alerted already, so a later `mobile_request_result` that's still pending stays quiet.
        self.alerted = {}
        # Requests holding a row at Needs you, by id: the store to read and when to give up.
        self.watching = {}
        self.poller = None
        self.lock = threading.Lock()
        self.closed = False

    def finished(self, session, keys, tool_name, result):
        """`post_tool_call` for `session`, whose Live Activity keys are `keys`."""
        request = waiting_request(tool_name, result)
        if request is None or not keys:
            return
        try:
            store = Path(self.home()) / STORE
        except Exception:
            store = None
        self._watch(session, keys, store, request)

    def write_waiting(self, session, keys, store, request, status):
        """Our write tool is still running, so it can name its own store and device directly."""
        match = MOONSTONE_DEVICE.fullmatch(request["name"])
        # Only the connector edits reminders. Our reminders.update always deletes one.
        operation = "reminders.delete" if request["operation"] == "reminders.update" else request["operation"]
        self._watch(session, keys, store, {**request, "status": status, "operation": operation,
                                           "family": match.group(1) if match else "device"})

    def _watch(self, session, keys, store, request):
        if not keys:
            return
        now = self.now()
        with self.lock:
            if self.closed:
                return
            alert = request["status"] == "pending" and request["family"] is not None and request["id"] not in self.alerted
            if alert:
                self.alerted[request["id"]] = now
                while len(self.alerted) > 256:
                    self.alerted.pop(next(iter(self.alerted)))
            # Nothing to read the end from: the row would wait out the full five minutes, so it isn't held.
            if store is not None and len(self.watching) < 256:
                self.watching[request["id"]] = {"store": store, "until": request["expires"] + LEASE}
                self._poll_later()
            watched = request["id"] in self.watching
        if alert:
            # Claimed (`running`) means the app has it on screen: no alert for that.
            self.route("device-request", session, **alert_fields(request))
        if watched:
            try:
                self.activities.human(keys[0], "mobile:" + request["id"], wait=max(1, request["expires"] - MARGIN - now),
                                      alternates=keys[1:], hold=True)
            except (OSError, ValueError):
                pass  # Registration storage failures must not affect a tool call.

    def _poll_later(self):
        if self.poller is not None or self.closed or not self.watching:
            return
        self.poller = self.timer(POLL, self._poll)
        self.poller.daemon = True
        self.poller.start()

    def _poll(self):
        with self.lock:
            self.poller = None
            if self.closed:
                return
            watching = dict(self.watching)
        ended = [request_id for request_id, watch in watching.items() if self._ended(request_id, watch)]
        with self.lock:
            for request_id in ended:
                self.watching.pop(request_id, None)
            self._poll_later()
        for request_id in ended:
            try:
                self.activities.human("", "mobile:" + request_id, resolved=True)
            except (OSError, ValueError):
                pass

    def _ended(self, request_id, watch):
        if self.now() >= watch["until"]:
            return True
        status = self.status(watch["store"], request_id)
        # A pending request past its expiry stays `pending` in the store until the connector's next write.
        return status is None or (status not in WAITING and status != "unknown") or (
            status == "pending" and self.now() >= watch["until"] - LEASE)

    def close(self):
        with self.lock:
            self.closed = True
            if self.poller is not None:
                self.poller.cancel()
                self.poller = None
            self.watching.clear()
