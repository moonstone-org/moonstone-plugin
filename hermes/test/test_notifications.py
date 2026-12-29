import base64
import errno
import hashlib
import hmac
import importlib.util
import json
import multiprocessing
import os
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("moonstone_test_plugin", ROOT / "__init__.py",
                                             submodule_search_locations=[str(ROOT)])
plugin = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = plugin
SPEC.loader.exec_module(plugin)
from moonstone_test_plugin.delivery import MAX_FOLLOWED, MAX_MUTED, MAX_REGISTRATION, Devices, Delivery, for_device, registration
from moonstone_test_plugin.seal import encode, seal


def next_sequence(home, ready, result):
    devices = Devices(home)
    ready.set()
    result.put(devices.next_seq())


class LockTests(unittest.TestCase):
    def test_another_process_waits_for_the_registration_lock_before_advancing_the_sequence(self):
        from moonstone_test_plugin.locking import locked
        ctx = multiprocessing.get_context("spawn")
        ready, result = ctx.Event(), ctx.Queue()
        with tempfile.TemporaryDirectory() as home:
            devices = Devices(home)
            worker = ctx.Process(target=next_sequence, args=(home, ready, result))
            try:
                with locked(devices.file):
                    worker.start()
                    self.assertTrue(ready.wait(10))
                    worker.join(0.25)
                    self.assertTrue(worker.is_alive())
                    devices.sequence.write_text("9000000000000", encoding="ascii")
                self.assertEqual(result.get(timeout=10), 9000000000001)
                worker.join(10)
                self.assertEqual(worker.exitcode, 0)
            finally:
                if worker.is_alive():
                    worker.terminate()
                    worker.join()
                worker.close()
                result.close()

    def test_a_symlink_cannot_redirect_a_registration_lock(self):
        with tempfile.TemporaryDirectory() as home:
            target = Path(home, "missing")
            try:
                Path(home, "moonstone.json.lock").symlink_to(target)
            except OSError as error:
                if getattr(error, "winerror", None) == 1314:
                    self.skipTest("Windows requires permission to create symlinks")
                raise
            with self.assertRaises(OSError):
                Devices(home).all()
            self.assertFalse(target.exists())


def unbase(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def open_record(raw, private, auth):
    """Independent RFC 8291 receiver, deliberately no sender HKDF/padding helpers."""
    def extract(salt, ikm):
        return hmac.new(salt, ikm, hashlib.sha256).digest()

    def expand(prk, info, size):
        return hmac.new(prk, info + b"\x01", hashlib.sha256).digest()[:size]

    salt, rs, keylen = struct.unpack("!16sIB", raw[:21])
    assert rs == 4096 and keylen == 65 and len(raw) == 2150
    sender = raw[21:86]
    receiver = private.public_key().public_bytes(serialization.Encoding.X962,
                                                serialization.PublicFormat.UncompressedPoint)
    shared = private.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), sender))
    ikm = expand(extract(auth, shared), b"WebPush: info\0" + receiver + sender, 32)
    prk = extract(salt, ikm)
    key = expand(prk, b"Content-Encoding: aes128gcm\0", 16)
    nonce = expand(prk, b"Content-Encoding: nonce\0", 12)
    padded = AESGCM(key).decrypt(nonce, raw[86:], None)
    assert len(padded) == 2048
    json_bytes, delimiter = padded.rstrip(b"\0")[:-1], padded.rstrip(b"\0")[-1]
    assert delimiter == 2
    return json.loads(json_bytes)


def recipient(origin="http://127.0.0.1:1"):
    os.environ["MOONSTONE_FORWARDER_ORIGIN"] = origin
    url = f"{origin}/v1/forward/test-device"
    private = ec.generate_private_key(ec.SECP256R1())
    public = private.public_key().public_bytes(serialization.Encoding.X962,
                                              serialization.PublicFormat.UncompressedPoint)
    device = dict(v=2, id="test-device", name="Test", forwarder=url, token="throwaway",
                  p256dh=encode(public), auth=encode(bytes(range(16))), text=True)
    return private, device


def full_registration(device):
    def key(i):
        return f"agent:default:telegram:{i:03d}".ljust(512, "😀")
    return dict(device, otherChannels=False, muted={key(i): 0 for i in range(MAX_MUTED)},
                followed=[key(i) for i in range(MAX_FOLLOWED)])


def next_alert(submit, count):
    """The alert submitted after the first `count`, once a question's hold (`CARD_WAIT`) lets it go."""
    for _ in range(300):
        if submit.call_count > count:
            return submit.call_args.args[0]
        time.sleep(0.01)
    raise AssertionError("no alert was submitted")


class MutedChatTests(unittest.TestCase):
    def test_only_opted_in_devices_hear_helpers_without_changing_replies_or_requests(self):
        _, device = recipient()
        key = "agent:writer:parent"
        helper = {"v": 2, "kind": "helper", "sessionKey": key, "agentId": "writer"}
        for preference in ({}, {"helperCompletions": False}, {"helperCompletions": True}):
            saved = registration(dict(device, **preference))
            self.assertEqual(for_device(helper, saved), helper if preference.get("helperCompletions") else None)
            for kind in ("reply", "approval", "question"):
                alert = dict(helper, kind=kind)
                self.assertEqual(for_device(alert, saved), alert)
                if kind != "reply":
                    self.assertEqual(for_device(alert, dict(saved, muted={key: 0})), alert)
        with self.assertRaises(ValueError):
            registration(dict(device, helperCompletions=1))
        opted_in = registration(dict(device, helperCompletions=True, muted={key: 2000}))
        self.assertIsNone(for_device(helper, opted_in, now=1000))
        self.assertEqual(for_device(helper, opted_in, now=2000), helper)

    def test_a_muted_chats_reply_goes_out_silent_and_what_waits_still_alerts(self):
        _, device = recipient()
        device = registration(dict(device, muted={"agent:juno:abc": 0, "agent:juno:def": 2000}))
        reply = {"v": 2, "kind": "reply", "title": "New reply", "body": "Done", "sessionKey": "agent:juno:abc", "agentId": "juno"}
        self.assertEqual(for_device(reply, device, now=1000), {"v": 2, "kind": "refresh", "sessionKey": "agent:juno:abc", "agentId": "juno"})
        self.assertEqual(for_device(dict(reply, sessionKey="agent:juno:def"), device, now=1000)["kind"], "refresh")
        self.assertEqual(for_device(dict(reply, sessionKey="agent:juno:def"), device, now=2000)["kind"], "reply")
        self.assertEqual(for_device(dict(reply, sessionKey="agent:juno:other"), device, now=1000)["kind"], "reply")
        guest = dict(reply, sessionKey="agent:scout:ios-native-1-guest-of-juno")
        muted_host = registration(dict(recipient()[1], muted={"agent:juno:ios-native-1": 0}))
        self.assertEqual(for_device(guest, muted_host, now=1000)["kind"], "refresh")
        for kind in ("approval", "question"):
            self.assertEqual(for_device(dict(reply, kind=kind), device, now=1000)["kind"], kind)
        self.assertEqual(for_device(dict(reply, test="n"), device, now=1000)["kind"], "reply")

    def test_muted_chats_are_checked_before_they_are_stored(self):
        _, device = recipient()
        self.assertNotIn("muted", registration(dict(device, muted={})))
        for muted in ([], {"juno:1": 0}, {"agent:juno:1": -1}, {"agent:juno:1": "0"}, {"agent:juno:1": float("nan")},
                      {f"agent:juno:{i}": 0 for i in range(MAX_MUTED + 1)}):
            with self.assertRaises(ValueError):
                registration(dict(device, muted=muted))


class ChannelRequestTests(unittest.TestCase):
    def test_only_switched_off_devices_that_dont_follow_the_exact_channel_session_skip_its_requests(self):
        key = "agent:research:opaque"
        for kind in ("approval", "question"):
            alert = dict(v=2, kind=kind, sessionKey=key, askedIn="telegram")
            self.assertIsNone(for_device(alert, {"otherChannels": False}))
            self.assertIsNone(for_device(alert, {"otherChannels": False, "followed": [key + ":other"]}))
            self.assertIs(for_device(alert, {"otherChannels": False, "followed": [key]}), alert)
            self.assertIs(for_device(alert, {"otherChannels": True}), alert)
            self.assertIs(for_device(alert, {}), alert)
            self.assertIsNotNone(for_device(dict(alert, askedIn=None), {"otherChannels": False}))
            self.assertIsNotNone(for_device(dict(alert, test="n"), {"otherChannels": False}))

    def test_channel_request_preferences_are_checked_before_storage(self):
        _, device = recipient()
        full = full_registration(device)
        self.assertEqual(registration(full), full)
        self.assertNotIn("otherChannels", registration(device))
        self.assertIs(registration(dict(device, otherChannels=True))["otherChannels"], True)
        for invalid in (None, 0, "false"):
            with self.assertRaises(ValueError):
                registration(dict(device, otherChannels=invalid))
        for empty in (None, []):
            self.assertNotIn("followed", registration(dict(device, followed=empty)))
        for invalid in ({}, ["telegram:1"], [12], [None], [full["followed"][0] + "x"],
                        full["followed"] + ["agent:default:one"]):
            with self.assertRaises(ValueError):
                registration(dict(device, followed=invalid))


class SealTests(unittest.TestCase):
    def test_receiver_and_padding_and_privacy(self):
        private, device = recipient()
        alert = dict(v=2, kind="reply", sessionKey="agent:default:ios-native-test", agentId="default",
                     body=('Hello 👋 "\\\n' * 400))
        raw = seal(alert, device)
        opened = open_record(raw, private, unbase(device["auth"]))
        self.assertTrue(opened["body"].endswith("…"))
        self.assertTrue(alert["body"].startswith(opened["body"][:-1]))
        self.assertEqual(len(raw), 2150)
        self.assertEqual(len(encode(raw)), 2867)
        self.assertNotEqual(raw, seal(alert, device))
        device["text"] = False
        self.assertNotIn("body", open_record(seal(alert, device), private, unbase(device["auth"])))
        with self.assertRaises(ValueError):
            seal(dict(alert, sessionKey="x" * 2500), device)

    def test_a_question_keeps_its_words_before_its_choices(self):
        private, device = recipient()
        question = dict(v=2, kind="question", sessionKey="agent:default:local-chat", agentId="default",
                        body="Tea or coffee?", questionId="q1", options=["Tea (Recommended)", "Coffee"])
        opened = open_record(seal(question, device), private, unbase(device["auth"]))
        self.assertEqual((opened["body"], opened["options"]), ("Tea or coffee?", ["Tea (Recommended)", "Coffee"]))
        long = dict(question, body="Which one? " * 120, options=["x" * 159] * 4)
        opened = open_record(seal(long, device), private, unbase(device["auth"]))
        self.assertNotIn("options", opened)
        self.assertEqual(opened["body"], long["body"])
        device["text"] = False
        opened = open_record(seal(question, device), private, unbase(device["auth"]))
        self.assertFalse({"body", "options"} & opened.keys())

    def test_shared_vector(self):
        sample = json.loads((ROOT.parent / "test-vectors/hermes.json").read_text(encoding="utf-8"))
        private = ec.derive_private_key(int.from_bytes(unbase(sample["privateKey"]), "big"), ec.SECP256R1())
        self.assertEqual(open_record(unbase(sample["sealed"]), private, unbase(sample["auth"])), sample["plaintext"])
        public = private.public_key().public_bytes(serialization.Encoding.X962,
                                                  serialization.PublicFormat.UncompressedPoint)
        self.assertEqual(encode(public), sample["p256dh"])


class RoutingTests(unittest.TestCase):
    def test_gateway_reply_uses_the_client_that_created_the_session(self):
        with patch.object(plugin, "Delivery") as delivery, patch.object(plugin, "session_client", create=True) as client:
            ctx = SimpleNamespace(profile_name="writer", current_cron_execution=lambda: None)
            observer = plugin.Notifications(ctx, None)
            submit = delivery.return_value.submit
            for name in ("moonstone", "hermes-desktop"):
                client.return_value = {"name": name}
                observer.capture(session_id="local-chat", turn_id=name, assistant_response="The reply", platform="gui")
                observer.ended(session_id="local-chat", turn_id=name, completed=True, platform="gui")
                alert = submit.call_args.args[0]
                self.assertEqual(alert["sessionKey"], "agent:writer:local-chat")
                if name == "moonstone":
                    self.assertEqual((alert["kind"], alert["body"]), ("reply", "The reply"))
                else:
                    self.assertEqual(alert["kind"], "refresh")
                    self.assertNotIn("body", alert)

    def test_only_a_successful_direct_helper_routes_once_to_its_parent(self):
        with patch.object(plugin, "Delivery") as delivery, patch.object(plugin, "session_client", create=True) as client:
            ctx = SimpleNamespace(profile_name="writer", current_cron_execution=lambda: None,
                                  session_surface=lambda: "desktop", turn_client=lambda: None)
            observer = plugin.Notifications(ctx, None)
            submit = delivery.return_value.submit
            client.return_value = {"name": "moonstone"}
            for child in ("one", "two", "failed", "stopped"):
                observer.helper_started(parent_session_id="local-chat", child_session_id=child)
            # Even a child inheriting its parent's platform must not masquerade as a reply.
            observer.capture(session_id="one", turn_id="child", platform="moonstone", assistant_response="private")
            observer.ended(session_id="one", turn_id="child", platform="moonstone", completed=True)
            observer.helper_started(parent_session_id="one", parent_subagent_id="sa-0", child_session_id="nested")
            client.return_value = None
            observer.helper_started(parent_session_id="elsewhere", child_session_id="external")
            for child, status in (("failed", "failed"), ("stopped", "interrupted"), ("external", "completed"),
                                  ("nested", "completed"), ("unknown", "completed")):
                observer.helper_stopped(child_session_id=child, child_status=status)
            submit.assert_not_called()
            for child in ("two", "two", "one"):
                observer.helper_stopped(child_session_id=child, child_status="completed", child_summary="private")
            self.assertEqual(submit.call_count, 2)
            for call in submit.call_args_list:
                self.assertEqual(call.args[0], {"v": 2, "kind": "helper", "agentId": "writer",
                                               "sessionKey": "agent:writer:local-chat"})

    def test_a_child_session_end_is_never_an_ordinary_reply(self):
        # A helper runs as platform `subagent` in a copy of its parent turn's context, so it reads
        # its parent chat's creator. Only the parent's own reply alerts.
        with patch.object(plugin, "Delivery") as delivery, patch.object(plugin, "session_client", create=True,
                                                                         return_value={"name": "moonstone"}):
            ctx = SimpleNamespace(profile_name="writer", current_cron_execution=lambda: None,
                                  turn_client=lambda: {"name": "moonstone"})
            observer = plugin.Notifications(ctx, None)
            submit = delivery.return_value.submit
            for session in ("20261217_173000_ab12cd", "subagent:x"):
                observer.capture(session_id=session, turn_id="helper", assistant_response="Found it", platform="subagent")
                observer.ended(session_id=session, turn_id="helper", completed=True, platform="subagent")
            observer.ended(session_id="subagent:x", turn_id="legacy", completed=True, platform="moonstone")
            submit.assert_not_called()
            observer.capture(session_id="local-chat", turn_id="t", assistant_response="Here's the summary", platform="local")
            observer.ended(session_id="local-chat", turn_id="t", completed=True, platform="local")
            self.assertEqual((submit.call_args.args[0]["kind"], submit.call_args.args[0]["body"]), ("reply", "Here's the summary"))

    def test_a_turn_that_dispatches_a_background_helper_sends_silent_refresh_not_reply(self):
        dispatched = json.dumps({
            "status": "dispatched", "mode": "background", "count": 1,
            "delegation_id": "deleg_1", "goals": ["Check prices"],
        })
        with patch.object(plugin, "Delivery") as delivery, patch.object(plugin, "session_client", create=True,
                                                                         return_value={"name": "moonstone"}):
            ctx = SimpleNamespace(profile_name="writer", current_cron_execution=lambda: None,
                                  turn_client=lambda: {"name": "moonstone"})
            observer = plugin.Notifications(ctx, None)
            submit = delivery.return_value.submit

            # Turn 1 hands off to a background helper (even if compression rotates session_id mid-turn): silent refresh.
            observer.tool_finished(tool_name="delegate_task", result=dispatched, session_id="seg-1", turn_id="t1")
            observer.capture(session_id="seg-2", turn_id="t1", assistant_response="Started a helper.", platform="local")
            observer.ended(session_id="seg-2", turn_id="t1", completed=True, platform="local")
            alert = submit.call_args.args[0]
            self.assertEqual(alert["kind"], "refresh")
            self.assertNotIn("body", alert)
            self.assertNotIn("title", alert)

            # Turn 2 returns with the helper's result: normal reply alert.
            observer.capture(session_id="seg-2", turn_id="t2", assistant_response="Here are the results.", platform="local")
            observer.ended(session_id="seg-2", turn_id="t2", completed=True, platform="local")
            alert = submit.call_args.args[0]
            self.assertEqual((alert["kind"], alert["body"]), ("reply", "Here are the results."))

            # Synchronous fallback, control action, or error still alerts on Turn 1.
            for idx, payload in enumerate((
                json.dumps({"results": [{"status": "completed", "summary": "Done"}]}),
                json.dumps({"subagents": []}),
                json.dumps({"error": "pool full"}),
            )):
                tid = f"sync-{idx}"
                observer.tool_finished(tool_name="delegate_task", result=payload, session_id="seg-2", turn_id=tid)
                observer.capture(session_id="seg-2", turn_id=tid, assistant_response=f"Reply {idx}", platform="local")
                observer.ended(session_id="seg-2", turn_id=tid, completed=True, platform="local")
                alert = submit.call_args.args[0]
                self.assertEqual((alert["kind"], alert["body"]), ("reply", f"Reply {idx}"))

            # A failed turn still alerts even after dispatching.
            observer.tool_finished(tool_name="delegate_task", result=dispatched, session_id="seg-2", turn_id="t-fail")
            observer.capture(session_id="seg-2", turn_id="t-fail", assistant_response="Something broke.", platform="local")
            observer.ended(session_id="seg-2", turn_id="t-fail", completed=False, failed=True, platform="local")
            alert = submit.call_args.args[0]
            self.assertEqual((alert["kind"], alert["body"]), ("reply", "Something broke."))

            # Stateless api_server never wakes a follow-up turn, so Turn 1 keeps alerting there.
            observer.tool_finished(tool_name="delegate_task", result=dispatched, session_id="ios-native-api", turn_id="t-api")
            observer.capture(session_id="ios-native-api", turn_id="t-api", assistant_response="Dispatched.", platform="api_server")
            observer.ended(session_id="ios-native-api", turn_id="t-api", completed=True, platform="api_server")
            alert = submit.call_args.args[0]
            self.assertEqual((alert["kind"], alert["body"]), ("reply", "Dispatched."))

            # Missing turn_id falls back to session_id, and interrupted turns clean up their flag.
            observer.tool_finished(tool_name="delegate_task", result=dispatched, session_id="no-turn-chat", turn_id=None)
            observer.ended(session_id="no-turn-chat", turn_id=None, interrupted=True, platform="local")
            observer.capture(session_id="no-turn-chat", turn_id=None, assistant_response="Later answer", platform="local")
            observer.ended(session_id="no-turn-chat", turn_id=None, completed=True, platform="local")
            alert = submit.call_args.args[0]
            self.assertEqual((alert["kind"], alert["body"]), ("reply", "Later answer"))

        # A Desktop-created chat only alerts via ctx.turn_client(), which Hermes clears on
        # automation wakes (Turn 2): keep Turn 1 audible so both turns are never silenced.
        with patch.object(plugin, "Delivery") as delivery, patch.object(plugin, "session_client", create=True, return_value=None):
            ctx = SimpleNamespace(profile_name="writer", current_cron_execution=lambda: None,
                                  turn_client=lambda: {"name": "moonstone"})
            observer = plugin.Notifications(ctx, None)
            submit = delivery.return_value.submit
            observer.tool_finished(tool_name="delegate_task", result=dispatched, session_id="desktop-chat", turn_id="dt1")
            observer.capture(session_id="desktop-chat", turn_id="dt1", assistant_response="Started a helper.", platform="desktop")
            observer.ended(session_id="desktop-chat", turn_id="dt1", completed=True, platform="desktop")
            alert = submit.call_args.args[0]
            self.assertEqual((alert["kind"], alert["body"]), ("reply", "Started a helper."))
            ctx.turn_client = lambda: None
            observer.capture(session_id="desktop-chat", turn_id="dt2", assistant_response="Helper result.", platform="desktop")
            observer.ended(session_id="desktop-chat", turn_id="dt2", completed=True, platform="desktop")
            alert = submit.call_args.args[0]
            self.assertEqual(alert["kind"], "refresh")

    def test_followed_desktop_chat_alerts_only_for_the_turn_from_moonstone(self):
        with patch.object(plugin, "Delivery") as delivery, patch.object(plugin, "session_client", return_value=None):
            ctx = SimpleNamespace(profile_name="default", current_cron_execution=lambda: None)
            observer = plugin.Notifications(ctx, None)
            submit = delivery.return_value.submit
            for turn, sender in enumerate((None, "moonstone", "hermes-desktop", None)):
                with self.subTest(sender=sender, turn=turn):
                    ctx.turn_client = lambda: {"name": sender} if sender else None
                    observer.capture(session_id="local-chat", turn_id=turn, assistant_response="Pear", platform="desktop")
                    observer.ended(session_id="local-chat", turn_id=turn, completed=True, platform="desktop")
                    alert = submit.call_args.args[0]
                    if sender == "moonstone":
                        self.assertEqual((alert["kind"], alert.get("body")), ("reply", "Pear"))
                        muted = for_device(alert, {"muted": {"agent:default:local-chat": 0}})
                        self.assertEqual(muted["kind"], "refresh")
                        self.assertNotIn("body", muted)
                    else:
                        self.assertEqual(alert["kind"], "refresh")
                        self.assertNotIn("body", alert)

    def test_human_requests_use_the_hook_platform(self):
        with patch.object(plugin, "Delivery") as delivery:
            observer = plugin.Notifications(SimpleNamespace(profile_name="research"), None)
            submit = delivery.return_value.submit
            for kind in ("approval", "clarify"):
                for platform in ("telegram", "slack", "whatsapp_cloud", "weixin", "yuanbao"):
                    count = submit.call_count
                    observer.human(kind=kind, request_id=f"r-{platform}", session_id="opaque", platform=platform)
                    alert = next_alert(submit, count)
                    self.assertEqual(alert["askedIn"], platform)
                    self.assertEqual(alert["sessionKey"], "agent:research:opaque")
                for platform in (None, "moonstone", "cron", "cli", "wecom_callback", "linear", ["telegram"]):
                    count = submit.call_count
                    observer.human(kind=kind, request_id=f"r-{platform}", session_id="opaque", platform=platform)
                    self.assertNotIn("askedIn", next_alert(submit, count))

    def test_a_webapp_card_alerts_in_place_of_the_hook(self):
        card = {"kind": "clarify", "prompt_id": "c1", "execution_generation": 1, "question": "Tea or coffee?",
                "choices": ["Tea (Recommended)", "Coffee", "  "], "multi_select": False, "timeout_s": 90}
        with patch.object(plugin, "Delivery") as delivery, patch.object(plugin, "CARD_WAIT", 0.05):
            observer = plugin.Notifications(SimpleNamespace(profile_name="research"), None)
            submit = delivery.return_value.submit
            # A card opened for no question held here (a channel's, alerted from its own hook) adds nothing.
            observer.prompted(session_id="local-chat", kind="clarify", prompt_id="c0", params=card)
            submit.assert_not_called()
            observer.human(kind="clarify", request_id="h1", session_id="local-chat", prompt="Tea or coffee?", platform="local")
            observer.prompted(session_id="local-chat", kind="clarify", prompt_id="c1", params=card)
            time.sleep(0.15)
            self.assertEqual(submit.call_count, 1, "the hook's own alert never follows the card's")
            alert = submit.call_args.args[0]
            self.assertEqual((alert["kind"], alert["questionId"], alert["body"], alert["options"]),
                             ("question", "c1", "Tea or coffee?", ["Tea (Recommended)", "Coffee"]))
            self.assertEqual(alert["sessionKey"], "agent:research:local-chat")
            # Asked one card at a time, the next question alerts too, and only questions do.
            observer.prompted(session_id="local-chat", kind="clarify", prompt_id="c2",
                              params=dict(card, prompt_id="c2", question="Milk?", choices=None))
            self.assertEqual((submit.call_args.args[0]["questionId"], submit.call_args.args[0]["body"]), ("c2", "Milk?"))
            self.assertNotIn("options", submit.call_args.args[0])
            observer.prompted(session_id="local-chat", kind="clarify", prompt_id="c3", params={"question": " "})
            observer.resolved(kind="clarify", request_id="h1", session_id="local-chat")
            observer.prompted(session_id="local-chat", kind="clarify", prompt_id="c4", params=card)
            self.assertEqual(submit.call_count, 2)

    def test_a_card_after_the_held_alert_never_repeats_it(self):
        # Hermes flushes the reply so far, up to 3 seconds, before it shows the card.
        card = {"kind": "clarify", "prompt_id": "c1", "question": "Which?", "choices": ["A", "B"]}
        with patch.object(plugin, "Delivery") as delivery, patch.object(plugin, "CARD_WAIT", 0.05):
            observer = plugin.Notifications(SimpleNamespace(profile_name="default"), None)
            submit = delivery.return_value.submit
            observer.human(kind="clarify", request_id="h1", session_id="local-chat", prompt="Which?", platform="local")
            self.assertEqual(next_alert(submit, 0)["questionId"], "hermes:h1")
            observer.prompted(session_id="local-chat", kind="clarify", prompt_id="c1", params=card)
            self.assertEqual(submit.call_count, 1)
            observer.prompted(session_id="local-chat", kind="clarify", prompt_id="c2", params=dict(card, prompt_id="c2"))
            self.assertEqual(submit.call_args.args[0]["questionId"], "c2", "the call's next card still alerts")

    def test_a_batch_lists_choices_only_for_one_question(self):
        with patch.object(plugin, "Delivery") as delivery:
            observer = plugin.Notifications(SimpleNamespace(profile_name="default"), None)
            submit = delivery.return_value.submit
            observer.human(kind="clarify", request_id="h1", session_id="local-chat", prompt="Which?", platform="local")
            one = {"session_id": "local-chat", "questions": [{"qid": "q0", "question": "Which?", "choices": ["A", "B" * 400]}]}
            observer.prompted(session_id="local-chat", kind="clarify", prompt_id="srq-1", params=one)
            self.assertEqual(submit.call_args.args[0]["options"], ["A", "B" * 159 + "…"])
            observer.resolved(kind="clarify", request_id="h1", session_id="local-chat")
            observer.human(kind="clarify", request_id="h2", session_id="local-chat", prompt="Which?\nWhen?", platform="local")
            two = {"session_id": "local-chat", "questions": [{"qid": "q0", "question": "Which?", "choices": ["A"]},
                                                              {"qid": "q1", "question": "When?"}]}
            observer.prompted(session_id="local-chat", kind="clarify", prompt_id="srq-2", params=two)
            self.assertEqual(submit.call_args.args[0]["body"], "Which?\nWhen?")
            self.assertNotIn("options", submit.call_args.args[0])

    def test_a_question_that_ends_at_once_never_alerts(self):
        # A Webapp asking a batch with nobody to show it to gives up on it in the same second.
        with patch.object(plugin, "Delivery") as delivery, patch.object(plugin, "CARD_WAIT", 0.3):
            observer = plugin.Notifications(SimpleNamespace(profile_name="default"), None)
            submit = delivery.return_value.submit
            observer.human(kind="clarify", request_id="h1", session_id="local-chat", prompt="Which?", platform="local")
            observer.resolved(kind="clarify", request_id="h1", session_id="local-chat", outcome="timed_out")
            # With no card, the hook's alert goes once the wait is over.
            observer.human(kind="clarify", request_id="h2", session_id="local-other", prompt="Which?", platform="local")
            alert = next_alert(submit, 0)
            time.sleep(0.5)
            self.assertEqual(submit.call_count, 1)
            self.assertEqual((alert["sessionKey"], alert["questionId"]), ("agent:default:local-other", "hermes:h2"))
            # The standalone dashboard (`moonstone`) shows no cards, so its questions alert at once.
            observer.human(kind="clarify", request_id="h3", session_id="dash-chat", prompt="Which?", platform="moonstone")
            self.assertEqual(submit.call_args.args[0]["questionId"], "hermes:h3")

    def test_turns_and_human_input(self):
        with patch.object(plugin, "Delivery") as delivery:
            ctx = SimpleNamespace(profile_name="default", current_cron_execution=lambda: None)
            observer = plugin.Notifications(ctx, None)
            submit = delivery.return_value.submit
            observer.capture(session_id="ios-native-test", turn_id="t", assistant_response="The reply")
            observer.ended(session_id="ios-native-test", turn_id="t", completed=True)
            self.assertEqual(submit.call_args.args[0]["body"], "The reply")
            submit.reset_mock()
            observer.capture(session_id="ios-native-test", assistant_response="Stopped")
            observer.ended(session_id="ios-native-test", completed=True, interrupted=True)
            submit.assert_not_called()
            for sid in ("main", "x:heartbeat", "cron:job:run", "subagent:x", "cron_job_time"):
                observer.ended(session_id=sid, completed=True)
            submit.assert_not_called()
            observer.ended(session_id="telegram:123", completed=True)
            self.assertEqual(submit.call_args.args[0]["kind"], "refresh")
            observer.ended(session_id="dashboard:test", completed=True)
            self.assertEqual(submit.call_args.args[0]["kind"], "refresh")
            observer.capture(session_id="20261108_server", turn_id="t2", assistant_response="Dashboard reply", platform="moonstone")
            observer.ended(session_id="20261108_server", turn_id="t2", completed=True, platform="moonstone")
            self.assertEqual(submit.call_args.args[0]["kind"], "reply")
            self.assertEqual(submit.call_args.args[0]["body"], "Dashboard reply")
            observer.ended(session_id="20261108_other", completed=True, platform="telegram")
            self.assertEqual(submit.call_args.args[0]["kind"], "refresh")
            observer.ended(session_id="ios-native-test", failed=True)
            self.assertEqual(submit.call_args.args[0]["kind"], "reply")
            observer.human(kind="approval", request_id="a", session_id="other", prompt="echo safe")
            self.assertEqual(submit.call_args.args[0]["approvalId"], "hermes:a")
            observer.human(kind="clarify", request_id="q", session_id="other", prompt="Which?")
            self.assertEqual(submit.call_args.args[0]["questionId"], "hermes:q")
            with patch.object(observer.activities, "human", side_effect=OSError("registrations unreadable")):
                observer.human(kind="approval", request_id="b", session_id="other", prompt="echo safe")
            self.assertEqual(submit.call_args.args[0]["approvalId"], "hermes:b", "a row that can't be told still alerts")
            before = submit.call_count
            observer.human(kind="sudo", request_id="s", session_id="other", prompt="Secret")
            self.assertEqual(submit.call_count, before)
            ctx.current_cron_execution = lambda: SimpleNamespace(job_id="job-1")
            observer.ended(session_id="ses-opaque", completed=True)
            self.assertEqual(submit.call_count, before)
            observer.ended(session_id="ses-opaque", failed=True)
            self.assertEqual(submit.call_args.args[0]["jobId"], "job-1")


class RegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_auth_chunked_input_and_unload(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        with tempfile.TemporaryDirectory() as home, patch.object(plugin, "Delivery"):
            observer = plugin.Notifications(SimpleNamespace(profile_name="default"), Devices(home))
            adapter = SimpleNamespace(
                _expected_api_key=lambda: "test-profile-key",
                _check_auth=lambda req: None if req.headers.get("Authorization") == "Bearer test-profile-key"
                else web.json_response({"error": "unauthorized"}, status=401))
            app = web.Application()
            observer.wire(app, adapter)
            async with TestClient(TestServer(app)) as client:
                endpoint = "/v1/moonstone/devices"
                _, device = recipient()
                self.assertEqual((await client.post(endpoint, json=device)).status, 401)
                headers = {"Authorization": "Bearer test-profile-key"}
                result = (await (await client.get("/v1/moonstone/status", headers=headers)).json())
                self.assertEqual(result["liveActivities"], 2)
                self.assertEqual(result["localActivities"], 1)
                self.assertEqual(result["channelRequests"], 1)
                self.assertEqual(result["routineInbox"], 1)
                self.assertEqual((await client.post(endpoint, json={"v": 9}, headers=headers)).status, 400)
                self.assertEqual((await client.post(endpoint, data=b"x" * (MAX_REGISTRATION + 1), headers=headers)).status, 413)
                raw = json.dumps(device).encode()
                async def chunks():
                    yield raw[:15]
                    await __import__("asyncio").sleep(0.01)
                    yield raw[15:]
                response = await client.post(endpoint, data=chunks(), headers=headers)
                self.assertEqual(response.status, 200)
                self.assertEqual(observer.devices.all(), [device])
                full = full_registration(device)
                self.assertEqual((await client.post(endpoint, json=full, headers=headers)).status, 200)
                self.assertEqual(observer.devices.all(), [full])
                if os.name != "nt":
                    self.assertEqual(observer.devices.file.stat().st_mode & 0o777, 0o600)
                observer.close()
                self.assertEqual((await client.post(endpoint, json=device, headers=headers)).status, 503)


class DashboardRegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_routes_share_live_observer_and_bound_input(self):
        try:
            from fastapi import FastAPI
            import httpx
        except ImportError:
            self.skipTest("Dashboard route tests need Hermes's FastAPI and httpx")
        spec = importlib.util.spec_from_file_location("moonstone_dashboard_test", ROOT / "dashboard/plugin_api.py")
        api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(api)
        with tempfile.TemporaryDirectory() as home, patch.object(plugin, "Delivery"):
            service = plugin.Notifications(SimpleNamespace(profile_name="research"), Devices(home))
            with patch.object(api, "observer", return_value=service):
                app = FastAPI()
                app.include_router(api.router)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    _, device = recipient()
                    full = full_registration(device)
                    self.assertEqual((await client.post("/devices", content=json.dumps(full))).status_code, 200)
                    self.assertEqual(service.devices.all(), [full])
                    service.delivery.deliveries = {device["id"]: {"seq": 42, "status": 200, "at": 123}}
                    result = (await client.get("/status")).json()
                    self.assertEqual(result["liveActivities"], 2)
                    self.assertEqual(result["localActivities"], 1)
                    self.assertEqual(result["channelRequests"], 1)
                    self.assertEqual(result["version"], plugin.VERSION)
                    self.assertEqual(result["devices"][0]["delivery"]["seq"], 42)
                    # Who started each chat, where Hermes keeps it.
                    people = sys.modules[plugin.__name__ + ".people"]
                    said = {"s1": {"moonstone": True, "person": "3fa29c1e"}}
                    for supported in (True, False):
                        with patch.object(people, "supported", return_value=supported), \
                                patch.object(people, "starters", return_value=said) as asked:
                            self.assertEqual((await client.get("/status")).json().get("people"), 1 if supported else None)
                            answer = await client.post("/people", json={"sessions": ["s1"]})
                            self.assertEqual(answer.status_code, 200 if supported else 404)
                            if supported:
                                self.assertEqual(answer.json(), {"chats": said})
                                asked.assert_called_once_with(Path(home), ["s1"])
                                for bad in ({}, {"sessions": "s1"}, {"sessions": [""]}, {"sessions": ["s"] * (people.MAX_ASKED + 1)}):
                                    self.assertEqual((await client.post("/people", json=bad)).status_code, 400)
                                asked.side_effect = OSError("locked")
                                self.assertEqual((await client.post("/people", json={"sessions": ["s1"]})).status_code, 503)
                    self.assertEqual((await client.post("/devices", content=b"x" * (MAX_REGISTRATION + 1))).status_code, 413)
                    self.assertEqual((await client.post("/devices", json=[])).status_code, 400)
                    self.assertEqual((await client.post("/devices", json={"v": 99})).status_code, 400)
                    self.assertEqual((await client.delete("/devices/" + device["id"])).status_code, 200)
                    self.assertEqual(service.devices.all(), [])
                    # The dashboard loads calls by path outside the plugin package.
                    with patch.object(api, "hermes_home", return_value=home):
                        value = {"session": "s1", "call": "c1", "entry": "e1", "person": True, "text": "Hi", "at": 10.0}
                        self.assertEqual((await client.post("/calls/record", json=value)).json(), {"added": True})
                        record = (await client.get("/calls/record?session=s1")).json()
                        self.assertEqual(record["lines"], [{"call": "c1", "entry": "e1", "person": True, "text": "Hi", "at": 10.0}])
            service.close()


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.devices = Devices(self.temp.name)
        self.received, self.statuses, self.agents = [], [], []
        self.while_sending = None
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                owner.agents.append(self.headers.get("User-Agent"))
                owner.received.append((self.headers.get("Authorization"), json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                if owner.while_sending:
                    owner.while_sending()
                status = owner.statuses.pop(0) if owner.statuses else 200
                if status == 0:  # No answer at all: the connection drops.
                    self.close_connection = True
                    return
                self.send_response(status)
                self.send_header("Retry-After", "120")
                self.send_header("Location", "/redirect-must-not-receive-token")
                self.end_headers()

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        # Closing waits out one poll, half a second by default.
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        self.thread.start()
        self.private, self.device = recipient(f"http://127.0.0.1:{self.server.server_port}")
        self.devices.change(device=self.device)
        self.delivery = Delivery(self.devices)
        self.alert = dict(v=2, kind="reply", body="Private reply", agentId="default", sessionKey="agent:default:ios-native-test")

    def tearDown(self):
        self.delivery.close()
        self.delivery.worker.join(2)
        self.server.shutdown()
        self.server.server_close()
        self.temp.cleanup()

    def test_statuses_and_no_plaintext(self):
        for status in (200, 302, 400, 413, 429, 401, 404, 410):
            self.devices.change(device=self.device)
            self.statuses[:] = [status]
            before = len(self.received)
            self.delivery.send(self.device, self.alert)
            self.assertEqual(len(self.received) - before, 1)
            self.assertEqual(bool(self.devices.all()), status not in (401, 410))
        self.devices.change(device=self.device)
        self.statuses[:] = [502, 502]
        before = len(self.received)
        self.delivery.send(self.device, self.alert)
        self.assertEqual(len(self.received) - before, 2)
        self.assertEqual(self.received[-2], self.received[-1])
        auth, envelope = self.received[-1]
        self.assertEqual(auth, "Bearer throwaway")
        self.assertEqual(set(envelope), {"kind", "sealed"})
        opened = open_record(unbase(envelope["sealed"]), self.private, unbase(self.device["auth"]))
        self.assertEqual(self.delivery.deliveries[self.device["id"]]["seq"], opened.pop("seq"))
        self.assertEqual(self.delivery.deliveries[self.device["id"]]["status"], 502)
        self.assertEqual(opened, self.alert)
        self.device["text"] = False
        self.devices.change(device=self.device)
        self.delivery.send(self.device, dict(self.alert, kind="refresh"))
        envelope = self.received[-1][1]
        self.assertEqual(envelope["kind"], "silent")
        self.assertNotIn("body", open_record(unbase(envelope["sealed"]), self.private, unbase(self.device["auth"])))

    def test_posts_carry_the_plugins_own_user_agent(self):
        # Cloudflare, in front of the relay, refuses Python's default User-Agent (403, error 1010).
        self.delivery.send(self.device, self.alert)
        self.assertTrue(self.delivery._activity_post(self.device, {"event": "update"}))
        self.assertEqual(len(self.agents), 2)
        for agent in self.agents:
            self.assertTrue(agent)
            self.assertNotIn("Python-urllib", agent)

    def test_a_skipped_channel_request_sends_nothing_and_a_followed_one_seals_without_its_source(self):
        key = "agent:default:opaque"
        request = dict(v=2, kind="approval", approvalId="hermes:r1", sessionKey=key, askedIn="telegram")
        self.devices.change(device=dict(self.device, otherChannels=False))
        self.delivery.submit(request)
        self.delivery.pending.join()
        self.assertEqual(self.received, [])
        self.assertEqual(self.delivery.deliveries, {})

        self.devices.change(device=dict(self.device, otherChannels=False, followed=[key]))
        self.delivery.submit(request)
        self.delivery.pending.join()
        [(_, envelope)] = self.received
        self.assertEqual(envelope["kind"], "alert")
        opened = open_record(unbase(envelope["sealed"]), self.private, unbase(self.device["auth"]))
        self.assertEqual(opened["approvalId"], "hermes:r1")
        self.assertNotIn("askedIn", opened)

    def test_no_answer_is_tried_once_more_with_the_same_body(self):
        self.statuses[:] = [0]
        before = len(self.received)
        self.assertEqual(self.delivery.send(self.device, self.alert), 200)
        self.assertEqual(len(self.received) - before, 2)
        self.assertEqual(self.received[-2], self.received[-1])
        self.assertEqual(self.delivery.deliveries[self.device["id"]]["status"], 200)
        self.statuses[:] = [0, 0]
        with self.assertRaises(OSError):
            self.delivery.send(self.device, self.alert)
        self.assertEqual(self.delivery.deliveries[self.device["id"]]["status"], 0)
        self.assertTrue(self.devices.all())

    def test_no_answer_says_why_by_code_and_the_next_answer_drops_it(self):
        failures = [(urllib.error.URLError(socket.gaierror(8, "nodename nor servname provided")), "gaierror"),
                    (urllib.error.URLError(OSError(errno.ENETUNREACH, "Network is unreachable")), errno.errorcode[errno.ENETUNREACH]),
                    (TimeoutError("timed out"), "TimeoutError")]
        for failure, code in failures:
            with patch.object(self.delivery.http, "open", side_effect=failure), self.assertRaises(OSError), \
                    self.assertLogs("moonstone.notifications", "WARNING") as logs:
                self.delivery.send(self.device, self.alert)
            health = self.delivery.deliveries[self.device["id"]]
            self.assertEqual((health["status"], health["error"]), (0, code))
            self.assertEqual([record.getMessage() for record in logs.records], [f"Moonstone push failed ({code})"])
        self.assertEqual(self.delivery.send(self.device, self.alert), 200)
        self.assertNotIn("error", self.delivery.deliveries[self.device["id"]])

    def test_a_sequence_only_goes_up_past_a_clock_set_back_and_across_restarts(self):
        first = self.devices.next_seq()
        self.devices.sequence.write_text(str(first + 10_000_000), encoding="ascii")
        self.assertEqual(self.devices.next_seq(), first + 10_000_001)
        self.assertEqual(Devices(self.temp.name).next_seq(), first + 10_000_002)
        if os.name != "nt":
            self.assertEqual(self.devices.sequence.stat().st_mode & 0o777, 0o600)

    def test_profiles_share_one_replay_sequence_even_in_the_same_millisecond(self):
        from concurrent.futures import ThreadPoolExecutor
        home = Path(self.temp.name)
        (home / "a").mkdir()
        (home / "b").mkdir()
        profiles = [Devices(home / "a", sequence_home=home), Devices(home / "b", sequence_home=home)]
        with patch("time.time", return_value=1234), ThreadPoolExecutor(2) as pool:
            values = list(pool.map(lambda i: profiles[i % 2].next_seq(), range(20)))
        self.assertEqual(len(set(values)), 20)
        self.assertEqual(sorted(values), list(range(1234000, 1234020)))

    def test_replacement_is_private_and_late_failure_preserves_new_device(self):
        newer = dict(self.device, token="new-token", text=False)
        self.devices.change(device=newer)
        self.devices.change(remove=self.device)
        self.assertEqual(self.devices.all(), [newer])
        if os.name != "nt":
            self.assertEqual(self.devices.file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(Devices(self.temp.name).all(), [newer])
        for bad in (dict(newer, forwarder="http://example.com/forward"),
                    dict(newer, forwarder="https://evil.example/v1/forward/test-device"),
                    dict(newer, forwarder=newer["forwarder"].replace("test-device", "someone-else")),
                    dict(newer, auth="bad"),
                    dict(newer, text="false"), dict(newer, token="bad\nheader")):
            with self.assertRaises(ValueError):
                registration(bad)

    def test_delivery_health_is_shared_across_workers_and_ignores_late_answers(self):
        first = {"seq": 100, "status": 200, "at": 1}
        self.devices.note_delivery(self.device, first)
        sibling = Devices(self.temp.name)
        self.assertEqual(sibling.deliveries()[self.device["id"]], first)
        sibling.note_delivery(self.device, {"seq": 99, "status": 502, "at": 2})
        self.assertEqual(self.devices.deliveries()[self.device["id"]], first)
        if os.name != "nt":
            self.assertEqual(self.devices.health.stat().st_mode & 0o777, 0o600)
        newer = dict(self.device, token="replacement")
        self.devices.change(device=newer)
        sibling.note_delivery(self.device, {"seq": 101, "status": 502, "at": 3})
        self.assertEqual(self.devices.deliveries(), {})
        self.devices.change(remove=newer)
        self.assertEqual(sibling.deliveries(), {})

    def test_a_follow_or_mute_change_keeps_delivery_health(self):
        self.delivery.send(self.device, self.alert)
        health = self.delivery.deliveries[self.device["id"]]
        self.assertEqual(health["status"], 200)
        self.devices.change(device=dict(self.device, muted={"agent:default:ios-native-other": 0},
                                        otherChannels=False, followed=["agent:default:opaque"], name="Renamed", text=False))
        self.assertEqual(self.delivery.deliveries, {self.device["id"]: health})

    def test_an_answer_landing_after_a_mute_change_still_counts(self):
        muted = dict(self.device, muted={"agent:default:ios-native-other": 0})
        self.while_sending = lambda: self.devices.change(device=muted)
        self.statuses[:] = [200]
        self.delivery.send(self.device, self.alert)
        self.assertEqual(self.delivery.deliveries[self.device["id"]]["status"], 200)
        self.statuses[:] = [410]
        self.delivery.send(self.device, self.alert)
        self.assertEqual(self.devices.all(), [])

    def test_one_unreadable_registration_leaves_the_others_reachable(self):
        other = dict(self.device, id="other-device", forwarder=self.device["forwarder"].replace("test-device", "other-device"))
        self.devices.change(device=other)
        stored = json.loads(self.devices.file.read_text(encoding="utf-8"))
        stored[1]["activities"] = [{"trackingID": "7b34eddb-598a-41e0-946e-fd7d0090a124", "sessionKey": "agent:default:x",
                                    "mode": "long", "backgrounded": True, "eligible": False, "fromANewerPlugin": 1}]
        self.devices.file.write_text(json.dumps(stored), encoding="utf-8")
        self.assertEqual(self.devices.all(), [self.device])
        before = len(self.received)
        self.delivery.submit(self.alert)
        self.delivery.pending.join()
        self.assertEqual(len(self.received) - before, 1)
        self.assertEqual(self.delivery.deliveries[self.device["id"]]["status"], 200)

    def test_hook_submission_does_not_wait_for_network(self):
        entered, release = threading.Event(), threading.Event()
        def slow(*_):
            entered.set()
            release.wait(2)
        with patch.object(self.delivery, "send", slow):
            start = time.monotonic()
            self.delivery.submit(self.alert)
            self.assertLess(time.monotonic() - start, 0.1)
            self.assertTrue(entered.wait(1))
            release.set()
            self.delivery.pending.join()


if __name__ == "__main__":
    unittest.main()
