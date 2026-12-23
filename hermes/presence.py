"""Whether the person is at a computer that shows them a reply, so their phone's push can stay quiet.

Read from Hermes's client presence (`ctx.active_clients()`, v1.0.6 on): one entry per live connection
with the label it announced (`name`, `kind`), seconds since the person's last input there
(`idle_seconds`, from its `client.activity` reports or the input Hermes saw) and whether it can get
their attention itself (`can_alert`). It follows the app's own rule for OpenClaw (`AlertQuiet` in
the app): of this person's devices in use in the last two minutes, the one used most recently
alerts, and two used within 30 s of each other both alert, never neither.

A computer counts when it's Moonstone on a Mac (`name` `moonstone`, `kind` `desktop`) that reported
itself in use (`can_alert` True, sent only while its alerts are on), since it posts its own alert for
every Moonstone chat, or when the turn itself was sent from a computer (Hermes
Desktop, the Webapp or Moonstone's Mac), which is the person watching for that reply there, as
Hermes's own mobile connector decides. Moonstone's iPhone and iPad (`kind` `mobile`) say they're in
use while the app is on screen; one used as recently as that computer keeps the push audible.
"""

import math

# The app's `AlertQuiet.recent` and `AlertQuiet.beat`.
RECENT = 120.0
BEAT = 30.0
COMPUTER_KINDS = frozenset({"desktop", "webapp"})
CLIENT_NAME = "moonstone"


class _Malformed(Exception):
    pass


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


def at_computer(clients, turn_client=None):
    """Whether a reply's push should stay quiet: a computer that counts (see above) was used in the
    last `RECENT` seconds, more recently than any of Moonstone's phones and tablets by over `BEAT`.
    Anything Hermes didn't answer in its own shape says no, so a push is never lost to it."""
    if not isinstance(clients, (list, tuple)):
        return False
    try:
        from_computer = _sender_kind(turn_client) in COMPUTER_KINDS
        computer = phone = None
        for entry in clients:
            if not isinstance(entry, dict) or any(key not in entry for key in _KEYS):
                raise _Malformed
            idle, kind, ours = _idle(entry), _label(entry, "kind"), _label(entry, "name") == CLIENT_NAME
            can_alert = entry.get("can_alert")
            if can_alert is not None and not isinstance(can_alert, bool):
                raise _Malformed
            if idle is None:
                continue
            # Moonstone's Mac counts only on its own report (`can_alert` True): with its alerts off it
            # sends none, and a reply quieted here would reach the person nowhere. Hermes Desktop and
            # the Webapp count as Hermes's mobile connector counts them, unless they say they can't alert.
            reaches = can_alert is True if ours else can_alert is not False
            if kind in COMPUTER_KINDS and (ours or from_computer):
                if reaches and idle < RECENT:
                    computer = idle if computer is None else min(computer, idle)
            elif ours and kind == "mobile":
                phone = idle if phone is None else min(phone, idle)
    except _Malformed:
        return False
    return computer is not None and (phone is None or phone > computer + BEAT)


def read(ctx):
    """`ctx.active_clients()` for the running turn, or None on a Hermes without it or when it fails."""
    accessor = getattr(ctx, "active_clients", None)
    if not callable(accessor):
        return None
    try:
        return accessor()
    except Exception:
        return None
