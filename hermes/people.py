"""Whose chat a session is, on a Hermes several people share, and which devices its alerts reach
(PROTOCOL.md, "People").

Everyone signed in to one Hermes is its owner, so it can't tell two people apart. The app does: each
person has an id their iCloud keeps, and a chat they start is created under a request id carrying it
(`agent:<agent>:moonstone-app-<person>-<uuid>`). Hermes keeps that request in the chat's creation
receipt for good, through resets and compactions, but lists chats without it
(docs/upstream-issues/hermes-gateway-list-lacks-client.md in the app), so the app asks here (`starters`).
The rule for alerts is the OpenClaw plugin's (`openclaw/route.ts`). It only sorts alerts and lists: it
keeps nothing secret, since any of them can read every chat on the gateway. See README.md, "What could
break between Hermes releases"."""

from collections import namedtuple
from contextlib import contextmanager
import json
import logging
from pathlib import Path
import re
import time

LOG = logging.getLogger("moonstone.notifications")

MAX_PEOPLE = 16
# A person's chats can run long: everything they ever wrote in, plus their automations.
MAX_CHATS = 5000
# At most this many sessions a question (`starters`), one page of the app's chat list.
MAX_ASKED = 500
PERSON = re.compile(r"[0-9a-f]{8}")
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
# The keys that name a person: a chat they started, or their main chat in either form. A guest's
# session in one carries its suffix, once, after the chat's own (`Shared/SessionKey.swift` in the app).
# A main chat started over after a deletion is asked for with the deleted one's id behind its key.
NAMED = re.compile(r"agent:[^:]+:(?:moonstone-app-([0-9a-f]{8})-" + UUID
                   + r"|(?:moonstone-main|ios-native-main)-([0-9a-f]{8})(?:#[^:]+)?)(?:-guest-of-(?:(?!-guest-of-)[^:])+)?")
# What an agent tagged in a chat is asked for in its own profile, since 0.41 of the app: the chat, by the
# profile and the id Hermes keeps it under, which name no person themselves.
TAGGED = re.compile(r"agent:[^:]+:moonstone-guest:([A-Za-z0-9_-]+):([^:]+)")
# In the key of a person's second main chat on their own devices, where OpenClaw's has their id.
NOBODY = "00000000"
# The title Hermes keeps for an agent's one standing chat, hidden from its lists, which the app opens
# from the agent's face.
BOT_CHAT = "Bot Chat"
CHAT_KINDS = frozenset({"reply", "refresh", "approval", "question", "helper", "device-request"})
JOB_KINDS = frozenset({"task-failed", "inbox"})

# One chat on the way from a session to whoever started it. `names`: the session ids it goes by, none
# past a branch, since being in a chat puts nobody in the copies made of it. `person`: who started it,
# None for nobody. `ours`: one of the app's chats.
Step = namedtuple("Step", "names person ours")


class Unknown(Exception):
    """A job whose record can't be found, so whether it has a chat isn't known."""


def key_person(key):
    """The person a key names. A chat from before people (`moonstone-app-<uuid>`) names nobody: a uuid's
    first group is eight hex digits too, so only a uuid after the id counts."""
    match = NAMED.fullmatch(key) if isinstance(key, str) else None
    person = (match.group(1) or match.group(2)) if match else None
    return person if person != NOBODY else None


# ── Registration ────────────────────────────────────────────────────────────────────────────────

def people_registration(value):
    if value is None:
        return None
    if not isinstance(value, list) or len(value) > MAX_PEOPLE or any(
            not isinstance(person, str) or not PERSON.fullmatch(person) for person in value):
        raise ValueError("Invalid people")
    return list(value) or None


def chats_registration(value):
    if value is None:
        return None
    if not isinstance(value, list) or len(value) > MAX_CHATS or any(
            not isinstance(key, str) or not key.startswith("agent:") or len(key) > 512 for key in value):
        raise ValueError("Invalid chats")
    return list(value) or None


# ── Reading the store ───────────────────────────────────────────────────────────────────────────

def supported():
    """Whether this Hermes keeps creation receipts where a plugin can read them (0.23 on)."""
    try:
        import persistence_assembly  # noqa: F401
    except ImportError:
        return False
    return True


@contextmanager
def reading(home):
    from persistence_assembly import open_persistence, profile_scope
    store = open_persistence(profile_scope(home=Path(home)))
    try:
        yield store
    finally:
        store.close()


def _receipt(store, session):
    """The conversation's own id, the ids of its sessions, and its creation receipt if it has one."""
    bindings = store.bindings
    ids = [str(id) for id in bindings.conversation_ids(session)] or [session]
    if not bindings.binding_marks(ids[0]).policy:
        return ids[0], ids, None
    return ids[0], ids, bindings.receipt(ids[0])


def made_by_moonstone(receipt):
    """Whether a chat's creation request named the client `moonstone`, which its receipt keeps."""
    policy = receipt.get("policy") if isinstance(receipt, dict) else getattr(receipt, "policy", None)
    try:
        client = json.loads((policy or {}).get("request_json") or "{}").get("client")
    except (AttributeError, TypeError, ValueError):
        return False
    return isinstance(client, dict) and client.get("name") == "moonstone"


def _tagged_in(request):
    """Who started the chat an agent was tagged in, by its creation request: read from that chat's own
    profile, in a store of its own. None once either is gone, and for any other request."""
    chat = TAGGED.fullmatch(request) if isinstance(request, str) else None
    if not chat:
        return None
    from persistence_assembly import profile_scope, store_exists
    scope = profile_scope(chat.group(1))
    if not store_exists(scope):
        return None
    with reading(scope.profile_dir) as store:
        return next((step.person for step in walk(store, chat.group(2)) if step.person), None)


def walk(store, session):
    """`session`'s chat, then each one it came from (a branch's original, a helper's parent), up to the
    first that says who started it, or that the app started for nobody. Empty for an unknown session."""
    steps, seen, copied = [], set(), False
    while session and session not in seen and len(steps) < 6:
        record = store.sessions.get(session)
        if record is None:
            break
        try:
            owner, ids, receipt = _receipt(store, session)
        except Exception as error:
            # An undecodable receipt names nobody and stops no other chat. A store too busy to say is no answer.
            if getattr(error, "reason", None) != "storage_unavailable":
                raise
            owner, ids, receipt = session, [session], None
        seen.update(ids)
        root = record if owner == session else store.sessions.get(owner) or record
        request = getattr(receipt, "request_id", None)
        config = root.model_config if hasattr(root.model_config, "get") else {}
        branch = bool(config.get("_branched_from")) or isinstance(request, str) and request.startswith("branch:")
        person = key_person(request) or _tagged_in(request)
        ours = (person is not None or root.source == "moonstone" or made_by_moonstone(receipt)
                or bool(root.hidden) and root.title == BOT_CHAT)
        steps.append(Step(frozenset() if copied else frozenset({session, *ids}), person, ours))
        parent = root.parent_session_id
        # A chat with a receipt of its own answers for itself, unless it's a copy of another.
        if person or not parent or receipt is not None and not branch:
            break
        copied = copied or branch
        session = str(parent)
    return steps


def lineage(home, session):
    with reading(home) as store:
        return walk(store, session)


def starters(home, sessions):
    """What the app asks about the chats it lists: whether Moonstone started each, and who. One the
    store doesn't hold, or couldn't read just now, is left out, so the app asks again."""
    answer = {}
    with reading(home) as store:
        for session in sessions:
            try:
                steps = walk(store, session)
            except Exception:
                continue
            if steps:
                answer[session] = {"moonstone": any(step.ours for step in steps),
                                   "person": next((step.person for step in steps if step.person), None)}
    return answer


def job_chats(home, job_id, *, failed):
    """The sessions a run of an automation posts to in Moonstone, none when it posts to no chat there. A
    failed one posts to `failure_deliver` where the job has it, as Hermes's scheduler does."""
    from cron import jobs
    with jobs.use_cron_store(Path(home)):
        job = next((job for job in jobs.load_jobs() if job.get("id") == job_id), None)
    if job is None:
        raise Unknown(job_id)
    value = job.get("failure_deliver") if failed else None
    if value is None or not str(value).strip():
        value = job.get("deliver")
    legs = value if isinstance(value, (list, tuple)) else str(value or "").split(",")
    parts = [str(leg).strip().partition(":") for leg in legs]
    return [chat for platform, _, chat in parts if platform.lower() == "moonstone" and chat]


# ── The rule ────────────────────────────────────────────────────────────────────────────────────

def groups(devices):
    """The ids of each person the devices name. Two registrations whose ids overlap at all are one
    person: a device that knows an earlier id beside the current one, and one that knows only the earlier."""
    found = []
    for device in devices:
        ids = set(device.get("people") or ())
        if not ids:
            continue
        for group in [group for group in found if group & ids]:
            ids |= group
            found.remove(group)
        found.append(ids)
    return found


def is_shared(devices):
    """Whether people share this gateway: a device says its app has seen someone else here, or the
    devices name two people or more. Alone, a person gets every alert for chats naming nobody."""
    return any(device.get("shared") is True for device in devices) or len(groups(devices)) >= 2


def _in_chat(device, agent, steps, shared):
    chats = device.get("chats") or ()
    for step in steps:
        if any(f"agent:{agent}:{name}" in chats for name in step.names):
            return True
        if step.person:
            return step.person in device["people"]
    return not shared


def _names_job(device, job):
    # By the job's id alone, as OpenClaw's plugin does: the app may have named it under another agent.
    return any(key.partition(":cron:")[2] == job for key in device.get("chats") or ())


def _read(what, wait):
    """`what()`, tried again while the store is busy: a turn that just ended is still being written."""
    for left in (2, 1, 0):
        try:
            return what()
        except Unknown:
            raise
        except Exception:
            if not left:
                raise
            time.sleep(wait)


def audience(alert, devices, home, *, wait=0.2):
    """Whether `alert` reaches a device, judged against the devices as registered now. A device that
    names no person (an app from before people) gets everything, as before, and so does everyone when
    the store can't be read: a lost alert costs more than one too many."""
    def everyone(_):
        return True

    kind = alert.get("kind")
    if "test" in alert or kind not in CHAT_KINDS | JOB_KINDS or not any(device.get("people") for device in devices):
        return everyone
    shared = is_shared(devices)
    agent = str(alert.get("agentId") or "default")
    if kind in JOB_KINDS:
        job = alert.get("jobId")
        if not job:
            return everyone
        try:
            posted = _read(lambda: job_chats(home, job, failed=kind == "task-failed"), wait)
            chats = [steps for steps in (_read(lambda: lineage(home, chat), wait) for chat in posted) if steps]
        except Exception:
            return everyone
        followed = any(device.get("people") and _names_job(device, job) for device in devices)
        return lambda device: (not device.get("people") or _names_job(device, job)
                               or (any(_in_chat(device, agent, steps, shared) for steps in chats) if chats
                                   else not shared or not followed))
    session = str(alert.get("sessionKey") or "").split(":", 2)[-1]
    try:
        steps = _read(lambda: lineage(home, session), wait)
    except Exception:
        LOG.warning("Moonstone could not read whose chat an alert is for")
        return everyone
    # A reply is only sent for a chat the app is part of, wherever that chat began (`reply_kind`). Any
    # other alert for a session that is no chat of the app's (a terminal's approval) is everyone's.
    if not any(step.ours for step in steps) and (kind != "reply" or not steps):
        return everyone
    return lambda device: not device.get("people") or _in_chat(device, agent, steps, shared)
