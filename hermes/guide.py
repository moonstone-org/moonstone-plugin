"""The moonstone_guide tool: what the person can do with their agent in Moonstone.

guide.md is a copy of the repository's plugins/guide.md, which the OpenClaw plugin reads too;
`npm run build` copies it here, since Hermes installs only this folder. Read on each call, so an
edit shows without a restart.
"""

import re
from pathlib import Path

NAME = "moonstone_guide"
DESCRIPTION = ("Reference for Moonstone (the iPhone, iPad and Mac app the person is chatting with you in): features, "
               "where settings live (calls, voice, reading aloud, voice notes, notifications, models, permissions, "
               "appearance, widgets, connectors), and in-app links. Always call this before answering any question "
               "about Moonstone, its features, where to find or change an app setting (such as call voice, "
               "notifications, or connecting a service), what you can do here or on their device (reminders, events, "
               "contacts, alarms, Health), before telling them something can't be shown or done here, when a note or "
               "skill of yours is written for another chat app such as Telegram, or when the user wants a service or "
               "capability you have no tools for.")
SCHEMA = {"name": NAME, "description": DESCRIPTION, "parameters": {"type": "object", "properties": {}}}
GUIDE = Path(__file__).with_name("guide.md")


def strip_section(markdown, heading):
    """Drops one `## <heading>` section (to the next `#`/`##` heading) so each plugin serves only its
    own backend automatically without asking the model for a parameter."""
    out = []
    skipping = False
    fence = None
    for line in markdown.replace("\r\n", "\n").split("\n"):
        if fence:
            if re.match(rf"^ {{0,3}}{re.escape(fence[0])}{{{len(fence)},}}\s*$", line):
                fence = None
        else:
            opened = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
            if opened and (opened.group(1)[0] == "~" or "`" not in opened.group(2)):
                fence = opened.group(1)
        if not fence and re.match(r"^#{1,2} ", line):
            was_skipping = skipping
            skipping = line.rstrip() == f"## {heading}"
            if skipping:
                while out and out[-1] == "":
                    out.pop()
                continue
            if was_skipping and out and out[-1] != "":
                out.append("")
        if not skipping:
            out.append(line)
    return "\n".join(out).rstrip()


def answer(version):
    def moonstone_guide(args=None, **_):
        return (strip_section(GUIDE.read_text(encoding="utf-8"), "OpenClaw")
                + f"\n\n## On this gateway\n\n- Hermes Agent, with the Moonstone Plugin {version}.\n")
    return moonstone_guide


def register(ctx, version):
    ctx.register_tool(name=NAME, toolset="moonstone", schema=SCHEMA, handler=answer(version), description=DESCRIPTION)
