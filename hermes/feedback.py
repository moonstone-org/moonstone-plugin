"""moonstone_feedback: the agent drafts feedback about Moonstone as the person would write it, and the app
shows it as a card in the chat. The tool sends nothing: the card's Send opens Moonstone's own Send
Feedback with the draft filled in, where the person sees everything a report carries and sends it.
See README.md, "Feedback about Moonstone".
"""

import json
import re
import urllib.parse

NAME = "moonstone_feedback"
KINDS = ("bug", "confusing", "request", "praise")
# Who raised it: the person, asking for it, or the agent, which noticed it and offered. The team files
# the person's as a tester's feedback and the agent's as an agent report.
ORIGINS = ("person", "agent")
# The same limits as the OpenClaw plugin's (openclaw/feedback.ts): short enough to read in one card.
LIMITS = {"title": 80, "details": 400}

DESCRIPTION = (
    "Drafts feedback about the Moonstone app for the team that makes it. Moonstone shows the draft as a card, and the person sends it from there. "
    "When they ask you to report something about Moonstone, draft it right away. "
    "Otherwise offer it when Moonstone itself let them down: a voice note or photo arrived cut off, "
    "a Moonstone tool failed, the app broke or confused them, they want something it can't do, or they're annoyed with the app. "
    "Offer it in one line at the end of your reply, once you've done what you can, even when you're asking them to send something again. "
    "Never for your own mistakes, the model, the gateway, Hermes or another service, never while you still have work to do, "
    "and at most once a chat: not after an earlier offer or report in it, whatever they answered. "
    "Set from to person when they asked, or agent when you offered. "
    "Write one issue as they would, in the first person (\"I held the mic for 40 seconds…\", or \"My agent noticed…\" when you raised it), with everything they told you about it and nothing private: no names (yours included), addresses, or what the chat is about beyond the problem. "
    "When they want it changed, call this again with the whole revised draft: the newest draft replaces the card."
)
SCHEMA = {"name": NAME, "description": DESCRIPTION, "parameters": {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": list(KINDS),
                 "description": "bug: something broke. confusing: the app confused them. request: something it can't do. praise: something they liked."},
        "from": {"type": "string", "enum": list(ORIGINS),
                 "description": "person: they asked you to report it. agent: you noticed it and offered, and they agreed."},
        "title": {"type": "string", "maxLength": LIMITS["title"], "description": "One line, as a list of issues would show it."},
        "details": {"type": "string", "maxLength": LIMITS["details"],
                    "description": "What they tried, what happened and what they wanted, in a few short sentences, written as them: I, my."},
    },
    "required": ["kind", "from", "title", "details"],
}}


def _one_line(text):
    return re.sub(r"[\s\x00-\x1f\x7f]+", " ", text).strip()


def _paragraphs(text):
    text = re.sub(r"\r\n?", "\n", text)
    text = re.sub(r"[\x00-\x09\x0b-\x1f\x7f]", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def draft_text(draft):
    """The draft as Send Feedback opens with it."""
    return f"{draft['title']}\n\n{draft['details']}"


def parse_draft(args):
    """The draft the agent wrote, checked, or what it has to fix (a str)."""
    args = args if isinstance(args, dict) else {}
    kind, origin, title, details = (args.get(key) for key in ("kind", "from", "title", "details"))
    if kind not in KINDS:
        return f"kind must be one of {', '.join(KINDS)}."
    if origin not in ORIGINS:
        return "from must be person (they asked you to report it) or agent (you noticed it and offered)."
    if not isinstance(title, str) or not _one_line(title):
        return "Write a one-line title."
    if not isinstance(details, str) or not _paragraphs(details):
        return "Write the details: what they tried, what happened, what they wanted."
    draft = {"kind": kind, "from": origin, "title": _one_line(title), "details": _paragraphs(details)}
    for field in ("title", "details"):
        if len(draft[field]) > LIMITS[field]:
            return f"Shorten the {field} to {LIMITS[field]} characters."
    return draft



def send_feedback_link(draft):
    """Opens Send Feedback in Moonstone with the draft filled in, for a person the agent reaches outside
    Moonstone's chats (a channel), where no card shows."""
    return "moonstone://feedback?text=" + urllib.parse.quote(draft_text(draft), safe="")


def draft_shown(draft):
    """What the agent hears once the card is up: nothing went, the person sends it."""
    return ("The person sees your draft as a card in this chat, with Send and Cancel. "
            "Send opens Moonstone's Send Feedback with it filled in, where they check it and send it themselves, so never say it was sent. "
            "Tell them in a few words to check it and tap Send, then go back to what you were doing. "
            "If they want changes, call moonstone_feedback again with the whole revised draft. "
            "If you're reaching them outside Moonstone (a channel such as Telegram), no card shows: give them this link instead, "
            f"which opens Send Feedback with the draft. [Send Feedback]({send_feedback_link(draft)})")


def handle(args=None, **_):
    """Checks the draft; the app draws the card from the call's own arguments."""
    draft = parse_draft(args)
    if isinstance(draft, str):
        return json.dumps({"error": draft})
    return json.dumps({"shown": True, "note": draft_shown(draft)})


def register(ctx):
    ctx.register_tool(name=NAME, toolset="moonstone", schema=SCHEMA, handler=handle, description=DESCRIPTION)
