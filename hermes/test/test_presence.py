import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("moonstone_presence_plugin", ROOT / "__init__.py",
                                             submodule_search_locations=[str(ROOT)])
plugin = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = plugin
SPEC.loader.exec_module(plugin)
from moonstone_presence_plugin.presence import at_computer


def client(name, kind, idle, can_alert=True, basis="system"):
    return {"name": name, "kind": kind, "idle_seconds": idle, "basis": basis, "can_alert": can_alert,
            "connection_id": f"{name}-{kind}-{idle}"}


MAC = ("moonstone", "desktop")
PHONE = ("moonstone", "mobile")
DESKTOP = ("hermes-desktop", "desktop")
FROM_PHONE = {"name": "moonstone", "kind": "mobile"}
FROM_DESKTOP = {"name": "hermes-desktop", "kind": "desktop"}


class AtComputerTests(unittest.TestCase):
    def test_moonstone_on_a_mac_used_lately_quiets_the_phone(self):
        self.assertTrue(at_computer([client(*MAC, 20)], FROM_PHONE))

    def test_a_mac_that_never_reported_never_quiets_the_phone(self):
        # Only a send seen there, from a Mac whose alerts are off: it would post nothing itself.
        self.assertFalse(at_computer([client(*MAC, 20, can_alert=None, basis="input")], FROM_DESKTOP))

    def test_a_mac_left_alone_for_two_minutes_no_longer_counts(self):
        self.assertFalse(at_computer([client(*MAC, 120)], FROM_PHONE))
        self.assertFalse(at_computer([client(*MAC, None)], FROM_PHONE))

    def test_a_mac_that_says_it_cannot_alert_never_quiets_the_phone(self):
        self.assertFalse(at_computer([client(*MAC, 5, can_alert=False)], FROM_PHONE))

    def test_the_phone_used_as_recently_as_the_mac_still_alerts(self):
        # Within a beat of each other both alert; a phone used last alerts too.
        self.assertFalse(at_computer([client(*MAC, 20), client(*PHONE, 40)], FROM_PHONE))
        self.assertFalse(at_computer([client(*MAC, 60), client(*PHONE, 0, basis="page")], FROM_PHONE))
        # A phone whose app went idle long before keeps quiet behind the Mac.
        self.assertTrue(at_computer([client(*MAC, 5), client(*PHONE, 90, basis="page")], FROM_PHONE))
        # A phone connection that never said anything says nothing about its use.
        self.assertTrue(at_computer([client(*MAC, 5), client(*PHONE, None, can_alert=None)], FROM_PHONE))

    def test_hermes_desktop_counts_only_for_a_turn_sent_from_a_computer(self):
        # Hermes Desktop may not alert for a Moonstone chat, so a turn sent from the phone keeps its push.
        self.assertFalse(at_computer([client(*DESKTOP, 10)], FROM_PHONE))
        self.assertFalse(at_computer([client(*DESKTOP, 10)], None))
        self.assertTrue(at_computer([client(*DESKTOP, 10)], FROM_DESKTOP))
        self.assertTrue(at_computer([client("hermes-webapp", "webapp", 10)], {"name": "x", "kind": "webapp"}))

    def test_other_apps_phones_and_unlabelled_connections_never_count(self):
        self.assertFalse(at_computer([client("hermes-mobile-ios", "mobile", 0)], FROM_PHONE))
        self.assertFalse(at_computer([client(None, None, 0)], FROM_DESKTOP))
        self.assertFalse(at_computer([client("moonstone", None, 0)], FROM_DESKTOP))
        # Another app's phone in use doesn't keep a Moonstone push audible either.
        self.assertTrue(at_computer([client(*MAC, 5), client("hermes-mobile-ios", "mobile", 0)], FROM_PHONE))

    def test_answers_hermes_does_not_give_say_no(self):
        for clients in (None, "x", [None, 3], [client(*MAC, float("nan"))], [client(*MAC, True)],
                        [client(*MAC, -2)], [client(*MAC, 10**400)], [client(*MAC, "5")],
                        [client(*MAC, 5, can_alert="false")], [client(*MAC, 5), client(*PHONE, "0")],
                        [client(*MAC, 5), None], [{**client(*MAC, 5), "kind": 7}],
                        [client(*MAC, 5), {k: v for k, v in client(*PHONE, 0).items() if k != "idle_seconds"}],
                        [{k: v for k, v in client(*MAC, 5).items() if k != "can_alert"}]):
            self.assertFalse(at_computer(clients, FROM_PHONE), clients)
        for sender in ({"name": 1, "kind": "desktop"}, "desktop", {"kind": "desktop"}):
            self.assertFalse(at_computer([client(*MAC, 5)], sender), sender)
            self.assertFalse(at_computer([client(*DESKTOP, 5)], sender), sender)


class ReplyAlertTests(unittest.TestCase):
    def finish(self, active_clients, sender={"name": "moonstone", "kind": "mobile"}):
        with patch.object(plugin, "Delivery") as delivery, patch.object(plugin, "session_client", create=True,
                                                                         return_value={"name": "moonstone"}):
            ctx = SimpleNamespace(profile_name="writer", current_cron_execution=lambda: None,
                                  turn_client=lambda: sender)
            if active_clients is not None:
                ctx.active_clients = active_clients
            observer = plugin.Notifications(ctx, None)
            observer.capture(session_id="local-chat", turn_id="t", assistant_response="Done", platform="local")
            observer.ended(session_id="local-chat", turn_id="t", completed=True, platform="local")
            return delivery.return_value.submit.call_args.args[0]

    def test_a_reply_while_the_mac_is_in_use_lands_as_a_silent_refresh(self):
        alert = self.finish(lambda: [client(*MAC, 15)])
        self.assertEqual(alert["kind"], "refresh")
        self.assertNotIn("body", alert)
        self.assertNotIn("title", alert)

    def test_a_reply_alerts_as_before_without_a_computer_in_use_or_on_an_older_hermes(self):
        for clients in (lambda: [], lambda: [client(*MAC, 400)], None):
            alert = self.finish(clients)
            self.assertEqual((alert["kind"], alert["body"]), ("reply", "Done"))

    def test_a_failing_presence_read_keeps_the_alert(self):
        def broken():
            raise RuntimeError("gateway gone")
        self.assertEqual(self.finish(broken)["kind"], "reply")
        def sender_fails():
            raise RuntimeError("no turn")
        with patch.object(plugin, "Delivery") as delivery, patch.object(plugin, "session_client", create=True,
                                                                         return_value={"name": "moonstone"}):
            ctx = SimpleNamespace(profile_name="writer", current_cron_execution=lambda: None,
                                  turn_client=sender_fails, active_clients=lambda: [client(*MAC, 5)])
            observer = plugin.Notifications(ctx, None)
            observer.capture(session_id="local-chat", turn_id="t", assistant_response="Done", platform="local")
            observer.ended(session_id="local-chat", turn_id="t", completed=True, platform="local")
            # The Mac alone still counts when the sender can't be read.
            self.assertEqual(delivery.return_value.submit.call_args.args[0]["kind"], "refresh")

    def test_approvals_and_questions_still_alert_while_the_mac_is_in_use(self):
        with patch.object(plugin, "Delivery") as delivery:
            ctx = SimpleNamespace(profile_name="writer", current_cron_execution=lambda: None,
                                  turn_client=lambda: None, active_clients=lambda: [client(*MAC, 1)])
            observer = plugin.Notifications(ctx, None)
            observer.human(kind="approval", request_id="r1", session_id="chat", prompt="rm -rf build", platform="moonstone")
            self.assertEqual(delivery.return_value.submit.call_args.args[0]["kind"], "approval")
            observer.human(kind="clarify", request_id="r2", session_id="chat", prompt="Which one?", platform="moonstone")
            self.assertEqual(delivery.return_value.submit.call_args.args[0]["kind"], "question")


if __name__ == "__main__":
    unittest.main()
