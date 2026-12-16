"""Routine Inbox notifications: watch Hermes's `cron_inbox` markers and alert each device once.

Hermes's `cron/inbox.py:file_run` stamps `model_config["cron_inbox"]` on the run session's live tip
and marks it unread, without firing a plugin hook. Observing those markers through Hermes's own
persistence interface (stat-gated on `state.db` / `state.db-wal` and woken right after cron turns
end) guarantees we only alert for results Hermes actually filed (after silence, retry, fence and
redaction checks) and matches `inbox.list` byte-for-byte. See README.md, "What could break between
Hermes releases".
"""

from contextlib import contextmanager
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import sqlite3
import stat
import threading
import time

LOG = logging.getLogger("moonstone.notifications")

INBOX_MARKER = "cron_inbox"
CONTINUED_MARKER = "cron_inbox_continued"
INBOX_LIST_LIMIT = 200
MAX_SEEN = 2000
MAX_CLAIMS = 4000
# Hermes's `cron/inbox.py:file_run` writes `model_config["cron_inbox"]` and `set_read(tip, False)`
# in two separate transactions; a fresh session has `last_read_at = NULL` (read) in between. Defer
# marking a newly delivered not-unread item as permanently seen during this window so the follow-up
# scan still notifies once `set_read` commits.
FRESH_UNREAD_GRACE = 60.0
# Follow-up probes after a cron turn's `on_session_end` hook: `file_run` runs in
# `_save_compose_deliver` / `cron.delivery_queue` drain right after `run_job` returns.
CRON_WAKE_OFFSETS = (0.3, 1.0, 2.5, 5.0, 10.0)

# Per-path in-process lock guarding `moonstone-inbox.db` open/init/SQLite usage so no thread ever
# opens and closes an independent file descriptor on the same inode while another thread holds a
# SQLite connection (which would release POSIX byte-range locks process-wide on Unix).
_DB_LOCKS = {}
_DB_LOCKS_GUARD = threading.Lock()


def _db_lock_for(path):
    key = os.path.normpath(os.path.abspath(str(path)))
    with _DB_LOCKS_GUARD:
        lock = _DB_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _DB_LOCKS[key] = lock
        return lock


@dataclass(frozen=True)
class InboxItem:
    claim_key: str
    session_id: str
    job_id: str
    job_name: str
    delivered_at: float
    preview: str
    unread: bool
    continued: bool


def _store_paths(home):
    """Paths whose stat changes whenever the profile's session store is written."""
    try:
        from persistence_assembly import profile_scope, store_location
        location = store_location(profile_scope(home=home))
    except Exception:
        location = Path(home) / "state.db"
    if location is None:
        return None
    db = Path(location)
    return (db, Path(str(db) + "-wal"))


def _db_signature(home):
    """Cheap stat signature of the profile's session database; None when location isn't file-backed."""
    paths = _store_paths(home)
    if paths is None:
        return None
    sig = []
    for path in paths:
        try:
            st = os.stat(path)
            sig.append((st.st_ino, st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append(None)
    return tuple(sig)


def _read_inbox_items(home, skip_sessions=frozenset()):
    """Read filed Inbox items through Hermes's persistence interface.

    Returns None when this Hermes predates Routine Inbox (`recent_model_config_key_ids` absent),
    else `(items, listed_ids, incomplete)` where `items` excludes `skip_sessions` and is ordered
    oldest-first by `delivered_at`, `listed_ids` is the full set of session ids currently in the
    200-item Inbox window, and `incomplete` is True if any item hit a transient lookup error and
    must be retried on the next scan rather than keyed under a fallback.
    """
    try:
        from persistence_assembly import open_persistence, profile_scope, store_exists
    except ImportError:
        return None
    scope = profile_scope(home=home)
    if not store_exists(scope):
        return [], set(), False
    store = open_persistence(scope)
    try:
        sessions = store.sessions
        if not hasattr(sessions, "recent_model_config_key_ids"):
            return None
        ids = [str(raw_sid) for raw_sid in sessions.recent_model_config_key_ids(INBOX_MARKER, INBOX_LIST_LIMIT)]
        listed_ids = set(ids)
        items = []
        incomplete = False
        for sid in ids:
            if sid in skip_sessions:
                continue
            record = sessions.get(sid)
            if record is None:
                continue
            config = record.model_config if isinstance(record.model_config, dict) else {}
            marker = config.get(INBOX_MARKER)
            if not isinstance(marker, dict):
                continue
            continued = bool(config.get(CONTINUED_MARKER))
            summary = sessions.summary(sid, compact_rows=True)
            unread = (record.last_read_at == 0) if continued else bool(summary is not None and summary.unread)
            lineage = ()
            if hasattr(store, "lineage"):
                try:
                    lineage = store.lineage.lineage(sid) or ()
                except Exception:
                    # Do not synthesize a different claim key on a transient lookup failure;
                    # retry on the next scan instead of risking a duplicate alert.
                    incomplete = True
                    continue
            root = str(lineage[0]) if lineage else sid
            execution_id = None
            if hasattr(sessions, "cron_run_identity"):
                try:
                    identity = sessions.cron_run_identity(root)
                    if identity is None and root != sid:
                        identity = sessions.cron_run_identity(sid)
                    execution_id = getattr(identity, "cron_execution_id", None) if identity is not None else None
                except Exception:
                    incomplete = True
                    continue
            job_id = str(marker.get("job_id") or "")
            job_name = str(marker.get("job_name") or job_id or "Routine Inbox")
            delivered_at = float(marker.get("delivered_at") or 0)
            preview = str(marker.get("preview") or "").strip()
            if execution_id:
                claim_key = f"exec:{execution_id}"
            else:
                claim_key = f"inbox:{root}:{job_id}:{int(round(delivered_at * 1000))}"
            items.append(InboxItem(
                claim_key=claim_key,
                session_id=sid,
                job_id=job_id,
                job_name=job_name,
                delivered_at=delivered_at,
                preview=preview,
                unread=unread,
                continued=continued,
            ))
        items.sort(key=lambda item: (item.delivered_at, item.session_id))
        return items, listed_ids, incomplete
    finally:
        store.close()


class InboxWatcher:
    """Watches this profile's Routine Inbox and claims at-most-once alerts per device."""

    def __init__(self, home, profile, devices, submit_to, *, poll_interval=5.0, start_worker=True,
                 reader=None, signature=None, clock=None):
        self.home = Path(home)
        self.profile = profile or "default"
        self.devices = devices
        self.submit_to = submit_to
        self.file = self.home / "moonstone-inbox.db"
        self.poll_interval = poll_interval
        self._custom_reader = reader
        self._signature = signature or _db_signature
        self._clock = clock or time.time
        self.stopping = threading.Event()
        self.wake = threading.Event()
        self.first_pass = threading.Event()
        self._lock = threading.Lock()
        self._probes = []
        self._last_sig = None
        self._supported = True
        self._devices_failed = False
        self._db_identity = None
        self._watcher_lock = None
        # Per-process cache of session_id -> claim_key already confirmed in `inbox_seen`, so idle
        # scans on a busy gateway avoid re-querying old Inbox rows while still protecting them from
        # pruning.
        self._known_sessions = {}
        self.worker = None
        if start_worker and not os.environ.get("_HERMES_CRON_EXTERNAL_WORKER"):
            self.worker = threading.Thread(target=self._work, name="moonstone-inbox", daemon=True)
            self.worker.start()
            # Let the baseline seed finish before the first cron turn completes, without holding up
            # plugin registration on a busy store.
            self.first_pass.wait(2)

    def close(self):
        self.stopping.set()
        self.wake.set()
        if self.worker is not None:
            self.worker.join(timeout=5)
        self._release_watcher_lock()

    def _acquire_watcher_lock(self):
        """Non-blocking advisory lock so a short-lived CLI process does not steal Inbox claims
        from a live gateway process. SQLite `BEGIN IMMEDIATE` still guarantees at-most-once if
        ownership transfers after a restart."""
        if self._watcher_lock is not None:
            return True
        lock_path = Path(str(self.file) + ".watcher.lock")
        flags = os.O_CREAT | os.O_RDWR
        if os.name == "nt":
            if lock_path.is_symlink():
                return False
        else:
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(lock_path, flags, 0o600)
        except OSError:
            return False
        try:
            if os.name != "nt":
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            os.close(fd)
            return False
        self._watcher_lock = fd
        return True

    def _release_watcher_lock(self):
        fd, self._watcher_lock = self._watcher_lock, None
        if fd is not None:
            try:
                if os.name == "nt":
                    import msvcrt
                    try:
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                os.close(fd)
            except OSError:
                pass

    def note_cron_ended(self):
        """A cron turn just ended; probe shortly after so `file_run`'s commit alerts promptly."""
        now = time.monotonic()
        with self._lock:
            self._probes = sorted({*(t for t in self._probes if t > now), *(now + offset for offset in CRON_WAKE_OFFSETS)})
        self.wake.set()

    def note_failed_execution(self, execution_id, session_id=""):
        """Record a failed cron execution whose `task-failed` alert already went out so a failure
        summary also filed into `cron_inbox` does not send a second push. Stored in its own table
        so noisy non-Inbox cron failures never evict rows from `inbox_seen`."""
        if not isinstance(execution_id, str) or not execution_id:
            return
        claim_key = f"exec:{execution_id}"
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        "INSERT OR IGNORE INTO inbox_failed (claim_key, failed_at) VALUES (?, ?)",
                        (claim_key, self._clock()),
                    )
                    conn.execute(
                        "DELETE FROM inbox_failed WHERE claim_key NOT IN ("
                        "SELECT claim_key FROM inbox_failed ORDER BY failed_at DESC, rowid DESC LIMIT ?)",
                        (MAX_SEEN,),
                    )
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
        except Exception:
            LOG.warning("Moonstone Inbox state unavailable while recording failed run")

    def _ensure_db_file(self):
        """Create `moonstone-inbox.db` once with mode 0600 (POSIX) or verify the existing regular file.

        Must be called while holding `_db_lock_for(self.file)` with no open SQLite connections on
        this path in this process, so any descriptor open/close happens outside SQLite lock lifetimes.
        """
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        try:
            st = os.lstat(self.file)
        except FileNotFoundError:
            if os.name == "nt" and self.file.is_symlink():
                raise ValueError("Inbox state file must be a regular file")
            try:
                fd = os.open(self.file, os.O_CREAT | os.O_EXCL | os.O_RDWR | nofollow, 0o600)
            except FileExistsError:
                st = os.lstat(self.file)
            else:
                try:
                    if os.name != "nt":
                        os.fchmod(fd, 0o600)
                    st = os.fstat(fd)
                finally:
                    os.close(fd)
                self._db_identity = (st.st_dev, st.st_ino)
                return
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("Inbox state file must be a regular file")
        identity = (st.st_dev, st.st_ino)
        if os.name == "nt":
            self._db_identity = identity
            return
        if (st.st_mode & 0o777) != 0o600 or self._db_identity != identity:
            fd = os.open(self.file, os.O_RDWR | nofollow)
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode):
                    raise ValueError("Inbox state file must be a regular file")
                if (fst.st_mode & 0o777) != 0o600:
                    os.fchmod(fd, 0o600)
                self._db_identity = (fst.st_dev, fst.st_ino)
            finally:
                os.close(fd)

    @contextmanager
    def _connect(self):
        with _db_lock_for(self.file):
            self._ensure_db_file()
            uri = Path(os.path.abspath(str(self.file))).as_uri() + "?mode=rw"
            conn = sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)
            try:
                yield conn
            finally:
                conn.close()

    @staticmethod
    def _ensure_schema(conn):
        conn.execute("CREATE TABLE IF NOT EXISTS inbox_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS inbox_seen (claim_key TEXT PRIMARY KEY, session_id TEXT NOT NULL, seen_at REAL NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS inbox_failed (claim_key TEXT PRIMARY KEY, failed_at REAL NOT NULL)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS inbox_claims ("
            "claim_key TEXT NOT NULL, device_id TEXT NOT NULL, claimed_at REAL NOT NULL, "
            "PRIMARY KEY (claim_key, device_id))"
        )

    @staticmethod
    def _prune(conn, keep_keys=()):
        """Keep the newest rows AND every claim key still in the current Inbox window so old
        seeded or already-read results never drop out and re-alert."""
        keep = tuple(sorted(set(keep_keys)))
        if keep:
            placeholders = ",".join("?" for _ in keep)
            conn.execute(
                f"DELETE FROM inbox_seen WHERE claim_key NOT IN ({placeholders}) AND claim_key NOT IN ("
                "SELECT claim_key FROM inbox_seen ORDER BY seen_at DESC, rowid DESC LIMIT ?)",
                (*keep, MAX_SEEN),
            )
            conn.execute(
                f"DELETE FROM inbox_claims WHERE claim_key NOT IN ({placeholders}) AND rowid NOT IN ("
                "SELECT rowid FROM inbox_claims ORDER BY claimed_at DESC, rowid DESC LIMIT ?)",
                (*keep, MAX_CLAIMS),
            )
        else:
            conn.execute(
                "DELETE FROM inbox_seen WHERE claim_key NOT IN ("
                "SELECT claim_key FROM inbox_seen ORDER BY seen_at DESC, rowid DESC LIMIT ?)",
                (MAX_SEEN,),
            )
            conn.execute(
                "DELETE FROM inbox_claims WHERE rowid NOT IN ("
                "SELECT rowid FROM inbox_claims ORDER BY claimed_at DESC, rowid DESC LIMIT ?)",
                (MAX_CLAIMS,),
            )

    def _read(self):
        skip = frozenset(self._known_sessions)
        if self._custom_reader is None:
            return _read_inbox_items(self.home, skip_sessions=skip)
        raw = self._custom_reader(self.home)
        if raw is None:
            return None
        if isinstance(raw, tuple):
            return raw
        items = list(raw)
        return items, {item.session_id for item in items}, False

    def _eligible_devices(self):
        if self.devices is None:
            return []
        try:
            devices = [device for device in self.devices.all() if device.get("inbox") is True]
        except Exception:
            if not self._devices_failed:
                LOG.warning("Moonstone device file unavailable for Inbox alerts")
                self._devices_failed = True
            return None
        self._devices_failed = False
        return devices

    def _build_alert(self, item):
        alert = {
            "v": 2,
            "kind": "inbox",
            "agentId": self.profile,
            "sessionKey": f"agent:{self.profile}:{item.session_id}",
            "title": item.job_name,
        }
        if item.job_id:
            alert["jobId"] = item.job_id
        if item.preview:
            alert["body"] = item.preview[:2048]
        return alert

    def scan(self, *, force=False):
        """Check for newly filed unread Inbox items and submit claimed pushes. Returns alert count."""
        if not self._supported or self.stopping.is_set():
            return 0
        sig = self._signature(self.home)
        if not force and sig is not None and sig == self._last_sig:
            return 0
        read = self._read()
        if read is None:
            self._supported = False
            return 0
        items, listed_ids, incomplete = read
        # Drop cached session ids that have fallen out of Hermes's Inbox window.
        if self._known_sessions:
            self._known_sessions = {sid: key for sid, key in self._known_sessions.items() if sid in listed_ids}
        keep_keys = set(self._known_sessions.values()) | {item.claim_key for item in items}
        now = self._clock()
        claimed = []
        with self._connect() as conn:
            self._ensure_schema(conn)
            seeded = conn.execute("SELECT value FROM inbox_meta WHERE key = 'seeded'").fetchone() is not None
            if not seeded:
                if incomplete:
                    self._last_sig = None
                    return 0
                seeded_known = {}
                conn.execute("BEGIN IMMEDIATE")
                try:
                    seeded = conn.execute("SELECT value FROM inbox_meta WHERE key = 'seeded'").fetchone() is not None
                    if not seeded:
                        for item in items:
                            conn.execute(
                                "INSERT OR IGNORE INTO inbox_seen (claim_key, session_id, seen_at) VALUES (?, ?, ?)",
                                (item.claim_key, item.session_id, now),
                            )
                            seeded_known[item.session_id] = item.claim_key
                        conn.execute("INSERT OR REPLACE INTO inbox_meta (key, value) VALUES ('seeded', '1')")
                        self._prune(conn, keep_keys)
                        conn.execute("COMMIT")
                        self._known_sessions.update(seeded_known)
                        self._last_sig = None if incomplete else sig
                        return 0
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise

            seen_known = {row[0] for row in conn.execute("SELECT claim_key FROM inbox_seen").fetchall()}
            failed_known = {row[0] for row in conn.execute("SELECT claim_key FROM inbox_failed").fetchall()}
            unseen = []
            for item in items:
                if item.claim_key in seen_known:
                    self._known_sessions[item.session_id] = item.claim_key
                else:
                    unseen.append(item)
            if not unseen:
                self._last_sig = None if incomplete else sig
                return 0

        # Defer newly delivered not-unread items briefly so Hermes's two-step `file_run`
        # (`patch_model_config_at_tip` then `set_read(tip, False)`) cannot cause a lost alert.
        deferred = []
        ready = []
        for item in unseen:
            if (item.claim_key not in failed_known
                    and not item.continued
                    and not item.unread
                    and (now - item.delivered_at) < FRESH_UNREAD_GRACE):
                deferred.append(item)
            else:
                ready.append(item)

        if not ready:
            self._last_sig = None
            return 0

        # Snapshot devices outside the SQLite write transaction so file locks are never nested.
        needs_devices = any(
            not item.continued and item.unread and item.claim_key not in failed_known
            for item in ready
        )
        eligible = self._eligible_devices() if needs_devices else []
        if eligible is None:
            self._last_sig = None
            return 0
        if self.stopping.is_set():
            return 0

        newly_known = {}
        with self._connect() as conn:
            self._ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                for item in ready:
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO inbox_seen (claim_key, session_id, seen_at) VALUES (?, ?, ?)",
                        (item.claim_key, item.session_id, now),
                    )
                    newly_known[item.session_id] = item.claim_key
                    if cur.rowcount == 0:
                        continue  # Another process already handled this result.
                    if item.continued or not item.unread:
                        continue
                    if conn.execute(
                        "SELECT 1 FROM inbox_failed WHERE claim_key = ?", (item.claim_key,)
                    ).fetchone() is not None:
                        continue
                    for device in eligible:
                        res = conn.execute(
                            "INSERT OR IGNORE INTO inbox_claims (claim_key, device_id, claimed_at) VALUES (?, ?, ?)",
                            (item.claim_key, device["id"], now),
                        )
                        if res.rowcount == 1:
                            claimed.append((device, item))
                self._prune(conn, keep_keys)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

        self._known_sessions.update(newly_known)
        self._last_sig = None if (incomplete or deferred) else sig
        for device, item in claimed:
            self.submit_to(device, self._build_alert(item))
        return len(claimed)

    def _try_scan(self, *, force=False):
        try:
            self.scan(force=force)
        except Exception:
            LOG.warning("Moonstone Inbox check is waiting for its store")

    def _next_wait(self):
        now = time.monotonic()
        with self._lock:
            while self._probes and self._probes[0] <= now:
                self._probes.pop(0)
            if self._probes:
                return max(0.05, min(self.poll_interval, self._probes[0] - now))
        return self.poll_interval

    def _work(self):
        try:
            if self._acquire_watcher_lock():
                self._try_scan(force=True)
            self.first_pass.set()
            while not self.stopping.is_set():
                if not self._supported:
                    return
                timeout = self._next_wait()
                self.wake.wait(timeout)
                self.wake.clear()
                if self.stopping.is_set():
                    return
                if not self._acquire_watcher_lock():
                    continue
                self._try_scan(force=False)
        finally:
            self.first_pass.set()
            self._release_watcher_lock()
