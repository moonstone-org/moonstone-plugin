import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

# The suite loads the plugin as a package of its own (`test_notifications`).
if __package__:
    from . import test_notifications  # noqa: F401
else:
    import test_notifications  # noqa: F401
from moonstone_test_plugin import PLATFORM_HINT, _prompt_section, guide


class Context:
    def __init__(self):
        self.tools = []

    def register_tool(self, **tool):
        self.tools.append(tool)


class GuideTest(unittest.TestCase):
    def test_registers_one_tool_that_answers_with_the_guide(self):
        ctx = Context()
        guide.register(ctx, "9.9.9")
        [tool] = ctx.tools
        self.assertEqual((tool["name"], tool["toolset"], tool["schema"]["name"]), ("moonstone_guide", "moonstone", "moonstone_guide"))
        text = tool["handler"]({})
        self.assertTrue(text.startswith("# Moonstone, for agents"))
        self.assertIn("## How this guide works", text)
        self.assertIn("\n## Hermes\n", text)
        self.assertIn("\n## External docs\n", text)
        self.assertNotIn("\n## OpenClaw\n", text)
        self.assertNotIn("show_widget", text)
        self.assertNotIn("moonstone_request_permissions", text)
        self.assertNotIn("\n\n\n", text)
        self.assertIn("Moonstone Plugin 9.9.9", text)

    def test_hermes_agents_get_the_inline_preview_format_in_both_entry_points(self):
        for instructions in (PLATFORM_HINT, guide.answer("9.9.9")()):
            self.assertIn('::preview{file="', instructions)
            self.assertIn('outside code', instructions)
            self.assertIn('actual path', instructions)
            self.assertIn('data-hermes-send', instructions)
        self.assertIn("moonstone_guide", PLATFORM_HINT)

    def test_prompt_section_injects_hint_for_gateway_webapp_moonstone_chats_only(self):
        with patch("moonstone_test_plugin._has_screen", return_value=False):
            self.assertEqual(_prompt_section({"platform": "desktop", "client": "moonstone"}), PLATFORM_HINT)
        self.assertEqual(_prompt_section({"platform": "moonstone", "client": "moonstone"}), "")
        self.assertEqual(_prompt_section({"platform": "desktop", "client": "desktop"}), "")
        self.assertEqual(_prompt_section({"platform": "telegram", "client": ""}), "")
        self.assertEqual(_prompt_section(None), "")

    def test_an_agent_with_a_screen_of_its_own_knows_it_can_be_turned_on(self):
        def desktop(supported, missing):
            runtime = SimpleNamespace(is_supported_host=lambda: supported, missing_binaries=lambda: missing)
            package = SimpleNamespace(runtime=runtime)
            return patch.dict(sys.modules, {"bots": SimpleNamespace(desktop=package), "bots.desktop": package, "bots.desktop.runtime": runtime})
        chat = {"platform": "desktop", "client": "moonstone"}
        with desktop(True, []):
            self.assertIn("moonstone://screen", _prompt_section(chat))
            self.assertEqual(_prompt_section({"platform": "desktop", "client": "desktop"}), "")
        for supported, missing in ((False, []), (True, ["Xvnc"])):
            with desktop(supported, missing):
                self.assertEqual(_prompt_section(chat), PLATFORM_HINT)

    def test_strip_section_drops_only_requested_section_and_respects_fences(self):
        sample = "# Title\r\n\r\n## Shared\r\n\r\nKeep.\r\n\r\n## Drop\r\n\r\n```md\r\n## KeepNext\r\n```\r\n\r\n### Sub\r\n\r\nGone.\r\n\r\n## KeepNext\r\n\r\nStill here.\r\n"
        self.assertEqual(guide.strip_section(sample, "Drop"), "# Title\n\n## Shared\n\nKeep.\n\n## KeepNext\n\nStill here.")
        self.assertEqual(guide.strip_section(sample, "KeepNext"), "# Title\n\n## Shared\n\nKeep.\n\n## Drop\n\n```md\n## KeepNext\n```\n\n### Sub\n\nGone.")
        self.assertEqual(guide.strip_section(sample, "Missing"), sample.replace("\r\n", "\n").rstrip())

    # Caught the two plugins shipping different guides in #1605: keep it through any clean-up.
    def test_ships_the_same_guide_as_the_openclaw_plugin(self):
        here = Path(guide.__file__).parent
        self.assertEqual((here / "guide.md").read_text(encoding="utf-8"), (here.parent / "guide.md").read_text(encoding="utf-8"),
                         "run `npm run build` in plugins/ to copy guide.md into hermes/")


if __name__ == "__main__":
    unittest.main()
