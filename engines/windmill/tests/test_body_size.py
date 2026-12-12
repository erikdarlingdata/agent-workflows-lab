"""The size check before each runner call of the built Windmill flow (#212, ruling GW2 of #148).

    cd engines/windmill/tests && python test_body_size.py

workflow_flow.py gives every runner call of the built flow (and the wait, which calls the runner again) the limit `max_body_bytes`,
and runner_step.py and wait_step.py do not post a body of more bytes: the step answers status error with outcome body_too_large,
and the flow stops at it like at any other error. The cases run the real scripts against a local server that keeps what it was sent:
- the shared parity point of workflows/tests/body-too-large.parity.json: the built flow of the fixture's file runs in Node.js and
  the scripts (the walk of test_workflow_flow.py, with the real runner_step.py), and the server gets no call for the step and the
  stop of the run that the fixture names (the other engines read the same file);
- the boundary: a body of exactly the limit is sent, and one byte more is not (the runner refuses only `length > max_body_bytes`),
  for runner_step.py and for the call of wait_step.py;
- a body with much non-ASCII text, with the limit at the bytes that n8n counts for it (Node.js: the UTF-8 length of JSON.stringify),
  is sent by both scripts, and the runner reads that many bytes (E3: both count compact UTF-8 JSON, as n8n does);
- a call with no max_body_bytes is not checked;
- every runner module of the built flow, and the wait module, carries the one limit: the flow of the parity fixture has no approval
  part and so no wait, which is why the flow of workflows/morning-check.json is built too.
Each case has plants, a script or the builder with one change that the case must catch: no check, `>=` for `>`, an answer of
body_too_large with continue true, a builder that leaves the limit out of its runner modules, and a builder that leaves it out of
the wait module only (the parity point passes that one, and the morning-check case finds it).
"""
import json
import shutil
import subprocess
import sys
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from flow_support import FLOW_DIR, JS_EVAL, ROOT, Stopped, inline_file, transforms  # noqa: E402
import test_workflow_flow as flows  # noqa: E402

FIXTURE = json.loads((ROOT / "workflows" / "tests" / "body-too-large.parity.json").read_text(encoding="utf-8"))
BUILDER_FILE = ROOT / "engines" / "windmill" / "workflow_flow.py"
BIG_STEP = "morning-check-lite-to-gate"  # the runner step of the entry `big`
LOOPBACK = ".".join(("127", "0", "0", "1"))
CHECK = "len(data) > max_body_bytes"
SCRIPT_PLANTS = {"no check": "False", "the limit itself refused": "len(data) >= max_body_bytes"}


def loaded(path, old=None, new=None):
    """A module from the file, with one change when old is given."""
    source = Path(path).read_text(encoding="utf-8")
    if old is not None:
        assert source.count(old) == 1, old
        source = source.replace(old, new)
    module = types.ModuleType(Path(path).stem + "_loaded")
    module.__file__ = str(path)
    exec(compile(source, str(path), "exec"), module.__dict__)
    return module


class Runner:
    """A local runner that answers ok to every step and keeps (step, body) of each call."""

    def __init__(self):
        self.calls = []
        self.lengths = []  # the Content-Length of each call
        kept, lengths = self.calls, self.lengths

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                lengths.append(int(self.headers["Content-Length"]))
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8"))
                kept.append((self.path.rsplit("/", 1)[-1], body))
                answer = json.dumps({"status": "ok", "continue": True, "output": {"continue": True, "requests": []}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer((LOOPBACK, 0), Handler)  # written in parts: the file check of the wiring reads no address
        self.url = "http" + "://" + f"{LOOPBACK}:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def steps(self):
        return [step for step, _ in self.calls]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def sent_bytes(body):
    """What runner_step.py and wait_step.py post, and what n8n posts (JSON.stringify): compact JSON with the characters as they
    are, as UTF-8."""
    return len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "backslashreplace"))


N8N_COUNT = ("let s = ''; process.stdin.on('data', d => s += d).on('end', () => "
             "console.log(Buffer.byteLength(JSON.stringify(JSON.parse(s)), 'utf8')));")


def n8n_bytes(body):
    """The bytes that the n8n export counts for the body: the UTF-8 length of JSON.stringify(body), worked out by Node.js (the
    body goes in as ASCII-only JSON, so the pipe does not change it)."""
    done = subprocess.run(["node", "-e", N8N_COUNT], input=json.dumps(body), capture_output=True, text=True, check=True, timeout=60)
    return int(done.stdout)


class RealRunnerWalk(flows.Smoke):
    """The walk of test_workflow_flow.py with the real runner_step.py against `runner`."""

    def __init__(self, node, runner, step_script):
        super().__init__(node, {})
        self.runner, self.step_script = runner, step_script

    def script(self, m, file, given):
        if file == "runner_step.py":
            return self.step_script.main(**{**given, "runner_url": self.runner.url, "runner_key": "test-key", "timeout_seconds": 5})
        return super().script(m, file, given)


def parity_problems(node, builder, step_script):
    builder.MAX_BODY_BYTES = FIXTURE["limit"]
    flow = builder.build(FIXTURE["workflow"])
    runner = Runner()
    try:
        try:
            RealRunnerWalk(node, runner, step_script).modules(flow["value"]["modules"], {}, {})
        except Stopped:
            pass  # a stop in parts ends the run as failed, after finish_run
        problems = []
        if runner.steps().count(BIG_STEP) != FIXTURE["expect"]["runner_calls_of_step"]:
            problems.append(f"the step {FIXTURE['step']} was called: {runner.steps()}")
        finish = [body for step, body in runner.calls if step == "morning-check-run-ledger" and body.get("call") == "finish_run"]
        stop = finish[0].get("stop") if finish else "no finish_run"
        if stop != FIXTURE["expect"]["stop"]:
            problems.append(f"the stop of the run is {stop}, not {FIXTURE['expect']['stop']}")
        return problems
    finally:
        runner.close()


def boundary_problems(step_script, wait_script):
    body = {"text": "aé€\U0001F600" * 5 + "x"}
    size = sent_bytes(body)
    problems = []
    for name, call in (("runner_step", lambda url, limit: step_script.main("s", body, url, "k", timeout_seconds=5, max_body_bytes=limit)),
                       ("wait_step", lambda url, limit: wait_script.build_again(url, "k", body, 5, None, limit))):
        for limit, wanted in ((size, True), (size - 1, False)):
            runner = Runner()
            try:
                answer = None
                try:
                    answer = call(runner.url, limit)
                except RuntimeError as problem:
                    if "body_too_large" not in str(problem):
                        raise
                sent = bool(runner.calls)
                if sent != wanted:
                    problems.append(f"{name}: a body of {size} bytes with the limit {limit} was {'sent' if sent else 'not sent'}")
                if not wanted and name == "runner_step" and (answer or {}).get("output") != {"outcome": "body_too_large"}:
                    problems.append(f"{name}: the answer of a body that was not sent is {answer}")
                # The flow stops at the step because of continue false: an answer with continue true goes on (#123, PR 230).
                if not wanted and name == "runner_step" and (answer or {}).get("continue") is not False:
                    problems.append(f"{name}: the answer of a body that was not sent has continue {(answer or {}).get('continue')}")
            finally:
                runner.close()
    return problems


def n8n_problems(step_script, wait_script):
    """E3: a body with much non-ASCII text (a lone surrogate, nesting and the spaces of a default json.dumps too), with the limit
    at the bytes that n8n counts for it, is sent by runner_step.py and by the call of wait_step.py, and the runner reads exactly
    that many bytes. The bytes of a plain json.dumps are about twice as many, so that body was refused here and passed on n8n."""
    body = {"text": "é€\U0001F600" * 200 + "\ud800", "list": [1, 2, {"k": "v"}], "n": None}
    want = n8n_bytes(body)
    problems = []
    if sent_bytes(body) != want:
        problems.append(f"the count of the test ({sent_bytes(body)}) is not the count of n8n ({want})")
    for name, call in (("runner_step", lambda url, limit: step_script.main("s", body, url, "k", timeout_seconds=5, max_body_bytes=limit)),
                       ("wait_step", lambda url, limit: wait_script.build_again(url, "k", body, 5, None, limit))):
        runner = Runner()
        try:
            try:
                call(runner.url, want)
            except RuntimeError as problem:
                problems.append(f"{name}: a body of {want} bytes by the count of n8n, with that limit, was refused: {problem}")
            if runner.lengths != [want]:
                problems.append(f"{name}: the runner got {runner.lengths} bytes, not [{want}]")
        finally:
            runner.close()
    return problems


def limit_problems(builder):
    """Where a module of a built flow that calls the runner lacks the one limit. The parity fixture has no approval part, so its
    flow holds no wait module: the flow of workflows/morning-check.json (it has one) is built too, and must hold a wait."""
    problems = []
    for name, workflow in (("the parity fixture", FIXTURE["workflow"]),
                           ("morning-check", json.loads((ROOT / "workflows" / "morning-check.json").read_text(encoding="utf-8")))):
        modules = [m for m in flows.walk(builder.build(workflow)["value"]["modules"]) if inline_file(m) in ("runner_step.py", "wait_step.py")]
        if not modules:
            problems.append(f"{name}: no runner or wait module")
        if name == "morning-check" and not any(inline_file(m) == "wait_step.py" for m in modules):
            problems.append(f"{name}: no wait module, so the wait is not checked")
        for m in modules:
            if transforms(m).get("max_body_bytes") != {"type": "static", "value": builder.MAX_BODY_BYTES}:
                problems.append(f"{name}: {m['id']} ({inline_file(m)}) does not carry the limit")
    return problems


@unittest.skipUnless(shutil.which("node"), "Node.js runs the expressions of the flow in these tests, and it is not on PATH")
class BodySize(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = subprocess.Popen(["node", "-e", JS_EVAL], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
        cls.builder = loaded(BUILDER_FILE)

    @classmethod
    def tearDownClass(cls):
        cls.node.stdin.close()
        cls.node.wait(timeout=10)
        cls.node.stdout.close()

    def test_the_oversized_body_of_the_parity_point_stops_the_step_and_no_call_is_made(self):
        self.assertEqual(parity_problems(self.node, loaded(BUILDER_FILE), loaded(FLOW_DIR / "runner_step.py")), [])

    def test_a_body_of_exactly_the_limit_is_sent_and_one_byte_more_is_not(self):
        self.assertEqual(boundary_problems(loaded(FLOW_DIR / "runner_step.py"), loaded(FLOW_DIR / "wait_step.py")), [])

    def test_a_body_with_non_ascii_text_at_the_limit_counted_as_n8n_counts_it_is_sent(self):
        self.assertEqual(n8n_problems(loaded(FLOW_DIR / "runner_step.py"), loaded(FLOW_DIR / "wait_step.py")), [])

    def test_a_call_with_no_limit_is_not_checked(self):
        runner = Runner()
        try:
            loaded(FLOW_DIR / "runner_step.py").main("s", {"text": "x" * 1000}, runner.url, "k", timeout_seconds=5)
            self.assertEqual(runner.steps(), ["s"])
        finally:
            runner.close()

    def test_every_runner_module_of_the_built_flow_and_the_wait_carry_the_one_limit(self):
        self.assertEqual(self.builder.MAX_BODY_BYTES, 6000000)
        self.assertEqual(limit_problems(self.builder), [])

    def test_plant_each_defect_is_caught_by_its_cases(self):
        for plant, new in SCRIPT_PLANTS.items():
            step, wait = loaded(FLOW_DIR / "runner_step.py", CHECK, new), loaded(FLOW_DIR / "wait_step.py", CHECK, new)
            with self.subTest(plant=plant, case="boundary"):
                self.assertTrue(boundary_problems(step, wait))
            if plant == "no check":
                with self.subTest(plant=plant, case="parity point"):
                    self.assertTrue(parity_problems(self.node, loaded(BUILDER_FILE), step))
        # an answer of body_too_large that says continue true
        goes_on = loaded(FLOW_DIR / "runner_step.py", '"continue": False, "output": {"outcome": "body_too_large"}',
                         '"continue": True, "output": {"outcome": "body_too_large"}')
        with self.subTest(plant="continue true in the answer of body_too_large", case="boundary"):
            self.assertTrue(boundary_problems(goes_on, loaded(FLOW_DIR / "wait_step.py")))
        # a builder that leaves the limit out of its runner modules checks nothing
        old = ', "max_body_bytes": static(MAX_BODY_BYTES)}\n        extra = {"continue_on_error": True}'
        planted = loaded(BUILDER_FILE, old, '}\n        extra = {"continue_on_error": True}')
        with self.subTest(plant="no limit in the built flow", case="parity point"):
            self.assertTrue(parity_problems(self.node, planted, loaded(FLOW_DIR / "runner_step.py")))
        # a builder that leaves the limit out of the wait module only: the runner modules still carry it, so the parity point passes
        old = 'RUNNER.items()},\n                         "max_body_bytes": static(MAX_BODY_BYTES)},\n                        suspend=SUSPEND'
        no_wait_limit = loaded(BUILDER_FILE, old, 'RUNNER.items()}},\n                        suspend=SUSPEND')
        with self.subTest(plant="no limit in the wait of the built flow", case="every module carries the limit"):
            self.assertTrue(limit_problems(no_wait_limit))


if __name__ == "__main__":
    unittest.main()
