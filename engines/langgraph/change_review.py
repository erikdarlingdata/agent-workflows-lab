"""The change review flow (#147 part 7) as a LangGraph hand graph, through the step runner.

    python engines/langgraph/change_review.py run --checkpoints <file> --thread <id> (--lite-url <url> | --lite-replay <file>)
        [--runner <url>] [--key-file <file>] [--steps <file>] [--request <file>]

The order of the steps and every body are those of run_flow in engines/change-review/tests/flow_driver.py, the reference driver:
change-review-run-window (engine langgraph, so the ledger run key starts `langgraph:`), list_servers of Lite and
morning-check-list-servers, then for each server change-review-read-changes, the gate of its `server_config` log
(morning-check-lite-to-gate, collection-health-gate) and change-candidates. start_run is sent once, at the first server with a set
that is not too_recent (CR2 on #147), the first server that stops changes_not_watched (CR2b), or the first failure stop before the
first set (CR2c: a status that is not ok or empty on the server list, read-changes or change-candidates path, `failed_status`); an
empty server list, no_change, only too_recent sets and a run window that failed send no ledger call. Each set that is not too_recent gets
change-review-claim (begin_step), and a ready set the sample reads, the two gates of step 8 (baseline and current_confirm, each a
read of its logs, morning-check-lite-to-gate and collection-health-gate), change-samples and change-review-significance; then
change-verdict, then only when its `continue` is true the agent steps (#147 part 10b: investigation-step with the verdict's finding,
morning-check-check-input with its page as the data, number-check), then change-note and change-review-write-note, which ends the claim
itself (finish_step). Then
change-review-write-run-report and, only when start_run was sent, finish_run with the word of ledger_step.pick_run_status
(cr_ledger.run_end). start_run and finish_run go through the ledger step morning-check-run-ledger with workflow_name change-review;
an answer that is not ok ends the run as cr_ledger.start_decision and cr_ledger.after_finish_run say.

The run window gets `trigger` from what started the run (CR5 on #147, `trigger_of`): the `trigger` of the --request file when it
holds one, else webhook, a manual start. LangGraph has no scheduler of its own: the outside scheduler that starts each run writes
trigger schedule in the request, and the run window then answers started_by schedule and scheduled_for the start of the hour. start_run
sends started_by, and scheduled_for when the run window gives one (the ledger step's start_run takes both).

What is plain code here and has no shape in the generic workflow file (#147 section 8): the loop over the sets that change-candidates
made (the `review` node and its self edge), the effect key around the chain claim to write-note (one node per set, with the claim's
attempts carried to the note step), the gates whose windows change-review-read-samples computes (its gate_entries), and the check of
each metric (change-review-significance) whose `continue` never branches the set off the verdict and the note.

The agent steps 12 and 13 are plain code in the `review` node as the driver has them (#147 part 10c): check-input gets the verdict's
`check_finding` and the investigation, and change-note gets `investigation` and `number_check`, the outputs of the two steps as they
are (null for a step that did not run). The rules for the agent of the note are change-note's own. `resume` is not built: a thread that has a checkpoint already is refused (a new run needs a new --thread). The state that a
resume needs is in the checkpoint (CR7): the sets of the server being worked (`pending`), the index of the next one (`at`), each set's
change_key, the attempts of its claim and its outcome (`sets`, the attempts null for a set that had no claim), and the run's outcome
list (`outcomes`). The run report gets each set without its attempts, as the driver sends it.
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
sys.path.insert(0, str(ROOT / "engines" / "change-review"))
import morning_check as mc  # noqa: E402
import cr_ledger  # noqa: E402  (it puts engines/morning-check on the path, for ledger_step)

ledger_step = cr_ledger.ledger_step
WORKFLOW = cr_ledger.WORKFLOW
ENGINE = "langgraph"
LEDGER_STEP = "morning-check-run-ledger"
# The collectors of the gate of a server's change log (GATE_COLLECTORS of the driver).
GATE_COLLECTORS = ["server_config"]
# The outcomes of a set after which the run ends with the run report (the driver's `done`).
RUN_ENDS = ("ledger_failed", "write_failed", "write_left_file", "step_failed", "bad_input")
# A night with many servers and sets takes one super step per server and per set.
RECURSION_LIMIT = 100000


class State(TypedDict, total=False):
    request: dict
    run: dict
    window_failed: bool
    listed: list
    index: int
    pending: list
    at: int
    servers: list
    sets: list
    skipped: list
    outcomes: list
    stop: dict
    started: bool
    abort: bool
    ended: bool
    finish_input: dict


def output_of(answer):
    """The step's own output as the driver reads it (`doc["output"]`): the object, or None for a step that gave none."""
    o = answer.get("output") if isinstance(answer, dict) else None
    return o if isinstance(o, dict) else None


def trigger_of(request):
    """The trigger of the run window (CR5 on #147): the request's `trigger` when it holds one (schedule from the outside scheduler,
    webhook), else webhook, a manual start. A word that is neither goes to the run window as it is, which answers bad_input."""
    trigger = request.get("trigger")
    return "webhook" if trigger is None else trigger


def failed_status(out):
    """A failure stop before the first set (CR2c on #147): an answer whose status is not ok or empty, a step that gave no answer and a
    word that no step says included. The rule of failed_status in run_flow of engines/change-review/tests/flow_driver.py, whose clean
    words are those of ledger_step.CLEAN_STOP_STATUSES."""
    return (out or {}).get("status") not in ledger_step.CLEAN_STOP_STATUSES


def gate_of(out):
    """The {status, continue} of a gate step's answer: what change-candidates and change-verdict read."""
    out = out or {}
    return {"status": out.get("status") or "error", "continue": out.get("continue") is True}


def run_config(thread_id):
    return {"configurable": {"thread_id": thread_id}, "recursion_limit": RECURSION_LIMIT}


def build_graph(step, lite, thread_id):
    """The graph. `step(name, body)` runs a step and answers {output, continue, exit_code} (morning_check.Runner, or a test's own);
    `lite(tool, arguments)` calls Lite (morning_check.LiteMCP or LiteReplay); `thread_id` is the execution id of the run key."""

    def call(name, body):
        return output_of(step(name, body))

    def ledger(t, call_name, **fields):
        """A ledger call of the run through the ledger step: its output, or None. One that is not ok is never a pass."""
        return call(LEDGER_STEP, {"call": call_name, "workflow_name": WORKFLOW, **fields, "run_key": t["run"]["run_key"]})

    def start_run(t):
        """start_run once per run. False when the run stops with no run report and no finish_run: a ledger that did not answer ok
        (no run row), or a run that already ended succeeded."""
        if t["started"]:
            return True
        # The driver, which has no schedule path, sends started_by only; scheduled_for goes with it on a schedule run (CR5).
        schedule = {"scheduled_for": t["run"]["scheduled_for"]} if t["run"].get("scheduled_for") is not None else {}
        decision = cr_ledger.start_decision(ledger(t, "start_run", started_by=t["run"]["started_by"], **schedule))
        if decision[0] != "ok" or decision[2] == "already_succeeded":
            t["run"]["outcome"] = decision[2]
            t["abort"] = True
            return False
        t["started"] = True
        return True

    def server_end(t, server, word, failed=False):
        """A server that ends before any set is reviewed: its word is the outcome, and the run goes on with the next server. A server
        that is not watched (CR2b) or that stops with a failure status (`failed`, CR2c) starts the run first, so the ledger holds a run
        that ends failed; a clean stop (no_change, too_recent) leaves no row. False when start_run stopped the run."""
        if (word == "changes_not_watched" or failed) and not start_run(t):
            return False
        t["servers"].append({"server": server, "outcome": word})
        t["outcomes"].append(word)
        return True

    def serve_one(t, server):
        run = t["run"]
        as_of, hours = run["as_of"], run["hours"]
        changes = call("change-review-read-changes", {"server": server, "as_of": as_of, "window_hours": hours})
        if not (changes or {}).get("continue"):
            return server_end(t, server, (changes or {}).get("outcome") or "step_failed", failed_status(changes))
        mapped = call("morning-check-lite-to-gate", {
            "server": server, "window_end": as_of, "window_hours": hours, "collectors": GATE_COLLECTORS,
            "collection_logs": changes["collection_logs"], "schedules": changes["schedules"]})
        if not (mapped or {}).get("gate_input"):
            return server_end(t, server, "changes_not_watched")
        gate = call("collection-health-gate", mapped["gate_input"])
        found = call("change-candidates", {"server": server, "as_of": as_of, "window_hours": hours, "gate": gate_of(gate),
                                           "answers": changes["answers"]})
        if not (found or {}).get("continue"):
            # A server with only too recent sets ends here, so it sends no start_run (CR2).
            return server_end(t, server, (found or {}).get("outcome") or "step_failed", failed_status(found))
        t["servers"].append({"server": server, "outcome": "reviewed"})
        t["skipped"] += [{"server": server, "source": x["source"], "change_time": x["change_time"], "reason": x["reason"]}
                         for x in found["skipped"]]
        # start_run follows change-candidates, and only when a set is not too_recent (CR2).
        if any(item["state"] != "too_recent" for item in found["sets"]):
            if not start_run(t):
                return False
        t["pending"] = [{"server": server, "item": item} for item in found["sets"]]
        return True

    def gate_entry(t, entry):
        """One gate of step 8: each log of the entry read for the night's window, then the gate of the entry's own window."""
        run = t["run"]
        logs = {}
        for collector in entry["collectors"]:
            read = call("morning-check-read-collection-log", {"server": entry["server"], "collector": collector,
                                                              "window_end": run["as_of"], "window_hours": run["hours"]})
            logs[collector] = (read or {}).get("collection_log") or {"status": "error", "message": "the log read gave no answer"}
        mapped = call("morning-check-lite-to-gate", {**entry, "collection_logs": logs})
        if not (mapped or {}).get("gate_input"):
            return {"status": "error", "continue": False}
        return gate_of(call("collection-health-gate", mapped["gate_input"]))

    def agent_steps(verdict):
        """Steps 12 and 13 (#147 part 10b, CR6) for one verdict that continued, as agent_steps of the driver: investigation-step with
        the verdict's finding, then morning-check-check-input with the verdict's `check_finding` and the investigation, then
        number-check. Returns (investigation, number_check): the outputs of the two steps as they are, which change-note takes (#147
        part 10c). Each body is a path into an earlier answer or a constant: the rules for the agent of the note (no agent when the
        answer has no summary, the summary kept for an answer with status `error`, `proposed_fix`) are change-note's own. investigation
        is None when its step gave no output, number_check is None whenever it did not run: the investigation did not continue, or
        check-input gave no input for it. A failed agent step never fails the set."""
        investigation = call("investigation-step", {"finding": verdict["finding"]})
        number_check = None
        if (investigation or {}).get("continue") is True:
            checked = call("morning-check-check-input", {"finding": verdict["check_finding"], "investigation": investigation})
            if (checked or {}).get("continue") is True:
                number_check = call("number-check", checked["number_check_input"])
        return investigation, number_check

    def review_one(t, server, item):
        """One set: the claim, the reads and checks, the note, the note step that ends the claim. False when the run must end."""
        run = t["run"]
        key = item["change_key"]
        claim = None

        def done(outcome):
            attempts = claim.get("attempts") if isinstance(claim, dict) else None
            t["sets"].append({"server": server, "change_key": key, "state": item["state"], "outcome": outcome, "attempts": attempts})
            t["outcomes"].append(outcome)
            return outcome not in RUN_ENDS

        if item["state"] == "too_recent":
            return done("too_recent")
        claim = call("change-review-claim", {"server": server, "change_key": key, "ledger_run_key": run["run_key"]})
        if (claim or {}).get("continue") is not True:
            word = (claim or {}).get("outcome") or "step_failed"
            if word == "ledger_failed":
                run["message"] = "; ".join((claim or {}).get("reasons") or [])
            return done(word)
        analysis = {"server": server, "as_of": run["as_of"], "set": item}
        gates = None
        if item["state"] == "ready":
            reads = call("change-review-read-samples", {"server": server, "as_of": run["as_of"], "window_hours": run["hours"],
                                                        "windows": item["windows"]})
            if not (reads or {}).get("continue"):
                return done("step_failed")
            gates = {"baseline": gate_entry(t, reads["gate_entries"]["baseline"]),
                     "current_confirm": gate_entry(t, reads["gate_entries"]["current_confirm"])}
            analysis.update(gates=gates, server_start=reads["server_start"])
            if all(g["continue"] for g in gates.values()):
                samples = call("change-samples", {"windows": item["windows"], "answers": reads["answers"]})
                # The check of each metric: its own `continue` is read only as a failed step, never as a branch of the set.
                checked = call("change-review-significance", {"metrics": (samples or {}).get("metrics")}) if samples else None
                if not (samples or {}).get("continue") or not (checked or {}).get("continue"):
                    return done("step_failed")
                analysis.update(samples=samples, results=checked["results"])
        verdict = call("change-verdict", analysis)
        if (verdict or {}).get("status") != "ok":
            return done("step_failed")
        # Steps 12 and 13 run only for a verdict whose own `continue` is true (CR5 on #147: after step 11, continue false skips them).
        investigation, number_check = agent_steps(verdict) if verdict.get("continue") is True else (None, None)
        note = call("change-note", {"server": server, "as_of": run["as_of"], "set": item, "gates": gates, "verdict": verdict,
                                    "investigation": investigation, "number_check": number_check})
        if (note or {}).get("status") != "ok":
            return done("step_failed")
        # The note step ends the claim itself (CR3): the run key and the number of the claim, and no engine call between.
        written = call("change-review-write-note", {"server": server, "change_key": key, "note": note["note"],
                                                    "markdown": note["markdown"], "ledger_run_key": run["run_key"],
                                                    "attempts": (claim or {}).get("attempts")})
        if (written or {}).get("outcome") == "ledger_failed":
            run["message"] = "; ".join(written.get("reasons") or [])
            done("ledger_failed")
            return False
        if (written or {}).get("continue") is True:
            return done(written["outcome"])
        return done((written or {}).get("outcome") or "step_failed")

    def run_window(s):
        r = s.get("request") or {}
        body = {**{k: r[k] for k in ("window_end",) if k in r}, "trigger": trigger_of(r), "execution_id": thread_id, "engine": ENGINE}
        window = call("change-review-run-window", body)
        run = {"run_key": None, "outcome": None, "run_status": None}
        if not (window or {}).get("continue"):
            run["outcome"] = (window or {}).get("outcome") or "step_failed"
            return {"run": run, "window_failed": True}
        run.update(run_key=window["ledger_run_key"], as_of=window["as_of"], hours=window["window_hours"],
                   started_by=window["started_by"], scheduled_for=window.get("scheduled_for"))
        return {"run": run, "window_failed": False, "listed": [], "index": 0, "pending": [], "at": 0, "servers": [], "sets": [],
                "skipped": [], "outcomes": [], "stop": None, "started": False, "abort": False, "ended": False}

    def list_servers(s):
        t = copy.deepcopy(dict(s))
        listing = lite("list_servers", {})
        listed = call("morning-check-list-servers", {"list": listing})
        if not (listed or {}).get("continue"):
            word = "no_server" if (listed or {}).get("status") == "empty" else "step_failed"
            t["run"]["outcome"] = word
            t["stop"] = {"step": "morning-check-list-servers", "status": (listed or {}).get("status") or "error", "outcome": word}
            # A server list that failed starts the run, so the ledger holds a failed row; an empty list leaves none (CR2, CR2c).
            if failed_status(listed):
                start_run(t)
        else:
            t["listed"] = listed["servers"]
        return t

    def serve(s):
        t = copy.deepcopy(dict(s))
        server = t["listed"][t["index"]]["server"]
        t["index"] += 1
        t["pending"], t["at"] = [], 0
        t["ended"] = not serve_one(t, server)
        return t

    def review(s):
        t = copy.deepcopy(dict(s))
        entry = t["pending"][t["at"]]
        t["at"] += 1
        t["ended"] = not review_one(t, entry["server"], entry["item"])
        return t

    def run_report(s):
        """The run report, then the input of finish_run. A clean stop (R1) whose report went on is a success: its report is left
        out, as the driver leaves it."""
        t = copy.deepcopy(dict(s))
        run, stop = t["run"], t.get("stop")
        if not stop:
            run["outcome"] = t["outcomes"][-1] if t["outcomes"] else None
        answer = step("change-review-write-run-report", {
            "run_key": run["run_key"], "as_of": run["as_of"], "outcome": stop["outcome"] if stop else None,
            "servers": t["servers"], "sets": [{k: v for k, v in x.items() if k != "attempts"} for x in t["sets"]],
            "skipped": t["skipped"]})
        report = {"exit_code": answer.get("exit_code") if isinstance(answer, dict) else None, "output": output_of(answer)}
        if stop and ledger_step.report_went_on(report):
            report = None
        t["finish_input"] = {"stop": stop, "report": report, "outcomes": None if stop else list(t["outcomes"])}
        return t

    def finish_run(s):
        t = copy.deepcopy(dict(s))
        f = t["finish_input"]
        word = cr_ledger.run_end(f["stop"], f["report"], f["outcomes"])
        refused = cr_ledger.after_finish_run(ledger(t, "finish_run", run_status=word))
        if refused:
            t["run"]["outcome"] = refused[2]  # the run row is not known to have ended: no run status is recorded
            t["run"]["message"] = f"finish_run {word} was not answered ok, so the run status is not recorded"
        else:
            t["run"]["run_status"] = word
        return t

    def after_work(s):
        """The next node after a server or a set: the next set of the server, the next server, or the run report."""
        if s.get("abort"):
            return END  # start_run stopped the run (no row, or already succeeded): no run report, no finish_run
        if s.get("ended"):
            return "run_report"
        if s["at"] < len(s["pending"]):
            return "review"
        if s["index"] < len(s["listed"]):
            return "serve"
        return "run_report"

    g = StateGraph(State)
    for name, node in (("run_window", run_window), ("list_servers", list_servers), ("serve", serve), ("review", review),
                       ("run_report", run_report), ("finish_run", finish_run)):
        g.add_node(name, node)
    g.add_edge(START, "run_window")
    g.add_conditional_edges("run_window", lambda s: END if s.get("window_failed") else "list_servers", ["list_servers", END])
    g.add_conditional_edges("list_servers", lambda s: "run_report" if s.get("stop") and not s.get("abort") else after_work(s),
                            ["serve", "run_report", "review", END])
    g.add_conditional_edges("serve", after_work, ["review", "serve", "run_report", END])
    g.add_conditional_edges("review", after_work, ["review", "serve", "run_report", END])
    g.add_conditional_edges("run_report", lambda s: "finish_run" if s.get("started") else END, ["finish_run", END])
    g.add_edge("finish_run", END)
    return g


def run_end(values):
    """The end of a run that the graph finished: {outcome, run_status, run_key} and the message of a refused ledger call."""
    run = (values or {}).get("run") or {}
    end = {"outcome": run.get("outcome"), "run_status": run.get("run_status"), "run_key": run.get("run_key")}
    if "message" in run:
        end["message"] = run["message"]
    return end


def main(argv=None, build=None):
    """The command line: `run` only."""
    build = build or build_graph
    if not mc.tracing_off():
        print(json.dumps({"stopped": "Not run: LangSmith tracing is still on after the engine turned it off"}))
        return 1
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("command", choices=["run"])
    p.add_argument("--checkpoints", required=True, help="the SQLite file that holds the checkpoints")
    p.add_argument("--thread", required=True, help="the id of the run, the execution id of its ledger run key")
    p.add_argument("--runner", default="http://127.0.0.1:5199")
    p.add_argument("--key-file", default="~/.step-runner/key")
    p.add_argument("--steps", default=str(ROOT / "engines" / "step-runner" / "steps.json"))
    p.add_argument("--lite-replay", help="Lite's answers from a file, in place of --lite-url")
    p.add_argument("--lite-url", help="Lite's MCP address (Streamable HTTP); the token is LITE_MCP_TOKEN")
    p.add_argument("--request", help="a JSON file with window_end and trigger (schedule or webhook; webhook when it has none)")
    a = p.parse_args(argv)
    if a.lite_url and a.lite_replay:
        p.error("give --lite-url or --lite-replay, not both")
    if not (a.lite_url or a.lite_replay):
        p.error("give --lite-url or --lite-replay")
    # #271: the same refusal as morning_check.main (one rule, mc.inside_repo): the checkpoint file of a change review night
    # can hold an answer that must stay out of a commit, so a path inside the repository is refused before the checkpoint
    # file is opened and before any file is made.
    if mc.inside_repo(a.checkpoints):
        print(json.dumps({"stopped": mc.IN_REPO_STOP}))
        return 1
    refused = mc.lite_token_refused(os.environ.get("LITE_MCP_TOKEN", "")) if a.lite_url else None
    if refused:
        print(json.dumps({"stopped": refused}))
        return 1
    try:
        lite = mc.LiteMCP(a.lite_url, os.environ.get("LITE_MCP_TOKEN", "")) if a.lite_url else mc.LiteReplay(a.lite_replay)
    except (OSError, ValueError, RecursionError) as e:
        print(json.dumps({"stopped": f"--lite-replay not read: {type(e).__name__}"}))
        return 1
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
        graph = build(runner, lite, a.thread).compile(checkpointer=mc.WrittenLastSaver(conn))
        config = run_config(a.thread)
        snap = graph.get_state(config)
        if snap.next or snap.created_at is not None:
            print(json.dumps({"stopped": "Not run: the thread has a checkpoint already, and the change review has no resume; "
                                         "a new run needs a new --thread"}))
            return 1
        request, bad = mc.json_object_file(a.request, "--request") if a.request else ({}, None)
        if bad:
            print(json.dumps({"stopped": bad}))
            return 1
        graph.invoke({"request": request}, config, durability="sync")
        end = run_end(graph.get_state(config).values)
    print(json.dumps(end))
    return 0 if end["outcome"] not in RUN_ENDS and end["run_status"] in (None, "succeeded") else 1


def main_or_stopped(argv=None, **graph):
    """main, with an error of the SQLite file (locked, read-only, not a database) as a `stopped` line and exit 1."""
    try:
        return main(argv, **graph)
    except sqlite3.Error as e:
        print(json.dumps({"stopped": f"Checkpoint file error: {type(e).__name__}: {e}"}))
        return 1


if __name__ == "__main__":
    sys.exit(main_or_stopped())
