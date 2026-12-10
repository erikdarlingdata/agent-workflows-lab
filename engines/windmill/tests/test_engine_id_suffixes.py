"""#277 (GW38 part 2): components/workflow-spec/check_workflow.py refuses an id that is another id of the file plus a suffix that the
Windmill builder adds to that other id, and only when the builder gives that suffix to that kind of entry.

    python engines/windmill/tests/test_engine_id_suffixes.py

The names come from the builder, not from the checker's table: a file for each kind of entry that gets a suffix is built with
workflow_flow.py (so are the shipped files), and every module id that is the id of an entry plus a suffix must be refused by the
checker when a file holds it as the id of another entry, with a reason that names both ids and the windmill engine. The table must
also hold no row that no built flow uses. A case for each row of the table: the pair is refused in both orders, for one number and
for twelve (a numbered suffix matches any number), and ids beside it build: the same suffix on an entry that does not get it, the
suffix with a letter for its number, and the suffixed id with one more letter at either end. The plants take a row out of the table,
and change what a kind is, and the same checks must then fail.

The kind report-copy (GW37, #147 part 9b) is an entry of `report` in a file with report_before_start: the builder makes each of
its module ids again with `_at_` and the id of a clean stop before start_run. Its ids beside the pair also end in `_at_` and a
stop that runs no copy, or hold the suffix of a row that the entry does not get. The same file without report_before_start must
pass with the pair. The plants of report_copy_stops and report_copy_match must each be refused by one of those ids.
"""

import copy
import importlib.util
import json
import re
import unittest

from flow_support import ROOT, load

BUILDER = load(ROOT / "engines" / "windmill" / "workflow_flow.py", "workflow_flow_for_the_engine_id_suffix_test")
CHECKER_PATH = ROOT / "components" / "workflow-spec" / "check_workflow.py"
STEP = "collection-health-gate"
GATE = {"id": "g", "step": STEP, "on_false": "go_on"}
ARMS = {"key": "window.output.id", "prefix": "s:", "around": ["s"], "stale_after_seconds": 900, "take_over_stale": 1,
        "stops": {"already_done": "already_done", "in_progress": "in_progress"}}


def checker(without_suffix=None, kinds=None, copy_stops=None, copy_match=None):
    """A fresh module of check_workflow.py: with one row of WINDMILL_ID_SUFFIXES out (named as the table shows it), or with
    windmill_entry_kinds, report_copy_stops or report_copy_match replaced, as a plant."""
    spec = importlib.util.spec_from_file_location("check_workflow_of_the_windmill_engine_id_suffix_test", CHECKER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if without_suffix is not None:
        module.WINDMILL_ID_SUFFIXES = tuple(row for row in module.WINDMILL_ID_SUFFIXES if row[1] != without_suffix)
    if kinds is not None:
        module.windmill_entry_kinds = kinds
    if copy_stops is not None:
        module.report_copy_stops = copy_stops
    if copy_match is not None:
        module.report_copy_match = copy_match
    return module


def make_file(parts=(), report=None):
    return {"schema": 1, "workflow": "lab-flow", "trigger": {"poll_minutes": 5},
            "ledger": {"step": "morning-check-run-ledger", "start_after": "window", "run_key": "$run_key"},
            "parts": [{"id": "window", "step": "morning-check-run-window"}, *parts],
            "report": report or [{"id": "write", "step": "morning-check-write-report"}]}


def loop(**keys):
    return {"id": "a", "for_each": "window.output.rows", "as": "r", "do": [{"id": "b", "tool": "list_servers"}], **keys}


def effect(**keys):
    return {"id": "a", "effect": {**ARMS, **keys}}


def copy_file():
    """GW37: a file with report_before_start whose only stop that runs the copy of `report` is `window`. `early` (on_false end)
    and `maybe` (go_on) come before it, and `later` stops after start_after, so none of the three runs the copy."""
    doc = make_file(report=[{"id": "a", "step": STEP, "in": {"as_of": "$now"}}])
    doc["ledger"]["report_before_start"] = True
    doc["parts"] = [{"id": "early", "step": STEP, "on_false": "end"}, {"id": "maybe", "step": STEP, "on_false": "go_on"},
                    *doc["parts"], {"id": "later", "step": STEP}]
    return doc


EFFECT_REPORT = [{"id": "s", "step": STEP}]
# Each kind of WINDMILL_ID_SUFFIXES: a file whose entry `a` is of that kind, and the section that holds `a` (the extra entry of
# a case goes in that section, before everything else of it and after everything else of it).
CASES = {
    "clock": ("parts", make_file([{"id": "a", "step": STEP, "on_false": "go_on", "in": {"as_of": "$now"}}])),
    "step-when": ("parts", make_file([GATE, {"id": "a", "tool": "list_servers", "when": "g"}])),
    "when": ("parts", make_file([GATE, {"id": "a", "tool": "list_servers", "when": "g"}])),
    "loop": ("parts", make_file([loop()])),
    "loop-module": ("parts", make_file([loop(key="r.id")])),
    "loop-keyed-when": ("parts", make_file([GATE, loop(key="r.id", when="g")])),
    "continues": ("parts", make_file([{"id": "a", "step": STEP}])),
    "stop-record": ("parts", make_file([{"id": "a", "step": STEP}])),
    "effect": ("report", make_file(report=EFFECT_REPORT + [effect()])),
    "effect-when": ("report", make_file(report=EFFECT_REPORT + [{**effect(), "when": "window"}])),
    "effect-release": ("report", make_file(report=EFFECT_REPORT + [effect(release_on=["bad_input"])])),
    "report-copy": ("report", copy_file()),
}


def shipped():
    names = ("morning-check", "oncall", "change-review")
    return [json.loads((ROOT / "workflows" / f"{name}.json").read_text(encoding="utf-8")) for name in names]


def ids_of_file(node):
    found = set()
    if isinstance(node, dict):
        if isinstance(node.get("id"), str) and any(k in node for k in ("step", "tool", "for_each", "effect")):
            found.add(node["id"])
        for value in node.values():
            found |= ids_of_file(value)
    elif isinstance(node, list):
        for value in node:
            found |= ids_of_file(value)
    return found


def module_ids(node):
    found = set()
    if isinstance(node, dict):
        if isinstance(node.get("id"), str) and "summary" in node:
            found.add(node["id"])
        for value in node.values():
            found |= module_ids(value)
    elif isinstance(node, list):
        for value in node:
            found |= module_ids(value)
    return found


def with_extra(doc, section, entry, first):
    """A copy of the file with one more entry in the section, at its start (after window in parts) or at its end."""
    out = copy.deepcopy(doc)
    where = out[section]
    where.insert(1 if first and section == "parts" else (0 if first else len(where)), entry)
    return out


def tool(name):
    return {"id": name, "tool": "list_servers"}


def refused_for(check, doc, extra, bases):
    """Whether the checker gives one reason of rule engine-id for `extra` that names the windmill engine, `extra` and one of `bases`."""
    steps, tools = check.load_names()
    return any(r.startswith("engine-id: ") and f"id {extra}:" in r and "windmill" in r and any(f"id {b} " in r or f" {b} " in r for b in bases)
               for r in check.evaluate(doc, steps, tools))


BUILT = []


def built_pairs():
    """(the built file, its section of the extra entry, the module ids made from an id of the file plus a suffix, the ids of the file)
    for each file of CASES and the shipped files. The builder is the source: nothing here reads the checker's table."""
    if not BUILT:
        for section, doc in [(s, d) for s, d in CASES.values()] + [("report", d) for d in shipped()]:
            ids = ids_of_file(doc)
            made = {m for m in module_ids(BUILDER.build(doc)) if m not in ids and any(m.startswith(i + "_") for i in ids)}
            BUILT.append((doc, section, made, ids))
    return BUILT


def suffix_problems(check):
    """The module ids that the builder made from an id of a file plus a suffix, that `check` does not refuse as the id of another entry."""
    bad = []
    for doc, section, made, ids in built_pairs():
        for mid in sorted(made):
            if check.engine_id_reason(mid):
                continue  # a fixed name of the builder that starts like an id of the file (report_runs, after report): test_engine_ids.py
            bases = [i for i in ids if mid.startswith(i + "_")]
            if not refused_for(check, with_extra(doc, section, tool(mid), False), mid, bases):
                bad.append(mid)
    return bad


def example(shown, number):
    return shown.replace("<N>", str(number)).replace("<stop>", "window")


def quiet_files(doc, section, kind, name, beside):
    """The files of a case whose ids beside the pair must pass the checker and build."""
    quiet = copy.deepcopy(doc)
    if kind != "report-copy":
        quiet[section] += beside
        return [quiet]
    # An entry of parts gets no copy, so the ids beside go there. The copy runs at window alone: `_at_` and a stop that runs no
    # copy (early ends, maybe goes on, later comes after start_after), or an id of no entry, is no suffix of a. So is the suffix
    # of a row that a does not get (a has no when). And a file without report_before_start makes no copy at all.
    near = [tool("a" + "_at_" + end) for end in ("early", "maybe", "later", "noon")] + [tool("a_call_at_window")]
    quiet["parts"] += beside + near
    plain = copy.deepcopy(doc)
    del plain["ledger"]["report_before_start"]
    plain["report"].append(tool(name))
    return [quiet, plain]


def pair_problems(check, rows=None):
    """The cases of each row of the table: the pair refused in both orders for one number and for twelve, and the ids beside it built."""
    bad = []
    steps, tools = check.load_names()
    for pattern, shown, kind, _ in rows or check.WINDMILL_ID_SUFFIXES:
        section, doc = CASES[kind]
        for number in (1, 12) if "<N>" in shown else (1,):
            name = "a" + example(shown, number)
            for first in (True, False):
                if not refused_for(check, with_extra(doc, section, tool(name), first), name, ["a"]):
                    bad.append(f"{name} {'before' if first else 'after'} a is not refused")
            # a plain tool entry gets no suffix, so its suffixed id is no pair; a letter for the number, and a letter at either end
            # of the suffixed id, are no suffix of a
            beside = [tool("p"), tool("p" + example(shown, number)), tool(name + "x"), tool("x" + name), tool("a" + shown.replace("<N>", "x"))]
            if "<N>" not in shown:
                beside = beside[:4]
            for quiet in quiet_files(doc, section, kind, name, beside):
                reasons = check.evaluate(quiet, steps, tools)
                if reasons:
                    bad.append(f"ids beside {name} are refused: {reasons}")
                elif not BUILDER_BUILDS(quiet):
                    bad.append(f"ids beside {name} do not build")
    return bad


def BUILDER_BUILDS(doc):
    try:
        BUILDER.build(doc)
    except ValueError:
        return False
    return True


REAL = checker()
COPY_ROW = [row for row in REAL.WINDMILL_ID_SUFFIXES if row[2] == "report-copy"]


def stop_ids(doc, keep):
    """The ids of the steps of parts for which keep(index, entry, index of start_after) is true."""
    parts = doc.get("parts", [])
    last = next((n for n, e in enumerate(parts) if e.get("id") == doc.get("ledger", {}).get("start_after")), len(parts))
    return {e["id"] for n, e in enumerate(parts) if "step" in e and keep(n, e, last)}


# Plants of report_copy_stops, each with the id beside the pair that it must refuse: an `end` stop runs the copy, a stop after
# start_after runs it, and a file without report_before_start makes it.
COPY_STOP_PLANTS = {
    "a_at_early": lambda doc: REAL.report_copy_stops(doc) | stop_ids(doc, lambda n, e, last: n <= last and e.get("on_false") == "end")
                              if REAL.report_copy_stops(doc) else set(),
    "a_at_later": lambda doc: REAL.report_copy_stops(doc) | stop_ids(doc, lambda n, e, last: n > last and e.get("on_false", "stop") == "stop")
                              if REAL.report_copy_stops(doc) else set(),
    "a_at_window": lambda doc: REAL.report_copy_stops({**doc, "ledger": {**doc.get("ledger", {}), "report_before_start": True}}),
}
# Plants of report_copy_match: any end is a stop, and the middle may be the suffix of any row.
COPY_MATCH_PLANTS = {
    "a_at_noon": lambda name, base_id, kinds, stops: REAL.report_copy_match(name, base_id, kinds, set(stops) | {name.rsplit("_at_", 1)[-1]}),
    "a_call_at_window": lambda name, base_id, kinds, stops: REAL.report_copy_match(name, base_id, {r[2] for r in REAL.WINDMILL_ID_SUFFIXES}, stops),
}


class WindmillSuffixIdTests(unittest.TestCase):
    def test_the_builder_makes_ids_from_an_id_and_a_suffix(self):
        # The control for the checks below: a discovery that found nothing would pass them all.
        made = set().union(*(m for _, _, m, _ in built_pairs()))
        for known in ("a_skipped", "a_now", "a_loop", "a_keyed", "a_record1", "a_continues", "a_stopped1", "a_key", "a_finish_failed1_if",
                      "a_at_window", "a_now_at_window", "a_continues_at_window", "run_report_at_plan"):
            self.assertIn(known, made)

    def test_the_table_holds_every_suffix_the_builder_made(self):
        self.assertEqual(suffix_problems(checker()), [])

    def test_every_row_of_the_table_is_made_by_the_builder(self):
        check = checker()
        made = [(m, ids) for _, _, ms, ids in built_pairs() for m in ms]
        for pattern, shown, kind, _ in check.WINDMILL_ID_SUFFIXES:
            self.assertTrue(any(pattern.fullmatch(m, len(i)) for m, ids in made for i in ids if m.startswith(i)), shown)

    def test_each_kind_of_entry_has_a_file(self):
        self.assertEqual({row[2] for row in checker().WINDMILL_ID_SUFFIXES} - set(CASES), set())

    def test_the_pair_of_each_row_is_refused_in_both_orders_and_the_ids_beside_it_build(self):
        self.assertEqual(pair_problems(checker()), [])

    def test_the_shipped_files_pass(self):
        check = checker()
        steps, tools = check.load_names()
        for doc in shipped():
            self.assertEqual(check.evaluate(doc, steps, tools), [])

    def test_submit_and_submit_effect_of_the_shipped_file_stay_a_pair_that_builds(self):
        doc = next(d for d in shipped() if d["workflow"] == "oncall")
        self.assertTrue({"submit", "submit_effect"} <= ids_of_file(doc))
        BUILDER.build(doc)

    def test_a_row_out_of_the_table_is_found_by_the_builder_ids(self):
        for pattern, shown, kind, _ in checker().WINDMILL_ID_SUFFIXES:
            with self.subTest(row=shown):
                self.assertTrue(suffix_problems(checker(without_suffix=shown)))

    def test_a_row_out_of_the_table_is_found_by_the_pairs(self):
        rows = checker().WINDMILL_ID_SUFFIXES
        for pattern, shown, kind, _ in rows:
            with self.subTest(row=shown):
                self.assertTrue(any(example(shown, 1) in p for p in pair_problems(checker(without_suffix=shown), rows)))

    def test_a_kind_that_no_entry_has_is_found(self):
        self.assertTrue(suffix_problems(checker(kinds=lambda entry, in_loop, in_around, by_id: set())))
        self.assertTrue(pair_problems(checker(kinds=lambda entry, in_loop, in_around, by_id: set())))

    def test_a_kind_that_every_entry_has_is_found(self):
        every = {row[2] for row in checker().WINDMILL_ID_SUFFIXES}
        self.assertTrue(pair_problems(checker(kinds=lambda entry, in_loop, in_around, by_id: every)))

    def test_a_copy_with_no_stop_is_found(self):
        self.assertTrue(suffix_problems(checker(copy_stops=lambda doc: set())))
        self.assertTrue(pair_problems(checker(copy_stops=lambda doc: set()), COPY_ROW))

    def test_a_stop_that_runs_no_copy_is_found_by_its_id_beside_the_pair(self):
        for refused, plant in COPY_STOP_PLANTS.items():
            with self.subTest(plant=refused):
                problems = pair_problems(checker(copy_stops=plant), COPY_ROW)
                self.assertTrue(any(f"id {refused}:" in p for p in problems), problems)

    def test_a_copy_match_with_any_end_or_any_middle_is_found_by_its_id_beside_the_pair(self):
        for refused, plant in COPY_MATCH_PLANTS.items():
            with self.subTest(plant=refused):
                problems = pair_problems(checker(copy_match=plant), COPY_ROW)
                self.assertTrue(any(f"id {refused}:" in p for p in problems), problems)


if __name__ == "__main__":
    unittest.main()
