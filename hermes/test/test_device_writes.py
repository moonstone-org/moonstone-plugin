from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if __package__:
    from .test_notifications import plugin, ROOT
else:
    from test_notifications import plugin, ROOT
from moonstone_test_plugin.device_writes import Conflict, Store, register

PHONE = {"name": "iPhone (Moonstone)", "operations": ["contacts.save", "calendar.update", "reminders.update"]}
SAVED = {"status": "succeeded", "data": {"id": "contact"}, "observed_at": "2026-01-02T03:04:05Z"}


class WritesTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.now = 1000
        self.store = Store(self.home, "research", clock=lambda: self.now)
        self.tools = {}
        self.stopped = threading.Event()
        self.notifications = SimpleNamespace(active=True, write_waiting=lambda *_: None)
        ctx = SimpleNamespace(register_tool=lambda **tool: self.tools.update({tool["name"]: tool}))
        register(ctx, lambda: self.home, self.notifications, self.stopped.is_set)

    def test_only_recent_devices_offer_tools_and_an_empty_home_stays_empty(self):
        def offered():
            return {name for name, tool in self.tools.items() if tool["check_fn"]()}

        self.assertEqual(offered(), set())
        self.assertEqual(list(self.home.iterdir()), [])
        store = Store(self.home)
        store.pending("phone", {**PHONE, "operations": ["calendar.update", "future.operation"]})
        self.assertEqual(offered(), {"moonstone_calendar_update"})
        if os.name != "nt":
            self.assertEqual((self.home / "moonstone-devices.db").stat().st_mode & 0o777, 0o600)
        store.pending("phone", PHONE)
        self.assertEqual(offered(), {"moonstone_calendar_update", "moonstone_reminder_delete", "moonstone_contact_save"})
        store.pending("phone", {**PHONE, "operations": []})
        self.assertEqual(offered(), set())
        self.store.pending("phone", PHONE)  # A registration from 1970.
        self.assertEqual(offered(), set())

    def test_event_times_are_the_devices_own(self):
        # The gateway can be in another time zone than the phone: 9:00 asked for is 9:00 on the phone.
        description = self.tools["moonstone_calendar_update"]["description"]
        self.assertIn("without an offset", description)
        self.assertIn("time_zone", description)

    def test_claim_four_renew_and_answer_once_even_across_connections(self):
        self.store.pending("phone", PHONE)
        ids = [self.store.enqueue("contacts.save", {"firstName": str(i)})["id"] for i in range(5)]
        other = Store(self.home, "research", clock=lambda: self.now)
        batch = other.pending("phone", PHONE)
        self.assertEqual([r["id"] for r in batch["requests"]], ids[:4])
        first = batch["requests"][0]
        self.assertEqual(first, {"id": ids[0], "profile": "research", "device_id": "phone", "operation": "contacts.save",
                                 "arguments": {"firstName": "0"}, "status": "running", "expires_at": 1300, "lease": first["lease"]})
        self.assertEqual([r["id"] for r in self.store.pending("phone", PHONE)["requests"]], ids[4:])
        self.now += 34
        self.assertEqual(other.pending("phone", PHONE)["requests"], [])
        self.now += 1
        renewed_batch = self.store.pending("phone", PHONE)["requests"]
        self.assertEqual([r["id"] for r in renewed_batch], ids[:4])
        renewed = renewed_batch[0]
        self.assertNotEqual(first["lease"], renewed["lease"])
        with self.assertRaises(Conflict):
            other.complete("phone", ids[0], {"lease": first["lease"], "result": SAVED})
        answer = {"lease": renewed["lease"], "result": SAVED}
        other.complete("phone", ids[0], answer)
        self.store.complete("phone", ids[0], {**answer, "result": dict(reversed(list(SAVED.items())))})
        with self.assertRaises(Conflict):
            other.complete("phone", ids[0], {**answer, "result": {**SAVED, "data": {}}})
        with self.assertRaises(KeyError):
            other.complete("mac", ids[0], answer)
        self.now += 36
        self.assertNotIn(ids[0], [r["id"] for r in other.pending("phone", PHONE)["requests"]])

    def test_simultaneous_polls_never_share_a_claim(self):
        self.store.pending("phone", PHONE)
        ids = [self.store.enqueue("reminders.update", {"id": str(i)})["id"] for i in range(8)]
        ready = threading.Barrier(3)

        def claim():
            ready.wait(timeout=3)
            return Store(self.home, clock=lambda: self.now).pending("phone", PHONE)["requests"]

        with ThreadPoolExecutor(max_workers=3) as pool:
            batches = [pool.submit(claim) for _ in range(3)]
            self.assertCountEqual([row["id"] for batch in batches for row in batch.result()], ids)

    def test_expiry_beats_a_lease_and_removes_an_unclaimed_request(self):
        self.store.pending("phone", PHONE)
        request = self.store.enqueue("calendar.update", {"id": "event", "delete": True})
        self.now += 299
        claimed, = self.store.pending("phone", PHONE)["requests"]
        self.store.enqueue("reminders.update", {"id": "new"})
        self.now += 1
        with self.assertRaises(Conflict):
            self.store.complete("phone", request["id"], {"lease": claimed["lease"], "result": SAVED})
        self.now += 300
        self.assertEqual(self.store.pending("phone", PHONE), {"requests": [], "cancelled": [request["id"]]})

    def test_removing_permission_cancels_even_claimed_requests_without_revival(self):
        self.store.pending("phone", PHONE)
        request = self.store.enqueue("reminders.update", {"id": "r"})
        claimed, = self.store.pending("phone", PHONE)["requests"]
        self.assertEqual(claimed["arguments"], {"id": "r", "delete": True})
        self.store.enqueue("reminders.update", {"id": "unclaimed"})
        self.store.enqueue("calendar.update", {"id": "event", "location": ""})
        batch = self.store.pending("phone", {**PHONE, "operations": ["calendar.update"]})
        self.assertEqual(batch["cancelled"], [request["id"]])
        event, = batch["requests"]
        with self.assertRaises(Conflict):
            self.store.complete("phone", request["id"], {"lease": claimed["lease"], "result": SAVED})
        self.assertEqual(self.store.pending("mac", PHONE)["cancelled"], [])
        self.now += 40
        self.assertCountEqual(self.store.pending("phone", {**PHONE, "operations": []})["cancelled"], [request["id"], event["id"]])
        self.assertEqual(self.store.pending("phone", PHONE)["requests"], [])
        self.now += 600
        self.assertEqual(self.store.pending("phone", PHONE)["cancelled"], [])

    def test_device_choice_and_types(self):
        call = self.tools["moonstone_contact_save"]["handler"]
        self.assertIn("moonstone://settings/share-with-agents", json.loads(call({}))["error"])
        self.store.pending("phone", PHONE)
        self.store.pending("mac", {"name": "Mac (Moonstone)", "operations": ["contacts.save"]})
        with self.assertRaisesRegex(ValueError, "Mac .*mac.*iPhone .*phone"):
            self.store.enqueue("contacts.save", {})
        with self.assertRaises(ValueError):
            self.store.enqueue("calendar.update", {"device_id": "mac", "id": "event"})
        args = {"emails": [{"address": "new", "current": "old"}], "phones": [{"current": "123", "remove": True}]}
        self.store.enqueue("contacts.save", {**args, "device_id": "mac"})
        self.store.enqueue("calendar.update", {"id": "event", "allDay": False})
        self.assertEqual(self.store.pending("mac", PHONE)["requests"][0]["arguments"], args)
        self.assertEqual(self.store.pending("phone", PHONE)["requests"][0]["operation"], "calendar.update")
        for bad in ({"new": "?"}, {"phones": [{"remove": 1}]}, {"urls": [{"address": "x"}]}, {"company": "x" * 32000},
                    {"firstName": None}, {"device_id": ".."}, {"addresses": "here"},
                    {"id": "a", "delete": False}, {"id": "a", "duplicateId": "b", "delete": False}):
            with self.assertRaises(ValueError):
                self.store.enqueue("contacts.save", bad)
        # What the alert for a request nobody claimed yet says is asked.
        for sent, asked in (({"id": "a", "delete": True}, "contacts.delete"), ({"id": "a", "duplicateId": "b"}, "contacts.merge"),
                            ({"id": "a", "firstName": "A"}, "contacts.save")):
            self.assertEqual(self.store.enqueue("contacts.save", {**sent, "device_id": "mac"})["operation"], asked)
        with self.assertRaises(ValueError):
            self.store.enqueue("calendar.update", {"delete": True})
        with self.assertRaises(ValueError):
            self.store.enqueue("reminders.update", {"id": "r", "delete": False})

    def start_call(self, name, args):
        store = Store(self.home)
        store.pending("phone", PHONE)
        results = []
        handler = self.tools[name]["handler"]
        worker = threading.Thread(target=lambda: results.append(json.loads(handler(args, session_id="chat"))))
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.stopped.set)
        end = time.monotonic() + 3
        while time.monotonic() < end:
            batch = store.pending("phone", PHONE)
            if batch["requests"]:
                return store, batch["requests"][0], worker, results
            time.sleep(0.01)
        self.fail("No request reached the dashboard")

    def test_device_answer_reaches_the_waiting_agent(self):
        for name, args, result, expected in (
                ("moonstone_contact_save", {"firstName": "A"}, SAVED, SAVED["data"]),
                ("moonstone_calendar_update", {"id": "e"}, {"status": "unavailable", "error": "Declined"}, {"status": "unavailable", "error": "Declined"}),
                ("moonstone_reminder_delete", {"id": "r"}, {"status": "failed", "error": "Gone"}, {"status": "failed", "error": "Gone"})):
            with self.subTest(name=name):
                store, request, worker, results = self.start_call(name, args)
                store.complete("phone", request["id"], {"lease": request["lease"], "result": result})
                worker.join(2)
                self.assertEqual(results, [expected])
                self.assertEqual(store.pending("phone", PHONE), {"requests": [], "cancelled": []})

    def test_stop_withdraws_a_claimed_request(self):
        ctx = SimpleNamespace(register_tool=lambda **tool: self.tools.update({tool["name"]: tool}))
        register(ctx, lambda: self.home, self.notifications)
        with patch.dict(sys.modules, {"tools.context": SimpleNamespace(is_interrupted=self.stopped.is_set)}):
            store, request, worker, results = self.start_call("moonstone_reminder_delete", {"id": "r"})
            self.stopped.set()
            worker.join(2)
        self.assertEqual(results[0]["status"], "failed")
        self.assertEqual(store.pending("phone", PHONE), {"requests": [], "cancelled": [request["id"]]})
        with self.assertRaises(Conflict):
            store.complete("phone", request["id"], {"lease": request["lease"], "result": SAVED})

    def test_a_stop_and_a_yes_never_both_win(self):
        self.store.pending("phone", PHONE)
        stopped, allowed = (self.store.enqueue("contacts.save", {"firstName": name})["id"] for name in ("A", "B"))
        with self.assertRaises(Conflict):
            self.store.begin("phone", stopped)  # Not claimed yet.
        claims = {r["id"]: r["lease"] for r in self.store.pending("phone", PHONE)["requests"]}
        self.assertTrue(self.store.cancel(stopped))
        with self.assertRaises(Conflict):
            self.store.begin("phone", stopped)
        with self.assertRaises(KeyError):
            self.store.begin("tablet", allowed)
        self.store.begin("phone", allowed)
        self.assertFalse(self.store.cancel(allowed))
        with self.assertRaises(Conflict):
            self.store.begin("phone", allowed)  # A reinstalled app claiming it again must not write it twice.
        self.store.pending("phone", {**PHONE, "operations": []})
        self.store.complete("phone", allowed, {"lease": claims[allowed], "result": SAVED})

    def test_wait_times_out_and_withdraws_even_a_recent_claim(self):
        self.store.pending("phone", PHONE)
        request = self.store.enqueue("reminders.update", {"id": "r"})
        self.now += 299
        self.store.pending("phone", PHONE)
        self.now += 1
        result = self.store.wait(request, lambda: False, self.fail)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.store.pending("phone", PHONE)["cancelled"], [request["id"]])

    def test_only_one_alert_while_waiting_for_a_claim(self):
        store = Store(self.home)
        store.pending("phone", PHONE)
        alerts = []

        def notify(session, path, request, status):
            alerts.append((session, path, request["operation"], status))
            claimed, = store.pending("phone", PHONE)["requests"]
            store.complete("phone", claimed["id"], {"lease": claimed["lease"], "result": SAVED})

        self.notifications.write_waiting = notify
        with patch("moonstone_test_plugin.device_writes.ALERT_AFTER", 0):
            result = self.tools["moonstone_contact_save"]["handler"]({"firstName": "A"}, session_id="chat")
        self.assertEqual(json.loads(result), SAVED["data"])
        self.assertEqual(alerts, [("chat", self.home / "moonstone-devices.db", "contacts.save", "pending")])


class DashboardTests(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_scopes_claims_and_rejects_bad_answers(self):
        try:
            from fastapi import FastAPI
            import httpx
        except ImportError:
            self.skipTest("Dashboard route tests need Hermes's FastAPI and httpx")
        spec = importlib.util.spec_from_file_location("moonstone_dashboard_test", ROOT / "dashboard/plugin_api.py")
        api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(api)
        app = FastAPI()
        app.include_router(api.router)
        with tempfile.TemporaryDirectory() as home:
            constants = SimpleNamespace(get_hermes_home=lambda: home, profile_name_for_home=lambda path: "research" if path == home else None)
            with patch.dict(sys.modules, hermes_constants=constants):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    with patch.object(plugin, "Delivery"):
                        service = plugin.Notifications(SimpleNamespace(profile_name="research"), plugin.Devices(home))
                        self.addCleanup(service.close)
                        with patch.object(api, "observer", return_value=service):
                            self.assertEqual((await client.get("/status")).json()["deviceTools"], 1)
                    pending = "/device-tools/phone/pending?profile=research"
                    for bad in ({}, {**PHONE, "operations": "contacts.save"}, {**PHONE, "name": "x" * 129}):
                        self.assertEqual((await client.post(pending, json=bad)).status_code, 400)
                    self.assertEqual((await client.post(pending, json=PHONE)).json(), {"requests": [], "cancelled": []})
                    Store(home).enqueue("contacts.save", {"firstName": "A"})
                    request, = (await client.post(pending, json=PHONE)).json()["requests"]
                    self.assertEqual(request["profile"], "research")
                    route = "/device-tools/phone/results/" + request["id"]
                    answer = {"lease": request["lease"], "result": SAVED}
                    self.assertEqual((await client.post(route + "x", json=answer)).status_code, 404)
                    self.assertEqual((await client.post(route, json={**answer, "lease": "other"})).status_code, 409)
                    for bad in ({}, {"status": "succeeded"}, {**SAVED, "data": []}, {**SAVED, "extra": 1},
                                {**SAVED, "observed_at": 1}, {**SAVED, "data": {"name": "a" * 128000}}, {**SAVED, "error": "x" * 256000}):
                        self.assertEqual((await client.post(route, json={**answer, "result": bad})).status_code, 400)
                    for _ in range(2):
                        self.assertEqual((await client.post(route, json=answer)).json(), {"ok": True})
                    constants.profile_name_for_home = lambda _: None
                    Store(home).enqueue("calendar.update", {"id": "e"})
                    request, = (await client.post(pending, json=PHONE)).json()["requests"]
                    self.assertEqual(request["profile"], "custom")
                    cancelled = await client.post(pending, json={**PHONE, "operations": []})
                    self.assertEqual(cancelled.json(), {"requests": [], "cancelled": [request["id"]]})
                    route = "/device-tools/phone/results/" + request["id"]
                    self.assertEqual((await client.post(route, json={**answer, "lease": request["lease"]})).status_code, 409)


if __name__ == "__main__":
    unittest.main()
