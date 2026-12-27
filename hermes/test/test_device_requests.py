from contextlib import closing
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if __package__:
    from .test_activity import SESSION, Timers, follow
    from .test_notifications import plugin, recipient
else:
    from test_activity import SESSION, Timers, follow
    from test_notifications import plugin, recipient
from moonstone_test_plugin.activity import Activities
from moonstone_test_plugin.delivery import Devices
from moonstone_test_plugin.device_requests import STORE, DeviceRequests, alert_fields, request_status, waiting_request


def tool_result(status="pending", operation="calendar.create", device="dev-1", name="iPhone (Moonstone)", request="req-1", expires=1300):
    """A `mobile_*` tool's answer as the connector 2.0 shapes it (`device/__init__.py`)."""
    return json.dumps({"id": request, "profile": "default", "device_id": device, "operation": operation,
                       "arguments": {"title": "Dentist"}, "status": status, "created_at": expires - 300,
                       "expires_at": expires, "result": None,
                       "message": "Request saved, not completed.",
                       "current_access": {"profile": "default", "devices": [{"id": device, "name": name, "grants": []}]}})


class WaitingRequestTests(unittest.TestCase):
    def test_reads_a_request_still_waiting_on_a_moonstone_device(self):
        self.assertEqual(waiting_request("mobile_calendar_create", tool_result()),
                         {"id": "req-1", "operation": "calendar.create", "expires": 1300.0, "status": "pending", "family": "iPhone"})
        self.assertEqual(waiting_request("mobile_health_log", tool_result(status="running", name="iPad (Moonstone)"))["family"], "iPad")
        # Nous's own app is woken by its push pairing: no Moonstone device to name.
        self.assertIsNone(waiting_request("mobile_health_log", tool_result(name="Fab's iPhone"))["family"])

    def test_ignores_answered_requests_and_other_tools(self):
        for status in ("succeeded", "unavailable", "failed", "expired", "cancelled"):
            self.assertIsNone(waiting_request("mobile_calendar_create", tool_result(status=status)))
        self.assertIsNone(waiting_request("mobile_devices", tool_result()))
        self.assertIsNone(waiting_request("terminal", tool_result()))
        self.assertIsNone(waiting_request("mobile_calendar_create", "not json pending"))
        self.assertIsNone(waiting_request("mobile_calendar_create", json.dumps({"status": "pending"})))

    def test_the_alert_says_what_waits_and_where(self):
        request = waiting_request("mobile_calendar_create", tool_result())
        self.assertEqual(alert_fields(request), {"title": "Waiting on your iPhone",
                                                 "body": "Wants to add an event to your Calendar. Open Moonstone on your iPhone to answer.",
                                                 "requestId": "req-1"})
        request = waiting_request("mobile_new_thing", tool_result(operation="new.thing", name="Mac (Moonstone)"))
        self.assertEqual(alert_fields(request)["body"], "Wants to use your Mac. Open Moonstone on your Mac to answer.")

    def test_reads_status_from_the_connectors_store(self):
        with tempfile.TemporaryDirectory() as home:
            store = Path(home) / STORE
            self.assertEqual(request_status(store, "req-1"), "unknown")
            store.parent.mkdir(parents=True)
            # Closed before the folder goes: Windows can't delete a file a connection holds open.
            with closing(sqlite3.connect(store)) as db, db:
                db.execute("CREATE TABLE requests (id TEXT PRIMARY KEY, status TEXT NOT NULL)")
                db.execute("INSERT INTO requests VALUES ('req-1', 'running')")
            self.assertEqual(request_status(store, "req-1"), "running")
            self.assertIsNone(request_status(store, "req-2"))


class DeviceRequestTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.devices = Devices(self.home.name)
        _, device = recipient()
        device["activities"] = [follow()]
        self.devices.change(device=device)
        self.clock, self.events, self.alerts = Timers(), [], []
        self.activities = Activities(self.devices, SimpleNamespace(submit_activity=lambda device, event, step_only=False: self.events.append(event)),
                                     now=lambda: self.clock.now, timer=self.clock.timer, threshold=20, settle=0, window=float("inf"))
        self.activities.observing = True
        self.activities.sync()
        self.statuses = {}
        self.requests = DeviceRequests(lambda kind, session, **fields: self.alerts.append((kind, session, fields)),
                                       self.activities, lambda: self.home.name, now=lambda: self.clock.now, timer=self.clock.timer,
                                       status=lambda store, request: self.statuses.get(request, "pending"))

    def tearDown(self):
        self.requests.close()
        self.activities.close()
        self.assertEqual(self.clock.pending(), [])
        self.home.cleanup()

    def phases(self):
        return [(event["event"], event["phase"]) for event in self.events]

    def test_a_pending_request_alerts_once_and_holds_its_row_at_needs_you_past_the_turn(self):
        self.activities.start(SESSION, "run")
        self.clock.tick(20)
        self.assertEqual(self.phases(), [("start", "working")])
        self.requests.finished("ios-native-test", [SESSION], "mobile_calendar_create", tool_result(expires=1320))
        self.assertEqual(self.alerts, [("device-request", "ios-native-test", {
            "title": "Waiting on your iPhone", "body": "Wants to add an event to your Calendar. Open Moonstone on your iPhone to answer.",
            "requestId": "req-1"})])
        self.assertEqual(self.phases()[-1], ("update", "needsYou"))
        # Counts down to the app's own alert closing, 3 s before the request expires.
        self.assertEqual(self.events[-1]["needsYouUntil"], 1317)
        # The agent asks again in the same turn: still the one alert.
        self.requests.finished("ios-native-test", [SESSION], "mobile_request_result", tool_result(expires=1320))
        self.assertEqual(len(self.alerts), 1)

        # The turn ends with the request still waiting: the row stays at Needs you, not Done.
        self.activities.end(SESSION, "run", "replied")
        self.assertEqual(self.phases()[-1], ("update", "needsYou"))
        self.clock.tick(3)
        self.assertNotIn("end", [event for event, _ in self.phases()])

        # The person answers on the device: the row ends as the turn did.
        self.statuses["req-1"] = "succeeded"
        self.clock.tick(3)
        self.assertEqual(self.phases()[-1], ("end", "replied"))
        self.assertEqual(self.requests.watching, {})

    def test_a_claimed_request_holds_the_row_without_an_alert(self):
        self.activities.start(SESSION, "run")
        self.clock.tick(20)
        self.requests.finished("ios-native-test", [SESSION], "mobile_health_log", tool_result(status="running"))
        self.assertEqual(self.alerts, [])
        self.assertEqual(self.phases()[-1], ("update", "needsYou"))
        self.activities.end(SESSION, "run", "replied")
        self.statuses["req-1"] = "cancelled"
        self.clock.tick(3)
        self.assertEqual(self.phases()[-1], ("end", "replied"))

    def test_device_writes_follow_their_own_store_and_name_the_change(self):
        self.activities.start(SESSION, "run")
        self.clock.tick(20)
        store = Path(self.home.name) / "moonstone-devices.db"
        self.requests.status = lambda path, request: self.statuses.get(request) if path == store else "unknown"
        for operation, words in (("contacts.save", "change a contact"), ("contacts.delete", "delete a contact"),
                                 ("contacts.merge", "merge two contacts"), ("calendar.update", "change an event in your Calendar"),
                                 ("reminders.update", "delete a reminder")):
            request = {"id": operation, "operation": operation, "name": "Mac (Moonstone)", "expires": 1320}
            self.statuses[operation] = "pending"
            for _ in range(2):
                self.requests.write_waiting("ios-native-test", [SESSION], store, request, "pending")
            self.assertIn(words, self.alerts[-1][2]["body"])
        self.assertEqual(len(self.alerts), 5)
        self.assertEqual(self.events[-1]["needsYou"], 5)
        self.activities.end(SESSION, "run", "stopped")
        self.statuses.clear()
        self.clock.tick(3)
        self.assertEqual(self.phases()[-1], ("end", "stopped"))
        mobile = waiting_request("mobile_reminder_update", tool_result(operation="reminders.update"))
        self.assertIn("change a reminder", alert_fields(mobile)["body"])

    def test_another_devices_request_holds_the_row_without_an_alert(self):
        self.activities.start(SESSION, "run")
        self.clock.tick(20)
        self.requests.finished("ios-native-test", [SESSION], "mobile_health_log", tool_result(name="Fab's iPhone"))
        self.assertEqual(self.alerts, [])
        self.assertEqual(self.phases()[-1], ("update", "needsYou"))

    def test_an_expired_request_ends_the_row(self):
        self.activities.start(SESSION, "run")
        self.clock.tick(20)
        self.requests.finished("ios-native-test", [SESSION], "mobile_calendar_create", tool_result(expires=1100))
        self.activities.end(SESSION, "run", "replied")
        # Still `pending` in the store, which marks it expired only on its next write.
        self.clock.tick(60)
        self.assertEqual(self.phases()[-1], ("update", "needsYou"))
        self.clock.tick(21)
        self.assertEqual(self.phases()[-1], ("end", "replied"))

    def test_a_turn_with_nothing_waiting_ends_as_before(self):
        self.activities.start(SESSION, "run")
        self.clock.tick(20)
        self.requests.finished("ios-native-test", [SESSION], "mobile_calendar_create", tool_result(status="succeeded"))
        self.activities.end(SESSION, "run", "replied")
        self.assertEqual(self.phases(), [("start", "working"), ("end", "replied")])
        self.assertEqual(self.alerts, [])

    def test_a_question_left_at_the_turns_end_goes_with_it(self):
        self.activities.start(SESSION, "run")
        self.clock.tick(20)
        self.activities.human(SESSION, "question-1", wait=90)
        self.requests.finished("ios-native-test", [SESSION], "mobile_calendar_create", tool_result(expires=1320))
        self.assertEqual(self.events[-1]["needsYou"], 2)
        self.activities.end(SESSION, "run", "replied")
        self.assertEqual((self.phases()[-1], self.events[-1]["needsYou"], self.events[-1]["needsYouUntil"]),
                         (("update", "needsYou"), 1, 1317))
        self.statuses["req-1"] = "succeeded"
        self.clock.tick(3)
        self.assertEqual(self.phases()[-1], ("end", "replied"))

    def test_a_new_turn_takes_over_a_request_still_waiting(self):
        self.activities.start(SESSION, "run")
        self.clock.tick(20)
        self.requests.finished("ios-native-test", [SESSION], "mobile_calendar_create", tool_result(expires=1320))
        self.activities.end(SESSION, "run", "replied")
        self.activities.start(SESSION, "next")
        self.assertEqual(self.phases()[-1], ("end", "replied"))
        self.clock.tick(1)
        self.statuses["req-1"] = "succeeded"
        self.clock.tick(20)
        self.assertEqual(self.phases()[-1][1], "working")
        self.activities.end(SESSION, "next", "replied")
        self.assertEqual(self.phases()[-1], ("end", "replied"))


    def test_a_new_turn_after_compression_ends_the_held_row_once(self):
        # Compression moved the turn to a new segment: the held run stays under the one it began on.
        segment = "agent:default:compressed"
        self.activities.start(SESSION, "run", task_id="task")
        self.clock.tick(20)
        self.activities.tool(segment, "run", "exec", "one", task_id="task")
        self.requests.finished("compressed", [segment], "mobile_calendar_create", tool_result(expires=1320))
        self.activities.end(segment, "run", "replied")
        self.activities.start(segment, "next")
        self.assertEqual(self.phases()[-1], ("end", "replied"))
        ended = len(self.events)
        self.clock.tick(20)
        self.activities.end(segment, "next", "replied")
        self.statuses["req-1"] = "succeeded"
        self.clock.tick(3)
        self.activities.sync()
        # The old turn ended once, and never comes back as a row of its own.
        self.assertEqual(self.phases()[ended:], [])

    def test_a_held_row_whose_wait_is_dropped_ends(self):
        self.activities.start(SESSION, "run")
        self.clock.tick(20)
        self.requests.finished("ios-native-test", [SESSION], "mobile_calendar_create", tool_result(expires=1320))
        self.activities.end(SESSION, "run", "replied")
        self.assertEqual(self.phases()[-1], ("update", "needsYou"))
        # A later turn's end the plugin never saw start drops the session's waits.
        self.activities.end(SESSION, "unseen", "replied")
        self.assertEqual(self.phases()[-1], ("end", "replied"))

class ObserverTests(unittest.TestCase):
    def test_post_tool_call_hands_mobile_results_to_device_requests(self):
        with patch.object(plugin, "Delivery") as delivery:
            ctx = SimpleNamespace(profile_name="default", current_cron_execution=lambda: None, turn_client=lambda: None)
            observer = plugin.Notifications(ctx, None)
            with tempfile.TemporaryDirectory() as home:
                observer.requests = DeviceRequests(observer.route, observer.activities, lambda: home, status=lambda *_: "pending")
                try:
                    observer.tool_finished(tool_name="mobile_calendar_create", result=tool_result(), session_id="chat-1", turn_id="t1")
                finally:
                    observer.requests.close()
            alert = delivery.return_value.submit.call_args.args[0]
            self.assertEqual((alert["kind"], alert["sessionKey"], alert["agentId"], alert["requestId"]),
                             ("device-request", "agent:default:chat-1", "default", "req-1"))


if __name__ == "__main__":
    unittest.main()
