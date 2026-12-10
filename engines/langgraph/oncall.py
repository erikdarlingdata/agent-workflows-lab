"""The on-call flow (#126 part 7) as a LangGraph hand graph: one poll, through the step runner.

    python engines/langgraph/oncall.py run --checkpoints <file> --thread <id> --lite-url <url>
        [--runner <url>] [--key-file <file>] [--steps <file>] [--config <file>]

The order of the steps and every body are those of run_flow in engines/oncall/tests/flow_driver.py, the reference driver (R5 on
#126): the list call of Lite for each family, investigation-request-pick, oncall-claim, start_run right after the claim answers
claimed (R2: Lite's claim is the lock, so a stop before it makes no ledger call), oncall-window, morning-check-read-collection-log
for each read that the window names, morning-check-lite-to-gate, collection-health-gate, investigation-request-to-finding, then,
when the gate passed, investigation-step, oncall-investigation-check (it stops the run when the investigation failed), then
morning-check-check-input and number-check, then investigation-report,
oncall-write-report (the local report first; the step never replaces a file that is there), begin_step on submit:<request_id>
(900 s, take over), oncall-submit and finish_step, and last finish_run. The ledger calls go through the run-ledger step with the
run key langgraph:<thread> (the amended R2) and workflow_name oncall on start_run and finish_run, the bodies of the driver; a
ledger answer that is not an object with status ok is read as the driver reads a ledger error. Each stop gets the outcome word
of R1 or of the driver (ledger_failed, submit_in_progress; investigation_failed is the outcome of oncall-investigation-check; a
step with no output is the stop {error, null}) and the end of oc_common.ledger_end. A run that goes through sends finish_run
with stop null. The whole output of investigation-step goes to investigation-report unchanged (R4), and no node reads
`verdict`.

One poll is one thread: the loop that starts each tick with a new --thread is outside the graph (R12). `resume` is not built: a
thread that has a checkpoint already is refused. The checkpoint file holds the claim answer, so a file inside the repo is refused
(R10).
"""
import argparse
import copy
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "engines" / "oncall"))
import morning_check as mc  # noqa: E402
import oc_common as oc  # noqa: E402  (it puts engines/morning-check on the path)
import step_records  # noqa: E402  (engines/morning-check: the text of a failed log read, #192, #210)
import ledger_step  # noqa: E402  (engines/morning-check: VALUE_RULE, the rule that every run key meets)

ENGINE = "langgraph"
WORKFLOW = "oncall"
LEDGER_STEP = "run-ledger"
LIST_TOOL = "list_investigation_requests"
STALE_AFTER_SECONDS = 900
# The ends of the submit after which the effect key is freed with finish_step failed: the report surely did not go (the driver's).
FREED_AFTER = ("submit_refused", "submit_not_served", "bad_input")
# The nodes in their order; each one goes to finish_run on a stop and to END when the run ended with no finish_run.
ORDER = ["pick", "claim", "start_run", "window", "gate", "investigate", "report", "write_report", "submit"]
RUN_ENDS = ("ledger_failed", "investigation_failed")
RECURSION_LIMIT = 1000


class State(TypedDict, total=False):
    run: dict
    started: bool
    end: dict
    done: bool
    went_on: bool
    pick: dict
    claim: dict
    gate_input: dict
    gate: dict
    to_finding: dict
    investigation: dict
    number_check: dict
    report: dict
    report_answer: dict
    written: bool


def output_of(answer):
    """The step's own output as the driver reads it (`doc["output"]`): the object, or None for a step that gave none."""
    o = answer.get("output") if isinstance(answer, dict) else None
    return o if isinstance(o, dict) else None


def stop_of(o, step_name):
    """The stop of a step's output, as the driver's stop(): {step, status, outcome}, which finish_run sends in the form of part 3
    (GW32 on #148). A step with no output is the runner-made stop, status error and outcome null (GW33 point 3). The ledger step
    picks the run status from it."""
    o = o or {"status": "error", "outcome": None}
    return {"step": step_name, "status": o.get("status"), "outcome": o.get("outcome")}


def run_config(thread_id):
    return {"configurable": {"thread_id": thread_id}, "recursion_limit": RECURSION_LIMIT}


def build_graph(step, lite, thread_id, config=None):
    """The graph of one poll. `step(name, body)` runs a step and answers {status, continue, output, exit_code}
    (morning_check.Runner, or a test's own); `lite(tool, arguments)` calls Lite (morning_check.LiteMCP); `thread_id` is the
    execution id of the run key; `config` is engines/oncall/config.json when not given."""
    config = config if config is not None else oc.load_config()
    run_key = f"{ENGINE}:{thread_id}"

    def ledger(s, body):
        """A ledger call through the run-ledger step: its output when it is ok, else None (the driver's ledger error)."""
        o = output_of(step(LEDGER_STEP, {**body, "run_key": s["run"]["run_key"]}))
        return o if o is not None and o.get("status") == "ok" else None

    def stopped(o, step_name):
        return {"end": stop_of(o, step_name)}

    def pick(s):
        run = {"outcome": None, "run_status": None, "run_key": run_key}
        lists = [lite(LIST_TOOL, {"state": "open", "family": family}) for family in config["families"]]
        picked = step("investigation-request-pick", {"lists": lists, "families": config["families"]})
        if not mc.goes_on(picked):
            return {"run": run, **stopped(output_of(picked), "investigation-request-pick")}
        return {"run": run, "pick": output_of(picked)}

    def claim(s):
        claim_answer = step("oncall-claim", {"request_id": s["pick"]["request"]["request_id"]})
        if not mc.goes_on(claim_answer):
            return stopped(output_of(claim_answer), "oncall-claim")
        return {"claim": output_of(claim_answer)["claim"]}

    def start_run(s):
        """Lite's claim is the lock (R2): the run row starts only now. A ledger that did not answer ok, and a run key that already
        ended succeeded, end the run with no finish_run, as the driver ends them."""
        run = dict(s["run"])
        # GW21: the keys of start_run, null as a file that leaves them out sends them (a poll has no scheduled time or starter).
        started = ledger(s, {"call": "start_run", "workflow_name": WORKFLOW, "scheduled_for": None, "started_by": None})
        if started is None:
            run["outcome"] = "ledger_failed"
            return {"run": run, "done": True}
        if started.get("decision") == "already_succeeded":
            run["outcome"] = "already_succeeded"
            return {"run": run, "started": True, "done": True}
        return {"started": True}

    def window(s):
        answer = step("oncall-window", {"claim": s["claim"]})
        if not mc.goes_on(answer):
            return stopped(output_of(answer), "oncall-window")
        w = output_of(answer)
        entry = {k: v for k, v in copy.deepcopy(w["entry"]).items() if k != "collection_logs"}
        # The keyed `logs` form of part 2a (GW32 on #148): {row, log} for each read, the log being the whole answer of the runner.
        logs = [{"row": read, "log": step("morning-check-read-collection-log", read)} for read in w["log_reads"]]
        mapped = output_of(step("morning-check-lite-to-gate", {**entry, "logs": logs}))
        if not (mapped or {}).get("gate_input"):
            return stopped(mapped, "morning-check-lite-to-gate")
        return {"gate_input": mapped["gate_input"]}

    def gate(s):
        gate_out = output_of(step("collection-health-gate", s["gate_input"]))
        to_finding = step("investigation-request-to-finding", {"claim": s["claim"], "max_brief_bytes": config["max_brief_bytes"]})
        if not mc.goes_on(to_finding):
            return {"gate": gate_out, **stopped(output_of(to_finding), "investigation-request-to-finding")}
        return {"gate": gate_out, "to_finding": output_of(to_finding)}

    def investigate(s):
        """The investigation runs only when the gate's own output says continue true (the driver reads the gate's output alone).
        Its whole output is kept for investigation-report (R4); the number check runs when the investigation and the check of its
        input go on."""
        inv = number_check = None
        if (s.get("gate") or {}).get("continue") is True:
            t = s["to_finding"]
            answer = step("investigation-step", t["finding"])
            inv = output_of(answer)
            # GW33 point 4: the stop at the investigation is the step oncall-investigation-check, not a rule of this wiring. Its body
            # is {"investigation": the output of investigation-step}, null when that step gave none, as the driver sends it.
            check = step("oncall-investigation-check", {"investigation": inv})
            if not mc.goes_on(check):
                return stopped(output_of(check), "oncall-investigation-check")
            if mc.goes_on(answer):
                # GW32: the record of the finding is one answer of investigation-request-to-finding.
                checked = step("morning-check-check-input", {"finding": t["check_finding"], "investigation": inv})
                if mc.goes_on(checked):
                    number_check = output_of(step("number-check", output_of(checked)["number_check_input"]))
        return {"investigation": inv, "number_check": number_check}

    def report(s):
        answer = step("investigation-report", {"claim": s["claim"], "gate": s.get("gate"), "number_check": s.get("number_check"),
                                               "investigation": s.get("investigation")})
        # GW22a: finish_run sends the whole answer of this step, kept before the stop is read.
        if not mc.goes_on(answer):
            return {"report_answer": answer, **stopped(output_of(answer), "investigation-report")}
        return {"report": output_of(answer), "report_answer": answer}

    def write_report(s):
        """The local report first (R5): oncall-write-report never replaces a file that is there."""
        r = s["report"]
        answer = step("oncall-write-report", {"request_id": s["pick"]["request"]["request_id"], "report": r["submit"],
                                              "request": s["claim"]["brief"]["request"]})
        if not mc.goes_on(answer):
            return stopped(output_of(answer), "oncall-write-report")
        return {"written": True}

    def submit(s):
        """oncall-submit inside the effect key submit:<request_id> (R2): begin_step, the submit, then finish_step finished, or
        finished failed only when the report surely did not go (FREED_AFTER); any other end leaves the key begun for a later run
        to take over after the stale limit."""
        run = dict(s["run"])
        effect_key = "submit:" + s["pick"]["request"]["request_id"]
        effect = {"call": "begin_step", "step_name": "oncall-submit", "effect_key": effect_key,
                  "stale_after_seconds": STALE_AFTER_SECONDS, "take_over_stale": 1}
        began = ledger(s, effect)
        if began is None:
            return stopped({"status": "error", "outcome": "ledger_failed"}, "run-ledger")
        if began.get("decision") == "already_done":
            return stopped({"status": "ok", "continue": False, "outcome": "already_submitted"}, "run-ledger")
        if began.get("decision") != "go":
            return stopped({"status": "ok", "continue": False, "outcome": "submit_in_progress"}, "run-ledger")
        answer = step("oncall-submit", {"submit": s["report"]["submit"]})
        submitted = output_of(answer)
        if mc.goes_on(answer):
            step_status = "finished"
        elif (submitted or {}).get("outcome") in FREED_AFTER:
            step_status = "failed"
        else:
            return stopped(submitted, "oncall-submit")
        finished = ledger(s, {"call": "finish_step", "effect_key": effect_key, "attempt": began.get("attempts"),
                              "step_status": step_status})
        if finished is None:
            run["message"] = f"finish_step {step_status} for oncall-submit ({effect_key}) failed, so the step stays begun"
            return {"run": run, **stopped({"status": "error", "outcome": "ledger_failed"}, "run-ledger")}
        if step_status == "finished":
            # GW33 point 1: a run that goes through ends with finish_run and stop null, as a file's flow sends it when every entry
            # went on. The run's own outcome stays the submit step's word (submitted).
            return {"run": run, "end": stop_of(submitted, "oncall-submit"), "went_on": True}
        return stopped(submitted, "oncall-submit")

    def finish_run(s):
        """The end of a stop: its outcome, and finish_run with its word only when the run row was started. A finish_run that is
        not answered ok leaves the run status unrecorded and the outcome ledger_failed, as the driver's finish()."""
        run, end = dict(s["run"]), s["end"]
        run["outcome"] = end["outcome"]
        if not s.get("started"):
            return {"run": run, "done": True}
        # Part 3's form: the stop, and the whole answer of investigation-report or null (GW22a). The ledger step picks the word.
        ended = ledger(s, {"call": "finish_run", "workflow_name": WORKFLOW, "stop": None if s.get("went_on") else end,
                           "report": s.get("report_answer")})
        if ended is not None:
            run["run_status"] = ended.get("run_status")
        else:
            run["outcome"] = "ledger_failed"
            run["message"] = f"finish_run for the stop {end['outcome']} was not answered ok, so the run status is not recorded"
        return {"run": run, "done": True}

    def route(after):
        return lambda s: END if s.get("done") else "finish_run" if s.get("end") else after

    nodes = {"pick": pick, "claim": claim, "start_run": start_run, "window": window, "gate": gate, "investigate": investigate,
             "report": report, "write_report": write_report, "submit": submit, "finish_run": finish_run}
    g = StateGraph(State)
    for name, fn in nodes.items():
        g.add_node(name, fn)
    g.add_edge(START, ORDER[0])
    for here, after in zip(ORDER, ORDER[1:] + ["finish_run"]):
        g.add_conditional_edges(here, route(after), sorted({after, "finish_run", END}))
    g.add_edge("finish_run", END)
    return g


def run_end(values):
    """The end of a run that the graph finished: {outcome, run_status, run_key} and the message of a refused ledger call."""
    run = (values or {}).get("run") or {}
    end = {"outcome": run.get("outcome"), "run_status": run.get("run_status"), "run_key": run.get("run_key")}
    if "message" in run:
        end["message"] = run["message"]
    return end


def inside_repo(path):
    try:
        Path(path).expanduser().resolve().relative_to(ROOT)
        return True
    except ValueError:
        return False


def thread_refused(thread):
    """The text of the stopped line for a --thread that no poll may run under, else None. The run key langgraph:<thread> goes
    into every ledger call, and the ledger step refuses a key that does not fullmatch its VALUE_RULE: such a poll would claim
    the request first and then fail start_run, holding the request for the lease. An empty thread gives the key langgraph:,
    which VALUE_RULE takes, so every such poll would share one run key."""
    if not thread:
        return f"Not run: --thread is empty, so every such poll would share the run key {ENGINE}:"
    if not ledger_step.VALUE_RULE.fullmatch(f"{ENGINE}:{thread}"):
        return (f"Not run: --thread gives a run key {ENGINE}:<thread> that the ledger step refuses (its VALUE_RULE: letters, "
                "digits and : . _ + -, the whole key at most 200 characters)")
    return None


def main(argv=None, build=None):
    """The command line: `run`, one poll on a new thread."""
    build = build or build_graph
    if not mc.tracing_off():
        print(json.dumps({"stopped": "Not run: LangSmith tracing is still on after the engine turned it off"}))
        return 1
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("command", choices=["run"])
    p.add_argument("--checkpoints", required=True, help="the SQLite file that holds the checkpoints, outside the repo (R10)")
    p.add_argument("--thread", required=True, help="the id of this poll, the execution id of its ledger run key")
    p.add_argument("--runner", default="http://127.0.0.1:5199")
    p.add_argument("--key-file", default="~/.step-runner/key")
    p.add_argument("--steps", default=str(ROOT / "engines" / "step-runner" / "steps.json"))
    p.add_argument("--lite-url", required=True, help="Lite's MCP address (Streamable HTTP); the token is LITE_MCP_TOKEN")
    p.add_argument("--config", help="the on-call config (families, max_brief_bytes); engines/oncall/config.json by default")
    a = p.parse_args(argv)
    bad_thread = thread_refused(a.thread)
    if bad_thread:
        print(json.dumps({"stopped": bad_thread}))
        return 1
    if inside_repo(a.checkpoints):
        print(json.dumps({"stopped": "Not run: the checkpoint file holds the claim answer, so it lives outside the repo (R10)"}))
        return 1
    refused = mc.lite_token_refused(os.environ.get("LITE_MCP_TOKEN", ""))
    if refused:
        print(json.dumps({"stopped": refused}))
        return 1
    try:
        config = oc.load_config(a.config)
    except (OSError, ValueError, RecursionError) as e:
        print(json.dumps({"stopped": f"--config not read: {type(e).__name__}"}))
        return 1
    lite = mc.LiteMCP(a.lite_url, os.environ.get("LITE_MCP_TOKEN", ""))
    try:
        conn = mc.checkpoint_file(a.checkpoints, a.command)
    except mc.CheckpointRefused as e:
        print(json.dumps({"stopped": str(e)}))
        return 1
    except sqlite3.Error as e:
        print(json.dumps({"stopped": f"Checkpoint file not opened: {type(e).__name__}: {e}"}))
        return 1
    with closing(conn):
        try:
            runner = mc.Runner(a.runner, a.key_file, a.steps)
        except mc.KeyFileUnread as e:
            print(json.dumps({"stopped": str(e)}))
            return 1
        graph = build(runner, lite, a.thread, config).compile(checkpointer=mc.WrittenLastSaver(conn))
        run = run_config(a.thread)
        snap = graph.get_state(run)
        if snap.next or snap.created_at is not None:
            print(json.dumps({"stopped": "Not run: the thread has a checkpoint already, and the on-call flow has no resume; "
                                         "each poll needs a new --thread"}))
            return 1
        graph.invoke({"started": False}, run, durability="sync")
        end = run_end(graph.get_state(run).values)
    print(json.dumps(end))
    # A step that gave no output stops with outcome null (GW33 point 3), which was step_failed (exit 1) before the claim too.
    return 1 if end["outcome"] in RUN_ENDS or end["outcome"] is None or end["run_status"] == "failed" else 0


def main_or_stopped(argv=None, **graph):
    """main, with an error of the SQLite file (locked, read-only, not a database) as a `stopped` line and exit 1."""
    try:
        return main(argv, **graph)
    except sqlite3.Error as e:
        print(json.dumps({"stopped": f"Checkpoint file error: {type(e).__name__}: {e}"}))
        return 1


if __name__ == "__main__":
    sys.exit(main_or_stopped())
