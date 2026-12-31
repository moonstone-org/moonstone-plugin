"""Hermes observers and authenticated registration for Moonstone sealed notifications."""

import asyncio
import importlib
import json
import logging
import sys
import threading

try:
    from hermes_cli.plugin_session import session_client
except ImportError:
    session_client = None  # The standalone dashboard's Hermes predates this hook context.

from .delivery import MAX_REGISTRATION, Delivery, Devices
from .activity import Activities
from .cron import CronDelivery, adapter as cron_adapter
from .device_requests import DeviceRequests
from .inbox import InboxWatcher
from .rooms import RoomWatcher, is_room_session
from . import device_writes, feedback, guide, people, presence

LOG = logging.getLogger("moonstone.notifications")
VERSION = "0.25.2"
PROTOCOL = 2  # Bumped whenever a device needs something new from this plugin. PROTOCOL.md.

# Match the Hermes relay's allowlist. See README.md, "What could break between Hermes releases".
MESSAGING_PLATFORMS = frozenset((
    "telegram", "discord", "whatsapp", "whatsapp_cloud", "slack", "signal", "mattermost",
    "matrix", "email", "sms", "dingtalk", "feishu", "wecom", "weixin", "bluebubbles", "qqbot", "yuanbao",
))

# Hermes puts a platform's hint in the system prompt of each chat on it, and of each scheduled job
# delivering to it. Without one, a Moonstone chat was told nothing about files, and its agent offered to
# send a ZIP through Telegram. Moonstone shows each MEDIA: line in a reply as the file, as Hermes Desktop does.
# Hermes asks for a key itself only when a skill declares one, so an agent setting up a service sent the person
# to Terminal to edit .env and restart the gateway. Moonstone draws the key link as a masked field that saves it,
# and the app's own seed for the chats it makes says the same.
PLATFORM_HINT = (
    "You are chatting with the person in Moonstone, a native iPhone, iPad and Mac app. Markdown supports tables, "
    "task lists, code, Mermaid diagrams, and math in \\(...\\) or $$...$$. "
    'Moonstone renders interactive HTML inline. Write a self-contained HTML file, then put ::preview{file="/absolute/path.html"} '
    "on its own line outside code, using the file's actual path. Inline scripts run offline. "
    'Fit the chat width and use CSS variables --foreground, --muted-foreground, '
    '--accent, --border and --card. A button with data-hermes-send="prompt" sends a visible message when tapped. '
    "Deliver files by writing "
    "MEDIA:/absolute/path/to/file on a line of its own, any file type: pictures and videos show in the chat, "
    "everything else becomes a file the person can open, save and share. A file sent this way reaches them "
    "here, so no other channel is needed. When you need an API key or another secret from the person, write "
    "[Add NAME](moonstone://settings/keys/NAME) on a line of its own, NAME being its environment variable, "
    "after saying what it's for: Moonstone shows a masked field that saves it to this profile's .env and tells "
    "you once it's added. Hermes's own tools read it from your next turn, with no restart; terminal commands "
    "don't see it unless Hermes passes it on (a skill declaring it, or terminal.env_passthrough), which it "
    "never does for keys its own tools use. Don't ask them to paste a key here or to add one from a terminal. "
    "Always call moonstone_guide before answering any question about Moonstone, its features, or where to find or "
    "change an app setting (such as call voice, reading aloud, voice notes, notifications, models, permissions, "
    "appearance, widgets or connectors), and before saying Moonstone can't do something. What your notes or "
    "skills say of another chat app's formatting or buttons, such as Telegram's, doesn't apply here."
)


# Without it, an agent asked to open something said the host has no display (Haiku 5.5, v1.1.0), as its
# tools do while its screen is off, and the person never learned they could turn it on.
SCREEN_HINT = (
    " You have a desktop of your own on this computer, which the person can turn on, watch and use in Moonstone. "
    "It's off until someone turns it on, and then you seem to have no display: when a task needs one, say so and "
    "send them [Turn on my screen](moonstone://screen) on a line of its own."
)


def _has_screen():
    """Whether Hermes can give this profile a desktop on this host. Hermes's own check, private to it: see
    README.md, "What could break between Hermes releases"."""
    try:
        try:
            from bots.desktop import runtime
        except ImportError:  # v0.22
            from tools.bot_desktop import runtime
        return runtime.is_supported_host() and not runtime.missing_binaries()
    except Exception:
        return False


def _prompt_section(session_info):
    """Inject Moonstone's hint on Gateway Webapp chats (`source="gui"`, `client="moonstone"`),
    which Hermes maps to platform `"desktop"` so `register_platform`'s `platform_hint` doesn't run.
    Returns an empty string elsewhere so Hermes skips the section silently.
    See README.md, "What could break between Hermes releases"."""
    if not isinstance(session_info, dict) and not hasattr(session_info, "get"):
        return ""
    if session_info.get("platform") == "moonstone":
        return ""
    if session_info.get("client") == "moonstone":
        return PLATFORM_HINT + (SCREEN_HINT if _has_screen() else "")
    return ""


def reply_kind(ctx, session, platform):
    # A helper runs as platform `subagent` in a copy of its parent turn's context, so the client
    # checks below would read its parent chat's. Only subagent_stop can send a helper alert. See
    # README.md, "What could break between Hermes releases".
    if platform == "subagent" or session.startswith("subagent:") or is_room_session(platform, ctx=ctx):
        return None
    if platform == "moonstone" or session.startswith("ios-native-"):
        return "reply"
    if (session == "main" or session.endswith(":heartbeat")
            or session.startswith(("cron:", "cron_"))):
        return None
    # Canonical GUI chats declare their creator. See README.md, "What could break between Hermes releases".
    client = session_client() if session_client is not None else None
    if client and client.get("name") == "moonstone":
        return "reply"
    # A Desktop chat keeps its original creator when Moonstone sends a turn in it.
    # Older standalone dashboards have no per-turn client. See README.md, "What could break between Hermes releases".
    if platform == "desktop":
        turn_client = getattr(ctx, "turn_client", None)
        sender = turn_client() if turn_client is not None else None
        if isinstance(sender, dict) and presence.is_moonstone(sender.get("name")):
            return "reply"
    return "refresh"


def _chat_alerts_follow_ups(session, platform):
    """Whether an automation wake in this chat (with `ctx.turn_client()` cleared) will alert on
    its own: true for Moonstone-created chats and legacy `ios-native-` chats outside stateless
    `api_server`, false for a Desktop-created chat that only alerted via `ctx.turn_client()`.
    See README.md, "What could break between Hermes releases"."""
    if platform == "api_server":
        return False
    if platform == "moonstone" or session.startswith("ios-native-"):
        return True
    client = session_client() if session_client is not None else None
    return bool(client and client.get("name") == "moonstone")


def _is_background_delegation(tool_name, result):
    """Whether a `post_tool_call` result is `delegate_task` handing work off to a background
    helper, whose completion wakes a follow-up turn. See README.md, "What could break between
    Hermes releases"."""
    if tool_name != "delegate_task":
        return False
    if isinstance(result, str):
        if "dispatched" not in result or "background" not in result:
            return False
        try:
            result = json.loads(result)
        except ValueError:
            return False
    return (isinstance(result, dict)
            and result.get("status") == "dispatched"
            and result.get("mode") == "background")



def clarify_wait():
    """How long Hermes waits on a question before going ahead without an answer, read as Hermes
    reads it for the wait about to start, or None when it waits for good or can't be read. The
    hook carries no deadline, so the card's countdown comes from here: see "What could break
    between Hermes releases" in README.md."""
    for module in ("approval.clarify_gateway", "tools.clarify_gateway"):
        try:
            seconds = importlib.import_module(module).get_clarify_timeout()
        except Exception:
            continue
        return seconds if type(seconds) in (int, float) and 0 < seconds < 8 * 3600 else None
    return None


# How long a question asked in a gateway's own chat (platform `local`, the Webapp's) holds its
# human-input alert for the card the gateway opens for it (`on_session_prompt`), whose alert lists
# the choices and names the question by the id its card answers to. Hermes's own hook gives the
# question's text alone, and flushes the reply so far for up to 3 seconds before it shows the card
# (README.md, "What could break between Hermes releases").
CARD_WAIT = 5.0
# A choice may run to 8,000 characters in Hermes, and the whole alert has 2,047 bytes.
MAX_OPTION = 160


def _routed_session_id(session_key):
    """The stored session id a Hermes hook's `session_key` names, or None when it is a
    messaging-channel routing key whose tail is a channel chat id rather than a session id.
    Standalone turns pass a bare session id; gateway local and detached turns pass
    `agent:<ns>:local:dm:<id>` (legacy `agent:<ns>:local:<id>`) and `agent:<ns>:detached:<id>`."""
    if not isinstance(session_key, str) or not session_key:
        return None
    if not session_key.startswith("agent:"):
        return session_key
    parts = session_key.split(":", 3)
    if len(parts) == 4 and parts[1] and parts[3]:
        if parts[2] == "local":
            if parts[3].startswith("dm:"):
                return parts[3][3:] or None
            return parts[3]
        if parts[2] == "detached":
            return parts[3]
    return None


def _current_routed_session_id():
    """The logical conversation id bound to the current gateway turn via a canonical
    `agent:<ns>:local:...` or `agent:<ns>:detached:...` routing key, or None outside one."""
    for module, getter, args in (
        ("gateway.session_context", "get_session_env", ("HERMES_SESSION_KEY",)),
        ("approval.context", "get_current_session_key", ("",)),
    ):
        try:
            value = getattr(importlib.import_module(module), getter)(*args)
        except Exception:
            continue
        if isinstance(value, str) and value.startswith("agent:"):
            routed = _routed_session_id(value)
            if routed:
                return routed
    return None


def card_question(params):
    """A question card's text and choices from `on_session_prompt`'s params: one card's own
    (`clarify.request`), or a batch's (`clarify` server request), whose choices count only when it
    asks one question. None when they name no question."""
    asked = params.get("questions") if "questions" in params else [params]
    if not isinstance(asked, list):
        return None
    questions = [q for q in asked if isinstance(q, dict) and isinstance(q.get("question"), str) and q["question"].strip()]
    if not questions or len(questions) != len(asked):
        return None
    choices = questions[0].get("choices") if len(questions) == 1 else None
    options = [c if len(c) <= MAX_OPTION else c[:MAX_OPTION - 1] + "…"
               for c in choices if isinstance(c, str) and c.strip()] if isinstance(choices, list) else []
    return "\n".join(q["question"] for q in questions), options


class Notifications:
    version = VERSION
    max_registration = MAX_REGISTRATION

    def __init__(self, ctx, devices):
        self.ctx = ctx
        self.devices = devices
        self.delivery = Delivery(devices)
        self.activities = Activities(devices, self.delivery)
        if devices is not None:
            self.activities.sync()
        self.replies = {}
        # A background helper can outlive the turn that started it. Keep only the parent
        # route, never its instructions or output, and bound entries lost to missing stops.
        self.helpers = {}
        # Turns that dispatched a background helper via `delegate_task`, keyed by `("turn", turn_id)`
        # when Hermes supplies a turn id (surviving mid-turn compression) else `("session", session_id)`.
        self.delegated = {}
        # Each gateway chat's question waiting on the person, from the human-input hook until it
        # ends: its request id, the alert held for `CARD_WAIT`, its timer, whether an alert went, and
        # how many cards it showed.
        self.asking = {}
        self.lock = threading.Lock()
        self.profile = ctx.profile_name or "default"
        self.active = True

    def close(self):
        self.active = False
        with self.lock:
            for asked in self.asking.values():
                asked["timer"].cancel()
            self.asking.clear()
        if hasattr(self, "rooms"):
            self.rooms.close()
        if hasattr(self, "inbox"):
            self.inbox.close()
        if hasattr(self, "cron"):
            self.cron.close()
        if hasattr(self, "requests"):
            self.requests.close()
        self.activities.close()
        self.delivery.close()

    def route(self, kind, session, **fields):
        if not isinstance(session, str) or not session:
            return
        alert = {"v": 2, "kind": kind, "agentId": self.profile,
                 "sessionKey": f"agent:{self.profile}:{session}", **fields}
        self.delivery.submit(alert)

    def _activity_keys(self, session_id="", session_key="", *, child=False):
        is_child = child or (isinstance(session_id, str) and session_id.startswith("subagent:"))
        routed = None if is_child else (_routed_session_id(session_key) if session_key else _current_routed_session_id())
        return [f"agent:{self.profile}:{sid}" for sid in dict.fromkeys(
            sid for sid in (routed, session_id if isinstance(session_id, str) and session_id else None) if sid
        )]

    def helper_started(self, parent_session_id="", parent_subagent_id=None, child_session_id="", **_):
        # The submitting client is still available here, even for a Moonstone turn in a
        # Desktop-created chat. Nested helpers belong to the direct helper's work.
        if not isinstance(child_session_id, str) or not child_session_id:
            return
        surface = getattr(self.ctx, "session_surface", None)
        eligible = (not parent_subagent_id and isinstance(parent_session_id, str) and parent_session_id
                    and self.ctx.current_cron_execution() is None
                    and reply_kind(self.ctx, parent_session_id, surface() if surface else "") == "reply")
        with self.lock:
            # Even an ineligible child must not fall through as a reply on an inherited platform.
            self.helpers[child_session_id] = parent_session_id if eligible else None
            while len(self.helpers) > 512:
                self.helpers.pop(next(iter(self.helpers)))

    def helper_stopped(self, child_session_id="", child_status="", **_):
        if not isinstance(child_session_id, str):
            return
        with self.lock:
            parent = self.helpers.pop(child_session_id, None)
        if parent and child_status == "completed":
            self.route("helper", parent)

    def started(self, session_id="", turn_id=None, task_id="", parent_session_id="", platform="", session_key="", **_):
        if is_room_session(platform, ctx=self.ctx, session_key=session_key):
            return
        # Delegated subagent turns inherit their parent's session contextvars; keep them on their
        # own session id so a child turn never replaces or stops the parent chat's Live Activity.
        keys = self._activity_keys(session_id, child=bool(parent_session_id))
        if keys:
            self.activities.start(keys[0], turn_id, task_id, alternates=keys[1:])

    def tool_started(self, session_id="", turn_id="", tool_name="", tool_call_id="", task_id="", platform="", session_key="", **_):
        if not session_id or not turn_id or is_room_session(platform, ctx=self.ctx, session_key=session_key):
            return
        try:
            self.activities.tool(f"agent:{self.profile}:{session_id}", turn_id, tool_name, tool_call_id, task_id)
        except (OSError, ValueError):
            pass  # Activity storage failures must not affect a tool call.

    def tool_finished(self, session_id="", turn_id=None, tool_name="", result=None, platform="", session_key="", **_):
        if is_room_session(platform, ctx=self.ctx, session_key=session_key):
            return
        if hasattr(self, "requests") and isinstance(session_id, str) and session_id:
            self.requests.finished(session_id, self._activity_keys(session_id, session_key), tool_name, result)
        if not _is_background_delegation(tool_name, result):
            return
        if turn_id is not None and turn_id != "":
            key = ("turn", turn_id)
        elif isinstance(session_id, str) and session_id:
            key = ("session", session_id)
        else:
            return
        with self.lock:
            self.delegated[key] = True
            while len(self.delegated) > 128:
                self.delegated.pop(next(iter(self.delegated)))

    def write_waiting(self, session_id, store, request, status):
        if session_id and not is_room_session("local", ctx=self.ctx):
            self.requests.write_waiting(session_id, self._activity_keys(session_id), store, request, status)

    def resolved(self, request_id="", session_id="", platform="", session_key="", **_):
        if is_room_session(platform, ctx=self.ctx, session_key=session_key):
            return
        with self.lock:
            for key, asked in list(self.asking.items()):
                if asked["request"] == request_id:
                    # Ended within `CARD_WAIT` (a gateway with nobody to show it to gives up at once):
                    # nothing waits on the person, so its held alert never goes.
                    del self.asking[key]
                    asked["timer"].cancel()
        self.activities.human(f"agent:{self.profile}:{session_id}", request_id, resolved=True)

    def ask(self, session, request_id, alert):
        """Holds a question's alert for `CARD_WAIT`: the gateway's card (`prompted`) sends a fuller
        one in its place, and a question that ended by then sends none."""
        timer = threading.Timer(CARD_WAIT, self.unprompted, args=(session, request_id))
        timer.daemon = True
        with self.lock:
            earlier = self.asking.get(session)
            if earlier is not None:
                earlier["timer"].cancel()
            self.asking[session] = {"request": request_id, "alert": alert, "timer": timer, "sent": False, "cards": 0}
        timer.start()

    def unprompted(self, session, request_id):
        """No card came for the question: its alert goes as the human-input hook gave it."""
        with self.lock:
            asked = self.asking.get(session)
            if asked is None or asked["request"] != request_id or asked["sent"]:
                return
            asked["sent"] = True
        self.route("question", session, **asked["alert"])

    def prompted(self, session_id="", kind="", prompt_id="", params=None, **_):
        """`on_session_prompt`: a gateway Webapp opened a card for a person, here one for the question
        its chat holds (`ask`). Its alert lists the choices and carries the id the card answers to, so
        the app takes it away once that question ends. Each card of a question asked one at a time
        alerts; the first stays quiet when the held alert went before it came."""
        if (kind != "clarify" or not isinstance(session_id, str) or not session_id
                or not isinstance(prompt_id, str) or not prompt_id or not isinstance(params, dict)):
            return
        question = card_question(params)
        if question is None:
            return
        text, options = question
        with self.lock:
            asked = self.asking.get(session_id)
            if asked is None:
                return  # Not a question held here: a channel's alerted from its hook already.
            asked["timer"].cancel()
            late = asked["sent"] and not asked["cards"]
            asked["sent"] = True
            asked["cards"] += 1
            request_id = asked["request"]
            cards = asked["cards"]
        if cards > 1:
            # Each card in a multi-question batch gets its own timeout in Hermes.
            try:
                self.activities.refresh_deadline(request_id, clarify_wait())
            except (OSError, ValueError):
                pass
        if late:
            return
        fields = {"title": "A question for you", "body": text, "questionId": prompt_id}
        if options:
            fields["options"] = options
        self.route("question", session_id, **fields)

    def capture(self, session_id="", turn_id=None, assistant_response="", platform="", **_):
        if (isinstance(assistant_response, str) and isinstance(session_id, str)
                and reply_kind(self.ctx, session_id, platform) == "reply"):
            with self.lock:
                if session_id in self.helpers:
                    return
                # Keep only text needed by the fixed-size record, never history or prompts.
                self.replies[(session_id, turn_id)] = assistant_response[:2048]
                while len(self.replies) > 128:
                    self.replies.pop(next(iter(self.replies)))

    def ended(self, session_id="", turn_id=None, completed=False, failed=False, interrupted=False, platform="", session_key="", **_):
        if is_room_session(platform, ctx=self.ctx, session_key=session_key):
            if hasattr(self, "rooms"):
                self.rooms.note_activity(kind="")
            return
        self.activities.end(f"agent:{self.profile}:{session_id}", turn_id,
                            "stopped" if interrupted else "failed" if failed else "replied")
        with self.lock:
            body = self.replies.pop((session_id, turn_id), None)
            by_turn = self.delegated.pop(("turn", turn_id), False) if (turn_id is not None and turn_id != "") else False
            by_session = self.delegated.pop(("session", session_id), False) if (isinstance(session_id, str) and session_id) else False
            delegated = by_turn or by_session
            child = session_id in self.helpers
        if not isinstance(session_id, str) or not session_id or interrupted or not (completed or failed):
            return
        cron = self.ctx.current_cron_execution()
        if cron is not None:
            if failed:
                if hasattr(self, "inbox"):
                    self.inbox.note_failed_execution(getattr(cron, "execution_id", None), session_id)
                self.route("task-failed", session_id, title="Scheduled task failed", jobId=cron.job_id)
            elif hasattr(self, "inbox"):
                self.inbox.note_cron_ended()
            return
        if child:
            return  # Only subagent_stop reports the actual outcome to the parent.
        kind = reply_kind(self.ctx, session_id, platform)
        if kind == "reply" and delegated and completed and not failed and _chat_alerts_follow_ups(session_id, platform):
            # Hermes runs top-level `delegate_task` in the background and tells the model to end
            # this turn with a one-line status; the follow-up turn with the result is the alert.
            # Keep Turn 1 audible when the follow-up turn wouldn't alert (a Desktop-created chat
            # whose `turn_client()` Hermes clears on automation wakes, or stateless `api_server`).
            # See README.md, "What could break between Hermes releases".
            kind = "refresh"
        if kind:
            fields = {"title": "New reply"} if kind == "reply" else {}
            if kind == "reply" and body:
                fields["body"] = body
            if kind == "reply" and (in_use := self.in_use()) is not None:
                # Devices other than the one in use get it as a silent refresh, as in a muted chat
                # (`presence.py`). See README.md, "What could break between Hermes releases".
                fields["inUse"] = in_use
            self.route(kind, session_id, **fields)

    def in_use(self):
        turn_client = getattr(self.ctx, "turn_client", None)
        try:
            sender = turn_client() if callable(turn_client) else None
        except Exception:
            sender = None
        return presence.uses(presence.read(self.ctx), sender)

    def human(self, kind="", request_id="", session_id="", session_key="", prompt="", platform="", **_):
        if not request_id or kind not in ("approval", "clarify"):
            return
        if is_room_session(platform, ctx=self.ctx, session_key=session_key):
            if hasattr(self, "rooms"):
                self.rooms.note_activity(kind="request.opened")
            return
        source = {"askedIn": platform} if isinstance(platform, str) and platform in MESSAGING_PLATFORMS else {}
        routed = _routed_session_id(session_key)
        owner = routed or (session_id if isinstance(session_id, str) and session_id else "")
        # The alert is queued ahead of the row's update, so the update can't take its place in a
        # full queue, and a row that can't be told doesn't stop it.
        if kind == "approval":
            self.route("approval", session_id, title="Approval needed", body=prompt,
                       approvalId="hermes:" + request_id, **source)
        elif kind == "clarify":
            alert = {"title": "A question for you", "body": prompt, "questionId": "hermes:" + request_id, **source}
            if platform == "local" and owner:
                # Hold under the logical conversation owner so `on_session_prompt` finds it after compression.
                self.ask(owner, request_id, alert)
            else:
                self.route("question", session_id, **alert)
        # Hermes supplies the turn-bound routing key alongside `session_id`: bare on standalone
        # turns, `agent:<ns>:local:dm:<id>` / `agent:<ns>:detached:<id>` on gateway local and
        # detached turns, and a channel route elsewhere. Match whichever candidate holds the live
        # run (surviving mid-turn compression and later turns on a compressed segment).
        candidates = self._activity_keys(session_id, session_key)
        if candidates:
            try:
                # A messaging channel asks a batch one card at a time, each with a wait of its own, so
                # one deadline for the call would run out early there.
                self.activities.human(candidates[0], request_id,
                                      wait=clarify_wait() if kind == "clarify" and not source else None,
                                      alternates=candidates[1:])
            except (OSError, ValueError):
                pass  # Registration storage failures must not affect a turn.

    def room_activity(self, kind="", **_):
        if hasattr(self, "rooms"):
            self.rooms.note_activity(kind=kind)

    def status(self):
        devices = self.devices.all()
        deliveries = self.delivery.deliveries
        return {"version": self.version, "protocol": PROTOCOL, "liveActivities": 2, "localActivities": 1, "mutes": 1,
                "channelRequests": 1, "routineInbox": 1, "groupRooms": 1, "deviceTools": 1,
                "helperCompletions": 1, "deviceUse": 1,
                # Not on Hermes 0.22, whose chats don't say who started them.
                **({"people": 1} if people.supported() else {}), "devices": [
                    {"id": d["id"], "name": d["name"], "text": d["text"], "delivery": deliveries.get(d["id"])}
                    for d in devices]}

    def starters(self, sessions):
        if not people.supported():
            raise NotImplementedError
        if not isinstance(sessions, list) or len(sessions) > people.MAX_ASKED or any(
                not isinstance(session, str) or not session or len(session) > 512 for session in sessions):
            raise ValueError("Invalid sessions")
        return people.starters(self.devices.home, sessions)

    def wire(self, app, adapter):
        from aiohttp import web  # Already part of Hermes's API server.

        def guarded(handler):
            async def run(request):
                if not self.active:
                    return web.json_response({"error": "Plugin unloaded; restart required"}, status=503)
                # Custom routes have NO automatic auth gate. Use the server's profile-key check.
                denied = adapter._check_auth(request)
                if denied is not None:
                    return denied
                if not adapter._expected_api_key():
                    return web.json_response({"error": "API key required"}, status=401)
                return await handler(request)
            return run

        def device(request):
            return next((d for d in self.devices.all() if d["id"] == request.match_info["id"]), None)

        async def status(request):
            return web.json_response(await asyncio.to_thread(self.status))

        async def add(request):
            if request.content_length is not None and request.content_length > MAX_REGISTRATION:
                return web.json_response({"error": "Registration too large"}, status=413)
            raw = bytearray()
            async for chunk in request.content.iter_chunked(8192):
                raw.extend(chunk)
                if len(raw) > MAX_REGISTRATION:
                    return web.json_response({"error": "Registration too large"}, status=413)
            try:
                value = json.loads(raw)
                await asyncio.to_thread(self.devices.change, device=value)
                await asyncio.to_thread(self.activities.sync)
            except (ValueError, TypeError, KeyError, UnicodeError):
                return web.json_response({"error": "Invalid registration"}, status=400)
            except OSError:
                LOG.warning("Moonstone device file unavailable")
                return web.json_response({"error": "Device file unavailable"}, status=503)
            return web.json_response({"ok": True})

        async def remove(request):
            found = await asyncio.to_thread(device, request)
            if found is not None:
                await asyncio.to_thread(self.devices.change, remove=found)
                await asyncio.to_thread(self.activities.sync)
            return web.json_response({"removed": found is not None})

        async def test(request):
            found = await asyncio.to_thread(device, request)
            if found is None:
                return web.json_response({"error": "Unknown device"}, status=404)
            alert = {"v": 2, "kind": "reply", "title": "Moonstone notifications",
                     "body": "Sealed on your Hermes, opened on this device."}
            # The app's own nonce: a test passes on this alert, not on any alert that shows up.
            sent = await request.json() if request.can_read_body else {}
            if isinstance(sent, dict) and isinstance(sent.get("test"), str):
                alert["test"] = sent["test"][:64]
            try:
                code = await asyncio.to_thread(self.delivery.send, found, alert)
            except Exception:
                LOG.warning("Moonstone push failed")  # Exception text can contain secrets.
                code = 0
            return web.json_response({"status": code})

        # Hermes's earlier /p/{profile} catch-all shadows custom mirrored routes in v0.22.7.
        # These belong to the listener's own profile; use CLI for multiplexed siblings.
        try:
            app.router.add_get("/v1/moonstone/status", guarded(status))
            app.router.add_post("/v1/moonstone/devices", guarded(add))
            app.router.add_delete("/v1/moonstone/devices/{id}", guarded(remove))
            app.router.add_post("/v1/moonstone/devices/{id}/test", guarded(test))
        except RuntimeError:  # aiohttp's router is frozen once the server runs.
            LOG.warning("Moonstone plugin enabled while Hermes runs: restart Hermes to add its routes")


def register(ctx):
    from hermes_constants import get_hermes_home, get_default_hermes_root
    from gateway.platforms.send_targets import StandaloneSendPolicy

    home = get_hermes_home()
    root = get_default_hermes_root(home=home)
    devices = Devices(home, sequence_home=root)
    global _notifications
    notifications = _notifications = Notifications(ctx, devices)
    # on_session_start has no native turn ID in Hermes. pre_llm_call does, before the model runs.
    notifications.cron = CronDelivery(home, notifications.route)
    # Read per call: a gateway serving several profiles binds each tool call to its profile's home.
    notifications.requests = DeviceRequests(notifications.route, notifications.activities, get_hermes_home)
    notifications.inbox = InboxWatcher(home, notifications.profile, devices, notifications.delivery.submit_to)
    notifications.rooms = RoomWatcher(
        root, home, notifications.profile, devices,
        lambda device, alert: notifications.delivery.submit_to(device, alert, capability="rooms"),
    )
    ctx.register_hook("pre_tool_call", notifications.cron.before_tool)
    ctx.register_hook("post_tool_call", notifications.cron.after_tool)
    ctx.register_hook("pre_tool_call", notifications.tool_started)
    ctx.register_hook("post_tool_call", notifications.tool_finished)
    guide.register(ctx, VERSION)
    feedback.register(ctx)
    device_writes.register(ctx, get_hermes_home, notifications)
    ctx.register_platform("moonstone", "Moonstone", adapter_factory=lambda config: cron_adapter(notifications.cron, config),
                          check_fn=lambda: True, cron_deliver_env_var="MOONSTONE_HOME_CHANNEL",
                          standalone_sender_fn=notifications.cron.send,
                          standalone_send=StandaloneSendPolicy(media=True),
                          parse_target_ref_fn=lambda target: (target, None), platform_hint=PLATFORM_HINT)
    if hasattr(ctx, "register_system_prompt_section"):
        ctx.register_system_prompt_section("moonstone", _prompt_section, position="after_memory")
    ctx.register_hook("pre_llm_call", notifications.started)
    ctx.register_hook("subagent_start", notifications.helper_started)
    ctx.register_hook("subagent_stop", notifications.helper_stopped)
    ctx.register_hook("post_llm_call", notifications.capture)
    ctx.register_hook("on_session_end", notifications.ended)
    ctx.register_hook("on_human_input_request", notifications.human)
    ctx.register_hook("on_human_input_resolved", notifications.resolved)
    # A gateway Webapp's own cards (v0.23.5 on). An older Hermes warns about the name and never calls it.
    ctx.register_hook("on_session_prompt", notifications.prompted)
    ctx.register_hook("on_room_member_activity", notifications.room_activity)
    ctx.register_platform_handler("api_server", notifications.wire)
    ctx.on_unload(notifications.close)

    def setup(parser):
        parser.add_argument("action", choices=["add"])
        parser.add_argument("registration", nargs="?", help="Registration JSON; omit to read stdin")

    def command(args):
        try:
            raw = args.registration if args.registration is not None else sys.stdin.read(MAX_REGISTRATION + 1)
            if len(raw.encode()) > MAX_REGISTRATION:
                raise ValueError("Too large")
            devices.change(device=json.loads(raw))
            notifications.activities.sync()
        except (ValueError, TypeError, KeyError, OSError, UnicodeError):
            print("Invalid registration or unavailable device file", file=sys.stderr)
            raise SystemExit(1) from None
        print("Moonstone device registered")

    ctx.register_cli_command("moonstone", "Register a Moonstone device", setup, command)
