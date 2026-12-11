"""The generated n8n export against the morning-check parity rows (#148 part 7b).

    python engines/n8n/tests/test_generated_parity.py

engines/n8n/workflows/morning-check.generated.json (generate.py on workflows/morning-check.json) is run offline by n8n_offline.py,
with the real steps behind the recording proxy and the recorded night `lab-night-1` of engines/lite-replay, for every case of
workflows/tests/morning-check.parity.json: the night, a wait of two rounds, a wait that ran out, one planted stop for each id, and
the two waits of #243 where a signed answer is refused for its size between a refused answer and the end of the wait.
The cases, the setup of a case (the runner, the proxy, the replay of Lite, the planted stop, the signed and the refused answer, the
wait that runs out), normalize and the comparison are those of engines/langgraph/tests/test_workflow_parity.py, imported, not
copied. The run of one case is that file's run_case with its processes (the run and each resume) played by this export in place of
the interpreter's: the shim below answers each one. PausableRun of n8n_offline holds the run at "Wait for approval" and resumes it with
the item that n8n would give: the header and the body of the approver's answer, or the items that went in when the wait ran out or
the wake came. Each resume calls the runner that its process names, so the check of resume-runner-413 meets the small
max_body_bytes. GW28: decide gets the check of resume-refused in both waits of #243 (resume_check_problems).

The comparison is GW19: the rows of each server in call order, the run-level calls (ledger calls, server list, findings build, report) in
the fixture's order, the order across servers free; the files that the real steps wrote and the ledger calls as the LangGraph point
compares them. A row that differs by one of the differences of N8N_DIFFERENCES is compared without the listed keys, and each listed
difference must be used by a row of some case. Three more are named in the code: GW27 (a wait that refuses a late call: in the case
of a wait that ran out, the check row of the late answer and decide's resume_check, nothing else), the wake of the two waits of
#243 (WAKE_UNCHECKED: LangGraph checks the wake call and n8n's Wait ends with no call, so the fixture's check row of the wake alone
is set aside) and the whole-valued float of fixes.md (JS writes 1.0 as 1). A row that is whole in the fixture and a digest in the export (its body is bigger in the file's form)
is read on the whole body of both.
"""
import concurrent.futures
import copy
import datetime
import hashlib
import json
import re
import subprocess
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "engines" / "n8n"))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "engines" / "langgraph" / "tests"))
import generate  # noqa: E402
import n8n_offline  # noqa: E402
import test_workflow_parity as twp  # noqa: E402

t = twp.t
DOC = json.loads(twp.WORKFLOW_FILE.read_bytes().decode("utf-8"))
FIXTURE = json.loads(twp.FIXTURE.read_text(encoding="utf-8"))
MARKER = "n8n-offline"
START = "Run by webhook"

# The row bodies of the export that differ from the fixture because of an n8n detail, by name: (step, ledger call or None, the body
# keys left out of both sides, the reason). The fixture is the interpreter's own run of the same file, so the export differs from
# it only by what n8n is.
_FLOAT_RECORDS = ("JS writes a whole number that python wrote as 3.0 as 3, and the body is over twp.LIMIT, so it is kept as its "
                  "digest, whose sha256 differs by that form alone: the sha256 and the size are read by float_field_problems, on the "
                  "export's whole body with the fields of FLOAT_FIELDS read back as floats (the scalars of the digest are compared as they are)")
N8N_DIFFERENCES = {
    "variants-input-floats": ("morning-check-variants-input", None, (), _FLOAT_RECORDS),
    "approvals-floats": ("morning-check-build-approvals", None, (), _FLOAT_RECORDS),
    "history-floats": ("morning-check-finding-history", None, (), _FLOAT_RECORDS),
    "write-floats": ("morning-check-write-report-with-ledger", None, (), _FLOAT_RECORDS),
    "fixes-records": ("morning-check-write-report", None, (), _FLOAT_RECORDS),
    "check-input-numbers": ("morning-check-check-input", None, (),
                            "JS writes a whole number that python wrote as 3.0 as 3, so the body of the export is 2 bytes shorter than "
                            "the fixture's and its digest differs: its answer is compared as it is, and its body by check_input_problems "
                            "(the digest has no scalars to compare, so the export's whole body is read)"),
    "window-trigger": ("morning-check-run-window", None, ("trigger", "engine"),
                       "the run is by webhook, so trigger is webhook where the fixture's run gives none, and the body names the "
                       "engine (n8n here, langgraph in the fixture)"),
}


# The fields that python wrote as a float and JS writes as an int when the value is whole (cost_usd of 0.0, duration_vs_original of
# 1.0), by the name of the difference above. Nothing else of the body of these steps is let through: float_field_problems reads each
# of the five bodies of the night as a whole, and its sha256 must be the fixture's with these fields back as floats (#276, M1).
FLOAT_FIELDS = {
    "variants-input-floats": ("cost_usd",),
    "approvals-floats": ("cost_usd",),
    "history-floats": ("cost_usd",),
    "write-floats": ("cost_usd",),
    "fixes-records": ("duration_vs_original",),
}


# Cases that still differ, with what is open (the handoff of part 7b): they are run and their differences are kept by
# test_the_open_cases_still_differ, which fails the day one of them matches, so that it leaves this table.
OPEN = {}


# ---------------------------------------------------------------- the export, run one process at a time

# n8n_offline.PausableRun (moved there for #243, so that test_generate.py and the other generated parity tests run the wait too): it stops at
# "Wait for approval" and resumes the run with the item that n8n would give.
PausableRun = n8n_offline.PausableRun


def runner_step(port, key):
    def step(name, body):
        req = urllib.request.Request(f"http://127.0.0.1:{port}/steps/{name}", json.dumps(body).encode("utf-8"), method="POST",
                                     headers={"Content-Type": "application/json", "X-Step-Runner-Key": key})
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                data = resp.read()
        except urllib.error.HTTPError as e:
            data = e.read()  # Never Error: the body of a 504 is the answer
        try:
            answer = json.loads(data)
        except ValueError:
            return None
        return answer if isinstance(answer, dict) else None
    return step


def lite_tool(url):
    def lite(tool, arguments):
        arguments = json.loads(arguments) if isinstance(arguments, str) else arguments
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        req = urllib.request.Request(url, json.dumps(request).encode("utf-8"), method="POST",
                                     headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                                              "Authorization": "Bearer " + t.NIGHT_TOKEN})
        with urllib.request.urlopen(req, timeout=300) as resp:
            answer = json.loads(resp.read())
        texts = [b.get("text") for b in (answer.get("result") or {}).get("content") or [] if isinstance(b, dict)]
        return texts[0] if texts else json.dumps({"status": "error", "message": str(answer.get("error"))})
    return lite


def wall_clock():
    """`$now` of the run, as the interpreter reads its own: the clock of the box (the night ends in the past of it)."""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


RUNS = {}  # thread -> PausableRun
EXPORT = generate.generate(DOC)


class Done:
    def __init__(self, code=0):
        self.returncode, self.stdout, self.stderr = code, "{}", ""


# resume-too-large (#243): the night's signed answer with a body over the engine's own limit, so that no check call is made. The body
# of the approval file is over the limit of the LangGraph listener, and the export's limit is the runner's default, so the export is
# given a body of one byte more than that limit in this case (the bytes of the whole check body are over it then).
TOO_LARGE_CASE = "wait-refused-too-large"


def thread_of(case):
    """The thread of a case, as run_case names it."""
    return re.sub("[^a-z0-9]", "", case.lower())[:40]


def play(args, ran_out):
    """One process of run_case, played by the export: args are (command, thread, folder, runner port, lite url, *extra). The
    answer of a resume is the approval file's `authorization` header and its `body` (null when the file has none)."""
    command, thread, folder, port, lite_url, *extra = args
    key = (Path(folder) / "key").read_text().strip()
    if command == "run":
        request = json.loads(Path(extra[extra.index("--request") + 1]).read_text(encoding="utf-8"))
        run = RUNS[thread] = PausableRun(EXPORT, runner_step(port, key), lite_tool(lite_url), thread, clock=wall_clock,
                                       resume_url=f"http://127.0.0.1:5678/langgraph/morning-check/resume/{thread}")
        run.start(START, [{"body": request}])
        return Done()
    run = RUNS.get(thread)
    if run is None:
        return Done(1)
    # each process names its runner: resume-runner-413 calls the runner whose max_body_bytes is under its check body
    run.step = runner_step(port, key)
    approval = json.loads(Path(extra[extra.index("--approval") + 1]).read_text(encoding="utf-8"))
    body = approval.get("body")
    if thread == thread_of(TOO_LARGE_CASE) and body is not None:
        body = "x" * (generate.MAX_BODY_BYTES + 1)
    item = {"headers": {"authorization": approval["authorization"]}, "body": body}
    return Done(0 if run.resume(ran_out, item) else 1)


class Shim:
    """The `subprocess` that run_case sees: the processes of the graph go to play(), everything else to the real module. The wait
    that ran out and the wake at the end of a wait (resume-wake) are the end of n8n's Wait with no call."""

    def __getattr__(self, name):
        return getattr(subprocess, name)

    @staticmethod
    def run(argv, *args, **kwargs):
        if len(argv) > 1 and argv[1] == MARKER:
            return play(argv[2:], False)
        if len(argv) > 1 and (argv[1].endswith("ran_out.py") or argv[1].endswith("wake.py")):
            return play(argv[3:], True)
        return subprocess.run(argv, *args, **kwargs)


def graph_args(d, proxy_port, lite_url, command, thread, *extra):
    return [sys.executable, MARKER, command, thread, str(d), str(proxy_port), lite_url, *extra]


# The export's own run key is `n8n-<execution id>-<stamp>` (run_window.py builds it from the engine, the execution id and the stamp), so
# only that form is rewritten to the fixture's word: the fixture is stored already rewritten, and a key of another engine in the export
# (the engine sent as langgraph) must stay as it is and differ.
NORMAL_KEY = re.compile(r"\bn8n-[A-Za-z0-9]{1,40}-\d{8}T\d{6}Z")
LOCK = threading.Lock()
CASES = {}


def run_cases():
    """Every case of twp.plan(), run through the export once for the process (a dict of case name -> case)."""
    with LOCK:
        if CASES:
            return CASES
        saved = (twp.subprocess, twp.graph_args, twp.LEDGER_KEY)
        twp.subprocess, twp.graph_args, twp.LEDGER_KEY = Shim(), graph_args, NORMAL_KEY
        try:
            with concurrent.futures.ThreadPoolExecutor(twp.WORKERS) as pool:
                for case in pool.map(lambda c: twp.run_case(*c), twp.plan()):
                    CASES[case["case"]] = case
        finally:
            twp.subprocess, twp.graph_args, twp.LEDGER_KEY = saved
            for run in RUNS.values():
                run.close()
        return CASES


# ---------------------------------------------------------------- the comparison

def fixture_case(name):
    return next(c for c in FIXTURE["cases"] if c["case"] == name)


def whole_numbers(value):
    """JS writes 3.0 as 3 (JSON.stringify has one form for a number): a float with a whole value as the int, in a body or an answer."""
    if isinstance(value, dict):
        return {k: whole_numbers(v) for k, v in value.items()}
    if isinstance(value, list):
        return [whole_numbers(v) for v in value]
    return int(value) if isinstance(value, float) and value.is_integer() else value


def number_form(rows):
    """The rows with the numbers of every body and answer that is not a digest in the form of JS (a digest's own sha cannot be read)."""
    def plain(value):
        return value if isinstance(value, dict) and "sha256" in value else whole_numbers(value)
    return [{**r, "body": plain(r.get("body")), "answer": plain(r.get("answer")), **({"whole": whole_numbers(r["whole"])} if "whole" in r else {})}
            for r in rows]


def row_key(row, seen):
    """A row's place among the rows of its server and step (the n-th row of that step), the same on the fixture's side and the export's."""
    step = twp.LEDGER_NAME if row["step"] in twp.LEDGER_STEPS else row["step"]
    key = (twp.server_of(row), step)
    seen[key] = seen.get(key, 0) + 1
    return key + (seen[key],)


def is_digest(body):
    return isinstance(body, dict) and "sha256" in body


def aligned(want_rows, got):
    """The export's rows, each with its whole body (`whole`, which a listed difference reads) where the fixture's row is not a digest.
    A body over twp.LIMIT bytes is kept as its digest, and the export's file-form bodies are larger than the fixture's, so a row can
    be whole in the fixture and a digest in the export: its listed difference is then read on the whole body of both, not on the
    scalars of one side against all the keys of the other (the to_gate row of stop-log, the write row of the night)."""
    seen = {}
    fixture = {row_key(r, seen): r for r in want_rows}
    seen, rows = {}, []
    for row in twp.with_whole(got["rows"], got):
        want = fixture.get(row_key(row, seen))
        if want is not None and is_digest(want.get("body")):
            row = {k: v for k, v in row.items() if k != "whole"}
        rows.append(row)
    return rows


# GW27: an engine whose wait refuses a call to its resume link after its limit never runs the check of a late answer. n8n's Wait step
# is one (engines/langgraph/tests/test_wait.py names this n8n form), so in the cases that wait for a late answer the export has no
# approval-check-resume row for it and decide gets resume_check null. LangGraph (and Windmill, if its deadline loop runs the check)
# runs the check and has no such difference.
WAIT_REFUSES_LATE_CALL = ("wait-ran-out",)
CHECK_STEP, DECIDE_STEP = twp.STEP_OF["check"], twp.STEP_OF["decide"]


def without_late_check(want_rows, got, got_rows):
    """The rows of a case of WAIT_REFUSES_LATE_CALL with exactly what GW27 names set aside: the fixture's check row of the late answer
    is dropped, and the export's decide body is replaced by the fixture's when it is the fixture's own body with resume_check null
    (the export's whole body with the check's answer put in resume_check has the fixture's digest). Anything else is left as it is,
    so that it shows as a difference: a second check row, a resume_check that is not null, a decide field that differs, a row missing."""
    checks = [n for n, r in enumerate(want_rows) if r["step"] == CHECK_STEP]
    decides = [n for n, r in enumerate(got_rows) if r["step"] == DECIDE_STEP]
    fixture_decide = [r for r in want_rows if r["step"] == DECIDE_STEP]
    if len(checks) != 1 or len(decides) != 1 or len(fixture_decide) != 1 or any(r["step"] == CHECK_STEP for r in got_rows):
        return want_rows, got_rows
    whole = got["_whole"][decides[0]]["body"]
    if not isinstance(whole, dict) or whole.get("resume_check", "absent") is not None or canon_shrunk(whole) != twp.canon(got_rows[decides[0]]["body"]):
        return want_rows, got_rows
    check = want_rows[checks[0]]
    if twp.canon(twp.shrink({**whole, "resume_check": check.get("answer")})) != twp.canon(fixture_decide[0]["body"]):
        return want_rows, got_rows
    rows = list(got_rows)
    rows[decides[0]] = {k: v for k, v in rows[decides[0]].items() if k != "whole"} | {"body": fixture_decide[0]["body"]}
    return [r for n, r in enumerate(want_rows) if n != checks[0]], rows


def canon_shrunk(body):
    return twp.canon(twp.shrink(body))


# The two waits of #243, where a signed answer is refused for its size between a refused answer and the end of the wait. Their end is
# resume-wake: the LangGraph listener wakes the graph at wait_until with an answer that has neither a header nor a body, and the graph
# runs the check on it, which refuses it. n8n's Wait ends at wait_until with no call, so the export makes no check of the wake. In these
# cases the fixture's check row of the wake is set aside, and nothing else: decide's body is compared as it is.
SIZE_REFUSED_CASES = ("wait-refused-too-large", "wait-refused-runner-413")
WAKE_UNCHECKED = SIZE_REFUSED_CASES


def is_wake_check(row):
    body = row.get("body")
    return row["step"] == CHECK_STEP and isinstance(body, dict) and body.get("authorization", "absent") is None and body.get("body", "absent") is None


def without_wake_check(want_rows, got_rows):
    """The fixture's rows of a case of WAKE_UNCHECKED without the check row of the wake: one check row with no header and no body,
    right before decide, when the export has no such row. Anything else is left as it is, so that it shows as a difference."""
    wakes = [n for n, r in enumerate(want_rows) if is_wake_check(r)]
    if (len(wakes) != 1 or wakes[0] + 1 >= len(want_rows) or want_rows[wakes[0] + 1]["step"] != DECIDE_STEP
            or any(is_wake_check(r) for r in got_rows)):
        return want_rows
    return [r for n, r in enumerate(want_rows) if n != wakes[0]]


# fixes.md: JS writes a whole-valued float as an int (the body that the real write step gets from the export has 1 where the
# fixture's has 1.0), so the text of the step differs by that number alone. A token that is digits, ".0", not preceded by a digit or a dot and not
# followed by a digit or by a dot and a digit (a version such as 3.0.1) is read as the int, on both sides, and a dot that ends a sentence may
# follow; any other change of a number (1.5, 2) still differs.
WHOLE_FLOAT = re.compile(r"(?<![\d.])(\d+)\.0(?!\d|\.\d)")


def file_form(name, value):
    if name.endswith(".fixes.md") and isinstance(value, list):
        return [WHOLE_FLOAT.sub(r"\1", line) if isinstance(line, str) else line for line in value]
    return value


def whole_leaf_paths(value, path=()):
    """The paths of the whole-number leaves (ints, not flags) of a body."""
    if isinstance(value, dict):
        return [p for k, v in value.items() for p in whole_leaf_paths(v, path + (k,))]
    if isinstance(value, list):
        return [p for n, v in enumerate(value) for p in whole_leaf_paths(v, path + (n,))]
    return [path] if isinstance(value, int) and not isinstance(value, bool) else []


def float_at(value, path):
    """A copy of `value` with the leaf at `path` read back as a float (3 as 3.0)."""
    value = copy.deepcopy(value)
    node = value
    for step in path[:-1]:
        node = node[step]
    node[path[-1]] = float(node[path[-1]])
    return value


def check_input_problems(want_rows, got):
    """The body of the check-input row, which is a digest in the fixture with no scalars to compare (its listed difference leaves the
    scalars out). The export's whole body is read instead: it must give the fixture's sha256 when one of its whole-number leaves is
    read back as a float (python wrote 3.0 where JS wrote 3), so a nested value that changed, a key added or one dropped is a difference.
    A body that already equals the fixture's (an export that sends 3.0 where it sends 3 today) is no difference either (#123 polish, PR 237 L4)."""
    step = N8N_DIFFERENCES["check-input-numbers"][0]
    seen, fixture = {}, {}
    for r in want_rows:
        fixture[row_key(r, seen)] = r
    seen, problems = {}, []
    for row in twp.with_whole(got["rows"], got):
        key = row_key(row, seen)
        want, whole = fixture.get(key), row.get("whole")
        if row["step"] != step or want is None or not is_digest(want.get("body")) or whole is None:
            continue
        sha = want["body"]["sha256"]
        if not any(hashlib.sha256(twp.canon(whole if p is None else float_at(whole, p)).encode("ascii")).hexdigest() == sha
                   for p in [None, *whole_leaf_paths(whole)]):
            problems.append(f"{key[0]}: {step} body (row {key[2]}) is not the fixture's body with one whole number read as a float")
    return problems


def floats_back(value, names):
    """A copy of `value` with each whole number under a key of `names` (at any depth) read back as a float (0 as 0.0)."""
    if isinstance(value, dict):
        return {k: (float(v) if k in names and isinstance(v, int) and not isinstance(v, bool) else floats_back(v, names)) for k, v in value.items()}
    if isinstance(value, list):
        return [floats_back(v, names) for v in value]
    return value


def float_field_problems(want_rows, got, fields=None):
    """The bodies of the steps of FLOAT_FIELDS that are a digest in the fixture. The digest's own scalars are compared with the rows, and
    the sha256 here: the export's whole body with the float fields read back as floats must have the fixture's sha256, so a value that
    changed, a key added or dropped, or a row digest that is not the digest of its whole body is a problem. A row with no whole body
    to read is a problem too."""
    fields = FLOAT_FIELDS if fields is None else fields
    names = {N8N_DIFFERENCES[n][0]: set(f) for n, f in fields.items()}
    seen, fixture = {}, {}
    for r in want_rows:
        fixture[row_key(r, seen)] = r
    seen, problems = {}, []
    for row in twp.with_whole(got["rows"], got):
        key = row_key(row, seen)
        want = fixture.get(key)
        if row["step"] not in names or want is None or not is_digest(want.get("body")):
            continue
        whole = row.get("whole")
        if whole is None:
            problems.append(f"{key[0]}: {row['step']} body (row {key[2]}) has no whole body to read against the fixture's sha256")
        elif is_digest(row.get("body")) and row["body"] != twp.shrink(whole):
            problems.append(f"{key[0]}: {row['step']} body (row {key[2]}) is not the digest of its whole body")
        elif hashlib.sha256(twp.canon(floats_back(whole, names[row["step"]])).encode("ascii")).hexdigest() != want["body"]["sha256"]:
            problems.append(f"{key[0]}: {row['step']} body (row {key[2]}) is not the fixture's body with {sorted(names[row['step']])} read as floats")
    return problems


def case_problems(want, got, differences=None, wait_refuses=None, wake_unchecked=None):
    """What differs between a fixture case and a run of the export (GW19 for the rows, the night's own compare for files and ledger).
    `wait_refuses` is the tuple of case names that GW27's difference applies to (WAIT_REFUSES_LATE_CALL by default), and
    `wake_unchecked` the tuple of those whose wake has no check in the export (WAKE_UNCHECKED by default)."""
    differences = N8N_DIFFERENCES if differences is None else differences
    wait_refuses = WAIT_REFUSES_LATE_CALL if wait_refuses is None else wait_refuses
    wake_unchecked = WAKE_UNCHECKED if wake_unchecked is None else wake_unchecked
    want_rows, got_rows = want["rows"], aligned(want["rows"], got)
    if want["case"] in wait_refuses:
        want_rows, got_rows = without_late_check(want_rows, got, got_rows)
    if want["case"] in wake_unchecked:
        want_rows = without_wake_check(want_rows, got_rows)
    problems = twp.order_problems(number_form(want_rows), number_form(got_rows), differences)
    problems += check_input_problems(want["rows"], got)
    problems += float_field_problems(want["rows"], got)
    problems += twp.run_status_problems(want["rows"], twp.with_whole(got["rows"], got))
    problems += twp.report_problems(got["_whole"])
    # the ledger calls and their answers; the run_status of a finish_run is compared above, by what the ledger step picks from the body
    calls = lambda case: [(c["call"], c["status"]) for c in case["ledger"]]  # noqa: E731
    if calls(want) != calls(got):
        problems.append(f"ledger: fixture {calls(want)}, export {calls(got)}")
    for name in sorted(set(want["files"]) | set(got["files"])):
        if file_form(name, want["files"].get(name)) != file_form(name, got["files"].get(name)):
            problems.append(f"file {name}: fixture {twp.canon(want['files'].get(name))[:200]}, export {twp.canon(got['files'].get(name))[:200]}")
    return problems


def resume_check_problems(want, got):
    """GW28 and GW29 (#243): in a wait of SIZE_REFUSED_CASES, decide's resume_check is the answer of the check of resume-refused, the
    first check of the case. The decide body is a digest in the fixture, so it is rebuilt from the export's whole body with the
    fixture's first check put in resume_check."""
    name = want["case"]
    checks = [r for r in got["_whole"] if r["step"] == CHECK_STEP]
    decides = [r for r in got["_whole"] if r["step"] == DECIDE_STEP]
    fixture_checks = [r for r in want["rows"] if r["step"] == CHECK_STEP]
    fixture_decides = [r for r in want["rows"] if r["step"] == DECIDE_STEP]
    if not checks or not fixture_checks or len(decides) != 1 or len(fixture_decides) != 1 or not isinstance(decides[0]["body"], dict):
        return [f"{name}: {len(checks)} check rows and {len(decides)} decide rows in the export"]
    problems = []
    if decides[0]["body"].get("resume_check", "absent") != checks[0]["answer"]:
        problems.append(f"{name}: decide's resume_check in the export is not the answer of the check of resume-refused")
    rebuilt = {**decides[0]["body"], "resume_check": fixture_checks[0]["answer"]}
    if twp.canon(twp.shrink(rebuilt)) != twp.canon(fixture_decides[0]["body"]):
        problems.append(f"{name}: the fixture's decide body is not the export's with the fixture's check of resume-refused in resume_check")
    return problems


class GeneratedParity(unittest.TestCase):
    def test_decide_gets_the_check_of_resume_refused_after_an_answer_refused_for_its_size(self):
        cases = run_cases()
        for name in SIZE_REFUSED_CASES:
            with self.subTest(case=name):
                self.assertEqual(resume_check_problems(fixture_case(name), cases[name]), [])

    def test_every_case_of_the_rows_runs_through_the_export_and_matches(self):
        cases = run_cases()
        self.assertEqual(sorted(cases), sorted(c["case"] for c in FIXTURE["cases"]))
        for name, got in sorted(cases.items()):
            if name in OPEN:
                continue
            with self.subTest(case=name):
                problems = case_problems(fixture_case(name), got)
                self.assertEqual([p[:300] for p in problems], [])

    def test_the_export_that_is_run_reads_the_resume_link_that_n8n_gives(self):
        # the run above hands the export the fixture's own link, so a link built by hand from the execution id gives the same rows
        # there: the export is read for it here, by the rule of test_generate.py (which has its plant)
        import test_generate  # noqa: E402
        self.assertEqual(test_generate.resume_link_problems(EXPORT, DOC), [])

    def test_the_open_cases_still_differ(self):
        cases = run_cases()
        self.assertEqual([n for n in OPEN if not case_problems(fixture_case(n), cases[n])], [])

    def test_the_fixture_against_itself_finds_nothing(self):
        for case in FIXTURE["cases"]:
            self.assertEqual(twp.order_problems(case["rows"], case["rows"], N8N_DIFFERENCES), [], case["case"])

    def test_each_listed_difference_names_a_row_of_a_case_of_the_export(self):
        rows = [r for c in run_cases().values() for r in c["rows"]]
        stale = [n for n, (step, call, _keys, _why) in N8N_DIFFERENCES.items()
                 if not any((twp.LEDGER_NAME if r["step"] in twp.LEDGER_STEPS else r["step"]) == step
                            and (call is None or twp.field(r.get("body"), "call") == call) for r in rows)]
        self.assertEqual(stale, [])

    def test_the_order_across_servers_is_free(self):
        got = run_cases()[twp.NIGHT]
        across = sorted(got["rows"], key=lambda r: (twp.server_of(r) != "lab-b",))
        want = fixture_case(twp.NIGHT)["rows"]
        self.assertEqual(twp.order_problems(want, across, N8N_DIFFERENCES), twp.order_problems(want, got["rows"], N8N_DIFFERENCES))


# Differences of PR 201 whose row of the night is a digest on both sides with the same scalars, so taking the difference out of the
# table changes nothing that a plant can see (the keys it lists are inside the digest).
SCALARS_EITHER_WAY = {"fixes-records"}


class TrimmedNight(unittest.TestCase):
    """The trimmed forms of loops (#276) on the recorded night: a copy of workflows/morning-check.json in which history and write get
    `servers` as {"path": "servers", "keep": [...]} and variants_input, approvals, history and write get `investigations` as {"path":
    "investigations", "drop": [...]} (test_trimmed_night.py of the LangGraph tests builds it) runs on lab-night-1 once through this
    export and once through interpreter.py. The body of each of the four steps, as the runner's proxy recorded it, is the same
    text, byte for byte (json.dumps of the normalized body, a whole-valued float as the int as JS writes it), and the records of the
    n8n body are cut."""

    @staticmethod
    def night_rows(copy_file, interpreted):
        """The rows of the night's run (the first process, up to the wait) of the copy: through the export of the copy, or through interpreter.py."""
        global EXPORT
        saved = (twp.subprocess, twp.graph_args, twp.LEDGER_KEY, twp.WORKFLOW_FILE, EXPORT)
        try:
            if interpreted:
                twp.WORKFLOW_FILE = copy_file
            else:
                twp.subprocess, twp.graph_args, twp.LEDGER_KEY = Shim(), graph_args, NORMAL_KEY
                EXPORT = generate.generate(json.loads(copy_file.read_text(encoding="utf-8")))
            case = twp.run_case(twp.NIGHT, None, None)
        finally:
            twp.subprocess, twp.graph_args, twp.LEDGER_KEY, twp.WORKFLOW_FILE, EXPORT = saved
            for run in RUNS.values():
                run.close()
            RUNS.clear()
        assert [r["exit"] for r in case["runs"]] == [0], case["runs"]
        return case["_whole"]

    def test_the_four_bodies_of_the_copy_are_the_interpreters_byte_for_byte(self):
        import tempfile
        import test_trimmed_night as ttn
        with tempfile.TemporaryDirectory() as folder:
            copy_file = ttn.trimmed_copy(Path(folder) / "morning-check-trimmed.json")
            got = {}
            for who, interpreted in (("n8n", False), ("interpreter", True)):
                rows = self.night_rows(copy_file, interpreted)
                # a whole-valued float is written as the int on both sides: JSON.stringify has one form for a number (whole_numbers),
                # which is the one difference of the untrimmed bodies too
                got[who] = {step: [json.dumps(whole_numbers(r["body"])) for r in rows if r["kind"] == "step" and r["step"] == step] for step in ttn.FOUR}
        for step in ttn.FOUR:
            with self.subTest(step=step):
                self.assertEqual(len(got["interpreter"][step]), 1)
                self.assertEqual(got["n8n"][step], got["interpreter"][step])
        # and the copy was run cut, not whole: the bodies hold no tool_data or number_check_input, and a record of servers has srv and gate only
        for step in ttn.FOUR:
            body = json.loads(got["n8n"][step][0])
            with self.subTest(trimmed=step):
                self.assertEqual(ttn.paths_with(body["investigations"], ttn.DROPPED), [])
                self.assertTrue(body["investigations"])
                if step in (ttn.HISTORY, ttn.WRITE):
                    self.assertTrue(ttn.records_ok(body, "servers", {"srv", "gate"}))


class Plants(unittest.TestCase):
    """One plant for each rule of the comparison, each on a copy of the night's run: it must fail the case."""

    def night(self):
        got = run_cases()[twp.NIGHT]
        self.base = case_problems(fixture_case(twp.NIGHT), got)  # what the night differs by now (OPEN): a plant must add to it
        return fixture_case(twp.NIGHT), copy.deepcopy(got)

    def added(self, want, got, differences=None):
        return [p for p in case_problems(want, got, differences) if p not in self.base]

    def test_a_row_moved_within_one_server_fails(self):
        want, got = self.night()
        got["rows"] = twp.moved(got["rows"], "lab-a")
        self.assertTrue([p for p in self.added(want, got) if p.startswith("lab-a:")])

    def test_a_run_level_call_moved_fails(self):
        want, got = self.night()
        got["rows"] = twp.moved(got["rows"], twp.RUN_LEVEL)
        self.assertTrue([p for p in self.added(want, got) if p.startswith(twp.RUN_LEVEL + ":")])

    def test_a_body_field_changed_fails(self):
        want, got = self.night()
        row = next(r for r in got["rows"] if r["kind"] == "tool" and r["step"] == "get_deadlocks")
        row["body"] = {**row["body"], "hours_back": 99}
        self.assertTrue([p for p in self.added(want, got) if p.startswith("lab-")])

    def test_a_ledger_call_dropped_fails(self):
        want, got = self.night()
        got["ledger"] = [c for c in got["ledger"] if c["call"] != "start_run"]
        got["rows"] = [r for r in got["rows"] if not (r["step"] in twp.LEDGER_STEPS and twp.field(r["body"], "call") == "start_run")]
        problems = self.added(want, got)
        self.assertTrue([p for p in problems if p.startswith("ledger:")])
        self.assertTrue([p for p in problems if p.startswith(twp.RUN_LEVEL + ":")])

    def test_a_file_changed_fails(self):
        want, got = self.night()
        name = sorted(got["files"])[0]
        got["files"][name] = {"planted": True}
        self.assertTrue([p for p in self.added(want, got) if p.startswith("file " + name)])

    # -- GW27: what the named difference of a wait that refuses a late call lets through, and nothing else

    def ran_out(self):
        return fixture_case("wait-ran-out"), copy.deepcopy(run_cases()["wait-ran-out"])

    @staticmethod
    def replant(got, step, change):
        """`change` applied to the whole body of the first row of `step`, and the row's body kept as shrink makes it."""
        i = next(n for n, r in enumerate(got["rows"]) if r["step"] == step)
        got["_whole"][i]["body"] = change(copy.deepcopy(got["_whole"][i]["body"]))
        got["rows"][i]["body"] = twp.shrink(got["_whole"][i]["body"])

    def test_the_ran_out_case_matches_only_with_the_late_check_set_aside(self):
        want, got = self.ran_out()
        self.assertEqual(case_problems(want, got), [])
        self.assertTrue(case_problems(want, got, wait_refuses=()), "the late check row and the decide body differ without GW27's difference")

    def test_a_decide_field_other_than_resume_check_changed_fails_in_the_ran_out_case(self):
        for field_name, value in (("wait_ran_out", False), ("authorization", "Bearer x"), ("requests", [])):
            want, got = self.ran_out()
            self.replant(got, DECIDE_STEP, lambda body: {**body, field_name: value})
            with self.subTest(field=field_name):
                self.assertTrue(case_problems(want, got))

    def test_a_resume_check_that_is_not_null_fails_in_the_ran_out_case(self):
        want, got = self.ran_out()
        self.replant(got, DECIDE_STEP, lambda body: {**body, "resume_check": {"continue": True}})
        self.assertTrue(case_problems(want, got))

    def test_a_dropped_row_that_is_not_the_late_check_fails_in_the_ran_out_case(self):
        want, got = self.ran_out()
        i = next(n for n, r in enumerate(got["rows"]) if r["step"] == "morning-check-build-findings")
        del got["rows"][i], got["_whole"][i]
        self.assertTrue(case_problems(want, got))

    def test_a_late_check_the_export_ran_is_not_excused(self):
        # an export that does run the check is compared whole, as an engine whose wait can take the late call is: a check row out of place shows
        want, got = self.ran_out()
        check = next(r for r in want["rows"] if r["step"] == CHECK_STEP)
        got["rows"].insert(0, copy.deepcopy(check))
        got["_whole"].insert(0, copy.deepcopy(check))
        self.assertTrue(case_problems(want, got))

    # -- GW28 and GW29 (#243): decide gets the check of resume-refused after an answer refused for its size, and the wake has no check

    def test_the_size_refused_cases_match_only_with_the_check_of_the_wake_set_aside(self):
        for name in SIZE_REFUSED_CASES:
            want, got = fixture_case(name), copy.deepcopy(run_cases()[name])
            with self.subTest(case=name):
                self.assertEqual(case_problems(want, got), [])
                self.assertTrue(case_problems(want, got, wake_unchecked=()), "the check row of the wake differs without the named difference")

    def test_a_check_of_the_wake_that_the_export_ran_out_of_place_is_not_excused(self):
        for name in SIZE_REFUSED_CASES:
            want, got = fixture_case(name), copy.deepcopy(run_cases()[name])
            wake = next(r for r in want["rows"] if is_wake_check(r))
            got["rows"].insert(0, copy.deepcopy(wake))
            got["_whole"].insert(0, copy.deepcopy(wake))
            with self.subTest(case=name):
                self.assertTrue(case_problems(want, got))

    def test_a_dropped_check_that_is_not_the_wake_fails_in_the_size_refused_cases(self):
        for name in SIZE_REFUSED_CASES:
            want, got = fixture_case(name), copy.deepcopy(run_cases()[name])
            i = next(n for n, r in enumerate(got["rows"]) if r["step"] == CHECK_STEP)
            del got["rows"][i], got["_whole"][i]
            with self.subTest(case=name):
                self.assertTrue(case_problems(want, got))

    def test_a_resume_check_that_is_not_the_check_of_resume_refused_fails_in_the_size_refused_cases(self):
        # null is what main's export gave after the runner's 413 (the last run of Check resume had no output)
        for name in SIZE_REFUSED_CASES:
            for value in (None, {"continue": True}):
                want, got = fixture_case(name), copy.deepcopy(run_cases()[name])
                self.replant(got, DECIDE_STEP, lambda body: {**body, "resume_check": value})
                with self.subTest(case=name, value=value):
                    self.assertTrue(resume_check_problems(want, got))
                    self.assertTrue(case_problems(want, got))

    def test_the_late_check_may_be_missing_in_the_ran_out_case_alone(self):
        want, got = self.night()
        i = next(n for n, r in enumerate(got["rows"]) if r["step"] == CHECK_STEP)
        del got["rows"][i], got["_whole"][i]
        self.assertTrue(self.added(want, got))

    # -- the whole-valued float of fixes.md

    def test_a_whole_valued_float_of_fixes_md_is_read_as_the_int_and_nothing_else_of_a_number(self):
        self.assertEqual(file_form("a.fixes.md", ["x 1.0, y 21.0.", "z 1.5", "w 1.05", "v 3.10", "u 0.50", "s 10.01", "t 1", "r 3.0.1", "q 1.0.0"]),
                         ["x 1, y 21.", "z 1.5", "w 1.05", "v 3.10", "u 0.50", "s 10.01", "t 1", "r 3.0.1", "q 1.0.0"])
        self.assertEqual(file_form("a.json", ["x 1.0"]), ["x 1.0"])

    def test_a_number_of_fixes_md_changed_to_another_number_fails(self):
        for other in ("1.5", "2"):
            want, got = self.night()
            name = next(n for n in got["files"] if n.endswith(".fixes.md"))
            lines = got["files"][name]
            self.assertTrue(any("duration_vs_original 1," in line for line in lines))
            got["files"][name] = [line.replace("duration_vs_original 1,", f"duration_vs_original {other},", 1) for line in lines]
            with self.subTest(other=other):
                self.assertTrue([p for p in self.added(want, got) if p.startswith("file " + name)])

    def test_a_dotted_version_of_fixes_md_is_not_joined_with_another_number(self):
        # 3.0.1 is a version, not the float 3.0 and a dot: the rule must not read it as 3.1
        want, got = self.night()
        want = copy.deepcopy(want)  # night() gives the fixture's own case
        name = next(n for n in got["files"] if n.endswith(".fixes.md"))
        want["files"][name] = [want["files"][name][0] + " 3.1"] + want["files"][name][1:]
        got["files"][name] = [got["files"][name][0] + " 3.0.1"] + got["files"][name][1:]
        self.assertTrue([p for p in self.added(want, got) if p.startswith("file " + name)])

    # -- the run key of the export is the n8n form (a key of the other engine is not rewritten)

    def test_a_run_key_of_another_engine_in_the_export_is_not_rewritten_to_the_ledger_key(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        keys = {"langgraph-abc123-20260101T000000Z": "langgraph-abc123-20260101T000000Z",
                "n8n-abc123-20260101T000000Z": "<ledger-run-key>", "xn8n-abc123-20260101T000000Z": "xn8n-abc123-20260101T000000Z",
                "n8n-offline": "n8n-offline"}
        saved = twp.LEDGER_KEY
        twp.LEDGER_KEY = NORMAL_KEY
        try:
            got = twp.normalize({"run_key": list(keys)}, [], now)["run_key"]
        finally:
            twp.LEDGER_KEY = saved
        self.assertEqual(got, list(keys.values()))

    # -- the check-input body: its digest has no scalars, so the whole body is read

    @staticmethod
    def first_string_changed(value):
        """`value` with its first string leaf changed (a nested value of the body), and whether one was found."""
        if isinstance(value, str):
            return value + "x", True
        items = list(value.items()) if isinstance(value, dict) else list(enumerate(value)) if isinstance(value, list) else []
        out = copy.deepcopy(value)
        for key, item in items:
            changed, found = Plants.first_string_changed(item)
            if found:
                out[key] = changed
                return out, True
        return out, False

    def test_a_check_input_body_that_changed_fails(self):
        for what, change in (("a nested value", lambda body: self.first_string_changed(body)[0]),
                             ("an added key", lambda body: {**body, "planted": 1})):
            want, got = self.night()
            self.replant(got, "morning-check-check-input", change)
            with self.subTest(what=what):
                self.assertTrue([p for p in self.added(want, got) if "check-input" in p])

    def test_a_check_input_body_that_equals_the_fixtures_exactly_is_not_a_difference(self):
        # #123 polish (PR 237 L4): the rule wanted one whole number read back as a float, so an export that sent 3.0 where it sends 3 today
        # (the fixture's own body) failed the case. The body with the one number read as a float is the fixture's, as the case planted here.
        step = "morning-check-check-input"
        want, got = self.night()
        sha = next(r["body"]["sha256"] for r in want["rows"] if r["step"] == step and is_digest(r["body"]))
        i = next(n for n, r in enumerate(got["rows"]) if r["step"] == step)
        whole = got["_whole"][i]["body"]
        path = next(p for p in whole_leaf_paths(whole) if hashlib.sha256(twp.canon(float_at(whole, p)).encode("ascii")).hexdigest() == sha)
        self.assertEqual([p for p in self.added(want, got) if "check-input" in p], [])
        self.replant(got, step, lambda body: float_at(body, path))
        self.assertEqual([p for p in self.added(want, got) if "check-input" in p], [])
        self.replant(got, step, lambda body: {**body, "planted": 1})
        self.assertTrue([p for p in self.added(want, got) if "check-input" in p])

    def test_a_digested_body_of_a_float_step_that_changed_fails(self):
        # the five steps of FLOAT_FIELDS are all digests on the night (#276, M1): a value planted in the whole body, a key added, a sha256 of
        # the fixture flipped, and a row that is no longer the body of its call must each be a problem, as with the old wide keys put back
        want0, got0 = self.night()
        steps = {N8N_DIFFERENCES[n][0] for n in FLOAT_FIELDS}
        for step in sorted(steps):
            for what in ("a nested value", "an added key", "the fixture's sha256", "the row's sha256"):
                want, got = copy.deepcopy(want0), copy.deepcopy(got0)
                if what == "the fixture's sha256":
                    i = next(n for n, r in enumerate(want["rows"]) if r["step"] == step and is_digest(r["body"]))
                    sha = want["rows"][i]["body"]["sha256"]
                    want["rows"][i]["body"]["sha256"] = ("0" if sha[0] != "0" else "1") + sha[1:]
                elif what == "the row's sha256":
                    i = next(n for n, r in enumerate(got["rows"]) if r["step"] == step and is_digest(r["body"]))
                    sha = got["rows"][i]["body"]["sha256"]
                    got["rows"][i]["body"]["sha256"] = ("0" if sha[0] != "0" else "1") + sha[1:]
                else:
                    change = (lambda body: self.first_string_changed(body)[0]) if what == "a nested value" else (lambda body: {**body, "planted": 1})
                    self.replant(got, step, change)
                with self.subTest(step=step, what=what):
                    self.assertTrue([p for p in self.added(want, got) if step in p], "no problem")

    def test_the_float_fields_alone_are_let_through_for_the_five_steps(self):
        # the whole-valued float is the one difference: the night passes, and the same bodies with the fields left as ints do not
        want, got = self.night()
        self.assertEqual(float_field_problems(want["rows"], got), [])
        self.assertTrue(float_field_problems(want["rows"], got, {n: ("nothing",) for n in FLOAT_FIELDS}))

    def test_a_listed_difference_taken_out_of_the_table_fails(self):
        want, got = self.night()
        ran = {twp.LEDGER_NAME if r["step"] in twp.LEDGER_STEPS else r["step"] for r in got["rows"]}
        for name in N8N_DIFFERENCES:
            if N8N_DIFFERENCES[name][0] not in ran or name in SCALARS_EITHER_WAY:
                continue
            fewer = {k: v for k, v in N8N_DIFFERENCES.items() if k != name}
            with self.subTest(difference=name):
                self.assertTrue(self.added(want, got, fewer))


if __name__ == "__main__":
    unittest.main()
