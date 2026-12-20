"""Public run state, scoped to explicitly followed sessions. Hooks never wait for HTTP."""

import hashlib
import math
import threading
import time
import uuid


STEP_FIELDS = ("step", "steps", "stepAt")
# Fields an older relay refuses, so a 400 retries the event without them (`Delivery._activity_post`).
NEWER_FIELDS = STEP_FIELDS + ("needsYouUntil",)
STEP_INTERVAL = 10
STEP_KINDS = {
    name: kind
    for kind, names in {
        "command": "exec bash shell terminal process execcommand executecode codeexecution",
        "read": "read readfile filefetch pdf viewimage visionanalyze ls dirlist dirfetch",
        "edit": "write edit multiedit applypatch patch writefile filewrite notebookedit",
        "search": "websearch xsearch sessionssearch sessionsearch skillssearch deepresearch searchfiles grep glob find memorysearch",
        "browse": "webfetch webextract",
        "helper": "sessionsspawn subagents spawnagent delegatetask task",
        "plan": "progresscard updateplan todowrite todo",
    }.items()
    for name in names.split()
}


def step_kind(name):
    if not isinstance(name, str):
        return None
    name = name.lower()
    parts = name.split("__", 2)
    if len(parts) == 3 and parts[0] == "mcp" and parts[1]:
        name = parts[2]
    name = name.replace("_", "").replace("-", "")
    if name in ("", "message"):
        return None
    if name.startswith("browser"):
        return "browse"
    return STEP_KINDS.get(name, "tool")


def activity_registration(value):
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {"trackingID", "sessionKey", "mode", "backgrounded", "eligible", "onCard", "currentRun"}:
        raise ValueError("Invalid activity")
    tracking = value.get("trackingID")
    if not isinstance(tracking, str) or str(uuid.UUID(tracking)) != tracking.lower():
        raise ValueError("Invalid tracking identity")
    session = value.get("sessionKey")
    if not isinstance(session, str) or not session or len(session) > 1024 or any(ord(c) < 32 for c in session):
        raise ValueError("Invalid session")
    if value.get("mode") not in ("long", "manual") or type(value.get("backgrounded")) is not bool or type(value.get("eligible")) is not bool:
        raise ValueError("Invalid activity mode")
    if "onCard" in value and type(value["onCard"]) is not bool:
        raise ValueError("Invalid activity mode")
    run = value.get("currentRun")
    if "currentRun" in value:
        if (not isinstance(run, dict) or set(run) != {"id", "startedAt"}
                or not isinstance(run["id"], str) or not run["id"] or len(run["id"]) > 1024
                or type(run["startedAt"]) not in (int, float) or not math.isfinite(run["startedAt"])
                or not 0 < run["startedAt"] <= time.time() + 300):
            raise ValueError("Invalid current run")
    return {**value, "trackingID": tracking.lower()}


def activities_registration(value):
    if value is None:
        return None
    if not isinstance(value, list) or len(value) > 4:
        raise ValueError("Invalid activities")
    follows = [activity_registration(entry) for entry in value]
    if any(follow is None for follow in follows) or len({follow["trackingID"] for follow in follows}) != len(follows):
        raise ValueError("Invalid activities")
    return follows


class Activities:
    """Long mode, by time alone: a run shows once it has worked `threshold` seconds and still works
    `settle` seconds after the person left, so an ordinary turn that ends soon after gets only its
    reply's notification. A run starting more than `window` seconds after they left (a turn begun on
    another device, a later delivery) isn't one they left running."""

    def __init__(self, devices, delivery, now=time.time, timer=threading.Timer, threshold=60, settle=15, window=120, cap=8 * 3600):
        self.devices, self.delivery = devices, delivery
        self.now, self.timer, self.threshold, self.settle, self.window, self.cap = now, timer, threshold, settle, window, cap
        self.targets, self.runs, self.waits = {}, {}, {}
        self.ended_ids = {}
        self._run_seq = 0
        self._end_seq = 0
        # When Hermes stops waiting on each request that says, by request id, on the plugin's clock.
        self.deadlines = {}
        # Requests that outlive their turn (a device request, `device_requests.py`): a run that ends
        # while one waits holds its row at Needs you until the last ends.
        self.holds = set()
        # When each device was first heard away this time, by device id: a follow added or replaced
        # while it stays away doesn't start the count again.
        self.away = {}
        self.lock = threading.RLock()
        self.closed = False
        self.observing = False
        self.refresh = None

    def sync(self):
        with self.lock:
            # Dashboard-only plugin hosts write registrations but never own native run events.
            # Only a lifecycle observer starts activities; it refreshes the shared registration file.
            if not self.observing:
                return
            records = {device["id"] + "\n" + follow["trackingID"]: (device, follow)
                       for device in self.devices.all() for follow in device.get("activities", [])}
            for identity in list(self.targets):
                target = self.targets[identity]
                follow = records[identity][1] if identity in records else None
                if not follow or follow["sessionKey"] != target["follow"]["sessionKey"]:
                    self._clear(target)
                    if target["announced"]:
                        self._emit(target, "end", "stopped")
                    del self.targets[identity]
            # A worker that wasn't observing yet when the phone left hears it late: the registration
            # file was last written no later than that, so its time stands in when it's earlier.
            try:
                written = self.devices.file.stat().st_mtime
            except OSError:
                written = None
            for device in self.devices.all():
                if not any(follow["backgrounded"] for follow in device.get("activities", [])):
                    self.away.pop(device["id"], None)
                elif device["id"] not in self.away:
                    self.away[device["id"]] = min(self.now(), written) if written is not None else self.now()
            cutoff = self.now() - self.cap
            self.ended_ids = {rid: at for rid, at in self.ended_ids.items() if at > cutoff}
            sessions = {follow["sessionKey"] for _, follow in records.values()}
            self.runs = {key: run for key, run in self.runs.items()
                         if key in sessions or self.now() - run["startedAt"] < self.cap
                         or any(alias in sessions for alias in run["aliases"])}
            for identity, (device, follow) in records.items():
                if self.closed:
                    continue
                target = self.targets.setdefault(identity, {"key": identity, "device": device, "follow": follow, "run": None, "announced": False, "timers": []})
                target["device"] = device
                target["follow"] = follow
                _, run = self._run_for(follow["sessionKey"])
                # The dashboard stream and the lifecycle hooks use different turn IDs.
                # See "What could break between Hermes releases" in README.md.
                seed = follow.get("currentRun") if follow["mode"] == "manual" else None
                if seed and seed["id"] in self.ended_ids:
                    seed = None
                if seed and (run is None or (run["ended"] and run["id"] != seed["id"] and seed["startedAt"] >= run["startedAt"])):
                    run = self._run(**seed, session=follow["sessionKey"], seen=None)
                    self.runs[follow["sessionKey"]] = run
                target["run"] = run
                self._card(target, follow, run)
                self._qualify(target)
            if any(not run["ended"] and self.now() - run["startedAt"] < self.cap for run in self.runs.values()):
                self._watch()

    def _card(self, target, follow, run):
        """`onCard`: the phone already shows the follow's current run on its card. Hermes's lifecycle
        turn id differs from the app's stream id, so the hint binds, once per stream id, to the turn
        observed working as it arrives, never to a later one; with none, it binds to nothing."""
        hint = follow.get("currentRun", {}).get("id") if follow.get("onCard") and follow["mode"] == "long" else None
        if hint is None:
            target.pop("cardHint", None)
            target.pop("cardRun", None)
        elif target.get("cardHint") != hint:
            target["cardHint"] = hint
            target["cardRun"] = run if run and not run["ended"] and run["seen"] is not None and hint not in self.ended_ids else None

    def _run(self, id, startedAt, session, *, seen):
        # "seen": when the lifecycle hook arrived, on the plugin's clock.
        self._run_seq += 1
        return {"id": id, "startedAt": startedAt, "seen": seen, "seq": self._run_seq, "endedSeq": 0,
                "pending": self.waits.get(session, {}).get("ids", set()), "ended": False,
                "stepFields": {}, "callIDs": set(), "taskID": "", "aliases": set()}

    def _run_for(self, session):
        direct = self.runs.get(session)
        if direct is not None and not direct["ended"]:
            return session, direct
        active = [(key, run) for key, run in self.runs.items()
                  if not run["ended"] and session in run["aliases"]]
        if active:
            return active[0] if len(active) == 1 else (None, None)
        ended = [(key, run) for key, run in self.runs.items()
                 if run["ended"] and (key == session or session in run["aliases"])]
        if ended:
            return max(ended, key=lambda item: (item[1]["endedSeq"], item[1]["startedAt"], item[1]["seq"]))
        return None, None

    def _absorb(self, primary, primary_key, alias):
        """Collapses an alias entry for the same turn into `primary`, preserving each target's
        announced `startedAt` and cap timer."""
        other = self.runs.pop(alias, None)
        if other is None or other is primary:
            return
        primary["aliases"].update(other["aliases"] - {primary_key})
        primary["aliases"].add(alias)
        primary["callIDs"].update(other["callIDs"])
        added_waits = False
        waits = self.waits.pop(alias, None)
        if waits:
            waits["timer"].cancel()
            if waits["ids"]:
                target_waits = self._ensure_waits(primary_key)
                before = len(target_waits["ids"])
                target_waits["ids"].update(waits["ids"])
                while len(target_waits["ids"]) > 999:
                    self.deadlines.pop(target_waits["ids"].pop(), None)
                primary["pending"] = target_waits["ids"]
                added_waits = len(target_waits["ids"]) > before
        for target in self.targets.values():
            if target.get("cardRun") is other:
                target["cardRun"] = primary  # The same turn, under its other segment.
            if target["run"] is other:
                was_announced = target["announced"]
                announced_at = target.get("announcedStartedAt", other["startedAt"])
                self._clear(target)
                target["run"] = primary
                if was_announced:
                    target["announcedStartedAt"] = announced_at
                    self._arm_cap(target, announced_at)
                    if primary["pending"] and not other["pending"]:
                        self._emit_working_update(target)
                else:
                    self._qualify(target)
            elif added_waits and target["run"] is primary and target["announced"]:
                self._emit_working_update(target)

    def start(self, session, identity, task_id="", alternates=()):
        if not session or not identity:
            return
        if self.devices is None:
            return
        with self.lock:
            self.observing = True
        self.sync()
        with self.lock:
            if self.closed:
                return
            keys = list(dict.fromkeys(key for key in (session, *alternates) if key))
            aliases = set(keys)
            existing = next((run_key for key in keys
                             for run_key, run in (self._run_for(key),)
                             if run_key is not None and run["id"] == identity), None)
            if existing is not None:
                session = existing
            else:
                session = (next((key for key in keys if any(t["follow"]["sessionKey"] == key for t in self.targets.values())), None)
                           or keys[0])
            previous = self.runs.get(session)
            if previous and previous["id"] == identity:
                # Collapse any duplicate manual seed stored under an alias so terminal matching stays unique,
                # preserving each target's announced `startedAt` and re-arming its cap timer against `previous`.
                for alias in aliases:
                    if alias != session and alias in self.runs and self.runs[alias]["id"] == identity:
                        self._absorb(previous, session, alias)
                previous["aliases"].update(aliases - {session})
                if task_id:
                    previous["taskID"] = task_id
                if previous["seen"] is None and not previous["ended"]:
                    previous["seen"] = self.now()
                    for target in self.targets.values():
                        if target["run"] is previous:
                            self._qualify(target)
                return
            # An earlier turn of this chat still holding its row for a device request, under this key
            # or, after a compression, the segment it began on: it ends as it ended, and the new run
            # takes over what it waits on.
            held = {id(run): (key, run) for key, run in self.runs.items()
                    if "held" in run and not run["ended"] and (key in aliases or key == session or run["aliases"] & aliases)}
            phases = {}
            for key, run in held.values():
                phases[id(run)] = self._retire(run, run.pop("held"))
                waits = self.waits.pop(key, None) if key != session else None
                if waits:
                    waits["timer"].cancel()
                    self._ensure_waits(session)["ids"].update(waits["ids"])
            if previous and id(previous) not in held:
                self._forget_waits(session)
            for alias in aliases:
                if alias != session and alias in self.runs and (self.runs[alias]["ended"] or self.runs[alias]["id"] == identity):
                    self.runs.pop(alias, None)
            if len(self.runs) >= 256 and session not in self.runs:
                # Bound unrelated observer state; evict unfollowed ended runs first so finished runs never starve active ones.
                followed = {t["follow"]["sessionKey"] for t in self.targets.values()}
                discard = (next((key for key, run in self.runs.items()
                                 if run["ended"] and key not in followed and not (run["aliases"] & followed)), None)
                           or next((key for key, run in self.runs.items()
                                    if key not in followed and not (run["aliases"] & followed)), None))
                if discard is not None:
                    self.runs.pop(discard)
                else:
                    return
            started_at = self.now()
            run = self.runs[session] = self._run(identity, started_at, session, seen=started_at)
            run["taskID"] = task_id
            run["aliases"].update(aliases - {session})
            self._watch()
            for target in self.targets.values():
                if target["follow"]["sessionKey"] not in aliases:
                    if id(target["run"]) in phases:
                        # A row following the segment the held turn began on: it ends with that turn.
                        self._clear(target)
                        if target["announced"]:
                            self._emit(target, "end", phases[id(target["run"])])
                        target["announced"] = False
                        target.pop("announcedStartedAt", None)
                    continue
                self._clear(target)
                if target["announced"]:
                    self._emit(target, "end", phases.get(id(target["run"]), "stopped"))
                target.pop("announcedStartedAt", None)
                target.update(run=run, announced=False)
                self._qualify(target)

    def tool(self, session, identity, name, call_id, task_id=""):
        kind = step_kind(name)
        if kind is None:
            return
        with self.lock:
            run_key, run = self._run_for(session)
            if (run is None or run["ended"] or run["seen"] is None) and task_id:
                # Compression can rotate the session ID without changing the native turn or task,
                # even when a manual follow already seeded the rotated segment before its first tool call.
                matches = [(key, active) for key, active in self.runs.items()
                           if not active["ended"] and active["seen"] is not None
                           and active["id"] == identity and active["taskID"] == task_id]
                if len(matches) == 1:
                    match_key, matched = matches[0]
                    if (run is not None and not run["ended"] and run is not matched
                            and run["id"] == identity and run_key == session and self.runs.get(session) is run):
                        self._absorb(matched, match_key, session)
                    run = matched
                    if session != match_key:
                        run["aliases"].add(session)
            now = self.now()
            if not run or run["id"] != identity or run["ended"] or now - run["startedAt"] >= self.cap:
                return
            if call_id:
                if call_id in run["callIDs"]:
                    return
                run["callIDs"].add(call_id)
            fields = run["stepFields"]
            # A seeded start can be ahead of the gateway clock by the phone's clock skew.
            fields.update(step=kind, steps=min(999, fields.get("steps", 0) + 1), stepAt=max(now, run["startedAt"]))
            for target in self.targets.values():
                if target["run"] is run and target["announced"]:
                    self._queue_step(target)

    def _queue_step(self, target):
        if "stepTimer" in target:
            return
        delay = target["lastEventAt"] + STEP_INTERVAL - self.now()
        if delay <= 0:
            self._emit_working_update(target, step_only=True)
            return

        def fire():
            with self.lock:
                if target.get("stepTimer") is not timer:
                    return
                self._emit_working_update(target, step_only=True)

        timer = self.timer(delay, fire)
        timer.daemon = True
        target["stepTimer"] = timer
        timer.start()

    def _watch(self):
        if self.refresh is not None or self.closed:
            return
        def refresh():
            with self.lock:
                self.refresh = None
                if self.closed:
                    return
            try:
                self.sync()
            except (OSError, ValueError):
                pass  # Registration storage failures must not affect a turn.
            with self.lock:
                if any(not run["ended"] and self.now() - run["startedAt"] < self.cap for run in self.runs.values()):
                    self._watch()
        self.refresh = self.timer(1, refresh)
        self.refresh.daemon = True
        self.refresh.start()

    def human(self, session, request, resolved=False, wait=None, alternates=(), hold=False):
        """A request waiting on the person, or its end. `wait`: the seconds Hermes gives it before it
        goes ahead without an answer, which the row counts down (`needsYouUntil`). `hold`: it outlives
        the turn, whose end then waits for it (`_hold`)."""
        if self.devices is None:
            return
        self.sync()
        with self.lock:
            if self.closed or not request:
                return
            if not resolved:
                keys = list(dict.fromkeys(key for key in (session, *alternates) if key))
                matched = next((run_key for key in keys
                                for run_key, run in (self._run_for(key),)
                                if run_key is not None and not run["ended"]), None)
                session = (matched
                           or next((key for key in keys if any(target["follow"]["sessionKey"] == key for target in self.targets.values())), None)
                           or (keys[0] if keys else ""))
            changed = set()
            if resolved:
                self.deadlines.pop(request, None)
                self.holds.discard(request)
                for key, waits in list(self.waits.items()):
                    if request in waits["ids"]:
                        waits["ids"].remove(request)
                        changed.add(key)
                        if not waits["ids"]:
                            self._forget_waits(key)
            elif session:
                waits = self._ensure_waits(session)
                waits["ids"].add(request)
                if hold:
                    self.holds.add(request)
                if wait:
                    self.deadlines[request] = self.now() + wait
                if len(waits["ids"]) > 999:
                    self.deadlines.pop(waits["ids"].pop(), None)
                changed.add(session)
            changed_runs, released = [], []
            for key in changed:
                run = self.runs.get(key)
                if run and not run["ended"]:
                    run["pending"] = self.waits.get(key, {}).get("ids", set())
                    if "held" in run and not run["pending"] & self.holds:
                        released.append((key, run))
                    else:
                        changed_runs.append(run)
            for key, run in released:
                self._finish(key, run, run["held"])
            for target in self.targets.values():
                if not target["run"] or target["run"]["ended"]:
                    continue
                if target["follow"]["sessionKey"] not in changed and not any(target["run"] is run for run in changed_runs):
                    continue
                if target["announced"]:
                    self._emit_working_update(target)
                else:
                    self._qualify(target)

    def refresh_deadline(self, request, wait):
        """Extends a waiting request's deadline when Hermes opens another prompt card for it."""
        if self.devices is None or not request or not wait:
            return
        with self.lock:
            if self.closed or not any(request in waits["ids"] for waits in self.waits.values()):
                return
            self.deadlines[request] = self.now() + wait
            for target in self.targets.values():
                run = target["run"]
                if run and not run["ended"] and target["announced"] and request in run["pending"]:
                    self._emit_working_update(target)

    def end(self, session, identity, phase):
        if self.devices is None:
            return
        self.sync()
        with self.lock:
            # Compression rotates agent.session_id mid-turn. Native turn identity is stable;
            # match one unique observed run, plus any unobserved manual seed on the terminal segment itself.
            matches = [(key, run) for key, run in self.runs.items() if run["id"] == identity]
            observed = [(key, run) for key, run in matches if run["seen"] is not None]
            if len(observed) > 1 or (not observed and len(matches) > 1):
                return
            if not matches:
                self._forget_waits(session)
                return
            if len(matches) > 1:
                extras = [(key, run) for key, run in matches if run["seen"] is None]
                if any(key != session for key, _ in extras):
                    return
                ending = observed + extras
            else:
                ending = matches
            for matched_session, run in ending:
                if session and session != matched_session:
                    run["aliases"].add(session)
                if run["ended"] or not self._hold(matched_session, run, phase):
                    self._finish(matched_session, run, phase)

    def _hold(self, session, run, phase):
        """A run ending while a request that outlives it waits: its row stays at Needs you, counting
        down to that request, and ends as `phase` once the last such request ends (`human`). What
        else waited (a question, an approval) ended with the turn."""
        waits = self.waits.get(session)
        held = waits["ids"] & self.holds if waits else set()
        if not held:
            return False
        dropped = waits["ids"] - held
        for request in dropped:
            self.deadlines.pop(request, None)
        waits["ids"].intersection_update(held)
        run["pending"] = waits["ids"]
        run["held"] = phase
        run["stepFields"] = {}
        if dropped:
            for target in self.targets.values():
                if target["run"] is run and target["announced"]:
                    self._emit_working_update(target)
        return True

    def _finish(self, session, run, phase):
        run.pop("held", None)
        self._forget_waits(session)
        if run["ended"]:
            return
        self._retire(run, phase)
        for target in self.targets.values():
            if target["run"] is run:
                self._clear(target)
                if target["announced"]:
                    self._emit(target, "end", phase)
                target["announced"] = False
                target.pop("announcedStartedAt", None)

    def _retire(self, run, phase):
        """Marks `run` ended, for `_finish` and a new run taking a held one's place; returns `phase`."""
        run["ended"] = True
        self._end_seq += 1
        run["endedSeq"] = self._end_seq
        self.ended_ids.pop(run["id"], None)
        self.ended_ids[run["id"]] = self.now()
        if len(self.ended_ids) > 512:
            self.ended_ids.pop(next(iter(self.ended_ids)))
        run["callIDs"].clear()
        return phase

    def _later(self, target, delay, callback):
        run = target["run"]
        def fire():
            with self.lock:
                if self.closed or self.targets.get(target["key"]) is not target or target["run"] is not run:
                    return
                callback()
        timer = self.timer(max(0, delay), fire)
        timer.daemon = True
        target["timers"].append(timer)
        timer.start()

    def _qualify(self, target):
        run, follow = target["run"], target["follow"]
        if self.closed or not run or run["ended"] or target["announced"]:
            return
        self._clear(target)
        age = self.now() - run["startedAt"]
        if age >= self.cap:
            return
        manual = follow["mode"] == "manual" and follow.get("currentRun", {}).get("id") == run["id"]
        if follow["mode"] == "manual" and not manual:
            return
        if not manual and (run["seen"] is None or not follow["backgrounded"]):
            return
        # The phone already shows this observed turn on its card: it moves now, while the person is away.
        if not manual and target.get("cardRun") is not run:
            away_at = self.away.get(target["device"]["id"], self.now())
            if run["seen"] > away_at + self.window:
                return
            remaining = max(self.threshold - age, self.settle - (self.now() - away_at))
            if remaining > 0:
                self._later(target, remaining, lambda: self._qualify(target))
                return
        self._emit(target, "start", "needsYou" if run["pending"] else "working")
        target["announced"] = True
        self._arm_cap(target, run["startedAt"])

    def _arm_cap(self, target, started_at):
        def cap():
            if target["announced"]:
                self._emit(target, "end", "stillWorking")
                target["announced"] = False
                target.pop("announcedStartedAt", None)
                self._clear(target)
        self._later(target, self.cap - (self.now() - started_at), cap)

    def _emit_working_update(self, target, step_only=False):
        self._emit(target, "update", "needsYou" if target["run"]["pending"] else "working", step_only)

    def _emit(self, target, event, phase, step_only=False):
        self._cancel_step(target)
        run, device = target["run"], target["device"]
        if event == "start":
            target["announcedStartedAt"] = run["startedAt"]
        started_at = run["startedAt"] if event == "start" else target.get("announcedStartedAt", run["startedAt"])
        message = {"v": 1, "trackingID": target["follow"]["trackingID"],
                   "runID": hashlib.sha256(run["id"].encode()).hexdigest(), "seq": self.devices.next_seq(),
                   "event": event, "startedAt": started_at, "phase": phase,
                   "needsYou": min(999, len(run["pending"])) if phase == "needsYou" else 0}
        until = [self.deadlines[request] for request in run["pending"] if request in self.deadlines] if phase == "needsYou" else []
        if until:
            # The soonest a waiting request is given up on: the card counts down to it.
            message["needsYouUntil"] = math.ceil(min(until))
        if event == "end":
            # Never before the start, which the relay refuses: a start the phone seeded runs on its clock.
            message["endedAt"] = max(self.now(), started_at)
        elif run["stepFields"]:
            message.update(run["stepFields"], stepAt=max(run["stepFields"]["stepAt"], started_at))
        target["lastEventAt"] = self.now()
        if step_only:
            # A step alone waits behind alerts and phase changes, never takes their room.
            self.delivery.submit_activity(device, message, step_only=True)
        else:
            self.delivery.submit_activity(device, message)

    def _ensure_waits(self, session):
        waits = self.waits.get(session)
        if waits is None:
            if len(self.waits) >= 256:
                self._forget_waits(next(iter(self.waits)))
            ids = set()
            def expire():
                with self.lock:
                    if self.waits.get(session, {}).get("ids") is ids:
                        self._forget_waits(session)
            timer = self.timer(self.cap, expire)
            timer.daemon = True
            waits = self.waits[session] = {"ids": ids, "timer": timer}
            timer.start()
        return waits

    def _forget_waits(self, session):
        waits = self.waits.pop(session, None)
        if waits:
            waits["timer"].cancel()
            for request in waits["ids"]:
                self.deadlines.pop(request, None)
                self.holds.discard(request)
        # A run held for what it waited on has nothing left to hold it.
        run = self.runs.get(session)
        if run is not None and not run["ended"] and "held" in run:
            self._finish(session, run, run["held"])
            waits["ids"].clear()

    @staticmethod
    def _cancel_step(target):
        timer = target.pop("stepTimer", None)
        if timer is not None:
            timer.cancel()

    def _clear(self, target):
        self._cancel_step(target)
        for timer in target["timers"]:
            timer.cancel()
        target["timers"].clear()

    def close(self):
        with self.lock:
            self.closed = True
            if self.refresh is not None:
                self.refresh.cancel()
                self.refresh = None
            for target in self.targets.values():
                self._clear(target)
            self.targets.clear()
            self.runs.clear()
            self.ended_ids.clear()
            self.away.clear()
            for key in list(self.waits):
                self._forget_waits(key)
