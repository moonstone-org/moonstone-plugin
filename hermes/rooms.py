"""Hermes Group Room notifications: watch Hermes room databases (`shared-state.db` on standalone
and `state.db` on Gateway Webapp, tables `hosted_rooms` + `hosted_room_events`) and live pending
room approvals, alerting each opted-in device at most once.

Hermes runs room member turns on hidden sessions (`source == "bot_room"`), so ordinary session
hooks are suppressed for those turns. Instead, this watcher observes durable room log completions
(`room.activity` settled/bounded, `turn.failed`) via plain read-only SQLite SQL (identical schema
across Hermes v0.22.7 and v1.0.x) and live in-process pending approvals via
`tui_gateway.hosted_room_service.live_room_services()`. State and per-device claims live in one
install-wide `<hermes_root>/moonstone-rooms.db` (mode 0600) so multi-profile gateways never
double-alert a device registered on more than one member profile.
"""

from contextlib import contextmanager
from dataclasses import dataclass
import importlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import stat
import sys
import threading
import time

LOG = logging.getLogger("moonstone.notifications")

ROOM_SESSION_SOURCE = "bot_room"
MAX_CLAIMS = 4000
MAX_EVENTS_PER_SCAN = 200
WAKE_OFFSETS = (0.25, 1.0, 2.5)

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


def is_room_session(platform="", *, ctx=None, session_key=""):
    """Return True when a Hermes lifecycle or human-input hook is firing for a hidden room member turn."""
    if isinstance(platform, str) and platform == ROOM_SESSION_SOURCE:
        return True
    if isinstance(session_key, str) and f":{ROOM_SESSION_SOURCE}:" in session_key:
        return True
    if os.environ.get("HERMES_SESSION_SOURCE") == ROOM_SESSION_SOURCE:
        return True
    try:
        # A room approval arrives as a local DM. Only the turn's surface identifies the
        # hidden member session. See README.md, "What could break between Hermes releases".
        surface = getattr(ctx, "session_surface", None)
        if platform == "local" and callable(surface) and surface() == ROOM_SESSION_SOURCE:
            return True
        ctx_mod = importlib.import_module("gateway.session_context")
        getter = getattr(ctx_mod, "get_session_env", None)
        if callable(getter):
            for var in ("HERMES_SESSION_SOURCE", "HERMES_SESSION_PLATFORM"):
                if getter(var) == ROOM_SESSION_SOURCE:
                    return True
    except Exception:
        pass
    return False


@dataclass(frozen=True)
class RoomAlert:
    claim_key: str
    room_id: str
    kind: str
    title: str
    body: str
    agent_id: str
    approval_id: str = ""


def _room_db_candidates(root, home=None):
    """Candidate SQLite databases that may hold `hosted_rooms` (standalone `shared-state.db`,
    Gateway Webapp root `state.db`, or profile-local `state.db`)."""
    raw = [Path(root) / "shared-state.db", Path(root) / "state.db"]
    if home is not None:
        raw.append(Path(home) / "state.db")
    # A room stays in its creator's store even after that profile leaves the room.
    # Both scans filter the roster by local membership before reading or alerting.
    profiles = Path(root) / "profiles"
    if not profiles.is_symlink():
        raw.extend(db for db in sorted(profiles.glob("*/state.db"))
                   if not db.parent.is_symlink() and not db.is_symlink() and db.is_file())
    seen = set()
    result = []
    for path in raw:
        key = os.path.normpath(os.path.abspath(str(path)))
        if key not in seen:
            seen.add(key)
            result.append(path)
    return result


def _shared_db_paths(root, home=None):
    paths = []
    for db in _room_db_candidates(root, home):
        paths.append(db)
        paths.append(Path(str(db) + "-wal"))
    return tuple(paths)


def _shared_db_signature(root, home=None):
    """Cheap stat signature of candidate room databases + `-wal` plus live approval sig."""
    sig = []
    for path in _shared_db_paths(root, home):
        try:
            st = os.stat(path)
            sig.append((st.st_ino, st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append(None)
    return (tuple(sig), _live_approvals_signature())


def _live_services():
    services = []
    seen = set()
    try:
        mod = importlib.import_module("tui_gateway.hosted_room_service")
        getter = getattr(mod, "live_room_services", None)
        if callable(getter):
            for svc in getter():
                if id(svc) not in seen:
                    seen.add(id(svc))
                    services.append(svc)
    except Exception:
        pass
    # Hermes v0.22.7 has no `live_room_services()`; inspect the standalone singleton and any
    # gateway-owned `CanonicalHostedRoomService` instances mounted on serving authorities.
    try:
        mg = importlib.import_module("tui_gateway.methods_groups")
        getter = getattr(mg, "get_hosted_room_service", None)
        svc = getter() if callable(getter) else None
        if svc is not None and id(svc) not in seen:
            seen.add(id(svc))
            services.append(svc)
    except Exception:
        pass
    for mod_name, attr, is_ref in (
        ("gateway.run", "_gateway_runner_ref", True),
        ("gateway.run_api", "_ACTIVE_RUNNER", False),
    ):
        mod = sys.modules.get(mod_name)
        if mod is None:
            continue
        raw = getattr(mod, attr, None)
        try:
            runner = raw() if (is_ref and callable(raw)) else raw
        except Exception:
            runner = None
        if runner is None:
            continue
        try:
            sa = sys.modules.get("gateway.session_authorities") or importlib.import_module("gateway.session_authorities")
            auths = sa.all_authorities(runner)
        except Exception:
            continue
        for authority in auths or ():
            svc = getattr(authority, "hosted_room_service", None)
            if svc is not None and id(svc) not in seen:
                seen.add(id(svc))
                services.append(svc)
    return services


def _live_approvals_signature():
    """Lightweight fingerprint of pending room approvals held in memory by live room services."""
    parts = []
    for svc in _live_services():
        fn = getattr(svc, "live_status_sig", None)
        if callable(fn):
            try:
                sig = fn()
            except Exception:
                continue
            if isinstance(sig, dict):
                for room_id, entries in sorted(sig.items()):
                    if not room_id:
                        continue
                    approvals = tuple(
                        e for e in entries
                        if isinstance(e, tuple) and e and e[0] in ("action", "pending")
                    )
                    if approvals:
                        parts.append((room_id, approvals))
            continue
        # Hermes v0.22.7 fallback: snapshot `_pending_actions` directly under its lock if exposed.
        pending = getattr(svc, "_pending_actions", None)
        if isinstance(pending, dict):
            lock = getattr(svc, "_state_lock", None) or getattr(svc, "_policy_lock", None)
            try:
                if lock is not None:
                    with lock:
                        items = list(pending.items())
                else:
                    items = list(pending.items())
            except Exception:
                continue
            by_room = {}
            for key, action in items:
                if not isinstance(key, tuple) or len(key) < 2 or not isinstance(action, dict):
                    continue
                room_id, member_id = key[0], key[1]
                if not room_id:
                    continue
                by_room.setdefault(room_id, []).append(
                    ("action", str(member_id), repr(sorted(action.items())))
                )
            for room_id, entries in sorted(by_room.items()):
                parts.append((room_id, tuple(sorted(entries))))
    return tuple(parts)


def _member_display_name(members, member_id, actor=None):
    if isinstance(actor, dict):
        name = actor.get("display_name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    for member in members:
        if member.get("member_id") == member_id or member.get("profile") == member_id:
            for field in ("display_name", "handle", "profile"):
                val = member.get(field)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return member_id or "Agent"


def _member_profile(members, member_id, actor=None, default="default"):
    if isinstance(actor, dict):
        prof = actor.get("profile")
        if isinstance(prof, str) and prof.strip():
            return prof.strip()
    for member in members:
        if member.get("member_id") == member_id or member.get("profile") == member_id:
            prof = member.get("profile")
            if isinstance(prof, str) and prof.strip():
                return prof.strip()
    return default


def _room_has_local_profile(members, profile):
    for member in members:
        if not isinstance(member, dict):
            continue
        target = member.get("target")
        if isinstance(target, dict) and target.get("kind") == "peer":
            continue
        if member.get("profile") == profile:
            return True
    return False


def _room_display_name(raw_name, members):
    if isinstance(raw_name, str) and raw_name.strip():
        return raw_name.strip()
    names = []
    for member in members:
        if isinstance(member, dict):
            label = member.get("display_name") or member.get("handle") or member.get("profile")
            if isinstance(label, str) and label.strip():
                names.append(label.strip())
    return ", ".join(names) if names else "Group chat"


def _read_rooms_from_db(db_path, profile, cursors, rooms_info, events_by_room, latest_seqs):
    if not db_path.exists():
        return False
    uri = Path(os.path.abspath(str(db_path))).as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('hosted_rooms', 'hosted_room_events')"
            ).fetchall()
        }
        if "hosted_rooms" not in tables or "hosted_room_events" not in tables:
            return False
        rows = conn.execute(
            "SELECT room_id, name, members_json, next_seq FROM hosted_rooms WHERE disbanded_at IS NULL"
        ).fetchall()
        for room_id, raw_name, members_json, next_seq in rows:
            try:
                members = json.loads(members_json) if isinstance(members_json, str) else []
            except ValueError:
                members = []
            if not isinstance(members, list) or not _room_has_local_profile(members, profile):
                continue
            high_water = max(0, int(next_seq or 1) - 1)
            if room_id in latest_seqs and latest_seqs[room_id] >= high_water:
                continue
            rooms_info[room_id] = {
                "name": _room_display_name(raw_name, members),
                "members": members,
            }
            latest_seqs[room_id] = high_water
            since_seq = cursors.get(room_id, 0)
            if high_water <= since_seq:
                continue
            ev_rows = conn.execute(
                "SELECT seq, event_id, kind, actor_json, payload_json "
                "FROM hosted_room_events WHERE room_id = ? AND seq > ? "
                "ORDER BY seq ASC LIMIT ?",
                (room_id, since_seq, MAX_EVENTS_PER_SCAN),
            ).fetchall()
            if not ev_rows:
                continue
            parsed = []
            for seq, event_id, kind, actor_json, payload_json in ev_rows:
                try:
                    actor = json.loads(actor_json) if isinstance(actor_json, str) else {}
                except ValueError:
                    actor = {}
                try:
                    payload = json.loads(payload_json) if isinstance(payload_json, str) else {}
                except ValueError:
                    payload = {}
                parsed.append({
                    "seq": int(seq),
                    "event_id": str(event_id),
                    "kind": str(kind),
                    "actor": actor if isinstance(actor, dict) else {},
                    "payload": payload if isinstance(payload, dict) else {},
                })
            # Fetch recent member replies prior to this batch (for discussions spanning a batch
            # boundary); `_derive_event_alerts` merges them with all `message.member` rows in `parsed`.
            first_batch_seq = parsed[0]["seq"]
            recent_member_rows = conn.execute(
                "SELECT seq, event_id, actor_json, payload_json "
                "FROM hosted_room_events WHERE room_id = ? AND kind = 'message.member' AND seq < ? "
                "ORDER BY seq DESC LIMIT 32",
                (room_id, first_batch_seq),
            ).fetchall()
            recent_members = []
            for seq, event_id, actor_json, payload_json in reversed(recent_member_rows):
                try:
                    actor = json.loads(actor_json) if isinstance(actor_json, str) else {}
                except ValueError:
                    actor = {}
                try:
                    payload = json.loads(payload_json) if isinstance(payload_json, str) else {}
                except ValueError:
                    payload = {}
                recent_members.append({
                    "seq": int(seq),
                    "event_id": str(event_id),
                    "actor": actor if isinstance(actor, dict) else {},
                    "payload": payload if isinstance(payload, dict) else {},
                })
            events_by_room[room_id] = (parsed, recent_members)
        return True
    finally:
        conn.close()


def _read_rooms_and_events(root, profile, cursors, home=None):
    """Read active rooms for `profile` and events newer than `cursors` across candidate DBs.

    Checks `<root>/shared-state.db` (standalone Hermes), `<root>/state.db` (Gateway Webapp), and
    `<home>/state.db` when distinct. Returns None when no candidate DB with room tables exists.
    Propagates `sqlite3.Error` so a transiently locked DB is never misclassified as absent.
    """
    rooms_info = {}
    events_by_room = {}
    latest_seqs = {}
    found_any = False
    for db_path in _room_db_candidates(root, home):
        if _read_rooms_from_db(db_path, profile, cursors, rooms_info, events_by_room, latest_seqs):
            found_any = True
    if not found_any:
        return None
    return rooms_info, events_by_room, latest_seqs


def _read_active_rooms_info(root, profile, home=None):
    """Lightweight read-only metadata lookup for live-approval scans when another process owns the DB lock."""
    rooms_info = {}
    for db_path in _room_db_candidates(root, home):
        if not db_path.exists():
            continue
        uri = Path(os.path.abspath(str(db_path))).as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'hosted_rooms'"
            ).fetchone()
            if not has_table:
                continue
            rows = conn.execute(
                "SELECT room_id, name, members_json FROM hosted_rooms WHERE disbanded_at IS NULL"
            ).fetchall()
            for room_id, raw_name, members_json in rows:
                try:
                    members = json.loads(members_json) if isinstance(members_json, str) else []
                except ValueError:
                    members = []
                if not isinstance(members, list) or not _room_has_local_profile(members, profile):
                    continue
                rooms_info[room_id] = {
                    "name": _room_display_name(raw_name, members),
                    "members": members,
                }
        finally:
            conn.close()
    return rooms_info


def _read_live_room_approvals(rooms_info):
    """Inspect live in-process room services for pending approvals in `rooms_info`."""
    if not rooms_info:
        return []
    found = []
    seen = set()
    for svc in _live_services():
        status_fn = getattr(svc, "status", None)
        if not callable(status_fn):
            continue
        for room_id, info in rooms_info.items():
            try:
                status = status_fn(room_id)
            except Exception:
                continue
            if not isinstance(status, dict):
                continue
            actions = status.get("pending_actions")
            if not isinstance(actions, list):
                continue
            for action in actions:
                if not isinstance(action, dict) or action.get("kind") != "approval":
                    continue
                approval_obj = action.get("approval") if isinstance(action.get("approval"), dict) else {}
                request_id = str(action.get("request_id") or approval_obj.get("request_id") or "").strip()
                if not request_id:
                    continue
                member_id = str(action.get("member_id") or "")
                gen = int(action.get("execution_generation") or 0)
                key = (room_id, request_id, gen)
                if key in seen:
                    continue
                seen.add(key)
                command = str(
                    action.get("command")
                    or approval_obj.get("command")
                    or approval_obj.get("prompt")
                    or action.get("description")
                    or approval_obj.get("description")
                    or ""
                ).strip()
                if not command:
                    continue
                members = info["members"]
                member_name = _member_display_name(members, member_id)
                profile = _member_profile(members, member_id)
                found.append(RoomAlert(
                    claim_key=f"room-approval:{room_id}:{request_id}:{gen}",
                    room_id=room_id,
                    kind="approval",
                    title=f"{member_name} in {info['name']}",
                    body=command[:2048],
                    agent_id=profile,
                    approval_id=f"hermes-room:{room_id}:{request_id}:{gen}",
                ))
    return found


def _derive_event_alerts(room_id, info, new_events, recent_members, default_profile):
    """Collapse durable room log events into calm per-discussion alerts."""
    alerts = []
    members = info["members"]
    room_name = info["name"]
    by_seq = {}
    for m in recent_members:
        by_seq[m["seq"]] = m
    for ev in new_events:
        if ev.get("kind") == "message.member":
            by_seq[ev["seq"]] = ev
    all_members = [by_seq[k] for k in sorted(by_seq)]
    for ev in new_events:
        kind = ev["kind"]
        payload = ev["payload"]
        seq = ev["seq"]
        if kind == "room.activity":
            status = str(payload.get("status") or "")
            reason = str(payload.get("reason_code") or "")
            discussion_id = str(payload.get("discussion_event_id") or "")
            if status == "settled":
                matching = [
                    m for m in all_members
                    if m["seq"] <= seq and (not discussion_id or str(m["payload"].get("discussion_event_id") or "") == discussion_id)
                ]
                if not matching:
                    continue
                last = matching[-1]
                text = str(last["payload"].get("text") or "").strip()
                if not text:
                    continue
                member_id = str(last["payload"].get("member_id") or "")
                speaker = _member_display_name(members, member_id, last["actor"])
                profile = _member_profile(members, member_id, last["actor"], default=default_profile)
                alerts.append(RoomAlert(
                    claim_key=f"room:{room_id}:settled:{seq}",
                    room_id=room_id,
                    kind="room",
                    title=room_name,
                    body=f"{speaker}: {text}"[:2048],
                    agent_id=profile,
                ))
            elif status == "bounded":
                matching = [
                    m for m in all_members
                    if m["seq"] <= seq and (not discussion_id or str(m["payload"].get("discussion_event_id") or "") == discussion_id)
                ]
                count = len(matching)
                if reason == "max_rounds":
                    body = "Paused at round limit. Tap to continue."
                elif count > 0:
                    noun = "message" if count == 1 else "messages"
                    body = f"Paused after {count} {noun}. Tap to continue."
                else:
                    body = "Group work limit reached. Tap to continue."
                alerts.append(RoomAlert(
                    claim_key=f"room:{room_id}:bounded:{seq}",
                    room_id=room_id,
                    kind="room",
                    title=room_name,
                    body=body,
                    agent_id=default_profile,
                ))
        elif kind == "turn.failed":
            member_id = str(payload.get("member_id") or "")
            error = str(payload.get("error") or payload.get("reason_code") or "Turn failed").strip()
            speaker = _member_display_name(members, member_id, ev["actor"])
            profile = _member_profile(members, member_id, ev["actor"], default=default_profile)
            alerts.append(RoomAlert(
                claim_key=f"room:{room_id}:failed:{seq}",
                room_id=room_id,
                kind="room",
                title=room_name,
                body=f"{speaker} couldn't finish: {error}"[:2048],
                agent_id=profile,
            ))
    return alerts


class RoomWatcher:
    """Watches install-wide Hermes Group Rooms and claims at-most-once alerts per device."""

    def __init__(self, root, home, profile, devices, submit_to, *, poll_interval=5.0, start_worker=True,
                 reader=None, approval_reader=None, signature=None, clock=None):
        self.root = Path(root)
        self.home = Path(home)
        self.profile = profile or "default"
        self.devices = devices
        self.submit_to = submit_to
        # Shared at the Hermes install root so multi-profile instances coordinate claims atomically.
        self.file = self.root / "moonstone-rooms.db"
        self.poll_interval = poll_interval
        self._reader = reader or _read_rooms_and_events
        self._approval_reader = approval_reader or _read_live_room_approvals
        self._signature = signature or _shared_db_signature
        self._clock = clock or time.time
        self.stopping = threading.Event()
        self.wake = threading.Event()
        self.first_pass = threading.Event()
        self._lock = threading.Lock()
        self._probes = []
        self._last_sig = None
        self._last_approval_sig = None
        self._force_next = False
        self._devices_failed = False
        self._db_identity = None
        self._watcher_lock = None
        self.worker = None
        if start_worker and not os.environ.get("_HERMES_CRON_EXTERNAL_WORKER"):
            self.worker = threading.Thread(target=self._work, name=f"moonstone-rooms-{self.profile}", daemon=True)
            self.worker.start()
            self.first_pass.wait(2)

    def close(self):
        self.stopping.set()
        self.wake.set()
        if self.worker is not None:
            self.worker.join(timeout=5)
        self._release_watcher_lock()

    def note_activity(self, kind="", **_):
        """Wake promptly when a live room emits an approval or terminal activity."""
        if self.stopping.is_set():
            return
        if kind in ("request.opened", "turn.error", ""):
            now = time.monotonic()
            with self._lock:
                self._probes = sorted({*(t for t in self._probes if t > now), *(now + o for o in WAKE_OFFSETS)})
                self._force_next = True
            self._last_sig = None
            self._last_approval_sig = None
            self.wake.set()

    def _acquire_watcher_lock(self):
        """Per-profile non-blocking advisory lock so short-lived CLI processes don't fight the gateway."""
        if self._watcher_lock is not None:
            return True
        lock_path = self.home / "moonstone-rooms.watcher.lock"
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

    def _ensure_db_file(self):
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        try:
            st = os.lstat(self.file)
        except FileNotFoundError:
            if os.name == "nt" and self.file.is_symlink():
                raise ValueError("Room state file must be a regular file")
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
            raise ValueError("Room state file must be a regular file")
        identity = (st.st_dev, st.st_ino)
        if os.name == "nt":
            self._db_identity = identity
            return
        if (st.st_mode & 0o777) != 0o600 or self._db_identity != identity:
            fd = os.open(self.file, os.O_RDWR | nofollow)
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode):
                    raise ValueError("Room state file must be a regular file")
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
        conn.execute("CREATE TABLE IF NOT EXISTS room_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS room_cursors ("
            "room_id TEXT PRIMARY KEY, last_seq INTEGER NOT NULL, updated_at REAL NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS room_claims ("
            "claim_key TEXT NOT NULL, device_id TEXT NOT NULL, claimed_at REAL NOT NULL, "
            "PRIMARY KEY (claim_key, device_id))"
        )

    @staticmethod
    def _prune(conn):
        conn.execute(
            "DELETE FROM room_claims WHERE rowid NOT IN ("
            "SELECT rowid FROM room_claims ORDER BY claimed_at DESC, rowid DESC LIMIT ?)",
            (MAX_CLAIMS,),
        )

    def _eligible_devices(self):
        if self.devices is None:
            return []
        try:
            devices = [device for device in self.devices.all() if device.get("rooms") is True]
        except Exception:
            if not self._devices_failed:
                LOG.warning("Moonstone device file unavailable for room alerts")
                self._devices_failed = True
            return None
        self._devices_failed = False
        return devices

    @staticmethod
    def _build_alert(item):
        alert = {
            "v": 2,
            "kind": item.kind,
            "agentId": item.agent_id,
            "sessionKey": f"hermes-room-{item.room_id}",
            "roomId": item.room_id,
            "title": item.title,
            "body": item.body,
        }
        if item.approval_id:
            alert["approvalId"] = item.approval_id
        return alert

    def scan(self, *, force=False):
        """Scan room databases and live room approvals, submitting claimed alerts. Returns alert count."""
        if self.stopping.is_set():
            return 0
        sig = self._signature(self.root, self.home) if self._signature is _shared_db_signature else self._signature(self.root)
        if not force and sig is not None and sig == self._last_sig:
            return 0

        now = self._clock()
        seed_key = f"seeded:{self.profile}"
        cursor_prefix = f"{self.profile}:"
        total_submitted = 0
        max_batches = 20
        has_more = False

        for batch in range(max_batches):
            if self.stopping.is_set():
                self._last_sig = None
                return total_submitted
            with self._connect() as conn:
                self._ensure_schema(conn)
                seeded = conn.execute("SELECT value FROM room_meta WHERE key = ?", (seed_key,)).fetchone() is not None
                cursors = {}
                for raw_key, seq in conn.execute("SELECT room_id, last_seq FROM room_cursors").fetchall():
                    if isinstance(raw_key, str) and raw_key.startswith(cursor_prefix):
                        cursors[raw_key[len(cursor_prefix):]] = int(seq)

            try:
                read = (
                    self._reader(self.root, self.profile, cursors, home=self.home)
                    if self._reader is _read_rooms_and_events
                    else self._reader(self.root, self.profile, cursors)
                )
            except sqlite3.Error:
                # Transient DB lock/busy: never mark seeded or freeze `_last_sig`.
                self._last_sig = None
                return total_submitted

            if read is None:
                # No room DB or tables yet; mark seeded so the very first created room alerts.
                if not seeded:
                    with self._connect() as conn:
                        self._ensure_schema(conn)
                        conn.execute("BEGIN IMMEDIATE")
                        try:
                            conn.execute("INSERT OR IGNORE INTO room_meta (key, value) VALUES (?, '1')", (seed_key,))
                            conn.execute("COMMIT")
                        except BaseException:
                            conn.execute("ROLLBACK")
                            raise
                self._last_sig = sig
                return total_submitted

            rooms_info, events_by_room, latest_seqs = read

            if not seeded:
                with self._connect() as conn:
                    self._ensure_schema(conn)
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        already = conn.execute("SELECT value FROM room_meta WHERE key = ?", (seed_key,)).fetchone() is not None
                        if not already:
                            for room_id, high_water in latest_seqs.items():
                                conn.execute(
                                    "INSERT OR REPLACE INTO room_cursors (room_id, last_seq, updated_at) VALUES (?, ?, ?)",
                                    (cursor_prefix + room_id, high_water, now),
                                )
                            conn.execute("INSERT OR REPLACE INTO room_meta (key, value) VALUES (?, '1')", (seed_key,))
                            conn.execute("COMMIT")
                            self._last_sig = sig
                            return total_submitted
                        conn.execute("COMMIT")
                    except BaseException:
                        conn.execute("ROLLBACK")
                        raise

            pending_alerts = []
            advanced_cursors = {}
            has_more = False
            for room_id, (new_events, recent_members) in events_by_room.items():
                info = rooms_info.get(room_id)
                if info is None or not new_events:
                    continue
                max_seq = max(ev["seq"] for ev in new_events)
                advanced_cursors[room_id] = max_seq
                if len(new_events) >= MAX_EVENTS_PER_SCAN or max_seq < latest_seqs.get(room_id, max_seq):
                    has_more = True
                pending_alerts.extend(_derive_event_alerts(room_id, info, new_events, recent_members, self.profile))

            if batch == 0:
                live_approvals = self._approval_reader(rooms_info)
                if live_approvals:
                    pending_alerts.extend(live_approvals)

            if not pending_alerts and not advanced_cursors:
                self._last_sig = None if has_more else sig
                return total_submitted

            eligible = self._eligible_devices() if pending_alerts else []
            if eligible is None:
                self._last_sig = None
                return total_submitted
            if self.stopping.is_set():
                self._last_sig = None
                return total_submitted

            claimed = []
            with self._connect() as conn:
                self._ensure_schema(conn)
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for room_id, seq in advanced_cursors.items():
                        conn.execute(
                            "INSERT INTO room_cursors (room_id, last_seq, updated_at) VALUES (?, ?, ?) "
                            "ON CONFLICT(room_id) DO UPDATE SET last_seq = MAX(last_seq, excluded.last_seq), updated_at = excluded.updated_at",
                            (cursor_prefix + room_id, seq, now),
                        )
                    for item in pending_alerts:
                        for device in eligible:
                            res = conn.execute(
                                "INSERT OR IGNORE INTO room_claims (claim_key, device_id, claimed_at) VALUES (?, ?, ?)",
                                (item.claim_key, device["id"], now),
                            )
                            if res.rowcount == 1:
                                claimed.append((device, item))
                    self._prune(conn)
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise

            for device, item in claimed:
                self.submit_to(device, self._build_alert(item))
            total_submitted += len(claimed)
            if not has_more:
                self._last_sig = sig
                return total_submitted

        # Hit batch cap while more events remain: leave `_last_sig` clear so the next tick drains the rest.
        self._last_sig = None
        return total_submitted

    def scan_live_approvals(self, *, force=False):
        """Scan in-process live room approvals without claiming the profile DB watcher lock.

        Used when another process (for example a dashboard-only server) holds the watcher lock
        while this process owns the live `HostedRoomService`. Claims deduplicate atomically in
        `room_claims` without touching `room_cursors` or `room_meta`.
        """
        if self.stopping.is_set():
            return 0
        if not _live_services() and self._approval_reader is _read_live_room_approvals:
            return 0
        approval_sig = _live_approvals_signature() if self._approval_reader is _read_live_room_approvals else None
        if self._approval_reader is _read_live_room_approvals and not approval_sig:
            self._last_approval_sig = approval_sig
            return 0
        if not force and approval_sig is not None and approval_sig == self._last_approval_sig:
            return 0
        try:
            rooms_info = _read_active_rooms_info(self.root, self.profile, home=self.home)
        except sqlite3.Error:
            self._last_approval_sig = None
            return 0
        live_approvals = self._approval_reader(rooms_info)
        if not live_approvals:
            self._last_approval_sig = approval_sig
            return 0
        eligible = self._eligible_devices()
        if eligible is None:
            self._last_approval_sig = None
            return 0
        if self.stopping.is_set():
            return 0
        now = self._clock()
        claimed = []
        with self._connect() as conn:
            self._ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                for item in live_approvals:
                    for device in eligible:
                        res = conn.execute(
                            "INSERT OR IGNORE INTO room_claims (claim_key, device_id, claimed_at) VALUES (?, ?, ?)",
                            (item.claim_key, device["id"], now),
                        )
                        if res.rowcount == 1:
                            claimed.append((device, item))
                self._prune(conn)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        self._last_approval_sig = approval_sig
        for device, item in claimed:
            self.submit_to(device, self._build_alert(item))
        return len(claimed)

    def _try_scan(self, *, force=False):
        try:
            self.scan(force=force)
        except Exception:
            LOG.warning("Moonstone room check is waiting for its store")

    def _try_scan_live_approvals(self, *, force=False):
        try:
            self.scan_live_approvals(force=force)
        except Exception:
            LOG.warning("Moonstone room approval check is waiting for its store")

    def _next_wait(self):
        now = time.monotonic()
        with self._lock:
            due = self._force_next
            self._force_next = False
            while self._probes and self._probes[0] <= now:
                self._probes.pop(0)
                due = True
            if self._probes:
                return max(0.05, min(self.poll_interval, self._probes[0] - now)), due
        return self.poll_interval, due

    def _work(self):
        try:
            if self._acquire_watcher_lock():
                self._try_scan(force=True)
            else:
                self._try_scan_live_approvals(force=True)
            self.first_pass.set()
            while not self.stopping.is_set():
                timeout, due = self._next_wait()
                if not due:
                    self.wake.wait(timeout)
                    self.wake.clear()
                    if self.stopping.is_set():
                        return
                    _, due = self._next_wait()
                if self._acquire_watcher_lock():
                    self._try_scan(force=due)
                else:
                    self._try_scan_live_approvals(force=due)
        finally:
            self.first_pass.set()
            self._release_watcher_lock()
