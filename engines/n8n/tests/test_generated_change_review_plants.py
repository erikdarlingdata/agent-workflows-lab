"""Planted defects of the generated n8n change review export, each of which a row of the change review fixture must catch (#147).

    python engines/n8n/tests/test_generated_change_review_plants.py

The rows are those of engines/change-review/tests/parity.json, run on an export by the harness of test_generated_change_review_parity.py
(imported, never copied: `row_problem` plays a row through the export offline and compares it whole with the reference driver's row).

FILE_PLANTS are defects of workflows/change-review.json, each a text change of the file made in memory. The export is generated from the
planted file with generate.generate, and the named rows must fail through it. They are the plants that engines/langgraph/tests/
test_change_review_file.py and engines/windmill/tests/test_change_review_rows.py run on the same file, with the same text and the same
case (the plants that both tests run once), and the three Windmill plants of the schedule path ("window with no trigger", "start_run
with no started_by", "start_run with no scheduled_for"). The case of those three is `schedule noted`: the row noted played from the
schedule trigger (the parity test's schedule_problem), where the others are rows of the fixture played from the webhook.

GENERATOR_PLANTS are defects inside generate.py itself, the faults of the copy of `report` that a file with `ledger.report_before_start`
true gets before start_run (GW37, PR 292): the copy dropped (a clean stop at plan ends quietly), and the copy kept after a failure stop
(a failure at plan sends the run report too). generate.py is read as text, changed in memory, run as a module of its own, and applied to
the file as it is. The named rows must fail through that export.

The export of the file as it is passes each row that a plant names (the control). That it passes every row of parity.json is the check of
test_generated_change_review_parity.py, which runs the same harness: it is not run twice here. A plant whose text no longer occurs
once in its source fails the test.
"""
import json
import sys
import types
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_generated_change_review_parity as parity  # noqa: E402

generate = parity.generate
SECOND_RUN = parity.SECOND_RUN
GENERATE_PY = HERE.parent / "generate.py"
SOURCE_TEXT = parity.SOURCE.read_bytes().decode("utf-8")

SCHEDULE = "schedule noted"  # the case of the schedule path: the row noted, started by the Schedule trigger

# name -> ([(text of workflows/change-review.json, its planted text), ...], the rows that must all fail through the export of the planted file)
FILE_PLANTS = {
    # The gate of a server's change log goes on (CR2b): change-candidates reads the failed gate and stops changes_not_watched.
    "file gate with the default stop": ([('{"id": "gate", "step": "collection-health-gate", "on_false": "go_on", ',
                                          '{"id": "gate", "step": "collection-health-gate", ')], ("changes-not-watched-gate",)),
    # A lite-to-gate with no gate_input ends the server, and no gate is called.
    "file to_gate with go_on": ([('{"id": "to_gate", "step": "morning-check-lite-to-gate", "in"',
                                  '{"id": "to_gate", "step": "morning-check-lite-to-gate", "on_false": "go_on", "in"')],
                                ("changes-not-watched-no-gate-input",)),
    # A server list that failed goes to the plan, which starts the run so that the ledger holds the failure (CR2c).
    "file listed with the default stop": ([('{"id": "listed", "step": "morning-check-list-servers", "on_false": "go_on", ',
                                            '{"id": "listed", "step": "morning-check-list-servers", ')], ("server-list-failed",)),
    # The server loop runs over the servers, not over the rows of each server by collector.
    "file the server loop over the rows": ([('"for_each": "listed.output.servers"', '"for_each": "listed.output.rows"')], ("noted",)),
    # The run key is the run window's ledger_run_key, <engine>:<execution_id> (GW3), never the bare execution id.
    "file the run key from the execution id": ([('"start_after": "plan", "run_key": "window.output.ledger_run_key"',
                                                 '"start_after": "plan", "run_key": "$execution_id"')], ("noted",)),
    # An hour with nothing to do keeps its run report and sends no ledger row (GW37).
    "file report_before_start false": ([('"report_before_start": true', '"report_before_start": false')], ("no-change",)),
    # start_run after the plan, not for every hour after the run window (CR2). start_after must stop by default, so the run
    # window loses its on_false end.
    "file start_after window": ([('"start_after": "plan"', '"start_after": "window"'),
                                 ('"step": "change-review-run-window", "on_false": "end", ', '"step": "change-review-run-window", ')],
                                ("no-change",)),
    # A claim that is already noted ends the set (CR4).
    "file claim with go_on": ([('{"id": "claim", "step": "change-review-claim", "in"',
                                '{"id": "claim", "step": "change-review-claim", "on_false": "go_on", "in"')], (SECOND_RUN,)),
    # A set that is not ready still gets its could-not-check note.
    "file ready with the default stop": ([('{"id": "ready", "step": "change-review-ready", "on_false": "go_on", ',
                                           '{"id": "ready", "step": "change-review-ready", ')], ("too-old",)),
    # A failed gate of step 8 still gets its could-not-check note (CR5 of the issue's rulings).
    "file gates with the default stop": ([('{"id": "gates", "step": "change-review-gates", "when": "reads", "on_false": "go_on", ',
                                           '{"id": "gates", "step": "change-review-gates", "when": "reads", ')], ("current-gate-fails",)),
    # The samples are judged only after both gates of step 8 went on.
    "file samples with no when": ([('{"id": "samples", "step": "change-samples", "when": "gates", ',
                                    '{"id": "samples", "step": "change-samples", ')], ("current-gate-fails",)),
    # The note keeps the agent's text after a verdict that went on.
    "file note with no investigation": ([('"verdict": "verdict.output", "investigation": "investigation.output", ',
                                          '"verdict": "verdict.output", ')], ("noted",)),
    # The note step ends the claim, so it needs the claim's attempts (CR3).
    "file write_note with no attempts": ([(', "attempts": "claim.output.attempts"', '')], ("noted",)),
    # The run report reads the set loop's records.
    "file run_report with no sets": ([(', "plan": "plan", "sets": "sets"', ', "plan": "plan"')], ("noted",)),
    # The agent steps run for a verdict that did not continue (CR5).
    "file investigation with no when": ([('{"id": "investigation", "step": "investigation-step", "when": "verdict", ',
                                          '{"id": "investigation", "step": "investigation-step", ')], ("restart-inside-the-span",)),
    # The note gets no agent after a continuing verdict.
    "file note with no agent": ([(', "investigation": "investigation.output", "number_check": "number_check.output"}', '}')], ("noted",)),
    # The note step cannot end the claim (CR3): it gets no ledger run key.
    "file write_note with no ledger": ([(', "ledger_run_key": "window.output.ledger_run_key", "attempts": "claim.output.attempts"}', '}')],
                                       ("noted",)),
    # CR5: the run window gets no trigger, so a scheduled run reads as a manual one.
    "file window with no trigger": ([('"trigger": "$run.trigger", ', '')], (SCHEDULE,)),
    # CR5: start_run gets no started_by (null, a manual run for the ledger).
    "file start_run with no started_by": ([(', "started_by": "window.output.started_by"', '')], (SCHEDULE,)),
    # CR5: start_run gets no scheduled_for.
    "file start_run with no scheduled_for": ([('"scheduled_for": "window.output.scheduled_for", ', '')], (SCHEDULE,)),
}

# name -> ([(text of generate.py, its planted text), ...], the rows that must all fail through the export that the planted generator makes)
GENERATOR_PLANTS = {
    # The copy of report is never built: a clean stop at plan ends the run quietly, with no run report (GW37).
    "generator copy dropped": ([("        if copy_of is None:\n", "        if True:\n")],
                               ("no-change", "no-server", "too-recent")),
    # The clean stop of a stop before start_run takes every status, so a failure at plan runs the copy and writes a run report.
    "generator copy kept after a failure stop": ([("""clean = self.if_node(f"{base}, clean stop?", "['ok', 'empty'].includes($json.stop.status)")""",
                                                   """clean = self.if_node(f"{base}, clean stop?", "['ok', 'empty', 'error', 'unavailable', 'precondition', 'not_collected'].includes($json.stop.status)")""")],
                                                  ("plan-dies",)),
}


def changed(text, changes, name):
    """The text with each of the plant's changes, each of which must match once."""
    for old, new in changes:
        if text.count(old) != 1:
            raise AssertionError(f"plant {name}: the text occurs {text.count(old)} times")
        text = text.replace(old, new)
    return text


def file_export(name):
    """The export that generate makes of the file with the plant's changes."""
    return generate.generate(json.loads(changed(SOURCE_TEXT, FILE_PLANTS[name][0], name)))


def generator_export(name):
    """The export that the planted generate.py makes of the file as it is. The planted generator is a module of its own, so the real
    one is not touched."""
    module = types.ModuleType("generate_planted")
    module.__file__ = str(GENERATE_PY)
    source = changed(GENERATE_PY.read_text(encoding="utf-8"), GENERATOR_PLANTS[name][0], name)
    exec(compile(source, str(GENERATE_PY), "exec"), module.__dict__)  # noqa: S102
    return module.generate(json.loads(SOURCE_TEXT))


def problem_of(case, export=None):
    """The problem of one case through the export, or None: the schedule case plays the row noted from the Schedule trigger."""
    if case == SCHEDULE:
        return parity.schedule_problem("noted", export)
    return parity.row_problem(case, export)


def passing(export, cases):
    """The cases that pass through the export, which must be none."""
    return [case for case in cases if problem_of(case, export) is None]


class Plants(unittest.TestCase):
    maxDiff = None

    def test_the_file_as_it_is_passes_every_row_that_a_plant_names(self):
        for name in sorted({case for _, cases in {**FILE_PLANTS, **GENERATOR_PLANTS}.values() for case in cases}):
            with self.subTest(case=name):
                self.assertIsNone(problem_of(name))

    def test_every_plant_changes_its_export(self):
        for name in FILE_PLANTS:
            with self.subTest(plant=name):
                self.assertNotEqual(file_export(name), parity.EXPORT)
        for name in GENERATOR_PLANTS:
            with self.subTest(plant=name):
                self.assertNotEqual(generator_export(name), parity.EXPORT)

    def test_every_row_a_plant_names_is_a_row_of_the_fixture(self):
        for name, (_, cases) in {**FILE_PLANTS, **GENERATOR_PLANTS}.items():
            for case in cases:
                with self.subTest(plant=name, case=case):
                    self.assertIn(case, [*parity.FIXTURE["cases"], SCHEDULE])

    def test_every_file_plant_fails_its_rows(self):
        for name, (_, cases) in FILE_PLANTS.items():
            with self.subTest(plant=name):
                self.assertEqual(passing(file_export(name), cases), [])

    def test_every_generator_plant_fails_its_rows(self):
        for name, (_, cases) in GENERATOR_PLANTS.items():
            with self.subTest(plant=name):
                self.assertEqual(passing(generator_export(name), cases), [])


if __name__ == "__main__":
    unittest.main()
