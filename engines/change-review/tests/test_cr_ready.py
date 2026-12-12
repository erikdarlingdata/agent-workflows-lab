"""Test of cr_ready.py: whether one set of change-candidates is ready for the sample reads (#147 section 2, part 9a).

    python -B engines/change-review/tests/test_cr_ready.py
"""
import json
import subprocess
import sys
import unittest
from unittest import mock

import crcase as cc

import cr_ready  # noqa: E402
import planted_step  # noqa: E402


def ready(doc):
    out = cr_ready.run(doc, cc.CONFIG)
    return out["status"], out["continue"], out["outcome"]


class TheReadyStep(unittest.TestCase):
    def test_a_ready_set_goes_on(self):
        self.assertEqual(ready({"set": {"change_key": cc.KEY, "state": "ready", "windows": cc.WINDOWS}}), ("ok", True, None))

    def test_any_other_state_is_not_ready(self):
        for state in ("too_recent", "too_old", "cannot_place", "Ready", "ready "):
            with self.subTest(state=state):
                self.assertEqual(ready({"set": {"change_key": cc.KEY, "state": state}}), ("ok", False, "not_ready"))

    def test_a_ready_set_of_another_source_is_not_ready(self):
        """Only server_config changes are judged: a ready database_config or trace_flags set must not run the sample reads and the gates
        that change-verdict would then answer with 'not checked'."""
        for source in ("database_config", "trace_flags"):
            with self.subTest(source=source):
                self.assertEqual(ready({"set": {"change_key": cc.KEY, "state": "ready", "source": source, "windows": cc.WINDOWS}}),
                                 ("ok", False, "not_ready"))
        self.assertEqual(ready({"set": {"change_key": cc.KEY, "state": "ready", "source": "server_config", "windows": cc.WINDOWS}}), ("ok", True, None))

    def test_an_input_that_is_not_valid_is_bad_input(self):
        for doc in ({}, {"set": None}, {"set": []}, {"set": {}}, {"set": {"state": 1}}, {"set": {"state": ""}}, {"set": {"state": "ready"}, "x": 1}):
            with self.subTest(doc=str(doc)):
                self.assertEqual(ready(doc), ("precondition", False, "bad_input"))

    def test_the_command_line_exits_by_continue(self):
        for doc, code in (({"set": {"state": "ready"}}, 0), ({"set": {"state": "cannot_place"}}, 1), ([], 1)):
            with self.subTest(code=code):
                done = subprocess.run([sys.executable, str(cc.CR / "cr_ready.py")], input=json.dumps(doc).encode(), capture_output=True, timeout=60)
                self.assertEqual(done.returncode, code)


class Plants(unittest.TestCase):
    def test_each_plant_fails_its_case(self):
        real = cr_ready.run
        plants = [
            ("every set is ready", planted_step.patch("ready_for_every_state"), "test_any_other_state_is_not_ready"),
            ("no set is ready", mock.patch.object(cr_ready, "run", lambda doc, config: {**real(doc, config), "continue": False}), "test_a_ready_set_goes_on"),
            ("the state is read without its case", mock.patch.object(cr_ready, "run", lambda doc, config: real(
                {**doc, "set": {**doc["set"], "state": doc["set"]["state"].strip().lower()}} if isinstance(doc.get("set"), dict)
                and isinstance(doc["set"].get("state"), str) else doc, config)), "test_any_other_state_is_not_ready"),
            ("a ready set of any source goes on", mock.patch.object(cr_ready, "run", lambda doc, config: real(
                {**doc, "set": {**doc["set"], "source": "server_config"}} if isinstance(doc.get("set"), dict) else doc, config)),
             "test_a_ready_set_of_another_source_is_not_ready"),
        ]
        for description, patch, method in plants:
            with self.subTest(plant=description):
                self.assertTrue(cc.caught(TheReadyStep, method, patch), f"the planted defect '{description}' passed its case")


if __name__ == "__main__":
    unittest.main()
