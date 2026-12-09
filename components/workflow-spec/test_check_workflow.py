"""Tests for check_workflow.py. Run: python components/workflow-spec/test_check_workflow.py

Three kinds of test:

1. Every file in tests/valid/ is accepted, and every file in tests/refused/ is
   refused with exactly the reasons that FIXTURES lists for it. Each rule has one
   valid file and one refused file at least, and the refused file holds nothing
   but the problems of its rule.
2. Planted defects, one at a time. Each one is a rule that went wrong (a reason
   that is never given, or a file that is wrongly refused), written as a
   replacement for one function of the checker. PLANTS names the case that must
   catch it. The test fails if the case passes with the plant in place, because a
   case that passes a broken rule proves nothing.
3. The command line: the exit code, the status word and a file that cannot be read.
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import check_workflow as cw  # noqa: E402

TESTS = os.path.join(HERE, "tests")
CHECKER = os.path.join(HERE, "check_workflow.py")

RULES = (
    "file-shape", "trigger", "entry-kind", "unique-id", "step-name", "tool-name", "on-false-word", "tries-only-on-step",
    "for-each-shape", "nested-for-each", "path-in", "path-when", "path-for-each", "path-key", "path-collect",
    "path-run-key", "path-effect", "dollar-values", "section-order", "ledger-start-after", "approval-after",
)

# A refused file: its rule, and one text for each reason it must give. Each text is found in exactly one reason,
# and the file gives no other reason.
FIXTURES = {
    "file-shape": ("file-shape", [
        "file-shape: colour: is not a key of schema 1", "file-shape: report: is required and missing", "file-shape: schema: must be 1"]),
    "trigger": ("trigger", [
        "trigger: trigger: needs exactly one of schedule and poll_minutes, has 2", "trigger: trigger.manual: must be true or false"]),
    "entry-kind": ("entry-kind", [
        "entry-kind: parts[1] (1x): id must be letters", "entry-kind: parts[1] (1x): needs exactly one of step, tool and for_each, has 2",
        "entry-kind: parts[1] (1x): colour is not a key of an entry"]),
    "unique-id": ("unique-id", ["unique-id: report[0] (gate): id gate is already used by"]),
    "step-name": ("step-name", [
        "step-name: parts[0] (window): step 'no-such-step'", "step-name: ledger.step: step 'no-such-ledger'",
        "step-name: approval.decide: step 'no-such-decide'"]),
    "tool-name": ("tool-name", ["tool-name: parts[1] (list): tool 'get_nothing_at_all'"]),
    "on-false-word": ("on-false-word", ["on-false-word: parts[0] (window): on_false must be stop or go_on, got 'maybe'"]),
    "tries-only-on-step": ("tries-only-on-step", [
        "tries-only-on-step: parts[1] (list): tries is only for a step entry",
        "tries-only-on-step: report[0] (write): tries must be a whole number of 1 or more, got 0"]),
    "for-each-shape": ("for-each-shape", [
        "for-each-shape: parts[1] (loopa): as must name the item", "for-each-shape: parts[2] (loopb): as window is also an id",
        "for-each-shape: parts[2] (loopb): do must be a list", "for-each-shape: parts[3] (plain): collect is only for a for_each entry"]),
    "nested-for-each": ("nested-for-each", ["nested-for-each: parts[1] (outer).do[0] (inner): a for_each inside a for_each"]),
    "path-in": ("path-in", [
        "path-in: parts[0] (window) in.window_end: nothing.output.end reads nothing, which is not an id",
        "path-in: parts[0] (window) in.flag: a constant is", "path-in: parts[0] (window) in.bad: 'a b' is not a path",
        "path-in: parts[0] (window) in.number: a path is text, got 5"]),
    "path-in--forward": ("path-in", ["path-in: parts[0] (window) in: gate.output reads gate, which does not run earlier"]),
    "path-in--inside-loop": ("path-in", [
        "path-in: parts[2] (build) in.gate: gate.output reads gate, which does not run earlier",
        "path-in: parts[2] (build) in.server: srv.server reads srv, which does not run earlier"]),
    "path-when": ("path-when", [
        "path-when: parts[2] (first): when list is a tool", "path-when: parts[3] (second): when third does not run earlier",
        "path-when: parts[4] (third): when nothing is not an id of this file"]),
    "path-for-each": ("path-for-each", [
        "path-for-each: parts[1] (early) for_each: late.output.items reads late, which does not run earlier",
        "path-for-each: parts[3] (unknown) for_each: nothing.output.items reads nothing, which is not an id"]),
    "path-key": ("path-key", ["path-key: parts[1] (each) key: gate.output.name reads gate, which does not run earlier"]),
    "path-collect": ("path-collect", ["path-collect: parts[1] (each): collect 'window' is not an id in this loop's do list"]),
    "path-run-key": ("path-run-key", ["path-run-key: ledger.run_key: gate.output.ledger_run_key reads gate, which does not run earlier"]),
    "path-effect": ("path-effect", [
        "path-effect: parts[4] (gap): effect.around ['a', 'c'] must be one run",
        "path-effect: parts[5] (late_key) effect.key: b.output.key reads b, which does not run earlier",
        "path-effect: parts[6] (ahead): effect.around ['later'] must name entries of this list that run earlier"]),
    "dollar-values": ("dollar-values", [
        "dollar-values: parts[0] (window) in.home: $HOME is not a value of the file", "dollar-values: parts[0] (window) in.key: $run.nokey needs",
        "dollar-values: parts[0] (window) in.fields: $now has no fields", "dollar-values: parts[0] (window) in.bare: $run needs"]),
    "section-order": ("section-order", [
        "section-order: ledger.run_key: write.output.run_key reads write", "section-order: parts[1] (approvals) in: write.output reads write",
        "section-order: report[0] (write) in: fixes.output reads fixes"]),
    "ledger-start-after": ("ledger-start-after", ["ledger-start-after: ledger.start_after: write is not an entry of parts"]),
    "ledger-start-after--tool": ("ledger-start-after", ["ledger-start-after: ledger.start_after: requests is a tool"]),
    "approval-after": ("approval-after", ["approval-after: approval.after: list is a tool"]),
}


def load(kind, name):
    with open(os.path.join(TESTS, kind, name + ".json"), encoding="utf-8") as handle:
        return json.load(handle)


def names_in(kind):
    return sorted(name[:-5] for name in os.listdir(os.path.join(TESTS, kind)) if name.endswith(".json"))


STEPS, TOOLS = cw.load_names()


def check(doc):
    # The names are read on each call, so a plant on the names files shows.
    steps, tools = cw.load_names()
    return cw.evaluate(doc, steps, tools)


def case_problems(case):
    """Why one case fails: a valid file that is refused, or a refused file whose reasons are not the listed ones. Empty when it holds."""
    kind, name = case.split("/")
    reasons = check(load(kind, name))
    if kind == "valid":
        return list(reasons)
    rule, texts = FIXTURES[name]
    problems = []
    for text in texts:
        found = [r for r in reasons if text in r]
        if len(found) != 1:
            problems.append(f"{len(found)} reasons hold {text!r}")
    if len(reasons) != len(texts):
        problems.append(f"{len(reasons)} reasons, expected {len(texts)}: {reasons}")
    for r in reasons:
        if not r.startswith(rule + ": "):
            problems.append(f"a reason of another rule than {rule}: {r}")
    return problems


def all_cases():
    return [f"valid/{name}" for name in names_in("valid")] + [f"refused/{name}" for name in names_in("refused")]


def all_problems():
    found = []
    for case in all_cases():
        found += [f"{case}: {p}" for p in case_problems(case)]
    return found


# ---------------------------------------------------------------- the plants


def dropping(target, text):
    """The rule with one reason removed: it no longer finds that problem."""
    real = getattr(cw, target)

    def planted(*args, **kwargs):
        return [r for r in real(*args, **kwargs) if text not in r]

    return planted


def every_sibling_readable(entries, index):
    return {e["id"]: cw.kind_of(e) for e in entries if isinstance(e, dict) and isinstance(e.get("id"), str)}


REAL_EXPORTS_OF = cw.exports_of


def loop_ids_exported(entry):
    names = REAL_EXPORTS_OF(entry)
    for inner in cw.entries_of(entry.get("do")):
        names += REAL_EXPORTS_OF(inner)
    return names


NO_PROBLEMS = lambda *args, **kwargs: []  # noqa: E731

# (rule, what went wrong, target in check_workflow, replacement, the case that must catch it)
PLANTS = [
    ("file-shape", "a key of another schema is accepted", "check_file_shape", dropping("check_file_shape", "is not a key of schema 1"), "refused/file-shape"),
    ("file-shape", "a schema other than 1 is accepted", "check_file_shape", dropping("check_file_shape", "must be 1"), "refused/file-shape"),
    ("file-shape", "a missing required key is accepted", "check_file_shape", dropping("check_file_shape", "is required and missing"), "refused/file-shape"),
    ("trigger", "both a schedule and poll_minutes are accepted", "check_trigger", dropping("check_trigger", "needs exactly one"), "refused/trigger"),
    ("trigger", "manual as text is accepted", "check_trigger", dropping("check_trigger", "must be true or false"), "refused/trigger"),
    ("entry-kind", "a step and a tool in one entry are accepted", "check_entry_kind", dropping("check_entry_kind", "needs exactly one"), "refused/entry-kind"),
    ("entry-kind", "an id that starts with a digit is accepted", "check_entry_kind", dropping("check_entry_kind", "id must be"), "refused/entry-kind"),
    ("entry-kind", "an unknown key of an entry is accepted", "check_entry_kind", dropping("check_entry_kind", "is not a key of an entry"), "refused/entry-kind"),
    ("unique-id", "a second entry with the same id is accepted", "check_unique_ids", NO_PROBLEMS, "refused/unique-id"),
    ("step-name", "a step that is not in steps.json is accepted", "check_step_name", NO_PROBLEMS, "refused/step-name"),
    ("step-name", "the step of the ledger is not looked up", "check_names", dropping("check_names", "ledger.step"), "refused/step-name"),
    ("step-name", "the decide step of the approval is not looked up", "check_names", dropping("check_names", "approval.decide"), "refused/step-name"),
    ("tool-name", "a tool that is not in the tools files is accepted", "check_tool_name", NO_PROBLEMS, "refused/tool-name"),
    ("tool-name", "tools-investigation.json is not read", "TOOLS_FILES", cw.TOOLS_FILES[:1], "valid/tool-name"),
    ("on-false-word", "any word is accepted for on_false", "check_on_false", NO_PROBLEMS, "refused/on-false-word"),
    ("on-false-word", "go_on is refused", "ON_FALSE_WORDS", ("stop",), "valid/on-false-word"),
    ("tries-only-on-step", "tries on a tool is accepted", "check_tries", dropping("check_tries", "only for a step"), "refused/tries-only-on-step"),
    ("tries-only-on-step", "tries of 0 is accepted", "check_tries", dropping("check_tries", "whole number"), "refused/tries-only-on-step"),
    ("for-each-shape", "a loop with no `as` is accepted", "check_for_each_shape", dropping("check_for_each_shape", "must name the item"), "refused/for-each-shape"),
    ("for-each-shape", "an `as` that is also an id is accepted", "check_for_each_shape", dropping("check_for_each_shape", "is also an id"), "refused/for-each-shape"),
    ("for-each-shape", "collect on a step entry is accepted", "check_for_each_shape", dropping("check_for_each_shape", "only for a for_each"), "refused/for-each-shape"),
    ("nested-for-each", "a loop inside a loop is accepted", "check_nested_for_each", NO_PROBLEMS, "refused/nested-for-each"),
    ("path-in", "the paths of in are not checked", "check_in", NO_PROBLEMS, "refused/path-in"),
    ("path-in", "a constant with other keys is accepted", "check_in", dropping("check_in", "a constant is"), "refused/path-in"),
    ("path-in", "an entry reads one that runs after it", "readable_in_list", every_sibling_readable, "refused/path-in--forward"),
    ("path-in", "an entry reads the ids inside a loop", "exports_of", loop_ids_exported, "refused/path-in--inside-loop"),
    ("path-when", "when is not checked", "check_when", NO_PROBLEMS, "refused/path-when"),
    ("path-when", "when may name a tool", "check_when", dropping("check_when", "only a step has a continue"), "refused/path-when"),
    ("path-for-each", "the path of for_each is not checked", "check_for_each_path", NO_PROBLEMS, "refused/path-for-each"),
    ("path-key", "key is not checked", "check_key", NO_PROBLEMS, "refused/path-key"),
    ("path-collect", "collect may name an id outside the loop", "check_collect", NO_PROBLEMS, "refused/path-collect"),
    ("path-run-key", "run_key is not checked", "check_run_key", NO_PROBLEMS, "refused/path-run-key"),
    ("path-effect", "effect is not checked", "check_effect", NO_PROBLEMS, "refused/path-effect"),
    ("path-effect", "around may skip an entry between", "check_effect", dropping("check_effect", "one run of entries"), "refused/path-effect"),
    ("dollar-values", "any $ value is accepted", "dollar_value_problem", lambda path, keys: None, "refused/dollar-values"),
    ("dollar-values", "$now is refused", "DOLLAR_VALUES", tuple(v for v in cw.DOLLAR_VALUES if v != "$now"), "valid/dollar-values"),
    ("section-order", "a section reads the sections after it", "sections_before", lambda section: cw.SECTIONS, "refused/section-order"),
    ("ledger-start-after", "start_after may be an id of report", "check_start_after", NO_PROBLEMS, "refused/ledger-start-after"),
    ("ledger-start-after", "start_after may be a tool", "check_start_after", dropping("check_start_after", "waits for the continue"), "refused/ledger-start-after--tool"),
    ("approval-after", "approval.after may be a tool", "check_approval_after", NO_PROBLEMS, "refused/approval-after"),
]


class FixtureTests(unittest.TestCase):
    def test_every_refused_file_is_listed_with_its_reasons(self):
        # A file that FIXTURES does not list would be refused by no test, and a listed name with no file would run nothing.
        self.assertEqual(sorted(FIXTURES), names_in("refused"))

    def test_every_valid_file_is_accepted(self):
        for name in names_in("valid"):
            with self.subTest(file=name):
                self.assertEqual(case_problems(f"valid/{name}"), [])

    def test_every_refused_file_gives_its_reasons_and_no_other(self):
        for name in names_in("refused"):
            with self.subTest(file=name):
                self.assertEqual(case_problems(f"refused/{name}"), [])

    def test_each_rule_has_a_valid_file_and_a_refused_file(self):
        valid = set(names_in("valid"))
        refused = {rule for rule, _ in FIXTURES.values()}
        for rule in RULES:
            with self.subTest(rule=rule):
                self.assertIn(rule, valid)
                self.assertIn(rule, refused)
        self.assertEqual(refused, set(RULES))

class PlantedDefectTests(unittest.TestCase):
    def test_the_cases_find_nothing_without_a_defect(self):
        # The control for the next test: cases that always find a problem would catch every plant.
        self.assertEqual(all_problems(), [])

    def test_each_planted_defect_fails_the_case_that_names_it(self):
        for rule, description, target, replacement, case in PLANTS:
            with self.subTest(rule=rule, defect=description):
                self.assertTrue(hasattr(cw, target), target)
                self.assertEqual(case_problems(case), [], f"{case} fails before the plant")
                with mock.patch.object(cw, target, replacement):
                    found = case_problems(case)
                self.assertTrue(found, f"the planted defect '{description}' passed {case}")

    def test_each_rule_has_a_plant(self):
        self.assertEqual({rule for rule, *_ in PLANTS}, set(RULES))


class CommandLineTests(unittest.TestCase):
    def run_checker(self, *args):
        result = subprocess.run([sys.executable, "-I", "-B", CHECKER, *args], capture_output=True)
        return result.returncode, json.loads(result.stdout.decode("utf-8"))

    def write(self, folder, name, data):
        path = os.path.join(folder, name)
        with open(path, "wb") as handle:
            handle.write(data)
        return path

    def test_a_valid_file_exits_0(self):
        code, output = self.run_checker(os.path.join(TESTS, "valid", "morning-check-shape.json"))
        self.assertEqual((code, output), (0, {"status": "ok", "continue": True, "reasons": []}))

    def test_a_refused_file_exits_1_with_status_ok_and_a_reason_for_each_problem(self):
        code, output = self.run_checker(os.path.join(TESTS, "refused", "dollar-values.json"))
        self.assertEqual(code, 1)
        self.assertEqual((output["status"], output["continue"], len(output["reasons"])), ("ok", False, 4))

    def test_a_missing_file_is_a_precondition(self):
        code, output = self.run_checker(os.path.join(TESTS, "valid", "no-such-file.json"))
        self.assertEqual((code, output["status"], output["continue"]), (1, "precondition", False))

    def test_text_that_is_not_json_is_a_precondition(self):
        with tempfile.TemporaryDirectory() as folder:
            code, output = self.run_checker(self.write(folder, "x.json", b"{not json"))
        self.assertEqual((code, output["status"]), (1, "precondition"))
        self.assertIn("not JSON", output["reasons"][0])

    def test_a_json_file_that_is_not_an_object_is_refused_as_a_file(self):
        with tempfile.TemporaryDirectory() as folder:
            code, output = self.run_checker(self.write(folder, "x.json", b"[1, 2]"))
        self.assertEqual((code, output["status"], output["continue"]), (1, "ok", False))
        self.assertTrue(output["reasons"][0].startswith("file-shape: file: "))

    def test_no_argument_and_two_arguments_are_a_precondition(self):
        for args in ((), ("a.json", "b.json")):
            with self.subTest(args=args):
                code, output = self.run_checker(*args)
                self.assertEqual((code, output["status"]), (1, "precondition"))

    def test_a_utf16_file_and_a_file_with_a_byte_order_mark_are_read(self):
        with open(os.path.join(TESTS, "valid", "trigger.json"), encoding="utf-8") as handle:
            text = handle.read()
        with tempfile.TemporaryDirectory() as folder:
            for name, data in (("utf16.json", text.encode("utf-16")), ("bom.json", b"\xef\xbb\xbf" + text.encode("utf-8"))):
                with self.subTest(file=name):
                    code, output = self.run_checker(self.write(folder, name, data))
                    self.assertEqual((code, output["continue"]), (0, True))

    def test_a_names_file_that_cannot_be_read_is_a_precondition_and_a_crash_is_an_error(self):
        path = os.path.join(TESTS, "valid", "trigger.json")
        out = io.StringIO()
        with mock.patch.object(cw, "STEPS_FILE", os.path.join(TESTS, "no-such-steps.json")):
            code = cw.main(["check_workflow.py", path], out)
        self.assertEqual((code, json.loads(out.getvalue())["status"]), (1, "precondition"))
        out = io.StringIO()
        with mock.patch.object(cw, "evaluate", side_effect=RuntimeError("boom")):
            code = cw.main(["check_workflow.py", path], out, names=(STEPS, TOOLS))
        answer = json.loads(out.getvalue())
        self.assertEqual((code, answer["status"], answer["continue"]), (1, "error", False))


if __name__ == "__main__":
    unittest.main()
