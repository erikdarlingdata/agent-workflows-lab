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
from project_records import field_equals as real_field_equals, project  # noqa: E402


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


def log_record(server, collector="wait_stats", **more):
    """A record of the logs loop of morning-check.json: as `row`, and the ids of its do list."""
    return {"row": {"server": server, "collector": collector}, "schedule": {"output": {"every": 10}}, "log": {"output": {"server": server}}, **more}


FIELD = ["row", "server"]

# The rules of `where`, each as (name, the call for a given project function, what it must give). The plants below run the same table
# with one rule broken and require the named case to fail, so a case that does not depend on its rule shows up there.
OWN = [log_record("lab-a"), log_record("lab-b"), log_record("lab-a", "perfmon"), log_record("lab-c")]
WHERE_CASES = [
    ("exact", lambda p: p(OWN, where=(FIELD, "lab-a")), [OWN[0], OWN[2]]),
    ("no_record_for_the_name", lambda p: p(OWN, where=(FIELD, "lab-z")), []),
    ("the_order_is_kept", lambda p: p([log_record("lab-a", "c"), log_record("lab-b"), log_record("lab-a", "a")], where=(FIELD, "lab-a")),
     [log_record("lab-a", "c"), log_record("lab-a", "a")]),
    ("two_records_for_one_name_are_both_kept", lambda p: p([log_record("lab-a"), log_record("lab-a")], where=(FIELD, "lab-a")),
     [log_record("lab-a"), log_record("lab-a")]),
    ("a_name_that_differs_only_by_case_is_another_name",
     lambda p: p([log_record("LAB-A", "x"), log_record("lab-a", "y")], where=(FIELD, "lab-a")), [log_record("lab-a", "y")]),
    ("no_trimming", lambda p: p([log_record(" lab-a"), log_record("lab-a "), log_record("lab-a", "y")], where=(FIELD, "lab-a")),
     [log_record("lab-a", "y")]),
    ("a_record_that_is_not_a_dict_is_left_out", lambda p: p([None, "lab-a", 5, ["lab-a"], log_record("lab-a")], where=(FIELD, "lab-a")),
     [log_record("lab-a")]),
    ("a_missing_field_is_left_out", lambda p: p([{"row": {}}, {"other": 1}, {}, log_record("lab-a")], where=(FIELD, "lab-a")), [log_record("lab-a")]),
    ("a_field_that_is_not_a_string_is_left_out",
     lambda p: [p([{"row": {"server": value}}, log_record("lab-b")], where=(FIELD, text)) for value, text in ((5, "5"), (True, "True"), (None, "None"), (["a"], "['a']"))],
     [[], [], [], []]),
    ("a_field_reached_through_something_that_is_not_a_dict_is_left_out",
     lambda p: p([{"row": "lab-a"}, {"row": ["lab-a"]}, {"row": None}, {"row": [{"server": "lab-a"}]}, log_record("lab-a")], where=(FIELD, "lab-a")),
     [log_record("lab-a")]),
    ("a_value_that_is_not_a_string_gives_nothing",
     lambda p: [p(OWN, where=(FIELD, value)) for value in (None, 5, True, ["lab-a"], {"a": "lab-a"})], [[], [], [], [], []]),
    ("a_value_that_is_not_a_string_gives_nothing_even_when_a_field_is_null",
     lambda p: p([{"row": {"server": None}}], where=(FIELD, None)), []),
    ("a_value_that_is_not_a_list_comes_back_as_it_is", lambda p: [p(value, where=(FIELD, "lab-a")) for value in (None, {"row": 1}, "text", 5)],
     [None, {"row": 1}, "text", 5]),
    ("where_runs_before_keep", lambda p: p(OWN, keep=["log"], where=(FIELD, "lab-b")), [{"log": {"output": {"server": "lab-b"}}}]),
    ("where_runs_before_drop", lambda p: p(OWN, drop=["row.server"], where=(FIELD, "lab-c")),
     [{"row": {"collector": "wait_stats"}, "schedule": {"output": {"every": 10}}, "log": {"output": {"server": "lab-c"}}}]),
    ("a_field_of_one_part", lambda p: p([{"server": "lab-a"}, {"server": "lab-b"}], where=(["server"], "lab-b")), [{"server": "lab-b"}]),
    ("a_deeper_field", lambda p: p([{"a": {"b": {"c": "x"}}}, {"a": {"b": {"c": "y"}}}], where=(["a", "b", "c"], "y")), [{"a": {"b": {"c": "y"}}}]),
]


class WhereTests(unittest.TestCase):
    def test_each_rule_of_where(self):
        for name, call, expected in WHERE_CASES:
            with self.subTest(case=name):
                self.assertEqual(call(project), expected)

    def test_the_input_is_unchanged_and_the_result_is_a_new_list(self):
        records = [log_record("lab-a"), log_record("lab-b")]
        before = copy.deepcopy(records)
        out = project(records, where=(FIELD, "lab-a"))
        self.assertEqual(records, before)
        self.assertIsNot(out, records)
        out[0]["row"]["server"] = "changed"
        self.assertEqual(records, before)

    def test_without_where_every_record_stays(self):
        self.assertEqual(project(OWN, where=None), OWN)
        self.assertEqual(project([None, "x"], keep=["a"]), [None, "x"])


def project_without_the_filter(records, keep=None, drop=None, where=None):
    return project(records, keep, drop)


def project_with_keep_first(records, keep=None, drop=None, where=None):
    """keep and drop ran before where: the field is cut away before it is read."""
    if not isinstance(records, list):
        return records
    cut = project(records, keep, drop)
    return project(cut, where=where)


def project_that_gives_the_records_for_a_value_that_is_not_text(records, keep=None, drop=None, where=None):
    if where is not None and not isinstance(where[1], str):
        where = None
    return project(records, keep, drop, where)


def project_that_filters_a_list_that_is_not_one(records, keep=None, drop=None, where=None):
    if where is not None and not isinstance(records, list):
        return []
    return project(records, keep, drop, where)


class PlantTests(unittest.TestCase):
    """Each plant breaks one rule of where in a copy of the reference, and the case of that rule must fail."""

    def failing(self, planted_project):
        return [name for name, call, expected in WHERE_CASES if call(planted_project) != expected]

    def planted_field_equals(self, planted):
        """project() with field_equals replaced: the module's own function is put back afterwards."""
        import project_records
        real = project_records.field_equals
        project_records.field_equals = planted
        try:
            return self.failing(project_records.project)
        finally:
            project_records.field_equals = real

    def test_a_plant_for_each_rule_is_found(self):
        def walk(record, field_parts):
            for part in field_parts:
                if not isinstance(record, dict) or part not in record:
                    return None
                record = record[part]
            return record

        plants = {
            "casefold": (lambda r, f, v: isinstance(walk(r, f), str) and walk(r, f).casefold() == v.casefold(), "a_name_that_differs_only_by_case_is_another_name"),
            "strip": (lambda r, f, v: isinstance(walk(r, f), str) and walk(r, f).strip() == v.strip(), "no_trimming"),
            "text of anything": (lambda r, f, v: walk(r, f) is not None and str(walk(r, f)) == v, "a_field_that_is_not_a_string_is_left_out"),
            "a non-dict record stays": (lambda r, f, v: True if not isinstance(r, dict) else real_field_equals(r, f, v), "a_record_that_is_not_a_dict_is_left_out"),
            "a missing field stays": (lambda r, f, v: True if isinstance(r, dict) and walk(r, f) is None else real_field_equals(r, f, v), "a_missing_field_is_left_out"),
            "a list is walked like a dict": (lambda r, f, v: any(real_field_equals(item, f[1:], v) for item in r["row"]) if isinstance(r, dict) and isinstance(r.get("row"), list) else real_field_equals(r, f, v),
                                              "a_field_reached_through_something_that_is_not_a_dict_is_left_out"),
        }
        for name, (planted, case) in plants.items():
            with self.subTest(plant=name):
                self.assertIn(case, self.planted_field_equals(planted))

    def test_a_plant_for_the_order_and_the_value_rules_is_found(self):
        self.assertIn("exact", self.failing(project_without_the_filter))
        self.assertIn("where_runs_before_keep", self.failing(project_with_keep_first))
        self.assertIn("where_runs_before_drop", self.failing(project_with_keep_first))
        self.assertIn("a_value_that_is_not_a_string_gives_nothing", self.failing(project_that_gives_the_records_for_a_value_that_is_not_text))
        self.assertIn("a_value_that_is_not_a_list_comes_back_as_it_is", self.failing(project_that_filters_a_list_that_is_not_one))

    def test_the_real_function_has_no_failing_case(self):
        self.assertEqual(self.failing(project), [])


if __name__ == "__main__":
    unittest.main()
