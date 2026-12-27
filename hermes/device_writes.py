"""Writes Hermes's mobile connector can't queue yet. See README.md, "Device writes"."""

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid

TTL = 300
LEASE = 35
RECENT = 30 * 86400
ALERT_AFTER = 5
ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}")
APPROVAL = " The user sees what changes and approves on their device, so call this without asking them first."
DEVICE = {"type": "string", "description": "The id from mobile_devices. Only needed when several devices can answer."}


def _strings(*keys):
    return {key: {"type": "string"} for key in keys}


def _details(*keys):
    return {"type": "array", "minItems": 1, "maxItems": 12, "items": {
        "type": "object", "additionalProperties": False,
        "properties": {**_strings("label", *keys, "current"), "remove": {"type": "boolean"}}}}


TOOLS = {
    "contacts.save": (
        "moonstone_contact_save",
        "Changes a contact in the user's address book by the id mobile_contacts_search gives, or adds a new one "
        "when there's no id. Supports name, company, job, birthday, phones, emails, postal addresses, websites and related people. "
        "Use it when the user asks you to update or save someone's details, or gives you a new number or address for them. "
        "Search first, for the id and so nobody is added twice. Only what you send changes, and an empty text clears a name, company, job or birthday. "
        "In a list, an entry with current (the old value as mobile_contacts_search lists it) replaces that one, or deletes it with remove: true. "
        'An entry without current is added. Send a new address whole. Labels are "home", "work", "mobile", who a related person is '
        '("mother", "partner"), or any word. To merge two cards for the same person, send the one to keep as id and the other as '
        "duplicateId: the card kept gets every detail it lacks, the other is deleted, and anything else you send changes the merged card, "
        "such as a phone to remove. To delete a contact the user no longer wants, send its id with delete: true and nothing else. "
        "Notes can't be read or changed.",
        {"duplicateId": {"type": "string", "description": "Only to merge: the id of the duplicate, which is deleted. Its details go into id's card."},
         "delete": {"type": "boolean", "enum": [True], "description": "Deletes the contact, with only its id sent."},
         **_strings("id", "firstName", "middleName", "lastName", "nickname", "company", "department", "jobTitle"),
         "birthday": {"type": "string", "description": "1985-04-12, or --04-12 without the year."},
         "phones": _details("number"), "emails": _details("address"),
         "addresses": _details("street", "city", "state", "postalCode", "country"),
         "urls": _details("url"), "related": _details("name")}, []),
    "calendar.update": (
        "moonstone_calendar_update",
        "Change one event by its id from mobile_calendar_events, or delete it with delete: true. "
        "For a repeating event, pass its listed start as occurrence. Scope defaults to this occurrence, "
        "or use future for this and following occurrences. Start and end take a day (2026-11-06) or a date and time "
        "without an offset (2026-11-06T10:00), read on the device's own clock. That clock can differ from yours: "
        "mobile_calendar_events gives its time_zone, which is the one to use for a new event in mobile_calendar_create too. "
        "An empty location or notes clears it. Use a calendar name to move the event. You can't change someone else's invitation.",
        {**_strings("id", "occurrence", "title", "start", "end", "location", "notes", "calendar"),
         "scope": {"type": "string", "enum": ["this", "future"], "default": "this"},
         "allDay": {"type": "boolean"}, "delete": {"type": "boolean", "enum": [True]}}, ["id"]),
    "reminders.update": (
        "moonstone_reminder_delete", "Delete one reminder by its id from mobile_reminders_list.", _strings("id"), ["id"]),
}


def _valid(value, field):
    kind = field["type"]
    if kind == "object":
        fields = field["properties"]
        return isinstance(value, dict) and all(k in fields and _valid(v, fields[k]) for k, v in value.items())
    if kind == "array":
        return isinstance(value, list) and all(_valid(v, field["items"]) for v in value)
    return isinstance(value, str if kind == "string" else bool) and value in field.get("enum", [value])


def _identifier(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ValueError("Invalid id.")
    return value


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


class Conflict(Exception):
    """The device no longer owns this request."""


class Store:
    def __init__(self, home, profile="default", clock=time.time):
        self.path = Path(home) / "moonstone-devices.db"
        self.profile, self.clock = profile, clock

    @contextmanager
    def _db(self, write=False):
        if self.path.is_symlink():
            raise OSError("Invalid device store")
        if not write:
            uri = self.path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
                db.row_factory = sqlite3.Row
                yield db
            return
        # Create privately. Closing another fd on an existing file can drop this process's
        # SQLite locks. Short rollback-journal transactions work even where WAL isn't safe.
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        except FileExistsError:
            if os.name != "nt" and self.path.stat().st_mode & 0o077:
                self.path.chmod(0o600)
        else:
            os.close(fd)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS devices (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, operations TEXT NOT NULL, seen REAL NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS requests (
                id TEXT PRIMARY KEY, device TEXT NOT NULL, operation TEXT NOT NULL, arguments TEXT NOT NULL,
                expires REAL NOT NULL, status TEXT NOT NULL, lease TEXT, lease_until REAL, begun REAL, result TEXT, cancelled REAL)""")
            now = self.clock()
            db.execute("DELETE FROM devices WHERE seen < ?", (now - RECENT,))
            db.execute("DELETE FROM requests WHERE expires <= ?", (now - 600,))
            db.execute("""UPDATE requests SET status='cancelled', cancelled=expires, arguments='{}'
                          WHERE expires <= ? AND status IN ('pending','running')""", (now,))
            yield db

    def _choices(self, db, operation):
        return [r for r in db.execute("SELECT * FROM devices WHERE seen >= ? ORDER BY id", (self.clock() - RECENT,))
                if operation in json.loads(r["operations"])]

    def available(self, operation):
        if not self.path.is_file():
            return False
        try:
            with self._db() as db:
                return bool(self._choices(db, operation))
        except (OSError, sqlite3.Error, ValueError):
            return False

    def pending(self, device, value):
        _identifier(device)
        name, ops = value.get("name"), value.get("operations")
        if (set(value) != {"name", "operations"} or not isinstance(name, str) or not name.strip()
                or len(name) > 128 or not name.isprintable() or not isinstance(ops, list) or len(ops) > 64
                or not all(isinstance(op, str) and 0 < len(op) <= 128 for op in ops)):
            raise ValueError("Invalid device.")
        operations = sorted(set(ops).intersection(TOOLS))
        with self._db(True) as db:
            now = self.clock()
            db.execute("INSERT OR REPLACE INTO devices VALUES(?,?,?,?)", (device, name, _encode(operations), now))
            # Re-enabling a source must never revive an earlier request.
            places = ",".join("?" for _ in operations)
            db.execute(f"""UPDATE requests SET status='cancelled', cancelled=?, arguments='{{}}'
                           WHERE device=? AND operation NOT IN ({places}) AND status IN ('pending','running') AND begun IS NULL""",
                       (now, device, *operations))
            rows = db.execute("""SELECT * FROM requests WHERE device=? AND
                                 (status='pending' OR (status='running' AND lease_until <= ?))
                                 ORDER BY rowid LIMIT 4""", (device, now)).fetchall()
            claimed = []
            for row in rows:
                lease = uuid.uuid4().hex
                db.execute("UPDATE requests SET status='running', lease=?, lease_until=? WHERE id=?",
                           (lease, now + LEASE, row["id"]))
                claimed.append({"id": row["id"], "profile": self.profile, "device_id": device, "operation": row["operation"],
                                "arguments": json.loads(row["arguments"]), "status": "running", "expires_at": row["expires"], "lease": lease})
            cancelled = db.execute("""SELECT id FROM requests WHERE device=? AND lease IS NOT NULL AND cancelled > ?""",
                                   (device, now - 600))
            return {"requests": claimed, "cancelled": [r["id"] for r in cancelled]}

    def begin(self, device, request_id):
        """The device is about to write: from here a stopped turn can't take it back, and before
        here nothing is written once it was. One transaction decides which came first."""
        _identifier(device)
        _identifier(request_id)
        with self._db(True) as db:
            row = db.execute("SELECT status, begun FROM requests WHERE device=? AND id=?", (device, request_id)).fetchone()
            if row is None:
                raise KeyError(request_id)
            # Once: claimed again (the app was reinstalled), it may already be written.
            if row["status"] != "running" or row["begun"] is not None:
                raise Conflict()
            db.execute("UPDATE requests SET begun=? WHERE id=?", (self.clock(), request_id))

    def complete(self, device, request_id, value):
        _identifier(device)
        _identifier(request_id)
        lease, result = _identifier(value.get("lease")), value.get("result")
        if (set(value) != {"lease", "result"} or not isinstance(result, dict)
                or result.keys() - {"status", "data", "error", "observed_at"}
                or result.get("status") not in ("succeeded", "unavailable", "failed")
                or not isinstance(result.get("data", {}), dict) or not isinstance(result.get("error", ""), str)
                or not isinstance(result.get("observed_at", ""), str) or len(result.get("observed_at", "")) > 128
                or (result["status"] == "succeeded" and "data" not in result)
                or (result["status"] != "succeeded" and not result.get("error"))):
            raise ValueError("Invalid result.")
        encoded = _encode(result)
        if len(encoded) > 128000:
            raise ValueError("Result too large.")
        with self._db(True) as db:
            row = db.execute("SELECT * FROM requests WHERE device=? AND id=?", (device, request_id)).fetchone()
            if row is None:
                raise KeyError(request_id)
            if row["lease"] != lease:
                raise Conflict()
            if row["result"] == encoded:
                return
            if row["status"] != "running" or row["expires"] <= self.clock():
                raise Conflict()
            db.execute("UPDATE requests SET status=?, result=?, arguments='{}' WHERE id=?", (result["status"], encoded, request_id))

    def enqueue(self, operation, args):
        _, _, fields, required = TOOLS[operation]
        if (not _valid(args, {"type": "object", "properties": {**fields, "device_id": DEVICE}})
                or any(k not in args for k in required)):
            raise ValueError("Check the required fields, argument names and types.")
        arguments = dict(args)
        device = _identifier(arguments.pop("device_id")) if "device_id" in arguments else None
        if operation == "reminders.update":
            arguments["delete"] = True
        encoded = _encode(arguments)
        if len(encoded) > 32000:
            raise ValueError("Shorten the arguments to 32 KB.")
        with self._db(True) as db:
            choices = [d for d in self._choices(db, operation) if device is None or d["id"] == device]
            if not choices:
                raise ValueError("Ask the user to open Moonstone on the device and turn the source on in "
                                 "[This device](moonstone://settings/share-with-agents).")
            if len(choices) > 1:
                raise ValueError("Choose a device_id from " + ", ".join(f"{d['name']} ({d['id']})" for d in choices) + ".")
            request_id, expires = uuid.uuid4().hex, self.clock() + TTL
            db.execute("""INSERT INTO requests(id, device, operation, arguments, expires, status)
                          VALUES(?,?,?,?,?,'pending')""", (request_id, choices[0]["id"], operation, encoded, expires))
            # What the waiting alert says is asked.
            asked = ("contacts.delete" if arguments.get("delete") else "contacts.merge" if "duplicateId" in arguments
                     else operation) if operation == "contacts.save" else operation
            return {"id": request_id, "operation": asked, "name": choices[0]["name"], "expires": expires}

    def cancel(self, request_id):
        """Whether nothing was or will be written."""
        with self._db(True) as db:
            db.execute("""UPDATE requests SET status='cancelled', cancelled=?, arguments='{}'
                          WHERE id=? AND status IN ('pending','running') AND begun IS NULL""", (self.clock(), request_id))
            row = db.execute("SELECT begun FROM requests WHERE id=?", (request_id,)).fetchone()
            return row is None or row["begun"] is None

    def wait(self, request, interrupted, notify):
        request_id = request["id"]
        deadline = time.monotonic() + TTL
        settled = False
        try:
            while not interrupted():
                with self._db() as db:
                    row = db.execute("SELECT status, result FROM requests WHERE id=?", (request_id,)).fetchone()
                if row and row["result"]:
                    settled = True
                    result = json.loads(row["result"])
                    if result["status"] == "succeeded":
                        return result["data"]
                    return {"status": result["status"], "error": result["error"]}
                remaining = min(request["expires"] - self.clock(), deadline - time.monotonic())
                if remaining <= 0:
                    return {"status": "failed", "error": "The device request expired. Check before trying again."}
                if not row or row["status"] == "cancelled":
                    break
                if notify and remaining <= TTL - ALERT_AFTER:
                    notify(self.path, request, row["status"])
                    notify = None
                time.sleep(min(0.25, remaining))
            settled = True
            if not self.cancel(request_id):
                return {"status": "failed", "error": "Stopped after the user allowed this, so it may be done. Check before trying again."}
            return {"status": "failed", "error": "The device request was cancelled."}
        finally:
            if not settled:
                self.cancel(request_id)


def _interrupted():
    from tools.context import is_interrupted
    return is_interrupted()


def register(ctx, home, notifications, interrupted=_interrupted):
    def add(operation, name, description, fields, required):
        def available():
            return Store(home()).available(operation)

        # Stay on Hermes's tool worker: Stop marks this thread, and the nested async
        # bridge can time out at 300 s before a five-minute request finishes.
        def handle(args, session_id="", **_):
            def stopped():
                return not notifications.active or interrupted()

            def waiting(path, request, status):
                notifications.write_waiting(session_id, path, request, status)

            try:
                if stopped():
                    return _encode({"status": "failed", "error": "The device request was cancelled."})
                store = Store(home())
                request = store.enqueue(operation, args)
                return _encode(store.wait(request, stopped, waiting))
            except ValueError as error:
                return _encode({"status": "failed", "error": str(error)})
            except (OSError, sqlite3.Error, ImportError):
                return _encode({"status": "failed", "error": "Device access is unavailable. Check before trying again."})

        description += APPROVAL
        schema = {"name": name, "description": description, "parameters": {
            "type": "object", "properties": {**fields, "device_id": DEVICE}, "required": required, "additionalProperties": False}}
        ctx.register_tool(name=name, toolset="moonstone", schema=schema, description=description, handler=handle, check_fn=available)

    for operation, definition in TOOLS.items():
        add(operation, *definition)
