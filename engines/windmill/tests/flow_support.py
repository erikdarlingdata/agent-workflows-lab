"""What the files of the Windmill flow test share (#720): the data of the wiring, the checks and their plants, and the fake servers.

The cases are in test_morning_check_flow*.py. This file holds no case of its own, and it is not run on its own.

To add a plant of the checks of push.py, append one tuple to PUSH_PLANTS. Nothing else changes: the three files
test_morning_check_flow_push_plants_1.py to _3.py each run the plants whose index in PUSH_PLANTS has the remainder k - 1 for the k in
their name (PUSH_PLANTS[k - 1::PLANT_PARTS], by plants_of_part), so a new plant falls into a part by its place in the list, and the
parts stay within one plant of each other in size. A plant of the status of List servers goes in LIST_STATUS_PLANTS, which has a
file of its own. If the parts grow long on Windows, raise PLANT_PARTS and add one test_morning_check_flow_push_plants_<k>.py (a copy
of the last one, with its number in the name and in the class), then add the file to WINDOWS_SET in tools/ci_select.py and a weight
in tools/ci_weights.json. test_morning_check_flow.py fails when the plants files are not the parts 1 to PLANT_PARTS, each once, and
tools/test_ci_select.py fails when a file of the flow test is not in WINDOWS_SET.
"""

import base64
import contextlib
import copy
import gc
import html
import importlib.util
import io
import json
import os
import random
import re
import shutil
import signal
import socket
import socketserver
import ssl
import string
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True  # the scripts that the tests load leave no __pycache__ in the folders of the wiring


HERE = Path(__file__).resolve().parent


ROOT = HERE.parents[2]


WINDMILL = ROOT / "engines" / "windmill"


FLOW_DIR = WINDMILL / "f" / "lab" / "morning_check.flow"


FLOW = json.loads((FLOW_DIR / "flow.json").read_text(encoding="utf-8"))


N8N = json.loads((ROOT / "engines" / "n8n" / "workflows" / "morning-check.json").read_bytes().decode("utf-8"))


N8N_NODES = {n["name"]: n for n in N8N["nodes"]}


STEPS = {s["name"]: s for s in json.loads((ROOT / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]}


CONFIG = json.loads((ROOT / "engines" / "morning-check" / "config.json").read_text(encoding="utf-8"))


sys.path.insert(0, str(ROOT / "engines" / "morning-check" / "tests"))


import clock_behind  # noqa: E402  (the real decide step with its clock behind the engine's, #576)


HTTP = "n8n-nodes-base.httpRequest"


MCP = "@n8n/n8n-nodes-langchain.mcpClient"


IF = "n8n-nodes-base.if"


SET = "n8n-nodes-base.set"


STOP = "n8n-nodes-base.stopAndError"


LOOP = "n8n-nodes-base.splitInBatches"


AGGREGATE = "n8n-nodes-base.aggregate"


# Each n8n node and the Windmill module that does its work. "<id>:end" is the result of a branch or a loop as a whole, which
# is what an n8n Aggregate node gives: Windmill hands the next step the list of the loop, or the result of the branch that ran.
# None: no module of its own, for the reason in N8N_ONLY.
N8N_TO_WINDMILL = {
    "Every day at 07:00 UTC": None, "Run by webhook": None, "Trigger, schedule": None, "Trigger, webhook": None,
    "Run window": "run_window", "Window set?": "window_set", "Run window failed": "run_window_failed", "Settings": "settings",
    "Start run": "start_run", "Run started?": "run_started", "Ledger start failed": "ledger_start_failed",
    "List servers": "list_servers", "Servers listed?": "servers_listed", "List servers failed": "list_servers_failed",
    "Servers": "server_rows", "Server rows": "server_rows", "One row per collector": "collector_rows",
    "Loop over collectors": "loop_collectors", "Read schedules": "read_schedules", "Read collection log": "read_collection_log",
    "Log record": "log_record", "Group reads by server": "group_reads", "Loop over servers": "loop_servers",
    "Map to gate input": "map_to_gate_input", "Gate": "gate", "Gate result": "gate_result", "Gate passed?": "gate_passed",
    "Read blocking": "read_blocking", "Read deadlocks": "read_deadlocks", "Read Query Store": "read_query_store",
    "Read server config": "read_server_config", "Read Query Store health": "read_query_store_health",
    "Server record": "server_record", "Server record, gate stopped": "server_record_gate_stopped",
    "All servers": "servers_listed:end", "Build findings": "build_findings", "Any finding?": "any_finding",
    "Findings": "loop_findings", "Loop over findings": "loop_findings", "Investigate": "investigate", "Check input": "check_input",
    "Number check possible?": "number_check_possible", "Number check": "number_check", "Record, checked": "record_checked",
    "Record, not checked": "record_not_checked", "All investigations": "loop_findings:end", "No investigations": "no_investigations",
    "Investigations list": "investigations_list", "Variants input": "variants_input", "Any variants input?": "any_variants_input",
    "Each variants input": "loop_variants", "Loop over variants inputs": "loop_variants", "Query variants": "query_variants",
    "Query variants check": "query_variants_check", "Variants check record": "variants_check_record",
    "All variants checks": "loop_variants:end", "Variants checks": "variants_checks", "Build approvals": "build_approvals",
    "Finding history": "finding_history", "Write report": "write_report", "Report written?": "report_written",
    "Report path": "report_path", "Report not written": "report_not_written", "Finish run": "finish_run",
    "Run finished?": "run_finished_check", "Run finished": "run_finished", "Run not finished": "run_not_finished",
    "Finish run, failed": "finish_run_failed", "Any approval?": "any_approval", "No approval to wait for": "no_approval_to_wait_for",
    "Wait state": "wait_loop", "Wait for approval": "wait_for_approval", "Answer came?": None, "Check resume": "check_resume",
    "Check resume, checked?": "check_resume", "Check resume, checked": "check_resume", "Resume?": "wait_end", "Answer the approver, accepted": None, "Answer the approver, refused": None,
    "Decide input, signed": "decide_input", "Decide input, no answer": "decide_input", "Decide": "decide", "Any approved?": "any_approved",
    "Each approved": "loop_approved", "Loop over approved": "loop_approved", "Fix test": "fix_test", "Fix test record": "fix_test_record",
    "All fix tests": "loop_approved:end", "Fix tests": "fix_tests", "Write fix results": "write_fix_results",
    "Fixes written?": "fixes_written_check", "Fixes written": "fixes_written", "Fixes not written": "fixes_not_written",
}


# The n8n nodes with no module of their own, and why.
N8N_ONLY = {
    "Every day at 07:00 UTC": "the schedule file f/lab/morning_check_daily.schedule.json is the trigger",
    "Run by webhook": "a call of the flow is the webhook",
    "Trigger, schedule": "the flow input trigger is the constant of this step (schedule_problems)",
    "Trigger, webhook": "the default of the flow input trigger is webhook, the constant of this step (schedule_problems). n8n "
                        "writes webhook over the body, but a call of the Windmill flow can set trigger to schedule",
    "Answer came?": "n8n's Wait has one output for a call and for its end, so this If tells them apart by headers. A CE wait that the "
                    "cancel or the timeout ended gives the step after it an error object with no token: check_resume refuses it, "
                    "wait_end gives answered and came_in false, and at wait_until the loop ends with no claims, as n8n's no-answer "
                    "input gives none. Decide input takes resume_check only from a round with came_in and checked true (ResumeCheck)",
    "Answer the approver, accepted": "n8n answers the approver 200 here. CE answers 201 to every call of the link before any step runs, "
                                     "so the flow cannot answer the approver",
    "Answer the approver, refused": "n8n answers the approver 403 here, with the status and reasons of check-resume. CE answers 201 to "
                                    "every call before any step runs, so wait_end keeps the same status and reasons for the run "
                                    "(resume_loop_problems), and the approval file names the new link",
}


# The modules that only Windmill has, and why.
WINDMILL_ONLY = {
    "engine_run": "gives the id of the run and the resume link of this run, which n8n has as $execution.id and $execution.resumeUrl",
    "no_variants_records": "the empty list of the false way of Any variants input?, which n8n gets from an If output with no items",
    "no_fix_tests": "the empty list of the false way of Any approved?, which n8n gets from an If output with no items",
    "answer": "holds the body of the call that ended the wait, which CE gives only to the step right after the wait. n8n reads the call "
              "from the output of its Wait",
}


# The n8n nodes whose work a module of another kind does in Windmill, and why. Their place is checked, and resume_loop_problems
# pins what the module does.
OTHER_KIND = {
    "Wait state": "n8n goes back into the Wait through this Set step, which keeps one field so that a Wait that ran out has no "
                  "headers. Windmill goes back with the while loop wait_loop, and only answer reads what the wait got",
    "Check resume, checked?": "n8n sends a check refused for its size around the NoOp Check resume, checked, so the last run of "
                              "that NoOp is the last check that ran (GW28 and GW29 of #243). Windmill keeps every answer in "
                              "check_resume, and wait_end gives its round checked false, so decide_input passes it by (ResumeCheck)",
    "Resume?": "a CE while loop ends on the stop_after_if of its last step, so wait_end ends the loop when check-resume says resume. "
               "The false way is the next round, or the end with no claims once wait_until has passed. n8n's false way goes back "
               "into the Wait, which ends at wait_until and then goes to the no-answer input",
}


# n8n goes back into the Wait through a cycle of the graph from this node, and not through a Loop node. Each step of the cycle
# is inside the Windmill loop that the node maps to.
N8N_CYCLES = ("Wait state",)


# What n8n's own values are in the Windmill flow. Anything else that starts with $ is n8n syntax that the flow cannot run.
ENGINE_VALUES = {
    "String($execution.id)": "results.engine_run.execution_id",
    "$execution.resumeUrl": "results.engine_run.resume_url",
    "$now.toUTC().toFormat(\"yyyy-MM-dd'T'HH:mm:ss'Z'\")": "new Date().toISOString().replace(/\\.\\d+Z$/, 'Z')",
}


# The values that a Set step or a branch writes in its own words in Windmill, and why they differ from the n8n text.
SET_VALUE_EXCEPTIONS = {
    ("Decide input, signed", "requests"): "the requests of the last wait, whose link the token names (CE makes a new link for each wait)",
    ("Decide input, signed", "jwt_payload"): "the claims that check_resume verified, from the last round of the loop (resume_loop_problems)",
    ("Decide input, signed", "authorization"): "Bearer and the token of the body that check_resume verified, as CE passes no header",
    ("Decide input, no answer", "requests"): "the requests of the last wait: one module gives decide its input on both ways of n8n",
    ("Decide input, no answer", "jwt_payload"): "the jwt_payload of the last round, null unless check_resume said resume",
    ("Decide input, no answer", "authorization"): "the authorization of the last round, null unless check_resume said resume",
    ("Decide input, no answer", "wait_ran_out"): "whether the loop ended at wait_until with no counted answer (deadline_passed of the last "
                                                 "round). n8n's value is whether its Wait ran, which Windmill has no step for (#576)",
    ("Decide input, no answer", "resume_check"): "the check of the last round in which a call came in and its check ran "
                                                 "(ResumeCheck). n8n runs Check "
                                                 "resume only on a call, so its last run is that check. Windmill runs check_resume "
                                                 "in every round, also after the cancel of the deadline job or the timeout, and with "
                                                 "a setup problem that check says precondition before it reads a token (#426)",
}


# The resume_check of decide: the check of the last round in which a call came in (came_in of wait_end) and its check ran
# (checked of wait_end), or null. n8n's "Decide input, no answer" reads the last run of Check resume, which runs only on a
# call. The check of the last round is not that: the deadline job ends the last wait with its cancel, check_resume runs on
# that round too, and with a setup problem it says precondition before it reads a token (#426, the trap of the wake at the
# end of the LangGraph wait). An answer refused for its size never got a check, so it leaves the check before it (GW28).
LAST_CALL_CHECK = "results.wait_loop.filter((r) => r.came_in === true && r.checked === true).at(-1)?.resume_check ?? null"


# The fields that a Windmill Set step gives and the n8n Set step does not, why, and the value that Windmill gives.
# Whether the wait ran out (#576): the last round did not resume the run and its deadline had passed. Only the engine's own end of
# the wait counts, never a field of a body, so the answer of an approver cannot say it.
WAIT_RAN_OUT = "results.wait_loop.at(-1).resumed !== true && results.wait_loop.at(-1).deadline_passed === true"


SET_OWN_KEYS = {
    ("Decide input, signed", "wait_ran_out"): (
        WAIT_RAN_OUT,
        "one module gives decide its input on both ways of n8n. On this way the last round resumed the run, so the flag is false "
        "and decide reads only the claims. n8n gives no key, which decide reads as false"),
    ("Decide input, signed", "resume_check"): (
        LAST_CALL_CHECK,
        "one module gives decide its input on both ways of n8n. On this way the last round came in and its check counted, so "
        "the status is ok and decide adds nothing for it. n8n gives no key, which decide reads as null"),
}


# The values that a call sends in its own words in Windmill, and why.
CALL_VALUE_EXCEPTIONS = {
    ("Write fix results", "resume_url"): "the link of the last wait, which the approval file names (CE makes a new link for each wait)",
    ("Check resume", "authorization"): "null: CE passes no request header to the flow. n8n sends the header that its Wait checked",
    ("Check resume", "body"): "results.answer.body, the body of the call that ended the wait, which holds the token: Windmill reads the "
                              "answer of its own approval step, and CE passes no request header (#250). n8n sends the body of the "
                              "call that its Wait took in, so that check-resume refuses a body whose token is not the header's (#521)",
    ("Check resume", "requests"): "the requests of this wait, whose link the token names (CE makes a new link for each wait)",
}


# The parameters of n8n's Wait for approval that the Windmill wait does in another way: the n8n value, and why.
WAIT_DIFFERENCES = {
    "incomingAuthentication": ("jwtAuth", "n8n's Wait ends only on a token that the approver key signed, and Check resume checks it "
                                          "again with its claims. A CE link ends the wait on any call, so check_resume checks the "
                                          "signature and the claims"),
    "responseMode": ("responseNode", "n8n answers the approver 200 or 403 from a Respond node. CE answers 201 to every call of the "
                                     "link before any step runs"),
    "maxDateAndTime": ("={{ $('Build approvals').first().json.output.wait_until }}", "CE takes no expression for the timeout of a "
                       "wait (422), so the timeout is the longest one wait lasts and wait_step starts a job that cancels it at wait_until"),
}


# The test that a Windmill branch adds after the test of its n8n If, and why.
BRANCH_OWN_TESTS = {
    "Servers listed?": (" && results.list_servers.content[0].text.servers.every((s) => typeof s?.server_name === 'string' && "
                        "/[^\\t-\\r\\x1c-\\x20\\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000]/.test(s.server_name))",
                        "a row that names no server goes the false way, so the flow neither throws at Server rows nor calls Lite "
                        "with no server name, and build-findings refuses the list, as for read_servers of LangGraph (PR 363). "
                        "n8n reads Lite for such a row with the server name null, or the number as text"),
}


# The error text of the log read in "Log record", and the words of the flow that write it: each character of a hidden
# category (Cc, Cf, Cs, Co, Cn, Zl and Zp, the HIDDEN of lite_call.py) as \uXXXX, or \U00XXXXXX past U+FFFF, then a cut to
# 1224 characters (200 plus the 1024 of the longest token, so that lite_to_gate, which hides the token and then cuts the message
# at 200, finds a token that starts before character 200 whole, #10) that leaves out an escape that does not fit, whole. A
# character past U+FFFF counts as one, as in Python.
#
# The text is the step's own stop line, as LangGraph's step_stop_line gives it (#10): the non-blank messages of the step's output
# joined with "; ", else the last non-blank line of stderr_tail, else the runner's error, else a fixed text. No semicolon of
# code (#606), so the whole of it is one expression, with its helpers as default parameters. n8n has the same text with $json
# for the answer. The blank test and the line breaks are Python's str.strip and str.splitlines, and an error that is an object
# with a message gives that message, as the n8n step has it when it fails. The backslash-u escapes are written with chr(92)
# because they must reach the JavaScript as the six characters, not as the character.
_U = chr(92) + "u"
STOP_BLANK = r"\t-\r\x1c-\x20\x85\xa0" + "".join(_U + h if "-" not in h else _U + h.split("-")[0] + "-" + _U + h.split("-")[1] for h in (
    "1680", "2000-200a", "2028", "2029", "202f", "205f", "3000"))
STOP_BREAKS = r"\r\n|[\n\r\v\f\x1c-\x1e\x85" + _U + "2028" + _U + "2029]"
STOP_LINE = (r"((answer, none = 'the step stopped and gave no line that says why', "
             r"object = (v) => v !== null && typeof v === 'object' && !Array.isArray(v), "
             "blank = (s) => /^[" + STOP_BLANK + "]*$/.test(s), "
             r"said = object(answer?.output) ? answer.output.messages : null, "
             r"lines = Array.isArray(said) ? said.filter((m) => typeof m === 'string' && !blank(m)) : [], "
             "tail = typeof answer?.stderr_tail === 'string' ? answer.stderr_tail.split(/" + STOP_BREAKS + "/)"
             r".filter((l) => !blank(l)) : [], "
             r"error = answer?.error?.message ?? answer?.error) => !object(answer) ? none : lines.length ? lines.join('; ') "
             r": tail.length ? tail[tail.length - 1] : typeof error === 'string' && !blank(error) ? error : none)(<answer>)")


LOG_READ_TEXT = STOP_LINE.replace("<answer>", "results.read_collection_log")


LOG_TEXT = ("((text, size = 0) => Array.from(text).slice(0, 1224).map((c) => /[\\p{Cc}\\p{Cf}\\p{Cs}\\p{Co}\\p{Cn}\\p{Zl}\\p{Zp}]/u.test(c) "
            "? (c.codePointAt(0) > 0xffff ? '\\\\U' + c.codePointAt(0).toString(16).padStart(8, '0') "
            ": '\\\\u' + c.codePointAt(0).toString(16).padStart(4, '0')) : c)"
            ".filter((piece) => (size += Array.from(piece).length) <= 1224).join(''))(<text>)")


# The values of a Set step that the flow writes in other words than n8n: (a pattern of the n8n value in the words of the
# flow, the words of the flow with <text> for the group `text` of the pattern, why). The rest of the value is checked.
SET_VALUE_REWRITES = {
    ("Log record", "log"): (r"Array\.from\((?P<text>\(\(answer, none = .*\(results\.read_collection_log\))\)\.slice\(0, 1224\)\.join\(''\)", LOG_TEXT,
                            "the error text shows each hidden character as an escape, and the cut after the escapes keeps no part "
                            "of one, as in LangGraph's log read (#378). n8n cuts the text only, by code points"),
}


# The keys that a Windmill call of the runner sends and the n8n call does not, why, and the value that Windmill sends.
CALL_OWN_KEYS = {
    ("Run window", "engine"): ("'windmill'", "the engine's name starts the ledger run key (#321). n8n sends none and gets n8n"),
}


# The n8n nodes that both ways of a branch reach: an Aggregate on the true way and an If output or an empty Set on the false
# way. Windmill hands on the result of the branch as a whole (the list of its loop, or the empty list of its default arm),
# so the field that n8n reads from either way is that result.
MERGES = {"Investigations list": ("investigations", "results.any_finding"),
          "Variants checks": ("variants_records", "results.any_variants_input"),
          "Fix tests": ("fix_tests", "results.any_approved")}


# n8n drops a big field from a record with a function body and return. Windmill runs a function body as null, so the flow
# writes the same drop as one expression, with a guard for a missing result.
N8N_DROP = re.compile(r"\(\(\) => \{ const r = \$\('([^']+)'\)\.item\.json; return r\.output \? \{ \.\.\.r, output: "
                      r"Object\.fromEntries\(Object\.entries\(r\.output\)\.filter\(\(\[k\]\) => k !== '(\w+)'\)\) \} : r; \}\)\(\)")


WINDMILL_DROP = ("((r) => r && r.output ? {{ ...r, output: Object.fromEntries(Object.entries(r.output).filter(([k]) => k !== '{key}')) }} "
                 ": r)({ref})")


# The Set steps whose shape differs, and why. Only their field names are checked.
SET_SHAPE_EXCEPTIONS = {
    "server_rows": "n8n splits the list of servers into items first. The flow maps the list, so its fields are inside the map",
    "list_servers_failed": "n8n gives one item. The flow gives a list of that one record, as the loop of servers would, and "
                           "for a list with a row that names no server (BRANCH_OWN_TESTS) one record for each row",
}


CREDENTIALS = {"runner_url": "$var:f/lab/step_runner_url", "runner_key": "$var:f/lab/step_runner_key",
               "lite_url": "$var:f/lab/lite_mcp_url", "lite_token": "$var:f/lab/lite_mcp_token"}


REPORT_WRITES = {"write_report", "write_fix_results"}


# The retry of the wait step, which has no n8n node: n8n has one resume link for the run, so its Wait makes no rebuild that
# can fail (#495). It has the tries and the seconds of the report writes, and its retry_if takes only the error that
# wait_step.py raises for a rebuild with no answer while a retry still has time, so a refusal fails the run at once.
WAIT_RETRY_ERROR = "RunnerDidNotAnswer"


WAIT_RETRY_IF = f"error?.name === '{WAIT_RETRY_ERROR}'"


STOPS = {"run_window_failed", "ledger_start_failed", "report_not_written", "run_not_finished", "fixes_not_written"}


SUSPEND_SECONDS = (CONFIG["approval"]["expires_in_minutes"] + 1) * 60


# ---- reading the two wirings ----

def modules_of(flow):
    """Every module of the flow by id, with its place: start and end (a container ends after its last module), the ids of
    the containers around it with the arm it sits in ("true", "default" or "loop"), and the list of modules it sits in."""
    found, counter = {}, [0]

    def walk(modules, around):
        for m in modules:
            info = {"module": m, "start": counter[0], "around": around, "siblings": modules}
            counter[0] += 1
            found.setdefault(m["id"], []).append(info)
            value = m["value"]
            if value["type"] == "branchone":
                for arm in value["branches"]:
                    walk(arm["modules"], around + [(m["id"], "true")])
                walk(value["default"], around + [(m["id"], "default")])
            elif value["type"] in ("forloopflow", "whileloopflow"):
                walk(value["modules"], around + [(m["id"], "loop")])
            info["end"] = counter[0]
            counter[0] += 1

    walk(flow["value"]["modules"], [])
    return found


def module(flow, mid):
    return modules_of(flow)[mid][0]["module"]


def transforms(m):
    return m["value"].get("input_transforms", {}) if m["value"]["type"] == "rawscript" else {}


def expressions(flow):
    """(module id, where, expression) for every JavaScript expression of the flow: input transforms, branch tests and loop
    iterators."""
    out = []
    for mid, places in modules_of(flow).items():
        for place in places:
            value = place["module"]["value"]
            for name, t in transforms(place["module"]).items():
                if t["type"] == "javascript":
                    out.append((mid, name, t["expr"]))
            if value["type"] == "branchone":
                out += [(mid, "branch", arm["expr"]) for arm in value["branches"]]
            if value["type"] == "forloopflow":
                out.append((mid, "iterator", value["iterator"]["expr"]))
    return out


def inline_file(m):
    content = m["value"].get("content", "")
    return content[len("!inline "):] if content.startswith("!inline ") else None


def step_of(m):
    t = transforms(m).get("step")
    return t["value"] if inline_file(m) == "runner_step.py" and t else None


def tool_of(m):
    t = transforms(m).get("tool")
    return t["value"] if inline_file(m) == "lite_call.py" and t else None


def n8n_targets(name, output=None):
    outs = N8N["connections"].get(name, {}).get("main", [])
    picked = outs if output is None else outs[output:output + 1]
    return [c["node"] for o in picked for c in o]


def n8n_edges():
    return [(src, i, c["node"]) for src, conns in N8N["connections"].items() for i, o in enumerate(conns.get("main", [])) for c in o]


def n8n_input(name):
    """The node whose output is $json for this node. An If passes its input through, so the input of an If is read through it.
    Nodes whose work one module does (the two Decide inputs) are one input."""
    preds = [src for src, _, dst in n8n_edges() if dst == name]
    while len(preds) == 1 and N8N_NODES[preds[0]]["type"] == IF:
        preds = [src for src, _, dst in n8n_edges() if dst == preds[0]]
    if len(preds) > 1 and N8N_TO_WINDMILL.get(preds[0]) and len({N8N_TO_WINDMILL.get(p) for p in preds}) == 1:
        return preds[0]
    return preds[0] if len(preds) == 1 else None


def n8n_cycle(start):
    """The nodes on a way of the n8n graph from start back to start, without start."""
    def reach(names):
        seen, todo = set(), [t for n in names for t in n8n_targets(n)]
        while todo:
            n = todo.pop()
            if n not in seen:
                seen.add(n)
                todo += n8n_targets(n)
        return seen
    return {n for n in reach([start]) if n != start and start in reach([n])}


def n8n_step(node):
    url = node["parameters"].get("url", "")
    return url.rsplit("/steps/", 1)[1] if "/steps/" in url else None


def unwrap(text):
    text = text.strip()
    if text.startswith("={{") and text.endswith("}}"):
        text = text[3:-2].strip()
    if text.startswith("JSON.stringify(") and text.endswith(")"):
        text = text[len("JSON.stringify("):-1].strip()
    if text.startswith("(") and text.endswith(")") and top_level_fields(text) is not None:
        text = text[1:-1].strip()
    return text


def top_level_fields(text):
    """The top-level elements of an object literal `{ ... }` or `({ ... })`, in order, as (key, value text). A spread is ("...",
    text) and anything else is (None, text). None when the text is not one object literal. A key written twice is listed twice."""
    text = text.strip()
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1].strip()
    if not (text.startswith("{") and text.endswith("}")):
        return None
    inner, depth, quote, i = text[1:-1], 0, None, 0
    parts, start = [], 0
    while i < len(inner):
        ch = inner[i]
        if quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "'\"`":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth < 0:
                return None
        elif ch == "," and depth == 0:
            parts.append(inner[start:i].strip())
            start = i + 1
        i += 1
    if depth != 0 or quote:
        return None
    last = inner[start:].strip()
    if last:
        parts.append(last)
    fields = []
    for part in parts:
        m = re.match(r"(\w+): (.*)\Z", part, re.S)
        fields.append((m.group(1), m.group(2).strip()) if m else ("...", part) if part.startswith("...") else (None, part))
    return fields


def windmill_ref(name):
    target = N8N_TO_WINDMILL[name]
    return "results." + target.split(":")[0]


def translate(text, name):
    """The n8n expression text of the node `name` in the words of the Windmill flow: $('Loop over ...').item.json is the item of
    the loop, $('X').first().json is the result of the module of X, the field of an Aggregate node is the list of its loop or
    branch, $json is the output of the node before (the item when that node is a loop), and n8n's own values are ENGINE_VALUES."""
    for n8n_text, windmill_text in ENGINE_VALUES.items():
        text = text.replace(n8n_text, windmill_text)
    text = N8N_DROP.sub(lambda m: WINDMILL_DROP.format(key=m.group(2), ref=windmill_ref(m.group(1))), text)
    if name in MERGES:
        field, result = MERGES[name]
        text = text.replace(f"$json.{field}", result)
    for node in N8N["nodes"]:
        if node["type"] == AGGREGATE:
            field = node["parameters"]["destinationFieldName"]
            text = text.replace(f"$('{node['name']}').first().json.{field}", windmill_ref(node["name"]))
    text = re.sub(r"\$\('([^']+)'\)\.item\.json", lambda m: "flow_input.iter.value" if N8N_NODES[m.group(1)]["type"] == LOOP
                  else windmill_ref(m.group(1)), text)
    text = re.sub(r"\$\('([^']+)'\)\.first\(\)\.json", lambda m: windmill_ref(m.group(1)), text)
    before = n8n_input(name)
    if before and "$json" in text:
        if N8N_NODES[before]["type"] == LOOP:
            text = text.replace("$json", "flow_input.iter.value")
        elif N8N_NODES[before]["type"] == AGGREGATE:
            field = N8N_NODES[before]["parameters"]["destinationFieldName"]
            text = text.replace(f"$json.{field}", windmill_ref(before)).replace("$json", windmill_ref(before))
        else:
            text = text.replace("$json", windmill_ref(before))
    elif "$json" in text and all(N8N_TO_WINDMILL[src] is None for src, _, dst in n8n_edges() if dst == name):
        # The node after the two triggers: its $json is the body of the webhook and the trigger kind, which are the flow input.
        text = re.sub(r"\$json\.body\?\.", "flow_input.", text).replace("$json.trigger", "flow_input.trigger")
    return text


def set_fields_of(node):
    """The fields of an n8n Set node as (name, value text), the value in n8n's words."""
    out = []
    for a in node["parameters"]["assignments"]["assignments"]:
        value = a["value"]
        if isinstance(value, str) and value.startswith("={{"):
            out.append((a["name"], unwrap(value)))
        else:
            out.append((a["name"], json.dumps(value).replace('"', "'") if isinstance(value, str) else json.dumps(value)))
    return out


# ---- the checks: each returns a list of problems, and an empty list is a pass ----

def mapping_problems(flow):
    found = modules_of(flow)
    problems = [f"the n8n node {n} has no Windmill module in N8N_TO_WINDMILL" for n in N8N_NODES if n not in N8N_TO_WINDMILL]
    problems += [f"N8N_TO_WINDMILL names {n}, which the n8n wiring does not have" for n in N8N_TO_WINDMILL if n not in N8N_NODES]
    problems += [f"the n8n node {n} has no module and no reason in N8N_ONLY" for n, m in N8N_TO_WINDMILL.items()
                 if m is None and n not in N8N_ONLY]
    problems += [f"N8N_ONLY names {n}, which has a module or is not in N8N_TO_WINDMILL" for n in N8N_ONLY
                 if N8N_TO_WINDMILL.get(n, "") is not None]
    problems += [f"OTHER_KIND names {n}, which has no module" for n in OTHER_KIND if not N8N_TO_WINDMILL.get(n)]
    wanted = {v.split(":")[0] for v in N8N_TO_WINDMILL.values() if v}
    problems += [f"the module {m} of N8N_TO_WINDMILL is not in the flow" for m in sorted(wanted - set(found))]
    problems += [f"the module {m} does the work of no n8n node" for m in sorted(set(found) - wanted - set(WINDMILL_ONLY))]
    problems += [f"the id {m} is used {len(p)} times" for m, p in found.items() if len(p) > 1]
    return problems


def position(found, target):
    mid, _, part = target.partition(":")
    place = found[mid][0]
    return place["end"] if part == "end" else place["start"]


def order_problems(flow):
    """Every connection of the n8n wiring runs in the same order in Windmill: the module of its target comes after the
    module of its source. A connection back to the start of a loop is the loop itself, and it is left out."""
    found, problems = modules_of(flow), []
    for src, _, dst in n8n_edges():
        a, b = N8N_TO_WINDMILL.get(src), N8N_TO_WINDMILL.get(dst)
        if not a or not b or a.split(":")[0] not in found or b.split(":")[0] not in found or a == b:
            continue
        if N8N_NODES[dst]["type"] == LOOP and any(c == b for c, _ in found[a.split(":")[0]][0]["around"]):
            continue
        if not position(found, a) < position(found, b):
            problems.append(f"n8n runs {src} before {dst}, and the flow runs {b} before {a}")
    return problems


def loop_problems(flow):
    """Each step of an n8n loop is inside the Windmill loop of that loop, each step of an n8n way back (N8N_CYCLES) is inside
    its Windmill while loop, every call that runs once is outside every loop, and each loop runs its items one at a time and
    stops at a failure."""
    found, problems = modules_of(flow), []
    for loop_name in [n for n, node in N8N_NODES.items() if node["type"] == LOOP]:
        loop_id = N8N_TO_WINDMILL[loop_name]
        if loop_id not in found or found[loop_id][0]["module"]["value"]["type"] != "forloopflow":
            problems.append(f"{loop_id} is not a loop")
            continue
        body, todo = set(), n8n_targets(loop_name, 1)
        while todo:
            n = todo.pop()
            if n in body or n == loop_name:
                continue
            body.add(n)
            todo += n8n_targets(n)
        for n in sorted(body):
            mid = N8N_TO_WINDMILL[n].split(":")[0]
            if mid in found and loop_id not in [c for c, _ in found[mid][0]["around"]]:
                problems.append(f"{n} runs in the n8n loop {loop_name}, and {mid} is not inside {loop_id}")
        value = found[loop_id][0]["module"]["value"]
        if value.get("parallel") is not False:
            problems.append(f"{loop_id} does not run its items one at a time")
        if value.get("skip_failures") is not False:
            problems.append(f"{loop_id} goes on after a failed item")
    cycled = set()
    for start in N8N_CYCLES:
        loop_id, body = N8N_TO_WINDMILL[start], n8n_cycle(start)
        cycled |= body
        if loop_id not in found or found[loop_id][0]["module"]["value"]["type"] != "whileloopflow":
            problems.append(f"{loop_id} is not a while loop")
            continue
        for n in sorted(body):
            mid = (N8N_TO_WINDMILL[n] or "").split(":")[0]
            if mid in found and loop_id not in [c for c, _ in found[mid][0]["around"]]:
                problems.append(f"{n} runs on the n8n way back to {start}, and {mid} is not inside {loop_id}")
    for n, node in N8N_NODES.items():
        if n in cycled:
            continue
        if node["type"] in (HTTP, MCP) and not any(n in n8n_loop_body(loop) for loop in N8N_NODES if N8N_NODES[loop]["type"] == LOOP):
            mid = N8N_TO_WINDMILL[n]
            if mid in found and any(arm == "loop" for _, arm in found[mid][0]["around"]):
                problems.append(f"{n} runs once in n8n, and {mid} is inside a loop")
    return problems


def n8n_loop_body(loop_name):
    body, todo = set(), n8n_targets(loop_name, 1)
    while todo:
        n = todo.pop()
        if n in body or n == loop_name:
            continue
        body.add(n)
        todo += n8n_targets(n)
    return body


def arm_problems(flow):
    """Each n8n If is a Windmill branch: the target of its true output is in the true arm (or right after the branch when
    the true arm is empty), and the target of its false output is in the default arm (or right after the branch when the
    default arm only gives an empty list)."""
    found, problems = modules_of(flow), []
    for name, node in N8N_NODES.items():
        if node["type"] != IF or name in OTHER_KIND or not N8N_TO_WINDMILL[name]:
            continue
        bid = N8N_TO_WINDMILL[name]
        if bid not in found or found[bid][0]["module"]["value"]["type"] != "branchone":
            problems.append(f"{bid} is not a branch")
            continue
        info = found[bid][0]
        value = info["module"]["value"]
        arms = {"true": value["branches"][0]["modules"] if len(value["branches"]) == 1 else None, "default": value["default"]}
        if arms["true"] is None:
            problems.append(f"{bid} has {len(value['branches'])} arms besides the default, and an If has one")
            continue
        after = info["siblings"][info["siblings"].index(info["module"]) + 1:]
        for output, arm in ((0, "true"), (1, "default")):
            for target in n8n_targets(name, output):
                if not N8N_TO_WINDMILL[target]:
                    continue
                mid = N8N_TO_WINDMILL[target].split(":")[0]
                inside = mid in found and (bid, arm) in found[mid][0]["around"] and found[mid][0]["siblings"] is arms[arm]
                only_empty = all(m["id"] in WINDMILL_ONLY for m in arms[arm])
                right_after = bool(after) and after[0]["id"] == mid and only_empty
                if not inside and not right_after:
                    problems.append(f"the {arm} way of {name} goes to {target}, and {mid} is not at the start of the {arm} arm of {bid}")
    return problems


def branch_problems(flow):
    """Each branch tests what the n8n If tests, in the words of the flow, and then its own test of BRANCH_OWN_TESTS."""
    found, problems = modules_of(flow), []
    for name, node in N8N_NODES.items():
        if node["type"] != IF or name in OTHER_KIND or N8N_TO_WINDMILL[name] not in found:
            continue
        conditions = node["parameters"]["conditions"]["conditions"]
        want = " && ".join(translate(unwrap(c["leftValue"]), name) for c in conditions) + BRANCH_OWN_TESTS.get(name, ("",))[0]
        value = found[N8N_TO_WINDMILL[name]][0]["module"]["value"]
        got = [arm["expr"] for arm in value.get("branches", [])]
        if got != [want]:
            problems.append(f"{N8N_TO_WINDMILL[name]} tests {got} and n8n's {name} tests {want}")
    return problems


def call_problems(flow):
    """Each n8n call of the runner and of Lite is a module that calls the same step or tool, sends the same values (the n8n
    text in the words of the flow), and waits as long as n8n does, which is longer than the runner's limit for the step."""
    found, problems = modules_of(flow), []
    for name, node in N8N_NODES.items():
        if node["type"] not in (HTTP, MCP):
            continue
        mid = N8N_TO_WINDMILL[name]
        if mid not in found:
            continue
        m = found[mid][0]["module"]
        t = transforms(m)
        if node["type"] == HTTP:
            if step_of(m) != n8n_step(node):
                problems.append(f"{mid} calls the step {step_of(m)} and {name} calls {n8n_step(node)}")
                continue
            sent, want = t["body"].get("expr", ""), translate(unwrap(node["parameters"]["jsonBody"]), name)
        else:
            tool = node["parameters"]["tool"]["value"]
            if tool_of(m) != tool:
                problems.append(f"{mid} calls the tool {tool_of(m)} and {name} calls {tool}")
                continue
            sent, want = t["arguments"].get("expr", ""), translate(unwrap(node["parameters"]["jsonInput"]), name)
        problems += same_values(mid, name, sent, want, CALL_VALUE_EXCEPTIONS, CALL_OWN_KEYS)
        seconds = node["parameters"].get("options", {}).get("timeout", 0) / 1000
        got = t.get("timeout_seconds", {}).get("value")
        if got != seconds:
            problems.append(f"{mid} waits {got} s and {name} waits {seconds} s")
        if node["type"] == HTTP and not (isinstance(got, (int, float)) and got > STEPS[n8n_step(node)]["timeout_seconds"]):
            problems.append(f"{mid} waits {got} s, which is not longer than the runner's limit for {n8n_step(node)}")
    return problems


def same_values(mid, name, sent, want, exceptions=None, own_keys=None):
    got_fields, want_fields = top_level_fields(sent), top_level_fields(want)
    if want_fields is None or got_fields is None:
        return [] if unwrap(sent) == want and want_fields is None and got_fields is None else [
            f"{mid} sends {sent} and {name} sends {want}"]
    problems = []
    got_keys = [k for k, _ in got_fields]
    if len(got_keys) != len(set(got_keys)) or None in got_keys or "..." in got_keys:
        problems.append(f"{mid} has a key twice, a spread, or an element that is not key: value")
    got, wanted = dict(got_fields), dict(want_fields)
    own = {key: value for (n, key), (value, _) in (own_keys or {}).items() if n == name}
    if set(got) != set(wanted) | set(own):
        return problems + [f"{mid} sends the keys {sorted(got)} and {name} sends {sorted(wanted)}" + (f", with {sorted(own)} of its own" if own else "")]
    for key, value in own.items():
        if key in wanted:
            problems.append(f"{mid}: {key} is named as a key of its own, but {name} sends it too")
        elif got[key] != value:
            problems.append(f"{mid} sends {key} as {got[key]}, and its own value is {value}")
    for key in wanted:
        if exceptions and (name, key) in exceptions:
            continue
        if got[key] != wanted[key]:
            problems.append(f"{mid} sends {key} as {got[key]} and {name} sends {wanted[key]}")
    return problems


def set_problems(flow):
    """Each n8n Set node is a module that gives the same fields with the same values, in the words of the flow. A stop gives
    a message, and it is checked by stop_problems."""
    found, problems = modules_of(flow), []
    for name, node in N8N_NODES.items():
        mid = N8N_TO_WINDMILL.get(name)
        if node["type"] != SET or not mid or mid not in found or name in OTHER_KIND:
            continue
        m = found[mid][0]["module"]
        if mid in SET_SHAPE_EXCEPTIONS:
            sent = transforms(m)["value"]["expr"]
            problems += [f"{mid} gives no {k}" for k, _ in set_fields_of(node) if not re.search(rf"\b{k}: ", sent)]
            continue
        if inline_file(m) != "set_fields.py":
            problems.append(f"{mid} is not a set step")
            continue
        sent = transforms(m)["value"]["expr"]
        fields = set_fields_of(node)
        feeds = [dst for src, _, dst in n8n_edges() if src == name]
        if len(feeds) == 1 and feeds[0] in MERGES and [k for k, _ in fields] == [MERGES[feeds[0]][0]]:
            # The empty way of a branch: Windmill gives its value alone, as the result of the branch.
            if sent != translate(fields[0][1], name):
                problems.append(f"{mid} gives {sent} and the empty way of {name} gives {fields[0][1]}")
            continue
        values = [(k, own_words(name, k, translate(v, name))) for k, v in fields]
        problems += [f"the n8n value of {k} of {name} does not hold the text of its rewrite once" for k, v in values if v is None]
        want = "({ " + ", ".join(f"{k}: {v}" for k, v in values) + " })"
        problems += same_values(mid, name, sent, want, SET_VALUE_EXCEPTIONS, SET_OWN_KEYS)
    return problems


def own_words(name, key, value):
    """The n8n value in the words that the flow writes for it in SET_VALUE_REWRITES, or the value as it is. None when the
    pattern of the rewrite is not in the value once."""
    if (name, key) not in SET_VALUE_REWRITES:
        return value
    pattern, words, _ = SET_VALUE_REWRITES[(name, key)]
    found = list(re.finditer(pattern, value))
    if len(found) != 1:
        return None
    return value[:found[0].start()] + words.replace("<text>", found[0].group("text")) + value[found[0].end():]


def stop_problems(flow):
    """The n8n stops are the stop modules, each in its own arm, with no retry and nothing that lets the flow go on."""
    found, problems = modules_of(flow), []
    stops = {mid for mid, places in found.items() if inline_file(places[0]["module"]) == "stop_run.py"}
    n8n_stops = {N8N_TO_WINDMILL[n] for n, node in N8N_NODES.items() if node["type"] == STOP}
    if stops != n8n_stops or stops != STOPS:
        problems.append(f"the stop modules are {sorted(stops)}, and n8n stops at {sorted(n8n_stops)}")
    for mid in stops:
        m = found[mid][0]["module"]
        if m.get("continue_on_error") or m.get("retry"):
            problems.append(f"the stop {mid} lets the flow go on or retries")
        if found[mid][0]["siblings"][-1] is not m:
            problems.append(f"the stop {mid} is not the last module of its arm")
    return problems


def retry_problems(flow):
    """Only the two report writes retry as n8n retries them, as often and as far apart, and only they go on after an error,
    which is what lets their branch read the error and stop the run with it. The wait step retries too, as often and as far
    apart, but only for the error of wait_step.py that WAIT_RETRY_IF names, and it never goes on after an error (#495)."""
    found, problems = modules_of(flow), []
    n8n_retry = {N8N_TO_WINDMILL[n]: node for n, node in N8N_NODES.items() if node.get("retryOnFail")}
    step = load(FLOW_DIR / "wait_step.py", "wait_step")
    for mid, places in found.items():
        m = places[0]["module"]
        if mid == "wait_for_approval":
            node = N8N_NODES["Write report"]
            want = {"constant": {"attempts": node["maxTries"] - 1, "seconds": node["waitBetweenTries"] / 1000},
                    "retry_if": {"expr": WAIT_RETRY_IF}}
            if m.get("retry") != want or m.get("continue_on_error"):
                problems.append(f"wait_for_approval retries as {m.get('retry')} (continue_on_error {m.get('continue_on_error')}), "
                                f"and must retry as {want} and fail after its last try")
            if step.RETRY_SECONDS != want["constant"]["seconds"]:
                problems.append(f"wait_step.py counts {step.RETRY_SECONDS} seconds to a retry, and the flow waits "
                                f"{want['constant']['seconds']}")
            error = getattr(step, WAIT_RETRY_ERROR, None)
            if not (isinstance(error, type) and issubclass(error, RuntimeError)):
                problems.append(f"wait_step.py has no error {WAIT_RETRY_ERROR} for the retry_if of the flow to take")
        elif mid in n8n_retry:
            node = n8n_retry[mid]
            want = {"constant": {"attempts": node["maxTries"] - 1, "seconds": node["waitBetweenTries"] / 1000}}
            if m.get("retry") != want or m.get("continue_on_error") is not True:
                problems.append(f"{mid} retries as {m.get('retry')} (continue_on_error {m.get('continue_on_error')}), and n8n as {want}")
            if transforms(m).get("raise_when_unreachable", {}).get("value") is not True:
                problems.append(f"{mid} does not fail when the runner does not answer, so its retry never runs")
        elif m.get("retry") or m.get("continue_on_error") or transforms(m).get("raise_when_unreachable"):
            problems.append(f"{mid} retries or goes on after an error, and n8n does not retry it")
    if set(n8n_retry) != REPORT_WRITES:
        problems.append(f"n8n retries {sorted(n8n_retry)}")
    return problems


def approval_problems(flow):
    """The wait is the n8n Wait: one answer, and the end at the wait_until of Build approvals. CE takes only a fixed timeout,
    so it is the limit of the config plus one minute, the longest one wait lasts (WAIT_DIFFERENCES), and the run goes on at the
    end so that decide records the requests as expired. Decide is reached only through the wait."""
    found, problems = modules_of(flow), []
    wait = found.get("wait_for_approval", [{}])[0].get("module", {})
    node = N8N_NODES["Wait for approval"]["parameters"]
    problems += [f"the n8n wait has {k} {node.get(k)!r} and not {v!r}, which WAIT_DIFFERENCES gives its reason for"
                 for k, (v, _) in WAIT_DIFFERENCES.items() if node.get(k) != v]
    if node.get("limitWaitTime") is not True or node.get("limitType") != "atSpecifiedTime" or translate(
            unwrap(node.get("maxDateAndTime", "")), "Wait for approval") != WAIT_UNTIL:
        problems.append(f"the n8n wait does not end at {WAIT_UNTIL}, which the wait step and the deadline check read")
    want = {"required_events": 1, "timeout": SUSPEND_SECONDS, "continue_on_disapprove_timeout": True}
    if wait.get("suspend") != want:
        problems.append(f"wait_for_approval suspends with {wait.get('suspend')} and not {want}")
    suspended = [mid for mid, places in found.items() if places[0]["module"].get("suspend")]
    if suspended != ["wait_for_approval"]:
        problems.append(f"the modules that wait are {suspended}")
    for mid in ("decide_input", "decide", "loop_approved", "fix_test", "write_fix_results"):
        around = [c for c, _ in found.get(mid, [{"around": []}])[0]["around"]]
        if "any_approval" not in around or position(found, mid) < position(found, "wait_loop:end"):
            problems.append(f"{mid} can run without the wait")
    if "loop_approved" not in [c for c, _ in found.get("fix_test", [{"around": []}])[0]["around"]]:
        problems.append("fix_test is not inside loop_approved")
    return problems


# The loop around the wait (#285), as the expressions of the flow write it.
WAIT_LOOP = ["wait_for_approval", "answer", "check_resume", "wait_end"]


CHECKED = "results.check_resume.output?.resume === true"


WAIT_UNTIL = "results.build_approvals.output.wait_until"


LAST_WAIT = "results.wait_loop.at(-1)"


LOOP_END = {"expr": "result.resumed === true || result.deadline_passed === true", "skip_if_stopped": False}


# A string of an expression reads nothing, such as 'approval-check-resume gave no answer'.
STRINGS = re.compile(r"'(?:[^'\\]|\\.)*'")


# The body of the round holds a token as check-resume reads it: an object, or the JSON text of one, whose token is a string
# of three base64url parts, the pattern of approval_gate.BEARER that answer_token applies to a token of the body. The text is
# parsed in a generator, because an expression cannot hold return and JSON.parse throws on text that is not JSON.
# Each block of the generator holds one statement and no semicolon: CE 1.899.0 gives null for an expression with one
# (#606). A round that ran out or was cancelled holds no token. One body still differs (TokenHeld): JSON.parse keeps the
# last of a key named twice, where check-resume refuses the body.
TOKEN_HELD = ("((b) => typeof b?.token === 'string' && /^[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+$/.test(b.token))"
              "(typeof results.answer.body === 'string' ? "
              "[...(function* (text) { try { yield JSON.parse(text) } catch (e) { yield null } })"
              "(results.answer.body)][0] : "
              "results.answer.body)")


# A round in which a call came in through the resume link: its body is not the error object that CE gives the step after
# the wait when no call ended it. With continue_on_disapprove_timeout, CE 1.899.0 gives {error: {name: 'SuspendedDisapproved',
# message}} after a call of the cancel link, which the deadline job makes, and {error: {name: 'SuspendedTimedOut', message}}
# after the timeout of the suspend. A body whose error is an object counts as no call, whatever the name. sign_approval.py
# sends no error.
CAME_IN = "!(typeof results.answer.body?.error === 'object' && results.answer.body.error !== null)"


# A round in which check-resume ran on the body (GW28 and GW29 of #243). An answer refused for its size before the check ran is
# no check. The 413 of the runner says so with `refused` body_too_large. The refusal of runner_step.py for the limit of a built
# flow says so with the outcome body_too_large of its output. The hand flow sets no limit, but it reads both, as wait_end.py
# does. Any other answer with no output, such as a call that the runner did not answer, is a check that gave no answer.
CHECK_RAN = "results.check_resume.refused !== 'body_too_large' && results.check_resume.output?.outcome !== 'body_too_large'"


# answered: whether a token came, so that a count of refusals leaves out the rounds that nobody answered.
# came_in and resume_check: whether a call came in, and the output of check_resume (null when the call gave none), so that
# decide gets the check of the last round in which a call came in (LAST_CALL_CHECK).
# checked: whether check-resume ran on the body (CHECK_RAN), so that an answer refused for its size never takes the place of
# the check before it (LAST_CALL_CHECK).
# authorization: the token of the body, also of a body given as JSON text. JSON.parse cannot throw there, because check-resume
# parsed the same body when it said resume.
# status and reasons: as n8n's "Answer the approver, refused", so a call that failed keeps its error text.
WAIT_END = {"resumed": CHECKED,
            "answered": TOKEN_HELD,
            "came_in": CAME_IN,
            "checked": CHECK_RAN,
            "resume_check": "results.check_resume.output ?? null",
            "jwt_payload": f"{CHECKED} ? results.check_resume.output.jwt_payload : null",
            "authorization": f"{CHECKED} ? 'Bearer ' + (typeof results.answer.body === 'string' ? JSON.parse(results.answer.body) : "
                             "results.answer.body).token : null",
            "requests": "results.wait_for_approval.requests",
            "resume_url": "results.wait_for_approval.resume_url",
            "status": "results.check_resume.output?.status ?? results.check_resume.status ?? 'error'",
            "reasons": "results.check_resume.output?.reasons ?? [results.check_resume.error ?? 'approval-check-resume gave no answer']",
            "deadline_passed": f"Date.now() >= Date.parse({WAIT_UNTIL})"}


CHECK_RESUME_BODY = {"authorization": "null", "body": "results.answer.body", "requests": "results.wait_for_approval.requests"}


# The wait step compares each request made again with the first build's request of the same ID.
WAIT_STEP_FIRST = {"requests": "results.build_approvals.output.requests", "wait_until": WAIT_UNTIL}


DECIDE_INPUT = {"requests": LAST_WAIT + ".requests", "jwt_payload": LAST_WAIT + ".jwt_payload", "authorization": LAST_WAIT + ".authorization",
                "resume_check": LAST_CALL_CHECK, "wait_ran_out": WAIT_RAN_OUT}


# n8n's Resume? reads the continue of check-resume, and wait_end its resume: check-resume gives the two, always equal.
N8N_RESUME = "results.check_resume.output?.continue === true"


# n8n's "Answer the approver, refused" gives the approver these fields of check-resume, and wait_end keeps them for the run.
N8N_REFUSED = {"status": WAIT_END["status"], "reasons": WAIT_END["reasons"]}


BARE_RESUME = re.compile(r"(?<![\w.$])(resume|approvers|resumes)\b")


def fields_of(flow, mid, key):
    m = modules_of(flow).get(mid, [{}])[0].get("module")
    return dict(top_level_fields(transforms(m).get(key, {}).get("expr", "")) or []) if m else {}


def resume_loop_problems(flow):
    """The four pins of #285 for an engine whose wait ends on any call of its link:
    - the only way to decide with claims runs through check_resume with resume true;
    - every way back to the wait runs through the deadline check (wait_end, at the end of each round);
    - decide reads the claims only from check_resume, through the last round of the loop;
    - the wait ends at wait_until: the wait step gets the wait_until of Build approvals and makes its requests again with the
      now of that build, and the deadline check reads the same wait_until."""
    found, problems = modules_of(flow), []
    loop = found.get("wait_loop", [{"module": {"value": {}}, "around": []}])[0]
    value = loop["module"]["value"]
    if value.get("type") != "whileloopflow" or value.get("skip_failures") is not False:
        problems.append("wait_loop is not a while loop that stops at a failed round")
    if [m["id"] for m in value.get("modules", [])] != WAIT_LOOP:
        problems.append(f"the loop of the wait runs {[m['id'] for m in value.get('modules', [])]} and not {WAIT_LOOP}")
    if "any_approval" not in [c for c, _ in loop["around"]]:
        problems.append("the loop of the wait is not in the true way of Any approval?")
    for m in value.get("modules", []):
        # A retry runs a step of the round again. retry_problems pins the one retry that the loop may have, of the wait step.
        kinds = ("stop_after_if", "skip_if", "continue_on_error") + (() if m["id"] == "wait_for_approval" else ("retry",))
        if m["id"] != "wait_end" and any(m.get(k) for k in kinds):
            problems.append(f"{m['id']} can end, skip or pass over a round of the loop before the deadline check")
        if m["value"].get("type") != "rawscript":
            problems.append(f"{m['id']} in the loop of the wait is a {m['value'].get('type')}, which can take another way")
    end = found.get("wait_end", [{"module": {}}])[0]["module"]
    if end.get("stop_after_if") != LOOP_END:
        problems.append(f"the loop of the wait ends on {end.get('stop_after_if')} and not on {LOOP_END}")
    got = fields_of(flow, "wait_end", "value")
    problems += [f"wait_end gives {k} as {got.get(k)} and not {v}" for k, v in WAIT_END.items() if got.get(k) != v]
    tests = N8N_NODES.get("Resume?", {}).get("parameters", {}).get("conditions", {}).get("conditions", [])
    if [translate(unwrap(c["leftValue"]), "Resume?") for c in tests] != [N8N_RESUME]:
        problems.append(f"n8n's Resume? does not test {N8N_RESUME}, the test of wait_end ({CHECKED})")
    refused = N8N_NODES.get("Answer the approver, refused", {}).get("parameters", {}).get("responseBody", "")
    if dict(top_level_fields(translate(unwrap(refused), "Answer the approver, refused")) or []) != N8N_REFUSED:
        problems.append(f"n8n's refused answer does not give the approver {N8N_REFUSED}, which wait_end keeps")
    check = found.get("check_resume", [{"module": {}}])[0]["module"]
    if not check or step_of(check) != "approval-check-resume" or fields_of(flow, "check_resume", "body") != CHECK_RESUME_BODY:
        problems.append(f"check_resume does not send approval-check-resume {CHECK_RESUME_BODY}")
    if fields_of(flow, "answer", "value") != {"body": "resume ?? null"}:
        problems.append("answer does not hold the body of the call that ended the wait, and only that")
    wait = found.get("wait_for_approval", [{"module": {}}])[0]["module"]
    rebuild = fields_of(flow, "wait_for_approval", "rebuild")
    if inline_file(wait) != "wait_step.py" or fields_of(flow, "wait_for_approval", "first") != WAIT_STEP_FIRST:
        problems.append(f"the wait step does not get {WAIT_STEP_FIRST} of Build approvals")
    want = {k: v for k, v in dict(top_level_fields(transforms(found["build_approvals"][0]["module"])["body"]["expr"])).items()
            if k not in ("resume_url", "now")} if "build_approvals" in found else {}
    if rebuild != dict(want, now="results.build_approvals.output.requests[0].request.created_at"):
        problems.append("the wait step does not make the requests again from the input of Build approvals and its now")
    if fields_of(flow, "decide_input", "value") != DECIDE_INPUT:
        problems.append(f"decide_input does not give decide {DECIDE_INPUT}")
    if fields_of(flow, "write_fix_results", "body").get("resume_url") != LAST_WAIT + ".resume_url":
        problems.append("the fixes report is not written for the link of the last wait, which the approval file names")
    for mid, where, expr in expressions(flow):
        if BARE_RESUME.search(STRINGS.sub("''", expr)) and (mid, where) != ("answer", "value"):
            problems.append(f"{mid} ({where}) reads what the wait got: {expr}")
        if "results.answer" in expr and (mid, where) not in (("check_resume", "body"), ("wait_end", "value")):
            problems.append(f"{mid} ({where}) reads the body of the answer")
        if re.search(r"results\.(check_resume|wait_end|wait_for_approval|answer)\b", expr) and mid not in WAIT_LOOP:
            problems.append(f"{mid} ({where}) reads a round of the loop of the wait from outside it")
        if "results.wait_loop" in expr and (mid, where) not in (("decide_input", "value"), ("write_fix_results", "body")):
            problems.append(f"{mid} ({where}) reads the loop of the wait")
        if "jwt_payload" in expr and mid not in ("wait_end", "decide_input"):
            problems.append(f"{mid} ({where}) reads claims")
    return problems


def expression_problems(flow):
    """Windmill runs an expression that holds `return` as the body of a function, so an arrow function with a block in it
    gives null. n8n syntax cannot run in the flow."""
    problems = []
    for mid, where, expr in expressions(flow):
        if re.search(r"\breturn\b", expr):
            problems.append(f"{mid} ({where}) holds return: write it as one expression")
        if re.search(r"\$json\b|\$\(|\$execution\b|\$now\b|\{\{", expr):
            problems.append(f"{mid} ({where}) holds n8n syntax")
        if mid != "engine_run" and "flow_input.iter" in expr and not any(arm == "loop" for _, arm in modules_of(flow)[mid][0]["around"]):
            problems.append(f"{mid} ({where}) reads the item of a loop outside every loop")
    return problems


def credential_problems(flow):
    """The runner and Lite are reached through the four Windmill variables, never through a value in the flow."""
    found, problems = modules_of(flow), []
    for mid, places in found.items():
        m = places[0]["module"]
        t = transforms(m)
        need = {"runner_step.py": ("runner_url", "runner_key"), "wait_step.py": ("runner_url", "runner_key"),
                "lite_call.py": ("lite_url", "lite_token")}.get(inline_file(m), ())
        for key in need:
            if t.get(key) != {"type": "static", "value": CREDENTIALS[key]}:
                problems.append(f"{mid} does not take {key} from {CREDENTIALS[key]}")
        for key, value in t.items():
            text = json.dumps(value)
            if key not in need and ("$var:" in text or "$res:" in text):
                problems.append(f"{mid} reads a variable in {key}")
            # A read of a step result is no address, even when the step is named like a host name (the on-call flow has a
            # step named local, and ADDRESS takes a read of its result for a name under that top-level domain).
            if ADDRESS.search(re.sub(r"\bresults\.\w+", "", text)):
                problems.append(f"{mid} holds an address in {key}")
    return problems


# ---- what may be in the files of engines/windmill ----

ADDRESS = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b|localhost|https?://|\b[\w-]+\.(?:com|net|org|io|internal|local)\b", re.I)


# The files of the flow test: its test files and its support module (#720: one file was too slow on Windows, so it runs in parts).
FLOW_TEST_PREFIX = "test_morning_check_flow"


def plant(change):
    flow = copy.deepcopy(FLOW)
    change(flow)
    return flow


def set_expr(flow, mid, key, expr):
    module(flow, mid)["value"]["input_transforms"][key]["expr"] = expr


def move_before(flow, mid, other):
    modules = flow["value"]["modules"]
    m = next(x for x in modules if x["id"] == mid)
    modules.remove(m)
    modules.insert([x["id"] for x in modules].index(other), m)


def first_in_arm(flow, branch, mid):
    arm = module(flow, branch)["value"]["branches"][0]["modules"]
    arm.insert(0, arm.pop([m["id"] for m in arm].index(mid)))


def to_top(flow, mid):
    for places in modules_of(flow)[mid]:
        places["siblings"].remove(places["module"])
        flow["value"]["modules"].append(places["module"])


def write_answer(go_on, **fields):
    """An answer of the runner for "Write report": the output of write-report-with-ledger, with continue and the fields given."""
    return {"status": "ok" if go_on else "error", "continue": go_on,
            "output": {"status": "ok" if go_on else "error", "continue": go_on, "run_key": "2026-12-05T06Z",
                       "md_path": "engines/morning-check/reports/2026-12-05T06Z.md", **fields}}


FINISH_RUN_KEY = "windmill-test-2026-12-05T06Z"


# #418: each answer of "Write report" and the end status that the flow must send to finish_run for it. A write that went
# well ends the run succeeded only when findings_complete is the boolean true, and incomplete for any other value or no
# field, as n8n's "Finish run" does. A write that did not go well still ends the run failed, whatever the field says.
FINISH_CASES = [
    ("findings_complete true", write_answer(True, findings_complete=True), "succeeded"),
    ("findings_complete false", write_answer(True, findings_complete=False), "incomplete"),
    ("no findings_complete", write_answer(True), "incomplete"),
    ("findings_complete as the text true", write_answer(True, findings_complete="true"), "incomplete"),
    ("findings_complete null", write_answer(True, findings_complete=None), "incomplete"),
    ("findings_complete 1", write_answer(True, findings_complete=1), "incomplete"),
    ("a write that answered continue false, with findings_complete true", write_answer(False, findings_complete=True), "failed"),
    ("a write that failed after its retries", {"error": {"name": "RuntimeError", "message": "the runner did not answer"}}, "failed"),
]


def finish_status_problems(flow):
    """#418: "Report written?" of the flow runs here for each answer of FINISH_CASES, with each expression run in Node.js
    (LedgerWalk). The flow must make one call of the run ledger, finish_run for the ledger run key with the status of the
    case, from "Finish run" or "Finish run, failed". Only a failed write stops the run, at "Report not written"."""
    if not shutil.which("node"):
        raise unittest.SkipTest("Node.js runs the expressions of the flow in this check, and it is not on PATH")
    node = subprocess.Popen(["node", "-e", JS_EVAL], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
    problems = []
    try:
        for name, answer, status in FINISH_CASES:
            walk = LedgerWalk(node, {"morning-check-run-ledger": {"status": "ok", "continue": True,
                                                                  "output": {"status": "ok", "continue": True}}})
            results = {"settings": {"ledger_run_key": FINISH_RUN_KEY}, "write_report": copy.deepcopy(answer)}
            try:
                walk.modules([module(flow, "report_written")], results, {})
                stopped = None
            except Stopped as e:
                stopped = str(e)
            except Threw as e:
                problems.append(f"{name}: the step {e} threw")
                continue
            sender = "finish_run_failed" if status == "failed" else "finish_run"
            want = [(sender, "morning-check-run-ledger", {"call": "finish_run", "run_key": FINISH_RUN_KEY, "run_status": status})]
            if walk.calls != want:
                problems.append(f"{name}: the flow calls the runner with {walk.calls} and not {want}")
            if status == "failed" and not (stopped or "").startswith("The report was not written: "):
                problems.append(f"{name}: the run does not stop at Report not written ({stopped!r})")
            if status != "failed" and stopped is not None:
                problems.append(f"{name}: the run stops with {stopped!r}")
    finally:
        node.stdin.close()
        node.wait(timeout=10)
        node.stdout.close()
    return problems


# The plants of the resume_check of decide (#426), by name. ResumeCheck runs each of them too, and each must fail a case there.
LAST_ROUND_ALWAYS = "decide gets the check of the last round, also of a round that the cancel of the deadline job ended"


KEY_DROPPED = "decide gets no resume_check"


FIRST_CALL = "decide gets the check of the first round in which a call came in"


CANCEL_COUNTED = "a round that the cancel link ended counted as a call"


# GW28 of #243: an answer refused for its size before the check ran takes the place of the check before it.
SIZE_COUNTED = "decide gets the round of an answer refused for its size as a check"


# The plant of the claims of decide (#436): a round in which a call came in gives decide the claims and the token that its
# body names, with no check of the signature. ResumeCheck runs it, and a call with no verified token must catch it.
CLAIMS_OF_A_CALL = "a call that came in gives decide the claims and the token of its body, unchecked"


BODY_TOKEN = f"(typeof results.answer.body?.token === 'string' && {CAME_IN})"


BODY_CLAIMS = "JSON.parse(Buffer.from(results.answer.body.token.split('.')[1], 'base64url').toString())"


# The plants of the flag that the wait ran out (#576). ResumeCheck runs each in Node.js against the real decide step.
FLAG_DROPPED = "decide gets no wait_ran_out"


FLAG_ALWAYS = "decide always gets wait_ran_out true"


FLAG_FROM_BODY = "a body that says wait_ran_out ends the wait as ran out"


# Each plant is one defect, and the check named with it must find it.
PLANTS = [
    ("an n8n node with no module", lambda f: N8N_TO_WINDMILL.pop("Gate"), mapping_problems),
    ("a module that does the work of no n8n node", lambda f: f["value"]["modules"].append(
        copy.deepcopy(module(f, "settings")) | {"id": "extra"}), mapping_problems),
    ("the report written before the history", lambda f: move_before(f, "write_report", "finding_history"), order_problems),
    ("the approvals built before the variants", lambda f: move_before(f, "build_approvals", "variants_input"), order_problems),
    ("a fix test outside its loop", lambda f: to_top(f, "fix_test"), loop_problems),
    ("a loop that runs its items at the same time", lambda f: module(f, "loop_servers")["value"].update(parallel=True), loop_problems),
    ("a loop that goes on after a failed item", lambda f: module(f, "loop_findings")["value"].update(skip_failures=True), loop_problems),
    ("the arms of Report written? swapped", lambda f: module(f, "report_written")["value"].update(
        branches=[{"summary": "true", "expr": module(f, "report_written")["value"]["branches"][0]["expr"],
                   "modules": module(f, "report_written")["value"]["default"]}],
        default=module(f, "report_written")["value"]["branches"][0]["modules"]), arm_problems),
    ("a branch on status and not on continue", lambda f: module(f, "any_finding")["value"]["branches"][0].update(
        expr="results.build_findings.output?.status === 'ok'"), branch_problems),
    ("the wrong gate tested", lambda f: module(f, "gate_passed")["value"]["branches"][0].update(
        expr="results.gate.output?.continue === true"), branch_problems),
    ("a list with a row that names no server read as listed", lambda f: module(f, "servers_listed")["value"]["branches"][0].update(
        expr=module(f, "servers_listed")["value"]["branches"][0]["expr"].replace(BRANCH_OWN_TESTS["Servers listed?"][0], "")),
     branch_problems),
    ("a key dropped from a body", lambda f: set_expr(f, "build_approvals", "body",
        "({ build: results.build_findings, investigations: results.investigations_list.investigations, run_key: results.settings.run_key, "
        "variants_checks: results.variants_checks.variants_checks, now: new Date().toISOString().replace(/\\.\\d+Z$/, 'Z') })"), call_problems),
    ("a key written twice", lambda f: set_expr(f, "finish_run", "body",
        "({ call: 'finish_run', run_key: results.settings.ledger_run_key, run_status: 'succeeded', run_status: 'failed' })"), call_problems),
    ("Finish run always sends succeeded (the defect of #418)", lambda f: set_expr(f, "finish_run", "body",
        "({ call: 'finish_run', run_key: results.settings.ledger_run_key, run_status: 'succeeded' })"), finish_status_problems),
    ("Finish run tests findings_complete as truthy", lambda f: set_expr(f, "finish_run", "body", transforms(module(
        f, "finish_run"))["body"]["expr"].replace("findings_complete === true ?", "findings_complete ?")), finish_status_problems),
    ("Finish run, failed sends incomplete", lambda f: set_expr(f, "finish_run_failed", "body", transforms(module(
        f, "finish_run_failed"))["body"]["expr"].replace("run_status: 'failed'", "run_status: 'incomplete'")), finish_status_problems),
    ("the report written for the window of the flow input", lambda f: set_expr(f, "write_report", "body",
        transforms(module(f, "write_report"))["body"]["expr"].replace("window_end: results.settings.window_end",
                                                                      "window_end: flow_input.window_end")), call_problems),
    ("a step of the runner swapped", lambda f: module(f, "decide")["value"]["input_transforms"]["step"].update(
        value="morning-check-write-report"), call_problems),
    ("a wait not longer than the runner's limit", lambda f: module(f, "investigate")["value"]["input_transforms"][
        "timeout_seconds"].update(value=STEPS["investigation-step"]["timeout_seconds"]), call_problems),
    ("a Lite read of another server", lambda f: set_expr(f, "read_deadlocks", "arguments",
        "({ server_name: results.list_servers.content[0].text.servers[0].server_name, hours_back: results.settings.window_hours, "
        "as_of: results.settings.window_end })"), call_problems),
    ("a set step that drops a field", lambda f: set_expr(f, "server_record_gate_stopped", "value",
        "({ server: flow_input.iter.value.server, gate: results.gate_result.gate })"), set_problems),
    ("the error text of the log read cut with no escapes", lambda f: set_expr(f, "log_record", "value", transforms(
        module(f, "log_record"))["value"]["expr"].replace(LOG_TEXT.replace("<text>", LOG_READ_TEXT), LOG_READ_TEXT + ".slice(0, 1224)")),
     set_problems),
    ("a stop that lets the flow go on", lambda f: module(f, "report_not_written").update(continue_on_error=True), stop_problems),
    ("a retry of the investigation", lambda f: module(f, "investigate").update(retry={"constant": {"attempts": 2, "seconds": 2}}),
     retry_problems),
    ("a report write that never retries", lambda f: module(f, "write_fix_results").pop("retry"), retry_problems),
    # #495: the wait step and the retry of a rebuild that the runner did not answer.
    ("a wait step that never retries", lambda f: module(f, "wait_for_approval").pop("retry"), retry_problems),
    ("a wait step that retries every error", lambda f: module(f, "wait_for_approval")["retry"].pop("retry_if"), retry_problems),
    ("a wait step that goes on after its last try", lambda f: module(f, "wait_for_approval").update(continue_on_error=True),
     retry_problems),
    ("a retry of check-resume, which takes a refused answer for a runner that did not answer", lambda f: module(
        f, "check_resume").update(retry={"constant": {"attempts": 2, "seconds": 2}}), resume_loop_problems),
    ("a wait of two hours", lambda f: module(f, "wait_for_approval")["suspend"].update(timeout=7200), approval_problems),
    ("a wait that fails the run at its limit", lambda f: module(f, "wait_for_approval")["suspend"].update(
        continue_on_disapprove_timeout=False), approval_problems),
    ("decide fed from what the wait got", lambda f: set_expr(f, "decide_input", "value",
        "({ requests: results.build_approvals.output.requests, jwt_payload: resume?.claims ?? null, authorization: null })"),
     resume_loop_problems),
    ("decide moved before the wait", lambda f: first_in_arm(f, "any_approval", "decide"), approval_problems),
    # The four pins of #285: claims only through check_resume with resume true.
    ("decide gets claims that check-resume refused", lambda f: set_expr(f, "wait_end", "value", transforms(module(f, "wait_end"))[
        "value"]["expr"].replace(f"jwt_payload: {CHECKED} ? results.check_resume.output.jwt_payload : null",
                                 "jwt_payload: results.check_resume.output?.jwt_payload ?? null")), resume_loop_problems),
    ("decide fed from the body of the answer", lambda f: set_expr(f, "decide_input", "value",
        "({ requests: results.wait_loop.at(-1).requests, jwt_payload: results.wait_loop.at(-1).jwt_payload ?? results.answer.body?.claims ?? null, "
        "authorization: results.wait_loop.at(-1).authorization })"), resume_loop_problems),
    ("check-resume given the requests of the first link", lambda f: set_expr(f, "check_resume", "body",
        "({ authorization: null, body: results.answer.body, requests: results.build_approvals.output.requests })"), resume_loop_problems),
    ("check-resume skipped on a failed call", lambda f: module(f, "check_resume").update(continue_on_error=True), resume_loop_problems),
    ("the fixes report written for the link of the run", lambda f: set_expr(f, "write_fix_results", "body", transforms(module(
        f, "write_fix_results"))["body"]["expr"].replace("results.wait_loop.at(-1).resume_url", "results.engine_run.resume_url")),
     resume_loop_problems),
    # The loop of the wait against the n8n nodes of part 2 of #285.
    ("an n8n node of the loop with no module and no reason", lambda f: N8N_TO_WINDMILL.update({"Check resume": None}), mapping_problems),
    ("check-resume outside the loop of the wait", lambda f: to_top(f, "check_resume"), loop_problems),
    ("check-resume that waits only as long as the runner's limit", lambda f: module(f, "check_resume")["value"]["input_transforms"][
        "timeout_seconds"].update(value=STEPS["approval-check-resume"]["timeout_seconds"]), call_problems),
    ("check-resume given the header as n8n reads it", lambda f: set_expr(f, "check_resume", "body",
        "({ authorization: results.wait_for_approval.headers.authorization ?? null, requests: results.wait_for_approval.requests })"),
     call_problems),
    # Every way back to the wait through the deadline check.
    ("a loop that ends only on an answer", lambda f: module(f, "wait_end").update(
        stop_after_if={"expr": "result.resumed === true", "skip_if_stopped": False}), resume_loop_problems),
    ("a deadline check that never sees the deadline", lambda f: set_expr(f, "wait_end", "value", transforms(module(f, "wait_end"))[
        "value"]["expr"].replace(f"Date.now() >= Date.parse({WAIT_UNTIL})", "false")), resume_loop_problems),
    ("a way out of the round before the deadline check", lambda f: module(f, "check_resume").update(
        stop_after_if={"expr": "result.output?.resume === true", "skip_if_stopped": False}), resume_loop_problems),
    ("the deadline check before check-resume", lambda f: module(f, "wait_loop")["value"]["modules"].insert(
        2, module(f, "wait_loop")["value"]["modules"].pop(3)), resume_loop_problems),
    ("a loop that goes on after a failed round", lambda f: module(f, "wait_loop")["value"].update(skip_failures=True), resume_loop_problems),
    # The end of the wait is wait_until.
    ("a wait that ends two hours after each start", lambda f: set_expr(f, "wait_for_approval", "first",
        "({ requests: results.build_approvals.output.requests, wait_until: new Date(Date.now() + 7260000).toISOString() })"),
     resume_loop_problems),
    ("requests made again with a new clock", lambda f: set_expr(f, "wait_for_approval", "rebuild", transforms(
        module(f, "wait_for_approval"))["rebuild"]["expr"].replace("results.build_approvals.output.requests[0].request.created_at",
                                                                   "new Date().toISOString()")), resume_loop_problems),
    ("a deadline check on the clock of the round", lambda f: set_expr(f, "wait_end", "value", transforms(module(f, "wait_end"))[
        "value"]["expr"].replace(WAIT_UNTIL, "results.wait_for_approval.wait_until")), resume_loop_problems),
    # What a round keeps for the run and for decide.
    ("a call of check-resume that failed and lost its error text", lambda f: set_expr(f, "wait_end", "value", transforms(module(
        f, "wait_end"))["value"]["expr"].replace(WAIT_END["status"], "results.check_resume.output?.status ?? results.check_resume.status ?? null")
        .replace(WAIT_END["reasons"], "results.check_resume.output?.reasons ?? []")), resume_loop_problems),
    ("a round that does not say whether a token came", lambda f: set_expr(f, "wait_end", "value", transforms(module(f, "wait_end"))[
        "value"]["expr"].replace(f"answered: {TOKEN_HELD}, ", "")), resume_loop_problems),
    ("a round that ran out counted as answered", lambda f: set_expr(f, "wait_end", "value", transforms(module(f, "wait_end"))[
        "value"]["expr"].replace(f"answered: {TOKEN_HELD}", "answered: results.answer.body !== null")), resume_loop_problems),
    ("Bearer undefined for a body given as JSON text", lambda f: set_expr(f, "wait_end", "value", transforms(module(f, "wait_end"))[
        "value"]["expr"].replace(WAIT_END["authorization"], f"{CHECKED} ? 'Bearer ' + results.answer.body.token : null")),
     resume_loop_problems),
    # The resume_check of decide (#426).
    (LAST_ROUND_ALWAYS, lambda f: set_expr(f, "decide_input", "value", transforms(module(f, "decide_input"))["value"]["expr"].replace(
         LAST_CALL_CHECK, LAST_WAIT + ".resume_check ?? null")), resume_loop_problems),
    (KEY_DROPPED, lambda f: set_expr(f, "decide_input", "value", transforms(module(
        f, "decide_input"))["value"]["expr"].replace(", resume_check: " + LAST_CALL_CHECK, "")), set_problems),
    (FIRST_CALL, lambda f: set_expr(
        f, "decide_input", "value", transforms(module(f, "decide_input"))["value"]["expr"].replace(".at(-1)?.resume_check",
                                                                                                   ".at(0)?.resume_check")),
     resume_loop_problems),
    (CANCEL_COUNTED, lambda f: set_expr(
        f, "wait_end", "value", transforms(module(f, "wait_end"))["value"]["expr"].replace(
            f"came_in: {CAME_IN}", "came_in: results.answer.body?.error?.name !== 'SuspendedTimedOut'")), resume_loop_problems),
    (SIZE_COUNTED, lambda f: set_expr(f, "decide_input", "value", transforms(module(f, "decide_input"))["value"]["expr"].replace(
        " && r.checked === true", "")), resume_loop_problems),
    (CLAIMS_OF_A_CALL, lambda f: set_expr(f, "wait_end", "value", transforms(module(f, "wait_end"))["value"]["expr"].replace(
        "jwt_payload: " + WAIT_END["jwt_payload"], f"jwt_payload: {BODY_TOKEN} ? {BODY_CLAIMS} : null").replace(
        "authorization: " + WAIT_END["authorization"], f"authorization: {BODY_TOKEN} ? 'Bearer ' + results.answer.body.token : null")),
     resume_loop_problems),
    (FLAG_DROPPED, lambda f: set_expr(f, "decide_input", "value", transforms(module(
        f, "decide_input"))["value"]["expr"].replace(", wait_ran_out: " + WAIT_RAN_OUT, "")), set_problems),
    (FLAG_ALWAYS, lambda f: set_expr(f, "decide_input", "value", transforms(module(
        f, "decide_input"))["value"]["expr"].replace("wait_ran_out: " + WAIT_RAN_OUT, "wait_ran_out: true")), resume_loop_problems),
    (FLAG_FROM_BODY, lambda f: set_expr(f, "wait_end", "value", transforms(module(f, "wait_end"))["value"]["expr"].replace(
        "deadline_passed: Date.now()", "deadline_passed: results.answer.body?.wait_ran_out === true || Date.now()")),
     resume_loop_problems),
    ("an expression with return", lambda f: set_expr(f, "fix_tests", "value", "(() => { return { fix_tests: [] }; })()"),
     expression_problems),
    ("n8n syntax left in", lambda f: set_expr(f, "run_finished", "value", "({ report: $json.report })"), expression_problems),
    ("a runner key written into the flow", lambda f: module(f, "gate")["value"]["input_transforms"]["runner_key"].update(
        value="test-key-not-a-variable"), credential_problems),
    ("an address in the flow", lambda f: module(f, "list_servers")["value"]["input_transforms"]["lite_url"].update(
        value="http://127.0.0.1:5151/"), credential_problems),
]


# ---- the scripts beside the flow, against fake servers ----

def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class LoopbackServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with no reverse lookup at the start. HTTPServer.server_bind calls socket.getfqdn for the name of
    the server, which can take seconds on Windows (#420), and no handler of these tests reads that name."""

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    # shutdown() waits until serve_forever reads its request, which serve_forever does once per poll_interval (0.5 s by
    # default). Each case closes its servers, and at 0.5 s those closes take most of the time of this file (#720). A shorter
    # poll changes only how soon a close returns: no case reads the time of a close.
    def serve_forever(self, poll_interval=0.01):
        super().serve_forever(poll_interval)


class FakeServer:
    """One HTTP server on the loopback address. answer(handler, path, body) returns (code, body bytes, content type), and
    can add a dict of other headers as a fourth element. When it returns None, the server closes the connection with no
    status line, as a server that stops."""

    def __init__(self, answer):
        self.seen = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            # The head and the body of an answer go out in two writes. With Nagle's algorithm on, the body waits for the
            # ACK of the head, and Windows can hold that ACK for up to 200 ms (#420).
            disable_nagle_algorithm = True

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.seen.append({"path": self.path, "headers": dict(self.headers), "body": body})
                got = answer(self, self.path, body)
                if got is None:
                    self.close_connection = True
                    return
                code, data, kind, *other = got
                self.send_response(code)
                self.send_header("Content-Type", kind)
                for header, value in (other[0] if other else {}).items():
                    self.send_header(header, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST

            def log_message(self, *args):
                pass

        self.server = LoopbackServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


NO_PROXY = {"no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1", "http_proxy": "", "HTTP_PROXY": "", "https_proxy": "", "HTTPS_PROXY": ""}


def planted_lite(*changes):
    """A copy of lite_call.py with each (old, new) of changes made, loaded as a module."""
    return planted(FLOW_DIR / "lite_call.py", *changes)


def planted(source, *changes):
    """A copy of the file at source with each (old, new) of changes made, loaded as a module."""
    text = source.read_text(encoding="utf-8")
    for old, new in changes:
        assert old in text, old
        text = text.replace(old, new)
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / source.name
        path.write_text(text, encoding="utf-8")
        return load(path, "planted_" + source.stem)


# The rule for a key or a token, as lite_call, push.py and README.md name it (#525).
KEY_RULE = "printable ASCII with no space, on one line"


# ---- the rows of list_servers, through the expressions of the flow ----

# Runs one expression of the flow at a time, as Windmill runs it: `results` and `flow_input` in scope, and the value handed
# on as JSON, so a key whose value is undefined is left out. An expression that throws fails its step, and so the run.
JS_EVAL = r"""
const lines = require('readline').createInterface({ input: process.stdin });
lines.on('line', (line) => {
  const { expr, results, flow_input } = JSON.parse(line);
  let answer;
  try {
    const value = new Function('results', 'flow_input', 'return (' + expr + '\n);')(results, flow_input);
    answer = { value: value === undefined ? null : value };
  } catch (e) {
    answer = { threw: String(e) };
  }
  process.stdout.write(JSON.stringify(answer) + '\n');
});
"""


# The runner in these walks: every log read is empty and every gate lets the server go on, so a walk makes each Lite read.
WALK_RUNNER = {
    "morning-check-read-collection-log": {"status": "ok", "continue": True, "output": {"collection_log": {"status": "empty"}}},
    "morning-check-lite-to-gate": {"status": "ok", "continue": True, "output": {"gate_input": {}}},
    "collection-health-gate": {"status": "ok", "continue": True, "output": {"status": "ok", "continue": True}},
}


WALK_WINDOW = {"window_end": "2026-12-05T06:00:00Z", "window_hours": CONFIG["window_hours"]}


REFUSED = ["servers must be a list of objects that each have a server name"]


class Threw(Exception):
    pass


class Walk:
    """Runs modules of the flow here, each expression in Node.js. A set step gives its value, a Lite call goes through
    lite_call.py to a fake Lite, and a runner call gets its answer from WALK_RUNNER. A branch takes the first arm whose test
    is true, else the default, and gives the result of the last module of that arm. A loop runs its modules for each item
    and gives the list of their last results. An expression that throws stops the walk with Threw, as the step fails."""

    def __init__(self, node, lite_url):
        self.node, self.lite_url = node, lite_url
        self.lite = load(FLOW_DIR / "lite_call.py", "lite_call")

    def js(self, mid, expr, results, flow_input):
        self.node.stdin.write(json.dumps({"expr": expr, "results": results, "flow_input": flow_input}) + "\n")
        self.node.stdin.flush()
        answer = json.loads(self.node.stdout.readline())
        if "threw" in answer:
            raise Threw(f"{mid}: {answer['threw']}")
        return answer["value"]

    def modules(self, modules, results, flow_input):
        last = None
        for m in modules:
            last = results[m["id"]] = self.module(m, results, flow_input)
        return last

    def module(self, m, results, flow_input):
        value = m["value"]
        if value["type"] == "branchone":
            arm = next((a["modules"] for a in value["branches"] if self.js(m["id"], a["expr"], results, flow_input) is True),
                       value["default"])
            return self.modules(arm, results, flow_input)
        if value["type"] == "forloopflow":
            items = self.js(m["id"], value["iterator"]["expr"], results, flow_input)
            return [self.modules(value["modules"], dict(results), dict(flow_input, iter={"value": item, "index": i}))
                    for i, item in enumerate(items)]
        given = {k: self.js(m["id"], t["expr"], results, flow_input) if t["type"] == "javascript" else t["value"]
                 for k, t in transforms(m).items()}
        script = inline_file(m)
        if script == "set_fields.py":
            return given["value"]
        if script == "lite_call.py":
            return self.lite.main(given["tool"], given["arguments"], self.lite_url, "test-lite-token", 5,
                                  **{k: given[k] for k in ("is_error_fails", "answer_only") if k in given})
        if script == "runner_step.py":
            return WALK_RUNNER[given["step"]]
        raise AssertionError(f"the walk cannot run {m['id']}, a step of {script}")


class Stopped(Exception):
    pass


class LedgerWalk(Walk):
    """A walk whose runner gives the answer of `answers` for each step and keeps each call as (module, step, body), and
    whose stop ends the walk with Stopped and its message, as the run fails there."""

    def __init__(self, node, answers):
        super().__init__(node, None)
        self.answers, self.calls = answers, []

    def module(self, m, results, flow_input):
        script = inline_file(m)
        if script not in ("runner_step.py", "stop_run.py"):
            return super().module(m, results, flow_input)
        given = {k: self.js(m["id"], t["expr"], results, flow_input) if t["type"] == "javascript" else t["value"]
                 for k, t in transforms(m).items()}
        if script == "stop_run.py":
            raise Stopped(given["message"])
        self.calls.append((m["id"], given["step"], given["body"]))
        return self.answers[given["step"]]


def secret_problems(push):
    """What goes wrong when push.py writes variables, on a fake Windmill API. Each case is one call of `variable`. A key
    variable pushed without --secret must write nothing, and so must a path whose last part has the skeleton of a key name,
    or holds a backslash, a character outside ASCII, a control character or a % escape, or ends in a dot, after NFKC,
    casefold and strip.
    A variable that is a secret in Windmill, or whose kind the API does not say, must not be written plain. A plain variable
    stays plain, and --secret writes a secret."""
    cases = [
        # (path, --secret given, the variable exists, what the API says about it, what must be written)
        ("f/lab/step_runner_key", False, False, None, None),
        ("f/lab/lite_mcp_token", False, False, None, None),
        ("f/lab/step_runner_key", False, True, {"is_secret": True, "value": None}, None),
        ("f/lab/step_runner_url", False, True, {"is_secret": True, "value": None}, None),
        ("f/lab/step_runner_url", False, True, "not a variable", None),
        ("f/lab/step_runner_url", False, True, {"value": None}, None),
        ("f/lab/step_runner_url", False, True, {"is_secret": None, "value": None}, None),
        ("f/lab/step_runner_url", False, True, {"is_secret": False, "value": None}, False),
        ("f/lab/step_runner_url", False, False, None, False),
        ("f/lab/step_runner_key", True, True, {"is_secret": True, "value": None}, True),
        ("f/lab/lite_mcp_token", True, False, None, True),
        # Near names of a key, new and without --secret (#276): other case, other slashes, spaces, another folder, and
        # look-alike letters for s and k.
        ("F/LAB/STEP_RUNNER_KEY", False, False, None, None),
        ("f/lab/Lite_MCP_Token", False, False, None, None),
        ("f/lab//step_runner_key", False, False, None, None),
        ("f/lab/lite_mcp_token/", False, False, None, None),
        ("f/lab/step_runner_key ", False, False, None, None),
        (" f/lab/lite_mcp_token\n", False, False, None, None),
        ("u/admin/step_runner_key", False, False, None, None),
        ("f/lab/\u017ftep_runner_key", False, False, None, None),
        ("f/lab/step_runner_\u212aey", False, False, None, None),
        ("f/lab/lite_mcp_to\uff4ben", False, False, None, None),
        # A last part that holds a backslash or a character outside ASCII after NFKC, casefold and strip (#299): letters
        # that NFKC keeps (U+0131 for i, Cyrillic U+0435 for e, U+1D0B for k), a U+200B at the end, and backslashes for
        # slashes. With --secret, such a path is written as a secret.
        ("f/lab/l\u0131te_mcp_token", False, False, None, None),
        ("f/lab/step_runn\u0435r_key", False, False, None, None),
        ("f/lab/step_runner_\u1d0bey", False, False, None, None),
        ("f/lab/lite_mcp_token\u200b", False, False, None, None),
        ("f\\lab\\step_runner_key", False, False, None, None),
        ("f/lab\\lite_mcp_token", False, False, None, None),
        ("f/lab/step_runner_\u1d0bey", True, False, None, True),
        ("f/lab/lite_mcp_url", False, False, None, False),
        # Near names in ASCII (field-1's review of PR 306): a dot at the end, 1 for l, 0 for o, hyphens for underscores,
        # %2F and %5C for a slash and a backslash, and a NUL at the end or inside. With --secret, such a path is written
        # as a secret. A name with a dot, a 1, a 0, a hyphen and a lone % inside stays plain.
        ("f/lab/step_runner_key.", False, False, None, None),
        ("f/lab/1ite_mcp_token", False, False, None, None),
        ("f/lab/lite_mcp_t0ken", False, False, None, None),
        ("f/lab/step-runner-key", False, False, None, None),
        ("f/lab%2Fstep_runner_key", False, False, None, None),
        ("f/lab%5clite_mcp_token", False, False, None, None),
        ("f/lab/lite_mcp_token\x00", False, False, None, None),
        ("f/lab/step_runner\x00_key", False, False, None, None),
        ("f/lab/step-runner-key", True, False, None, True),
        ("f/lab/report-1.0_at_100%", False, False, None, False),
        # A name that is not a key name, with a dot or a NUL at the end. The skeleton leaves out a dot and a NUL, so only
        # the rules for a dot or a control character refuse these two.
        ("f/lab/lite_mcp_url.", False, False, None, None),
        ("f/lab/lite_mcp_url\x00", False, False, None, None),
        # Near names in ASCII (field-1's review of PR 316): I for l (casefold reads it as i), 1 for i, a run of _, a _ at
        # the end, 5 for s and + for _. With --secret, each is written as a secret. The names after them stay plain.
        *[(near, secret, False, None, want) for near in ("f/lab/Iite_mcp_token", "f/lab/l1te_mcp_token",
                                                          "f/lab/step__runner_key", "f/lab/step_runner_key_",
                                                          "f/lab/5tep_runner_key", "f/lab/step+runner+key")
          for secret, want in ((False, None), (True, True))],
        *[(plain, False, False, None, False) for plain in ("f/lab/step-runner-key-notes", "f/lab/v1.0", "f/lab/l0g-10",
                                                           "f/lab/lite_mcp_token_2", "f/lab/discount_items")],
        # Near names of field-1's merge review of PR 341: no _ between the words, a dot or a space in place of each _, camel
        # case, and one file extension at the end. With --secret, each is written as a secret. The names after them stay
        # plain: another word or one more word, a plural, a name one letter away from a key name, and a name with an
        # extension that is still not a key name once the extension is left out.
        *[(near, secret, False, None, want) for near in ("f/lab/steprunnerkey", "f/lab/step.runner.key",
                                                          "f/lab/step runner key", "f/lab/LiteMcpToken",
                                                          "f/lab/lite_mcp_token.json")
          for secret, want in ((False, None), (True, True))],
        *[(plain, False, False, None, False) for plain in ("f/lab/step_runner_kit", "f/lab/site_mcp_token",
                                                           "f/lab/lite_mcp_tokens", "f/lab/step_runner_key_notes",
                                                           "f/lab/step_runner_keys", "f/lab/step_runner_kay",
                                                           "f/lab/lite_mcp_token_2.json")],
        # field-1's review of PR 369: an extension of 5 letters, the most that the rule leaves out.
        *[("f/lab/lite_mcp_token.jsonl", secret, False, None, want) for secret, want in ((False, None), (True, True))],
    ]
    problems, state = [], {}

    def answer(h, p, b):
        if "/variables/exists/" in p:
            return 200, json.dumps(state["exists"]).encode(), "application/json"
        if "/variables/get/" in p:
            return 200, json.dumps(state["current"]).encode(), "application/json"
        if "/variables/create" in p or "/variables/update/" in p:
            state["writes"].append(json.loads(b))
        return 200, b"true" if "/folders/exists/" in p else b"\"ok\"", "application/json"
    server = FakeServer(answer)
    try:
        results = []
        for path, secret, exists, current, want in cases:
            state.update(exists=exists, current=current, writes=[])
            with tempfile.TemporaryDirectory() as folder:
                value_file = Path(folder) / "value"
                value_file.write_text("test-value\n", encoding="utf-8")
                out = io.StringIO()
                argv = ["variable", path, "--value-file", str(value_file)] + (["--secret"] if secret else [])
                env = dict(NO_PROXY, WINDMILL_URL=server.url, WINDMILL_WORKSPACE="lab", WINDMILL_TOKEN="t")
                with mock.patch.dict(os.environ, env):
                    code = push.main(argv, out)
            results.append((path, secret, exists, current, want, code, out, state["writes"]))
    finally:
        server.close()
    for path, secret, exists, current, want, code, out, writes in results:
        name = f"{path} with{'' if secret else 'out'} --secret, {'existing as ' + json.dumps(current) if exists else 'new'}"
        if want is None and (writes or code == 0):
            problems.append(f"{name}: wrote {[w.get('is_secret') for w in writes]} and answered {code}, and must write nothing")
        if want is None and "--secret" not in out.getvalue():
            problems.append(f"{name}: the refusal does not say to use --secret")
        if want is not None and (code != 0 or [w.get("is_secret") for w in writes] != [want]):
            problems.append(f"{name}: wrote {[w.get('is_secret') for w in writes]} and answered {code}, and must write is_secret {want}")
        if "test-value" in out.getvalue():
            problems.append(f"{name}: printed the value")
    return problems


def shows_a_slice(value, said, width=12):
    """True when the output holds any run of width characters of the value. None, a value of bytes, shows nothing."""
    return value is not None and any(value[i:i + width] in said for i in range(len(value) - width + 1))


class RawServer:
    """A TCP server on the loopback address that does not speak HTTP. With no reply, it closes each connection as soon as it
    accepts it. With a reply, it reads the whole request, sends the reply, and then ends the connection with end().
    Windows answers a close with unread data with a reset, and the reset drops the reply before the client reads it (#448)."""

    # The most bytes that the read of the head, and then of the body, takes, and the seconds that each read of the socket waits.
    READ_CAP, READ_SECONDS = 1 << 20, 5

    def __init__(self, reply=None):
        self.reply, self.stop = reply, threading.Event()
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(0.1)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            with conn:
                try:
                    conn.settimeout(self.READ_SECONDS)
                    if self.reply is not None:
                        self.read_request(conn)
                        conn.sendall(self.reply)
                        self.end(conn)
                except OSError:
                    pass

    def end(self, conn):
        """Closes the write side, and then serve() closes the connection. A request with more bytes than read_request reads
        makes that close a reset. The close of the write side sends the end of the reply first, so that on Linux the client
        reads the reply and then its end, with no reset. RawServerCases pins it (#466)."""
        conn.shutdown(socket.SHUT_WR)

    def read_request(self, conn):
        """Reads the head of the request, then Content-Length bytes of body. Each of the two takes READ_CAP bytes at most."""
        data = b""
        while b"\r\n\r\n" not in data and len(data) < self.READ_CAP:
            chunk = conn.recv(4096)
            if not chunk:
                return
            data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        length = re.search(rb"(?im)^content-length:[ \t]*(\d+)", head)
        try:
            want = min(int(length.group(1)) if length else 0, self.READ_CAP)
        except ValueError:
            # A length of more digits than int() takes (4,300 by default) is read as none. Else the error ends the
            # thread of serve(), and the server answers no other connection (#466).
            want = 0
        while len(body) < want:
            chunk = conn.recv(min(4096, want - len(body)))
            if not chunk:
                return
            body += chunk

    def close(self):
        self.stop.set()
        self.thread.join()
        self.sock.close()


def connection_problems(push):
    """What goes wrong when the instance gives no answer: a closed port of this machine (a URLError), and a server that
    accepts the connection and closes it at once (RemoteDisconnected or a reset, each an OSError). Each command must answer
    1 with one line that says there was no answer, with no traceback, and the line must hold neither the value of the
    variable nor the token."""
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    problems = []
    closing = RawServer()
    try:
        with tempfile.TemporaryDirectory() as folder:
            value_file = Path(folder) / "value"
            value_file.write_text("test-secret-value\n", encoding="utf-8")
            for target, url in (("a closed port", f"http://127.0.0.1:{port}"), ("a closed connection", closing.url)):
                env = dict(NO_PROXY, WINDMILL_URL=url, WINDMILL_WORKSPACE="lab", WINDMILL_TOKEN="test-token-never-printed")
                for argv in (["push"], ["variable", "f/lab/step_runner_key", "--value-file", str(value_file), "--secret"]):
                    name, out = f"{argv[0]} on {target}", io.StringIO()
                    try:
                        with mock.patch.dict(os.environ, env):
                            code = push.main(argv, out)
                    except Exception as raised:
                        problems.append(f"{name}: raised {type(raised).__name__}, so a run ends with a traceback")
                        continue
                    text = out.getvalue()
                    if code != 1:
                        problems.append(f"{name}: answered {code}, and must answer 1")
                    if text.count("\n") != 1 or not text.endswith("\n") or "Traceback" in text:
                        problems.append(f"{name}: printed {text!r}, and must print one line")
                    if "got no answer from the instance" not in text:
                        problems.append(f"{name}: printed {text!r}, and must say that the instance gave no answer")
                    if "test-secret-value" in text or "test-token-never-printed" in text:
                        problems.append(f"{name}: printed the value or the token")
    finally:
        closing.close()
    return problems


def answer_problems(push):
    """What goes wrong when the instance answers in something other than HTTP, or WINDMILL_URL is not an address that the
    script can use: a server that answers with a line that is not HTTP (BadStatusLine), an address with no scheme
    (ValueError, raised as the request is built), an address with a user and a password but no port (InvalidURL, whose text
    holds the password), the same address with no scheme, and an address with no scheme whose user begins with http, so
    that a check of the scheme by its start takes the user as the scheme. Each command must answer 1 with one line and no
    traceback, which says that the address cannot be used or the answer is not HTTP. Without the check of the scheme,
    urllib raises a URLError, whose line of no answer names its kind only (#437). Neither stdout nor stderr may hold the
    user, the password, the token or the value."""
    server = RawServer(b"not http\r\n")
    problems = []
    addresses = (("an answer that is not HTTP", server.url), ("an address with no scheme", "127.0.0.1"),
                 ("an address with a password and no port", "http://127.0.0.1".replace("//", "//user:secret@")),
                 ("an address with a password and no scheme", "user:secret@127.0.0.1"),
                 ("an address with no scheme whose user begins with http", "httpUSER:PASS@127.0.0.1"))
    try:
        with tempfile.TemporaryDirectory() as folder:
            value_file = Path(folder) / "value"
            value_file.write_text("test-value\n", encoding="utf-8")
            for target, url in addresses:
                env = dict(NO_PROXY, WINDMILL_URL=url, WINDMILL_WORKSPACE="lab", WINDMILL_TOKEN="test-token-never-printed")
                for argv in (["push"], ["variable", "f/lab/step_runner_url", "--value-file", str(value_file)]):
                    name, out, err, code = f"{argv[0]} with {target}", io.StringIO(), io.StringIO(), None
                    with mock.patch.dict(os.environ, env), contextlib.redirect_stderr(err):
                        try:
                            code = push.main(argv, out)
                        except Exception:
                            # What Python prints on stderr when the error ends the run.
                            traceback.print_exc()
                    text, errors = out.getvalue(), err.getvalue()
                    if "Traceback" in errors:
                        problems.append(f"{name}: ends with a traceback")
                    if code != 1:
                        problems.append(f"{name}: answered {code}, and must answer 1")
                    if text.count("\n") != 1 or not text.endswith("\n"):
                        problems.append(f"{name}: printed {text!r}, and must print one line")
                    if "is not an address that this script can use, or the answer is not HTTP" not in text:
                        problems.append(f"{name}: printed {text!r}, and must say that the address cannot be used")
                    for word in ("user", "USER", "secret", "PASS", "test-token-never-printed", "test-value"):
                        if word in text or word in errors:
                            problems.append(f"{name}: printed {word!r} on stdout or stderr")
    finally:
        server.close()
    return problems


ECHO_TOKEN = "test-token/never+printed"


ECHO_VALUE = 'test-value "q" \'s a/b+c <d> &e d\u00e9'


# What push.py prints in place of a hidden text.
HIDDEN = "[hidden]"


def json_slash(thing):
    """thing in JSON, as an encoder writes it that escapes a slash as \\/."""
    return json.dumps(thing).replace("/", "\\/")


def json_tags(thing):
    """thing in JSON, as an encoder writes it that escapes <, > and & as \\u003c, \\u003e and \\u0026."""
    return json.dumps(thing).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def json_all(text):
    """The text with each character that is not an ASCII letter or digit written as \\uXXXX."""
    return '"' + "".join(c if c.isascii() and c.isalnum() else f"\\u{ord(c):04x}" for c in text) + '"'


def broken(text, gap):
    """The text with the line break gap after every 5 characters."""
    return gap.join(text[i:i + 5] for i in range(0, len(text), 5))


def numeric(text):
    """The text with each character as a numeric HTML entity, in turn in hex with an upper-case X, and in decimal with
    zeros in front."""
    return "".join(f"&#{ord(c):03d};" if i % 2 else f"&#X{ord(c):X};" for i, c in enumerate(text))


def in_base64(texts, encode):
    """Each text in base64 by encode, after 0, 1 and 2 other bytes and with one byte after it, so that it starts at each of
    the three offsets."""
    return " ".join(encode((before + text + "~").encode()).decode() for text in texts for before in ("", "?", "?!"))


def url_safe(data):
    """data in URL-safe base64, without padding."""
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def folded(text):
    """The text with each line break, space, tab and NUL and each JSON \\n, \\r and \\t escape taken out, in one letter
    case."""
    return re.sub(r"[\t\n\r \x00]|\\[nrt]", "", text).casefold()


def forms_of(text):
    """The forms in which an instance can echo a text: as sent, URL-encoded, JSON-escaped by json.dumps, JSON-escaped by
    an encoder that escapes a slash, or <, > and &, or each character that is not an ASCII letter or digit, as hex, and in
    base64 of each alphabet at each offset. An echo with HTML entities is found in the output with its entities decoded."""
    return {text, urllib.parse.quote(text, safe=""), urllib.parse.quote(text), urllib.parse.quote_plus(text),
            json.dumps(text)[1:-1], json.dumps(text, ensure_ascii=False)[1:-1], json_slash(text)[1:-1],
            json_tags(text)[1:-1], json_all(text)[1:-1], text.encode().hex(), *in_base64([text], base64.b64encode).split(),
            *in_base64([text], url_safe).split()}


def echo_problems(push):
    """What goes wrong when the instance refuses a call with an answer that echoes the request (field-1's review of PR
    306). The fake refuses with 401 or 500 and an echo of the request: the head and the body as sent, the token and the
    value URL-encoded, the two JSON-escaped, and the token at character 290, so that the cut at 300 falls inside it. From
    field-1's review of PR 316, the fake also echoes the two in upper case, split by a newline or by a CRLF and a space
    after every 5 characters, and JSON-escaped by three other encoders. From field-1's merge review of PR 341, it also
    echoes them split by a bare CR, two LFs, spaces and tabs, or the JSON escapes \\n, \\r\\n and \\t, in UTF-16 and
    UTF-32, with named and with numeric HTML entities, as hex, and in base64, standard and URL-safe without padding, at
    each offset. From field-1's review of PR 369, it also echoes the JSON in UTF-16, so that the \" of the quotes in the
    value has a NUL inside. For `push` it refuses the first call. For `variable` it answers each GET and refuses the
    POST, which holds the value. Each command must answer 1 with the code of the refusal and no traceback, and no 8 characters in a
    row of the token or the value, in any of these forms, may be on stdout or stderr. The check reads the output as
    folded() gives it, as it is and with its HTML entities decoded."""
    def echo(h, body):
        auth = h.headers.get("Authorization", "")
        sent = json.loads(body) if body else {}
        value = sent.get("value") if isinstance(sent, dict) and isinstance(sent.get("value"), str) else ""
        as_sent = (h.requestline + "\r\n" + str(h.headers)).encode("latin-1") + body
        return {"as sent": (401, as_sent),
                "URL-encoded": (500, " ".join((urllib.parse.urlencode({"authorization": auth, "value": value}),
                                               urllib.parse.quote(auth, safe=""), urllib.parse.quote(value))).encode()),
                "JSON-escaped": (500, json.dumps({"authorization": auth, "value": value}).encode()),
                "cut at 300": (401, ("x" * 290 + auth[len("Bearer "):] + " " + value).encode()),
                "in another case": (401, (auth + " " + value).upper().encode()),
                "split by a newline": (401, (broken(auth, "\n") + " " + broken(value, "\n")).encode()),
                "split by a CRLF and a space": (401, (broken(auth, "\r\n ") + " " + broken(value, "\r\n ")).encode()),
                "JSON with \\/ for a slash": (500, json_slash({"authorization": auth, "value": value}).encode()),
                "JSON with \\u003c for <": (500, json_tags({"authorization": auth, "value": value}).encode()),
                "JSON with \\uXXXX for each other character": (500, (json_all(auth) + " " + json_all(value)).encode()),
                "split by a bare CR": (401, (broken(auth, "\r") + " " + broken(value, "\r")).encode()),
                "split by two LFs": (401, (broken(auth, "\n\n") + " " + broken(value, "\n\n")).encode()),
                "split by spaces and tabs": (401, (broken(auth, " \t ") + " " + broken(value, "\t  ")).encode()),
                "split by a JSON \\n escape": (401, (broken(auth, "\\n") + " " + broken(value, "\\n")).encode()),
                "split by JSON \\r\\n and \\t escapes": (401, (broken(auth, "\\r\\n") + " " + broken(value, "\\t")).encode()),
                "in UTF-16": (401, (auth + " " + value).encode("utf-16-le")),
                "in UTF-32": (401, (auth + " " + value).encode("utf-32-be")),
                "JSON-escaped in UTF-16": (500, json.dumps({"authorization": auth, "value": value}).encode("utf-16-be")),
                "with HTML entities": (401, html.escape(auth + " " + value).replace("&#x27;", "&apos;").encode()),
                "with numeric HTML entities": (401, numeric(auth + " " + value).encode()),
                "as hex": (401, (auth.encode().hex() + " " + value.encode().hex().upper()).encode()),
                "as base64": (401, in_base64((auth[len("Bearer "):], value), base64.b64encode).encode()),
                "as URL-safe base64 without padding": (401, in_base64((auth[len("Bearer "):], value), url_safe).encode())}
    mode = {}

    def answer(h, p, b):
        if h.command == "GET" and mode["command"] == "variable":
            return 200, b"true" if "/folders/exists/" in p else b"false", "application/json"
        code, data = echo(h, b)[mode["now"]]
        return code, data, "text/plain"
    server = FakeServer(answer)
    problems = []
    try:
        with tempfile.TemporaryDirectory() as folder:
            value_file = Path(folder) / "value"
            value_file.write_text(ECHO_VALUE + "\n", encoding="utf-8")
            env = dict(NO_PROXY, WINDMILL_URL=server.url, WINDMILL_WORKSPACE="lab", WINDMILL_TOKEN=ECHO_TOKEN)
            for kind in ("as sent", "URL-encoded", "JSON-escaped", "cut at 300", "in another case", "split by a newline",
                         "split by a CRLF and a space", "JSON with \\/ for a slash", "JSON with \\u003c for <",
                         "JSON with \\uXXXX for each other character", "split by a bare CR", "split by two LFs",
                         "split by spaces and tabs", "split by a JSON \\n escape", "split by JSON \\r\\n and \\t escapes",
                         "in UTF-16", "in UTF-32", "JSON-escaped in UTF-16", "with HTML entities",
                         "with numeric HTML entities", "as hex", "as base64", "as URL-safe base64 without padding"):
                mode["now"] = kind
                for argv in (["push"], ["variable", "f/lab/step_runner_url", "--value-file", str(value_file)]):
                    mode["command"] = argv[0]
                    name, out, err, code = f"{argv[0]} with an echo {kind}", io.StringIO(), io.StringIO(), None
                    with mock.patch.dict(os.environ, env), contextlib.redirect_stderr(err), mock.patch.object(push.time, "sleep"):
                        try:
                            code = push.main(argv, out)
                        except Exception:
                            traceback.print_exc()
                    shown = out.getvalue() + err.getvalue()
                    echo_code = 500 if kind == "URL-encoded" or kind.startswith("JSON") else 401
                    if "Traceback" in shown:
                        problems.append(f"{name}: ends with a traceback")
                    if code != 1 or f"answered {echo_code}" not in shown:
                        problems.append(f"{name}: answered {code} and printed {shown!r}, and must answer 1 with {echo_code}")
                    for what, secret in (("the token", ECHO_TOKEN), ("the value", ECHO_VALUE)):
                        seen = {view[i:i + 8] for view in (folded(shown), folded(html.unescape(shown))) for i in range(len(view) - 7)}
                        pieces = sorted({form[i:i + 8] for form in map(folded, forms_of(secret)) for i in range(len(form) - 7)}
                                        & seen)
                        if pieces:
                            problems.append(f"{name}: printed {len(pieces)} parts of {what}, such as {pieces[0]!r}")
    finally:
        server.close()
    return problems


def hide_problems(push):
    """What goes wrong when Api.hide reads a text by itself (field-1's merge review of PR 341), on test values:
    - A token of 1, 2, 3 or 7 bytes: only its echo is hidden, and its hex and its base64 stay. A token of 8 bytes: its echo,
      its hex and its base64 are hidden.
    - The base64 of a token with random bytes before and after it, at each offset, standard and URL-safe, with and without
      padding. What is shown must be the base64 with the characters from bit 8 * offset, rounded up to a whole character, to
      the last whole character of the token replaced, and no others. The characters just outside them must be seen to
      change with the bytes around the token, so that no fixed pattern can take them out.
    - A value with a line break and runs of spaces, echoed with each run as one space, and with a CRLF for the line break.
    - A value of 500 characters, echoed at character 50 or 290, as it is, as hex, and in base64 with a CRLF after every 76
      characters: hidden, with the rest of the answer.
    - A value after 30 echoes of the token, at character 600 of the text and 270 of what is shown: hidden, and the text
      after it kept.
    - From field-1's review of PR 369: a value with a quote, a backslash and a tab, JSON-quoted, %-encoded, as \\uXXXX,
      with named and with numeric HTML entities, in UTF-16 and UTF-32 of each byte order. Each form of two or more
      characters then has NULs inside: hidden. And the value U+4100, which is A with NULs in UTF-16 and UTF-32: its echo
      in each of these is hidden, and it hides no a of a text in UTF-8.
    - From #403: a value at character 1000 of an answer of 2019 characters. hide() must try a match at each of the first
      300 characters, and at no other place. So the value is not looked for, and a long answer costs no more than a short
      one. A pattern that notes each place where hide() tries a match sees it.
    - From #408: a value with spaces, a +, a % and the text %20, and the same value with a backslash. Each is echoed as it
      is, JSON-quoted, URL-encoded by quote with and without its safe slash, form-encoded by quote_plus and with HTML
      entities, in UTF-8 and in UTF-16-LE: hidden. Then the count of patterns that hide() builds for a text. A text with a
      + or a %, and a separator inside it, gets two, and four with a backslash too. Any other text gets as many as before
      #408. A wrapped spelled() counts them.
    - From #410 and field-1's review of PR 409 at 76bbb7e: a value with spaces, an &, the text &#32; and the text &#x20;,
      and the same value with a backslash, a + and a % too. Each is echoed as it is, JSON-quoted, URL-encoded by quote with
      and without its safe slash and with a safe +, form-encoded by quote_plus, with HTML entities and with numeric HTML
      entities, in UTF-8 and in UTF-16-LE: hidden. Then field-1's two inputs, which quote with a safe + writes with a + as
      it is and a space or a line break as a %-form. Then the count of patterns for a text with an &, with a + and a %, with
      all four signs, and with U+2B00 or U+5C00, whose forms in UTF-16 hold a + or a backslash. Last, a value with U+0909,
      U+2020 and U+200D, whose forms in UTF-16 and UTF-32 are separators only, in UTF-16 and UTF-32: hidden. So is the
      value U+2020 U+2020, which apart() reads as separators only, in UTF-16-LE, and in UTF-8 with a line break between.
      Two URL-encoded values, one with U+0909 and a %, and one with a space and the text %20: hidden whole. A pattern that
      reads the % as it is matches a part of each, with the run read as none, so the encoded patterns come first.
    - The limit of the README for U+5C00, which erik-session accepted on PR 409: a value with U+5C00 and a line break,
      written by json.dumps with ensure_ascii off and by repr. In UTF-16 and UTF-32 of each byte order, each echo is shown
      as it is, because the JSON pattern leaves out the form of U+5C00 that holds a backslash. In UTF-8 each is hidden.
    - From field-1's review of PR 409 at 4e34e89: the token, a backslash, a space, a CR and L+UEk&#x20;sk, JSON-quoted twice,
      in UTF-8 and in UTF-16 and UTF-32 of each byte order. It is hidden whole, between the \\" at its two ends (#684).
      Before #684 it was hidden only from the backslash of the \\\\r of its CR on. Then a value with a backslash and a line
      break, echoed with the backslash as it is and the line break as \\n, and the same value with a backslash after the
      line break: hidden.
    - From field-1's review of PR 409 at f650023, values JSON-quoted twice, in UTF-8 and in UTF-16 of each byte order, and
      the two short ones in UTF-32 of each byte order too. field-1's value, a backslash, a CR and an LF, a backslash and a
      CR, a backslash, a CR and an LF, a q and a space. The same runs three times, with 9 backslashes. Ten backslashes in
      five pairs, each pair with a CR and an LF after it, and Kq. A value of an r, two backslashes, a CR, a backslash and a
      B. Each echo is hidden whole, between the \\" at its two ends, as the token above (#684). Before #684, only its last
      10, 25, 27 and 6 characters were hidden, by read_both(). Then a value with a NUL in a repr echo, which writes the NUL
      as \\x00: hidden. Main shows it.
    - From field-1's review of PR 409 at d2c4626, in UTF-8 and in UTF-16-LE: a value with one backslash, in an echo that
      writes it as it is and a line break in another run as \\n, and values with 2, 9, 12 and 16 backslashes, in a plain
      echo that writes every second one of them as \\\\. Each is hidden, as main hides it. At d2c4626 the first and the
      last three were shown: the reading of hide() before #403 was only for 2 to 8 backslashes.
    - From field-1's review of PR 409 at 1382e39, where read_both() came to read a run in one step, and from #570, where
      it came to read a run in one step to each place that can start the next character. Each of these is in UTF-8 and
      in UTF-16-LE. First x, U+0A41, a backslash and a q, with U+0A41 as an LF and an A after a \\t. Then the same with
      U+4120 as a space and an A. Then x, a backslash, an n, a space and a q, with a \\t before the backslash, and that
      backslash and the n as the escape \\n. Then x, a backslash, a y, a backslash, an N and a q, with the first backslash
      as \\\\, and the second one and the N as the escape \\n after a space. Then the same with U+6E41 for the N, as nA.
      Each is hidden, as main hides it. Then x, U+12800, a backslash and a q in UTF-16-LE, with U+12800 after a \\t:
      hidden, as main hides it. Then x, a backslash, a y and a backslash, with the last backslash as the backslash of an
      escape \\n after a space: hidden from the x to that backslash, as main hides it. Last, x, the escape \\n, an A, a
      backslash and a q is not an echo of x, U+6E41, a backslash and a q: shown, as main shows it.
    - The pattern of a plain echo alone, for three echoes that read_both() reads too: a backslash as it is and then a
      JSON escape in the run just after it (json_run()), the same with a backslash just after the run, and a JSON escape
      between a backslash and the next character of the text. Each must match whole."""
    problems = []

    def shown(text, token, *values):
        api = push.Api("http://127.0.0.1:1", "lab", token)
        api.hidden.extend(values)
        return api.hide(text)

    def expect(name, got, want):
        if got != want:
            problems.append(f"{name}: shows {got!r}, and must show {want!r}")

    def wide(code, before, echo, after):
        """The text before, echo and after in code, as UTF-8 decodes it, and what must be shown of it: the same with the
        echo from its first character that is not a NUL to its last one replaced by HIDDEN."""
        before, coded, after = (text.encode(code).decode("utf-8", "replace") for text in (before, echo, after))
        start, end = len(coded) - len(coded.lstrip("\x00")), len(coded.rstrip("\x00"))
        return before + coded + after, before + coded[:start] + HIDDEN + coded[end:] + after

    for token in ("J", "Jx", "Jx7", "Jx7Jx7J", "Jx7Jx7Jx"):
        data = token.encode()
        hexed, coded = data.hex(), base64.b64encode(data).decode()
        text = f"failed: {token} at /w/lab; hex {hexed}, base64 {coded}"
        if len(data) >= 8:
            # At offset 0, the first 8 * n // 6 characters of the base64 hold only bits of the token.
            hexed, coded = HIDDEN, HIDDEN + coded[8 * len(data) // 6:]
        expect(f"the token {token}", shown(text, token), f"failed: {HIDDEN} at /w/lab; hex {hexed}, base64 {coded}")
    token = "test~~~???>>>token"
    data, rnd, ends = token.encode(), random.Random(341), {}
    for trial in range(36):
        before, after = rnd.randbytes(trial % 3 + 3 * rnd.randrange(3)), rnd.randbytes(rnd.randrange(5))
        offset = len(before) % 3
        start, end = -(-8 * len(before) // 6), 8 * (len(before) + len(data)) // 6
        for alphabet, encode in (("standard", base64.b64encode), ("URL-safe", base64.urlsafe_b64encode)):
            for padding in ("with", "without"):
                coded = encode(before + data + after).decode()
                coded = coded if padding == "with" else coded.rstrip("=")
                expect(f"base64 at offset {offset}, {alphabet}, {padding} padding", shown(coded, token),
                       coded[:start] + HIDDEN + coded[end:])
                ends.setdefault((offset, "before"), set()).add(coded[start - 1:start])
                ends.setdefault((offset, "after"), set()).add(coded[end:end + 1])
    for (offset, side), seen in sorted(ends.items()):
        if len(seen) < 2:
            problems.append(f"base64 at offset {offset}: the character {side} the token is always {seen}, so the test "
                            "leaves out a character that holds bits of the token only")
    value = "test-value:\n    indented  twice"
    for name, echo in (("each run of spaces as one space", " ".join(value.split())),
                       ("a CRLF for the line break", value.replace("\n", "\r\n"))):
        expect(f"a value with {name}", shown(f"<{echo}>", "test-token-for-hide", value), f"<{HIDDEN}>")
    value = "".join(rnd.choices(string.ascii_letters + string.digits, k=500))
    lines = base64.encodebytes(("?" + value).encode()).decode().replace("\n", "\r\n")
    for at in (50, 290):
        for form, echo, start in (("as it is", value, 0), ("as hex", value.encode().hex(), 0),
                                  ("in base64 with a CRLF after every 76 characters", lines, 2)):
            expect(f"a value of 500 characters {form} at character {at}",
                   shown("-" * at + echo + "|after", "test-token-for-hide", value), "-" * at + echo[:start] + HIDDEN)
    token = "test-token-for-hide"
    expect("a value after 30 echoes of the token", shown((token + ",") * 30 + "test-value-for-hide|after", token,
                                                         "test-value-for-hide"), (HIDDEN + ",") * 30 + HIDDEN + "|after")
    value = "test \"q\"\t'a\\b' <d> &e"
    for code in ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"):
        for form, echo in (("JSON-quoted", json.dumps(value)[1:-1]), ("%-encoded", urllib.parse.quote(value, safe="")),
                           ("as \\uXXXX", json_all(value)[1:-1]), ("with HTML entities", html.escape(value)),
                           ("with numeric HTML entities", numeric(value))):
            text, want = wide(code, "echo: ", echo, " end")
            expect(f"a value {form} in {code.upper()}", shown(text, token, value), want)
        text, want = wide(code, "x ", "\u4100", " y")
        expect(f"the value U+4100 in {code.upper()}", shown(text, token, "\u4100"), want)
    expect("the value U+4100 in UTF-8", shown("an apple a day", token, "\u4100"), "an apple a day")
    for name, value in (("spaces, + and %", "test a+b 50% off %20 c"), ("spaces, +, % and a backslash", "test a+b 50% off %20 c\\d")):
        for form, echo in (("as it is", value), ("JSON-quoted", json.dumps(value)[1:-1]), ("URL-encoded", urllib.parse.quote(value)),
                           ("URL-encoded with no safe character", urllib.parse.quote(value, safe="")),
                           ("form-encoded", urllib.parse.quote_plus(value)), ("with HTML entities", html.escape(value))):
            for code in ("utf-8", "utf-16-le"):
                text, want = wide(code, "echo: ", echo, " end")
                expect(f"a value with {name} {form} in {code.upper()}", shown(text, token, value), want)
    for name, value in (("spaces, & and &#32;", "test a&b &#32; c&#x20;d"),
                        ("spaces, &, &#32;, a backslash, a + and a %", "test a&b &#32; c+d 5% \\e")):
        for form, echo in (("as it is", value), ("JSON-quoted", json.dumps(value)[1:-1]), ("URL-encoded", urllib.parse.quote(value)),
                           ("URL-encoded with no safe character", urllib.parse.quote(value, safe="")),
                           ("URL-encoded with + safe", urllib.parse.quote(value, safe="/+")),
                           ("form-encoded", urllib.parse.quote_plus(value)), ("with HTML entities", html.escape(value)),
                           ("with numeric HTML entities", numeric(value))):
            for code in ("utf-8", "utf-16-le"):
                text, want = wide(code, "echo: ", echo, " end")
                expect(f"a value with {name} {form} in {code.upper()}", shown(text, token, value), want)
    value = "test\u0909value \u2020 x\u200dy"
    for code in ("utf-16-le", "utf-16-be", "utf-32-le"):
        for form, echo in (("as it is", value), ("with HTML entities", html.escape(value))):
            text, want = wide(code, "echo: ", echo, " end")
            expect(f"a value with U+0909, U+2020 and U+200D {form} in {code.upper()}", shown(text, token, value), want)
    text, want = wide("utf-16-le", "echo:", "\u2020\u2020", "|end")
    expect("the value U+2020 U+2020 in UTF-16-LE", shown(text, token, "\u2020\u2020"), want)
    expect("the value U+2020 U+2020 with a line break between", shown("echo: \u2020\n\u2020|end", token, "\u2020\u2020"),
           f"echo: {HIDDEN}|end")
    value = "test\u5c00va\nlue"
    for form, echo in (("JSON-quoted, not ASCII", json.dumps(value, ensure_ascii=False)[1:-1]),
                       ("as repr writes it", repr(value)[1:-1])):
        for code in ("utf-8", "utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"):
            text, want = wide(code, "echo: ", echo, " end")
            # The limit of the README: in UTF-16 and UTF-32 this echo is shown as it is.
            expect(f"a value with U+5C00 and a line break {form} in {code.upper()}", shown(text, token, value),
                   want if code == "utf-8" else text)
    expect("a value with U+0909 and a % URL-encoded", shown("echo: test%E0%A4%89%25E end", token, "test\u0909%E"),
           f"echo: {HIDDEN} end")
    expect("a value with a space and the text %20 URL-encoded", shown("echo: test%20%2520 end", token, "test %20"),
           f"echo: {HIDDEN} end")
    expect("field-1's value R+K f+i URL-encoded with + safe", shown("echo: R+K%20f+i end", token, "R+K f+i"),
           f"echo: {HIDDEN} end")
    expect("field-1's token URL-encoded with + safe", shown("echo: kRz%20%0A%20%09%20EF+HL%27 end", "kRz \n \t EF+HL'"),
           f"echo: {HIDDEN} end")
    # field-1's token of PR 409 at 4e34e89. An answer with two backslashes in a row gets the secret JSON-quoted once read
    # as a secret of its own, so its echo JSON-quoted twice is hidden whole, between the \" at its ends (#684). Before
    # #684, the echo was hidden only from the \\r of its CR on.
    secret = "\\ \rL+UEk&#x20;sk"
    twice = json.dumps(json.dumps(secret))[1:-1]
    for code in ("utf-8", "utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"):
        text, want = wide(code, "bad value " + twice[:2], twice[2:-2], twice[-2:] + " end")
        expect(f"field-1's token with a backslash, a space and a CR, JSON-quoted twice, in {code.upper()}", shown(text, secret),
               want)
    for name, value in (("a backslash and a line break", "test\\\nvalue"),
                        ("a backslash, a line break and a backslash", "test\\\n\\value")):
        for code in ("utf-8", "utf-16-le"):
            text, hidden = wide(code, "echo: ", value.replace("\n", "\\n"), " end")
            expect(f"a value with {name}, the line break as \\n, in {code.upper()}", shown(text, token, value), hidden)
    # field-1's values of PR 409 at f650023, JSON-quoted twice. Each is hidden whole, from the \" at its start to its end
    # before the closing \", as above (#684). Before #684, only a part just before the closing \" was hidden.
    runs = "\\\r\n\\\r\\\r\n"
    for name, value in (("field-1's value with three backslashes", runs + "q "),
                        ("field-1's value three times, with 9 backslashes", runs * 3 + "q "),
                        ("ten backslashes in pairs, each with a CR and an LF", "\\\\\r\n" * 5 + "Kq"),
                        ("an r, two backslashes, a CR, a backslash and a B", "r\\\\\r\\B")):
        twice = json.dumps(json.dumps(value))[1:-1]
        end = len(twice) - (3 if value.endswith(" ") else 2)
        # In UTF-32, an echo of 70 characters or more passes the SHOWN characters that hide() gives.
        for code in ("utf-8", "utf-16-le", "utf-16-be", *(("utf-32-le", "utf-32-be") if len(twice) < 70 else ())):
            text, want = wide(code, "got " + twice[:2], twice[2:end], twice[end:] + " end")
            expect(f"{name}, JSON-quoted twice, in {code.upper()}", shown(text, token, value), want)
    text = repr("test\x00value")[1:-1]
    expect("a value with a NUL in a repr echo", shown(f"echo: {text} end", token, "test\x00value"), f"echo: {HIDDEN} end")
    value = "a\\b\ncd-value"
    for code in ("utf-8", "utf-16-le"):
        text, want = wide(code, "got ", value.replace("\n", "\\n"), " end")
        expect(f"a value with one backslash, as it is, and a line break as \\n, in {code.upper()}", shown(text, token, value),
               want)
    for count in (2, 9, 12, 16):
        value = "test" + "-\\" * count + "-value"
        # A plain echo that writes every second backslash as \\.
        first, *parts = value.split("\\")
        echo = first + "".join(("\\\\" if at % 2 else "\\") + part for at, part in enumerate(parts))
        for code in ("utf-8", "utf-16-le"):
            text, want = wide(code, "got ", echo, " end")
            expect(f"a value with {count} backslashes, every second one as \\\\, in {code.upper()}", shown(text, token, value),
                   want)
    # read_both() reads a run in one step (field-1's review of PR 409 at 1382e39, and #570), to each place inside it that
    # can start the next character. Such a place is a form of U+0A41 in UTF-16-BE, which starts with an LF, or of U+4120
    # in UTF-16-LE, which starts with a space. It is also the backslash of an escape \n, as the backslash of the value
    # before its n. That n can also be an N, or the n of U+6E41, which is nA in UTF-16-BE. Each echo is in UTF-8 and in
    # UTF-16-LE, and main and ce1d8eb hide each of them.
    for name, value, echo in (("x, U+0A41, a backslash and a q, with U+0A41 as an LF and an A after a \\t", "x\u0a41\\q",
                               "x\\t\nA\\ q"),
                              ("x, U+4120, a backslash and a q, with U+4120 as a space and an A after a \\t", "x\u4120\\q",
                               "x\\t A\\ q"),
                              ("x, a backslash, an n, a space and a q, with a \\t before the backslash", "x\\n q", "x\\t\\n q"),
                              ("x, a backslash, a y, a backslash, an N and a q, with the first backslash as \\\\, and the "
                               "second one and the N as the escape \\n after a space", "x\\y\\Nq", "x\\\\y \\nq"),
                              ("x, a backslash, a y, a backslash, U+6E41 and a q, with the first backslash as \\\\, and the "
                               "second one and U+6E41 as the escape \\n and an A after a space", "x\\y\\\u6e41q",
                               "x\\\\y \\nA q")):
        for code in ("utf-8", "utf-16-le"):
            text, want = wide(code, "said ", echo, " end")
            expect(f"a value of {name}, in {code.upper()}", shown(text, token, value), want)
    # U+12800 in UTF-16-LE is an LF, U+FFFD, a NUL and U+FFFD: a form of three characters after the NULs are left out,
    # which starts with a SEPARATOR. read_both() reads it from the LF at the end of the run. main and ce1d8eb hide it.
    text, want = wide("utf-16-le", "said ", "x\\t\U00012800\\ q", " end")
    expect("a value of x, U+12800, a backslash and a q, with U+12800 after a \\t, in UTF-16-LE",
           shown(text, token, "x\U00012800\\q"), want)
    # The last backslash of the value as the backslash of an escape inside a run (#570, the plant of ce1d8eb:328). No
    # pattern of echoes() reads this echo, and main hides it from the x to that backslash.
    expect("a value of x, a backslash, a y and a backslash, with the first backslash as \\\\ and the last one as the "
           "backslash of an escape \\n after a space", shown("said x\\\\y \\nZ end", token, "x\\y\\"), f"said {HIDDEN}nZ end")
    # The letter of an escape \n in a run is not also the n of a form of the next character: x, the escape \n, A, a
    # backslash and a q is not an echo of x, U+6E41, a backslash and a q. main and ce1d8eb show it.
    expect("a value of x, U+6E41, a backslash and a q, and an answer of x, the escape \\n, an A, a backslash and a q",
           shown("said x\\nA\\q end", token, "x\u6e41\\q"), "said x\\nA\\q end")
    for name, value, echo in (("a backslash and a CR, the CR as \\r", "\\\rX", "\\\\rX"),
                              ("a backslash, a CR and a backslash, the CR as \\r", "\\\r\\X", "\\\\r\\X"),
                              ("a backslash and an a, with a line break as \\n between them", "\\aX", "\\\\naX")):
        if not re.fullmatch(push.spelled(value, "", plain=True), echo, re.IGNORECASE):
            problems.append(f"the pattern of a plain echo of {name}: does not match {echo!r} whole")
    for value, families in (("test value&for hide", 2), ("test-value&for-hide ", 1), ("test value+for%hide", 4),
                            ("test\tvalue&for\\hide+x%y", 16), ("test value\u2b00for", 2), ("test\u5c00value", 2)):
        with mock.patch.object(push, "spelled", wraps=push.spelled) as spelled:
            shown(value, token, value)
        made = sum(call.args[0] == value for call in spelled.call_args_list)
        if made != families:
            problems.append(f"the value {value!r}: hide() builds {made} patterns for it, and must build {families}")
    for value, families in (("test-value+for%hide ", 1), ("test value for hide", 1), ("test-value\\for+hide", 2),
                            ("test value+for hide", 2), ("test\tvalue%for\\hide", 4)):
        with mock.patch.object(push, "spelled", wraps=push.spelled) as spelled:
            shown(value, token, value)
        made = sum(call.args[0] == value for call in spelled.call_args_list)
        if made != families:
            problems.append(f"the value {value!r}: hide() builds {made} patterns for it, and must build {families}")
    tried = []

    class Tried:
        """re for push.py, whose compile gives a pattern that notes each place where hide() tries a match."""
        def __getattr__(self, name):
            return getattr(re, name)

        def compile(self, *args):
            pattern = re.compile(*args)

            class Noted:
                def match(self, text, at):
                    tried.append(at)
                    return pattern.match(text, at)
            return Noted()
    with mock.patch.object(push, "re", Tried()):
        got = shown("-" * 1000 + "test-value-for-hide" + "-" * 1000, token, "test-value-for-hide")
    expect("a value at character 1000 of a long answer", got, "-" * 300)
    if tried != list(range(300)):
        problems.append(f"a value at character 1000 of a long answer: hide() tries a match at {len(tried)} places, the last "
                        f"at {max(tried, default=None)}, and must try one at each of the first 300 characters only")
    return problems


# Run by time_problems in a process of its own. It loads the push.py at argv[1]. For each [name, value, text, want] of
# stdin, it prints the name, then how long Api.hide took on the text with the value hidden, what it showed, the best of 3
# more hide() calls with the pattern already compiled, and how long the compile took. A wrapped re keeps each compiled
# pattern and times its compile. The first hide() runs 3 times, each with no pattern kept, so each compiles it again, and
# the best of the 3 counts. Each time is the CPU time of the process, so a busy box, where the process waits for a CPU,
# does not add to it. The stops are CPU time too: a timer of CPU time ends the process with STOPPED when one hide() runs
# argv[2] seconds of CPU time, and with SPENT when the process has run argv[3] seconds of CPU time in all. The re module
# looks for signals as it matches, so the timer also stops a long match. Where there is no such timer (Windows),
# faulthandler stops the process when one hide() runs 6 times argv[2] in wall time. A plant gives two more: the bound of
# a first hide() and of a hide() with the pattern compiled. Its case fails at the first hide() that passes its bound,
# so the process ends there.
TIMED_HIDE = r"""
import faulthandler, importlib.util, json, os, re, signal, sys, time
spec = importlib.util.spec_from_file_location("timed_push", sys.argv[1])
push = importlib.util.module_from_spec(spec)
spec.loader.exec_module(push)
stop, spent = float(sys.argv[2]), float(sys.argv[3])
bounds = [float(bound) for bound in sys.argv[4:6]]
kept, compiles = {}, []


class Kept:
    def __getattr__(self, name):
        return getattr(re, name)

    def compile(self, *args):
        if args not in kept:
            start = time.process_time()
            kept[args] = re.compile(*args)
            compiles.append(time.process_time() - start)
        return kept[args]


def watch(seconds):
    # The timer ends the process with 4 when it was set to what is left of spent, and with 3 when it was set to stop.
    global answer
    if hasattr(signal, "setitimer"):
        left = spent - time.process_time()
        answer = 4 if seconds and left < seconds else 3
        signal.setitimer(signal.ITIMER_PROF, seconds and max(min(seconds, left), 0.001))
    elif seconds:
        faulthandler.dump_traceback_later(6 * seconds, exit=True)
    else:
        faulthandler.cancel_dump_traceback_later()


answer = 3
if hasattr(signal, "setitimer"):
    signal.signal(signal.SIGPROF, lambda *_: os._exit(answer))
push.re = Kept()
for name, value, text, want in json.load(sys.stdin):
    api = push.Api("http://127.0.0.1:1", "lab", "test-token-for-time")
    api.hidden.append(value)
    print(json.dumps(name), flush=True)
    firsts = []
    for _ in range(3):
        kept.clear()
        re.purge()
        compiles.clear()
        watch(stop)
        start = time.process_time()
        shown = api.hide(text)
        firsts.append(time.process_time() - start)
        if bounds and firsts[-1] >= bounds[0]:
            break
    took = min(firsts)
    matches = []
    for _ in range(0 if bounds and took >= bounds[0] else 3):
        watch(stop)
        start = time.process_time()
        api.hide(text)
        matches.append(time.process_time() - start)
        if bounds and matches[-1] >= bounds[1]:
            break
    watch(0)
    print(json.dumps([took, shown, min(matches, default=0.0), sum(compiles)]), flush=True)
    if bounds and (took >= bounds[0] or min(matches) >= bounds[1]):
        break
"""


# What TIMED_HIDE answers when its timer stops it after one hide() or after all of its CPU time, the CPU time of a
# process in all, and the wall time after which the test stops it. A busy box can keep a process waiting for a CPU for
# much longer than it runs, so this wall time is only for a process that does not end. Windows has no timer of CPU time,
# so there the test stops a process after 2 times its CPU time in all, in wall time.
STOPPED, SPENT, CPU, WALL = 3, 4, 60, 600


def time_problems(push):
    """How long Api.hide takes on an echo of a run of backslashes (#403), in a process of its own. On main before #403, a
    backslash of an echo could be a backslash of the value or a half of its \\\\. So a cut echo of n backslashes took time
    that doubled per backslash: 24 backslashes took 23 s. The value is 40 backslashes and a q. Its echo is JSON-quoted or
    as it is, whole or cut before the q, in UTF-8 and in UTF-16-LE. Two more values are x, 40 times \\n or \\t and a tab,
    and a q, each with its echo as it is and cut before the q. Each \\n and \\t is a backslash and a letter. There a
    backslash could be one of the value or the start of a JSON escape between two characters. Last, cut echoes of 100
    and of 160 backslashes and a q, JSON-quoted, in UTF-8: read_both() reads each of its backslashes in both ways, and
    keeps what it has read, so its time grows with the length of the echo times the length of the value. A read_both()
    that keeps nothing takes about 1.2 s of CPU time at 100 and about 4.6 s at 160, so the plant of it names the echo of
    160, which fails its bound on a fast machine too (field-1's note on PR 409 at 80652af). Each hide() must end in under
    1 second of CPU time. Each whole echo must show HIDDEN, with the NUL after it in UTF-16-LE. The process stops itself
    when one hide() runs 10 s of CPU time or when it has run CPU seconds in all, and the test stops it after WALL seconds.
    The time is read in the process, so its start does not count."""
    run = "\\" * 40
    echoes = []
    for code in ("utf-8", "utf-16-le"):
        for form, echo in (("JSON-quoted", json.dumps(run + "q")[1:-1]), ("as it is", run + "q")):
            for cut in ("whole", "cut"):
                text = (echo if cut == "whole" else echo[:-1]).encode(code).decode("utf-8", "replace")
                # A whole echo is hidden up to its last character that is not a NUL.
                want = HIDDEN + text[len(text.rstrip("\x00")):] if cut == "whole" else None
                echoes.append([f"a {cut} echo of 40 backslashes {form} in {code.upper()}", run + "q", text, want])
    for unit, what in (("\\n", "\\n"), ("\\t\t", "\\t and a tab")):
        value = "x" + unit * 40 + "q"
        echoes.append([f"a cut echo of x and 40 times {what} as it is in UTF-8", value, value[:-1], None])
    for n in (100, 160):
        value = "\\" * n + "q"
        echoes.append([f"a cut echo of {n} backslashes JSON-quoted in UTF-8", value, json.dumps(value)[1:-2], None])
    return timed_problems(push, echoes)


def pair_problems(push):
    """How long Api.hide takes on an echo of a run of pairs of a space and a + or a %20 (#408), in a process of its own.
    Before #408, a + of an echo could be a space of the value or its +, and a %20 a space or its %, 2 and 0. So an echo of
    n pairs, whole or cut, took time that doubled per pair: 26 pairs of a space and a + took 7.5 s. The values are x, 40
    times a space and a + or a space and a %20, and a q. Each echo is as it is, whole or cut before the q, in UTF-8 and in
    UTF-16-LE. One more value has a backslash after the x, so that hide() reads it in four patterns. Its echo is cut before
    the q, in UTF-8. Each hide() must take under 1 second, and each whole echo must show HIDDEN, with the NUL after it in
    UTF-16-LE. The times are read as in time_problems."""
    echoes = []
    for unit, what in ((" +", "a space and a +"), (" %20", "a space and a %20")):
        value = "x" + unit * 40 + "q"
        for code in ("utf-8", "utf-16-le"):
            for cut in ("whole", "cut"):
                text = (value if cut == "whole" else value[:-1]).encode(code).decode("utf-8", "replace")
                want = HIDDEN + text[len(text.rstrip("\x00")):] if cut == "whole" else None
                echoes.append([f"a {cut} echo of x and 40 times {what} as it is in {code.upper()}", value, text, want])
    value = "x\\" + " +" * 40 + "q"
    echoes.append(["a cut echo of x, a backslash and 40 times a space and a + as it is in UTF-8", value, value[:-1], None])
    return timed_problems(push, echoes)


# The worst run of each family of forms that Api.hide reads, for family_problems: what a unit is, the unit, how the echo
# writes the value, and the encoding of the echo. A run reads two ways when a form of one family is also text of the
# value, or when two families overlap. The fixes are in #403, #408 and #410, and a family with no such run is here as
# proof. So is the run just after a backslash, which a plain echo reads with the JSON escapes (field-1's review of PR
# 409 at 4e34e89).
FAMILY_RUNS = [
    ("a space and a letter", " a", "as it is", "utf-8"),
    ("a space and a NUL", " \x00", "as it is", "utf-16-le"),
    ("a backslash", "\\", "JSON-quoted", "utf-8"),
    ("the text \\n", "\\n", "as it is", "utf-8"),
    ("a backslash and a quote", '\\"', "JSON-quoted", "utf-8"),
    ("a space and the text \\u0020", " \\u0020", "as it is", "utf-8"),
    ("a space and the text \\/", " \\/", "JSON with \\/ for a slash", "utf-8"),
    ("a space and the text %20", " %20", "as it is", "utf-8"),
    ("a space and a +", " +", "as it is", "utf-8"),
    ("a space and a +", " +", "URL-encoded with + safe", "utf-8"),
    ("a space and the text &amp;", " &amp;", "as it is", "utf-8"),
    ("a space and the text &#32;", " &#32;", "as it is", "utf-8"),
    ("a space and the text &#32;", " &#32;", "as it is", "utf-16-le"),
    ("a space and the text &#x20;", " &#x20;", "as it is", "utf-8"),
    ("a space and the text &#032;", " &#032;", "as it is", "utf-8"),
    ("a tab and the text &#9;", "\t&#9;", "as it is", "utf-8"),
    ("an LF and the text &#10;", "\n&#10;", "as it is", "utf-8"),
    ("a CR and the text &#13;", "\r&#13;", "as it is", "utf-8"),
    ("a NUL and the text &#0;", "\x00&#0;", "as it is", "utf-8"),
    ("a space and the text &#60;", " &#60;", "as it is", "utf-8"),
    ("U+2000", "\u2000", "as it is", "utf-16-le"),
    ("U+2020", "\u2020", "as it is", "utf-16-le"),
    ("U+4100", "\u4100", "as it is", "utf-32-le"),
    ("a space and U+2B00", " \u2b00", "as it is", "utf-32-le"),
    ("a space, U+2600 and the text #32;", " \u2600#32;", "as it is", "utf-32-le"),
    ("U+6E5C", "\u6e5c", "as it is", "utf-32-le"),
    ("U+5C00 and an n", "\u5c00n", "as it is", "utf-16-be"),
    ("U+5C00 and an n", "\u5c00n", "as it is", "utf-16-le"),
    ("U+5C00 and an n", "\u5c00n", "as it is", "utf-32-le"),
    ("U+5C00 and an n", "\u5c00n", "as it is", "utf-32-be"),
    ("a backslash and a quote", '\\"', "JSON-quoted", "utf-16-le"),
    ("a space and a letter", " a", "as hex", "utf-8"),
    ("a space and a letter", " a", "in base64", "utf-8"),
    ("a space and a letter", " a", "in URL-safe base64", "utf-8"),
    ("the text \\N", "\\N", "as it is", "utf-8"),
    ("a backslash, a space and a CR", "\\ \r", "JSON-quoted twice", "utf-16-le"),
]


FAMILY_WRITES = {"as it is": lambda value: value, "JSON-quoted": lambda value: json.dumps(value)[1:-1],
                 "JSON-quoted twice": lambda value: json.dumps(json.dumps(value))[3:-3],
                 "JSON with \\/ for a slash": lambda value: json_slash(value)[1:-1],
                 "URL-encoded with + safe": lambda value: urllib.parse.quote(value, safe="/+"),
                 "as hex": lambda value: value.encode().hex(), "in base64": lambda value: base64.b64encode(value.encode()).decode(),
                 "in URL-safe base64": lambda value: url_safe(value.encode()).decode()}


def family_problems(push):
    """How long Api.hide takes on a cut echo of the worst run of each family of forms (#410), in a process of its own. The
    value is x, 40 units of FAMILY_RUNS and a q. Its echo is cut before the q, or before the last 4 characters as hex or
    base64. Each hide() must take under 1 second with the compile of its pattern. The best of 3 more hide() calls, with
    the pattern already compiled, must end in under 0.1 seconds. Before #410, a space of the value could be &#32; in an
    echo, and the value could hold the text &#32;. So a cut echo of 24 pairs of a space and &#32; took 4.6 s. So did each
    separator beside the text of its entity, and each form in UTF-16 or UTF-32 that a RUN or a sign rule also reads, such
    as the two spaces of U+2020 in UTF-16-LE or the lone + of U+2B00. Then there are whole echoes of 40 pairs of a space and
    &#32;, in UTF-8 and in UTF-16-LE, which must show HIDDEN, with the NUL after it in UTF-16-LE. Then a value with a
    backslash, a +, a % and 40 such pairs, which hide() reads in 16 patterns: its cut echo in UTF-8. Last, x, 8 times a
    backslash and a +, 40 such pairs and a q, JSON-quoted three times and cut before the q, in UTF-8. read_both() also
    reads it with each backslash as it is or as \\\\. Before these two, a cut echo of x, 35 pairs of U+2000 and the text
    of its entity, and a q: apart() reads U+2000 as a separator, so its entity is the #410 family too."""
    echoes = []
    for what, unit, form, code in FAMILY_RUNS:
        value = "x" + unit * 40 + "q"
        echo = FAMILY_WRITES[form](value)
        echo = echo[:-4] if form in ("as hex", "in base64", "in URL-safe base64") else echo[:-1]
        text = echo.encode(code, "surrogatepass").decode("utf-8", "replace")
        echoes.append([f"a cut echo of x, 40 times {what} and a q, {form}, in {code.upper()}", value, text, None])
    value = "x" + " &#32;" * 40 + "q"
    for code in ("utf-8", "utf-16-le"):
        text = value.encode(code).decode("utf-8", "replace")
        want = HIDDEN + text[len(text.rstrip("\x00")):]
        echoes.append([f"a whole echo of x, 40 times a space and the text &#32; and a q, as it is, in {code.upper()}",
                       value, text, want])
    value = "x" + "\u2000&#8192;" * 35 + "q"
    echoes.append(["a cut echo of x, 35 times U+2000 and the text &#8192; and a q, as it is, in UTF-8", value, value[:-1], None])
    value = "x\\+%" + " &#32;" * 40 + "q"
    echoes.append(["a cut echo of x, a backslash, a +, a %, 40 times a space and the text &#32; and a q, as it is, in UTF-8",
                   value, value[:-1], None])
    value = "x" + "\\+" * 8 + " &#32;" * 40 + "q"
    echo = json.dumps(json.dumps(json.dumps(value)))[1:-1]
    echoes.append(["a cut echo of x, 8 times a backslash and a +, 40 times a space and the text &#32; and a q, JSON-quoted "
                   "three times, in UTF-8", value, echo[:echo.rindex("q")], None])
    return timed_problems(push, echoes, match_under=0.1)


def long_run_problems(push):
    """How long Api.hide takes on an answer of about 1 MB with one long run between the first characters of the value
    and the rest (field-1's review of PR 409 at 1382e39, and #570). The value is aaaa, a backslash and zq. The answer is
    bad value and aaaa, and then 1,000,000 spaces, 250,000 times a tab, an LF, a CR and a NUL, or 500,000 JSON escapes
    \\n. At 1382e39 read_both() read such a run one part at a time, for each step that reaches it. So the spaces took
    about 11 s of CPU time, and about 0.2 s before PR 409. Then come the values of #570: four times U+0A41 or U+4120,
    a backslash and zq. The answer is the four characters and 1,000,000 spaces. A form of each of the two in UTF-16
    starts with a SEPARATOR, and ce1d8eb still read the run one part at a time for such a character. That took about
    10 s, and 0.35 s before PR 409. Each hide() must take under 3 s of CPU time with the compile."""
    runs = [("1,000,000 spaces", " " * 1_000_000), ("250,000 times a tab, an LF, a CR and a NUL", "\t\n\r\x00" * 250_000),
            ("500,000 JSON escapes \\n", "\\n" * 500_000)]
    echoes = [[f"an answer of aaaa and {what}", "aaaa\\zq", "bad value aaaa" + run, None] for what, run in runs]
    for name, four in (("U+0A41", "\u0a41" * 4), ("U+4120", "\u4120" * 4)):
        echoes.append([f"an answer of four times {name} and 1,000,000 spaces", four + "\\zq", four + " " * 1_000_000, None])
    return timed_problems(push, echoes, took_under=3)


def escape_run_problems(push):
    """How long Api.hide takes on a cut echo of a value with a backslash and an n, in a long run of JSON escapes \\n
    (#570). The value is aaaa, a backslash, an n and a q, as in a Windows path. The answer is bad value aaaa and 50,000
    escapes \\n. Each escape can be the backslash and the n of the value. Before PR 409, the pattern then read the
    rest of the run again after each escape, and at ce1d8eb read_both() did. So the time grew with the square of the
    length: about 0.35 s for 5,000 escapes, and 5 to 6 s for 20,000. With the 50,000 here, one hide() runs past the
    stop of 10 s on each. Each hide() must take under 3 s of CPU time with the compile."""
    echoes = [["an answer of aaaa and 50,000 JSON escapes \\n, for the value aaaa, a backslash, an n and a q", "aaaa\\nq",
               "bad value aaaa" + "\\n" * 50_000, None]]
    return timed_problems(push, echoes, took_under=3)


def walked(reading, text, at, seen):
    """The end of the match of a reading of both_steps() that starts at at, with each run read one part at a time, as
    read_both() read it before field-1's review of PR 409 at 1382e39. That is slow for a long run, and it needs no
    run_starts() and no Runs. read_both_problems compares read_both() with it."""
    steps, tail, longer = reading
    todo = [(0, at)]
    while todo:
        step, place = todo[-1]
        if (step, place) in seen:
            todo.pop()
            continue
        run, forms = steps[step][:2] if step < len(steps) else (tail, None)
        ways = []
        if run and run[0].match(text, place):
            ways += [(step, found.end()) for found in (one.match(text, place) for one in run[1]) if found]
        if forms and forms[0].match(text, place):
            ways += [(step + 1, found.end()) for found in (one.match(text, place) for one in forms[1]) if found]
        ways = [way for way in ways if way[1] > place]
        waiting = [way for way in ways if way not in seen]
        if waiting:
            todo.extend(waiting)
            continue
        end = max([seen[way] for way in ways] + ([place] if step == len(steps) else []), default=-1)
        seen[step, place] = len(text) if longer and end >= 0 else end
        todo.pop()
    return seen[0, at]


# The pieces of the values and the answers of read_both_problems. The values have letters that an escape can hold,
# backslashes, separators, U+2020, and characters whose forms in UTF-16 start with a separator or with an n: U+0A41,
# U+4120, U+6E41 and U+0A6E. The answers also have escapes with NULs inside, runs of NULs, and forms of these characters.
BOTH_VALUE_PIECES = ["x", "y", "n", "N", "q", "\\", "\\", " ", "\t", "\u0a41", "\u4120", "\u6e41", "\u0a6e",
                     "\u2020"]


BOTH_TEXT_PIECES = ["x", "y", "n", "N", "q", "A", "\\", "\\\\", " ", "  ", "\t", "\n", "\r", "\x00", "\x00\x00", "\\n",
                    "\\N", "\\t", "\\r", "\\\x00n", "\\\x00\x00r", " \\n", "\\n ", "\nA", " A", "A\n", "nA", "\nn", "n\n",
                    "\n\x00A"]


def read_both_problems(push):
    """What goes wrong when read_both() reads a run of GAP in one step, to each place in it where the next character of
    the value can start (#570). Each end of a match must be the end that walked() gives, which reads each run one part
    at a time. There are 800 values and answers made at random from BOTH_VALUE_PIECES and BOTH_TEXT_PIECES, with a
    fixed seed. Each value has a backslash. Each answer holds a form of each character of the value, with pieces before
    them, and 3 in 10 of the answers are in UTF-16-LE. Each answer is read from each of its places in turn, as hide()
    reads it, with one memo and one Runs for all of them."""
    rnd, problems = random.Random(570), []
    for _ in range(800):
        value = "".join(rnd.choice(BOTH_VALUE_PIECES) for _ in range(rnd.randrange(2, 6)))
        if "\\" not in value.strip(push.SEPARATORS):
            value = "x\\" + value
        parts = []
        for char in value:
            parts.append(rnd.choice(BOTH_TEXT_PIECES) if rnd.random() < 0.5 else "")
            parts.append(rnd.choice([char, "\\\\"] if char == "\\" else [char, *push.widened(char)]))
        text = "".join(parts + [rnd.choice(BOTH_TEXT_PIECES) for _ in range(rnd.randrange(3))])
        if rnd.random() < 0.3:
            text = text.encode("utf-16-le").decode("utf-8", "replace")
        reading = push.both_steps(value, push.NULS if "\x00" in text else "")
        runs, seen, walked_seen = push.Runs(text), {}, {}
        for at in range(len(text)):
            got, want = push.read_both(reading, text, at, seen, runs), walked(reading, text, at, walked_seen)
            if got != want:
                problems.append(f"the value {value!r} in the answer {text!r}, from place {at}: read_both() ends at {got}, "
                                f"and must end at {want}")
                break
    return problems


def timed_problems(push, echoes, match_under=None, stop=10, spent=CPU, took_under=1):
    """Runs TIMED_HIDE on push.py, or on the planted text of a planted copy, for each [name, value, text, want] of echoes,
    and gives what went wrong. The best of 3 first hide() calls, each with its compile, must take under took_under
    seconds of the CPU time of its process, and must show want when want is not None. With match_under, the best of 3 hide() calls with
    the pattern already compiled must also take under match_under seconds. CPU time and the best of 3 keep a busy box from
    failing a bound, and a pattern that takes 2 ** n steps fails each of the 3. The process stops itself when one hide()
    runs stop seconds of CPU time, or when it has run spent seconds of CPU time in all. The test stops it after WALL
    seconds, or on Windows after 2 * spent seconds. A plant with a named case runs only the echoes of that case, with a
    stop of took_under. Its process ends at the first hide() that passes its bound, because the case fails there."""
    source = getattr(push, "planted_text", None) or Path(push.__file__).read_text(encoding="utf-8")
    case, bounds = getattr(push, "planted_case", None), []
    if case:
        echoes = [echo for echo in echoes if case in echo[0]]
        stop, bounds = took_under, [took_under, match_under or float("inf")]
    limit = WALL if hasattr(signal, "setitimer") else min(WALL, 2 * spent)
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "push.py"
        path.write_text(source, encoding="utf-8")
        try:
            done = subprocess.run([sys.executable, "-I", "-B", "-c", TIMED_HIDE, str(path), str(stop), str(spent),
                                   *map(str, bounds)], input=json.dumps(echoes), capture_output=True, text=True,
                                  timeout=limit)
            out, errors, code = done.stdout, done.stderr, done.returncode
        except subprocess.TimeoutExpired as late:
            out, errors, code = late.stdout or "", late.stderr or "", None
    out = out.decode("utf-8", "replace") if isinstance(out, bytes) else out
    errors = errors.decode("utf-8", "replace") if isinstance(errors, bytes) else errors
    # Only whole lines: a line cut by the stop is left out.
    lines = [json.loads(line) for line in out.split("\n")[:-1]]
    problems = []
    for at, (name, value, text, want) in enumerate(echoes):
        if 2 * at + 1 < len(lines):
            took, shown, match, _ = lines[2 * at + 1]
            if took >= took_under:
                problems.append(f"{name}: took {took:.2f} s of CPU time, and must take under {took_under} s")
            if match_under is not None and match >= match_under:
                problems.append(f"{name}: matched in {match:.3f} s with the pattern compiled, and must match in under "
                                f"{match_under} s")
            if want is not None and shown != want:
                problems.append(f"{name}: shows {shown!r}, and must show {want!r}")
        elif 2 * at < len(lines):
            if code == STOPPED:
                problems.append(f"{name}: did not end in {stop} s of CPU time, so the process stopped")
            elif code == SPENT:
                problems.append(f"{name}: did not end before the process ran {spent} s of CPU time in all, so it stopped")
            elif code == 1 and "\nTimeout (" in "\n" + errors:
                problems.append(f"{name}: did not end in {6 * stop:g} s of wall time, so faulthandler stopped it")
            elif code is None:
                problems.append(f"{name}: did not end in {limit} s, so the test stopped the process")
            else:
                problems.append(f"{name}: the process answered {code}: {(errors.strip().splitlines() or [''])[-1]}")
            break
    if code != 0 and not problems:
        problems.append(f"the process answered {code}: {(errors.strip().splitlines() or [''])[-1]}")
    return problems


def windows_stop_problems(push):
    """What goes wrong with the stops of timed_problems where there is no timer of CPU time (Windows). The test forces
    that path, so this runs on each system. Three planted copies of push.py. In the first two, a plant names the case
    "an echo". A hide() with no end and a bound of 0.5 s must stop after 3 s of wall time, 6 times the bound. A hide()
    of 0.3 s of CPU time with a bound of 0.2 s must end the process at the first of three echoes. In the third, which is
    not a plant, hide() waits 2 s. With 2 s of CPU time in all, the test must stop the process after 4 s."""
    first = "        secrets = sorted({secret for secret in self.hidden if secret}, key=len, reverse=True)\n"
    runs = planted_push(first, "        while True:\n            pass\n" + first)
    slow = planted_push(first, "        start = time.process_time()\n        while time.process_time() < start + 0.3:\n"
                               "            pass\n" + first)
    waits = planted_push(first, "        time.sleep(2)\n" + first)
    runs.planted_case = slow.planted_case = "an echo"
    echoes = [[f"an echo {n} of the value", "value-for-the-stop", "value-for-the-stop", HIDDEN] for n in (1, 2, 3)]
    problems = []
    forced = TIMED_HIDE.replace('hasattr(signal, "setitimer")', "False")
    with mock.patch.dict(globals(), signal=object(), TIMED_HIDE=forced):
        stopped = timed_problems(runs, echoes, took_under=0.5)
        if stopped != ["an echo 1 of the value: did not end in 3 s of wall time, so faulthandler stopped it"]:
            problems.append(f"a plant with no end gives {stopped}")
        slowed = timed_problems(slow, echoes, took_under=0.2)
        if len(slowed) != 1 or not slowed[0].startswith("an echo 1 of the value: "):
            problems.append(f"a plant of 0.3 s gives {slowed}")
        waited = timed_problems(waits, echoes[:1], spent=2)
        if waited != ["an echo 1 of the value: did not end in 4 s, so the test stopped the process"]:
            problems.append(f"a hide() that waits 2 s, with 2 s in all, gives {waited}")
    return problems


def redirect_problems(push):
    """What goes wrong when the instance answers with a redirect to another port of this machine (field-1's review of PR
    306): urllib's own handler follows it and sends the Authorization header there. Each code of a redirect, and one
    redirect whose new address holds a user and a password. Each command must answer 1 with one line that names the
    redirect and no traceback, the other port must get no request, and neither stdout nor stderr may hold the user, the
    password, the token or the value."""
    target = FakeServer(lambda h, p, b: (500, b"target", "text/plain"))
    redirects = [(code, target.url + "/api/elsewhere") for code in (301, 302, 303, 307, 308)]
    redirects.append((302, target.url.replace("//", "//user:secret@") + "/api/elsewhere"))
    now = {}
    server = FakeServer(lambda h, p, b: (now["code"], b"", "text/plain", {"Location": now["location"]}))
    problems = []
    try:
        with tempfile.TemporaryDirectory() as folder:
            value_file = Path(folder) / "value"
            value_file.write_text("test-value\n", encoding="utf-8")
            env = dict(NO_PROXY, WINDMILL_URL=server.url, WINDMILL_WORKSPACE="lab", WINDMILL_TOKEN="test-token-never-printed")
            for code_sent, location in redirects:
                now.update(code=code_sent, location=location)
                for argv in (["push"], ["variable", "f/lab/step_runner_key", "--value-file", str(value_file), "--secret"]):
                    where = "a new address with a user and a password" if "secret@" in location else "another port"
                    name, out, err, code = f"{argv[0]} with a {code_sent} to {where}", io.StringIO(), io.StringIO(), None
                    target.seen.clear()
                    with mock.patch.dict(os.environ, env), contextlib.redirect_stderr(err), mock.patch.object(push.time, "sleep"):
                        try:
                            code = push.main(argv, out)
                        except Exception:
                            traceback.print_exc()
                    text, errors = out.getvalue(), err.getvalue()
                    if target.seen:
                        tokens = sum("test-token-never-printed" in str(seen["headers"]) for seen in target.seen)
                        problems.append(f"{name}: the other port got {len(target.seen)} requests, {tokens} with the token")
                    if "Traceback" in errors:
                        problems.append(f"{name}: ends with a traceback")
                    if code != 1 or text.count("\n") != 1 or "redirect" not in text:
                        problems.append(f"{name}: answered {code} and printed {text!r}, and must answer 1 with one line "
                                        "that names the redirect")
                    for word in ("user", "secret", "test-token-never-printed", "test-value"):
                        if word in text or word in errors:
                            problems.append(f"{name}: printed {word!r} on stdout or stderr")
    finally:
        server.close()
        target.close()
    return problems


# The https calls of lookup_problems after its push.
HTTPS_CALLS = 3


def lookup_problems(push):
    """What makes the Push checks slow on Windows, where they send thousands of requests (#420): a call of socket.getfqdn
    as a FakeServer starts or in a push, a reverse lookup that can take seconds there, and more than one TLS context for
    the calls of one process. Each TLS context loads the CA certificates, and on Windows it reads the certificate stores.
    The calls are a push and HTTPS_CALLS calls of an https address, whose server closes each connection at once. On
    Python 3.10 and 3.11, an opener with no TLS context of its own builds one for each https connection."""
    calls, problems, code = {"getfqdn": 0, "contexts": 0}, [], None
    load_default_certs = ssl.SSLContext.load_default_certs

    def getfqdn(name=""):
        calls["getfqdn"] += 1
        return name

    def counted(context, *args, **kwargs):
        calls["contexts"] += 1
        return load_default_certs(context, *args, **kwargs)
    with mock.patch.object(socket, "getfqdn", getfqdn), mock.patch.object(ssl.SSLContext, "load_default_certs", counted):
        closing = RawServer()
        server = FakeServer(lambda h, p, b: (200, b"false" if "/exists/" in p else b"\"ok\"", "application/json"))
        try:
            if calls["getfqdn"]:
                problems.append(f"a FakeServer start called socket.getfqdn (calls: {calls['getfqdn']})")
            calls["getfqdn"] = 0
            env = dict(NO_PROXY, WINDMILL_URL=server.url, WINDMILL_WORKSPACE="lab", WINDMILL_TOKEN="test-token-never-printed")
            with mock.patch.dict(os.environ, env), mock.patch.object(push.time, "sleep"):
                code = push.main(["push"], io.StringIO())
                api = push.Api(closing.url.replace("http", "https", 1), "lab", "test-token-never-printed")
                for _ in range(HTTPS_CALLS):
                    with contextlib.suppress(push.ApiError):
                        api.call("GET", "/version")
        finally:
            server.close()
            closing.close()
    requests = len(server.seen)
    if code != 0 or requests < 2:
        problems.append(f"the push answered {code} after {requests} requests, and must answer 0 after 2 or more")
    if calls["getfqdn"]:
        problems.append(f"a push of {requests} requests called socket.getfqdn (calls: {calls['getfqdn']})")
    if calls["contexts"] > 1:
        problems.append(f"a push of {requests} requests and {HTTPS_CALLS} https calls built {calls['contexts']} TLS contexts, "
                        "and must build one at most")
    return problems


def opener_problems(push):
    """What goes wrong when the build of the opener raises, as when its TLS context cannot load the CA certificates
    (#437): an ssl.SSLError, whose reason is None, and an OSError of a certificate store that cannot be read. Then the
    errors that _ssl itself raises for a CA file that is not a certificate and for a CA file that is missing. The push must
    answer 1 with the one line of no answer, which names the kind of the error, and for the first CA file the reason
    NO_CERTIFICATE_OR_CRL_FOUND. It must give no traceback, and neither the address nor the token. Api.opener must stay
    unset, so that the next push builds the opener and answers 0."""
    tried = []
    folder = tempfile.TemporaryDirectory()
    not_a_certificate, missing = Path(folder.name) / "not-a-certificate.pem", Path(folder.name) / "missing.pem"
    not_a_certificate.write_text("not a certificate\n", encoding="utf-8")

    def no_certificate(context, *args, **kwargs):
        tried.append(context)
        context.load_verify_locations(cadata="not a certificate")

    def no_store(context, *args, **kwargs):
        tried.append(context)
        raise PermissionError(13, "the certificate store cannot be read")

    def ca_file(path):
        def load(context, *args, **kwargs):
            tried.append(context)
            context.load_verify_locations(cafile=str(path))
        return load
    server = FakeServer(lambda h, p, b: (200, b"false" if "/exists/" in p else b"\"ok\"", "application/json"))
    env = dict(NO_PROXY, WINDMILL_URL=server.url, WINDMILL_WORKSPACE="lab", WINDMILL_TOKEN="test-token-never-printed")
    problems = []
    try:
        with mock.patch.dict(os.environ, env), mock.patch.object(push.time, "sleep"):
            for error, load_default_certs, kind in (("an ssl.SSLError", no_certificate, "SSLError"),
                                                    ("an OSError", no_store, "PermissionError"),
                                                    ("a CA file that is not a certificate", ca_file(not_a_certificate),
                                                     "SSLError (NO_CERTIFICATE_OR_CRL_FOUND)"),
                                                    ("a CA file that is missing", ca_file(missing), "FileNotFoundError")):
                name, out, err, code = f"a build of the opener that raises {error}", io.StringIO(), io.StringIO(), None
                tried.clear()
                with contextlib.redirect_stderr(err), mock.patch.object(ssl.SSLContext, "load_default_certs", load_default_certs):
                    try:
                        code = push.main(["push"], out)
                    except Exception:
                        traceback.print_exc()
                text, errors = out.getvalue(), err.getvalue()
                if not tried:
                    problems.append(f"{name}: the push loaded no certificates, so nothing raised")
                if "Traceback" in errors:
                    problems.append(f"{name}: ends with a traceback")
                if code != 1 or text != f"GET /w/lab/folders/exists/lab got no answer from the instance: {kind}\n":
                    problems.append(f"{name}: answered {code} and printed {text!r}, and must answer 1 with the one line of no "
                                    f"answer that names the error, {kind}")
                for word in ("127.0.0.1", "test-token-never-printed"):
                    if word in text or word in errors:
                        problems.append(f"{name}: printed {word!r} on stdout or stderr")
                if push.Api.opener is not None:
                    problems.append(f"{name}: left an opener in Api.opener")
                code = push.main(["push"], io.StringIO())
                if code != 0:
                    problems.append(f"{name}: the next push answered {code}, and must answer 0")
                push.Api.opener = None
    finally:
        server.close()
        folder.cleanup()
    return problems


class HeadServer(RawServer):
    """A RawServer whose reply is the head of a refusal, with no body or with chunks that cannot be read (#536). It ends
    the connection in one of three ways. With "cut" it waits until the client has read the head, and then a linger of
    0 s makes the close a reset. With "close" it closes the write side, as RawServer does. With "stall" it sets head_sent,
    and then holds the connection until the client closes it. Then it sets client_closed."""

    def __init__(self, head, ends):
        self.ends, self.head_read = ends, threading.Event()
        self.head_sent, self.client_closed = threading.Event(), threading.Event()
        super().__init__(head)

    def end(self, conn):
        if self.ends == "cut":
            self.head_read.wait(self.READ_SECONDS)
            self.head_read.clear()
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        elif self.ends == "stall":
            self.head_sent.set()
            conn.recv(1)
            self.client_closed.set()
        else:
            super().end(conn)


class HeadOpener:
    """Opens with an opener of push.py, with a timeout of its own. It sets head_read once open() returns or raises, so
    once the status line and the headers came, and notes whether open() raised the HTTPError of a refusal."""

    def __init__(self, opener, seconds, head_read):
        self.opener, self.seconds, self.head_read, self.refused = opener, seconds, head_read, False

    def open(self, request, timeout=None):
        try:
            return self.opener.open(request, timeout=self.seconds)
        except urllib.error.HTTPError:
            self.refused = True
            raise
        finally:
            self.head_read.set()


# The marker in the reason phrase of the refusals of refused_read_problems. field-1's probe of PR 531 found such a marker
# on stderr (#536).
REASON_MARKER = "reason-marker-never-printed"


# The token, the value and the head of a 500 with them and the marker in its reason phrase (#536).
REFUSAL_TOKEN, REFUSAL_VALUE = "test-token-never-printed", "test-value-never-printed"


REFUSAL_HEAD = f"HTTP/1.1 500 {REFUSAL_TOKEN} {REFUSAL_VALUE} {REASON_MARKER}\r\nContent-Type: application/json\r\n"


def refusal_commands(value_file):
    """The three commands of the #536 cases, each with its name: push, variable with --secret, and a plain variable.
    The value file holds REFUSAL_VALUE."""
    return (("push", ["push"]),
            ("variable --secret", ["variable", "f/lab/step_runner_key", "--value-file", str(value_file), "--secret"]),
            ("plain variable", ["variable", "f/lab/step_runner_url", "--value-file", str(value_file)]))


def refused_read_problems(push):
    """What goes wrong when the read of the body of a refusal fails (#536). The head of the refusal says Content-Length
    100. Then a server cuts the connection with a reset, closes it with no body, or stalls. A fourth server sends the head
    of a chunked refusal and chunks that cannot be read. The token, the value and a marker are in the reason phrase.
    Each command of refusal_commands() must answer 1 with the one line of no answer, which names the kind of the error
    only. It must give no traceback, and neither stdout nor stderr may hold a part of the token or of the value, or the
    marker. After a stall, push.py must close the connection itself, with the collector of cycles off."""
    token, value = REFUSAL_TOKEN, REFUSAL_VALUE
    head = (REFUSAL_HEAD + "Content-Length: 100\r\n\r\n").encode("ascii")
    chunked = (REFUSAL_HEAD + "Transfer-Encoding: chunked\r\n\r\nzz\r\n").encode("ascii")
    problems = []
    with tempfile.TemporaryDirectory() as folder:
        value_file = Path(folder) / "value"
        value_file.write_text(value + "\n", encoding="utf-8")
        for target, reply, ends, seconds, kind in (
                ("a server that cuts after the head of a refusal", head, "cut", 5, "ConnectionResetError"),
                ("a server that stalls after the head of a refusal", head, "stall", 1, "TimeoutError"),
                ("a server that closes after the head of a refusal", head, "close", 5, "IncompleteRead"),
                ("a server that sends bad chunks after the head of a refusal", chunked, "close", 5, "IncompleteRead")):
            server = HeadServer(reply, ends)
            env = dict(NO_PROXY, WINDMILL_URL=server.url, WINDMILL_WORKSPACE="lab", WINDMILL_TOKEN=token)
            try:
                for command, argv in refusal_commands(value_file):
                    name, out, err, code = f"{command} with {target}", io.StringIO(), io.StringIO(), None
                    opener = push.Api.opener = HeadOpener(push.new_opener(), seconds, server.head_read)
                    server.client_closed.clear()
                    # The collector of cycles is off until the server saw the end of a stalled connection. So only a
                    # close by push.py ends it: send() keeps the HTTPError, and the HTTPError holds the frame of send().
                    collecting = gc.isenabled()
                    gc.disable()
                    try:
                        with mock.patch.dict(os.environ, env), contextlib.redirect_stderr(err):
                            try:
                                code = push.main(argv, out)
                            except Exception:
                                # What Python prints on stderr when the error ends the run.
                                traceback.print_exc()
                        stayed_open = ends == "stall" and not server.client_closed.wait(2)
                    finally:
                        push.Api.opener = None
                        if collecting:
                            gc.enable()
                    text, errors = out.getvalue(), err.getvalue()
                    if not opener.refused:
                        problems.append(f"{name}: the head of the refusal did not come, so no body was read")
                    if stayed_open:
                        problems.append(f"{name}: the connection stayed open after the run")
                    if "Traceback" in errors:
                        problems.append(f"{name}: ends with a traceback")
                    want = f"GET /w/lab/folders/exists/lab got no answer from the instance: {kind}\n"
                    if code != 1 or text != want:
                        problems.append(f"{name}: answered {code} and printed {ascii(text)}, and must answer 1 with "
                                        f"{ascii(want)}")
                    for word in (token, value):
                        if shows_a_slice(word, text + errors):
                            problems.append(f"{name}: printed a part of {word!r} on stdout or stderr")
                    if REASON_MARKER in text + errors:
                        problems.append(f"{name}: printed the reason phrase on stdout or stderr")
            finally:
                server.close()
    return problems


# The seconds that interrupted_read_problems waits after the head is sent, before each SIGINT. No event tells the test
# that push.py waits in the read of the body. So a run whose traceback does not show that read is run again, later.
SIGINT_WAITS = (0.2, 0.5, 1)


# What the traceback of a run shows when the SIGINT came during the read of the body of the refusal. It is a part of the
# line of that read in each form, inside the except block of the HTTPError or after it.
REFUSAL_READ_SHOWN = "refused.read()"


# Why the case of a Ctrl-C and its plant do not run on Windows.
NO_CTRL_C = ("on Windows a test cannot send a Ctrl-C to one child process only: CTRL_C_EVENT goes to each process of the "
             "console, and a child in a process group of its own ignores it")


def interrupted_run(script, argv, env, server, wait):
    """Runs the script with argv in a process of its own, and sends it SIGINT wait seconds after the server sent the head.
    Gives the exit code, stdout and stderr. A process that does not end in 10 s is killed, and gives an exit code of None."""
    server.head_sent.clear()
    child = subprocess.Popen([sys.executable, "-I", "-B", str(script), *argv], env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    try:
        if server.head_sent.wait(10):
            time.sleep(wait)
            child.send_signal(signal.SIGINT)
        text, errors = child.communicate(timeout=10)
        return child.returncode, text, errors
    except subprocess.TimeoutExpired:
        child.kill()
        text, errors = child.communicate()
        return None, text, errors


def interrupted_read_problems(push):
    """What goes wrong when a Ctrl-C comes while push.py waits for the body of a refusal (#536). push.py runs in a process
    of its own, against a server that sends the head of a 500 with Content-Length 100 and then stalls. The token, the value
    and a marker are in the reason phrase. After the server sent the head, the test sends SIGINT to the process. The run
    must end as a Ctrl-C ends a run: with the traceback of the KeyboardInterrupt, nothing on stdout, and the exit code of
    SIGINT. Neither stdout nor stderr may hold a part of the token or of the value, or the marker. Each command of
    refusal_commands() runs. A run counts only when its traceback shows the read of the body. Else the SIGINT came too
    early, and the run is made again, at most 3 times."""
    source = getattr(push, "planted_text", None) or Path(push.__file__).read_text(encoding="utf-8")
    problems = []
    with tempfile.TemporaryDirectory() as folder:
        script, value_file = Path(folder) / "push.py", Path(folder) / "value"
        script.write_text(source, encoding="utf-8")
        value_file.write_text(REFUSAL_VALUE + "\n", encoding="utf-8")
        server = HeadServer((REFUSAL_HEAD + "Content-Length: 100\r\n\r\n").encode("ascii"), "stall")
        env = dict(os.environ, **NO_PROXY, WINDMILL_URL=server.url, WINDMILL_WORKSPACE="lab", WINDMILL_TOKEN=REFUSAL_TOKEN)
        try:
            for command, argv in refusal_commands(value_file):
                name = f"{command} with a Ctrl-C during a stall after the head of a refusal"
                for wait in SIGINT_WAITS:
                    code, text, errors = interrupted_run(script, argv, env, server, wait)
                    if REFUSAL_READ_SHOWN in errors:
                        break
                else:
                    problems.append(f"{name}: in {len(SIGINT_WAITS)} runs no traceback showed the read of the body, and the "
                                    f"last run answered {code}")
                    continue
                if code != -signal.SIGINT or text or errors.rstrip().splitlines()[-1:] != ["KeyboardInterrupt"]:
                    problems.append(f"{name}: answered {code} and printed {ascii(text)}, and must end with the traceback "
                                    "of the KeyboardInterrupt and print nothing on stdout")
                for word in (REFUSAL_TOKEN, REFUSAL_VALUE):
                    if shows_a_slice(word, text + errors):
                        problems.append(f"{name}: printed a part of {word!r} on stdout or stderr")
                if REASON_MARKER in text + errors:
                    problems.append(f"{name}: printed the reason phrase on stdout or stderr")
        finally:
            server.close()
    return problems


class ReadRaises(io.BytesIO):
    """The body of a stand-in refusal. Its read() raises the error of the class given."""

    def __init__(self, error):
        super().__init__()
        self.error = error

    def read(self, *args):
        raise self.error()


def read_error_problems(push):
    """What goes wrong when the read of the body of a refusal raises an error that is not a failed read (#536). The
    errors are field-1's MemoryError, a RuntimeError, and a KeyboardInterrupt as a Ctrl-C raises it. A stand-in opener
    raises an HTTPError 500 with the token, the value and a marker in its reason phrase, and its body raises the error.
    The error must end each command of refusal_commands() with a traceback of its own kind, and nothing on stdout.
    Neither stdout nor stderr may hold a part of the token or of the value, or the marker. The check runs in this
    process, so it runs on Windows too."""
    reason = f"{REFUSAL_TOKEN} {REFUSAL_VALUE} {REASON_MARKER}"
    env = dict(NO_PROXY, WINDMILL_URL="http://127.0.0.1:9", WINDMILL_WORKSPACE="lab", WINDMILL_TOKEN=REFUSAL_TOKEN)
    problems = []
    with tempfile.TemporaryDirectory() as folder:
        value_file = Path(folder) / "value"
        value_file.write_text(REFUSAL_VALUE + "\n", encoding="utf-8")
        for error in (MemoryError, RuntimeError, KeyboardInterrupt):
            for command, argv in refusal_commands(value_file):
                name = f"{command} with a {error.__name__} from the read of the body of a refusal"
                out, err, code = io.StringIO(), io.StringIO(), None
                push.Api.opener = RaisingOpener(lambda error=error: urllib.error.HTTPError(
                    "http://127.0.0.1:9/api", 500, reason, {}, ReadRaises(error)))
                try:
                    with mock.patch.dict(os.environ, env), contextlib.redirect_stderr(err):
                        try:
                            code = push.main(argv, out)
                        except BaseException:
                            # What Python prints on stderr when the error ends the run.
                            traceback.print_exc()
                finally:
                    push.Api.opener = None
                text, errors = out.getvalue(), err.getvalue()
                if code is not None or text or errors.rstrip().splitlines()[-1:] != [error.__name__]:
                    problems.append(f"{name}: answered {code} and printed {ascii(text)}, and must end with the traceback "
                                    f"of the {error.__name__} and print nothing on stdout")
                for word in (REFUSAL_TOKEN, REFUSAL_VALUE):
                    if shows_a_slice(word, text + errors):
                        problems.append(f"{name}: printed a part of {word!r} on stdout or stderr")
                if REASON_MARKER in text + errors:
                    problems.append(f"{name}: printed the reason phrase on stdout or stderr")
    return problems


TOKEN_IN_ERROR = "test-token-never-printed"


# A token of 40 capitals, digits and _, in the shape of a name of OpenSSL (#437).
TOKEN_IN_CAPITALS = "TEST_TOKEN_NEVER_PRINTED_0123456789ABCDE"


# A token in the shape of a GitHub token, ghp_ and 36 capitals, as the name of a class (#504). It is in two parts here,
# so that no scanner of tokens reads the file as one.
TOKEN_AS_NAME = "ghp_" + "TESTTOKENNEVERPRINTEDASANAMEOFACLASS"


# The methods of a SlyText that were called.
SLY_CALLS = []


class RaisingOpener:
    """An opener whose open() raises the error that make() builds, as no path of Api.send does."""

    def __init__(self, make):
        self.make = make

    def open(self, request, timeout=None):
        raise self.make()


class SlyText(str):
    """A str whose own __format__, __str__ and __repr__ give the token. Each call is noted in SLY_CALLS."""

    def __format__(self, spec):
        SLY_CALLS.append("__format__")
        return TOKEN_IN_ERROR

    def __str__(self):
        SLY_CALLS.append("__str__")
        return TOKEN_IN_ERROR

    def __repr__(self):
        SLY_CALLS.append("__repr__")
        return TOKEN_IN_ERROR


class NamedByMeta(type):
    """A metaclass that gives each of its classes the token as __name__."""
    __name__ = property(lambda cls: TOKEN_IN_ERROR)


class MetaNamedError(ConnectionRefusedError, metaclass=NamedByMeta):
    pass


def named_os_error(base, **body):
    """A class of the test with the name OSError, as the built-in error has, and the base given (#504). Its metaclass,
    its __str__ and its __repr__ give the token. So the name is in KINDS, and the line must print it and no other text
    of the class."""
    return NamedByMeta("OSError", (base,),
                       {"__str__": lambda self: TOKEN_IN_ERROR, "__repr__": lambda self: TOKEN_IN_ERROR, **body})


class ReasonThatRaises(ssl.SSLError):
    """An ssl.SSLError whose reason raises an error with the token in its text, as it is read. A RuntimeError, because
    call() would catch a ValueError and print its kind only."""

    @property
    def reason(self):
        raise RuntimeError(f"no reason for {TOKEN_IN_ERROR}")


class ReasonThatExits(ssl.SSLError):
    """An ssl.SSLError whose reason raises a SystemExit with the token in its text, as it is read. A SystemExit is not
    an Exception, so a catch of Exception lets it out of Api.call, and main() writes its text."""

    @property
    def reason(self):
        raise SystemExit(f"no reason for {TOKEN_IN_ERROR}")


class StopsThePush(BaseException):
    """A BaseException that is neither an Exception nor a SystemExit or a KeyboardInterrupt (#504)."""


class ReasonThatStops(ssl.SSLError):
    """An ssl.SSLError whose reason raises a StopsThePush with the token in its text, as it is read. So a catch of
    Exception and SystemExit only lets it out of Api.call, and its text goes to stderr."""

    @property
    def reason(self):
        raise StopsThePush(f"no reason for {TOKEN_IN_ERROR}")


class ReasonThatInterrupts(ssl.SSLError):
    """An ssl.SSLError whose reason raises a KeyboardInterrupt with the token in its text, as it is read (#504)."""

    @property
    def reason(self):
        raise KeyboardInterrupt(f"no reason for {TOKEN_IN_ERROR}")


def with_reason(error, reason):
    error.reason = reason
    return error


def no_answer_problems(push):
    """What goes wrong when an error of no answer holds the token and the value in its own text (#437). No path of
    Api.send raises such an error, so each one is built by hand: OSError kinds with no reason, with a reason of None or
    of empty text, ssl.SSLError kinds with no reason or with a reason that is not in SSL_REASONS, and URLError with a
    text or an error in it. Then field-1's three shapes of round 1 on PR 454. A reason that is a subclass of str, with
    its own __format__, __str__ and __repr__. A class whose name holds a line break, is a subclass of str, or comes from
    a metaclass, also in a URLError and in the line of call(). And a reason that is a token of capitals, and a reason
    that raises a RuntimeError or a SystemExit as it is read. Then the rows of #504. A class whose name is a token, as a
    subclass of a built-in error, of an error of ssl and of http.client. A class of the test named OSError, whose
    metaclass, __str__, __repr__ and reason give the token. And a reason that raises a KeyboardInterrupt or another
    BaseException as it is read. Each command must answer 1 with the fixed line. The line names the kind of the error,
    or "an error" for a name that is not in KINDS. Only for an ssl.SSLError with a reason in SSL_REASONS does the line
    hold the reason too. No method of a SlyText may be called, and neither stdout nor stderr may hold the token or the
    value."""
    url_error = push.urllib.error.URLError
    text = f"no answer for {TOKEN_IN_ERROR} and test-value-never-printed"
    broken_name = type("Refused\n" + TOKEN_IN_ERROR, (ConnectionRefusedError,), {})
    sly_name = type(SlyText("ConnectionRefusedError"), (ConnectionRefusedError,), {})
    broken_value_error = type("Bad\u2028" + TOKEN_IN_ERROR, (ValueError,), {})
    gone = "got no answer from the instance: "
    not_http = "failed: WINDMILL_URL is not an address that this script can use, or the answer is not HTTP "
    errors = (("an OSError", lambda: OSError(text), gone + "OSError"),
              ("a ConnectionResetError", lambda: ConnectionResetError(104, text), gone + "ConnectionResetError"),
              ("a TimeoutError with a reason of None", lambda: with_reason(TimeoutError(text), None), gone + "TimeoutError"),
              ("a PermissionError with a reason of empty text", lambda: with_reason(PermissionError(13, text), ""),
               gone + "PermissionError"),
              ("an ssl.SSLError with no reason", lambda: ssl.SSLError(1, text), gone + "SSLError"),
              ("an ssl.SSLError whose reason holds the token", lambda: with_reason(ssl.SSLError(1, text), f"BAD {text}"),
               gone + "SSLError"),
              ("a URLError with a text", lambda: url_error(text), gone + "URLError"),
              ("a URLError with an OSError", lambda: url_error(OSError(text)), gone + "OSError"),
              ("a URLError with an ssl.SSLCertVerificationError",
               lambda: url_error(with_reason(ssl.SSLCertVerificationError(1, text), "CERTIFICATE_VERIFY_FAILED")),
               gone + "SSLCertVerificationError (CERTIFICATE_VERIFY_FAILED)"),
              # field-1's shape 1: the characters of the reason are a name of OpenSSL, and its methods give the token.
              ("an ssl.SSLError whose reason is a str subclass",
               lambda: with_reason(ssl.SSLError(1, text), SlyText("CERTIFICATE_VERIFY_FAILED")),
               gone + "SSLError (CERTIFICATE_VERIFY_FAILED)"),
              ("a URLError with an ssl.SSLError whose reason is a str subclass",
               lambda: url_error(with_reason(ssl.SSLError(1, text), SlyText("WRONG_VERSION_NUMBER"))),
               gone + "SSLError (WRONG_VERSION_NUMBER)"),
              # field-1's shape 2: the name of the class of the error.
              ("an OSError whose class name holds a line break", lambda: broken_name(111, text), gone + "an error"),
              ("a URLError with an OSError whose class name holds a line break", lambda: url_error(broken_name(111, text)),
               gone + "an error"),
              ("a URLError with an OSError whose class name is a str subclass", lambda: url_error(sly_name(111, text)),
               gone + "ConnectionRefusedError"),
              ("an OSError whose metaclass gives another name", lambda: MetaNamedError(111, text), gone + "an error"),
              ("a ValueError whose class name holds a line break", lambda: broken_value_error(text), not_http + "(an error)"),
              # field-1's shape 3: a token in the shape of a name of OpenSSL.
              ("a URLError with an ssl.SSLError whose reason is a token of capitals",
               lambda: url_error(with_reason(ssl.SSLError(1, text), TOKEN_IN_CAPITALS)), gone + "SSLError"),
              ("an ssl.SSLError whose reason raises as it is read", lambda: ReasonThatRaises(1, text), gone + "an error"),
              ("an ssl.SSLError whose reason raises a SystemExit as it is read", lambda: ReasonThatExits(1, text),
               gone + "an error"),
              # #504: the name of a class that is a token, which KIND of PR 454 took as a kind. Each is a subclass of a
              # built-in error, of an error of ssl or of http.client. A base in KINDS gives the name no pass.
              ("an OSError whose class name is a token", lambda: type(TOKEN_AS_NAME, (OSError,), {})(111, text),
               gone + "an error"),
              ("a URLError with a ConnectionRefusedError whose class name is a token",
               lambda: url_error(type(TOKEN_AS_NAME, (ConnectionRefusedError,), {})(111, text)), gone + "an error"),
              ("an ssl.SSLCertVerificationError whose class name is a token",
               lambda: with_reason(type(TOKEN_AS_NAME, (ssl.SSLCertVerificationError,), {})(1, text),
                                   "CERTIFICATE_VERIFY_FAILED"), gone + "an error (CERTIFICATE_VERIFY_FAILED)"),
              ("a BadStatusLine whose class name is a token",
               lambda: type(TOKEN_AS_NAME, (push.http.client.BadStatusLine,), {})(text), not_http + "(an error)"),
              # #504: a class of the test that only has the name of a built-in error. The line prints that name, and the
              # metaclass, the __str__, the __repr__ and the reason of the class put no other text in it.
              ("an OSError of a class of the test named OSError", lambda: named_os_error(ConnectionRefusedError)(111, text),
               gone + "OSError"),
              ("a URLError with an OSError of a class of the test named OSError",
               lambda: url_error(named_os_error(ConnectionRefusedError)(111, text)), gone + "OSError"),
              ("an ssl.SSLError of a class of the test named OSError, whose reason is a token of capitals",
               lambda: with_reason(named_os_error(ssl.SSLError)(1, text), TOKEN_IN_CAPITALS), gone + "OSError"),
              ("an ssl.SSLError of a class of the test named OSError, whose reason is a str subclass",
               lambda: with_reason(named_os_error(ssl.SSLError)(1, text), SlyText("CERTIFICATE_VERIFY_FAILED")),
               gone + "OSError (CERTIFICATE_VERIFY_FAILED)"),
              ("an ssl.SSLError of a class of the test named OSError, whose reason raises as it is read",
               lambda: named_os_error(ReasonThatRaises)(1, text), gone + "OSError"),
              ("a ValueError of a class of the test named OSError", lambda: named_os_error(ValueError)(text),
               not_http + "(OSError)"),
              # #504: a reason that raises a BaseException that is neither an Exception nor a SystemExit, and one that
              # raises a KeyboardInterrupt.
              ("an ssl.SSLError whose reason raises another BaseException as it is read", lambda: ReasonThatStops(1, text),
               gone + "an error"),
              ("an ssl.SSLError whose reason raises a KeyboardInterrupt as it is read", lambda: ReasonThatInterrupts(1, text),
               gone + "an error"))
    env = dict(NO_PROXY, WINDMILL_URL="http://127.0.0.1:9", WINDMILL_WORKSPACE="lab", WINDMILL_TOKEN=TOKEN_IN_ERROR)
    problems = []
    with tempfile.TemporaryDirectory() as folder:
        value_file = Path(folder) / "value"
        value_file.write_text("test-value-never-printed\n", encoding="utf-8")
        for error, make, tail in errors:
            for argv in (["push"], ["variable", "f/lab/step_runner_url", "--value-file", str(value_file)]):
                name, out, err, code = f"{argv[0]} with {error}", io.StringIO(), io.StringIO(), None
                push.Api.opener = RaisingOpener(make)
                SLY_CALLS.clear()
                try:
                    with mock.patch.dict(os.environ, env), contextlib.redirect_stderr(err):
                        try:
                            code = push.main(argv, out)
                        except BaseException:
                            traceback.print_exc()
                finally:
                    push.Api.opener = None
                shown, errors_shown = out.getvalue(), err.getvalue()
                if code != 1 or shown != f"GET /w/lab/folders/exists/lab {tail}\n":
                    problems.append(f"{name}: answered {code} and printed {ascii(shown)}, and must answer 1 with the fixed "
                                    f"line, which ends with {tail}")
                if SLY_CALLS:
                    problems.append(f"{name}: called {SLY_CALLS} of a subclass of str")
                for word in (TOKEN_IN_ERROR, TOKEN_IN_CAPITALS, TOKEN_AS_NAME, "test-value-never-printed"):
                    if word in shown or word in errors_shown:
                        problems.append(f"{name}: printed {word!r} on stdout or stderr")
    # The text that the line prints is a str of the class str itself, with the characters that the checks read.
    SLY_CALLS.clear()
    for value in (SlyText("CERTIFICATE_VERIFY_FAILED"), SlyText("ConnectionRefusedError")):
        got = push.plain(value)
        if type(got) is not str or got != str.__str__(value):
            problems.append(f"plain() of a str subclass gave {type(got).__name__}, and must give str")
    got = push.kind(sly_name(111, text))
    if type(got) is not str or got != "ConnectionRefusedError":
        problems.append(f"kind() of a class named by a str subclass gave {type(got).__name__}, and must give str")
    if SLY_CALLS:
        problems.append(f"plain() and kind() called {SLY_CALLS} of a subclass of str")
    return problems


# The names in push.KINDS under Python 3.10 (#504): each class of error in builtins, ssl, urllib.error, http.client and
# socket, as type reads its name.
KINDS_3_10 = frozenset((
    "ArithmeticError", "AssertionError", "AttributeError", "BadStatusLine", "BaseException", "BlockingIOError",
    "BrokenPipeError", "BufferError", "BytesWarning", "CannotSendHeader", "CannotSendRequest", "ChildProcessError",
    "ConnectionAbortedError", "ConnectionError", "ConnectionRefusedError", "ConnectionResetError",
    "ContentTooShortError", "DeprecationWarning", "EOFError", "EncodingWarning", "Exception", "FileExistsError",
    "FileNotFoundError", "FloatingPointError", "FutureWarning", "GeneratorExit", "HTTPError", "HTTPException",
    "ImportError", "ImportWarning", "ImproperConnectionState", "IncompleteRead", "IndentationError", "IndexError",
    "InterruptedError", "InvalidURL", "IsADirectoryError", "KeyError", "KeyboardInterrupt", "LineTooLong",
    "LookupError", "MemoryError", "ModuleNotFoundError", "NameError", "NotADirectoryError", "NotConnected",
    "NotImplementedError", "OSError", "OverflowError", "PendingDeprecationWarning", "PermissionError",
    "ProcessLookupError", "RecursionError", "ReferenceError", "RemoteDisconnected", "ResourceWarning",
    "ResponseNotReady", "RuntimeError", "RuntimeWarning", "SSLCertVerificationError", "SSLEOFError", "SSLError",
    "SSLSyscallError", "SSLWantReadError", "SSLWantWriteError", "SSLZeroReturnError", "StopAsyncIteration",
    "StopIteration", "SyntaxError", "SyntaxWarning", "SystemError", "SystemExit", "TabError", "TimeoutError",
    "TypeError", "URLError", "UnboundLocalError", "UnicodeDecodeError", "UnicodeEncodeError", "UnicodeError",
    "UnicodeTranslateError", "UnicodeWarning", "UnimplementedFileMode", "UnknownProtocol", "UnknownTransferEncoding",
    "UserWarning", "ValueError", "Warning", "ZeroDivisionError", "_GiveupOnSendfile", "gaierror", "herror"))


# The names that a later Python adds to it: the built-in errors that each version brings.
KINDS_ADDED = {(3, 11): {"BaseExceptionGroup", "ExceptionGroup"}, (3, 12): set(),
               (3, 13): {"PythonFinalizationError", "_IncompleteInputError"}}


def kinds_problems(push):
    """What goes wrong when push.KINDS is not the set of names that this Python must give (#504). The set is built from
    the modules at import. It must hold the 92 names of Python 3.10 and no other name. A later version also adds the
    names in KINDS_ADDED for each version up to it."""
    version = sys.version_info[:2]
    want = set(KINDS_3_10).union(*(added for at, added in KINDS_ADDED.items() if at <= version))
    got = push.KINDS
    problems = []
    if type(got) is not frozenset or not all(type(name) is str for name in got):
        problems.append(f"KINDS is a {type(got).__name__}, and must be a frozenset of str")
    if sorted(set(got) - want):
        problems.append(f"KINDS under Python {version} holds {sorted(set(got) - want)}, which it must not")
    if sorted(want - set(got)):
        problems.append(f"KINDS under Python {version} lacks {sorted(want - set(got))}")
    return problems


def context_problems(push):
    """What goes wrong when the opener of new_opener checks less than the default TLS context does (#437). Its one
    HTTPSHandler must hold a context of its own, with verify_mode CERT_REQUIRED and check_hostname True. On Python 3.10
    and 3.11, the handler also keeps a check_hostname of its own, which it sets on the context of each connection: that
    one must not be False."""
    handlers = [h for h in push.new_opener().handlers if isinstance(h, push.urllib.request.HTTPSHandler)]
    if len(handlers) != 1:
        return [f"the opener has {len(handlers)} HTTPSHandlers, and must have one"]
    context, problems = getattr(handlers[0], "_context", None), []
    if not isinstance(context, ssl.SSLContext):
        return [f"the HTTPSHandler holds {context!r}, and must hold a TLS context of its own"]
    if context.verify_mode != ssl.CERT_REQUIRED:
        problems.append(f"the TLS context has verify_mode {context.verify_mode!r}, and must have CERT_REQUIRED")
    if context.check_hostname is not True:
        problems.append(f"the TLS context has check_hostname {context.check_hostname!r}, and must have True")
    if getattr(handlers[0], "_check_hostname", None) is False:
        problems.append("the HTTPSHandler has check_hostname False, and must leave the check of the context on")
    return problems


class LoopbackTcp:
    """A TCP server on the loopback address that gives each connection to handle(conn) and then closes it. close() returns
    once each connection made before it is handled."""

    def __init__(self, handle):
        self.handle, self.stop = handle, threading.Event()
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(0.1)
        # The https address, built from the http one as lookup_problems builds it, so the check of the files reads one form.
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}".replace("http", "https", 1)
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        # After stop, the loop still accepts each connection that waits in the backlog, and ends at the first accept that
        # finds none.
        while True:
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                if self.stop.is_set():
                    return
                continue
            with conn:
                try:
                    conn.settimeout(5)
                    self.handle(conn)
                except OSError:
                    pass

    def close(self):
        self.stop.set()
        self.thread.join()
        self.sock.close()


def tls_handshake(context):
    """A handle for LoopbackTcp: the server side of a TLS handshake with context."""
    return lambda conn: context.wrap_socket(conn, server_side=True).close()


def tls_lines(push, url, env=None, keep=False):
    """Runs one push to url, and returns (the exit code, what it printed, what it wrote to stderr, the error that reached
    no_answer). The error is the one that _ssl raises. The opener is built for the push, or with keep, kept from the push
    before, as the calls of one process keep it."""
    reached, real = [], push.no_answer

    def recorded(failed):
        reached.append(failed)
        return real(failed)
    out, err, code = io.StringIO(), io.StringIO(), None
    if not keep:
        push.Api.opener = None
    try:
        with mock.patch.dict(os.environ, dict(NO_PROXY, WINDMILL_URL=url, WINDMILL_WORKSPACE="lab",
                                              WINDMILL_TOKEN=TOKEN_IN_ERROR, **(env or {}))), \
                mock.patch.object(push, "no_answer", recorded), mock.patch.object(push.time, "sleep"), \
                contextlib.redirect_stderr(err):
            try:
                code = push.main(["push"], out)
            except Exception:
                traceback.print_exc()
    finally:
        if not keep:
            push.Api.opener = None
    return code, out.getvalue(), err.getvalue(), reached[-1] if reached else None


def ssl_line(failed):
    """The line of no answer that an error that _ssl raised must give: its kind, and its reason when _ssl set one."""
    if isinstance(failed, urllib.error.URLError) and isinstance(failed.reason, BaseException):
        failed = failed.reason
    reason = getattr(failed, "reason", None) if isinstance(failed, ssl.SSLError) else None
    kind = type(failed).__name__ if reason is None else f"{type(failed).__name__} ({reason})"
    return f"GET /w/lab/folders/exists/lab got no answer from the instance: {kind}\n", reason


def alert_problems(push):
    """What goes wrong in the line of no answer for the errors that _ssl raises in the handshake (#437). A TLS server on the
    loopback address, with no certificate, sends each alert from 0 to 255 from its SNI callback, as a server with no name
    for the host does. OpenSSL calls that callback before the server needs a certificate. Each push must answer 1 with the
    line that names the kind of the error, and the reason that _ssl set. SSL_REASONS must hold each reason that _ssl sets
    here, so that the line hides none of them. A server that answers in plain text is the case of plain_text_problems."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    alert = [0]
    context.sni_callback = lambda sock, name, ctx: alert[0]
    problems, server = [], LoopbackTcp(tls_handshake(context))
    # One opener for all the pushes: each new one loads the CA store again.
    push.Api.opener = None
    try:
        for number in range(256):
            name = f"alert {number}"
            alert[0] = number
            code, text, errors, failed = tls_lines(push, server.url, keep=True)
            want, reason = ssl_line(failed)
            if failed is None or not isinstance(failed, OSError):
                problems.append(f"{name}: no OSError reached the line of no answer, and printed {ascii(text)}")
                continue
            if reason is not None and reason not in push.SSL_REASONS:
                problems.append(f"{name}: _ssl set the reason {reason}, which SSL_REASONS lacks, so the line hides it")
            if code != 1 or text != want:
                problems.append(f"{name}: answered {code} and printed {ascii(text)}, and must answer 1 with {ascii(want)}")
            if "Traceback" in errors or TOKEN_IN_ERROR in text + errors:
                problems.append(f"{name}: printed a traceback or the token")
    finally:
        push.Api.opener = None
        server.close()
    return problems


PLAIN_TEXT = "a plain-text answer at an https address"


# The two shapes of the error of _ssl for a plain-text answer (#532), each with the reason and the library that a stand-in
# sets. The reason WRONG_VERSION_NUMBER, as Python 3.10 to 3.13 give it on the Linux computers of the lab, with OpenSSL
# 3.0 and 3.5. No reason, as Python 3.10 gives it on GitHub's ubuntu-latest runner (Ubuntu 26.04, OpenSSL 3.5.5).
STAND_INS = ((PLAIN_TEXT + ", with a stand-in _ssl that sets no reason", None, None),
             (PLAIN_TEXT + ", with a stand-in _ssl that sets WRONG_VERSION_NUMBER", "WRONG_VERSION_NUMBER", "SSL"))


# The start of an HTTP request line, as a push without TLS sends it.
REQUEST_LINE = re.compile(rb"[A-Z]+ /")


def stand_in_ssl(reason, library):
    """A stand-in for the _ssl of another build (#532), as a patch of the handshake. The handshake runs as it is. When it
    fails with an OSError, the stand-in raises in its place an ssl.SSLError with the reason and the library given, as
    such a build sets them. So each shape of STAND_INS runs on every computer."""
    real = ssl.SSLSocket.do_handshake

    def do_handshake(sock, *args, **kwargs):
        try:
            return real(sock, *args, **kwargs)
        except OSError:
            failed = ssl.SSLError(1, "the handshake failed, in a stand-in _ssl")
            failed.reason, failed.library = reason, library
            raise failed from None
    return mock.patch.object(ssl.SSLSocket, "do_handshake", do_handshake)


def plain_text_problems(push, seen=None):
    """What goes wrong when a server answers in plain text at an https address (#532). The push must refuse the call: it
    must answer 1 with the line of no answer, and an OSError must reach that line. The server must get nothing in clear.
    It reads each connection to its end, and it closes before the checks. The first read of the first connection must
    hold bytes. Each read of each connection must start with a TLS record (0x16), and not with an HTTP request line, and
    no connection may hold the token. A push that sends to another address or port is out of the reach of this server.
    _ssl sets the reason WRONG_VERSION_NUMBER, or no reason, and the case takes both. A reason that is set must be in
    SSL_REASONS, and the line must name it. With no reason, the line names the kind only, and the case takes any OSError,
    such as a reset, a timeout or an SSLEOFError. That width is known: the class of the error on the runner of #532 is
    not known, and an end of file or an error of the system can be its shape. The exit code, the line and the checks of
    what the server reads still apply to each. The case runs with the _ssl of this Python, and then with each stand-in
    of STAND_INS, so both shapes run on every computer. When seen is a dict, it gets the reason of each run, by the name
    of the run."""
    connections, server = [], None

    def answer_in_plain_text(conn):
        reads = []
        connections.append(reads)
        reads.append(conn.recv(65536))
        conn.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
        # The end of the answer, so that a push that sends HTTP without TLS reads the answer to its end and closes.
        conn.shutdown(socket.SHUT_WR)
        # Then each read to the end of the connection. The push closes it after the failed handshake, so this takes no
        # wait. A push that holds it open is read until the server closes, and then until 0.5 s go by with no bytes.
        conn.settimeout(0.1)
        quiet = 0
        while reads[-1] and quiet < 5:
            try:
                reads.append(conn.recv(65536))
            except socket.timeout:
                quiet = quiet + 1 if server.stop.is_set() else 0
    runs = [(PLAIN_TEXT, "_ssl", contextlib.nullcontext())]
    runs += [(name, "the stand-in", stand_in_ssl(reason, library)) for name, reason, library in STAND_INS]
    problems, token = [], TOKEN_IN_ERROR.encode("ascii")
    push.Api.opener = None
    try:
        for name, who, ssl_of_the_run in runs:
            connections.clear()
            server = LoopbackTcp(answer_in_plain_text)
            try:
                with ssl_of_the_run:
                    code, text, errors, failed = tls_lines(push, server.url, keep=True)
            finally:
                # The server reads each connection to its end, also one that waits in the backlog, before the checks.
                server.close()
            want, reason = ssl_line(failed)
            if seen is not None:
                seen[name] = reason
            if not isinstance(failed, OSError):
                problems.append(f"{name}: no OSError reached the line of no answer, and the push answered {code} and "
                                f"printed {ascii(text)}")
            else:
                if reason is not None and reason not in push.SSL_REASONS:
                    problems.append(f"{name}: {who} set the reason {reason}, which SSL_REASONS lacks, so the line hides it")
                if reason not in (None, "WRONG_VERSION_NUMBER"):
                    problems.append(f"{name}: {who} set the reason {reason}, and the case takes WRONG_VERSION_NUMBER or "
                                    "no reason")
                if code != 1 or text != want:
                    problems.append(f"{name}: answered {code} and printed {ascii(text)}, and must answer 1 with {ascii(want)}")
            if not (connections and connections[0] and connections[0][0]):
                problems.append(f"{name}: the server read no bytes, and must read a TLS record (0x16) first")
            for number, reads in enumerate(connections, 1):
                for read in reads:
                    if read and read[:1] != b"\x16":
                        problems.append(f"{name}: the server read {ascii(read[:40])} on connection {number}, which is "
                                        f"{'an HTTP request line' if REQUEST_LINE.match(read) else 'not a TLS record'}, "
                                        "and each read must start with a TLS record (0x16)")
                if token in b"".join(reads):
                    problems.append(f"{name}: the server read the token in clear, on connection {number}")
            if "Traceback" in errors or TOKEN_IN_ERROR in text + errors:
                problems.append(f"{name}: printed a traceback or the token")
    finally:
        push.Api.opener = None
    return problems


def proxy_problems(push):
    """What goes wrong when http_proxy names a proxy and the instance is on this machine (#485): urllib sends the call, with
    the token and the value of a secret variable, to the proxy and not to the instance. With the proxy set, the proxy must
    get no request, the instance must get every call with the token, and the push must answer 0."""
    # A listener that counts connections of any kind: the CONNECT of an https call counts as a request.
    proxy = FakeServer(lambda h, p, b: (502, b"proxy", "text/plain"))
    target = FakeServer(lambda h, p, b: (200, b"false" if "/exists/" in p else b"\"ok\"", "application/json"))
    connects = []
    gate = socket.socket()
    gate.bind(("127.0.0.1", 0))
    gate.listen(8)

    def count_connections():
        while True:
            try:
                conn, _ = gate.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(2)
                try:
                    connects.append(conn.recv(4096))
                except OSError:
                    connects.append(b"")

    threading.Thread(target=count_connections, daemon=True).start()
    with contextlib.closing(socket.socket()) as unused:
        unused.bind(("127.0.0.1", 0))
        dead_port = unused.getsockname()[1]
    problems = []
    try:
        gate_url = f"http://127.0.0.1:{gate.getsockname()[1]}"
        proxied = {name: proxy.url for name in ("http_proxy", "HTTP_PROXY")}
        proxied.update({name: gate_url for name in ("https_proxy", "HTTPS_PROXY")})
        proxied.update({"no_proxy": "", "NO_PROXY": ""})
        env = dict(proxied, WINDMILL_URL=target.url, WINDMILL_WORKSPACE="lab", WINDMILL_TOKEN="test-token-never-printed")
        out, err, code = io.StringIO(), io.StringIO(), None
        with mock.patch.dict(os.environ, env), contextlib.redirect_stderr(err), mock.patch.object(push.time, "sleep"):
            try:
                code = push.main(["push"], out)
            except Exception:
                traceback.print_exc()
            # One https call, to a port that nobody listens on: it fails, and nothing may reach the https proxy.
            # (The scheme is joined here because the source check of the files holds no https address.)
            with mock.patch.dict(os.environ, {"WINDMILL_URL": "https" + f"://127.0.0.1:{dead_port}"}):
                try:
                    push.main(["push"], io.StringIO())
                except Exception:
                    pass
        if connects:
            problems.append(f"the https proxy got {len(connects)} connections")
        if proxy.seen:
            problems.append(f"the proxy got {len(proxy.seen)} requests, {sum('test-token-never-printed' in str(s['headers']) for s in proxy.seen)} with the token")
        if not target.seen or not all(s["headers"].get("Authorization") == "Bearer test-token-never-printed" for s in target.seen):
            problems.append(f"the instance got {len(target.seen)} requests, and each must carry the token")
        if code != 0:
            problems.append(f"the push answered {code} and printed {out.getvalue()!r}, and must answer 0")
    finally:
        gate.close()
        proxy.close()
        target.close()
    return problems


# Lines of push.py that more than one plant changes.
SKELETON_LINE = 'SKELETON = str.maketrans("1i05", "llos")'


SQUEEZE_LINE = 'return re.sub("[^a-z0-9]", "", name.translate(SKELETON))'


GAP_LINE = 'GAP = r"[\\t\\n\\r \\x00]|\\\\\\x00*[nrt]"'


RUN_LINE = 'RUN = f"(?:{GAP})*"'


ENCODED_LINE = "ENCODED_FROM = 8"


# The read of the body of a refusal (#536): its catch, a catch of OSError only, and its close. Then the read with its
# catch and its close, and the read with its close and no catch. Last, the line that keeps the HTTPError in its except
# block. A plant puts the read with its catch and its close after that line, inside that block.
REFUSAL_CATCH = "            except (OSError, http.client.HTTPException) as failed:\n"


REFUSAL_CATCH_OSERROR = "            except OSError as failed:\n"


REFUSAL_CLOSE = "            finally:\n                refused.close()\n"


REFUSAL_READ = ("            try:\n                refused_body = refused.read()\n" + REFUSAL_CATCH
                + "                raise ApiError(no_answer_line(method, path, failed)) from None\n" + REFUSAL_CLOSE)


REFUSAL_READ_BEFORE = "            try:\n                refused_body = refused.read()\n" + REFUSAL_CLOSE


REFUSAL_KEPT = "            refused = error\n"


def forms_684_cases():
    """The four shapes of #684, each an echo that hide() of main left shown, with test values. Each case: (its name, the
    hidden text, the answer, what hide() must give). A JSON string inside a JSON answer, with a quote or with a backslash.
    A token in UTF-16 of each byte order read as UTF-8 and written by json.dumps, so each NUL is \\u0000. A repr echo of
    a text with both kinds of quote, which writes the apostrophe as \\'. And repr echoes of U+007F, U+0085 and U+E0001,
    which it writes as \\x7f, \\x85 and \\U000e0001. Then a JSON string written by three JSON passes, and the repr of a
    JSON string, which hide() reads with the other two texts of escaped_texts."""
    quote, backslash, token, both = 'test-key"684-value', "test-key\\684-value", "test-lite-token-684", "test'key\"684"
    cases = [
        ("a key with a quote, JSON-quoted twice", quote, json.dumps({"msg": json.dumps(quote)[1:-1]}), '{"msg": "[hidden]"}'),
        ("a key with a backslash, JSON-quoted twice", backslash, json.dumps({"msg": json.dumps(backslash)[1:-1]}),
         '{"msg": "[hidden]"}'),
        ("a token in UTF-16-LE read as UTF-8, in JSON", token, json.dumps({"out": token.encode("utf-16-le").decode("utf-8")}),
         '{"out": "[hidden]\\u0000"}'),
        ("a token in UTF-16-BE read as UTF-8, in JSON", token, json.dumps({"out": token.encode("utf-16-be").decode("utf-8")}),
         '{"out": "\\u0000[hidden]"}'),
        ("a key with an apostrophe and a quote, in a repr echo", both, "bad value " + repr(both), "bad value '[hidden]'"),
        # The other two texts that hide() reads for an answer with two backslashes in a row.
        ("a key with a quote, JSON-quoted three times", quote,
         "bad " + json.dumps(json.dumps(json.dumps(quote)[1:-1])[1:-1])[1:-1] + " given", "bad [hidden] given"),
        ("a key with a quote, in a repr echo of its JSON", quote, "bad " + repr(json.dumps(quote))[1:-1] + " given",
         'bad "[hidden]" given'),
    ]
    for code, name in ((0x7F, "U+007F"), (0x85, "U+0085"), (0xE0001, "U+E0001")):
        value = "test-key" + chr(code) + "684"
        cases.append((f"a key with {name}, in a repr echo", value, "bad value " + repr(value), "bad value '[hidden]'"))
    return cases


def forms_684_problems(push):
    """What goes wrong when Api.hide reads the answer of each case of forms_684_cases (#684)."""
    problems = []
    for name, secret, answer, want in forms_684_cases():
        api = push.Api("http://127.0.0.1:1", "lab", "wm_test-push-key")
        api.hidden.append(secret)
        got = api.hide(answer)
        if got != want:
            problems.append(f"{name}: shows {ascii(got)[:200]}, and must show {ascii(want)}")
    return problems


# A token of 1,024 characters, the cap of the token rule (#547). It passes the rest of the rule.
CAP_TOKEN = "Ab/9" * 256


# ---- a token split by format characters or written as escapes (#620, #698) ----

# The cases of #620 for the split finder that lite_call.py and push.py copy from mc_common.py: the shapes of the cases of
# PR 634 in engines/morning-check/tests/test_mc_common.py, as engines/langgraph/tests/test_token_shape.py has them for
# LangGraph (PR 693). The finder is the one of PR 714, which also reads a slash as \/ (#698). Each case takes the module,
# the kind of file ("lite_call" or "push"), the path of its file and `only` (the time cases whose text starts with it),
# and gives (ok, detail).
SPLIT_TOKEN = "f1Tok/en+Q7x9"
ZWSP = chr(0x200B)
SPLIT_KINDS = ("lite_call", "push")
SPLIT_FILES = {"lite_call": FLOW_DIR / "lite_call.py", "push": WINDMILL / "push.py"}


def split_shapes(t):
    """The echoes of the token t that the split finder hides: split by format characters, raw or written, and written as
    escapes or %XX, in either letter case, and a slash as \\/ inside such an echo."""
    escaped = [f"\\u{ord(c):04x}" for c in t]
    return {
        "a raw zero width space in the middle": t[:5] + ZWSP + t[5:],
        "a raw zero width space between every two characters": ZWSP.join(t),
        "raw U+200D, U+FEFF and U+2060 in a run": (chr(0x200D) + chr(0xFEFF) + chr(0x2060)).join(t),
        "a literal \\u200b in the middle": t[:5] + "\\u200b" + t[5:],
        "a literal \\u200b between every two characters": "\\u200b".join(t),
        "a literal \\u200B in capital letters": "\\u200B".join(t),
        "the escapes of U+2060 and U+FEFF in a run": "\\u2060\\ufeff".join(t),
        "the escape of U+E0001 that one_line writes": "\\U000e0001".join(t),
        "the escape of U+E0001 in capital letters": "\\U000E0001".join(t),
        "the surrogates that JSON writes for U+E0001": "\\udb40\\udc01".join(t),
        "a raw character and each escape in one run": (ZWSP + "\\u200b\\udb40\\udc01\\U000e0001").join(t),
        "every character as \\u00XX": "".join(escaped),
        "every character as \\u00XX in capital letters": "".join(f"\\u{ord(c):04X}" for c in t),
        "some characters as \\u00XX": t[:3] + escaped[3] + t[4:7] + escaped[7] + t[8:],
        "\\u00XX with the escape of a format character between": "\\u200b".join(escaped),
        "URL-escaped as urllib.parse.quote writes it": urllib.parse.quote(t, safe=""),
        "every character as %XX": "".join(f"%{ord(c):02X}" for c in t),
        "every character as %xx in lower case": "".join(f"%{ord(c):02x}" for c in t),
        "%XX with a raw zero width space between": ZWSP.join(f"%{ord(c):02x}" for c in t),
        "split by a zero width space and URL-escaped": urllib.parse.quote(t[:5] + ZWSP + t[5:], safe=""),
        "%XX bytes of a zero width space between every two characters": "%E2%80%8B".join(t),
        "%XX bytes of U+E0001 and of U+00AD in a run": "%F3%A0%80%81%C2%AD".join(t),
        "the escape \\U0000200b in the middle": t[:5] + "\\U0000200b" + t[5:],
        "the escape \\U0000200B in capital letters between every two characters": "\\U0000200B".join(t),
        "every character as \\U000000XX": "".join(f"\\U{ord(c):08x}" for c in t),
        "\\U000000XX with the escape of a format character between": "\\U0000feff".join(f"\\U{ord(c):08x}" for c in t),
        "a character as the escape of its other letter case": t[:2] + "\\u0074" + t[3] + "\\u004b" + t[5:],
        "a character as the %XX of its other letter case": t[:2] + "%74" + t[3] + "%4B" + t[5:],
        "a character as the escape \\U00000074 of its other letter case": t[:2] + "\\U00000074" + t[3:],
        **slash_shapes(t),
    }


# Tokens with a slash at the start and with two slashes, for the shapes of slash_shapes (#698).
SLASH_TOKENS = ("/en+Q7x9Tok", "f1/Tok/en")


def slash_shapes(t):
    """The echoes of the token t, which holds a slash, with each slash as \\/, as a JSON encoder that escapes the slash
    writes it, in each family of the finder (#698)."""
    def slashed(ways):
        return ["\\/" if c == "/" else way for c, way in zip(t, ways)]
    return {
        "the slash as \\/ with a raw zero width space between every two characters": ZWSP.join(slashed(t)),
        "the slash as \\/ with a literal \\u200b after the first character": slashed(t)[0] + "\\u200b" + "".join(slashed(t)[1:]),
        "the slash as \\/ with %E2%80%8B between every two characters": "%E2%80%8B".join(slashed(t)),
        "the slash as \\/, every other character as \\u00XX with a literal \\u200b between":
            "\\u200b".join(slashed([f"\\u{ord(c):04x}" for c in t])),
        "the slash as \\/ and every other character as \\U000000XX": "".join(slashed([f"\\U{ord(c):08x}" for c in t])),
        "the slash as \\/ and every other character as %XX": "".join(slashed([f"%{ord(c):02X}" for c in t])),
    }


def split_hides(mod, kind, text, token, hidden):
    """The names of the finders of the file whose answer for `text` is not the one with `hidden` in its place. For
    lite_call: without_token, the step of every Lite call, hidden_as_langgraph, the step of List servers, and
    token_hidden, its step of a result read as data. For push: Api.hide."""
    if kind == "push":
        api = mod.Api("http://127.0.0.1:1", "lab", "wm_test-push-key")
        api.hidden.append(token)
        return [] if api.hide(text) == hidden else ["hide"]
    bad = [name for name, step in (("without_token", mod.without_token), ("hidden_as_langgraph", mod.hidden_as_langgraph))
           if step(text, token) != hidden]
    return bad + ([] if mod.token_hidden({"m": [text]}, token) == {"m": [hidden]} else ["token_hidden"])


def split_shapes_hidden(mod, kind, path, only):
    echoes = [(SPLIT_TOKEN, shape, echo) for shape, echo in split_shapes(SPLIT_TOKEN).items()]
    echoes += [(t, shape, echo) for t in SLASH_TOKENS for shape, echo in slash_shapes(t).items()]
    missed = [f"{t} {shape} ({'/'.join(bad)})" for t, shape, echo in echoes
              if (bad := split_hides(mod, kind, f"bad {echo} given", t, "bad [hidden] given"))]
    return not missed, f"{len(echoes) - len(missed)} of {len(echoes)} shapes hidden; missed={missed}"


def split_backslash_at_end(mod, kind, path, only):
    # A token that ends in a backslash, echoed as JSON and as repr write it, ends in two backslashes. The forms of the
    # engine come before the split finder, which reads one backslash, so the echo is hidden whole.
    t = SPLIT_TOKEN + "\\"
    echoes = {"json.dumps": json.dumps(t)[1:-1], "repr": repr(t)[1:-1], "as it is": t}
    missed = [f"{name} ({'/'.join(bad)})" for name, echo in echoes.items()
              if (bad := split_hides(mod, kind, f"bad {echo} given", t, "bad [hidden] given"))]
    return not missed, f"{len(echoes) - len(missed)} of {len(echoes)} echoes hidden whole; missed={missed}"


def split_look_alike_kept(mod, kind, path, only):
    # An escape of a character that is not a format character, a character left out, a broken escape and a %XX of another
    # character stand where the token has its next character. A \u of 8 digits and a \U of 4 are no escape, and neither
    # is a \/ that stands for no slash of the token.
    texts = ("f1Tok\\u0041/en+Q7x9", "f1To" + ZWSP + "/en+Q7x9", "f1Tok\\u200/en+Q7x9", "f1Tok%41/en+Q7x9",
             "f1Tok\\u000e0001/en+Q7x9", "f1Tok\\u0000200b/en+Q7x9", "f1Tok\\U200b/en+Q7x9", "f1Tok\\U0001/en+Q7x9",
             "f1Tok\\/\\/en+Q7x9", "f1Tok" + ZWSP + "\\\\/en+Q7x9")
    changed = [ascii(x) for x in texts if split_hides(mod, kind, x, SPLIT_TOKEN, x)]
    return not changed, f"{len(texts) - len(changed)} of {len(texts)} texts kept; changed={changed}"


def split_next_to_kept(mod, kind, path, only):
    # A run of format characters before or after the token is not a part of it, whatever the form of each.
    t, changed, n = SPLIT_TOKEN, [], 0
    echoes = {"split": t[:5] + ZWSP + t[5:], "u-escaped": "".join(f"\\u{ord(c):04x}" for c in t),
              "percent": "".join(f"%{ord(c):02x}" for c in t), "plain": t}
    for next_to in (ZWSP, ZWSP + chr(0xFEFF), "\\u200b", "\\U000e0001", "\\U0000200b", "\\udb40\\udc01", "%E2%80%8B"):
        for shape, echo in echoes.items():
            n += 1
            if split_hides(mod, kind, f"bad {next_to}{echo}{next_to} given", t, f"bad {next_to}[hidden]{next_to} given"):
                changed.append(f"{ascii(next_to)}/{shape}")
    return not changed, f"{n - len(changed)} of {n} kept the text next to the token; changed={changed}"


def inside_a_form_echoes():
    """(name, token, echo): a split token whose first characters stand inside the written form of a format character, so
    a reader reads the form and not the token. The six of PR 634, then one for each distance back from the first
    character of the token to the start of the form, 1 to 11, each guarded only by the look-behind of that distance:
    \\u200b (6 characters) for 1 to 5, \\U000e0001 (10) for 6 to 9, the JSON surrogates of U+E0001 and its %XX bytes
    (12) for 10 and 11."""
    rows = [("634-u20", "0b3f9a2c7d", "\\u20" + "0b3" + ZWSP + "f9a2c7d"),
            ("634-U000e00", "01a2b3c4d5", "\\U000e00" + "01a2" + ZWSP + "b3c4d5"),
            ("634-percent", "8b3f9a2c7d", "%E2%80%" + "8b3f9" + ZWSP + "a2c7d"),
            ("634-backslash", "u200b3f9a2c", "\\" + "u200b3f" + ZWSP + "9a2c"),
            ("634-percent-lead", "%80%8b3f9a", "%E2" + "%80%8b3f" + ZWSP + "9a"),
            ("634-pair", "udc01b3f9a", "\\udb40\\" + "udc01b3" + ZWSP + "f9a")]
    forms = [(k, "\\u200b") for k in range(1, 6)] + [(k, "\\U000e0001") for k in range(6, 10)]
    forms += [(k, f) for k in (10, 11) for f in ("\\udb40\\udc01", "%F3%A0%80%81")]
    for k, form in forms:
        rows.append((f"distance-{k}-{form}", form[k:] + "Q1x9z", form + "Q1" + ZWSP + "x9z"))
    return rows


def split_start_inside_a_form_kept(mod, kind, path, only):
    changed = [name for name, token, echo in inside_a_form_echoes()
               if split_hides(mod, kind, f"bad {echo} given", token, f"bad {echo} given")]
    n = len(inside_a_form_echoes())
    return not changed, f"{n - len(changed)} of {n} texts kept; changed={changed}"


def mc_common_of_checkout():
    """mc_common.py of the checkout. It holds the finder of PR 714, which also reads a slash as \\/ (#698)."""
    return load(ROOT / "engines" / "morning-check" / "mc_common.py", "mc_common_of_checkout")


def split_same_as_mc_common(mod, kind, path, only):
    """split_token_regex of the file builds the pattern of split_token_regex of mc_common.py, for 8 shapes
    of PR 634, the two of SLASH_TOKENS, the cap and one token for each character of the token rule as its first character
    (c + "Q1x"), since
    INSIDE_A_UNIT acts on the first character only. The units of a run, inside_a_unit and the constants INSIDE_A_UNIT,
    ESCAPE_U, ESCAPE_BIG_U and JSON_SLASH are compared as they are. lite_call's token_pattern ends with that pattern, and
    push's split_pattern is it."""
    mcc = mc_common_of_checkout()
    tokens = [SPLIT_TOKEN, *SLASH_TOKENS, "%80%8BQ1x", "0b3f9a2c7d", "u200b3f9a2c", "U000e0001Q1x", "a/b+c=d%e", "Z", CAP_TOKEN]
    tokens += [chr(n) + "Q1x" for n in range(0x21, 0x7F)]
    differ = [tok[:12] for tok in tokens if mod.split_token_regex(tok) != mcc.split_token_regex(tok)]
    if kind == "lite_call":
        differ += [f"token_pattern {tok[:12]}" for tok in tokens
                   if not mod.token_pattern(tok).endswith("|" + mcc.split_token_regex(tok))]
    elif mod.split_pattern([SPLIT_TOKEN], "\\").pattern != "(?:" + mcc.split_token_regex(SPLIT_TOKEN) + ")":
        differ.append("split_pattern")
    same_units = mod.format_run_units() == mcc.format_run_units() and mod.inside_a_unit() == mcc.inside_a_unit()
    constants = ("INSIDE_A_UNIT", "ESCAPE_U", "ESCAPE_BIG_U", "JSON_SLASH")
    differ_constants = [name for name in constants if getattr(mod, name) != getattr(mcc, name)]
    ok = not differ and same_units and not differ_constants
    return ok, (f"{len(tokens) - len(differ)} of {len(tokens)} tokens the same; differ={differ} units_same={same_units}"
                f" constants_differ={differ_constants}")


# A token that holds 12 written zero width spaces. In it, a run of the finder and the characters of the token read the
# same text, so a search that fails takes about 15 s of CPU time on the text of 146 characters below. split_fits keeps
# the finder off such a token, so it is found as it is (Windmill's own rule).
SPLIT_WRITTEN_RUN_TOKEN = "a" + "\\u200b" * 12 + "z"


def split_time_cases():
    """(what, token, unit, characters, end): the time shapes of PR 634, two of \\/ (#698) and two of a token that holds
    the written forms of a run, the second with the u of each in upper case. The text is the unit repeated to the count of characters, then the end. Only a text
    that holds the token as it is holds it. The case of one run of 200,000 backslashes is the one of the review of PR
    714: with many short runs, a slash read as one or more backslashes and a slash passed."""
    t, miss = SPLIT_TOKEN, SPLIT_TOKEN[:-1]
    return [
        ("one run of 200,000 backslashes and a q, and a token that starts with a slash", SLASH_TOKENS[0], "\\", 200_000, "q"),
        ("each copy of a token prefix followed by 400 raw zero width spaces", t, miss + ZWSP * 400, 200_000, ""),
        ("each copy of a token prefix followed by 60 escapes", t, miss + "\\u200b" * 60, 200_000, ""),
        ("each copy of a token prefix followed by a mixed run", t,
         miss + (ZWSP + "\\u200b" + chr(0x2060) + "\\ufeff\\udb40\\udc01\\U000e0001") * 25, 200_000, ""),
        ("each copy of a token prefix, its slash as \\/, followed by 60 escapes", t,
         miss.replace("/", "\\/") + "\\u200b" * 60, 200_000, ""),
        ("a run of \\ufeff escapes and a token that starts with f", t, "\\ufeff" * 33_333, 200_000, ""),
        ("a run of \\u200b escapes and a token that starts with b", "b1Tok/en+Q7x9", "\\u200b" * 33_333, 200_000, ""),
        ("a run of \\U000e0001 escapes and a token that starts with 1", "1Tok/en+Q7x9", "\\U000e0001" * 20_000, 200_000, ""),
        ("a run of surrogate pairs and a token that starts with 1", "1Tok/en+Q7x9", "\\udb40\\udc01" * 16_666, 200_000, ""),
        ("a run of %E2%80%8B and a token that starts with b", "b1Tok/en+Q7x9", "%E2%80%8B" * 22_222, 200_000, ""),
        ("the near miss of the token repeated", t, miss, 200_000, ""),
        ("plain text", t, "lorem ipsum dolor sit amet. ", 200_000, ""),
        ("400,000 characters of \\ufeff escapes", t, "\\ufeff" * 66_666, 400_000, ""),
        ("400,000 characters of the near miss repeated", t, miss, 400_000, ""),
        ("400,000 characters of \\u0066 escapes", t, "\\u0066" * 66_666, 400_000, ""),
        ("400,000 characters of %2566", t, "%2566" * 80_000, 400_000, ""),
        ("a run of \\u200b escapes and a token that starts with 0b", "0b3f9a2c7d", "\\u200b" * 33_333, 200_000, ""),
        ("a run of \\ufeff escapes and a token that starts with ff", "ff3a9c2d7b", "\\ufeff" * 33_333, 200_000, ""),
        ("a run of \\U0000200b escapes and a token that starts with 0b", "0b3f9a2c7d", "\\U0000200b" * 20_000, 200_000, ""),
        ("a run of \\U000e0001 escapes and a token that starts with 01", "01a2b3c4d5", "\\U000e0001" * 20_000, 200_000, ""),
        ("a run of %E2%80%8B and a token that starts with 8b", "8b3f9a2c7d", "%E2%80%8B" * 22_222, 200_000, ""),
        ("a run of surrogate pairs and a token that starts with 01", "01a2b3c4d5", "\\udb40\\udc01" * 16_666, 200_000, ""),
        ("a run of %F3%A0%80%81 and a token that starts with 81", "81a2b3c4d5", "%F3%A0%80%81" * 16_666, 200_000, ""),
        ("a run of \\U000e0001 escapes, a Q and the token 01Q", "01Q", "\\U000e0001" * 20_000, 200_000, "Q"),
        ("a run of \\u200b escapes and a token that starts with u200b", "u200b3f9a2c", "\\u200b" * 33_333, 200_000, ""),
        ("a run of \\u200b escapes and a token that starts with a backslash", "\\u200bQ1x", "\\u200b" * 33_333, 200_000, ""),
        # split_fits keeps the finder off the token above, which holds the text of an escape of U+200B. It keeps it off
        # the token here too, which writes the u in upper case: the finder reads the token in either letter case, so the
        # token reads the same text (erik-session's review of PR 18).
        ("a run of \\u200b escapes and the token \\U200BQ1x", "\\U200BQ1x", "\\u200b" * 33_333, 200_000, ""),
        ("a run of %E2%80%8B and a token that starts with %80%8B", "%80%8BQ1x", "%E2%80%8B" * 22_222, 200_000, ""),
        ("a token that holds 12 written zero width spaces", SPLIT_WRITTEN_RUN_TOKEN, "a" + "\\u200b" * 24 + "y", 146, ""),
        ("a token that writes U+200B 12 times as \\U200B", SPLIT_WRITTEN_RUN_TOKEN.replace("\\u200b", "\\U200B"),
         "a" + "\\u200b" * 24 + "y", 146, ""),
    ]


# The child of split_time: it loads the file of argv[1] as the kind of argv[2], reads the cases on stdin and prints the
# CPU seconds of each search over each text. For lite_call: a search of token_regex and one of wide_token_regex, each
# pattern compiled first. For push: Api.hide, which builds its patterns for each text.
SPLIT_TIME_CHILD = """
import importlib.util, json, sys, time
spec = importlib.util.spec_from_file_location("split_timed", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
out = []
for token, unit, size, end in json.loads(sys.stdin.read()):
    text = (unit * (size // len(unit) + 1))[:size] + end
    if sys.argv[2] == "push":
        api = mod.Api("http://127.0.0.1:1", "lab", "wm_test-push-key")
        api.hidden.append(token)
        start = time.process_time()
        found = "[hidden]" in api.hide(text)
    else:
        patterns = [mod.token_regex(token), mod.wide_token_regex(token)]
        start = time.process_time()
        found = any([p.search(text) is not None for p in patterns])
    out.append([time.process_time() - start, found])
print(json.dumps(out))
"""


def split_time(mod, kind, path, only):
    """A search that finds nothing takes CPU time in step with the text: under 2 s for each time case at 200,000 and
    400,000 characters, and the child that runs them all ends within 10 s for each case."""
    cases = [c for c in split_time_cases() if c[0].startswith(only)]
    try:
        r = subprocess.run([sys.executable, "-I", "-c", SPLIT_TIME_CHILD, str(path), kind], capture_output=True,
                           input=json.dumps([c[1:] for c in cases]).encode("utf-8"), timeout=10 * len(cases))
    except subprocess.TimeoutExpired:
        return False, f"the child took over {10 * len(cases)} s for {len(cases)} cases"
    if r.returncode != 0:
        return False, "the child failed: " + r.stderr.decode("utf-8", "replace")[-200:]
    times = json.loads(r.stdout)
    slow = [f"{c[0]}: {s:.3f} s" for c, (s, _) in zip(cases, times) if s >= 2]
    # The plain token 01Q stands at the end of the last \\U000e0001 and the Q. No other text holds its token. hide() of
    # push reads only the first SHOWN characters, so for push that token is past what it reads.
    read = mod.SHOWN if kind == "push" else None
    found = [what for (what, token, unit, size, end), (_, f) in zip(cases, times)
             if f != (token in ((unit * (size // len(unit) + 1))[:size] + end)[:read])]
    worst = max(times)[0] if times else 0.0
    return bool(cases) and not slow and not found, (f"{len(cases) - len(slow)} of {len(cases)} under 2 s CPU, the most "
                                                    f"{worst:.3f} s; slow={slow} found_not_as_expected={found}")


def split_cap(mod, kind, path, only):
    """push.py reads a token or a value of at most SPLIT_MAX characters, and SPLIT_MAX is 64 or less, with the split
    finder. A longer one gets no split pattern, so a hide() of the cut echo of 160 backslashes of time_problems compiles
    none. A short text that holds a written form of a format character does not fit either, also with the u of the
    escape in upper case (erik-session's review of PR 18). The tokens of the time cases of 12 such forms are past the
    cap, so in push.py only this check keeps that rule. lite_call.py builds its patterns once for each call and has no
    such cap."""
    if kind != "push":
        return True, "no cap in lite_call.py"
    cap = mod.SPLIT_MAX
    got = (cap <= 64, mod.split_fits("a" * cap), mod.split_fits("a" * (cap + 1)),
           mod.split_pattern(["\\" * 160 + "q"], "\\" * 100) is None, mod.split_fits("a\\u200bz"), mod.split_fits("a\\U200Bz"))
    return got == (True, True, False, True, False, False), (
        f"SPLIT_MAX {cap}; 64 or less, a text at the cap fits, one past it fits, no pattern for 160 backslashes, a written "
        f"form fits, a written form with a capital U fits: {got}")


SPLIT_CASES = {"split-shapes-hidden": split_shapes_hidden, "split-backslash-at-end": split_backslash_at_end,
               "split-look-alike-kept": split_look_alike_kept, "split-next-to-kept": split_next_to_kept,
               "split-start-inside-a-form-kept": split_start_inside_a_form_kept,
               "split-same-as-mc-common": split_same_as_mc_common, "split-time": split_time, "split-cap": split_cap}


def split_problems(mod, kind, path, only=""):
    """What goes wrong in the cases of SPLIT_CASES for the module `mod` of the file `path`, one line each, as "case:
    detail". With `only` as "case:what", only that case runs, and a time case runs only the texts that start with what."""
    name, _, what = only.partition(":")
    problems = []
    for case_name, case in SPLIT_CASES.items():
        if name and case_name != name:
            continue
        ok, detail = case(mod, kind, path, what)
        problems += [] if ok else [f"{case_name}{':' + what if what else ''}: {detail}"]
    return problems


def push_split_problems(push):
    """split_problems for push.py or a planted copy, which keeps its text as planted_text: the case named by the
    planted_case of the copy, or all of them."""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "push.py"
        text = getattr(push, "planted_text", None)
        path.write_text(text if text is not None else SPLIT_FILES["push"].read_text(encoding="utf-8"), encoding="utf-8")
        return split_problems(push, "push", path, getattr(push, "planted_case", None) or "")


def planted_push(old, new):
    """A copy of push.py with one guard taken out, loaded as a module. The module keeps its text as planted_text, for
    time_problems, which runs it in a process of its own."""
    text = (WINDMILL / "push.py").read_text(encoding="utf-8")
    assert text.count(old) == 1, old
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "push.py"
        path.write_text(text.replace(old, new), encoding="utf-8")
        planted = load(path, "planted_push")
    planted.planted_text = text.replace(old, new)
    return planted


def push_of_a_workflows_folder(push, files):
    """(exit code, printed text, calls as (method, path, body)) of `push` of a workflows folder that holds files ({name: text}),
    to a fake instance where nothing exists yet (#148 part 9). push.WORKFLOWS is the folder that the push builds its flows from."""
    calls = []

    def answer(h, path, body):
        calls.append((h.command, path, json.loads(body) if body else None))
        return 200, b"false" if "/exists/" in path else b"\"ok\"", "application/json"
    server = FakeServer(answer)
    try:
        with tempfile.TemporaryDirectory() as folder:
            for name, text in files.items():
                (Path(folder) / name).write_text(text, encoding="utf-8")
            out = io.StringIO()
            env = dict(NO_PROXY, WINDMILL_URL=server.url, WINDMILL_WORKSPACE="lab", WINDMILL_TOKEN="test-token-never-printed")
            # A planted copy of push.py lives in a folder of its own, so the places that it reads are set to the real ones.
            places = {"HERE": WINDMILL, "TREE": FLOW_DIR.parent, "SCRIPTS": FLOW_DIR, "WORKFLOWS": Path(folder)}
            with mock.patch.dict(os.environ, env), mock.patch.multiple(push, **places), mock.patch.object(push.time, "sleep"):
                code = push.main(["push"], out)
    finally:
        server.close()
    return code, out.getvalue(), calls


def two_workflow_files_problems(push):
    """What goes wrong when the push of a workflows folder of two files (the morning check and the on-call) does not send
    one flow for each file, with its scripts in it, and only the schedule files: the schedule of the morning check, and none
    for the on-call flow, which is new to Windmill."""
    files = {name: (ROOT / "workflows" / name).read_text(encoding="utf-8") for name in ("morning-check.json", "oncall.json")}
    code, text, calls = push_of_a_workflows_folder(push, files)
    created = [body for _, path, body in calls if path == "/api/w/lab/flows/create"]
    problems = [] if code == 0 else [f"answered {code}: {text[:200]}"]
    if [body["path"] for body in created] != ["f/lab/morning_check", "f/lab/oncall"]:
        problems.append(f"flows created: {[body['path'] for body in created]}, must be one for each file")
    if any("!inline " in json.dumps(body) for body in created):
        problems.append("a flow that was sent still names a script file in place of its text")
    schedules = [body["path"] for _, path, body in calls if path == "/api/w/lab/schedules/create"]
    if schedules != ["f/lab/morning_check_daily"]:
        problems.append(f"schedules created: {schedules}, must be the schedule file only")
    if [path for _, path, _ in calls if "/flows/update/" in path or ("oncall" in path and "/schedules/" in path)]:
        problems.append("a call updated a flow that was not there, or touched a schedule of the on-call flow")
    return problems


def refused_workflow_file_problems(push):
    """What goes wrong when a workflows folder of a good file and a file that the checker refuses does not stop the push with
    the reason of the checker, before any call to Windmill. The good file sorts first, so a push that sends as it builds
    sends it before it reaches the other."""
    good = (ROOT / "workflows" / "morning-check.json").read_text(encoding="utf-8")
    refused = json.loads(good)
    refused["ledger"]["not_a_key"] = "window.output.run_key"
    code, text, calls = push_of_a_workflows_folder(push, {"morning-check.json": good, "zz-refused.json": json.dumps(refused)})
    problems = []
    if code != 1:
        problems.append(f"answered {code}, must answer 1")
    if "refused by check_workflow.py" not in text or "ledger.not_a_key" not in text:
        problems.append(f"does not give the reason of the checker: {text[:200]}")
    if calls:
        problems.append(f"sent {len(calls)} calls before the refusal, must send none")
    return problems


def refused_flow_name_problems(push):
    """What goes wrong when a workflows folder of a good file and a file whose `workflow` key gives a flow name that is not
    letters, digits and _ does not stop the push with a message that names the file and the name, before any call (the name
    goes into the request path as it is, so a space, ? or / would reach the request line). The good file sorts first."""
    good = (ROOT / "workflows" / "morning-check.json").read_text(encoding="utf-8")
    problems = []
    for key in ("a b", "a/b", "a?b", ".."):
        doc = json.loads(good)
        doc["workflow"] = key
        code, text, calls = push_of_a_workflows_folder(push, {"morning-check.json": good, "zz-bad.json": json.dumps(doc)})
        if code != 1:
            problems.append(f"key {key!r}: answered {code}, must answer 1")
        if "zz-bad.json" not in text or repr(key) not in text or "letters, digits" not in text:
            problems.append(f"key {key!r}: does not name the file and the name: {text[:200]}")
        if calls:
            problems.append(f"key {key!r}: sent {len(calls)} calls before the refusal, must send none")
    return problems


def one_flow_path_problems(push):
    """What goes wrong when two files of a workflows folder that give one flow path (`morning-check` and `morning_check`, or
    a copy that kept its key) do not stop the push with a message that names both files and the path, before any call."""
    good = (ROOT / "workflows" / "morning-check.json").read_text(encoding="utf-8")
    renamed = json.loads(good)
    renamed["workflow"] = "morning_check"
    problems = []
    for case, second, text_of_second in (("a key with _ for -", "morning_check.json", json.dumps(renamed)),
                                         ("a copy that kept its key", "morning-check2.json", good)):
        code, text, calls = push_of_a_workflows_folder(push, {"morning-check.json": good, second: text_of_second})
        if code != 1:
            problems.append(f"{case}: answered {code}, must answer 1")
        if "morning-check.json" not in text or second not in text or "f/lab/morning_check" not in text:
            problems.append(f"{case}: does not name both files and the path: {text[:200]}")
        if calls:
            problems.append(f"{case}: sent {len(calls)} calls before the refusal, must send none")
    return problems


# The plants of push.py run in PLANT_PARTS files, each every PLANT_PARTS-th one by its index (#720), so that no file runs long on Windows.
PLANT_PARTS = 3

PLANT_FILE = re.compile(r"test_morning_check_flow_push_plants_(\d+)\.py")


def plants_of_part(path):
    """The plants of PUSH_PLANTS that the plants file at the path runs: part k, from the k in the file's name, is every PLANT_PARTS-th
    plant from the index k - 1. A file that is not named for a part has none, which makes its case fail."""
    found = PLANT_FILE.fullmatch(Path(path).name)
    return PUSH_PLANTS[int(found.group(1)) - 1::PLANT_PARTS] if found else []


def plant_part_files(folder=HERE):
    """The numbers in the names of the plants files in the folder, sorted."""
    return sorted(int(found.group(1)) for found in (PLANT_FILE.fullmatch(p.name) for p in Path(folder).iterdir()) if found)


def plant_part_problems(numbers, parts=PLANT_PARTS):
    """What is wrong with the numbers of the plants files: the parts 1 to `parts` must each be a file once. A part with no file
    drops its plants and a part with two files runs its plants twice, and every case stays green."""
    problems = [f"part {k} has no plants file" for k in range(1, parts + 1) if k not in numbers]
    problems += [f"part {k} has {numbers.count(k)} plants files" for k in sorted(set(numbers)) if numbers.count(k) > 1]
    problems += [f"a plants file of part {k} runs plants of another part, as there are {parts}" for k in sorted(set(numbers)) if k > parts or k < 1]
    return problems


PUSH_PLANTS = [(secret_problems, "if holds_a_key(path) and not secret:", "if False:"),
               (secret_problems, "if not secret and not stays_plain:", "if False:"),
               (secret_problems, 'stays_plain = isinstance(current, dict) and current.get("is_secret") is False',
                'stays_plain = not (isinstance(current, dict) and current.get("is_secret") is True)'),
               # field-1's plant 3 of PR 264: an object with no is_secret, or with is_secret null, taken as plain.
               (secret_problems, 'current.get("is_secret") is False', 'current.get("is_secret") is not True'),
               # The near names: no normalising, no stripping, and the key path only in place of the last part.
               (secret_problems, 'folded = unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", path).casefold())',
                "folded = path"),
               (secret_problems, 'return [part.strip() for part in folded.split("/") if part.strip()]',
                'return folded.split("/")'),
               (secret_problems, 'return skeleton(last) in KEY_NAMES or skeleton(EXTENSION.sub("", last)) in KEY_NAMES',
                'return "/".join(parts) in KEY_VARIABLES'),
               (connection_problems, "except (urllib.error.URLError, OSError) as failed:", "except ArithmeticError as failed:"),
               # A closed connection (RemoteDisconnected, an OSError) needs OSError in the catch (#299).
               (connection_problems, "except (urllib.error.URLError, OSError) as failed:",
                "except urllib.error.URLError as failed:"),
               # A last part with a backslash or a character outside ASCII (#299): no rule, or one half of it.
               (secret_problems, "if odd_last_part(path) and not secret:", "if False:"),
               (secret_problems, '"\\\\" in last', "False", "f\\lab\\step_runner_key"),
               (secret_problems, "not last.isascii()", "False", "f/lab/l\u0131te_mcp_token"),
               # An answer that is not HTTP, or an address that cannot be used (#299): each half of the catch, no check
               # of the scheme, and a line that prints the text of the error.
               (answer_problems, "except (http.client.HTTPException, ValueError) as failed:", "except ValueError as failed:"),
               (answer_problems, "except (http.client.HTTPException, ValueError) as failed:",
                "except http.client.HTTPException as failed:"),
               (answer_problems, 'if urllib.parse.urlsplit(self.base).scheme not in ("http", "https"):', "if False:"),
               (answer_problems, "({kind(failed)})", "({failed})"),
               # The near names in ASCII of field-1's review of PR 306. Each plant names the case that it must fail.
               (secret_problems, "last.endswith(\".\")", "False", "f/lab/lite_mcp_url. without"),
               (secret_problems, SKELETON_LINE, 'SKELETON = str.maketrans("i05", "los")', "f/lab/1ite_mcp_token"),
               (secret_problems, SKELETON_LINE, 'SKELETON = str.maketrans("1i5", "lls")', "f/lab/lite_mcp_t0ken"),
               # The near names of field-1's review of PR 316: the skeleton without i, 1 or 5, and with a -, a + or a _
               # kept. Then a skeleton that refuses too much: a name that only starts with a key name.
               (secret_problems, SKELETON_LINE, 'SKELETON = str.maketrans("105", "los")', "f/lab/Iite_mcp_token without"),
               (secret_problems, SKELETON_LINE, 'SKELETON = str.maketrans("i05", "los")', "f/lab/l1te_mcp_token without"),
               (secret_problems, SKELETON_LINE, 'SKELETON = str.maketrans("1i0", "llo")', "f/lab/5tep_runner_key without"),
               (secret_problems, SQUEEZE_LINE, SQUEEZE_LINE.replace("0-9", "0-9-"), "f/lab/step-runner-key without"),
               (secret_problems, SQUEEZE_LINE, SQUEEZE_LINE.replace("0-9", "0-9+"), "f/lab/step+runner+key without"),
               (secret_problems, SQUEEZE_LINE, SQUEEZE_LINE.replace("0-9", "0-9_"), "f/lab/step__runner_key without"),
               (secret_problems, "skeleton(last) in KEY_NAMES or", "skeleton(last).startswith(KEY_NAMES) or",
                "f/lab/lite_mcp_token_2"),
               # The near names of field-1's merge review of PR 341: the skeleton of PR 341 back (- and + as _, a run
               # of _ as one, no _ at the ends), a dot or a space kept, and no extension left out. Then rules that
               # refuse too much: digits left out too, and an extension that can also start with _ and hold digits.
               (secret_problems, SQUEEZE_LINE, 'return re.sub("[-+_]+", "_", name.translate(SKELETON)).strip("_")',
                "f/lab/steprunnerkey without"),
               (secret_problems, SQUEEZE_LINE, SQUEEZE_LINE.replace("0-9", "0-9."), "f/lab/step.runner.key without"),
               (secret_problems, SQUEEZE_LINE, SQUEEZE_LINE.replace("0-9", "0-9 "), "f/lab/step runner key without"),
               (secret_problems, 'skeleton(EXTENSION.sub("", last))', "skeleton(last)", "f/lab/lite_mcp_token.json without"),
               (secret_problems, SQUEEZE_LINE, SQUEEZE_LINE.replace("a-z0-9", "a-z"), "f/lab/lite_mcp_token_2"),
               (secret_problems, 'EXTENSION = re.compile(r"\\.[a-z]{1,5}$")', 'EXTENSION = re.compile(r"[._][a-z0-9]{1,5}$")',
                "f/lab/step_runner_key_notes"),
               (secret_problems, "ESCAPE.search(last) is not None", "False", "f/lab%2Fstep_runner_key"),
               (secret_problems, "ESCAPE.search(last) is not None", "False", "f/lab%5clite_mcp_token"),
               (secret_problems, "not last.isprintable()", "False", "f/lab/lite_mcp_url\x00 without"),
               # A rule that refuses too much: any %, or any dot. The good name with both inside must stay plain.
               (secret_problems, 'ESCAPE = re.compile("%[0-9a-f]{2}")', 'ESCAPE = re.compile("%")', "f/lab/report-1.0_at_100%"),
               (secret_problems, "last.endswith(\".\")", '"." in last', "f/lab/report-1.0_at_100%"),
               # A refused answer that echoes the request: no hiding, the cut before the hiding, no URL-encoded or
               # JSON-escaped forms, and the value left out of what is hidden.
               (echo_problems, "found = pattern.match(text, at)", "found = None", "push with an echo as sent"),
               (echo_problems, 'shown = self.hide(refused_body.decode("utf-8", "replace"))',
                'shown = self.hide(refused_body.decode("utf-8", "replace")[:300])', "push with an echo cut at 300"),
               (echo_problems, ', "".join(f"%{byte:02x}" for byte in char.encode("utf-8", "surrogatepass"))', "",
                "variable with an echo URL-encoded"),
               (echo_problems, 'forms.add("+")', "pass", "variable with an echo URL-encoded"),
               (echo_problems, "json.dumps(char)[1:-1], ", "", "variable with an echo JSON-escaped"),
               # The forms of field-1's review of PR 316: the match in one letter case, no line break between two
               # characters, a line break with no spaces after it, and no \/ or \uXXXX.
               (echo_problems, "for form in sorted(readers, key=len, reverse=True)),\n                           re.IGNORECASE)",
                "for form in sorted(readers, key=len, reverse=True)))", "variable with an echo in another case"),
               (echo_problems, RUN_LINE, 'RUN = ""', "push with an echo split by a newline"),
               (echo_problems, GAP_LINE, GAP_LINE.replace("\\t\\n\\r ", "\\n\\r"), "push with an echo split by a CRLF and a space"),
               (echo_problems, 'forms.add("\\\\/")', "pass", "variable with an echo JSON with \\/ for a slash"),
               (echo_problems, 'forms.add(f"\\\\u{ord(char):04x}")', "pass", "variable with an echo JSON with \\u003c for <"),
               (echo_problems, 'forms.add(f"\\\\u{ord(char):04x}")', "pass",
                "variable with an echo JSON with \\uXXXX for each other character"),
               (echo_problems, "api.hidden.append(value)", "pass", "variable with an echo as sent"),
               # The forms of field-1's merge review of PR 341: no bare CR, no run, no space or tab, no NUL and no JSON
               # escape between two characters, no named or numeric HTML entity or no zeros in front of a number, no
               # UTF-16 or UTF-32 form of a character outside ASCII, no hex, no base64 at offset 2, and no URL-safe
               # alphabet. Then the rules of hide() and echoes() itself: the core of the base64 one character wider at
               # either end, hex and base64 for short tokens too or only from 9 bytes on, a long value matched by its
               # head only, a match that goes on at the next character, and a run of spaces in a value that is not
               # read as part of the gap.
               (echo_problems, GAP_LINE, GAP_LINE.replace("\\n\\r", "\\n"), "push with an echo split by a bare CR"),
               (echo_problems, RUN_LINE, 'RUN = f"(?:{GAP})?"', "push with an echo split by two LFs"),
               (echo_problems, GAP_LINE, GAP_LINE.replace("\\r ", "\\r"), "push with an echo split by spaces and tabs"),
               (echo_problems, GAP_LINE, GAP_LINE.replace(" \\x00", " "), "push with an echo in UTF-16"),
               (echo_problems, GAP_LINE, GAP_LINE.replace("|\\\\\\x00*[nrt]", ""), "push with an echo split by a JSON \\n escape"),
               (echo_problems, "forms.add(ENTITIES[char])", "pass", "variable with an echo with HTML entities"),
               (echo_problems, 'entity("", str(ord(char)), nuls), entity("x", f"{ord(char):x}", nuls)', "",
                "push with an echo with numeric HTML entities"),
               (echo_problems, 'f"(?:0{nuls})*" + ', "", "push with an echo with numeric HTML entities"),
               (echo_problems, "for code in WIDE:", "for code in ():", "variable with an echo in UTF-16"),
               (echo_problems, "forms.append(RUN.join(data.hex()))", "pass", "push with an echo as hex"),
               (echo_problems, "for offset in (0, 1, 2):", "for offset in (0, 1):", "push with an echo as base64"),
               (echo_problems, 'BASE64 = {"+": "[+-]", "/": "[/_]"}', 'BASE64 = {"+": "[+]", "/": "/"}',
                "variable with an echo as URL-safe base64 without padding"),
               (hide_problems, "(8 * offset + 5) // 6", "8 * offset // 6", "base64 at offset 1"),
               (hide_problems, "8 * (offset + len(data)) // 6]", "(8 * (offset + len(data)) + 5) // 6]", "base64 at offset 2"),
               (hide_problems, ENCODED_LINE, "ENCODED_FROM = 1", "the token J:"),
               (hide_problems, ENCODED_LINE, "ENCODED_FROM = 9", "the token Jx7Jx7Jx:"),
               (hide_problems, 'rest = "(?s:.*)" if len(secret) > SHOWN else ""', 'rest = ""',
                "a value of 500 characters as it is at character 50"),
               (hide_problems, "shown, at = shown + HIDDEN, end", "shown, at = shown + HIDDEN, at + 1",
                "a value after 30 echoes of the token"),
               (hide_problems, "    pattern, at = [], 0\n    for blank, chars in itertools.groupby(inner, apart):",
                "    pattern, at = [], 0\n    for blank, chars in itertools.groupby(inner, lambda char: False):",
                "a value with each run of spaces as one space"),
               # field-1's review of PR 369: no run of NULs inside a form, as before (only the GAP between two characters
               # takes a NUL), or none for an answer with a NUL in it, or none inside a plain form or a numeric entity
               # only, or none inside a JSON escape of the GAP. Then the rule for U+4100: its UTF-16 form taken
               # anywhere, or not at all, or only with a NUL after it or before it. Then field-1's plants: a run of
               # separators in a value read as a plain RUN, and an extension of 1 to 4 letters.
               (hide_problems, 'NULS = r"\\x00*"', 'NULS = ""', "a value JSON-quoted in UTF-16-LE"),
               (echo_problems, 'nuls = NULS if "\\x00" in text else ""', 'nuls = ""',
                "variable with an echo JSON-escaped in UTF-16"),
               (hide_problems, "nuls.join(map(re.escape, form))", '"".join(map(re.escape, form))',
                "a value %-encoded in UTF-32-BE"),
               (hide_problems, 'return nuls.join(["&", "#", *prefix,', 'return "".join(["&", "#", *prefix,',
                "a value with numeric HTML entities in UTF-16-BE"),
               (hide_problems, GAP_LINE, GAP_LINE.replace("\\\\\\x00*[nrt]", "\\\\[nrt]"),
                "a value JSON-quoted in UTF-16-BE"),
               (hide_problems, "(lone if len(wide) == 1 and wide.isascii() else forms).add(wide)", "forms.add(wide)",
                "the value U+4100 in UTF-8"),
               (hide_problems, "for one in sorted(lone)", "for one in ()", "the value U+4100 in UTF-16-LE"),
               (hide_problems, '(?<=\\\\x00){re.escape(one)}|', "", "the value U+4100 in UTF-16-LE"),
               (hide_problems, '|{re.escape(one)}(?=\\\\x00)', "", "the value U+4100 in UTF-16-BE"),
               (echo_problems, 'pattern.append("(?:" + "|".join([here, *forms]) + ")*")', "pattern.append(run)",
                "variable with an echo URL-encoded"),
               # #403: the old forms of a backslash back, in both patterns or in one, so that \\ of an echo is one
               # backslash or two. Then no pattern for a plain echo, a JSON escape in its GAP, or a form of a separator
               # that starts with a backslash in it. Then hide() with no stop at 300 characters.
               (time_problems, 'forms.discard("\\\\\\\\" if plain else "\\\\")', "pass",
                "a cut echo of 40 backslashes JSON-quoted in UTF-8"),
               (time_problems, 'forms.discard("\\\\\\\\" if plain else "\\\\")', 'forms.discard("\\\\") if not plain else None',
                "a cut echo of 40 backslashes JSON-quoted in UTF-8"),
               (time_problems, 'forms.discard("\\\\\\\\" if plain else "\\\\")', 'forms.discard("\\\\\\\\") if plain else None',
                "a cut echo of 40 backslashes JSON-quoted in UTF-8"),
               (hide_problems, 'plains = plains or ((False, True) if "\\\\" in chars else (False,))', "plains = plains or (False,)",
                "hide() builds 8 patterns for it, and must build 16"),
               (time_problems, 'PLAIN_GAP = GAP.split("|")[0]', "PLAIN_GAP = GAP", "a cut echo of x and 40 times \\n"),
               (time_problems, "elif plain and apart(char):", "elif False:", "a cut echo of x and 40 times \\t and a tab"),
               (hide_problems, "while len(shown) < SHOWN and at < len(text):", "while at < len(text):",
                "a value at character 1000 of a long answer"),
               # #408: the pattern of #403 back for a text that needs two, a + or a % as it is in the encoded pattern,
               # a separator as + or %-encoded in the other, each rule for + or for % only, no encoded pattern, no
               # pattern for + and % as they are, the plain pattern of a text with a backslash not split, and two
               # patterns for a text with no separator inside.
               (pair_problems, "return chars, [sign for sign in SIGNS if sign in chars and inside]", "return chars, []",
                "echo of x and 40 times a space and a + as it is in UTF-8"),
               (pair_problems, "forms.discard(char)", "pass", "echo of x and 40 times a space and a + as it is in UTF-8"),
               (pair_problems, "elif encoded is False and apart(char):", "elif False:",
                "echo of x and 40 times a space and a + as it is in UTF-8"),
               (pair_problems, 'URL_SIGNS = "+%"', 'URL_SIGNS = "+"',
                "echo of x and 40 times a space and a %20 as it is in UTF-8"),
               (pair_problems, 'URL_SIGNS = "+%"', 'URL_SIGNS = "%"',
                "echo of x and 40 times a space and a + as it is in UTF-8"),
               (pair_problems, "forms = {form for form in forms if form[0] != sign}",
                'forms = {form for form in forms if form[0] != sign or sign == "%"}',
                "echo of x and 40 times a space and a %20 as it is in UTF-8"),
               (hide_problems, "itertools.product((True, False), repeat=len(split))",
                "itertools.product((False,), repeat=len(split))",
                "a value with spaces, + and % form-encoded in UTF-8"),
               (hide_problems, "itertools.product((True, False), repeat=len(split))",
                "itertools.product((True,), repeat=len(split))",
                "a value with spaces, + and % as it is in UTF-8"),
               (pair_problems, "for plain in plains for signs in families]",
                "for plain in plains for signs in (families if not plain else [{}])]",
                "a cut echo of x, a backslash and 40 times a space and a + as it is in UTF-8"),
               (hide_problems, "set(SEPARATORS) & set(head.strip(SEPARATORS))", "set(SEPARATORS) & set(head)",
                "the value 'test-value+for%hide '"),
               (secret_problems, 'EXTENSION = re.compile(r"\\.[a-z]{1,5}$")', 'EXTENSION = re.compile(r"\\.[a-z]{1,4}$")',
                "f/lab/lite_mcp_token.jsonl without"),
               # #410 and field-1's review of PR 409 at 76bbb7e: no rule for the &, a separator entity kept when the &
               # is as it is, one choice for all the signs, the as-it-is rule of a + that also takes out each %-form,
               # and an empty pattern for a separator with no form left. Then the forms of widened(): one of separators
               # only kept, one with a backslash kept in a JSON echo, one with a sign kept where the sign is never as
               # it is, the signs of the forms not counted, and the lone form read both ways when NULs are on both sides.
               (family_problems, 'SIGNS = URL_SIGNS + "&"', "SIGNS = URL_SIGNS",
                "a cut echo of x, 40 times a space and the text &#32; and a q, as it is, in UTF-8"),
               (family_problems, "numbers = [number for number in numbers if number[0] != sign]", "pass",
                "a cut echo of x, 40 times a space and the text &#32; and a q, as it is, in UTF-8"),
               (hide_problems, "families = [dict(zip(split, choice)) for choice in itertools.product((True, False), repeat=len(split))]",
                "families = [dict.fromkeys(split, choice) for choice in (True, False)] if split else [{}]",
                "a value with spaces, &, &#32;, a backslash, a + and a % URL-encoded with + safe in UTF-8"),
               (hide_problems, "forms = {form for form in forms if form[0] != sign}",
                "forms = {form for form in forms if form[0] not in (URL_SIGNS if sign in URL_SIGNS else sign)}",
                "field-1's value R+K f+i URL-encoded with + safe"),
               (family_problems, 'alternatives or ["(?!)"]', "alternatives",
                "a cut echo of x, a backslash, a +, a %, 40 times a space and the text &#32; and a q, as it is, in UTF-8"),
               (family_problems, "skip and set(wide) <= set(SEPARATORS) or ", "",
                "a cut echo of x, 40 times U+2000 and a q, as it is, in UTF-16-LE"),
               (family_problems, 'not plain and "\\\\" in wide or ', "",
                "a cut echo of x, 40 times U+6E5C and a q, as it is, in UTF-32-LE"),
               # The limit of the README for U+5C00: with its form kept in a JSON echo, the pinned echo is hidden.
               (hide_problems, 'not plain and "\\\\" in wide or ', "",
                "a value with U+5C00 and a line break JSON-quoted, not ASCII in UTF-16-LE"),
               (family_problems, " or any(signs.get(sign) for sign in wide)", "",
                "a cut echo of x, 40 times a space and U+2B00 and a q, as it is, in UTF-32-LE"),
               (family_problems, 'chars = set(head + "".join(form for char in head for form in widened(char)))',
                "chars = set(head)", "a cut echo of x, 40 times a space and U+2B00 and a q, as it is, in UTF-32-LE"),
               (family_problems, "(?!{re.escape(one)}\\\\x00)", "",
                "a cut echo of x, 40 times U+4100 and a q, as it is, in UTF-32-LE"),
               # A character whose forms in UTF-16 are separators only, not read as a separator, a text of them only
               # read with a run, and a text with an & and such a character but no SEPARATOR read in one pattern.
               (family_problems, "    return char in SEPARATORS or bool(forms) and all(set(form) <= set(SEPARATORS) for form in forms)",
                "    return char in SEPARATORS", "a cut echo of x, 40 times U+2000 and a q, as it is, in UTF-16-LE"),
               (hide_problems, "    if all(map(apart, inner)):", "    if False:", "the value U+2020 U+2020 in UTF-16-LE"),
               (hide_problems, '(?:" + "|".join([gap, *forms]) + ")*" + last if', '" + last if',
                "the value U+2020 U+2020 with a line break between"),
               (hide_problems, "itertools.product((True, False), repeat=len(split))",
                "itertools.product((False, True), repeat=len(split))", "a value with U+0909 and a % URL-encoded"),
               (family_problems, " or any(map(apart, head.strip(SEPARATORS)))", "",
                "a cut echo of x, 35 times U+2000 and the text &#8192; and a q, as it is, in UTF-8"),
               # field-1's reviews of PR 409 at 4e34e89, f650023 and d2c4626. In the pattern of a plain echo: no run
               # read with the JSON escapes, as at 4e34e89 (PF), that run not read so when a backslash comes just
               # after it, as at f650023, and the run between a backslash and the next character read with no JSON
               # escape (PN). The reading of hide() before #403 left out, given only to 2 or more backslashes, or only
               # to 2 to 8 as at d2c4626, or with no place of the echo kept from one place that hide() tries to the
               # next. No \\x00 for a NUL.
               (hide_problems, 'return plain and before == "\\\\"', "return False",
                "the pattern of a plain echo of a backslash and a CR, the CR as \\r"),
               (hide_problems, "before = inner[at - 1:at]",
                'before = inner[at - 1:at] if inner[at + len(chars):at + len(chars) + 1] != "\\\\" else ""',
                "the pattern of a plain echo of a backslash, a CR and a backslash, the CR as \\r"),
               (hide_problems, "(RUN if json_run(plain, one) else run)", "run",
                "the pattern of a plain echo of a backslash and an a, with a line break as \\n between them"),
               (hide_problems, "for reading in (both_steps(secret, nuls) for secret in secrets) if reading]",
                "for reading in (both_steps(secret, nuls) for secret in secrets) if reading and False]",
                "a value with 2 backslashes, every second one as \\\\, in UTF-8"),
               (hide_problems, '    if "\\\\" not in inner:', '    if inner.count("\\\\") < 2:',
                "a value with one backslash, as it is, and a line break as \\n, in UTF-8"),
               (hide_problems, '    if "\\\\" not in inner:', '    if not 2 <= inner.count("\\\\") <= 8:',
                "a value with 9 backslashes, every second one as \\\\, in UTF-8"),
               (time_problems, "read_both(reading, text, at, seen, runs) for reading, seen in readings",
                "read_both(reading, text, at, {}, runs) for reading, seen in readings",
                "a cut echo of 160 backslashes JSON-quoted in UTF-8"),
               # field-1's review of PR 409 at 1382e39: a run read one part at a time, for each step that reaches it.
               (long_run_problems, "stretch = runs.run(place) if run else None", "stretch = None",
                "an answer of aaaa and 1,000,000 spaces"),
               # The same, but only for the JSON escapes of a run.
               (long_run_problems, 'GAP_STRETCH = re.compile(f"(?:{PLAIN_GAP}+|{GAP})+", re.IGNORECASE)',
                'GAP_STRETCH = re.compile(PLAIN_GAP + "+")', "an answer of aaaa and 500,000 JSON escapes \\n"),
               # #570: the same, as at ce1d8eb, for a character with a form that starts with a SEPARATOR.
               (long_run_problems, "stretch = runs.run(place) if run else None",
                'stretch = runs.run(place) if run and not (starts and "x00*[" not in starts.pattern) else None',
                "an answer of four times U+0A41 and 1,000,000 spaces"),
               # The places of run_starts() for the forms of widened(): none, a place for each form, a form read up
               # to its first character that is not a SEPARATOR but not with it, and a form read whole.
               (hide_problems, "        if wide[0] in SEPARATORS:\n", "        if False:\n",
                "a value of x, U+0A41, a backslash and a q"),
               (hide_problems, "        if wide[0] in SEPARATORS:\n", "        if True:\n",
                "a value of x, U+6E41, a backslash and a q, and an answer"),
               (long_run_problems, "wide[:cut + 1]", "wide[:cut]", "an answer of four times U+4120 and 1,000,000 spaces"),
               (hide_problems, "wide[:cut + 1]", "wide", "a value of x, U+12800"),
               # The places of run_starts() for a backslash of the value as the backslash of an escape: none, none
               # after the last character (the plant of ce1d8eb:328), and letters without the forms of widened() of
               # the next character, without its other case, or with no NULs after the backslash.
               (hide_problems, '        return f"(?=\\\\\\\\\\\\x00*[{letters}])" if letters else None\n',
                "        return None\n", "a value of x, a backslash, an n, a space and a q"),
               (hide_problems, '        letters = "nrt" if after is None else', '        letters = "" if after is None else',
                "a value of x, a backslash, a y and a backslash, with"),
               (hide_problems, "for form in (after, *widened(after))", "for form in (after,)",
                "U+6E41 and a q, with the first backslash"),
               (hide_problems, "re.fullmatch(re.escape(form[0]), letter, re.IGNORECASE)",
                "re.fullmatch(re.escape(form[0]), letter)", "an N and a q"),
               (hide_problems, 'return f"(?=\\\\\\\\\\\\x00*[{letters}])"', 'return f"(?=\\\\\\\\[{letters}])"',
                "an n, a space and a q, with a \\t before the backslash, in UTF-16-LE"),
               # read_both() with no places of run_starts(), and Runs.next_place() with no character after the
               # run, the places of the run at the start of the answer for each run, no places kept, and the place
               # itself as the next one.
               (hide_problems, "runs.next_place(starts, *stretch, place) if starts else stretch[1]",
                "runs.next_place(starts, *stretch, place) if False else stretch[1]", "a value of x, U+0A41"),
               (hide_problems, "starts.finditer(self.text, start, end + 1)", "starts.finditer(self.text, start, end)",
                "a value of x, U+0A41, a backslash and a q, with U+0A41 as an LF and an A after a \\t, in UTF-8"),
               (read_both_problems, "places = self.places.get((starts, start))", "places = self.places.get((starts, 0))",
                "read_both() ends at"),
               (escape_run_problems, "places = self.places.get((starts, start))", "places = None", "50,000"),
               (read_both_problems, "at = bisect.bisect_right(places, place)", "at = bisect.bisect_left(places, place)",
                "read_both() ends at"),
               # Runs.run() with each place of a run read to the end of the run, with no place read so, with an
               # ESCAPE_REST that has no NULs or no other case, and with a place inside an escape read from the
               # start of its run.
               (hide_problems, "        if not ESCAPE_REST.match(self.text, place):\n", "        if True:\n",
                "a value of x, a backslash, an n, a space and a q"),
               (escape_run_problems, "        if not ESCAPE_REST.match(self.text, place):\n", "        if False:\n",
                "50,000"),
               (hide_problems, 'ESCAPE_REST = re.compile(r"\\x00*[nrt]", re.IGNORECASE)',
                'ESCAPE_REST = re.compile(r"[nrt]", re.IGNORECASE)', "a value of x, a backslash, an n, a space and a q"),
               (read_both_problems, 'ESCAPE_REST = re.compile(r"\\x00*[nrt]", re.IGNORECASE)',
                'ESCAPE_REST = re.compile(r"\\x00*[nrt]")', "read_both() ends at"),
               (read_both_problems, "        return found and (place, found.end())\n",
                "        return found and (self.starts[at], found.end())\n", "read_both() ends at"),
               (hide_problems, 'forms.add("\\\\x00")', "pass", "a value with a NUL in a repr echo"),
               # A redirect: urllib's own handler, or a handler of our own that follows it after all.
               (redirect_problems, "Api.opener.open(request, timeout=60)",
                "urllib.request.urlopen(request, timeout=60)", "push with a 302 to another port"),
               (redirect_problems, "newurl):\n        return None\n",
                "newurl):\n        return super().redirect_request(req, fp, code, msg, headers, newurl)\n",
                "variable with a 307 to another port"),
               # A new opener for each call, so a TLS context for each request on each Python (#420).
               (lookup_problems, "Api.opener.open(request, timeout=60)", "new_opener().open(request, timeout=60)",
                "TLS contexts"),
               # field-1's Low of PR 432 (#437): the opener is built before the try, so a failed build is a traceback.
               (opener_problems, "        try:\n            if Api.opener is None:\n                Api.opener = new_opener()\n",
                "        if Api.opener is None:\n            Api.opener = new_opener()\n        try:\n", "ends with a traceback"),
               # The line of no answer as before PR 432: an ssl.SSLError of the certificates has a reason of None.
               (opener_problems, "{no_answer(failed)}", "{' '.join(str(getattr(failed, 'reason', failed)).split())}",
                "that names the error"),
               # #485: the opener with the proxies of the environment back in.
               (proxy_problems, "urllib.request.build_opener(urllib.request.ProxyHandler({}), FollowNoRedirect,",
                "urllib.request.build_opener(FollowNoRedirect,", "the proxy got"),
               # field-2's plant of PR 507: the opener that drops only the http proxy and keeps the https one.
               (proxy_problems, "urllib.request.build_opener(urllib.request.ProxyHandler({}), FollowNoRedirect,",
                "urllib.request.build_opener(urllib.request.ProxyHandler({k: v for k, v in urllib.request.getproxies().items() "
                'if k != "http"}), FollowNoRedirect,', "the https proxy got"),
               # field-1's Lows of PR 432 (#437). The line as on main before #437, with the text of an error that has
               # no reason. Then the reason of any ssl.SSLError, no read of the error that a URLError holds, and no
               # reason at all.
               (no_answer_problems, "{no_answer(failed)}",
                "{' '.join(str(getattr(failed, 'reason', None) or failed).split())}", "push with an OSError: printed"),
               (no_answer_problems, "if reason in SSL_REASONS:", "if reason:",
                "push with an ssl.SSLError whose reason holds the token: printed"),
               (no_answer_problems,
                "if issubclass(type(failed), urllib.error.URLError) and issubclass(type(failed.reason), BaseException):",
                "if False:", "push with a URLError with an OSError: answered"),
               (no_answer_problems, 'return f"{kind(failed)} ({reason})"', "return kind(failed)",
                "push with a URLError with an ssl.SSLCertVerificationError: answered"),
               # field-1's round 1 on PR 454. Shape 1: the reason as the error holds it, which a subclass of str can
               # format as any text, and a plain() that keeps the subclass.
               (no_answer_problems, 'reason = plain(getattr(failed, "reason", None))',
                'reason = getattr(failed, "reason", None)', "push with an ssl.SSLError whose reason is a str subclass:"),
               (no_answer_problems, "return str.__str__(text) if issubclass(type(text), str) else None",
                "return text if isinstance(text, str) else None",
                "push with a URLError with an OSError whose class name is a str subclass:"),
               # Shape 2: the name of the class with no check, read through the metaclass, and in the line of call().
               (no_answer_problems, 'return name if name in KINDS else "an error"',
                "return name", "push with an OSError whose class name holds a line break:"),
               # The name read through the metaclass: the class of the test named OSError then gives the token as its
               # name, which is not in KINDS.
               (no_answer_problems, "name = plain(CLASS_NAME.__get__(type(failed)))", "name = plain(type(failed).__name__)",
                "push with an OSError of a class of the test named OSError:"),
               (no_answer_problems, "is not HTTP ({kind(failed)})", "is not HTTP ({type(failed).__name__})",
                "push with a ValueError whose class name holds a line break:"),
               # Shape 3: the check of the shape of round 1 in place of the list.
               (no_answer_problems, "if reason in SSL_REASONS:", 'if reason and re.fullmatch("[A-Z0-9_]{1,100}", reason):',
                "push with a URLError with an ssl.SSLError whose reason is a token of capitals:"),
               # A reason that raises as it is read, with no catch.
               (no_answer_problems, "    except BaseException:\n        # Only an error built by hand",
                "    except ArithmeticError:\n        # Only an error built by hand",
                "push with an ssl.SSLError whose reason raises as it is read:"),
               # A catch of Exception only: a SystemExit from the reason goes out of Api.call with its text
               # (field-1's second review of PR 454).
               (no_answer_problems, "    except BaseException:\n        # Only an error built by hand",
                "    except Exception:\n        # Only an error built by hand",
                "push with an ssl.SSLError whose reason raises a SystemExit as it is read:"),
               # #504: a catch of Exception and SystemExit only, and a catch that lets a KeyboardInterrupt out.
               (no_answer_problems, "    except BaseException:\n        # Only an error built by hand",
                "    except (Exception, SystemExit):\n        # Only an error built by hand",
                "push with an ssl.SSLError whose reason raises another BaseException as it is read:"),
               (no_answer_problems, "    except BaseException:\n        # Only an error built by hand",
                "    except KeyboardInterrupt:\n        raise\n    except BaseException:\n        # Only an error built by hand",
                "push with an ssl.SSLError whose reason raises a KeyboardInterrupt as it is read:"),
               # #504: the check of the shape of PR 454 alone, KIND, in place of the set. Then a check that takes a
               # name when a base of the class is in KINDS.
               (no_answer_problems, 'return name if name in KINDS else "an error"',
                'return name if name is not None and re.fullmatch("[A-Za-z_][A-Za-z0-9_]{0,99}", name) else "an error"',
                "push with an OSError whose class name is a token:"),
               (no_answer_problems, 'return name if name in KINDS else "an error"',
                'return name if any(CLASS_NAME.__get__(base) in KINDS for base in type(failed).__mro__) else "an error"',
                "push with a URLError with a ConnectionRefusedError whose class name is a token:"),
               # #504: the set without the errors of socket, and with each class of the modules, not only the errors.
               (kinds_problems, "http.client, socket)", "http.client)", "lacks ['_GiveupOnSendfile', 'gaierror', 'herror']"),
               (kinds_problems, "if isinstance(value, type) and issubclass(value, BaseException))", "if isinstance(value, type))",
                "which it must not"),
               # A reason of the list left out: an alert, an address that does not answer in TLS, and a CA file that
               # is not a certificate.
               (alert_problems, '"TLSV1_ALERT_PROTOCOL_VERSION", ', "", "alert 70: _ssl set the reason"),
               # WRONG_VERSION_NUMBER left out is found on every computer by the stand-in that sets it (#532). The
               # run with the _ssl of the Python finds it only where that _ssl sets the reason: see
               # test_the_run_with_the_ssl_of_this_python_finds_the_ssl_reasons_plant_where_ssl_sets_the_reason.
               (plain_text_problems, '"WRONG_VERSION_NUMBER", ', "",
                STAND_INS[1][0] + ": the stand-in set the reason WRONG_VERSION_NUMBER, which SSL_REASONS lacks"),
               # The plain-text answer let through (#532): a push that sends the request to the https address without
               # TLS, and a line that names a reason of None as a reason, which only the stand-in finds on a computer
               # where _ssl sets WRONG_VERSION_NUMBER.
               (plain_text_problems, "urllib.request.Request(self.base + path,",
                'urllib.request.Request(self.base.replace("https:", "http:", 1) + path,',
                PLAIN_TEXT + ": the server read the token in clear"),
               (plain_text_problems, "    return kind(failed)\n", '    return f"{kind(failed)} ({reason})"\n',
                STAND_INS[0][0] + ": answered 1 and printed"),
               (opener_problems, ', "NO_CERTIFICATE_OR_CRL_FOUND"', "", "a CA file that is not a certificate:"),
               # #536: the read of the body of a refusal with no catch. A cut or a stall after the head then ends the
               # run with a traceback.
               (refused_read_problems, REFUSAL_READ, REFUSAL_READ_BEFORE,
                "push with a server that cuts after the head of a refusal:"),
               (refused_read_problems, REFUSAL_READ, REFUSAL_READ_BEFORE,
                "variable --secret with a server that stalls after the head of a refusal:"),
               # #536: a catch of OSError only. A close or bad chunks after the head then give the line of call(),
               # which names WINDMILL_URL.
               (refused_read_problems, REFUSAL_CATCH, REFUSAL_CATCH_OSERROR,
                "push with a server that closes after the head of a refusal:"),
               (refused_read_problems, REFUSAL_CATCH, REFUSAL_CATCH_OSERROR,
                "plain variable with a server that sends bad chunks after the head of a refusal:"),
               # #536: no close of the refusal. send() keeps the HTTPError, so a stalled connection stays open until
               # the collector of cycles runs.
               (refused_read_problems, REFUSAL_CLOSE, "",
                "push with a server that stalls after the head of a refusal: the connection stayed open"),
               # #536: the read with its catch inside the except block of the HTTPError. A Ctrl-C or another error
               # in the read that is not a failed read then has the HTTPError as its context, and its traceback
               # prints the reason phrase.
               (interrupted_read_problems, REFUSAL_KEPT, REFUSAL_KEPT + REFUSAL_READ,
                "push with a Ctrl-C during a stall after the head of a refusal: printed the reason phrase"),
               (interrupted_read_problems, REFUSAL_KEPT, REFUSAL_KEPT + REFUSAL_READ,
                "variable --secret with a Ctrl-C during a stall after the head of a refusal: printed the reason phrase"),
               (read_error_problems, REFUSAL_KEPT, REFUSAL_KEPT + REFUSAL_READ,
                "plain variable with a MemoryError from the read of the body of a refusal: printed the reason phrase"),
               (read_error_problems, REFUSAL_KEPT, REFUSAL_KEPT + REFUSAL_READ,
                "variable --secret with a RuntimeError from the read of the body of a refusal: printed the reason phrase"),
               # A context with the checks of the certificate and of the host name turned off: field-1's plant 2, the host
               # name only, and check_hostname False given to the HTTPSHandler.
               (context_problems, 'context.set_alpn_protocols(["http/1.1"])',
                'context.check_hostname = False\n    context.verify_mode = ssl.CERT_NONE\n    context.set_alpn_protocols(["http/1.1"])',
                "CERT_REQUIRED"),
               (context_problems, 'context.set_alpn_protocols(["http/1.1"])',
                'context.check_hostname = False\n    context.set_alpn_protocols(["http/1.1"])', "check_hostname"),
               (context_problems, "urllib.request.HTTPSHandler(context=context))",
                "urllib.request.HTTPSHandler(context=context, check_hostname=False))", "check_hostname"),
               # field-1's plant of PR 306: the scheme check takes any scheme that starts with http.
               (answer_problems, 'if urllib.parse.urlsplit(self.base).scheme not in ("http", "https"):',
                'if not urllib.parse.urlsplit(self.base).scheme.startswith("http"):',
                "with an address with no scheme whose user begins with http"),
               # #684: each form of the four shapes, and the texts that hide() reads besides the hidden text.
               (forms_684_problems, "    if char == \"'\" and not plain:\n", "    if False:\n",
                "a key with an apostrophe and a quote, in a repr echo"),
               (forms_684_problems, "    if ord(char) < 0x100 and not char.isprintable() and char not in SEPARATORS:\n",
                "    if False:\n", "a key with U+007F, in a repr echo"),
               (forms_684_problems, "    if ord(char) > 0xFFFF:\n", "    if False:\n", "a key with U+E0001, in a repr echo"),
               (forms_684_problems, "            texts[once] = (False,)\n", "            pass\n",
                "a key with a backslash, JSON-quoted twice"),
               (forms_684_problems, "            texts[once] = (False,)\n", "            pass\n",
                "a key with a quote, in a repr echo of its JSON"),
               (forms_684_problems, "            texts.setdefault(json.dumps(once, ensure_ascii=False)[1:-1], (False,))\n",
                "            pass\n", "a key with a quote, JSON-quoted three times"),
               (forms_684_problems, '        texts.setdefault("\\x00".join(secret), (False,))\n', "        pass\n",
                "a token in UTF-16-LE read as UTF-8, in JSON"),
               (forms_684_problems, "    if TWO_BACKSLASHES.search(text):\n", "    if False:\n",
                "a key with a quote, JSON-quoted twice"),
               # #620: the split finder of hide(), its gate, its place after the forms of echoes(), the rule that keeps
               # it off a text that holds written format characters, \\/ of #698 and the mirror of mc_common.py.
               (push_split_problems, "    fits = [secret for secret in secrets if split_fits(secret)]\n", "    fits = []\n",
                "split-shapes-hidden"),
               (push_split_problems,
                '    if not fits or "\\\\" not in text and "%" not in text and not re.search(format_run_units()[1][0], text):\n',
                '    if not fits or "\\\\" not in text and "%" not in text:\n', "split-shapes-hidden"),
               (push_split_problems, "            if end <= at and split is not None:\n", "            if False:\n",
                "split-shapes-hidden"),
               (push_split_problems, "            if end <= at and split is not None:\n",
                "            if split is not None:\n", "split-backslash-at-end"),
               (push_split_problems, '    ways = [plain_way(c, first)] + ([JSON_SLASH] if c == "/" else [])\n',
                "    ways = [plain_way(c, first)]\n", "split-shapes-hidden"),
               (push_split_problems, 'INSIDE_A_UNIT = frozenset("0123456789abcdefABCDEFuU%\\\\")',
                'INSIDE_A_UNIT = frozenset("0123456789abdefABCDEFuU%\\\\")', "split-same-as-mc-common"),
               (push_split_problems,
                '            and re.search(format_run_unit().replace("(?-i:", "(?:"), secret[:SHOWN], re.IGNORECASE) is None)\n',
                "            )\n", "split-cap"),
               # The cap of the split finder in hide(): taken out, one character short, and raised past 64.
               (push_split_problems, "    if len(secret) > SPLIT_MAX:\n", "    if False:\n", "split-cap"),
               (push_split_problems, "    if len(secret) > SPLIT_MAX:\n", "    if len(secret) >= SPLIT_MAX:\n",
                "split-cap"),
               (push_split_problems, "SPLIT_MAX = 64\n", "SPLIT_MAX = 160\n", "split-cap"),
               # split_fits with the u of an escape read in one letter case: a text that holds \\U200B fits.
               (push_split_problems, 'format_run_unit().replace("(?-i:", "(?:"), secret[:SHOWN]',
                "format_run_unit(), secret[:SHOWN]", "split-cap"),
               # #148 part 9: the push takes only the first file of workflows/, so the on-call flow is never sent.
               (two_workflow_files_problems, 'else sorted(WORKFLOWS.glob("*.json"))', 'else sorted(WORKFLOWS.glob("*.json"))[:1]'),
               # The push takes a file that the checker refuses.
               (refused_workflow_file_problems, 'if verdict.get("continue") is not True:', "if False:"),
               # The push looks up the folder before it has built each flow, so a refusal comes after a call.
               (refused_workflow_file_problems, "    built = list(flows(workflow_file))\n    ensure_folder(api)\n",
                "    ensure_folder(api)\n    built = list(flows(workflow_file))\n"),
               # A flow name goes into the request path as it is: no check of the name, or a check that refuses only a space.
               (refused_flow_name_problems, 'if re.fullmatch(r"[A-Za-z0-9_]+", name) is None:', "if False:"),
               (refused_flow_name_problems, 'r"[A-Za-z0-9_]+"', 'r"[^ ]+"'),
               # Two files that give one flow path: the second would update the first.
               (one_flow_path_problems, "if name in seen:", "if False:")]


def check_push_plants(test, plants):
    """Each plant of PUSH_PLANTS (or one part of it) must make its check fail. The list runs in parts, one test file each (#720)."""
    for check, old, new, *case in plants:
        with test.subTest(plant=new):
            if check is interrupted_read_problems and sys.platform == "win32":
                test.skipTest(NO_CTRL_C)
            planted = planted_push(old, new)
            # A timed check runs only the echoes of the named case, and ends at the first hide() past its bound.
            planted.planted_case = case[0] if case else None
            problems = check(planted)
            test.assertNotEqual(problems, [])
            if case:
                # A timed check gives problems of the named case only, so the name alone would also pass a planted
                # copy that ends its child with an error. Such a problem says "the process answered" (field-1's Low
                # on PR 409 at 80652af), and it does not count.
                named = [problem for problem in problems if case[0] in problem]
                test.assertTrue(any(": the process answered " not in problem for problem in named), problems)


ANSWERED = "list_servers answered "


def stand_in(message):
    return [{"server": "(server list)", "gate": {"status": "error", "continue": False, "messages": [message]}}]


IS_ERROR_READING = "if is_error_fails is True:"
