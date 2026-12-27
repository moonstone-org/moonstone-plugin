"""Unit and real-Hermes contract tests for Routine Inbox notifications (`plugins/hermes/inbox.py`)."""

from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if "moonstone_test_plugin" not in sys.modules:
    SPEC = importlib.util.spec_from_file_location("moonstone_test_plugin", ROOT / "__init__.py",
                                                 submodule_search_locations=[str(ROOT)])
    plugin = importlib.util.module_from_spec(SPEC)
    sys.modules[SPEC.name] = plugin
    SPEC.loader.exec_module(plugin)
else:
    plugin = sys.modules["moonstone_test_plugin"]

from moonstone_test_plugin.delivery import Delivery, Devices, registration
from moonstone_test_plugin.inbox import InboxItem, InboxWatcher
try:
    from test.test_notifications import open_record, recipient, unbase
except ImportError:
    from test_notifications import open_record, recipient, unbase


def make_item(
    session_id="cron_run_1",
    *,
    claim_key=None,
    job_id="job-1",
    job_name="Morning Digest",
    delivered_at=1_700_000_000.0,
    preview="All three builds passed.",
    unread=True,
    continued=False,
):
    return InboxItem(
        claim_key=claim_key or f"exec:exec-{session_id}",
        session_id=session_id,
        job_id=job_id,
        job_name=job_name,
        delivered_at=delivered_at,
        preview=preview,
        unread=unread,
        continued=continued,
    )


class InboxRegistrationTests(unittest.TestCase):
    def test_inbox_preference_is_optional_and_validated(self):
        _, device = recipient()
        self.assertNotIn("inbox", registration(device))
        self.assertIs(registration(dict(device, inbox=True))["inbox"], True)
        self.assertIs(registration(dict(device, inbox=False))["inbox"], False)
        for invalid in (None, 1, 0, "true", []):
            with self.assertRaises(ValueError):
                registration(dict(device, inbox=invalid))


class InboxWatcherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.devices = Devices(self.home)
        _, base = recipient("http://127.0.0.1:9")
        self.inbox_device = dict(base, id="dev-inbox", forwarder="http://127.0.0.1:9/v1/forward/dev-inbox", inbox=True)
        self.legacy_device = dict(base, id="dev-legacy", forwarder="http://127.0.0.1:9/v1/forward/dev-legacy")
        self.opt_out_device = dict(base, id="dev-off", forwarder="http://127.0.0.1:9/v1/forward/dev-off", inbox=False)
        self.devices.change(device=self.inbox_device)
        self.devices.change(device=self.legacy_device)
        self.devices.change(device=self.opt_out_device)

    def tearDown(self):
        self.temp.cleanup()

    def test_first_boot_seeds_existing_items_without_alerting_then_alerts_new_ones_once(self):
        items = [make_item("old-1", delivered_at=100.0), make_item("old-2", delivered_at=200.0)]
        sent = []
        sig = [1]
        watcher = InboxWatcher(
            self.home, "writer", self.devices, lambda dev, alert: sent.append((dev["id"], alert)),
            start_worker=False, reader=lambda _h: list(items), signature=lambda _h: (sig[0],),
        )
        # First scan baselines existing unread items without sending.
        self.assertEqual(watcher.scan(force=True), 0)
        self.assertEqual(sent, [])
        if os.name != "nt":
            self.assertEqual(watcher.file.stat().st_mode & 0o777, 0o600)

        # A new unread item alerts eligible devices only (skips legacy and inbox=False).
        sig[0] = 2
        items.append(make_item("new-1", job_id="job-digest", job_name="Daily Brief",
                               delivered_at=300.0, preview="Three items ready."))
        self.assertEqual(watcher.scan(), 1)
        self.assertEqual(len(sent), 1)
        dev_id, alert = sent[0]
        self.assertEqual(dev_id, "dev-inbox")
        self.assertEqual(alert, {
            "v": 2,
            "kind": "inbox",
            "agentId": "writer",
            "sessionKey": "agent:writer:new-1",
            "title": "Daily Brief",
            "jobId": "job-digest",
            "body": "Three items ready.",
        })

        # Rescanning (even forced) and restarting on the same DB never replays.
        self.assertEqual(watcher.scan(force=True), 0)
        restarted = InboxWatcher(
            self.home, "writer", self.devices, lambda dev, alert: sent.append((dev["id"], alert)),
            start_worker=False, reader=lambda _h: list(items), signature=lambda _h: (sig[0],),
        )
        self.assertEqual(restarted.scan(force=True), 0)
        self.assertEqual(len(sent), 1)

    def test_already_read_or_continued_items_never_alert_even_if_marked_unread_later(self):
        items = []
        sent = []
        sig = [1]
        watcher = InboxWatcher(
            self.home, "default", self.devices, lambda dev, alert: sent.append((dev["id"], alert)),
            start_worker=False, reader=lambda _h: list(items), signature=lambda _h: (sig[0],),
        )
        self.assertEqual(watcher.scan(force=True), 0)

        # Item arrives already read (or continued) -> recorded in inbox_seen, never alerts.
        sig[0] = 2
        items.append(make_item("read-1", unread=False))
        items.append(make_item("cont-1", unread=True, continued=True))
        self.assertEqual(watcher.scan(), 0)
        self.assertEqual(sent, [])

        # Marking it unread later still does not alert.
        sig[0] = 3
        items[0] = make_item("read-1", unread=True)
        self.assertEqual(watcher.scan(), 0)
        self.assertEqual(sent, [])

    def test_new_device_added_later_is_not_flooded_and_gets_subsequent_results(self):
        items = []
        sent = []
        sig = [1]
        watcher = InboxWatcher(
            self.home, "default", self.devices, lambda dev, alert: sent.append((dev["id"], alert)),
            start_worker=False, reader=lambda _h: list(items), signature=lambda _h: (sig[0],),
        )
        watcher.scan(force=True)

        sig[0] = 2
        items.append(make_item("first-run"))
        self.assertEqual(watcher.scan(), 1)
        self.assertEqual([d for d, _ in sent], ["dev-inbox"])

        # Add a second Inbox-capable device after first-run was already seen.
        _, base = recipient("http://127.0.0.1:9")
        second = dict(base, id="dev-ipad", forwarder="http://127.0.0.1:9/v1/forward/dev-ipad", inbox=True)
        self.devices.change(device=second)
        self.assertEqual(watcher.scan(force=True), 0)
        self.assertEqual(len(sent), 1)

        # Next Inbox result alerts both devices once.
        sig[0] = 3
        items.append(make_item("second-run"))
        self.assertEqual(watcher.scan(), 2)
        self.assertEqual(sorted(d for d, _ in sent[1:]), ["dev-inbox", "dev-ipad"])

    def test_concurrent_scans_claim_at_most_once_per_device(self):
        items = []
        sig = [1]
        seed = InboxWatcher(
            self.home, "default", self.devices, lambda *_: None,
            start_worker=False, reader=lambda _h: list(items), signature=lambda _h: (sig[0],),
        )
        seed.scan(force=True)

        items.append(make_item("race-run"))
        sig[0] = 2
        barrier = threading.Barrier(4)
        sent = []
        errors = []
        sent_lock = threading.Lock()

        def record(dev, alert):
            with sent_lock:
                sent.append((dev["id"], alert))

        def worker():
            try:
                w = InboxWatcher(
                    self.home, "default", self.devices, record,
                    start_worker=False, reader=lambda _h: list(items), signature=lambda _h: (sig[0],),
                )
                barrier.wait(5)
                w.scan(force=True)
            except BaseException as exc:
                with sent_lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertEqual(errors, [])
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], "dev-inbox")

    def test_stat_gating_skips_reader_when_signature_unchanged(self):
        calls = [0]
        sig = [10]

        def reader(_home):
            calls[0] += 1
            return []

        watcher = InboxWatcher(
            self.home, "default", self.devices, lambda *_: None,
            start_worker=False, reader=reader, signature=lambda _h: (sig[0],),
        )
        watcher.scan(force=True)
        self.assertEqual(calls[0], 1)
        watcher.scan()
        self.assertEqual(calls[0], 1)
        sig[0] = 11
        watcher.scan()
        self.assertEqual(calls[0], 2)

    def test_older_hermes_without_inbox_disables_watcher_cleanly(self):
        calls = [0]

        def reader(_home):
            calls[0] += 1
            return None

        watcher = InboxWatcher(
            self.home, "default", self.devices, lambda *_: None,
            start_worker=False, reader=reader, signature=lambda _h: (1,),
        )
        self.assertEqual(watcher.scan(force=True), 0)
        self.assertFalse(watcher._supported)
        self.assertEqual(watcher.scan(force=True), 0)
        self.assertEqual(calls[0], 1)

    def test_failed_execution_recorded_from_hook_suppresses_duplicate_inbox_alert(self):
        items = []
        sent = []
        sig = [1]
        watcher = InboxWatcher(
            self.home, "default", self.devices, lambda dev, alert: sent.append((dev["id"], alert)),
            start_worker=False, reader=lambda _h: list(items), signature=lambda _h: (sig[0],),
        )
        watcher.scan(force=True)

        # Hook already sent `task-failed` for exec-fail-1.
        watcher.note_failed_execution("exec-fail-1", "cron-fail-1")

        # Hermes also files a failure notice into cron_inbox for that same execution -> no duplicate push.
        sig[0] = 2
        items.append(make_item("cron-fail-1", claim_key="exec:exec-fail-1", preview="Job failed: timeout"))
        self.assertEqual(watcher.scan(), 0)
        self.assertEqual(sent, [])

        # A crash failure where the hook never ran (different execution id) still alerts.
        sig[0] = 3
        items.append(make_item("cron-crash-2", claim_key="exec:exec-crash-2", preview="Job crashed"))
        self.assertEqual(watcher.scan(), 1)
        self.assertEqual(len(sent), 1)

    def test_watcher_flock_prevents_second_process_worker_from_stealing_claims(self):
        items = []
        sent_a, sent_b = [], []
        sig = [1]
        a = InboxWatcher(
            self.home, "default", self.devices, lambda dev, alert: sent_a.append((dev["id"], alert)),
            poll_interval=0.05, start_worker=True, reader=lambda _h: list(items), signature=lambda _h: (sig[0],),
        )
        b = InboxWatcher(
            self.home, "default", self.devices, lambda dev, alert: sent_b.append((dev["id"], alert)),
            poll_interval=0.05, start_worker=True, reader=lambda _h: list(items), signature=lambda _h: (sig[0],),
        )
        try:
            self.assertIsNotNone(a._watcher_lock)
            self.assertIsNone(b._watcher_lock)
            items.append(make_item("only-a"))
            sig[0] = 2
            a.note_cron_ended()
            for _ in range(100):
                if sent_a:
                    break
                time.sleep(0.02)
            self.assertEqual(len(sent_a), 1)
            self.assertEqual(sent_b, [])
        finally:
            b.close()
            a.close()

    def test_external_cron_worker_env_skips_starting_background_watcher(self):
        with patch.dict(os.environ, {"_HERMES_CRON_EXTERNAL_WORKER": "exec-99"}):
            watcher = InboxWatcher(
                self.home, "default", self.devices, lambda *_: None,
                start_worker=True, reader=lambda _h: [], signature=lambda _h: (1,),
            )
            self.assertIsNone(watcher.worker)
            watcher.close()

    def test_ended_hook_wakes_inbox_on_completion_and_records_failure(self):
        with patch.object(plugin, "Delivery"):
            ctx = SimpleNamespace(
                profile_name="default",
                current_cron_execution=lambda: SimpleNamespace(job_id="j1", execution_id="exec-1"),
            )
            observer = plugin.Notifications(ctx, self.devices)
            observer.inbox = SimpleNamespace(
                note_cron_ended=unittest.mock.MagicMock(),
                note_failed_execution=unittest.mock.MagicMock(),
                close=unittest.mock.MagicMock(),
            )
            observer.ended(session_id="cron_s1", completed=True)
            observer.inbox.note_cron_ended.assert_called_once()
            observer.inbox.note_failed_execution.assert_not_called()

            observer.ended(session_id="cron_s2", failed=True)
            observer.inbox.note_failed_execution.assert_called_once_with("exec-1", "cron_s2")
            self.assertEqual(observer.delivery.submit.call_args.args[0]["kind"], "task-failed")
            observer.close()
            observer.inbox.close.assert_called_once()

    def test_two_step_filing_gap_defers_fresh_not_unread_item_then_alerts_once_unread(self):
        now = [1_700_000_500.0]
        items = []
        sent = []
        sig = [1]
        watcher = InboxWatcher(
            self.home, "default", self.devices, lambda dev, alert: sent.append((dev["id"], alert)),
            start_worker=False, reader=lambda _h: list(items), signature=lambda _h: (sig[0],),
            clock=lambda: now[0],
        )
        watcher.scan(force=True)

        # Scan lands between `patch_model_config_at_tip` and `set_read(tip, False)`: unread is False.
        sig[0] = 2
        items.append(make_item("two-step", delivered_at=now[0] - 0.1, unread=False))
        self.assertEqual(watcher.scan(), 0)
        self.assertEqual(sent, [])

        # `set_read(tip, False)` commits milliseconds later -> scan alerts even if sig didn't change.
        items[0] = make_item("two-step", delivered_at=now[0] - 0.1, unread=True)
        self.assertEqual(watcher.scan(), 1)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][1]["sessionKey"], "agent:default:two-step")

        # Another fresh item stays read past the 60s grace window -> recorded seen, mark-unread later stays quiet.
        sig[0] = 3
        items.append(make_item("really-read", delivered_at=now[0], unread=False))
        self.assertEqual(watcher.scan(), 0)
        now[0] += 61.0
        self.assertEqual(watcher.scan(), 0)
        items[1] = make_item("really-read", delivered_at=now[0] - 61.0, unread=True)
        sig[0] = 4
        self.assertEqual(watcher.scan(), 0)
        self.assertEqual(len(sent), 1)

    def test_pruning_and_failed_executions_never_evict_currently_listed_inbox_items(self):
        from moonstone_test_plugin import inbox as inbox_mod
        items = [make_item("seeded-1", delivered_at=100.0, unread=True)]
        sent = []
        sig = [1]
        with patch.object(inbox_mod, "MAX_SEEN", 3):
            watcher = InboxWatcher(
                self.home, "default", self.devices, lambda dev, alert: sent.append((dev["id"], alert)),
                start_worker=False, reader=lambda _h: list(items), signature=lambda _h: (sig[0],),
            )
            watcher.scan(force=True)
            # Flood failed executions (e.g. noisy Telegram cron job): isolated table never evicts inbox_seen.
            for i in range(10):
                watcher.note_failed_execution(f"noisy-fail-{i}")
            # Add more new Inbox items than MAX_SEEN while keeping seeded-1 in the Inbox window.
            for i in range(5):
                sig[0] += 1
                items.append(make_item(f"fresh-{i}", delivered_at=200.0 + i, unread=True))
                self.assertEqual(watcher.scan(), 1)
            # Rescan: seeded-1 must STILL be protected and never re-alert!
            sig[0] += 1
            self.assertEqual(watcher.scan(), 0)
            self.assertEqual([a["sessionKey"] for _, a in sent], [f"agent:default:fresh-{i}" for i in range(5)])

    def test_transient_identity_lookup_error_skips_item_without_fallback_duplicate(self):
        from moonstone_test_plugin import inbox as inbox_mod

        class FlakySessions:
            def __init__(self):
                self.fail_identity = True
            def recent_model_config_key_ids(self, marker, limit):
                return ["cron_flaky"]
            def get(self, sid):
                return SimpleNamespace(
                    model_config={"cron_inbox": {"job_id": "j1", "job_name": "Flaky Job", "delivered_at": 500.0, "preview": "Ok"}},
                    last_read_at=0,
                )
            def summary(self, sid, compact_rows=True):
                return SimpleNamespace(unread=True)
            def cron_run_identity(self, sid):
                if self.fail_identity:
                    raise sqlite3.OperationalError("database is locked")
                return SimpleNamespace(cron_execution_id="exec-flaky-1")

        sessions = FlakySessions()
        fake_store = SimpleNamespace(
            sessions=sessions,
            lineage=SimpleNamespace(lineage=lambda sid: (sid,)),
            close=lambda: None,
        )
        fake_mod = SimpleNamespace(
            open_persistence=lambda scope: fake_store,
            profile_scope=lambda home=None: home,
            store_exists=lambda scope: True,
        )
        sent = []
        sig = [1]
        with patch.dict(sys.modules, {"persistence_assembly": fake_mod}):
            # Seed with empty store first.
            watcher = InboxWatcher(self.home, "default", self.devices, lambda dev, alert: sent.append((dev["id"], alert)),
                                   start_worker=False, signature=lambda _h: (sig[0],))
            with patch.object(sessions, "recent_model_config_key_ids", return_value=[]):
                watcher.scan(force=True)
            # New item arrives (db sig changes), scan hits OperationalError -> skips item and clears _last_sig.
            sig[0] = 2
            self.assertEqual(watcher.scan(), 0)
            self.assertEqual(sent, [])
            # Next scan retries even with unchanged sig -> succeeds cleanly under exec:exec-flaky-1 and alerts once.
            sessions.fail_identity = False
            self.assertEqual(watcher.scan(), 1)
            self.assertEqual(len(sent), 1)
            # Third scan skips cached session id entirely without re-querying.
            with patch.object(sessions, "get", side_effect=AssertionError("cached session should not be re-read")):
                self.assertEqual(watcher.scan(force=True), 0)
            with closing(sqlite3.connect(watcher.file)) as conn:
                keys = {row[0] for row in conn.execute("SELECT claim_key FROM inbox_claims").fetchall()}
                self.assertEqual(keys, {"exec:exec-flaky-1"})

    def test_transient_device_file_error_retries_without_marking_seen(self):
        """R2.1: a failed devices.all() read must not commit inbox_seen with zero alerts."""
        items = []
        sig = [1]
        sent = []
        watcher = InboxWatcher(self.home, "default", self.devices, lambda dev, alert: sent.append((dev["id"], alert)),
                               start_worker=False, reader=lambda _h: list(items), signature=lambda _h: (sig[0],))
        watcher.scan(force=True)

        sig[0] = 2
        items.append(make_item("cron_dev_err", claim_key="exec:dev-err", delivered_at=2000.0))
        with patch.object(self.devices, "all", side_effect=OSError("EMFILE")), \
                self.assertLogs("moonstone.notifications", level="WARNING") as logs:
            self.assertEqual(watcher.scan(), 0)
            self.assertEqual(watcher.scan(), 0)
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(sent, [])

        # Once devices.all() recovers, the next scan (even with unchanged sig) claims and alerts.
        self.assertEqual(watcher.scan(), 1)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][1]["sessionKey"], "agent:default:cron_dev_err")

    def test_committed_claims_still_submit_if_stopping_fires_after_commit(self):
        """R2.2: once inbox_claims commit, shutting down the watcher must not drop submit_to."""
        items = []
        sig = [1]
        sent = []
        watcher = InboxWatcher(self.home, "default", self.devices, lambda dev, alert: sent.append((dev["id"], alert)),
                               start_worker=False, reader=lambda _h: list(items), signature=lambda _h: (sig[0],))
        watcher.scan(force=True)

        sig[0] = 2
        items.append(make_item("cron_stop_race", claim_key="exec:stop-race", delivered_at=2000.0))

        # Simulate close() setting `stopping` immediately after the write transaction commits.
        original_prune = watcher._prune

        def stop_during_commit(conn, keep_keys=()):
            original_prune(conn, keep_keys)
            watcher.stopping.set()

        with patch.object(watcher, "_prune", side_effect=stop_during_commit):
            self.assertEqual(watcher.scan(), 1)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][1]["sessionKey"], "agent:default:cron_stop_race")

    def test_failed_execution_filed_to_inbox_stays_suppressed_after_failed_table_rolls_over(self):
        """A failed execution filed into Inbox gets recorded in inbox_seen so rolling inbox_failed
        never lets it replay across restarts."""
        items = []
        sig = [1]
        sent = []
        watcher = InboxWatcher(self.home, "default", self.devices, lambda dev, alert: sent.append((dev["id"], alert)),
                               start_worker=False, reader=lambda _h: list(items), signature=lambda _h: (sig[0],))
        watcher.scan(force=True)

        watcher.note_failed_execution("exec-fail-inbox")
        sig[0] = 2
        items.append(make_item("cron_fail_inbox", claim_key="exec:exec-fail-inbox", delivered_at=2000.0))
        self.assertEqual(watcher.scan(), 0)
        self.assertEqual(sent, [])

        # Evict everything from inbox_failed, restart watcher (empty _known_sessions), and rescan.
        with closing(sqlite3.connect(watcher.file)) as conn:
            conn.execute("DELETE FROM inbox_failed")
            conn.commit()
        restarted = InboxWatcher(self.home, "default", self.devices, lambda dev, alert: sent.append((dev["id"], alert)),
                                 start_worker=False, reader=lambda _h: list(items), signature=lambda _h: (sig[0],))
        self.assertEqual(restarted.scan(force=True), 0)
        self.assertEqual(sent, [])

    def test_db_rejects_symlink_and_tightens_existing_permissions(self):
        """R4.1: moonstone-inbox.db rejects symlinks and tightens loose permissions via fd."""
        target = self.home / "outside.db"
        target.write_text("do-not-touch", encoding="utf-8")
        watcher = InboxWatcher(self.home, "default", self.devices, lambda *_: None,
                               start_worker=False, reader=lambda _h: [], signature=lambda _h: (1,))
        linked = False
        try:
            (self.home / "moonstone-inbox.db").symlink_to(target)
            linked = True
        except OSError:
            if os.name != "nt":
                raise
        if linked:
            with self.assertRaises(ValueError):
                watcher.scan(force=True)
            self.assertEqual(target.read_text(encoding="utf-8"), "do-not-touch")
            (self.home / "moonstone-inbox.db").unlink()

        if os.name != "nt":
            # Regular file with overly loose permissions -> tightened to 0600.
            (self.home / "moonstone-inbox.db").touch(mode=0o644)
            os.chmod(self.home / "moonstone-inbox.db", 0o644)
            self.assertEqual(watcher.scan(force=True), 0)
            self.assertEqual(watcher.file.stat().st_mode & 0o777, 0o600)
        else:
            self.assertEqual(watcher.scan(force=True), 0)


class InboxDeliveryAndPrivacyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.devices = Devices(self.home)
        self.received = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                owner.received.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        # Closing waits out one poll, half a second by default.
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        self.thread.start()
        origin = f"http://127.0.0.1:{self.server.server_port}"
        self.priv_text, d1 = recipient(origin)
        self.priv_private, d2 = recipient(origin)
        self.dev_text = dict(d1, id="dev-text", forwarder=f"{origin}/v1/forward/dev-text", text=True, inbox=True)
        self.dev_private = dict(d2, id="dev-private", forwarder=f"{origin}/v1/forward/dev-private", text=False, inbox=True)
        self.devices.change(device=self.dev_text)
        self.devices.change(device=self.dev_private)
        self.delivery = Delivery(self.devices)

    def tearDown(self):
        self.delivery.close()
        self.delivery.worker.join(2)
        self.server.shutdown()
        self.server.server_close()
        self.temp.cleanup()

    def test_sealed_inbox_push_respects_text_preference_per_device(self):
        items = []
        sig = [1]
        watcher = InboxWatcher(
            self.home, "writer", self.devices, self.delivery.submit_to,
            start_worker=False, reader=lambda _h: list(items), signature=lambda _h: (sig[0],),
        )
        watcher.scan(force=True)

        sig[0] = 2
        items.append(make_item("cron_42", job_id="job-news", job_name="Morning News",
                               preview="Secret briefing details"))
        self.assertEqual(watcher.scan(), 2)
        self.delivery.pending.join()

        by_path = {path: env for path, env in self.received}
        self.assertEqual(set(by_path), {"/v1/forward/dev-text", "/v1/forward/dev-private"})
        self.assertEqual(by_path["/v1/forward/dev-text"]["kind"], "alert")
        self.assertEqual(by_path["/v1/forward/dev-private"]["kind"], "alert")

        opened_text = open_record(unbase(by_path["/v1/forward/dev-text"]["sealed"]),
                                  self.priv_text, unbase(self.dev_text["auth"]))
        self.assertEqual(opened_text["kind"], "inbox")
        self.assertEqual(opened_text["title"], "Morning News")
        self.assertEqual(opened_text["body"], "Secret briefing details")
        self.assertEqual(opened_text["sessionKey"], "agent:writer:cron_42")
        self.assertEqual(opened_text["agentId"], "writer")
        self.assertEqual(opened_text["jobId"], "job-news")

        opened_private = open_record(unbase(by_path["/v1/forward/dev-private"]["sealed"]),
                                     self.priv_private, unbase(self.dev_private["auth"]))
        self.assertEqual(opened_private["kind"], "inbox")
        self.assertEqual(opened_private["sessionKey"], "agent:writer:cron_42")
        self.assertEqual(opened_private["agentId"], "writer")
        self.assertEqual(opened_private["jobId"], "job-news")
        self.assertNotIn("title", opened_private)
        self.assertNotIn("body", opened_private)

    def test_queued_inbox_push_rereads_current_device_preferences_before_sealing(self):
        """R4.2: flipping text=False or removing a device while queued takes effect before sealing."""
        gate = threading.Event()
        entered = threading.Event()
        real_all = self.devices.all
        call_count = [0]

        def gated_all():
            call_count[0] += 1
            if call_count[0] == 1:
                entered.set()
                gate.wait(5)
            return real_all()

        # Pause delivery worker on a dummy queued item while we enqueue two targeted alerts and
        # mutate device registrations underneath.
        with patch.object(self.devices, "all", side_effect=gated_all):
            self.delivery.submit({"v": 2, "kind": "reply", "sessionKey": "agent:writer:blocker"})
            self.assertTrue(entered.wait(2))
            alert = {"v": 2, "kind": "inbox", "agentId": "writer",
                     "sessionKey": "agent:writer:cron_99", "title": "Secret Title", "body": "Secret Body"}
            self.delivery.submit_to(self.dev_text, alert)
            self.delivery.submit_to(self.dev_private, alert)
            # Flip dev-text to text=False, and remove dev-private before worker dequeues them.
            self.devices.change(device=dict(self.dev_text, text=False))
            self.devices.change(remove=self.dev_private)
            gate.set()
            self.delivery.pending.join()

        inbox_posts = [(path, env) for path, env in self.received if path == "/v1/forward/dev-text"]
        # First post may be the blocker reply; open all posts to dev-text and inspect the inbox one.
        opened = [open_record(unbase(env["sealed"]), self.priv_text, unbase(self.dev_text["auth"]))
                  for _, env in inbox_posts]
        inbox_opened = [o for o in opened if o.get("kind") == "inbox"]
        self.assertEqual(len(inbox_opened), 1)
        self.assertNotIn("title", inbox_opened[0])
        self.assertNotIn("body", inbox_opened[0])
        # Removed dev-private must receive no inbox push.
        private_opened = [open_record(unbase(env["sealed"]), self.priv_private, unbase(self.dev_private["auth"]))
                          for path, env in self.received if path == "/v1/forward/dev-private"]
        self.assertEqual([o for o in private_opened if o.get("kind") == "inbox"], [])


class RealHermesInboxContractTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("MOONSTONE_HERMES_SOURCE"), "Set MOONSTONE_HERMES_SOURCE to the Hermes source checkout")
    def test_real_hermes_file_run_compression_and_read_dedupe(self):
        result = subprocess.run([sys.executable, str(Path(__file__).resolve()), "probe"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


def run_probe():
    """Run against a real Hermes source tree (`MOONSTONE_HERMES_SOURCE`): file_run, compression tip,
    mark read/unread dedupe, and exec claim key."""
    source = os.environ["MOONSTONE_HERMES_SOURCE"]
    sys.path.insert(0, source)
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        os.environ["HERMES_HOME"] = str(home)
        os.environ["MOONSTONE_FORWARDER_ORIGIN"] = "http://127.0.0.1:9"

        from dataclasses import asdict, replace
        from cron import inbox as hermes_inbox
        from gateway import session_inbox
        from gateway.session_local import commit_local_session
        from gateway.session_policy import build_policy
        from persistence.authority.bindings import cron_request_id, local_session_id
        from persistence.authority.vocabulary import CRON_PRINCIPAL_ID
        from persistence.conversation.lineage import CompressionChild
        from persistence.conversation.messages import NewMessage
        from persistence_assembly import open_persistence, profile_scope

        devices = Devices(home)
        _, base = recipient("http://127.0.0.1:9")
        dev = dict(base, id="dev-1", forwarder="http://127.0.0.1:9/v1/forward/dev-1", inbox=True)
        devices.change(device=dev)

        def create_cron_run(store, epoch, job_id, execution_id, reply_text):
            req_id = cron_request_id(job_id, execution_id)
            sid = local_session_id("default", CRON_PRINCIPAL_ID, req_id)
            policy = build_policy({"source": "cli", "request_id": req_id, "toolsets": [], "cwd": str(home)}, {})
            policy = replace(policy, source="cron", platform="cron", request_json=json.dumps(
                {"cron_job": {"id": job_id}, "extra_prompt": None, "request_id": req_id}))
            route = f"agent:main:local:dm:{sid}"
            origin = {"platform": "local", "chat_id": sid, "user_id": CRON_PRINCIPAL_ID, "chat_type": "dm", "profile": None}
            entry = {"session_key": route, "session_id": sid, "created_at": "2026-01-01T00:00:00",
                     "updated_at": "2026-01-01T00:00:00", "origin": origin, "platform": "local"}
            commit_local_session(store, epoch=epoch, receipt={
                "profile_id": "default", "principal_id": CRON_PRINCIPAL_ID, "request_id": req_id,
                "session_id": sid, "route": route, "entry": entry, "policy": asdict(policy)})
            store.admissions.admit(
                epoch=epoch, principal_id=CRON_PRINCIPAL_ID, session_id=sid,
                request_id=req_id, payload={"text": ""},
            )
            store.messages.append(sid, NewMessage(role="assistant", content=reply_text))
            return sid

        # Create a seeded run session before watcher starts.
        store = open_persistence(profile_scope(home=home))
        try:
            epoch = store.runtime.begin_epoch(instance_id="inbox-probe")
            old_sid = create_cron_run(store, epoch, "job-old", "exec-old", "Old result")
            store.sessions.end(old_sid, "cron_complete")
            err = hermes_inbox.file_run({"id": "job-old", "name": "Old Job", "execution_id": "exec-old"}, "Old result")
            assert err is None, f"file_run failed: {err} (runs={store.sessions.list_cron_job_runs('job-old')})"
        finally:
            store.close()

        sent = []
        watcher = InboxWatcher(home, "default", devices, lambda d, alert: sent.append((d["id"], alert)), start_worker=False)
        assert watcher.scan(force=True) == 0, f"Seeded item must not alert: {sent}"

        # File a new run with compression (root -> child tip).
        store = open_persistence(profile_scope(home=home))
        try:
            root_sid = create_cron_run(store, epoch, "job-weekly", "exec-weekly-1", "Part 1")
            assert store.coordination.try_acquire_compression_lock(session_id=root_sid, holder="test")
            store.lineage.publish_compression_child(
                root_sid,
                CompressionChild(session_id="cron_tip", source="cron"),
                [NewMessage(role="assistant", content="Final weekly summary")],
                compression_lock_holder="test",
            )
            store.sessions.end("cron_tip", "cron_complete")
            assert hermes_inbox.file_run(
                {"id": "job-weekly", "name": "Weekly Report", "execution_id": "exec-weekly-1"},
                "Final weekly summary",
            ) is None
        finally:
            store.close()

        assert watcher.scan() == 1, f"Expected 1 Inbox alert, got {sent}"
        _, alert = sent[0]
        assert alert["kind"] == "inbox", alert
        assert alert["sessionKey"] == "agent:default:cron_tip", f"Expected live tip session id, got {alert}"
        assert alert["title"] == "Weekly Report", alert
        assert alert["body"] == "Final weekly summary", alert
        assert alert["jobId"] == "job-weekly", alert

        # Rescan, mark read, then mark unread again -> zero duplicate alerts.
        assert watcher.scan(force=True) == 0
        store = open_persistence(profile_scope(home=home))
        try:
            session_inbox._mark(store, "cron_tip", True)
            session_inbox._mark(store, "cron_tip", False)
            # Reopening and compressing after continuation carries `cron_inbox` onto a grandchild -> zero duplicate.
            store.sessions.reopen("cron_tip")
            store.sessions.patch_model_config_at_tip("cron_tip", {"cron_inbox_continued": True})
            assert store.coordination.try_acquire_compression_lock(session_id="cron_tip", holder="test2")
            store.lineage.publish_compression_child(
                "cron_tip",
                CompressionChild(session_id="cron_tip_2", source="cron"),
                [NewMessage(role="assistant", content="Compacted again")],
                compression_lock_holder="test2",
            )
        finally:
            store.close()
        assert watcher.scan(force=True) == 0, f"Mark-unread or recompression must not replay: {sent}"

        # Verify DB file has 0600 permissions (POSIX) and exec claim key was recorded.
        if os.name != "nt":
            assert (watcher.file.stat().st_mode & 0o777) == 0o600
        with closing(sqlite3.connect(watcher.file)) as conn:
            keys = {row[0] for row in conn.execute("SELECT claim_key FROM inbox_claims").fetchall()}
            assert keys == {"exec:exec-weekly-1"}, keys

        # Chat-delivered automation (`moonstone:<chat>`) stays on `reply` and writes no `cron_inbox`.
        import asyncio
        from moonstone_test_plugin.cron import CronDelivery
        chat_alerts = []
        store = open_persistence(profile_scope(home=home))
        try:
            store.sessions.create_exclusive("chat_target", source="moonstone", title="Project Chat")
        finally:
            store.close()
        cron_delivery = CronDelivery(home, lambda kind, session, **fields: chat_alerts.append((kind, session, fields)))
        try:
            res = asyncio.run(cron_delivery.send(None, "chat_target", "Chat-delivered output"))
            assert res["success"], res
            cron_delivery.flush()
        finally:
            cron_delivery.close()
        assert [k for k, _, _ in chat_alerts] == ["reply"], chat_alerts
        assert watcher.scan(force=True) == 0, f"Chat delivery must never trigger inbox push: {sent}"


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "probe":
        run_probe()
    else:
        unittest.main()
