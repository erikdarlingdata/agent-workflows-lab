"""The plan of one change review run, after the server loop (#147 part 9a): the sets to work, the word of each server, and whether the
run needs a ledger row (CR2, CR2b, CR2c on #147). It is the step at ledger.start_after, so start_run comes right after it.

    python engines/change-review/cr_plan.py < input.json

Input (JSON object):
    listed    the whole answer of morning-check-list-servers (the runner's answer, with exit_code and output)
    servers   the records of the server loop, in the order of the list: each {srv, changes, to_gate, gate, candidates}, where `srv` is
              the item of the list ({server, display_name}) and each other key is the whole answer of that step, or null when the
              step did not run (a stop earlier in the item ends the item)

The word of each server, in the order of the list:
    the outcome of change-review-read-changes, or step_failed, when that step did not go on
    changes_not_watched when morning-check-lite-to-gate gave no gate_input
    the outcome of change-candidates, or step_failed, when that step did not go on (no_change, too_recent, changes_not_watched ...)
    reviewed otherwise: its sets that are not too_recent are worked, its too_recent sets and its skipped rows go to the run report

A server word is a failure when the answer of its step has a status that is not ok or empty, or no output (CR2c). A server list that
did not go on is no_server when it answered empty, and a failure (step_failed) otherwise.

Output: status, lite_status, continue, outcome, sets, servers, skipped, too_recent, outcomes, list_outcome, reasons.
    sets          the sets to work, in the order of the list and of change-candidates: each {server, set}, with `set` the set of
                  change-candidates as it is (change-verdict and change-note refuse a set with any other key)
    servers       a list of {server, outcome}: the word of each server, as the run report lists them
    skipped       a list of {server, source, change_time, reason}: the skipped rows of each reviewed server
    too_recent    a list of {server, change_key, state, outcome}: the too_recent sets of each reviewed server, outcome too_recent
    outcomes      the words of the run before any set is worked: each server word but reviewed, and step_failed for a server list
                  that failed. The run report adds the words of the sets.
    list_outcome  no_server for an empty server list, step_failed for a server list that failed, else null
    ok, continue true    the run needs a ledger row: a set that is not too_recent, a server that is changes_not_watched (CR2b),
                         a failure before the first set (CR2c), or a server list that failed. start_run comes next.
    ok, continue false   no row (CR2): outcome no_server for an empty list, else the last word of `outcomes` (no_change or
                         too_recent). The run report is written and no ledger call is made (GW37 and GW37a on #148).
    precondition         the input is not valid. Outcome bad_input, continue false.
"""
import sys

import cr_common as cr

CLEAN_STATUSES = ("ok", "empty")
RECORD_STEPS = ("changes", "to_gate", "gate", "candidates")


def failed(answer):
    """CR2c on #147: a step whose output has a status that is not ok or empty, or that gave no output, is a failure."""
    return cr.output_of(answer).get("status") not in CLEAN_STATUSES


def word_of(answer):
    outcome = cr.output_of(answer).get("outcome")
    return outcome if isinstance(outcome, str) and outcome else "step_failed"


def needs_a_row(word, failure):
    """A server that ended before any set needs a ledger row when it failed (CR2c) or is not watched (CR2b on #147)."""
    return failure or word == "changes_not_watched"


def list_end(listed):
    """(list_outcome, failure) of a server list that did not go on: no_server for one that answered empty, else step_failed, a
    failure (CR2c)."""
    empty = cr.output_of(listed).get("status") == "empty"
    return ("no_server", False) if empty else ("step_failed", True)


def read_records(records):
    """The records as a list of (server, record), or raises ValueError."""
    if not isinstance(records, list):
        raise ValueError("servers must be the records of the server loop, a list")
    out = []
    for i, record in enumerate(records):
        if not isinstance(record, dict) or not isinstance(record.get("srv"), dict):
            raise ValueError(f"servers[{i}] must be a record with srv")
        server = record["srv"].get("server")
        if not isinstance(server, str) or not server.strip():
            raise ValueError(f"servers[{i}].srv.server must be a server name")
        for step in RECORD_STEPS:
            if record.get(step) is not None and not isinstance(record[step], dict):
                raise ValueError(f"servers[{i}].{step} must be the answer of the step, or null")
        out.append((server, record))
    return out


def server_word(record):
    """(word, failure, candidates output or None): the end of one server, by the rules at the top. The output is given only for a
    reviewed server."""
    changes, to_gate, candidates = record.get("changes"), record.get("to_gate"), record.get("candidates")
    if not cr.went_on(changes):
        return word_of(changes), failed(changes), None
    if not cr.output_of(to_gate).get("gate_input"):
        return "changes_not_watched", False, None
    if not cr.went_on(candidates):
        return word_of(candidates), failed(candidates), None
    return "reviewed", False, cr.output_of(candidates)


def run(doc, config):
    problem = cr.check_fields(doc, ("listed", "servers"))
    if problem:
        return cr.bad_input(problem)
    listed = doc["listed"]
    if not isinstance(listed, dict):
        return cr.bad_input("listed must be the answer of morning-check-list-servers")
    try:
        records = read_records(doc["servers"])
    except ValueError as e:
        return cr.bad_input(str(e))
    plan = {"sets": [], "servers": [], "skipped": [], "too_recent": [], "outcomes": [], "list_outcome": None}
    needs_row, reasons = False, []
    if not cr.went_on(listed):
        plan["list_outcome"], failure = list_end(listed)
        if failure:
            plan["outcomes"].append(plan["list_outcome"])
            needs_row = True
        reasons.append("the server list failed" if failure else "the server list is empty")
    for server, record in records:
        word, failure, found = server_word(record)
        plan["servers"].append({"server": server, "outcome": word})
        if found is None:
            plan["outcomes"].append(word)
            needs_row = needs_row or needs_a_row(word, failure)
            reasons.append(f"{server}: {word}")
            continue
        try:
            sets, skipped = found["sets"], found["skipped"]
            plan["skipped"] += [{"server": server, "source": s["source"], "change_time": s["change_time"], "reason": s["reason"]}
                                for s in skipped]
            for item in sets:
                if item["state"] == "too_recent":
                    waiting = {"server": server, "change_key": item["change_key"], "state": item["state"], "outcome": "too_recent"}
                    # The change time goes to the run report: a set that waits is read by a later run, and a run that comes 36 to 48 hours
                    # after this one cannot find it any more (it is older than the 48 hour read), so the report names the hours.
                    if isinstance(item.get("change_time"), str):
                        waiting["change_time"] = item["change_time"]
                    plan["too_recent"].append(waiting)
                else:
                    plan["sets"].append({"server": server, "set": item})
        except (KeyError, TypeError) as e:
            return cr.bad_input(f"the change-candidates answer of {server} has no readable sets and skipped rows: {e.__class__.__name__}")
        reasons.append(f"{server}: reviewed, {len(sets)} set(s)")
    needs_row = needs_row or bool(plan["sets"])
    if needs_row:
        return cr.result("ok", True, None, sets=plan["sets"], servers=plan["servers"], skipped=plan["skipped"],
                         too_recent=plan["too_recent"], outcomes=plan["outcomes"], list_outcome=plan["list_outcome"],
                         reasons=reasons + ["the run needs a ledger row"])
    # A reviewed server has a set that is not too_recent (change-candidates goes on only then), so here every server has its word in
    # `outcomes`, and an empty list is a run with no server.
    outcome = plan["outcomes"][-1] if plan["outcomes"] else "no_server"
    return cr.result("ok", False, outcome, sets=plan["sets"], servers=plan["servers"], skipped=plan["skipped"],
                     too_recent=plan["too_recent"], outcomes=plan["outcomes"], list_outcome=plan["list_outcome"],
                     reasons=reasons + ["no set to work and no failure, so the run needs no ledger row"])


if __name__ == "__main__":
    sys.exit(cr.main(run))
