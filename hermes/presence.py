"""Which of a person's devices a reply should alert, so the ones they aren't on stay quiet.

Read from Hermes's client presence (`ctx.active_clients()`, v1.0.6 on): one entry per live connection
with the label it announced (`name`, `kind`), seconds since the person's last input there
(`idle_seconds`, from its `client.activity` reports or the input Hermes saw) and whether it can get
their attention itself (`can_alert`). It follows the app's own rule for OpenClaw (`AlertQuiet` in
the app): of this person's devices in use in the last two minutes, the one used most recently
alerts, and two used within 30 s of each other both alert, never neither.

- **An iPhone or iPad** (`kind` `mobile`) says it's in use while the app is on screen. Hermes doesn't
  say which device a connection is, so the app puts it in its name, `moonstone.<tag>`, the tag made
  from the id it registered here with (`tag`). It quiets the others while it says it can alert. One
  without a tag of a device registered here (an older app) may be any of them, so it quiets none, and
  its use counts as every device's own.
- **A computer** quiets every iPhone and iPad used less recently when it's Moonstone on a Mac (`name`
  `moonstone`, `kind` `desktop`) that reported itself in use (`can_alert` True, sent only while its
  alerts are on), since it posts its own alert for every Moonstone chat, or when the turn itself was
  sent from a computer (Hermes Desktop, the Webapp or Moonstone's Mac), which is the person watching
  for that reply there, as Hermes's own mobile connector decides.

Moonstone on a Mac that names its person, `moonstone.<person>`, quiets only that person's devices: it
posts nothing for a chat someone else started, and as a Mac never registers, its name can be the only
sign of a second person. On a gateway several people share (`people.is_shared`) so do iPhones and iPads,
by the ids they registered, and a computer that names nobody quiets no one: a second alert beats none.
"""

import hashlib
import math

from .people import groups

# The app's `AlertQuiet.recent` and `AlertQuiet.beat`.
RECENT = 120.0
BEAT = 30.0
COMPUTER_KINDS = frozenset({"desktop", "webapp"})
CLIENT_NAME = "moonstone"


class _Malformed(Exception):
    pass


def tag(device_id):
    """What the app puts after `moonstone.` for the device registered as `device_id`
    (`SealedLedger.deviceHashPrefix` in the app)."""
    return hashlib.sha256(device_id.encode()).hexdigest()[:8]


def is_moonstone(name):
    """Whether a connection's label is Moonstone's, with a device's tag or without."""
    return isinstance(name, str) and name.partition(".")[0] == CLIENT_NAME


def _idle(entry):
    """Seconds since the last input there, None when nothing was seen from it."""
    idle = entry.get("idle_seconds")
    if idle is None:
        return None
    if isinstance(idle, bool) or not isinstance(idle, (int, float)):
        raise _Malformed
    try:
        idle = float(idle)
    except OverflowError:
        raise _Malformed
    # Hermes measures it on its own clock and never answers less than nothing.
    if not math.isfinite(idle) or idle < 0:
        raise _Malformed
    return idle


def _label(entry, key):
    value = entry.get(key)
    if value is not None and not isinstance(value, str):
        raise _Malformed
    return value


# Every entry Hermes gives carries these, null when unknown.
_KEYS = ("name", "kind", "idle_seconds", "can_alert")


def _sender_kind(turn_client):
    """The kind of client that sent the turn: `turn_client()` is None or `{name, kind?}`."""
    if turn_client is None:
        return None
    if not isinstance(turn_client, dict) or not isinstance(turn_client.get("name"), str):
        raise _Malformed
    return _label(turn_client, "kind")


def uses(clients, turn_client=None):
    """When each client that matters to a reply's alert was last used, in seconds: `computers`, those
    that count (see above) by the person each names, "" for nobody, `phones` by tag, and `alerting`,
    those of `phones` that can alert. None when Hermes answered in a shape not its own, so a push is
    never lost to it."""
    if not isinstance(clients, (list, tuple)):
        return None
    computers, phones, alerting = {}, {}, {}
    try:
        from_computer = _sender_kind(turn_client) in COMPUTER_KINDS
        for entry in clients:
            if not isinstance(entry, dict) or any(key not in entry for key in _KEYS):
                raise _Malformed
            idle, kind, name = _idle(entry), _label(entry, "kind"), _label(entry, "name")
            ours, can_alert = is_moonstone(name), entry.get("can_alert")
            if can_alert is not None and not isinstance(can_alert, bool):
                raise _Malformed
            if idle is None:
                continue
            # Moonstone counts only on its own report (`can_alert` True): with its alerts off it
            # sends none, and a reply quieted here would reach the person nowhere. Hermes Desktop and
            # the Webapp count as Hermes's mobile connector counts them, unless they say they can't alert.
            reaches = can_alert is True if ours else can_alert is not False
            if kind in COMPUTER_KINDS and (ours or from_computer):
                if reaches:
                    person = name.partition(".")[2] if ours else ""
                    computers[person] = min(computers.get(person, math.inf), idle)
            elif ours and kind == "mobile":
                device = name.partition(".")[2]
                phones[device] = min(phones.get(device, math.inf), idle)
                if reaches:
                    alerting[device] = min(alerting.get(device, math.inf), idle)
    except _Malformed:
        return None
    return {"computers": computers, "phones": phones, "alerting": alerting}


def quieted(use, devices, shared=False):
    """The ids of the registered `devices` a reply should reach silently, given `uses`: another
    device or a computer was used in the last `RECENT` seconds, more recently by over `BEAT`. For a
    device that names its person, never a Mac naming someone else, and once `shared` only their own."""
    if use is None:
        return set()
    tags = {device["id"]: tag(device["id"]) for device in devices}
    unnamed = min((idle for device, idle in use["phones"].items() if device not in tags.values()), default=math.inf)
    quiet = set()
    persons = groups(devices)
    named = {device["id"]: set(device.get("people") or ()) for device in devices}
    for device_id, mine in tags.items():
        person = next((ids for ids in persons if ids & named[device_id]), None)
        others = [tags[id] for id in tags if id != device_id and (not shared or person is None or person & named[id])]
        computers = [idle for id, idle in use["computers"].items()
                     if person is None or (id in person if id else not shared)]
        here = min(use["phones"].get(mine, math.inf), unnamed)
        # Only a device registered here gets this reply's alert in the others' place.
        elsewhere = min([*computers, *(use["alerting"].get(other, math.inf) for other in others)], default=math.inf)
        if elsewhere < RECENT and here > elsewhere + BEAT:
            quiet.add(device_id)
    return quiet


def read(ctx):
    """`ctx.active_clients()` for the running turn, or None on a Hermes without it or when it fails."""
    accessor = getattr(ctx, "active_clients", None)
    if not callable(accessor):
        return None
    try:
        return accessor()
    except Exception:
        return None
