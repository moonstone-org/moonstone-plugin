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
from moonstone_presence_plugin.delivery import Delivery
from moonstone_presence_plugin.presence import quieted, tag, uses


def client(name, kind, idle, can_alert=True, basis="system"):
    return {"name": name, "kind": kind, "idle_seconds": idle, "basis": basis, "can_alert": can_alert,
            "connection_id": f"{name}-{kind}-{idle}"}


MAC = ("moonstone", "desktop")
PHONE = ("moonstone", "mobile")
DESKTOP = ("hermes-desktop", "desktop")
FROM_PHONE = {"name": "moonstone", "kind": "mobile"}
FROM_DESKTOP = {"name": "hermes-desktop", "kind": "desktop"}
IPHONE, IPAD = {"id": "iphone-relay-ID_1"}, {"id": "ipad-relay-ID_2"}


def app_on(device):
    """Moonstone on that iPhone or iPad, as it names itself once the plugin tells devices apart."""
    return ("moonstone." + tag(device["id"]), "mobile")


def quiet(clients, sender=FROM_PHONE, devices=(IPHONE, IPAD)):
    names = {IPHONE["id"]: "iPhone", IPAD["id"]: "iPad"}
    return {names[id] for id in quieted(uses(clients, sender), devices)}


def at_computer(clients, sender=None):
    """Every device quiet, as a computer in use leaves them, or none."""
    answer = quiet(clients, sender)
    assert answer in (set(), {"iPhone", "iPad"}), answer
    return bool(answer)


class DeviceInUseTests(unittest.TestCase):
    def test_the_ipad_in_use_quiets_the_iphone_and_not_itself(self):
        self.assertEqual(quiet([client(*app_on(IPAD), 4, basis="page")]), {"iPhone"})
        self.assertEqual(quiet([client(*app_on(IPHONE), 4, basis="page")]), {"iPad"})

    def test_the_one_used_last_alerts_and_two_used_within_a_beat_both_do(self):
        def both(iphone, ipad):
            return quiet([client(*app_on(IPHONE), iphone, basis="page"), client(*app_on(IPAD), ipad, basis="page")])
        self.assertEqual(both(iphone=60, ipad=5), {"iPhone"})
        self.assertEqual(both(iphone=30, ipad=5), set())
        self.assertEqual(both(iphone=5, ipad=60), {"iPad"})

    def test_a_device_left_alone_for_two_minutes_no_longer_quiets_the_others(self):
        self.assertEqual(quiet([client(*app_on(IPAD), 120, basis="page")]), set())
        self.assertEqual(quiet([client(*app_on(IPAD), None, can_alert=None, basis=None)]), set())

    def test_a_device_with_its_alerts_off_never_quiets_the_others(self):
        self.assertEqual(quiet([client(*app_on(IPAD), 4, can_alert=False)]), set())
        self.assertEqual(quiet([client(*app_on(IPAD), 4, can_alert=None, basis="input")]), set())

    def test_an_app_that_does_not_say_which_device_it_is_may_be_any_of_them(self):
        # An older build, or a device this profile holds no registration for.
        self.assertEqual(quiet([client(*PHONE, 4, basis="page")]), set())
        self.assertEqual(quiet([client(*app_on({"id": "gone"}), 4, basis="page")]), set())
        self.assertEqual(quiet([client(*app_on(IPAD), 4, basis="page"), client(*PHONE, 10, basis="page")]), set())

    def test_the_mac_quiets_the_iphone_with_the_ipad_open_beside_it(self):
        clients = [client(*MAC, 5), client(*app_on(IPAD), 0, basis="page")]
        self.assertEqual(quiet(clients), {"iPhone"})
        self.assertEqual(quiet([client(*MAC, 5), client(*app_on(IPAD), 90, basis="page")]), {"iPhone", "iPad"})

    def test_the_tag_is_one_hermes_takes_in_a_name_and_the_app_makes_too(self):
        # `HermesInUseTests` expects the same tag for the same id.
        self.assertEqual(tag("relay-Device_1"), "50570cab")
        self.assertRegex(app_on(IPHONE)[0], r"\A[a-z0-9][a-z0-9._-]{0,63}\Z")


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
    """What each registered device is sent when a turn ends."""

    def finish(self, active_clients, turn_client=lambda: FROM_PHONE, platform="local", creator="moonstone"):
        sent = {}

        class Devices:
            home = "/nowhere"

            def all(self):
                return [IPHONE, IPAD]

        class Recorder(Delivery):
            def send(self, device, alert):
                sent[device["id"]] = alert

        with patch.object(plugin, "Delivery", Recorder), patch.object(plugin, "session_client", create=True,
                                                                      return_value={"name": creator}):
            ctx = SimpleNamespace(profile_name="writer", current_cron_execution=lambda: None, turn_client=turn_client)
            if active_clients is not None:
                ctx.active_clients = active_clients
            with patch.object(plugin, "Activities"):
                observer = plugin.Notifications(ctx, Devices())
            observer.capture(session_id="local-chat", turn_id="t", assistant_response="Done", platform=platform)
            observer.ended(session_id="local-chat", turn_id="t", completed=True, platform=platform)
            observer.delivery.pending.join()
            observer.delivery.close()
        return sent[IPHONE["id"]], sent[IPAD["id"]]

    def test_a_reply_while_the_ipad_is_in_use_alerts_there_alone(self):
        iphone, ipad = self.finish(lambda: [client(*app_on(IPAD), 3, basis="page")])
        self.assertEqual(iphone, {"v": 2, "kind": "refresh", "sessionKey": "agent:writer:local-chat", "agentId": "writer"})
        self.assertEqual(ipad, {"v": 2, "kind": "reply", "sessionKey": "agent:writer:local-chat", "agentId": "writer",
                                "title": "New reply", "body": "Done"})

    def test_a_reply_while_the_mac_is_in_use_lands_as_a_silent_refresh(self):
        for alert in self.finish(lambda: [client(*MAC, 15)]):
            self.assertEqual(alert["kind"], "refresh")
            self.assertNotIn("body", alert)
            self.assertNotIn("title", alert)

    def test_a_reply_alerts_as_before_without_a_device_in_use_or_on_an_older_hermes(self):
        for clients in (lambda: [], lambda: [client(*MAC, 400)], None):
            for alert in self.finish(clients):
                self.assertEqual((alert["kind"], alert["body"]), ("reply", "Done"))
                self.assertNotIn("inUse", alert)

    def test_a_failing_presence_read_keeps_the_alert(self):
        def broken():
            raise RuntimeError("gateway gone")
        self.assertEqual([a["kind"] for a in self.finish(broken)], ["reply", "reply"])
        # The Mac alone still counts when the sender can't be read.
        self.assertEqual([a["kind"] for a in self.finish(lambda: [client(*MAC, 5)], turn_client=broken)],
                         ["refresh", "refresh"])

    def test_a_turn_sent_from_a_named_device_still_alerts_in_a_chat_started_in_hermes_desktop(self):
        sender = dict(zip(("name", "kind"), app_on(IPAD)))
        alerts = self.finish(lambda: [], turn_client=lambda: sender, platform="desktop", creator="hermes-desktop")
        self.assertEqual([a["kind"] for a in alerts], ["reply", "reply"])

    def test_approvals_and_questions_still_alert_while_another_device_is_in_use(self):
        with patch.object(plugin, "Delivery") as delivery:
            ctx = SimpleNamespace(profile_name="writer", current_cron_execution=lambda: None,
                                  turn_client=lambda: None, active_clients=lambda: [client(*MAC, 1)])
            observer = plugin.Notifications(ctx, None)
            observer.human(kind="approval", request_id="r1", session_id="chat", prompt="rm -rf build", platform="moonstone")
            self.assertEqual(delivery.return_value.submit.call_args.args[0]["kind"], "approval")
            observer.human(kind="clarify", request_id="r2", session_id="chat", prompt="Which one?", platform="moonstone")
            self.assertEqual(delivery.return_value.submit.call_args.args[0]["kind"], "question")
            self.assertNotIn("inUse", delivery.return_value.submit.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
