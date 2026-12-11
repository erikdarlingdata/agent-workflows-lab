"""Tests for project_records.py (#276). Run: python components/workflow-spec/test_project_records.py

project() is the reference that the interpreter, the Windmill flow and the n8n workflow each compare their trimmed records with, so
these cases fix every rule that an engine has to match: the input is never changed, a value that is not a list or a record that is
not a dict passes as it is, keep follows the record's own order and adds nothing, drop removes the last part of a path and leaves a
missing part alone, and the order of the records is kept.
"""
import copy
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from project_records import project  # noqa: E402


def investigation_record(number):
    """A record of the investigations loop of morning-check.json: as `f`, and the ids of its do list."""
    return {
        "f": {"id": f"finding-{number}", "data": {"rows": [number] * 3}, "investigate": {"finding": number}},
        "investigation": {"exit_code": 0, "output": {"status": "ok", "result": number, "tool_data": {"blob": "x" * 20}}, "messages": ["m"]},
        "check_input": {"output": {"continue": True, "number_check_input": {"numbers": [number]}}},
        "number_check": {"output": {"status": "ok"}},
    }


class InputTests(unittest.TestCase):
    def test_the_input_is_unchanged_after_keep_and_drop(self):
        records = [investigation_record(1), investigation_record(2)]
        before = copy.deepcopy(records)
        project(records, keep=["f", "investigation"], drop=["investigation.output.tool_data", "f.data"])
        self.assertEqual(records, before)

    def test_the_input_is_unchanged_after_a_nested_drop_and_the_result_does_not_share_a_dict_it_cut(self):
        records = [investigation_record(1)]
        before = copy.deepcopy(records)
        out = project(records, drop=["investigation.output.tool_data"])
        self.assertEqual(records, before)
        self.assertIsNot(out[0]["investigation"]["output"], records[0]["investigation"]["output"])
        # Changing the answer leaves the input alone, so a later step cannot reach back into the records it was given.
        out[0]["investigation"]["output"]["status"] = "changed"
        self.assertEqual(records, before)

    def test_the_returned_list_is_a_new_list(self):
        records = [{"a": 1}]
        self.assertIsNot(project(records, keep=["a"]), records)
        self.assertIsNot(project(records, drop=["a"]), records)


class ShapeTests(unittest.TestCase):
    def test_a_value_that_is_not_a_list_comes_back_as_it_is(self):
        for value in (None, {"a": 1}, "text", 5, True):
            with self.subTest(value=value):
                self.assertIs(project(value, keep=["a"], drop=["a.b"]), value)

    def test_a_record_that_is_not_a_dict_is_kept_as_it_is(self):
        records = [None, "text", 5, ["a"], {"a": 1, "b": 2}]
        self.assertEqual(project(records, keep=["a"], drop=["a.x"]), [None, "text", 5, ["a"], {"a": 1}])

    def test_an_empty_list_stays_an_empty_list(self):
        self.assertEqual(project([], keep=["a"], drop=["b"]), [])

    def test_the_order_of_the_records_is_kept(self):
        records = [{"n": 3}, {"n": 1}, {"n": 2}]
        self.assertEqual(project(records, keep=["n"]), records)
        self.assertEqual(project(records, drop=["x"]), records)


class KeepTests(unittest.TestCase):
    def test_keep_filters_in_the_order_of_the_record_not_of_keep(self):
        out = project([{"a": 1, "b": 2, "c": 3}], keep=["c", "a"])
        self.assertEqual(list(out[0]), ["a", "c"])

    def test_keep_never_adds_a_key_the_record_lacks(self):
        out = project([{"a": 1}, {"b": 2}], keep=["a", "z"])
        self.assertEqual(out, [{"a": 1}, {}])

    def test_keep_leaves_the_kept_values_whole(self):
        record = investigation_record(1)
        out = project([record], keep=["investigation"])
        self.assertEqual(out, [{"investigation": record["investigation"]}])

    def test_keep_with_a_null_value_keeps_the_key(self):
        self.assertEqual(project([{"a": None, "b": 1}], keep=["a"]), [{"a": None}])


class DropTests(unittest.TestCase):
    def test_a_nested_drop_keeps_the_other_keys_of_each_dict_on_the_path(self):
        out = project([investigation_record(1)], drop=["investigation.output.tool_data"])
        investigation = out[0]["investigation"]
        self.assertEqual(investigation["output"], {"status": "ok", "result": 1})
        self.assertEqual(investigation["exit_code"], 0)
        self.assertEqual(investigation["messages"], ["m"])
        self.assertEqual(set(out[0]), {"f", "investigation", "check_input", "number_check"})

    def test_a_drop_of_one_part_removes_that_key_and_its_siblings_stay(self):
        out = project([{"a": 1, "b": 2}], drop=["a"])
        self.assertEqual(out, [{"b": 2}])

    def test_several_paths_drop_each_one(self):
        out = project([investigation_record(2)], drop=["investigation.output.tool_data", "check_input.output.number_check_input", "f.data", "f.investigate"])
        record = out[0]
        self.assertEqual(record["f"], {"id": "finding-2"})
        self.assertEqual(record["check_input"], {"output": {"continue": True}})
        self.assertNotIn("tool_data", record["investigation"]["output"])

    def test_two_paths_into_the_same_dict_both_apply(self):
        out = project([{"o": {"a": 1, "b": 2, "c": 3}}], drop=["o.a", "o.c"])
        self.assertEqual(out, [{"o": {"b": 2}}])

    def test_a_missing_part_changes_nothing(self):
        record = {"a": {"b": 1}}
        for path in ("x", "x.y", "a.x", "a.x.y", "a.b.c.d"):
            with self.subTest(path=path):
                self.assertEqual(project([record], drop=[path]), [record])

    def test_a_part_that_is_not_a_dict_changes_nothing(self):
        record = {"list": [{"k": 1}], "text": "abc", "none": None, "number": 4}
        for path in ("list.k", "text.x", "none.x", "number.x", "list.0"):
            with self.subTest(path=path):
                self.assertEqual(project([record], drop=[path]), [record])

    def test_a_drop_on_a_record_that_is_not_a_dict_changes_nothing(self):
        self.assertEqual(project([None, "x"], drop=["a.b"]), [None, "x"])


class BothTests(unittest.TestCase):
    def test_keep_then_drop_inside_what_is_kept(self):
        out = project([investigation_record(1)], keep=["investigation", "f"], drop=["investigation.output.tool_data", "f.data"])
        self.assertEqual(set(out[0]), {"f", "investigation"})
        self.assertEqual(out[0]["f"], {"id": "finding-1", "investigate": {"finding": 1}})
        self.assertNotIn("tool_data", out[0]["investigation"]["output"])

    def test_neither_keep_nor_drop_returns_the_records_unchanged(self):
        records = [investigation_record(1)]
        self.assertEqual(project(records), records)


if __name__ == "__main__":
    unittest.main()
