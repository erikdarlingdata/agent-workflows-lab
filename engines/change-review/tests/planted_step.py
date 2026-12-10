"""A host step of the change review with one rule planted (test code, #147 part 9a).

    python engines/change-review/tests/planted_step.py <plant> < input.json

The plants of the rules that moved from the reference driver into the new host steps (the plan's needs-a-row rule, the ready step,
the gates step and the run report's words). Each is a defective copy of one rule: PLANTS maps its name to (the step it plants, the
object and attribute it replaces, the replacement). test_cr_plan.py, test_cr_ready.py, test_cr_gates.py and test_cr_write_run_report.py
plant them in the step itself, and flow_driver.py runs this file in place of the step's command for a plant of the flow, so the
same defect is caught by the step's own cases and by the flow. The run report writes under CR_RUN_REPORT_DIR (write_to.py).
"""
import sys
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import cr_common as cr  # noqa: E402
import cr_gates  # noqa: E402
import cr_plan  # noqa: E402
import cr_ready  # noqa: E402
import cr_write_run_report  # noqa: E402
import lite_to_gate  # noqa: E402

REAL_FAILED, REAL_SERVER_WORD, REAL_SET_WORD = cr_plan.failed, cr_plan.server_word, cr_write_run_report.set_word
REAL_FROM_PLAN, REAL_READY, REAL_PLAN_RUN = cr_write_run_report.from_plan, cr_ready.run, cr_plan.run


def too_recent_is_a_failure(answer):
    """CR2 planted: a server with only too_recent sets starts a run."""
    return REAL_FAILED(answer) or cr.output_of(answer).get("outcome") == "too_recent"


def not_watched_needs_no_row(word, failure):
    """CR2b planted: a server that is not watched starts no run unless its status failed."""
    return failure


def bad_input_is_clean(answer):
    """CR2c planted: a step that answered bad_input is a clean stop."""
    return REAL_FAILED(answer) and cr.output_of(answer).get("outcome") != "bad_input"


def no_output_is_clean(answer):
    """CR2c planted: a step that gave no output is a clean stop."""
    return REAL_FAILED(answer) and cr.output_of(answer) != {}


def failed_list_is_clean(listed):
    """CR2c planted: a server list that failed is read as an empty one."""
    return "no_server", False


def gate_ignored_by_candidates(record):
    """A server whose gate failed (change-candidates answers changes_not_watched) is read as one with no change."""
    word, failure, found = REAL_SERVER_WORD(record)
    return ("no_change", False, found) if word == "changes_not_watched" and found is None else (word, failure, found)


def reviewed_in_outcomes(doc, config):
    """The word reviewed of a server that has sets goes into the run's words, which ends every reviewed run failed."""
    out = REAL_PLAN_RUN(doc, config)
    if isinstance(out.get("servers"), list):
        out["outcomes"] = [s["outcome"] for s in out["servers"]]
    return out


def too_recent_worked(doc, config):
    """A too_recent set is worked as a ready one is: it gets a claim (begin_step) and the steps after it, and leaves too_recent."""
    out = REAL_PLAN_RUN(doc, config)
    if out.get("status") != "ok" or not out.get("continue"):
        return out
    worked = []
    for server, record in cr_plan.read_records(doc["servers"]):
        found = REAL_SERVER_WORD(record)[2]
        worked += [{"server": server, "set": item} for item in (found or {}).get("sets") or []]
    return {**out, "sets": worked, "too_recent": []}


def ready_for_every_state(doc, config):
    """Every set is read as ready, so a set that cannot be placed gets the sample reads of a ready one."""
    out = REAL_READY(doc, config)
    return {**out, "continue": True, "outcome": None} if out.get("status") == "ok" else out


def any_gate_continued(gates):
    """Step 8 planted: the samples are judged when one gate continued."""
    return any(g["continue"] for g in gates.values())


def report_without_outcomes(doc):
    """The run report answers no list of words, so the ledger step can read no end from it."""
    old, _ = REAL_FROM_PLAN(doc)
    return old, None


def ledger_failed_read_as_noted(record):
    """A note step whose finish_step the ledger refused (ledger_failed) is read as noted (the old finish_step_failure_ignored)."""
    word = REAL_SET_WORD(record)
    return "noted" if word == "ledger_failed" else word


def claim_stop_read_from_the_note(record):
    """The word of a set is read from the note step alone, so a set the claim stopped (held, already_reviewed, already_noted) is
    step_failed."""
    outcome = cr.output_of(record.get("write_note")).get("outcome")
    return outcome if isinstance(outcome, str) and outcome else "step_failed"


PLANTS = {
    "start_run_for_too_recent": ("plan", (cr_plan, "failed"), too_recent_is_a_failure),
    "start_run_skipped_when_not_watched": ("plan", (cr_plan, "needs_a_row"), not_watched_needs_no_row),
    "bad_input_is_clean": ("plan", (cr_plan, "failed"), bad_input_is_clean),
    "step_failed_is_clean": ("plan", (cr_plan, "failed"), no_output_is_clean),
    "failed_server_list_is_clean": ("plan", (cr_plan, "list_end"), failed_list_is_clean),
    "gate_ignored_by_candidates": ("plan", (cr_plan, "server_word"), gate_ignored_by_candidates),
    "reviewed_in_outcomes": ("plan", (cr_plan, "run"), reviewed_in_outcomes),
    "begin_step_for_too_recent": ("plan", (cr_plan, "run"), too_recent_worked),
    "ready_for_every_state": ("ready", (cr_ready, "run"), ready_for_every_state),
    "any_gate_continues": ("gates", (cr_gates, "both_continued"), any_gate_continued),
    "report_without_outcomes": ("report", (cr_write_run_report, "from_plan"), report_without_outcomes),
    "finish_step_failure_ignored": ("report", (cr_write_run_report, "set_word"), ledger_failed_read_as_noted),
    "claim_stop_read_from_the_note": ("report", (cr_write_run_report, "set_word"), claim_stop_read_from_the_note),
}
# The step name of each kind, for the driver.
STEP_OF = {"plan": "change-review-plan", "ready": "change-review-ready", "gates": "change-review-gates",
           "report": "change-review-write-run-report"}


@contextmanager
def patch(name):
    """The plant in place while the block runs, and the real rule back after it."""
    _, (owner, attribute), replacement = PLANTS[name]
    real = getattr(owner, attribute)
    setattr(owner, attribute, replacement)
    try:
        yield
    finally:
        setattr(owner, attribute, real)


def main(argv):
    if len(argv) != 2 or argv[1] not in PLANTS:
        sys.exit("usage: python engines/change-review/tests/planted_step.py <plant>, one of: " + ", ".join(sorted(PLANTS)))
    name, kind = argv[1], PLANTS[argv[1]][0]
    del sys.argv[1:]  # a step reads a file argument as its input (mc_common.main), so the input comes on stdin only
    with patch(name):
        if kind == "report":
            import write_to
            write_to.run_report()
        elif kind == "gates":
            sys.exit(cr.main(lambda doc, config: cr_gates.run(doc, config, token_reader=lite_to_gate.runner_token)))
        else:
            module = cr_plan if kind == "plan" else cr_ready
            sys.exit(cr.main(lambda doc, config: module.run(doc, config)))


if __name__ == "__main__":
    main(sys.argv)
