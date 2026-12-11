"""Claims one change set in the run ledger before any model call (#147 CR3 and CR4, #191).

    python engines/change-review/cr_claim.py < input.json

Input (JSON object):
    server          the server of the set
    change_key      the key of the set, 64 lower-case hex digits
    ledger_run_key  the run key that start_run got (cr_run_window `ledger_run_key`)

The step runs begin_step for the effect key `change-review:<change_key>` (step name `change-review-note`, stale after
`effect_stale_after_seconds` of config.json, take_over_stale 1) through ledger_step.effect_call, so the T-SQL is the one every
engine sends and the settings are the ledger settings of the runner config. It is safe to take a stale claim over, because the note
files are named by the key, a pair that is there is never replaced, and a lone file is removed before the pair is written again (cr_write_note). `change-review-write-note` ends the claim itself with finish_step,
so no engine calls the ledger between the two steps and each engine carries one number for a set: `attempts`.

The note file is looked for once begin_step has answered (CR4 on #147, C61.1 of #123: the claim is made first, and a bad change_key
or run key is refused before either). When both reports/change-review/<server>/<change_key>.md and .json are there, the set is noted
(one of them alone is not a note: a call that stopped between its two moves left it, and the set goes on to the note step, which
writes the pair again, C51.2 of #123): if begin_step answers go the step finishes the claim at once with finish_step (a rerun after a crash between the write and
finish_step), if it answers already_done there is nothing to finish, and either way the answer is ok, continue false, outcome
already_noted, so the rerun makes no model call. Any other answer of begin_step is read as it is for a set with no note (held for
in_progress), because a claim that another caller holds is not this step's to finish.

Output: status, lite_status, continue, outcome, server, change_key, effect_key, decision, attempts, reasons.
    ok, continue true   decision go: the caller holds the claim and hands `attempts` to change-review-write-note.
    ok, continue false  outcome already_noted (the note is there), already_reviewed (decision already_done, no note file here) or
                        held (in_progress). The set ends with that outcome.
    error, unavailable, precondition
                        outcome ledger_failed: the ledger did not answer ok, or a stale answer, or finish_step after a note that is
                        there was refused. No model is called. outcome bad_input: the input is not valid, and nothing was sent.
"""
import sys

import cr_common as cr
import cr_ledger
import ledger_step
import mc_common as mc


def claim_doc(change_key, config):
    body = cr_ledger.begin_step_body("x", change_key, config)
    return {k: v for k, v in body.items() if k not in ("call", "workflow_name", "run_key")}


def run(doc, config, note_dir=None, settings=None):
    problem = cr.check_fields(doc, ("server", "change_key", "ledger_run_key"))
    if problem:
        return cr.bad_input(problem)
    server, key, run_key = doc["server"], doc["change_key"], doc["ledger_run_key"]
    try:
        paths = cr.note_paths(server, key, note_dir)
        ledger_step.check_value("ledger_run_key", run_key)
        effect = cr_ledger.effect_key(key)
    except ValueError as e:
        return cr.bad_input(str(e))
    settings = settings if settings is not None else mc.load_runner_config()
    fields = {"server": server, "change_key": key, "effect_key": effect}
    began = ledger_step.effect_call(claim_doc(key, config), "begin_step", run_key, settings)
    decision, attempts = began.get("decision"), began.get("attempts")
    fields.update(decision=decision, attempts=attempts)
    if began.get("status") != "ok":
        return cr.result(began["status"] if began.get("status") in ledger_step.STATUS_WORDS else "error", False, "ledger_failed",
                         reasons=[f"begin_step for {effect} was not answered ok: {m}" for m in began.get("messages", [])], **fields)
    # Both files make a note. A lone .md or a lone .json is what a call that stopped between the two moves leaves (C51.2, L7 of the review of
    # PR 195), so the set is claimed as one with no note and the note step writes the pair again.
    noted = paths["json"].exists() and paths["md"].exists()
    if noted and decision == "go":
        finished = ledger_step.effect_call({"effect_key": effect, "attempt": attempts, "step_status": "finished"}, "finish_step",
                                           run_key, settings)
        if finished.get("status") != "ok":
            return cr.result(finished["status"] if finished.get("status") in ledger_step.STATUS_WORDS else "error", False,
                             "ledger_failed", reasons=[f"the note {paths['json'].name} is there, but finish_step for {effect} was not "
                                                       f"answered ok, so the claim stays started: {m}" for m in finished.get("messages", [])],
                             **fields)
        return cr.result("ok", False, "already_noted", reasons=[f"{paths['json'].name} is there, so the claim was finished and no "
                                                               "model call is made"], **fields)
    if noted and decision == "already_done":
        return cr.result("ok", False, "already_noted", reasons=[f"{paths['json'].name} is there and the ledger holds the claim as "
                                                               "finished, so no model call is made"], **fields)
    status, cont, outcome = cr_ledger.begin_decision({"status": "ok", "decision": decision})
    reasons = {"go": [f"claimed {effect} as attempt {attempts}"], "already_reviewed": [f"the ledger holds {effect} as finished"],
               "held": [f"another call holds {effect} and the stale limit has not passed"]}.get(outcome or "go", [f"begin_step answered "
                                                                                                                 f"{decision!r}"])
    return cr.result(status, cont, outcome, reasons=reasons, **fields)


if __name__ == "__main__":
    sys.exit(cr.main(run))
