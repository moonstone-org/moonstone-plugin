import json
import os
from pathlib import Path
import stat
import tempfile
import unittest

# The suite loads the plugin as a package of its own (`test_notifications`).
if __package__:
    from . import test_notifications  # noqa: F401
else:
    import test_notifications  # noqa: F401
from moonstone_test_plugin import calls


class RecordsTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.records = calls.Records(self.home)

    def line(self, entry, text="Hi", person=True, **more):
        return {"session": "s1", "call": "c1", "entry": entry, "person": person, "text": text, "at": 10.0, **more}

    def test_only_spoken_lines_are_synced(self):
        self.assertTrue(self.records.add(self.line("e1")))
        self.assertTrue(self.records.add(self.line("e2", "On it.", person=False)))
        self.assertFalse(self.records.add(self.line("e1", "Again")))
        self.assertTrue(self.records.add(self.line("e1", call="c2")))
        for old in ({"row": 42, "text": "Search", "request": "t1"}, {"answered": 42}):
            with self.assertRaises(ValueError):
                self.records.add({"session": "s1", "call": "c1", **old})
        self.assertEqual([x["text"] for x in self.records.read("s1")["lines"]], ["Hi", "On it.", "Hi"])
        self.assertEqual(self.records.read("other"), {"lines": []})

    def test_an_existing_transcript_keeps_its_lines_without_hiding_an_answer(self):
        self.records.add(self.line("e1"))
        file = next(Path(self.home, "moonstone-calls").glob("*.json"))
        old = json.loads(file.read_text())
        old.update({"consults": [{"row": 33}], "answered": [{"row": 33}]})
        file.write_text(json.dumps(old))
        self.assertEqual(self.records.read("s1"), {"lines": old["lines"]})

    def test_files_are_private_and_named_by_hash(self):
        self.records.add(self.line("e1", session="../../escape"))
        [file] = [f for f in Path(self.home, "moonstone-calls").iterdir() if f.suffix == ".json"]
        self.assertNotIn("escape", file.name)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(os.stat(file).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(file.parent).st_mode), 0o700)

    def test_bad_input_is_refused(self):
        for value in ({"call": "c1", "row": 1}, {"session": "s1", "row": 1}, {"session": "s1", "call": "c1", "row": True},
                      {"session": "s1", "call": "c1", "row": -1}, {"session": "s1", "call": "c1", "row": 1, "text": 5},
                      {"session": "s1", "call": "c1", "row": 1, "request": "r" * 200},
                      {"session": "s1", "call": "c1", "answered": 0}, {"session": "s1", "call": "c1", "answered": "42"},
                      {"session": "s1", "call": "c1", "answered": False}, {"session": "s1", "answered": 1},
                      {"session": "s1", "call": "c1", "answered": 10**400}, {"session": "s1", "call": "c1", "row": 2**53 + 1},
                      self.line("e1", text="  "), self.line("e1", person="yes"),
                      self.line("x" * 200), {"session": "s" * 200, "call": "c1", "row": 1}):
            with self.assertRaises(ValueError):
                self.records.add(value)
        with self.assertRaises(ValueError):
            self.records.read("")

    def test_a_time_json_cant_hold_is_replaced_and_the_record_stays_readable(self):
        for i, at in enumerate((float("inf"), float("nan"), 10 ** 400)):
            self.assertTrue(self.records.add(self.line(f"e{i}", at=at)))
        record = self.records.read("s1")
        self.assertEqual(len(record["lines"]), 3)
        self.assertTrue(all(0 < l["at"] < 1e11 for l in record["lines"]))
        json.dumps(record, allow_nan=False)

    def test_a_long_line_is_cut_and_the_oldest_lines_go_past_the_limit(self):
        self.records.add(self.line("long", "x" * 9000))
        self.assertEqual(len(self.records.read("s1")["lines"][0]["text"]), calls.MAX_TEXT)
        file = next(f for f in Path(self.home, "moonstone-calls").iterdir() if f.suffix == ".json")
        record = json.loads(file.read_text(encoding="utf-8"))
        record["lines"] = [dict(record["lines"][0], entry=f"e{i}") for i in range(calls.MAX_LINES)]
        file.write_text(json.dumps(record), encoding="utf-8")
        self.records.add(self.line("newest"))
        lines = self.records.read("s1")["lines"]
        self.assertEqual((len(lines), lines[0]["entry"], lines[-1]["entry"]), (calls.MAX_LINES, "e1", "newest"))


if __name__ == "__main__":
    unittest.main()
