import json
from pathlib import Path
import unittest
import urllib.parse
from unittest.mock import patch

# The suite loads the plugin as a package of its own (`test_notifications`).
if __package__:
    from . import test_notifications  # noqa: F401
else:
    import test_notifications  # noqa: F401
from moonstone_test_plugin import feedback

DRAFT = {"kind": "bug", "from": "person", "title": "Voice note cut off", "details": "I recorded 40 seconds and only 12 arrived."}


class Context:
    def __init__(self):
        self.tools, self.hooks = [], []

    def register_tool(self, **tool):
        self.tools.append(tool)

    def register_hook(self, name, callback):
        self.hooks.append((name, callback))


class FeedbackTest(unittest.TestCase):
    def test_registers_only_the_tool(self):
        ctx = Context()
        feedback.register(ctx)
        self.assertEqual([tool["name"] for tool in ctx.tools], [feedback.NAME])
        self.assertEqual(ctx.hooks, [])

    def test_the_tool_sends_nothing_and_tells_the_agent_the_person_sends_it_from_its_card(self):
        with patch("urllib.request.urlopen") as urlopen, patch("urllib.request.OpenerDirector.open") as opened:
            answer = json.loads(feedback.handle(DRAFT, session_id="s1"))
        urlopen.assert_not_called()
        opened.assert_not_called()
        self.assertIs(answer["shown"], True)
        self.assertIn("never say it was sent", answer["note"])
        self.assertIn("call moonstone_feedback again with the whole revised draft", answer["note"])
        self.assertIn(f"[Send Feedback]({feedback.send_feedback_link(feedback.parse_draft(DRAFT))})", answer["note"])

    def test_a_draft_missing_a_field_or_too_long_for_its_card_goes_back_to_the_agent(self):
        error = lambda draft: json.loads(feedback.handle(draft))["error"]
        self.assertIn("kind must be one of", error({**DRAFT, "kind": "rant"}))
        self.assertIn("from must be person", error({k: v for k, v in DRAFT.items() if k != "from"}))
        self.assertIn("from must be person", error({**DRAFT, "from": "team"}))
        self.assertIn("title", error({**DRAFT, "title": " \n "}))
        self.assertIn("Shorten the details", error({**DRAFT, "details": "x" * 401}))
        self.assertEqual(feedback.parse_draft({**DRAFT, "title": "  Voice\nnote ", "details": "One.\r\n\r\n\r\n\x07Two.", "quote": "dropped"}),
                         {"kind": "bug", "from": "person", "title": "Voice note", "details": "One.\n\nTwo."})

    def test_the_link_opens_send_feedback_with_the_draft(self):
        link = feedback.send_feedback_link(feedback.parse_draft(DRAFT))
        query = urllib.parse.urlsplit(link)
        self.assertEqual((query.scheme, query.netloc), ("moonstone", "feedback"))
        self.assertEqual(urllib.parse.parse_qs(query.query)["text"], [feedback.draft_text(feedback.parse_draft(DRAFT))])
        # A parenthesis in the draft can't end the Markdown link early.
        self.assertNotRegex(feedback.send_feedback_link({**feedback.parse_draft(DRAFT), "details": "It stopped (after 12 s) :)"}), r"[()]")

    def test_the_same_limits_as_the_openclaw_plugin(self):
        source = Path(feedback.__file__).resolve().parents[1] / "openclaw" / "feedback.ts"
        with open(source, encoding="utf-8") as file:
            self.assertIn("export const feedbackLimits = { title: 80, details: 400 };", file.read())


if __name__ == "__main__":
    unittest.main()
