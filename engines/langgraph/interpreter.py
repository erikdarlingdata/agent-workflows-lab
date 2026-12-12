"""The morning check as a LangGraph graph built at start from a workflow file (schema 1, components/workflow-spec).

The file is checked with components/workflow-spec/check_workflow.py first: a file the checker refuses is not run, and nor is
one this interpreter would read wrongly: an id that is an engine node or a state key (or starts with `_`), a
ledger.start_after step with on_false go_on or a `when`, or an `effect` inside a loop. The graph
has one node per entry of the file, named by the entry's id, so the checkpoint keys are the file's ids. A `for_each` is one
node with a self edge and one item per superstep; a retried item runs its whole `do` list again. The command line, the
runner and Lite calls, the checkpoint file checks, the approval wait and the listener are morning_check.py's, imported.

Run it from the root of the repository, with the command line of morning_check.py's main (run, resume, state) after --workflow:

    python engines/langgraph/interpreter.py --workflow workflows/morning-check.json run --checkpoints <file> --thread <id> ...

The run follows #148 (sections 2 to 5 and the rulings GW1 to GW37):
- a stop (`continue` false and `on_false` stop) ends its list. In `parts` before the ledger's start_run it ends the run; after
  it, the run goes to `report`, and a stop in `report` goes to finish_run. A stop in an item ends only that item. The run's
  stop is its first failure, else its first clean stop (GW23): a failure replaces a clean stop, and nothing replaces a failure.
- a stop of an entry with `on_false: end` (GW34, a `step` of `parts` only) goes straight to finish_run: the stop record is made as
  for any stop, the report is null and no entry of `report` runs. An `end` stop at an effect's around entry keeps GW31's finish_step.
- ledger.report_before_start true (GW37): a clean stop (status ok or empty, GW37b) with the default on_false at or before
  ledger.start_after goes to the `report` entries with no start_run and no finish_run, and the run ends with the stop record, exit 0
  (a failure in the report still exits 1). Any other status there (GW37a, GW37b) ends the run as before: no report, no ledger call, exit 1.
  `on_false: end` there still ends the run with no report. With the key false or left out, a stop
  there ends the run with no report, as before.
- start_run's decision is read (GW35): already_succeeded (the run key already ended as succeeded) ends the run right there, with no
  later entry and no finish_run, exit 0, and the stop `{step: start_run, status: ok, outcome: already_succeeded}`. started,
  restarted and resumed go on.
- a clean stop (`ok` or `empty`) exits 0 and prints `STOPPED <outcome>`; any other stop exits 1 and leaves the thread where a
  `run` with the same --thread picks it up: the stopped step runs again, after start_run (decision restarted) when the ledger
  run was finished as failed.
- a runner-made stop (`error`, `unavailable`, a 429, no output) has outcome null. `tries` tries again only a call that got no
  answer (Runner).
- every runner call goes through `measured` (GW2, GW2b of #212): the steps, the ledger's start_run and the pick-up's restart,
  finish_run (which carries the report), and the approval check and decide. A body over --max-body-bytes is not sent: the
  answer in its place is `error` with outcome `body_too_large`, and what follows is what follows any error answer of that call
  (a step stops; start_run, the restart and finish_run end the run; a check is not verified; decide answers error). A check
  that is not sent is no check that ran (GW28), and nor is a check that the runner refused with its 413 (GW29 of #243):
  decide gets the output of the last check that ran, as after the listener's 413 for a body over its cap. The rule is
  morning_check.py's (no_check in wait_for_approval).
- an `effect` entry (GW31) claims a key in the ledger around the entries named in its `around`: begin_step runs before the first,
  with the key (`prefix` and the value of `key`), the step name (`step_name`, else the step of the last), `stale_after_seconds`
  and `take_over_stale` (default 1). The decisions already_done and in_progress (and stale, as in_progress) stop the run with
  status ok and the outcome word of `stops`, and the around entries do not run. After the last around entry finish_step is
  sent `finished` when the run went on, `failed` when it stopped there with an outcome in `release_on`, and nothing for any
  other stop (the effect may have happened). A begin_step that is not answered, or a finish_step the ledger refuses, stops the
  run with status error and outcome ledger_failed, as the on-call driver does. A pick-up runs the claim again.
- `$now` is read once per step run, `$run_at` once per run and kept in the state with the SHA-256 of the file; a pick-up
  under another file is refused. `$run_key` is `<engine>:<execution_id>`, and --thread (the execution id) must be 1 to 40
  letters and digits (run_window.py) before any step.
"""

import argparse
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any, TypedDict

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import morning_check as mc  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402
from langgraph.types import Command  # noqa: E402

CHECKER = mc.ROOT / "components" / "workflow-spec" / "check_workflow.py"
# The reference of the trimmed form of a loop in `in` (#276), loaded from its file so that no folder joins sys.path.
_spec = importlib.util.spec_from_file_location("project_records", CHECKER.parent / "project_records.py")
project_records = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(project_records)
# The checker's reader of a workflow file, so that a file it accepts (a BOM, or UTF-16 from a PowerShell 5 redirect) is read here too.
_spec = importlib.util.spec_from_file_location("check_workflow", CHECKER)
check_workflow = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_workflow)
ENGINE = "langgraph"
EXECUTION_ID = re.compile(r"[A-Za-z0-9]{1,40}")  # run_window.py's rule for execution_id
MAX_BODY_BYTES = 6_000_000  # the runner's default max_body_bytes (step_runner.DEFAULT_MAX_BODY_BYTES)
CLEAN = ("ok", "empty")
TOO_LARGE = mc.TOO_LARGE
WAIT, DECIDE, START_RUN, FINISH_RUN, STOPPED = "wait_for_approval", "decide", "start_run", "finish_run", "stopped"
ENGINE_NODES = (WAIT, START_RUN, FINISH_RUN, STOPPED)
# The state keys of the graph that are not ids of the file: an id of the file may not be one, nor start with `_`.
STATE_KEYS = ("request", "stop", "answer", "resume_check", "call_check", "ran_out", "_run_at", "_workflow_sha256", "_start",
              "_started", "_finish", "_finished_failed", "_pickup", "_stopped_at")
MISSING = object()
# An effect (GW31) has two engine nodes beside its own: `_begin_<id>` runs before the first `around` entry, and the state key
# `_began_<id>` keeps what begin_step answered. An id of the file may not start with `_`, so neither can collide.
BEGIN, BEGAN = "_begin_", "_began_"
LEDGER_FAILED = "ledger_failed"  # the word of a stop at a ledger call that was refused, as the driver's engines/oncall/tests/flow_driver.py


def checked(path):
    """The file's bytes and document when the checker accepts it, else (None, None, the stop line)."""
    try:
        data = Path(path).read_bytes()
    except OSError as e:
        return None, None, f"Not run: the workflow file was not read ({type(e).__name__})"
    p = subprocess.run([sys.executable, str(CHECKER), str(path)], capture_output=True, text=True, timeout=120)
    try:
        said = json.loads(p.stdout)
    except ValueError:
        said = {}
    if p.returncode != 0 or said.get("continue") is not True:
        reasons = said.get("reasons") if isinstance(said.get("reasons"), list) else []
        return None, None, "Not run: the workflow file was refused by check_workflow.py: " + "; ".join(map(str, reasons))[:500]
    doc = json.loads(check_workflow.decode(data))
    taken = [e["id"] for e in walk_entries(doc) if e.get("id") in ENGINE_NODES]
    if taken:
        return None, None, f"Not run: the workflow file uses an id that is an engine node: {taken[0]}"
    taken = [e["id"] for e in walk_entries(doc) if e.get("id") in STATE_KEYS or str(e.get("id")).startswith("_")]
    if taken:
        return None, None, f"Not run: the workflow file uses an id that is a state key of the interpreter: {taken[0]}"
    start = next((e for e in doc["parts"] if e.get("id") == doc["ledger"]["start_after"]), {})
    if start.get("on_false", "stop") != "stop" or "when" in start:
        return None, None, (f"Not run: ledger.start_after {start.get('id')} has on_false go_on or a when, and start_run runs "
                            "only after it continues")
    taken = [i["id"] for e in walk_entries(doc) for i in (e.get("do") or []) if "effect" in i]
    if taken:
        return None, None, f"Not run: {taken[0]} is an effect inside a loop, and the interpreter runs effects in parts, report and approval.then only"
    return data, doc, None


def walk_entries(doc):
    for section in (doc.get("parts") or [], doc.get("report") or [], (doc.get("approval") or {}).get("then") or []):
        for e in section:
            yield e
            yield from e.get("do") or []


def stop_of(eid, answer):
    """The stop record {step, status, outcome}: the outcome is the step's own (output.outcome), null for a runner-made stop
    (no output), and body_too_large for a body that was not sent."""
    answer = answer if isinstance(answer, dict) else {}
    status = answer.get("status") if answer.get("status") in mc.STATUS_WORDS else "error"
    o = answer.get("output")
    if isinstance(o, dict):
        outcome = o.get("outcome") if isinstance(o.get("outcome"), str) else None
    else:
        outcome = TOO_LARGE if answer.get("outcome") == TOO_LARGE else None
    return {"step": eid, "status": status, "outcome": outcome}


def build_from(doc, sha, max_body_bytes):
    """The graph builder for mc.main: (step, lite, thread_id, resume_base) -> StateGraph of the file."""
    parts, report = list(doc["parts"]), list(doc["report"])
    approval = doc.get("approval")
    then = list(approval["then"]) if approval else []
    ledger = doc["ledger"]
    workflow = doc["workflow"]
    loops = {e["id"] for e in walk_entries(doc) if "for_each" in e}
    # GW31: the effect entries (never inside a loop: `checked` refuses that), the effect that each around entry belongs to, the
    # effect whose claim starts before each first around entry, and where a pick-up of a stop at one of them goes: the claim.
    effects = {e["id"]: e for e in parts + report + then if "effect" in e}
    around_of = {a: eid for eid, e in effects.items() for a in e["effect"]["around"]}
    claim_before = {e["effect"]["around"][0]: eid for eid, e in effects.items()}
    resume_at = {**{a: BEGIN + eid for a, eid in around_of.items()}, **{eid: BEGIN + eid for eid in effects}}

    def with_claims(ids):
        """The node ids of a list, with each effect's begin node before its first around entry."""
        return [n for i in ids for n in ([BEGIN + claim_before[i], i] if i in claim_before else [i])]

    def build(step, lite, thread_id, resume_base=None):
        resume_url = mc.resume_link(resume_base or mc.RESUME_BASE, thread_id)

        def resolve(path, s, local, now):
            if path.startswith("$run."):
                r = s.get("request") or {}
                return r[path[5:]] if isinstance(r, dict) and path[5:] in r else MISSING
            if path.startswith("$"):
                return {"$engine": ENGINE, "$execution_id": thread_id, "$run_key": f"{ENGINE}:{thread_id}",
                        "$run_at": s.get("_run_at"), "$now": now, "$resume_url": resume_url}.get(path, MISSING)
            head, *fields = path.split(".")
            value = local[head] if head in local else s.get(head)  # an id that did not run answers null
            for f in fields:
                if not (isinstance(value, dict) and f in value):
                    return MISSING
                value = value[f]
            return value

        def body_of(entry, s, local, now):
            given = entry.get("in")
            if given is None:
                return {}
            if isinstance(given, str):
                value = resolve(given, s, local, now)
                return {} if value is MISSING else value
            body = {}
            for key, value in given.items():
                if isinstance(value, dict) and "path" in value:
                    # The trimmed form of a loop (#276): the records the path gives, those that match where, cut by keep and drop.
                    # project() copies, so the state's records are never changed. An unresolved path leaves the key out, as a
                    # plain path does. An `equals` that does not resolve is None, which keeps no record.
                    records = resolve(value["path"], s, local, now)
                    where = value.get("where")
                    if where is not None:
                        equals = resolve(where["equals"], s, local, now)
                        where = (where["field"].split("."), None if equals is MISSING else equals)
                    if records is not MISSING:
                        body[key] = project_records.project(records, value.get("keep"), value.get("drop"), where)
                elif isinstance(value, dict):
                    body[key] = value["value"]
                else:
                    value = resolve(value, s, local, now)
                    if value is not MISSING:  # an unresolved path leaves its key out
                        body[key] = value
            return body

        def measured(name, body, tries=1):
            """Every runner call of the graph: a body over max_body_bytes is not sent, and the answer in its place is a runner
            error with outcome body_too_large (the bytes are the ones Runner posts)."""
            size = len(json.dumps(body).encode("utf-8"))
            if size > max_body_bytes:
                return {"status": "error", "continue": False, "outcome": TOO_LARGE,
                        "error": f"{name}: a body of {size} bytes is over max_body_bytes ({max_body_bytes}): not sent"}
            return step(name, body, tries=tries)

        def call(entry, s, local):
            """One entry's answer: the tool's, or the runner's for a step (through measured)."""
            now = mc.now_utc()  # once per step run (GW7)
            body = body_of(entry, s, local, now)
            if "tool" in entry:
                return lite(entry["tool"], body)
            return measured(entry["step"], body, tries=entry.get("tries", 1))

        def skipped(entry, s, local):
            when = entry.get("when")
            if when is None:
                return False
            value = local[when] if when in local else s.get(when)
            return not (isinstance(value, dict) and mc.goes_on(value))  # a step that was skipped answers null

        def stops(entry, answer):
            return "step" in entry and entry.get("on_false", "stop") in ("stop", "end") and not mc.goes_on(answer)

        def ends_run(s):
            """GW34: the run's stop was made by an entry with on_false end, so the run goes straight to finish_run."""
            at = (s.get("stop") or {}).get("step")
            return at in entries and entries[at].get("on_false") == "end"

        def at_start(s, key):
            """ledger.run_key, ledger.scheduled_for or ledger.started_by, read at start_after (GW21): null when the file
            leaves the key out or its path gives nothing."""
            value = resolve(ledger[key], s, {}, None) if key in ledger else None
            return None if value is MISSING else value

        def ledger_start(s):
            return measured(ledger["step"], {"call": "start_run", "run_key": at_start(s, "run_key"), "workflow_name": workflow,
                                             "scheduled_for": at_start(s, "scheduled_for"),
                                             "started_by": at_start(s, "started_by")})

        def guarded(fn):
            """Every node: a pick-up under another file is refused before any call; the state keeps the file's SHA-256 and
            the run's $run_at."""
            def node(s):
                if not EXECUTION_ID.fullmatch(thread_id):
                    raise mc.StepStopped("Not run: --thread is the execution id of $run_key and must be 1 to 40 letters and "
                                         "digits (run_window.py)")
                kept = s.get("_workflow_sha256")
                if kept is not None and kept != sha:
                    raise mc.StepStopped("Not picked up: the thread ran under another workflow file (SHA-256 differs)")
                run_at = s.get("_run_at") or mc.now_utc()
                s = {**s, "_run_at": run_at}
                out = fn(s)
                keep = {"_workflow_sha256": sha, "_run_at": run_at}
                if isinstance(out, Command):
                    return Command(goto=out.goto, update={**keep, **(out.update or {})})
                return {**keep, **(out or {})}
            return node

        def first_stop(s, this):
            """The run's stop is its first failure, else its first clean stop (GW23); the stop this one makes, or the one kept."""
            kept = s.get("stop")
            return this if kept is None or (kept.get("status") in CLEAN and this["status"] not in CLEAN) else kept

        def entry_node(entry):
            def run(s):
                around = around_of.get(entry["id"])
                # an entry of an effect that `when` skipped is skipped with it, and a stop here never reaches begin_step's claim
                if skipped(entry, s, {}) or (around is not None and (s.get(BEGAN + around) or {}).get("skipped")):
                    return {entry["id"]: None, "_stopped_at": None}
                answer = call(entry, s, {})
                new = {entry["id"]: answer, "_stopped_at": None}
                if stops(entry, answer):
                    new["_stopped_at"] = entry["id"]  # the router reads _stopped_at
                    new["stop"] = first_stop(s, stop_of(entry["id"], answer))
                return new
            return run

        def ledger_body(s, call_name, **more):
            run_key = resolve(ledger["run_key"], s, {}, None)
            return {"call": call_name, **more, "run_key": None if run_key is MISSING else run_key}

        def begin_node(eid):
            """begin_step before the first around entry (GW31). The bodies are the on-call driver's: step_name, effect_key,
            stale_after_seconds and take_over_stale, then the run_key."""
            entry = effects[eid]
            spec = entry["effect"]

            def run(s):
                if skipped(entry, s, {}):
                    return {BEGAN + eid: {"skipped": True}, eid: None, "_stopped_at": None}
                value = resolve(spec["key"], s, {}, mc.now_utc())
                key = spec.get("prefix", "") + value if isinstance(value, str) else None  # a value that is no text is refused by the ledger
                answer = measured(ledger["step"], ledger_body(
                    s, "begin_step", step_name=spec.get("step_name") or entries[spec["around"][-1]]["step"], effect_key=key,
                    stale_after_seconds=spec["stale_after_seconds"], take_over_stale=spec.get("take_over_stale", 1)))
                output = answer.get("output") if isinstance(answer.get("output"), dict) else {}
                if mc.goes_on(answer):
                    return {BEGAN + eid: {"key": key, "attempt": output.get("attempts")}, eid: answer, "_stopped_at": None}
                # `stale` (a claim past its limit that is not taken over) is held by another run, as in_progress is
                decision = {"already_done": "already_done", "in_progress": "in_progress", "stale": "in_progress"}.get(
                    output.get("decision") if output.get("status") == "ok" else None)
                this = ({"step": eid, "status": "ok", "outcome": spec["stops"][decision]} if decision is not None
                        else {"step": eid, "status": "error", "outcome": LEDGER_FAILED})
                return {BEGAN + eid: {"stopped": True}, eid: answer, "_stopped_at": BEGIN + eid, "stop": first_stop(s, this)}
            return run

        def effect_node(eid):
            """finish_step after the last around entry (GW31): finished when the run went on, failed when it stopped at an around
            entry with an outcome in release_on, and no call for any other stop (the effect may have happened)."""
            spec = effects[eid]["effect"]

            def run(s):
                began = s.get(BEGAN + eid) or {}
                if began.get("skipped"):
                    return {eid: None, "_stopped_at": None}
                at = next((a for a in spec["around"] if s.get(a) is not None and stops(entries[a], s[a])), None)
                released = at is not None and stop_of(at, s[at])["outcome"] in spec.get("release_on", [])
                if at is not None and not released:
                    return {eid: s[at], "_stopped_at": eid}  # the stop of the around entry is in the state already
                answer = measured(ledger["step"], ledger_body(
                    s, "finish_step", effect_key=began["key"], attempt=began["attempt"],
                    step_status="failed" if released else "finished"))
                if not mc.goes_on(answer):
                    # the driver's finish_the_step: the run ends failed with ledger_failed, and the key stays begun
                    return {eid: answer, "_stopped_at": eid, "stop": {"step": eid, "status": "error", "outcome": LEDGER_FAILED}}
                return {eid: answer, "_stopped_at": None if at is None else eid}
            return run

        def loop_node(entry):
            eid, name = entry["id"], entry["as"]

            def run(s):
                records = list(s.get("_loop_" + eid) or [])
                if skipped(entry, s, {}):
                    return {eid: {} if "key" in entry else [], "_loop_" + eid: [], "_items_" + eid: 0}
                items = resolve(entry["for_each"], s, {}, None)
                items = items if isinstance(items, list) else []
                if len(records) < len(items):
                    local = {name: items[len(records)]}
                    record = {name: local[name]}
                    for inner in entry["do"]:
                        record[inner["id"]] = None
                    for inner in entry["do"]:
                        if skipped(inner, s, local):
                            continue
                        answer = call(inner, s, local)
                        local[inner["id"]] = record[inner["id"]] = answer
                        if stops(inner, answer):
                            break  # a stop ends the item's list, never the loop
                    records.append(record)
                return {eid: shaped(entry, records, s), "_loop_" + eid: records, "_items_" + eid: len(items)}
            return run

        def shaped(entry, records, s):
            values = [r.get(entry["collect"]) for r in records] if "collect" in entry else records
            if "key" not in entry:
                return values
            keyed = {}
            for r, v in zip(records, values):
                k = resolve(entry["key"], s, {entry["as"]: r[entry["as"]]}, None)
                keyed[k if isinstance(k, str) else json.dumps(None if k is MISSING else k)] = v
            return keyed

        def start_run(s):
            a = ledger_start(s)
            if not mc.goes_on(a):
                # GW35: a run key that already ended succeeded answers ok with continue false and the decision already_succeeded:
                # the work is done, so the run ends here with that outcome, no later entry and no finish_run, and exit 0
                o = a.get("output") if isinstance(a, dict) and isinstance(a.get("output"), dict) else {}
                if a.get("status") == "ok" and o.get("decision") == "already_succeeded":
                    return {"_start": a, "stop": {"step": START_RUN, "status": "ok", "outcome": "already_succeeded"}}
                raise mc.StepStopped(f"Ledger start failed: {json.dumps(a)[:500]}")
            return {"_start": a, "_started": True}

        report_step = ledger.get("report")  # GW22a: finish_run sends this step's whole answer, and no report with none

        def finish_run(s):
            stop = s.get("stop")
            run_key = resolve(ledger["run_key"], s, {}, None)
            f = measured(ledger["step"], {"call": "finish_run", "run_key": None if run_key is MISSING else run_key,
                                          "workflow_name": workflow, "stop": stop,
                                          "report": s.get(report_step) if isinstance(s.get(report_step), dict) else None})
            if not mc.goes_on(f):
                refused = f"Run not finished: {json.dumps(f)[:500]}"
                # #148 part 9: a run that had stopped first keeps why in the same line, in the words of `stopped`; a shared cause
                # such as a ledger database that is down fails both, and the ledger's refusal alone hid the stop
                why = (f". Stopped at {stop.get('step')}: {json.dumps(stop)}: {mc.step_stop_line(s.get(stop.get('step')))}"
                       if stop is not None else "")
                raise mc.StepStopped(refused + why)
            failed = stop is not None and stop.get("status") not in CLEAN
            return {"_finish": f, "_finished_failed": failed}

        def clean_stop_before_start(s):
            """GW37: the clean stop of a run that never started and went on to report, or None. A failure in report replaced it in
            `stop` (the first failure wins), so a pick-up reads it again from the answer of the entry that made it: the first
            step of parts that stopped with the default on_false and a clean status."""
            if not report_first or s.get("_started"):
                return None
            for entry in parts:
                answer = s.get(entry["id"])
                if ("step" in entry and entry.get("on_false", "stop") == "stop" and isinstance(answer, dict)
                        and not mc.goes_on(answer) and answer.get("status") in CLEAN):
                    return stop_of(entry["id"], answer)
            return None

        def stopped(s):
            """The end of a run that stopped with a failure: exit 1 here, and on a pick-up (`run` with the same thread) the
            stopped step again, after start_run when the ledger run was finished as failed. A run that stopped cleanly before
            it started and then failed in report gets that clean stop back, so the pick-up ends with its STOPPED line."""
            stop = s.get("stop") or {}
            if not s.get("_pickup"):
                raise mc.StepStopped(f"Stopped at {stop.get('step')}: {json.dumps(stop)}: "
                                     f"{mc.step_stop_line(s.get(stop.get('step')))}")
            new = {"stop": clean_stop_before_start(s), "_stopped_at": None, "_pickup": False}
            if s.get("_finished_failed"):
                a = ledger_start(s)
                if not mc.goes_on(a):
                    raise mc.StepStopped(f"Ledger restart failed: {json.dumps(a)[:500]}")
                new.update({"_start": a, "_finished_failed": False})
            return Command(goto=resume_at.get(stop.get("step"), stop.get("step")), update=new)  # an effect's claim is made again

        wait_for_approval, resume_checked, decide = mc.approval_nodes(
            measured, resume_url, after=approval["after"], check=approval["check"],
            decide_step=approval["decide"]) if approval else (None, None, None)

        def any_approval(s):
            if s.get("stop") is not None:
                return END if s["stop"].get("status") in CLEAN else STOPPED
            after = s.get(approval["after"]) if approval else None
            return WAIT if isinstance(after, dict) and mc.goes_on(after) else END

        # The order of the nodes: parts with start_run after start_after, report, finish_run; then, after the wait, decide and
        # the entries of `then`.
        first = [e["id"] for e in parts]
        first.insert(first.index(ledger["start_after"]) + 1, START_RUN)
        order = with_claims(first + [e["id"] for e in report]) + [FINISH_RUN]
        section = {e["id"]: "parts" for e in parts}
        section.update({e["id"]: "report" for e in report})
        section.update({e["id"]: "then" for e in then})
        section.update({BEGIN + eid: section[eid] for eid in effects})
        entries = {e["id"]: e for e in parts + report + then}
        after_stop_in_parts = with_claims([report[0]["id"]])[0] if report else FINISH_RUN

        # GW37: ledger.report_before_start true, and a report to run: a stop with the default on_false at or before start_after
        # runs the report entries with no start_run and no finish_run. With the key false or left out, nothing here applies.
        report_first = ledger.get("report_before_start") is True and bool(report)

        def never_started_ends(s):
            """GW37: the end of a run that never started: the stop record's outcome, exit 0 for a clean stop and 1 for a failure."""
            stop = s.get("stop")
            return STOPPED if stop is not None and stop.get("status") not in CLEAN else END

        def router(eid, nxt):
            def route(s):
                if s.get("_stopped_at") == eid:
                    if eid in around_of:
                        return around_of[eid]  # the effect's finish comes first (GW31), and its node routes the stop on
                    clean = (s.get("stop") or {}).get("status") in CLEAN
                    if section[eid] == "parts":
                        if not s.get("_started"):
                            if report_first and not ends_run(s) and (s.get("stop") or {}).get("status") in CLEAN:
                                # GW37: the report runs for a run that never started, after a stop that decided there is nothing
                                # to do. GW37b: a clean stop is ok or empty, as for the exit code. Any other status (a crash,
                                # an error, unavailable, precondition) ends the run as it did, with no report
                                return after_stop_in_parts  # no start_run and no finish_run
                            return END if clean else STOPPED  # a stop before start_run ends the run
                        if ends_run(s):
                            return FINISH_RUN  # GW34: an `end` stop skips the report part
                        return after_stop_in_parts
                    if section[eid] == "report":
                        return never_started_ends(s) if report_first and not s.get("_started") else FINISH_RUN
                    return END if clean else STOPPED
                if eid in loops and s.get("_items_" + eid, 0) > len(s.get("_loop_" + eid) or []):
                    return eid
                if nxt == FINISH_RUN and report_first and not s.get("_started"):
                    return never_started_ends(s)  # GW37: the last report entry of a run that never started ends the run
                return nxt
            return route

        keys = {k: Any for k in STATE_KEYS + (DECIDE,)}
        for e in walk_entries(doc):
            keys[e["id"]] = Any
            if "effect" in e:
                keys[BEGAN + e["id"]] = Any
            if "for_each" in e:
                keys["_loop_" + e["id"]] = Any
                keys["_items_" + e["id"]] = Any
        g = StateGraph(TypedDict("WorkflowState", keys, total=False))
        for eid, e in entries.items():
            g.add_node(eid, guarded(loop_node(e) if "for_each" in e else effect_node(eid) if eid in effects else entry_node(e)))
        for eid in effects:
            g.add_node(BEGIN + eid, guarded(begin_node(eid)))
        g.add_node(START_RUN, guarded(start_run))
        g.add_node(FINISH_RUN, guarded(finish_run))
        g.add_node(STOPPED, guarded(stopped))
        g.add_edge(START, order[0])
        for i, eid in enumerate(order[:-1]):
            nxt = order[i + 1]
            if eid == START_RUN:
                # GW35: an already_succeeded start_run set the run's stop, and the run ends there
                g.add_conditional_edges(eid, lambda s, nxt=nxt: END if (s.get("stop") or {}).get("step") == START_RUN else nxt,
                                        [nxt, END])
            else:
                g.add_conditional_edges(eid, router(eid, nxt), sorted({nxt, eid, END, STOPPED, FINISH_RUN, after_stop_in_parts}
                                                                       | ({around_of[eid]} if eid in around_of else set())))
        g.add_conditional_edges(FINISH_RUN, any_approval, [WAIT, END, STOPPED] if approval else [END, STOPPED])
        if approval:
            g.add_node(WAIT, guarded(wait_for_approval))
            g.add_node(DECIDE, guarded(decide))
            g.add_conditional_edges(WAIT, resume_checked, [DECIDE, WAIT])
            chain = [DECIDE] + with_claims([e["id"] for e in then]) + [END]
            g.add_edge(DECIDE, chain[1])
            for i, eid in enumerate(chain[1:-1], 1):
                g.add_conditional_edges(eid, router(eid, chain[i + 1]),
                                        sorted({chain[i + 1], eid, END, STOPPED} | ({around_of[eid]} if eid in around_of else set()), key=str))
        return g

    return build


def pick_up_of(doc):
    """interpreter.py's pick-up: a run that stopped with a failure waits at `stopped`, which runs its stopped step again. A
    stopped step of `then` comes after the wait, so the link is checked first."""
    then_ids = {e["id"] for e in ((doc.get("approval") or {}).get("then") or [])} | {DECIDE}

    def pick_up(graph, config, a):
        snap = graph.get_state(config)
        values = snap.values or {}
        at = set(snap.next) | {((values.get("stop") or {}).get("step"))}
        after = (doc.get("approval") or {}).get("after")
        if at & then_ids and after:
            stop = mc.link_refused(urllib.parse.urlsplit(mc.resume_link(a.resume_url, a.thread)),
                                   [(values.get(after) or {}).get("output")], a.thread, "run")
            if stop:
                return f"Not picked up: {stop}"
        if tuple(snap.next) == (STOPPED,):
            graph.update_state(config, {"_pickup": True})
        return None
    return pick_up


def print_next_and_interrupts(graph, config):
    """The last line after a run that raised no stop: the next nodes and the interrupts. Returns the exit code."""
    snap = graph.get_state(config)
    print(json.dumps({"next": list(snap.next), "interrupts": [i.value for i in snap.interrupts]}))
    return 0


def ended(graph, config):
    """A clean stop exits 0 with the line `STOPPED <outcome>`; a run with no stop prints the next nodes and the interrupts."""
    stop = (graph.get_state(config).values or {}).get("stop")
    if stop is not None and stop.get("status") in CLEAN:
        print(f"STOPPED {stop.get('outcome') if isinstance(stop.get('outcome'), str) else json.dumps(stop.get('outcome'))}")
        return 0
    return print_next_and_interrupts(graph, config)


def main(argv=None):
    pre = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    pre.add_argument("--workflow", required=True, help="the workflow file (schema 1)")
    pre.add_argument("--max-body-bytes", type=int, default=MAX_BODY_BYTES,
                     help="the runner config's max_body_bytes: a body over it, of any runner call, is not sent and "
                          "answers error with outcome body_too_large")
    a, _ = pre.parse_known_args(argv)
    rest = list(sys.argv[1:] if argv is None else argv)
    for flag in ("--workflow", "--max-body-bytes"):
        for i, word in enumerate(rest):
            if word == flag and i + 1 < len(rest):
                del rest[i:i + 2]
                break
            if word.startswith(flag + "="):
                del rest[i]
                break
    data, doc, refused = checked(a.workflow)
    if refused:
        print(json.dumps({"stopped": refused}))
        return 1
    sha = hashlib.sha256(data).hexdigest()
    after = (doc.get("approval") or {}).get("after", "approvals")
    return mc.main_or_stopped(rest, build=build_from(doc, sha, a.max_body_bytes), pick_up=pick_up_of(doc), ended=ended, after=after)


if __name__ == "__main__":
    sys.exit(main())
