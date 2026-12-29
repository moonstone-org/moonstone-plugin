"""Whose chat a session is on a Hermes several people share, and which of their devices hear about it
(PROTOCOL.md, "People"). The rule is OpenClaw's (`openclaw/test/people.test.ts`); what differs is where
a chat says who started it: its creation receipt, read from the store."""

from contextlib import nullcontext
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("moonstone_people_plugin", ROOT / "__init__.py",
                                             submodule_search_locations=[str(ROOT)])
plugin = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = plugin
SPEC.loader.exec_module(plugin)
from moonstone_people_plugin import people
from moonstone_people_plugin.delivery import Delivery, registration
from moonstone_people_plugin.people import Step, audience, is_shared, key_person
from moonstone_people_plugin.presence import quieted, tag, uses

UUID = "1b2c3d4e-aaaa-4bbb-8ccc-ddddeeeeffff"
ALICE, BOB = "3fa29c1e", "0badf00d"


def device(id, *ids, chats=(), **more):
    return {"id": id, **({"people": list(ids)} if ids else {}), **({"chats": list(chats)} if chats else {}), **more}


def reached(alert, devices, steps=(), job=None, jobs=True):
    """The ids `alert` goes to, its session's chat read as `steps` (or each chat's own, by its id) and its
    job's chats as `job`."""
    with patch.object(people, "lineage", side_effect=steps if isinstance(steps, Exception)
                      else lambda _, chat: list(steps[chat] if isinstance(steps, dict) else steps)), \
            patch.object(people, "job_chats", side_effect=job if isinstance(job, Exception) else lambda *_, **__: job or []):
        reaches = audience(alert, devices, "/nowhere", wait=0)
    return {d["id"] for d in devices if reaches(d)}


def reply(session="s1", **more):
    return {"v": 2, "kind": "reply", "agentId": "writer", "sessionKey": f"agent:writer:{session}", **more}


class KeyTests(unittest.TestCase):
    def test_the_app_and_both_plugins_read_the_same_person_in_a_key(self):
        cases = json.loads((ROOT.parent / "test-vectors" / "session-keys.json").read_text(encoding="utf-8"))
        for case in cases:
            # A Hermes chat's request id is the key it was started under, so the same cases hold.
            self.assertEqual(key_person(case["key"]), case["person"], case["key"])

    def test_a_main_chat_started_over_keeps_its_person(self):
        self.assertEqual(key_person(f"agent:juno:ios-native-main-{ALICE}#20261226_101500_ab12cd"), ALICE)
        self.assertEqual(key_person(f"agent:juno:moonstone-main-{ALICE}#20261226_101500_ab12cd"), ALICE)
        self.assertIsNone(key_person("agent:juno:ios-native-main#20261226_101500_ab12cd"))

    def test_a_request_id_of_hermes_own_names_nobody(self):
        for value in (None, 7, "", "branch:877128fbd26e4c15880b7d9e635b214c", UUID, f"moonstone-app-{ALICE}-{UUID}"):
            self.assertIsNone(key_person(value))


class SharedTests(unittest.TestCase):
    def test_it_counts_people_not_devices(self):
        me = device("a", ALICE, "77777777")
        self.assertFalse(is_shared([me, device("b", ALICE), device("c")]))
        self.assertFalse(is_shared([me, device("b", "77777777")]))
        # Two devices bridged by a third that knows both ids: one person.
        self.assertFalse(is_shared([device("a", "11111111"), device("b", "22222222"), device("c", "22222222", "11111111")]))
        self.assertTrue(is_shared([me, device("b", BOB)]))
        self.assertTrue(is_shared([dict(me, shared=True)]))


class AudienceTests(unittest.TestCase):
    alice, bob, old = device("alice", ALICE), device("bob", BOB), device("old")
    everyone = [alice, bob, old]

    def test_a_chat_reaches_whoever_started_it(self):
        chat = [Step({"s1"}, ALICE, True)]
        for kind in ("reply", "refresh", "approval", "question", "helper", "device-request"):
            # An app from before people registers no person and gets everything, as before.
            self.assertEqual(reached(dict(reply(), kind=kind), self.everyone, chat), {"alice", "old"}, kind)
        # Someone else's id is proof enough: they may use only a Mac, which registers nothing.
        self.assertEqual(reached(reply(), [self.bob], chat), set())

    def test_whoever_added_the_chat_hears_it_too_by_any_of_its_sessions(self):
        # The app lists a chat by one session; an alert can name the one a reset or a compaction moved it to.
        joined = device("bob", BOB, chats=["agent:writer:first"])
        self.assertEqual(reached(reply("now"), [self.alice, joined], [Step({"now", "first"}, ALICE, True)]), {"alice", "bob"})
        # Another agent's session of the same id is another chat.
        elsewhere = device("bob", BOB, chats=["agent:research:first"])
        self.assertEqual(reached(reply("now"), [self.alice, elsewhere], [Step({"now", "first"}, ALICE, True)]), {"alice"})

    def test_a_chat_naming_nobody_is_everyones_until_the_gateway_is_shared(self):
        chat = [Step({"s1"}, None, True)]
        self.assertEqual(reached(reply(), [self.alice], chat), {"alice"})
        self.assertEqual(reached(reply(), self.everyone, chat), {"old"})
        joined = device("alice", ALICE, chats=["agent:writer:s1"])
        self.assertEqual(reached(reply(), [joined, self.bob], chat), {"alice"})

    def test_a_branch_belongs_to_whoevers_chat_it_came_from_but_not_to_those_who_only_joined_that(self):
        branch = [Step({"copy"}, None, True), Step(set(), ALICE, True)]
        joined = device("bob", BOB, chats=["agent:writer:s1"])
        self.assertEqual(reached(reply("copy"), [self.alice, joined], branch), {"alice"})

    def test_a_session_that_is_no_chat_of_the_apps_alerts_everyone(self):
        self.assertEqual(reached(dict(reply(), kind="approval"), self.everyone, [Step({"s1"}, None, False)]), {"alice", "bob", "old"})
        self.assertEqual(reached(dict(reply(), kind="approval"), self.everyone, []), {"alice", "bob", "old"})
        # A reply is only ever sent for a chat the app is part of, wherever that chat began.
        self.assertEqual(reached(reply(), self.everyone, [Step({"s1"}, None, False)]), {"old"})

    def test_a_store_that_cannot_be_read_loses_no_alert(self):
        self.assertEqual(reached(reply(), self.everyone, OSError("locked")), {"alice", "bob", "old"})

    def test_a_test_alert_and_a_room_go_to_everyone(self):
        chat = [Step({"s1"}, ALICE, True)]
        self.assertEqual(reached(reply(test="n"), self.everyone, chat), {"alice", "bob", "old"})
        self.assertEqual(reached(dict(reply(), kind="room"), self.everyone, chat), {"alice", "bob", "old"})

    def test_the_store_is_left_alone_until_a_device_names_its_person(self):
        with patch.object(people, "lineage", side_effect=AssertionError("read")):
            self.assertTrue(audience(reply(), [self.old], "/nowhere")(self.old))


class AutomationTests(unittest.TestCase):
    failed = {"v": 2, "kind": "task-failed", "agentId": "writer", "sessionKey": "agent:writer:cron_backup_1", "jobId": "backup"}
    alice, bob = device("alice", ALICE), device("bob", BOB)
    maker = device("bob", BOB, chats=["agent:writer:cron:backup"])

    def test_one_that_posts_to_a_chat_alerts_that_chats_people_and_whoever_changed_it(self):
        chat = [Step({"s1"}, ALICE, True)]
        self.assertEqual(reached(self.failed, [self.alice, self.bob], chat, job=["s1"]), {"alice"})
        self.assertEqual(reached(self.failed, [self.alice, self.maker], chat, job=["s1"]), {"alice", "bob"})
        # One that posts to several chats is all their people's.
        both = {"s1": chat, "s2": [Step({"s2"}, BOB, True)], "gone": []}
        self.assertEqual(reached(self.failed, [self.alice, self.bob], both, job=["s1", "s2"]), {"alice", "bob"})
        self.assertEqual(reached(self.failed, [self.alice, self.bob], both, job=["gone", "s2"]), {"bob"})

    def test_one_with_no_chat_alerts_whoever_made_it_or_everyone_when_nobody_did(self):
        for kind in ("task-failed", "inbox"):
            alert = dict(self.failed, kind=kind)
            self.assertEqual(reached(alert, [self.alice, self.maker]), {"bob"}, kind)
            self.assertEqual(reached(alert, [self.alice, self.bob]), {"alice", "bob"}, kind)
        # By the whole id, never the start of another's.
        other = device("bob", BOB, chats=["agent:writer:cron:backup2"])
        self.assertEqual(reached(self.failed, [self.alice, other]), {"alice", "bob"})

    def test_one_that_cannot_be_read_alerts_everyone(self):
        self.assertEqual(reached(self.failed, [self.alice, self.maker], job=people.Unknown("gone")), {"alice", "bob"})

    def test_its_chats_are_the_ones_that_outcome_posts_to(self):
        def chats(**job):
            jobs = SimpleNamespace(use_cron_store=lambda _: nullcontext(), load_jobs=lambda: [{"id": "backup", **job}])
            with patch.dict(sys.modules, {"cron": SimpleNamespace(jobs=jobs), "cron.jobs": jobs}):
                return tuple(people.job_chats("/nowhere", "backup", failed=failed) for failed in (False, True))
        self.assertEqual(chats(deliver="moonstone:s1"), (["s1"], ["s1"]))
        self.assertEqual(chats(deliver="telegram:7, moonstone:s1,moonstone:s3", failure_deliver="moonstone:s2"), (["s1", "s3"], ["s2"]))
        self.assertEqual(chats(deliver=["moonstone:s1"], failure_deliver="local"), (["s1"], []))
        self.assertEqual(chats(deliver="moonstone", failure_deliver=" "), ([], []))
        with patch.object(people, "lineage", return_value=[]), patch.object(people, "job_chats", return_value=[]) as asked:
            for kind in ("inbox", "task-failed"):
                audience(dict(self.failed, kind=kind), [self.alice, self.maker], "/nowhere", wait=0)
        self.assertEqual([call.kwargs for call in asked.call_args_list], [{"failed": False}, {"failed": True}])


class RegistrationTests(unittest.TestCase):
    def test_a_device_names_its_person_and_chats_checked(self):
        from .test_notifications import recipient
        good = recipient()[1]
        named = registration({**good, "people": [ALICE], "chats": ["agent:writer:s1"], "devices": ["x"], "shared": True})
        self.assertEqual((named["people"], named["chats"], named["shared"]), ([ALICE], ["agent:writer:s1"], True))
        self.assertEqual(registration(named), named, "it reads its own file back")
        plain = registration({**good, "people": [], "chats": [], "shared": False})
        self.assertFalse({"people", "chats", "shared"} & set(plain))
        full = ["agent:writer:x"] * people.MAX_CHATS
        self.assertEqual(len(registration({**good, "people": [ALICE], "chats": full})["chats"]), people.MAX_CHATS)
        for bad in ({"people": ["not-hex!"]}, {"people": ALICE}, {"people": [ALICE] * 17}, {"people": [ALICE + "\n"]},
                    {"chats": ["writer"]}, {"chats": [7]}, {"chats": full + ["agent:writer:x"]}, {"shared": "yes"}):
            with self.assertRaises(ValueError, msg=str(bad)[:60]):
                registration({**good, **bad})


class InUseTests(unittest.TestCase):
    phone, ipad, theirs = device("phone", ALICE), device("ipad", ALICE), device("theirs", BOB)

    @staticmethod
    def client(name, kind, idle=4):
        return {"name": name, "kind": kind, "idle_seconds": idle, "can_alert": True}

    def quiet(self, clients, shared=True, sender=None):
        return quieted(uses(clients, sender), [self.phone, self.ipad, self.theirs], shared)

    def test_on_a_shared_gateway_only_the_persons_own_devices_quiet_theirs(self):
        self.assertEqual(self.quiet([self.client("moonstone." + tag("ipad"), "mobile")]), {"phone"})
        self.assertEqual(self.quiet([self.client("moonstone." + tag("ipad"), "mobile")], shared=False), {"phone", "theirs"})
        for shared in (True, False):
            self.assertEqual(self.quiet([self.client("moonstone." + ALICE, "desktop")], shared), {"phone", "ipad"})

    def test_a_computer_that_names_nobody_may_be_anyones(self):
        # An older Mac app, or Hermes Desktop: once shared, a second alert beats a missed one.
        desktop = {"name": "hermes-desktop", "kind": "desktop"}
        self.assertEqual(self.quiet([self.client("moonstone", "desktop")]), set())
        self.assertEqual(self.quiet([self.client("hermes-desktop", "desktop")], sender=desktop), set())
        self.assertEqual(self.quiet([self.client("moonstone", "desktop")], shared=False), {"phone", "ipad", "theirs"})


class StarterTests(unittest.TestCase):
    """What the app is told about the chats it lists (`POST /people`)."""

    def test_each_chat_says_who_started_it(self):
        steps = {"mine": [Step({"mine"}, ALICE, True)], "before": [Step({"before"}, None, True)],
                 "copy": [Step({"copy"}, None, True), Step(set(), BOB, True)], "terminal": [Step({"terminal"}, None, False)], "gone": []}
        with patch.object(people, "reading") as reading, patch.object(people, "walk", side_effect=lambda _, session: steps[session]):
            reading.return_value.__enter__.return_value = object()
            answer = people.starters("/nowhere", list(steps))
        # One the store doesn't hold is left out: the app asks again rather than keep a no.
        self.assertEqual(answer, {"mine": {"moonstone": True, "person": ALICE}, "before": {"moonstone": True, "person": None},
                                  "copy": {"moonstone": True, "person": BOB}, "terminal": {"moonstone": False, "person": None}})

    def store(self, **refused):
        """A store holding `mine`, whose receipt reads but where `refused` says it raises."""
        def receipt(session):
            if session in refused:
                raise refused[session]
            return SimpleNamespace(request_id=f"agent:writer:moonstone-app-{ALICE}-{UUID}", policy={})
        row = SimpleNamespace(model_config={}, source="moonstone", hidden=False, title="", parent_session_id=None)
        return SimpleNamespace(sessions=SimpleNamespace(get=lambda _: row), bindings=SimpleNamespace(
            conversation_ids=lambda session: [session], binding_marks=lambda _: SimpleNamespace(policy=True), receipt=receipt))

    def test_a_busy_store_is_no_answer_and_a_damaged_receipt_names_nobody(self):
        class Refusal(ValueError):
            reason = "storage_unavailable"
        store = self.store(damaged=Refusal(), busy=TimeoutError("database is locked"))
        with patch.object(people, "reading") as reading:
            reading.return_value.__enter__.return_value = store
            # Left out, the busy one is asked about again; its neighbours are answered.
            self.assertEqual(people.starters("/nowhere", ["mine", "busy", "damaged"]),
                             {"mine": {"moonstone": True, "person": ALICE}, "damaged": {"moonstone": True, "person": None}})
        # An alert is tried again, then goes to everyone rather than to nobody.
        with self.assertRaises(TimeoutError):
            people.walk(store, "busy")


class DeliveryTests(unittest.TestCase):
    """What each registered device is sent, through the worker that sends it."""

    def sent(self, devices, submit, steps, job=None):
        sent = {}

        class Recorder(Delivery):
            def send(self, device, alert):
                sent[device["id"]] = alert["kind"]

        delivery = Recorder(SimpleNamespace(all=lambda: devices, home="/nowhere"))
        with patch.object(people, "lineage", return_value=steps), patch.object(people, "job_chats", return_value=job or []):
            submit(delivery)
            delivery.pending.join()
        delivery.close()
        return sent

    def test_someone_elses_chat_sends_a_person_nothing_not_even_a_refresh(self):
        alice, bob = device("alice", ALICE, token="t"), device("bob", BOB, token="t")
        chat = [Step({"s1"}, ALICE, True)]
        self.assertEqual(self.sent([alice, bob], lambda d: d.submit(reply()), chat), {"alice": "reply"})
        # Alice's own Mac in use quiets her phone; Bob's says nothing about hers.
        for person, kind in ((ALICE, "refresh"), (BOB, "reply")):
            mac = {"name": "moonstone." + person, "kind": "desktop", "idle_seconds": 3, "can_alert": True}
            self.assertEqual(self.sent([alice, bob], lambda d: d.submit(reply(inUse=uses([mac]))), chat), {"alice": kind})
            # A Mac never registers, so with her phone alone nothing says yet that people share this.
            self.assertEqual(self.sent([alice], lambda d: d.submit(reply(inUse=uses([mac]))), chat), {"alice": kind})

    def test_an_inbox_result_goes_to_whoever_made_its_automation(self):
        alice = device("alice", ALICE, token="t", inbox=True, chats=["agent:writer:cron:backup"])
        bob = device("bob", BOB, token="t", inbox=True)
        result = {"v": 2, "kind": "inbox", "agentId": "writer", "sessionKey": "agent:writer:run", "jobId": "backup"}

        def submit(delivery):
            for one in (alice, bob):
                delivery.submit_to(one, dict(result))
        self.assertEqual(self.sent([alice, bob], submit, []), {"alice": "inbox"})


class ReceiptContractTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("MOONSTONE_HERMES_SOURCE"), "Set MOONSTONE_HERMES_SOURCE to the Hermes source checkout")
    def test_real_receipts(self):
        result = subprocess.run([sys.executable, str(Path(__file__).resolve()), "probe"], capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


async def owner(home, profile):
    """Hermes's own session owner for `profile`, and what makes a chat through it, as `session.create` does."""
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_contract import SessionActor
    from gateway.session_local import create_local_session
    sessions = SessionStore(home / "sessions", GatewayConfig())
    runner = SimpleNamespace(session_store=sessions, _session_db=sessions.persistence, adapters={}, _draining=False)
    patch.object(run, "_load_gateway_config", return_value={"platform_toolsets": {"cli": []}}).start()
    authority = await initialize_session_authority(runner, profile_id=profile, instance_id="people")
    actor = SessionActor("uid:1000", profile, frozenset({"session:create"}), "native")

    def make(request, client="moonstone"):
        named = {"client": {"name": client}} if client else {}
        return create_local_session(authority, actor, dict(request_id=request, source="gui", cwd=str(home),
                                    model="fixture", toolsets=[], **named)).session_id
    return sessions, authority, make


def host():
    """Bob's chat with juno, printed by the id juno's profile keeps it under. A process serves one profile's owner."""
    import asyncio
    sys.path.insert(0, os.environ["MOONSTONE_HERMES_SOURCE"])

    async def check():
        sessions, _, make = await owner(Path(os.environ["HERMES_HOME"]), "juno")
        print(make(f"agent:juno:moonstone-app-{BOB}-{UUID}"))
        sessions.close_all_db_handles()
    asyncio.run(check())


def probe():
    """Chats made through Hermes's own session owner."""
    import asyncio
    sys.path.insert(0, os.environ["MOONSTONE_HERMES_SOURCE"])
    with tempfile.TemporaryDirectory(prefix="moonstone-people-") as folder:
        os.environ["HERMES_HOME"] = folder
        os.environ.pop("HERMES_PROFILE", None)
        home = Path(folder)
        if not people.supported():
            return  # Hermes 0.22 keeps no receipt; `status` then leaves `people` out.
        from persistence_assembly import open_persistence, profile_scope
        from persistence.conversation.sessions import NewSession
        juno = home / "profiles" / "juno"
        juno.mkdir(parents=True)
        (juno / "config.yaml").write_text("{}\n")
        made = subprocess.run([sys.executable, str(Path(__file__).resolve()), "host"], capture_output=True, text=True,
                              env={**os.environ, "HERMES_HOME": str(juno)}, timeout=60)
        assert made.returncode == 0, made.stderr
        hosted = made.stdout.split()[-1]

        async def check():
            sessions, authority, make = await owner(home, "default")
            mine = make(f"agent:default:moonstone-app-{ALICE}-{UUID}")
            before = make(f"agent:default:moonstone-app-{UUID}")
            desktop = make("desktop-chat", client=None)
            # An agent tagged in a chat: the app names the chat by the id its agent's profile keeps it
            # under, or, in a main chat of its own beside the Bot Chat, by a key holding a stand-in.
            tagged = make(f"agent:default:moonstone-guest:juno:{hosted}")
            gone = make("agent:default:moonstone-guest:juno:deleted")
            nowhere = make("agent:default:moonstone-guest:missing:deleted")
            standin = make("agent:default:moonstone-main-00000000-guest-of-juno")
            reset = sessions.reset_session(authority.sessions[mine].route).session_id
            with open_persistence(profile_scope(home=home)) as store:
                store.sessions.create(NewSession(session_id="copy", source="gui", parent_session_id=mine))
                store.sessions.create(NewSession(session_id="terminal", source="cli"))
                store.sessions.create(NewSession(session_id="bot", source="cli"))
                store.sessions.set_title("bot", "Bot Chat")
                store.sessions.set_hidden("bot", True)
            told = people.starters(home, [mine, reset, before, desktop, "copy", "terminal", "bot", "missing"])
            guests = people.starters(home, [tagged, gone, nowhere, standin])
            person = lambda id: {"moonstone": True, "person": id}
            no = {"moonstone": False, "person": None}
            assert told == {mine: person(ALICE), reset: person(ALICE), before: person(None), desktop: no,
                            "copy": person(ALICE), "terminal": no, "bot": person(None)}, told
            # A tagged agent's session is its chat's person's, and nobody's once that chat is gone.
            assert guests == {tagged: person(BOB), gone: person(None), nowhere: person(None), standin: person(None)}, guests
            assert not (home / "profiles" / "missing").exists(), "asking made a profile"
            # The chat goes by either of its sessions once a reset moved it.
            first = people.lineage(home, reset)[0]
            assert {mine, reset} <= first.names and first.person == ALICE, first
            sessions.close_all_db_handles()
        asyncio.run(check())


if __name__ == "__main__":
    if sys.argv[1:] == ["probe"]:
        probe()
    elif sys.argv[1:] == ["host"]:
        host()
    else:
        unittest.main()
