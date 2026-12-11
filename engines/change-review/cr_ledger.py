"""The ledger decisions of the change review flow (#147 sections 2 and 6, #191), as pure functions: what each answer of the run ledger
means for the run, and what the flow sends next. The flow makes the calls (components/run-ledger, engines/morning-check/ledger_step.py);
this file holds no call, so an engine and the test of the flow read one table.

The calls, in order (workflow `change-review`, the run key of cr_run_window `ledger_run_key`):

    start_run    once per run, after change-candidates (CR2), at the first server with a set that is not too_recent or that stops
                 changes_not_watched (CR2b on #147), or that stops with a failure status on any other path before the first set (CR2c:
                 a status that is not ok or empty, a read-changes or change-candidates step with no output, and a server list that
                 failed: C66.1 of #123). A refused start_run after a failed server list ends ledger_failed with no finish_run. A clean stop with nothing to do sends none. started, restarted and resumed go on. already_succeeded ends the flow with the
                 outcome already_succeeded and NO finish_run, because that run already ended as succeeded.
    begin_step   once per set that is not too_recent, before the sample reads (step 6), effect key `change-review:<change_key>`
                 (effect_key), stale after `effect_stale_after_seconds` (1800) with take_over_stale 1. It is safe to take over, because
                 the note files are named by the key, a pair that is there is never replaced, and a lone file is removed before the pair is written again (cr_write_note). go goes on. already_done ends the set as
                 already_reviewed, in_progress as held (the run ends failed, CR6a: the ledger refuses incomplete while this run holds the
                 claim). Any other answer, stale included, is ledger_failed.
    finish_step  once per begun set, after cr_write_note answered (finish_step_word): finished after a note that is there (noted,
                 already_noted), failed only for an answer that is known to have left no complete note (write_failed, bad_input), and
                 NOTHING for a step that gave no output (it died or timed out, and the files may be half done): the key stays begun,
                 and the reaper frees it after the stale time (components/run-ledger/README.md).
    finish_run   once, after cr_write_run_report. The word is picked by ledger_step.pick_run_status from the outcomes of the run
                 (run_end). A finish_step that the ledger refused or did not answer ends the flow ledger_failed and the flow sends
                 finish_run `failed` (#193): the step key stays started for the reaper, and error 50022 refuses only succeeded and
                 incomplete while a step is begun, so `failed` is accepted (run-ledger README). The answer of finish_run is read too
                 (after_finish_run): one that is not ok ends the flow ledger_failed with no run status recorded.

Every answer of the ledger is read (read_answer): one that is not an object with status ok is a failure, never a pass.
"""
import cr_common as cr  # noqa: F401  (it puts engines/morning-check on the path)
import ledger_step

WORKFLOW = "change-review"
STEP_NAME = "change-review-note"
LEDGER_FAILED = ("error", False, "ledger_failed")


def effect_key(change_key):
    """`change-review:<change_key>`, 64 hex digits after it, so the key is 78 characters (the limit is 400)."""
    if not isinstance(change_key, str) or not cr.CHANGE_KEY.fullmatch(change_key):
        raise ValueError("change_key must be 64 lower-case hex digits")
    return f"{WORKFLOW}:{change_key}"


def begin_step_body(run_key, change_key, config):
    return {"call": "begin_step", "workflow_name": WORKFLOW, "run_key": run_key, "step_name": STEP_NAME,
            "effect_key": effect_key(change_key), "stale_after_seconds": config["effect_stale_after_seconds"], "take_over_stale": 1}


def read_answer(answer):
    """The answer of a ledger call as an object with status ok, or None. A failed call, a refusal, a timeout and an answer that is not
    an object are all None: the caller ends the flow ledger_failed."""
    return answer if isinstance(answer, dict) and answer.get("status") == "ok" else None


def start_decision(answer):
    """(status, continue, outcome) for the answer of start_run."""
    answer = read_answer(answer)
    decision = answer.get("decision") if answer else None
    if decision in ("started", "restarted", "resumed"):
        return "ok", True, None
    if decision == "already_succeeded":
        return "ok", False, "already_succeeded"
    return LEDGER_FAILED


def begin_decision(answer):
    """(status, continue, outcome) for the answer of begin_step of one set."""
    answer = read_answer(answer)
    decision = answer.get("decision") if answer else None
    if decision == "go":
        return "ok", True, None
    if decision == "already_done":
        return "ok", False, "already_reviewed"
    if decision == "in_progress":
        return "ok", False, "held"
    return LEDGER_FAILED


def finish_step_word(note_answer):
    """`finished`, `failed` or None (send nothing) from the whole answer of cr_write_note, or None when the step gave no output.
    `failed` only for an outcome that is known to have left no final file of this call and none under a temporary name: write_failed
    (the temporary files are removed, and a .md that was placed is removed again) and
    bad_input (nothing was tried). A runner-made stop (a timeout, a crash, no output) has no outcome of this step, and
    write_left_file (the .md this call placed could not be removed) is not in the list either, so the key stays begun (CR6a on #147)."""
    if not isinstance(note_answer, dict):
        return None
    status, outcome = note_answer.get("status"), note_answer.get("outcome")
    if status == "ok" and outcome in ("noted", "already_noted") and note_answer.get("continue") is True:
        return "finished"
    if outcome in ("write_failed", "bad_input") and status in ("error", "precondition") and note_answer.get("continue") is False:
        return "failed"
    return None


def after_finish_step(answer):
    """None when finish_step was answered ok and the flow goes on. Else ((status, continue, outcome), run_status): the flow ends
    ledger_failed and sends finish_run `failed` (#193). The step key stays started for the reaper, and the ledger accepts `failed`
    while a step is begun: error 50022 refuses only succeeded and incomplete (run-ledger README)."""
    return None if read_answer(answer) else (LEDGER_FAILED, "failed")


def after_finish_run(answer):
    """None when finish_run was answered ok and the run ended with the word that was sent. Else LEDGER_FAILED ((status, continue,
    outcome)): the ledger refused the word or did not answer, so the run row is not known to have ended, and the flow reports
    ledger_failed and records no run status, never the word it sent (#191)."""
    return None if read_answer(answer) else LEDGER_FAILED


def finish_run_input(stop, report, outcomes):
    """The `stop`, `report` and `outcomes` of the new form of finish_run (#155). `stop` is {step, status, outcome} or None, `report` the
    answer of cr_write_run_report (with its exit_code and output, as the runner wrote it) or None, `outcomes` the list of the
    outcomes of the sets and servers, or None. The words go as they are: ledger_step.CLEAN_OUTCOMES["change-review"] has noted, already_noted,
    already_reviewed, too_recent and no_change, and `held` is not one of them, so it ends the run failed (#147 sections 2 and 6, CR6a, #191)."""
    return {"stop": stop, "report": report, "outcomes": None if outcomes is None else list(outcomes)}


def run_end(stop, report, outcomes):
    """The word for finish_run: succeeded or failed (change review never sends incomplete, CR6a on #147), by the one table of the ledger step."""
    return ledger_step.pick_run_status(finish_run_input(stop, report, outcomes), WORKFLOW)[0]
