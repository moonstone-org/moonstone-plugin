"""Unit tests for Hermes Group Room notifications and `bot_room` hook suppression (`plugins/hermes/rooms.py`)."""

import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
if "moonstone_test_plugin" not in sys.modules:
    SPEC = importlib.util.spec_from_file_location(
        "moonstone_test_plugin",
        ROOT / "__init__.py",
        submodule_search_locations=[str(ROOT)],
    )
    plugin = importlib.util.module_from_spec(SPEC)
    sys.modules[SPEC.name] = plugin
    SPEC.loader.exec_module(plugin)
else:
    plugin = sys.modules["moonstone_test_plugin"]

from moonstone_test_plugin.delivery import Devices, for_device, registration
from moonstone_test_plugin import rooms as rooms_mod
from moonstone_test_plugin.rooms import RoomAlert, RoomWatcher, is_room_session
try:
    from test.test_notifications import recipient
except ImportError:
    from test_notifications import recipient


def _create_shared_db(root: Path, filename: str = "shared-state.db") -> Path:
    db = root / filename
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(
            """CREATE TABLE hosted_rooms (
                room_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                members_json TEXT NOT NULL,
                authority_gateway_id TEXT NOT NULL,
                authority_epoch INTEGER NOT NULL DEFAULT 1,
                next_seq INTEGER NOT NULL DEFAULT 1,
                event_bytes INTEGER NOT NULL DEFAULT 0,
                revision INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                disbanded_at REAL
            )"""
        )
        conn.execute(
            """CREATE TABLE hosted_room_events (
                room_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                event_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                actor_json TEXT NOT NULL,
                authority_epoch INTEGER,
                payload_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (room_id, seq)
            )"""
        )
        conn.commit()
    finally:
        conn.close()
    return db


def _insert_room(db: Path, room_id: str, name: str, members: list[dict], next_seq: int = 1):
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(
            "INSERT OR REPLACE INTO hosted_rooms "
            "(room_id, name, members_json, authority_gateway_id, next_seq, created_at, updated_at) "
            "VALUES (?, ?, ?, 'gw-1', ?, 100.0, 100.0)",
            (room_id, name, json.dumps(members), next_seq),
        )
        conn.commit()
    finally:
        conn.close()


def _append_event(db: Path, room_id: str, seq: int, event_id: str, kind: str, actor: dict, payload: dict):
    conn = sqlite3.connect(str(db))
    try:
        # One write per event, as Hermes makes them, but none waits for the disk: a long room took 8 s on Windows.
        conn.execute("PRAGMA synchronous = OFF")
        conn.execute(
            "INSERT INTO hosted_room_events "
            "(room_id, seq, event_id, kind, actor_json, authority_epoch, payload_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
            (room_id, seq, event_id, kind, json.dumps(actor), json.dumps(payload), 100.0 + seq),
        )
        conn.execute(
            "UPDATE hosted_rooms SET next_seq = MAX(next_seq, ?), updated_at = ? WHERE room_id = ?",
            (seq + 1, 100.0 + seq, room_id),
        )
        conn.commit()
    finally:
        conn.close()


class RoomRegistrationAndMuteTests(unittest.TestCase):
    def test_rooms_preference_is_optional_and_validated(self):
        _, device = recipient()
        self.assertNotIn("rooms", registration(device))
        self.assertIs(registration(dict(device, rooms=True))["rooms"], True)
        self.assertIs(registration(dict(device, rooms=False))["rooms"], False)
        for invalid in (None, 1, "true", []):
            with self.assertRaises(ValueError):
                registration(dict(device, rooms=invalid))

    def test_muted_room_key_accepted_and_turns_room_alert_into_refresh(self):
        _, base = recipient()
        device = registration(dict(base, rooms=True, muted={"hermes-room-room-1": 0}))
        self.assertEqual(device["muted"], {"hermes-room-room-1": 0})

        alert = {
            "v": 2,
            "kind": "room",
            "agentId": "writer",
            "sessionKey": "hermes-room-room-1",
            "roomId": "room-1",
            "title": "Moon Dinner Toast",
            "body": "Writer: Here's to friends who stay close.",
        }
        muted_out = for_device(alert, device, now=1_700_000_000_000)
        self.assertEqual(muted_out["kind"], "refresh")
        self.assertEqual(muted_out["sessionKey"], "hermes-room-room-1")

        unmuted_device = registration(dict(base, rooms=True))
        self.assertEqual(for_device(alert, unmuted_device), alert)


class BotRoomHookSuppressionTests(unittest.TestCase):
    def test_local_approval_uses_the_turn_surface_without_muting_the_next_chat(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = SimpleNamespace(profile_name="writer", current_cron_execution=lambda: None,
                                  session_surface=lambda: "bot_room")
            notifications = plugin.Notifications(ctx, Devices(Path(tmp)))
            self.addCleanup(notifications.close)
            sent, wakes = [], []
            notifications.delivery.submit = sent.append
            notifications.rooms = SimpleNamespace(note_activity=lambda kind: wakes.append(kind), close=lambda: None)

            def request(session, request_id):
                notifications.human(kind="approval", request_id=request_id, platform="local",
                                    session_id=session, session_key=f"agent:writer:local:dm:{session}",
                                    prompt="echo hello")

            notifications.activities.start = lambda *a, **k: self.fail("A hidden turn started a Live Activity")
            member = dict(session_id="local-member", platform="local", session_key="agent:writer:local:dm:local-member")
            notifications.started(turn_id="t1", **member)
            self.assertIsNone(plugin.reply_kind(ctx, "local-member", "local"))
            request("local-member", "room-command")
            notifications.ended(turn_id="t1", completed=True, **member)
            self.assertEqual(sent, [])
            self.assertEqual(wakes, ["request.opened", ""])

            ctx.session_surface = lambda: "desktop"
            request("local-chat", "chat-command")
            self.assertEqual([alert["approvalId"] for alert in sent], ["hermes:chat-command"])

    def test_bot_room_turns_are_ignored_by_regular_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            devices = Devices(home)
            ctx = SimpleNamespace(profile_name="default", current_cron_execution=lambda: None)
            notifications = plugin.Notifications(ctx, devices)
            submitted = []
            notifications.delivery.submit = submitted.append
            activities_started = []
            notifications.activities.start = lambda *a, **k: activities_started.append((a, k))
            wakes = []
            notifications.rooms = SimpleNamespace(
                note_activity=lambda kind="": wakes.append(kind),
                close=lambda: None,
            )
            try:
                self.assertTrue(is_room_session("bot_room"))
                self.assertTrue(is_room_session("", session_key="agent:default:bot_room:abc"))
                self.assertIsNone(plugin.reply_kind(ctx, "hidden-1", "bot_room"))

                notifications.started(session_id="hidden-1", turn_id="t1", platform="bot_room")
                notifications.capture(session_id="hidden-1", turn_id="t1", assistant_response="hi", platform="bot_room")
                notifications.ended(session_id="hidden-1", turn_id="t1", completed=True, platform="bot_room")
                notifications.human(
                    kind="approval",
                    request_id="req-99",
                    session_id="hidden-1",
                    prompt="rm -rf /tmp/foo",
                    platform="bot_room",
                )

                self.assertEqual(activities_started, [])
                self.assertEqual(submitted, [])
                self.assertEqual(wakes, ["", "request.opened"])

                status = notifications.status()
                self.assertEqual(status["version"], "0.25.2")
                self.assertEqual(status["groupRooms"], 1)
            finally:
                notifications.close()


class RoomWatcherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.home_a = self.root / "profiles" / "research"
        self.home_b = self.root / "profiles" / "writer"
        self.home_a.mkdir(parents=True)
        self.home_b.mkdir(parents=True)
        self.db = _create_shared_db(self.root)
        self.members = [
            {"member_id": "research", "profile": "research", "handle": "research", "display_name": "Research",
             "target": {"kind": "local", "profile": "research"}},
            {"member_id": "writer", "profile": "writer", "handle": "writer", "display_name": "Writer",
             "target": {"kind": "local", "profile": "writer"}},
        ]
        self.devices_a = Devices(self.home_a, sequence_home=self.root)
        self.devices_b = Devices(self.home_b, sequence_home=self.root)
        _, base = recipient("http://127.0.0.1:9")
        self.rooms_device = dict(base, id="dev-rooms", forwarder="http://127.0.0.1:9/v1/forward/dev-rooms", rooms=True)
        self.legacy_device = dict(base, id="dev-legacy", forwarder="http://127.0.0.1:9/v1/forward/dev-legacy")
        self.devices_a.change(device=self.rooms_device)
        self.devices_a.change(device=self.legacy_device)
        self.devices_b.change(device=self.rooms_device)

    def tearDown(self):
        self.temp.cleanup()

    def test_seeds_existing_events_collapses_discussion_and_dedups_across_profiles(self):
        _insert_room(self.db, "room-1", "Moon Dinner Toast", self.members, next_seq=3)
        _append_event(self.db, "room-1", 1, "u0", "message.user", {"kind": "user", "id": "desktop"}, {"text": "old"})
        _append_event(self.db, "room-1", 2, "a0", "room.activity", {"kind": "gateway", "id": "gw-1"},
                      {"status": "settled", "reason_code": "completed", "discussion_event_id": "u0"})

        sent_a, sent_b = [], []
        sig = [1]
        watcher_a = RoomWatcher(
            self.root, self.home_a, "research", self.devices_a,
            lambda d, a: sent_a.append((d["id"], a)),
            start_worker=False, approval_reader=lambda _: [], signature=lambda _: sig[0],
        )
        watcher_b = RoomWatcher(
            self.root, self.home_b, "writer", self.devices_b,
            lambda d, a: sent_b.append((d["id"], a)),
            start_worker=False, approval_reader=lambda _: [], signature=lambda _: sig[0],
        )

        # First boot seeds seq 2 without alerting.
        self.assertEqual(watcher_a.scan(force=True), 0)
        self.assertEqual(watcher_b.scan(force=True), 0)
        self.assertEqual(sent_a, [])
        self.assertEqual(sent_b, [])

        # New discussion: 2 agent replies followed by `room.activity settled` -> 1 collapsed push, deduped across profiles.
        _append_event(self.db, "room-1", 3, "u1", "message.user", {"kind": "user", "id": "desktop"},
                      {"thread_id": "main", "text": "Toast please"})
        _append_event(self.db, "room-1", 4, "m1", "message.member",
                      {"kind": "member", "id": "research", "profile": "research", "display_name": "Research"},
                      {"discussion_event_id": "u1", "member_id": "research", "text": "Fact 1 and Fact 2. @writer go!"})
        _append_event(self.db, "room-1", 5, "m2", "message.member",
                      {"kind": "member", "id": "writer", "profile": "writer", "display_name": "Writer"},
                      {"discussion_event_id": "u1", "member_id": "writer", "text": "Here's to the Moon!"})
        _append_event(self.db, "room-1", 6, "a1", "room.activity", {"kind": "gateway", "id": "gw-1"},
                      {"status": "settled", "reason_code": "completed", "discussion_event_id": "u1"})

        sig[0] = 2
        self.assertEqual(watcher_a.scan(), 1)
        # Second profile sees the same event but claims 0 for dev-rooms because watcher_a already claimed it.
        self.assertEqual(watcher_b.scan(), 0)
        self.assertEqual(len(sent_a), 1)
        self.assertEqual(sent_b, [])
        dev_id, alert = sent_a[0]
        self.assertEqual(dev_id, "dev-rooms")
        self.assertEqual(alert["kind"], "room")
        self.assertEqual(alert["sessionKey"], "hermes-room-room-1")
        self.assertEqual(alert["roomId"], "room-1")
        self.assertEqual(alert["title"], "Moon Dinner Toast")
        self.assertEqual(alert["body"], "Writer: Here's to the Moon!")

        # Silent round emits no alert.
        _append_event(self.db, "room-1", 7, "a2", "room.activity", {"kind": "gateway", "id": "gw-1"},
                      {"status": "settled", "reason_code": "silent_round", "discussion_event_id": "u2"})
        sig[0] = 3
        self.assertEqual(watcher_a.scan(), 0)

        # Bounded pause emits pause alert.
        _append_event(self.db, "room-1", 8, "a3", "room.activity", {"kind": "gateway", "id": "gw-1"},
                      {"status": "bounded", "reason_code": "max_messages", "discussion_event_id": "u1"})
        sig[0] = 4
        self.assertEqual(watcher_a.scan(), 1)
        self.assertIn("Paused after 2 messages", sent_a[-1][1]["body"])

    def test_live_room_approval_alerts_once_with_exact_approval_id(self):
        _insert_room(self.db, "room-2", "Lab Room", self.members, next_seq=1)
        sent = []
        approvals = []
        sig = [1]
        watcher = RoomWatcher(
            self.root, self.home_a, "research", self.devices_a,
            lambda d, a: sent.append((d["id"], a)),
            start_worker=False,
            approval_reader=lambda _: list(approvals),
            signature=lambda _: sig[0],
        )
        self.assertEqual(watcher.scan(force=True), 0)

        approvals.append(RoomAlert(
            claim_key="room-approval:room-2:req-7:2",
            room_id="room-2",
            kind="approval",
            title="Research in Lab Room",
            body="ls -la",
            agent_id="research",
            approval_id="hermes-room:room-2:req-7:2",
        ))
        sig[0] = 2
        self.assertEqual(watcher.scan(), 1)
        sig[0] = 3
        self.assertEqual(watcher.scan(), 0)
        self.assertEqual(len(sent), 1)
        _, alert = sent[0]
        self.assertEqual(alert["kind"], "approval")
        self.assertEqual(alert["sessionKey"], "hermes-room-room-2")
        self.assertEqual(alert["approvalId"], "hermes-room:room-2:req-7:2")
        self.assertEqual(alert["body"], "ls -la")

    def test_sibling_owned_room_alerts_only_its_current_members(self):
        owner = self.root / "profiles" / "editor"
        owner.mkdir()
        db = _create_shared_db(owner, filename="state.db")
        _insert_room(db, "shared", "Bookshop", self.members)
        _insert_room(db, "private", "Unrelated", self.members[:1])
        sent = []
        watcher = RoomWatcher(self.root, self.home_b, "writer", self.devices_b,
                              lambda device, alert: sent.append(alert["roomId"]),
                              start_worker=False, approval_reader=lambda _: [])
        self.assertEqual(watcher.scan(force=True), 0)
        for rid in ("private", "shared"):
            _append_event(db, rid, 1, "m-" + rid, "message.member", {"kind": "member", "id": "research"},
                          {"discussion_event_id": "u1", "member_id": "research", "text": "Draft"})
            _append_event(db, rid, 2, "a-" + rid, "room.activity", {"kind": "gateway", "id": "gw"},
                          {"status": "settled", "discussion_event_id": "u1"})
        watcher.scan()
        self.assertEqual(sent, ["shared"])
        self.assertEqual(set(rooms_mod._read_active_rooms_info(self.root, "writer", self.home_b)), {"shared"})

    def test_reads_gateway_webapp_state_db_and_per_profile_cursors_and_nested_approval(self):
        # Gateway Webapp stores hosted_rooms in `<root>/state.db` rather than `shared-state.db`.
        self.db.unlink()
        webapp_db = _create_shared_db(self.root, filename="state.db")

        # Device B is registered ONLY in writer, not research; research scanning first must not starve writer.
        _, dev_writer_only = recipient("http://127.0.0.1:9")
        dev_writer_only["id"] = "dev-writer-only"
        dev_writer_only["forwarder"] = "http://127.0.0.1:9/v1/forward/dev-writer-only"
        dev_writer_only["rooms"] = True
        self.devices_b.change(device=dev_writer_only)

        _insert_room(webapp_db, "room-web", "Webapp Room", self.members, next_seq=1)
        sent_a, sent_b = [], []
        sig = [1]
        watcher_a = RoomWatcher(
            self.root, self.home_a, "research", self.devices_a,
            lambda d, a: sent_a.append((d["id"], a)),
            start_worker=False, approval_reader=lambda _: [], signature=lambda _: sig[0],
        )
        watcher_b = RoomWatcher(
            self.root, self.home_b, "writer", self.devices_b,
            lambda d, a: sent_b.append((d["id"], a)),
            start_worker=False, approval_reader=lambda _: [], signature=lambda _: sig[0],
        )
        self.assertEqual(watcher_a.scan(force=True), 0)
        self.assertEqual(watcher_b.scan(force=True), 0)

        _append_event(webapp_db, "room-web", 1, "m1", "message.member",
                      {"kind": "member", "id": "writer", "profile": "writer", "display_name": "Writer"},
                      {"discussion_event_id": "u1", "member_id": "writer", "text": "Toast ready."})
        _append_event(webapp_db, "room-web", 2, "a1", "room.activity", {"kind": "gateway", "id": "gw-1"},
                      {"status": "settled", "reason_code": "completed", "discussion_event_id": "u1"})

        sig[0] = 2
        self.assertEqual(watcher_a.scan(), 1)
        self.assertEqual([d for d, _ in sent_a], ["dev-rooms"])
        # Writer watcher still sees seq 1..2 with its own cursor and alerts dev-writer-only (and skips dev-rooms).
        self.assertEqual(watcher_b.scan(), 1)
        self.assertEqual([d for d, _ in sent_b], ["dev-writer-only"])

        # Nested `approval` object in Hermes v1.0.4 pending_actions parses request_id and command.
        class _FakeService:
            def status(self, rid):
                if rid != "room-web":
                    return {}
                return {
                    "pending_actions": [
                        {
                            "kind": "approval",
                            "member_id": "writer",
                            "execution_generation": 4,
                            "approval": {
                                "request_id": "req-nested",
                                "command": "rm -rf /tmp/scratch",
                            },
                        }
                    ]
                }

        orig = rooms_mod._live_services
        rooms_mod._live_services = lambda: [_FakeService()]
        try:
            found = rooms_mod._read_live_room_approvals({"room-web": {"name": "Webapp Room", "members": self.members}})
        finally:
            rooms_mod._live_services = orig
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].approval_id, "hermes-room:room-web:req-nested:4")
        self.assertEqual(found[0].body, "rm -rf /tmp/scratch")

    def test_live_approvals_signature_detects_action_and_v0227_fallback(self):
        class _V104Service:
            def live_status_sig(self):
                return {
                    "": (True,),
                    "room-a": (
                        ("action", "writer", "[('kind', 'approval')]"),
                        ("route", "writer", "ready"),
                    ),
                }

        class _V0227Service:
            def __init__(self):
                self._pending_actions = {
                    ("room-b", "research"): {"kind": "approval", "request_id": "req-legacy", "command": "ls"}
                }

        orig = rooms_mod._live_services
        rooms_mod._live_services = lambda: [_V104Service(), _V0227Service()]
        try:
            sig = rooms_mod._live_approvals_signature()
        finally:
            rooms_mod._live_services = orig
        room_ids = [rid for rid, _ in sig]
        self.assertIn("room-a", room_ids)
        self.assertIn("room-b", room_ids)

    def test_scan_live_approvals_runs_without_watcher_lock_and_dedupes(self):
        _insert_room(self.db, "room-lock", "Locked Room", self.members, next_seq=1)
        sent = []
        approval = RoomAlert(
            claim_key="room-approval:room-lock:req-42:1",
            room_id="room-lock",
            kind="approval",
            title="Research in Locked Room",
            body="git status",
            agent_id="research",
            approval_id="hermes-room:room-lock:req-42:1",
        )
        # Hold the watcher lock with a dashboard-only watcher on the same profile home.
        holder = RoomWatcher(
            self.root, self.home_a, "research", self.devices_a,
            lambda d, a: None,
            start_worker=False,
        )
        self.assertTrue(holder._acquire_watcher_lock())
        try:
            gateway_watcher = RoomWatcher(
                self.root, self.home_a, "research", self.devices_a,
                lambda d, a: sent.append((d["id"], a)),
                start_worker=False,
                approval_reader=lambda info: [approval] if "room-lock" in info else [],
            )
            self.assertFalse(gateway_watcher._acquire_watcher_lock())
            self.assertEqual(gateway_watcher.scan_live_approvals(force=True), 1)
            # Second scan does not double-alert.
            self.assertEqual(gateway_watcher.scan_live_approvals(force=True), 0)
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][1]["approvalId"], "hermes-room:room-lock:req-42:1")
        finally:
            holder._release_watcher_lock()

    def test_locked_db_does_not_seed_and_large_backlog_drains_completely(self):
        _insert_room(self.db, "room-big", "Big Room", self.members, next_seq=1)
        sent = []
        sig = [1]

        # Simulate a transiently busy DB on the very first scan: must NOT mark seeded or freeze sig.
        def _busy_reader(_root, _profile, _cursors):
            raise sqlite3.OperationalError("database is locked")

        watcher = RoomWatcher(
            self.root, self.home_a, "research", self.devices_a,
            lambda d, a: sent.append((d["id"], a)),
            start_worker=False,
            reader=_busy_reader,
            approval_reader=lambda _: [],
            signature=lambda _: sig[0],
        )
        self.assertEqual(watcher.scan(force=True), 0)
        self.assertIsNone(watcher._last_sig)

        # Now restore the real reader; first clean scan seeds at seq 0 (no alert).
        watcher._reader = rooms_mod._read_rooms_and_events
        self.assertEqual(watcher.scan(), 0)

        # Append >200 events with an EARLY settled discussion at seq 2, followed by 50+ later member
        # replies and a SECOND settled discussion at seq 230: BOTH discussions must alert cleanly.
        _append_event(self.db, "room-big", 1, "m-1", "message.member",
                      {"kind": "member", "id": "research", "profile": "research", "display_name": "Research"},
                      {"discussion_event_id": "u-early", "member_id": "research", "text": "Early backlog reply."})
        _append_event(self.db, "room-big", 2, "a-2", "room.activity",
                      {"kind": "gateway", "id": "gw-1"},
                      {"status": "settled", "reason_code": "silent_round", "discussion_event_id": "u-early"})
        for seq in range(3, 180):
            _append_event(self.db, "room-big", seq, f"n-{seq}", "room.routed",
                          {"kind": "gateway", "id": "gw-1"}, {"member_ids": ["writer"]})
        for seq in range(180, 229):
            _append_event(self.db, "room-big", seq, f"m-{seq}", "message.member",
                          {"kind": "member", "id": "writer", "profile": "writer", "display_name": "Writer"},
                          {"discussion_event_id": "u-big", "member_id": "writer", "text": f"Intermediate {seq}"})
        _append_event(self.db, "room-big", 229, "m-229", "message.member",
                      {"kind": "member", "id": "writer", "profile": "writer", "display_name": "Writer"},
                      {"discussion_event_id": "u-big", "member_id": "writer", "text": "Final backlog reply."})
        _append_event(self.db, "room-big", 230, "a-230", "room.activity",
                      {"kind": "gateway", "id": "gw-1"},
                      {"status": "settled", "reason_code": "silent_round", "discussion_event_id": "u-big"})

        sig[0] = 2
        self.assertEqual(watcher.scan(), 2)
        bodies = [a["body"] for _, a in sent]
        self.assertEqual(bodies, ["Research: Early backlog reply.", "Writer: Final backlog reply."])

    def test_v0227_canonical_hosted_room_service_discovery(self):
        import types

        class _FakeCanonicalService:
            def __init__(self):
                self._pending_actions = {
                    ("room-canon", "writer"): {"kind": "approval", "request_id": "req-canon", "command": "pwd"}
                }

        fake_svc = _FakeCanonicalService()
        fake_auth = types.SimpleNamespace(hosted_room_service=fake_svc)
        fake_runner = types.SimpleNamespace(name="runner")
        fake_run_mod = types.ModuleType("gateway.run")
        fake_run_mod._gateway_runner_ref = lambda: fake_runner
        fake_sa_mod = types.ModuleType("gateway.session_authorities")
        fake_sa_mod.all_authorities = lambda r: [fake_auth] if r is fake_runner else []

        saved = {k: sys.modules.get(k) for k in ("gateway.run", "gateway.session_authorities")}
        sys.modules["gateway.run"] = fake_run_mod
        sys.modules["gateway.session_authorities"] = fake_sa_mod
        try:
            svcs = rooms_mod._live_services()
            self.assertIn(fake_svc, svcs)
            sig = rooms_mod._live_approvals_signature()
            self.assertIn("room-canon", [rid for rid, _ in sig])
        finally:
            for k, old in saved.items():
                if old is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = old


if __name__ == "__main__":
    unittest.main()
