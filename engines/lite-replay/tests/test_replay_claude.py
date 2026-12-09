"""Test of replay_claude.py, the recorded Claude CLI: the whole night through the step runner's claude_cli.py with the replay
as its claude_command, the rules of the replay, and a plant for each rule.

    python -B -m unittest discover -s engines/lite-replay/tests

Every server here is on 127.0.0.1 with port 0, and the recorded Lite stands in for Lite. No test calls a model, a SQL Server,
Lite or any port of the lab's other services. A plant is a defective copy of one rule that the test of that rule must reject
(see Plants). The names of the recorded answers and the numbers in them are test values that agree with lab-night-1.
"""
import copy
import http.server
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import unittest.mock
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
LAB = HERE.parents[2]
REPLAY = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPLAY))
sys.path.insert(0, str(LAB / "engines" / "morning-check"))
sys.path.insert(0, str(LAB / "engines" / "step-runner" / "agents"))
sys.path.insert(0, str(LAB / "components" / "query-variants"))
import build_approvals  # noqa: E402
import check_input  # noqa: E402
import check_variants  # noqa: E402
import claude_cli  # noqa: E402
import replay_claude  # noqa: E402
import test_lite_replay as base  # noqa: E402

REPLAY_CLAUDE = REPLAY / "replay_claude.py"
INVESTIGATION = LAB / "components" / "investigation-step"
VARIANTS = LAB / "components" / "query-variants"
NUMBER_CHECK = LAB / "components" / "number-check" / "check.py"
START, END = "2026-01-14T18:00:00Z", "2026-01-15T06:00:00Z"
ANSWER_A = "cpu_regression-lab-a"
ANSWER_B = "blocking-lab-b"
RUN_KEY = "2026-01-15T06Z"
CALLS = {
    ANSWER_A: [("get_query_store_regressions", False), ("get_query_store_duration_trend", False), ("get_top_queries_by_cpu", False)],
    ANSWER_B: [("get_blocked_process_reports", False), ("get_blocking_stats", False), ("get_object_locking", False)],
}
VARIANT_NAMES = ["recompile", "filter_first", "one_thread"]
RUN_FAILED = "the agent run failed: error_during_execution: "
SQL_A = "SELECT p.Id, p.Title, p.Score FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656 ORDER BY p.Score DESC;"


def answer_file(night, component, finding_id, nights=None):
    return Path(nights or replay_claude.NIGHTS) / night / "model" / component / f"{finding_id}.json"


def recorded(component, finding_id, night="lab-night-1"):
    return json.loads(answer_file(night, component, finding_id).read_text(encoding="utf-8"))


def real_config(running):
    """The runner's config for a seat with the replay: the url and token command of the recorded Lite, and the recorded CLI."""
    return {**claude_cli.DEFAULT_CONFIG, "lite_mcp_url": running.url,
            "lite_token_command": [sys.executable, "-c", "print('replay-token')"],
            "claude_command": [sys.executable, str(REPLAY_CLAUDE)], "model": "replay"}


def investigation_input(finding_id, kind, server):
    return {"finding": {"id": finding_id, "kind": kind, "server": server, "window_start": START, "window_end": END}}


class Stand:
    """A stand-in server on 127.0.0.1 with port 0. handler(request) gives (code, headers, body), or (None, None, the bytes of a
    whole reply) for a reply that a case scripts by hand. `seen` holds the
    Authorization header of each request it got (None when it had none), so a case counts the requests that carried a token."""

    def __init__(self, handler):
        stand = self
        self.seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self):
                self.body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                stand.seen.append(self.headers.get("Authorization"))
                code, headers, body = handler(self)
                if code is None:  # `body` is the whole reply as bytes, with no status line added, and the connection closes after it
                    self.wfile.write(body)
                    self.close_connection = True
                    return
                self.send_response(code)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = answer

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.host = f"127.0.0.1:{self.server.server_address[1]}"
        self.url = f"http://{self.host}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def with_token(self):
        return [a for a in self.seen if a is not None]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class PlainOpener:
    """The plant of #635: the opener of urllib.request.urlopen, which follows a 301, 302 or 303 with the headers of the request
    and reads the proxies of the environment. It is built for each call, so it reads the environment of the case that runs."""

    @staticmethod
    def open(*args, **kwargs):
        return urllib.request.build_opener().open(*args, **kwargs)


class InProcess:
    """A run_cli for claude_cli.run that runs replay_claude in this process, so a plant or another folder of answers reaches
    it. The command is the one claude_cli built, and the stream and the exit code are what a process would give."""

    def __init__(self, nights=None, environ=None):
        self.nights, self.environ = nights, environ or {}
        self.stream = self.stderr = self.code = None

    def __call__(self, cmd, input=None, env=None, **_):
        out, err = io.StringIO(), io.StringIO()
        with unittest.mock.patch.object(replay_claude, "NIGHTS", self.nights or replay_claude.NIGHTS):
            self.code = replay_claude.run(cmd[2:], input, {**(env or {}), **self.environ}, out, err)
        self.stream, self.stderr = out.getvalue(), err.getvalue()
        return subprocess.CompletedProcess(cmd, self.code, self.stream, self.stderr)

    def final(self):
        return claude_cli.read_stream(self.stream)[0]

    def reason(self):
        """The reason of an error result, as the real CLI writes it: one string in `errors`, and no `result` key."""
        final = self.final()
        assert "result" not in final, "an error result has no result key"
        assert isinstance(final["errors"], list) and len(final["errors"]) == 1, final["errors"]
        return final["errors"][0]


PROXY_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
# Runs the replay with one edit of its source and `__file__` of the real file, so the folder of nights is the real one. The
# plants of the opener and of the catch go through it, as a plant can change a line that is read when the file is imported.
LAUNCH = "\n".join([
    "import sys",
    "path, old, new = sys.argv[1:4]",
    "sys.argv = [path] + sys.argv[4:]",
    "src = open(path, encoding='utf-8').read()",
    "assert old in src, 'the plant does not match the source'",
    "exec(compile(src.replace(old, new), path, 'exec'), {'__name__': '__main__', '__file__': path})",
])


class Child(InProcess):
    """A run_cli for claude_cli.run that starts replay_claude as its own process, so that what it reads when it is imported (its
    opener) is read from the environment of the case. `environ` is added to the environment of the call. `edit` is an
    (old, new) pair of source text for a plant. The stream, the stderr and the exit code are those of the process."""

    def __init__(self, environ=None, edit=None):
        super().__init__(environ=environ)
        self.edit = edit

    def __call__(self, cmd, input=None, env=None, **kwargs):
        cmd = list(cmd)
        if self.edit:
            cmd = [cmd[0], "-c", LAUNCH, cmd[1], *self.edit, *cmd[2:]]
        r = claude_cli.run_tree_killed(cmd, input=input, env={**(env or {}), **self.environ}, **kwargs)
        self.code, self.stream, self.stderr = r.returncode, r.stdout or "", r.stderr or ""
        return r


def run_failed(cli):
    """The one message of a failed step: the text of the runner, then the reason the stand-in wrote to `errors`, as the runner
    keeps it since PR 232. A case pins that reason on its own line, so a wrong reason fails there. None of the reasons of
    these cases is long enough for the 300 character cut of the whole message."""
    return RUN_FAILED + cli.reason()


_FINDINGS = {}


def night_findings():
    """The findings of lab-night-1 from build_findings, as the morning check reads them from the recorded Lite."""
    if not _FINDINGS:
        running = base.Running()
        try:
            gates = {s: base.gate_of(running, s) for s in base.SERVERS}
            entries = []
            for server in base.SERVERS:
                gate = gates[server][1]
                entry = {"server": server, "gate": gate}
                if gate["continue"]:
                    window = {"hours_back": 12, "as_of": base.WINDOW["window_end"]}
                    entry["blocking"] = base.lite(running, "get_blocked_process_reports", server_name=server, **window)
                    entry["deadlocks"] = base.lite(running, "get_deadlocks", server_name=server, **window)
                    entry["query_store"] = base.lite(running, "get_query_store_regressions", server_name=server,
                                                     full_text=True, **window)
                    entry["server_config"] = base.lite(running, "get_server_config", server_name=server)
                    entry["query_store_health"] = base.lite(running, "get_query_store_health", server_name=server)
                    entry["collection_logs"] = {c: o["collection_log"] for c, o in gates[server][0].items()}
                entries.append(entry)
            _FINDINGS["built"] = base.build_findings.run({"servers": entries, **base.WINDOW}, base.MC_CONFIG)
        finally:
            running.close()
    return _FINDINGS["built"]


def number_check(finding, investigation):
    """check_input, then the number check as a command, as the workflow runs them. Returns (check_input output, number check)."""
    ci = check_input.run({"finding": finding, "investigation": investigation}, base.MC_CONFIG)
    if not ci["continue"]:
        return ci, None
    r = subprocess.run([sys.executable, str(NUMBER_CHECK)], input=json.dumps(ci["number_check_input"]).encode(),
                       capture_output=True)
    return ci, json.loads(r.stdout)


class PipelineOfTheNight(unittest.TestCase):
    """The morning check from the investigation on, with the replay as the CLI of the runner (a real process each time)."""

    @classmethod
    def setUpClass(cls):
        cls.lite = base.Running()
        cls.built = night_findings()
        cls.findings = {f["id"]: f for f in cls.built["findings"]}
        cls.config = real_config(cls.lite)
        cls.investigations = {}
        for fid, finding in cls.findings.items():
            out = claude_cli.run(json.dumps(finding["investigate"]), INVESTIGATION, cls.config, get_token=lambda _c: base.TOKEN)
            ci, nc = number_check(finding, out)
            cls.investigations[fid] = {"finding_id": fid, "investigation": out, "check_input": ci, "number_check": nc}
        cls.tmp = tempfile.TemporaryDirectory()
        folder = Path(cls.tmp.name)
        (folder / "fix-test.json").write_text(json.dumps({"server": "test-instance", "database": "CopyDb",
                                                          "copy_of": "StackOverflow2013", "approver_key_owner": "test.approver"}),
                                              encoding="utf-8")
        cls.mc = copy.deepcopy(base.MC_CONFIG)
        cls.mc["fix_test"]["settings_file"] = str(folder / "fix-test.json")
        cls.mc["report_dir"] = str(folder / "reports")
        cls.doc = {"build": cls.built, "investigations": list(cls.investigations.values()), "run_key": RUN_KEY}
        cls.prepared = build_approvals.prepare(cls.doc, cls.mc)
        cls.variants = {}
        for item in cls.prepared["variants_inputs"]:
            out = claude_cli.run(json.dumps(item), VARIANTS, cls.config, get_token=lambda _c: base.TOKEN,
                                 checks_file="check_variants.py")
            cls.variants[item["finding_id"]] = {"input": item, "step": out, "check": check_variants.evaluate(item, out)}

    @classmethod
    def tearDownClass(cls):
        cls.lite.close()
        cls.tmp.cleanup()

    def test_each_investigation_is_ok_with_the_tool_data_of_its_recorded_calls(self):
        for fid, calls in CALLS.items():
            with self.subTest(finding=fid):
                out = self.investigations[fid]["investigation"]
                self.assertEqual((out["status"], out["continue"], out["messages"], out["tool_data_truncated"]),
                                 ("ok", True, [], False))
                self.assertEqual([(t["tool"], t["is_error"]) for t in out["tool_data"]], calls)
                self.assertEqual(out["result"], recorded("investigation-step", fid)["answer"])

    def test_the_tool_data_is_what_the_recorded_lite_returns_for_each_call(self):
        for fid in CALLS:
            for entry in self.investigations[fid]["investigation"]["tool_data"]:
                with self.subTest(finding=fid, tool=entry["tool"]):
                    self.assertEqual(entry["result"], base.lite(self.lite, entry["tool"], **entry["input"]))

    def test_the_number_check_passes_the_numbers_of_both_investigations(self):
        for fid in CALLS:
            with self.subTest(finding=fid):
                ci, nc = self.investigations[fid]["check_input"], self.investigations[fid]["number_check"]
                self.assertEqual((ci["status"], ci["continue"], ci["messages"]), ("ok", True, []))
                self.assertEqual((nc["status"], nc["continue"], nc["unsupported"], nc["messages"]), ("ok", True, [], []))

    def test_query_variants_for_lab_a_is_ok_with_no_tool_call_and_three_variants(self):
        out = self.variants[ANSWER_A]["step"]
        self.assertEqual((out["status"], out["continue"], out["messages"], out["tool_data"]), ("ok", True, [], []))
        self.assertEqual([v["variant_name"] for v in out["result"]["variants"]], VARIANT_NAMES)
        self.assertEqual(out["result"], recorded("query-variants", ANSWER_A)["answer"])

    def test_the_variants_check_passes_every_variant(self):
        check = self.variants[ANSWER_A]["check"]
        self.assertEqual((check["status"], check["continue"], [v["variant_name"] for v in check["variants"]],
                          check["reasons"], check["messages"]), ("ok", True, VARIANT_NAMES, [], []))

    def test_prepare_gives_one_variants_input_and_the_blocking_finding_no_request(self):
        self.assertEqual([i["finding_id"] for i in self.prepared["variants_inputs"]], [ANSWER_A])
        self.assertEqual(self.prepared["no_request"], [{"finding_id": ANSWER_B, "reason":
                                                        "the finding is not a CPU regression, so its fix stays as words"}])
        self.assertEqual(self.variants[ANSWER_A]["input"]["original_sql"], SQL_A)

    def test_build_approvals_makes_one_approval_request_for_lab_a(self):
        out = build_approvals.build({**self.doc, "variants_checks": {ANSWER_A: self.variants[ANSWER_A]["check"]},
                                     "resume_url": "http://127.0.0.1:5678/webhook-waiting/1234",
                                     "now": "2026-01-15T07:00:00Z"}, self.mc)
        self.assertEqual((out["status"], out["continue"], out["messages"]), ("ok", True, []))
        self.assertEqual([r["finding_id"] for r in out["requests"]], [ANSWER_A])
        payload = out["requests"][0]["request"]["action"]["payload"]
        self.assertEqual([v["variant_name"] for v in payload["variants"]], ["original"] + VARIANT_NAMES)
        self.assertEqual(out["no_request"], [{"finding_id": ANSWER_B, "reason":
                                              "the finding is not a CPU regression, so its fix stays as words"}])


class RulesOfTheReplay(unittest.TestCase):
    """Each rule of replay_claude.py, with the replay in this process. `lite` is the recorded Lite (a plant sets it)."""

    lite = None
    plant = None  # an (old, new) pair of source text for the cases that run the replay as a process (see Child)

    @classmethod
    def setUpClass(cls):
        cls.lite = base.Running()
        cls.findings = {f["id"]: f for f in night_findings()["findings"]}

    @classmethod
    def tearDownClass(cls):
        cls.lite.close()

    def child(self, environ=None):
        return Child(environ, self.plant)

    def step(self, component, doc, run_cli, lite=None, checks_file="check_tools.py", token=None):
        lite = lite or self.lite
        return claude_cli.run(json.dumps(doc), LAB / "components" / component, real_config(lite),
                              get_token=lambda _c: token or base.TOKEN, run_cli=run_cli, checks_file=checks_file)

    @staticmethod
    def answer_folder(tmp, edit):
        """A folder of nights under tmp that holds a copy of the model answers of lab-night-1, with edit(model folder) applied."""
        model = Path(tmp) / "lab-night-1" / "model"
        shutil.copytree(replay_claude.NIGHTS / "lab-night-1" / "model", model)
        edit(model)
        return Path(tmp)

    def test_a_finding_with_no_recorded_answer_is_an_error_result_that_names_the_component_and_the_finding(self):
        cli = InProcess()
        out = self.step("investigation-step", investigation_input("deadlock-lab-q", "deadlock", "lab-q"), cli)
        self.assertEqual((out["status"], out["continue"], out["result"], out["messages"]), ("error", False, None, [run_failed(cli)]))
        final = cli.final()
        self.assertEqual((final["subtype"], final["is_error"], cli.reason(), cli.code, "structured_output" in final, "result" in final),
                         ("error_during_execution", True, "replay_claude: no recorded answer of investigation-step "
                          "for finding deadlock-lab-q in night lab-night-1", 1, False, False))

    def test_a_config_that_leaves_the_model_at_the_default_gets_an_error_and_no_replayed_answer(self):
        # claude_command set to the replay with the committed default `model` used to give an ok answer logged as a run of that
        # model at cost 0. The stand-in answers only for --model replay.
        cli = InProcess()
        config = {**real_config(self.lite), "model": claude_cli.DEFAULT_CONFIG["model"]}
        self.assertNotEqual(config["model"], "replay")
        out = claude_cli.run(json.dumps(self.findings[ANSWER_A]["investigate"]), LAB / "components" / "investigation-step",
                             config, get_token=lambda _c: base.TOKEN, run_cli=cli)
        self.assertEqual((out["status"], out["continue"], out["result"], out["messages"]), ("error", False, None, [run_failed(cli)]))
        final = cli.final()
        self.assertEqual((final["subtype"], final["is_error"], cli.code, "structured_output" in final), ("error_during_execution", True, 1, False))
        self.assertTrue(cli.reason().startswith("replay_claude: --model is 'sonnet', not 'replay'"), cli.reason())
        self.assertNotIn('"tool_use"', cli.stream)  # nothing was replayed

    def test_the_night_comes_from_the_environment_and_a_night_with_no_answers_gives_the_error(self):
        cli = InProcess(environ={replay_claude.NIGHT_ENV: "lab-night-2"})
        out = self.step("investigation-step", self.findings[ANSWER_A]["investigate"], cli)
        self.assertEqual((out["status"], out["continue"], out["messages"]), ("error", False, [run_failed(cli)]))
        self.assertEqual(cli.reason(), "replay_claude: no recorded answer of investigation-step for finding "
                                                "cpu_regression-lab-a in night lab-night-2")

    def test_a_name_of_dots_is_not_a_name_for_the_night_the_component_or_the_finding(self):
        # `.` and `..` match a plain-name pattern, and each reaches a file that is not under its folder. An answer is placed
        # where each of the six would reach, so only a refusal of the name gives "no recorded answer" (#229).
        answer = json.dumps({"tool_calls": [], "answer": {"finding_id": "f"}})
        with tempfile.TemporaryDirectory() as tmp:
            nights = Path(tmp) / "nights"
            for folder in ("nights/n/model/c", "nights/model/c", "model/c"):
                (Path(tmp) / folder).mkdir(parents=True)
            asked = [("n", "c", "f"), (".", "c", "f"), ("..", "c", "f"), ("n", ".", "f"), ("n", "..", "f"), ("n", "c", "."), ("n", "c", "..")]
            for night, component, finding_id in asked:
                answer_file(night, component, finding_id, nights).write_text(answer, encoding="utf-8")
            with unittest.mock.patch.object(replay_claude, "NIGHTS", nights):
                self.assertEqual(replay_claude.load_answer("n", "c", "f")["answer"], {"finding_id": "f"})
                for night, component, finding_id in asked[1:]:
                    with self.subTest(night=night, component=component, finding_id=finding_id):
                        with self.assertRaises(replay_claude.Refused) as raised:
                            replay_claude.load_answer(night, component, finding_id)
                        self.assertEqual(str(raised.exception), f"no recorded answer of {component} for finding {finding_id} in night {night}")

    def test_a_finding_id_that_is_a_path_finds_no_answer(self):
        cli = InProcess()
        doc = {"finding_id": "../investigation-step/" + ANSWER_A, "database": "StackOverflow2013", "original_sql": SQL_A,
               "proposed_fix": {"what": "w", "why": "y", "how_to_test": "t"}}
        out = self.step("query-variants", doc, cli, checks_file="check_variants.py")
        self.assertEqual((out["status"], out["continue"], out["messages"]), ("error", False, [run_failed(cli)]))
        self.assertEqual(cli.reason(), "replay_claude: no recorded answer of query-variants for finding "
                                                "../investigation-step/cpu_regression-lab-a in night lab-night-1")

    def test_a_recorded_call_is_made_against_lite_and_reaches_tool_data_as_the_cli_gives_it(self):
        cli = InProcess()
        out = self.step("investigation-step", self.findings[ANSWER_B]["investigate"], cli)
        self.assertEqual((out["status"], out["continue"], out["messages"]), ("ok", True, []))
        calls = recorded("investigation-step", ANSWER_B)["tool_calls"]
        self.assertEqual([(t["tool"], t["input"]) for t in out["tool_data"]], [(c["tool"], c["arguments"]) for c in calls])
        for entry in out["tool_data"]:
            self.assertEqual(entry["result"], base.lite(self.lite, entry["tool"], **entry["input"]))
        names = [n for n in claude_cli.read_stream(cli.stream)[2]]
        self.assertEqual(names, ["mcp__lite__" + c["tool"] for c in calls] + [claude_cli.ANSWER_TOOL])

    def test_a_recorded_call_that_the_night_has_no_recording_for_gives_isError_in_the_stream_and_no_ok(self):
        def no_blocking_stats(folder):
            path = folder / "get_blocking_stats.json"
            doc = json.loads(path.read_text(encoding="utf-8"))
            del doc["lab-b"]
            path.write_text(json.dumps(doc), encoding="utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            night = base.Plants.night_copy(tmp, no_blocking_stats)
            lite_plant = base.Running(night)
            try:
                cli = InProcess()
                out = self.step("investigation-step", self.findings[ANSWER_B]["investigate"], cli, lite=lite_plant)
            finally:
                lite_plant.close()
        self.assertEqual((out["status"], out["continue"], out["messages"]), ("error", False, [run_failed(cli)]))
        self.assertEqual([(t["tool"], t["is_error"]) for t in out["tool_data"]],
                         [("get_blocked_process_reports", False), ("get_blocking_stats", True)])
        self.assertEqual(out["tool_data"][1]["result"], "no recording of get_blocking_stats for server lab-b in night plant")
        self.assertEqual(cli.reason(), "replay_claude: the recorded call of get_blocking_stats for investigation-step, "
                                                "finding blocking-lab-b gave an error result: no recording of get_blocking_stats "
                                                "for server lab-b in night plant")

    def test_a_recorded_call_of_a_tool_that_is_not_on_the_allow_list_is_refused(self):
        def add_a_call(model):
            path = model / "investigation-step" / f"{ANSWER_B}.json"
            doc = json.loads(path.read_text(encoding="utf-8"))
            doc["tool_calls"].append({"tool": "get_server_config", "arguments": {"server_name": "lab-b"}})
            path.write_text(json.dumps(doc), encoding="utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            cli = InProcess(self.answer_folder(tmp, add_a_call))
            out = self.step("investigation-step", self.findings[ANSWER_B]["investigate"], cli)
        self.assertEqual((out["status"], out["continue"], out["messages"]), ("error", False, [run_failed(cli)]))
        self.assertEqual(cli.reason(), "replay_claude: the recorded call of get_server_config for investigation-step, "
                                                "finding blocking-lab-b is not on the allow list of the step")

    def test_the_variants_of_an_answer_are_given_only_for_the_query_text_they_were_written_for(self):
        item = build_approvals.prepare(
            {"build": night_findings(), "run_key": RUN_KEY, "investigations": [
                {"finding_id": f, "investigation": {"status": "ok", "continue": True, "tool_data_truncated": False, "result": {
                    "summary": "s", "evidence": [], "proposed_fix": {"what": "w", "why": "y", "how_to_test": "t"}}},
                 "check_input": {"status": "ok", "continue": True}, "number_check": {"status": "ok", "continue": True}}
                for f in self.findings]},
            {**base.MC_CONFIG, "fix_test": {**base.MC_CONFIG["fix_test"], "settings_file": self._settings()}})["variants_inputs"][0]
        cli = InProcess()
        other = {**item, "original_sql": item["original_sql"].replace("22656", "1")}
        out = self.step("query-variants", other, cli, checks_file="check_variants.py")
        self.assertEqual((out["status"], out["continue"], out["messages"]), ("error", False, [run_failed(cli)]))
        self.assertEqual(cli.reason(), "replay_claude: the query text of the input is not the text that the recorded "
                                                "answer of query-variants, finding cpu_regression-lab-a was written for")
        cli = InProcess()
        out = self.step("query-variants", item, cli, checks_file="check_variants.py")
        self.assertEqual((out["status"], out["continue"]), ("ok", True))

    def redirecting(self, code, second):
        """The handler of a stand-in Lite that answers a tools/call with the redirect, and gives the list of tools that the runner
        asks for first from the recorded Lite."""
        return self.forwarding(lambda h: (code, {"Location": second.url + "/elsewhere"}, b""))

    def forwarding(self, on_call):
        """The handler of a stand-in Lite that answers a tools/call with on_call(request), and gives the list of tools that the
        runner asks for first from the recorded Lite."""
        def handler(h):
            if json.loads(h.body).get("method") == "tools/call":
                return on_call(h)
            request = urllib.request.Request(self.lite.url, h.body, {"Authorization": h.headers["Authorization"],
                                                                     "Content-Type": "application/json"})
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=30) as answer:
                return 200, {"Content-Type": "application/json"}, answer.read()

        return handler

    def redirect_problems(self, code):
        """What goes wrong when the recorded Lite answers the call with a redirect (#635). The step must end in the error result
        of a Lite that does not answer, and a second server that the Location names must get no request with a token."""
        second = Stand(lambda h: (200, {"Content-Type": "application/json"}, b"{}"))
        lite = Stand(self.redirecting(code, second))
        try:
            cli = InProcess()
            out = self.step("investigation-step", self.findings[ANSWER_B]["investigate"], cli, lite=lite)
        finally:
            lite.close()
            second.close()
        problems = []
        if second.with_token():
            problems.append(f"the second server got {len(second.with_token())} requests that carry a token")
        result = [(t["tool"], t["is_error"], t["result"]) for t in out["tool_data"]]
        if result != [("get_blocked_process_reports", True, "the call did not get an answer: HTTPError")]:
            problems.append(f"the tool data is {result}")
        if (out["status"], out["continue"], out["messages"]) != ("error", False, [run_failed(cli)]):
            problems.append(f"the step gave {(out['status'], out['continue'], out['messages'])}")
        if cli.reason() != ("replay_claude: the recorded call of get_blocked_process_reports for investigation-step, finding "
                            "blocking-lab-b gave an error result: the call did not get an answer: HTTPError"):
            problems.append(f"the reason is {cli.reason()}")
        for text in (json.dumps(out), cli.stream, cli.stderr):
            for word in (base.TOKEN, second.host, "elsewhere"):
                if word in text:
                    problems.append(f"the text holds {word}")
        return problems

    def test_a_301_from_lite_is_not_followed_and_the_token_goes_nowhere_else(self):
        self.assertEqual(self.redirect_problems(301), [])

    def test_a_302_from_lite_is_not_followed_and_the_token_goes_nowhere_else(self):
        self.assertEqual(self.redirect_problems(302), [])

    def test_a_303_from_lite_is_not_followed_and_the_token_goes_nowhere_else(self):
        self.assertEqual(self.redirect_problems(303), [])

    # urllib refuses a 307 and a 308 for a POST on its own, so these two do not catch the plain opener. They keep the answer
    # and the token at the same place for any later handler that follows them.
    def test_a_307_from_lite_is_not_followed_and_the_token_goes_nowhere_else(self):
        self.assertEqual(self.redirect_problems(307), [])

    def test_a_308_from_lite_is_not_followed_and_the_token_goes_nowhere_else(self):
        self.assertEqual(self.redirect_problems(308), [])

    def test_the_default_opener_sends_the_token_to_the_address_of_a_302_so_the_cases_above_can_fail(self):
        second = Stand(lambda h: (200, {"Content-Type": "application/json"}, b"{}"))
        lite = Stand(lambda h: (302, {"Location": second.url + "/elsewhere"}, b""))
        try:
            request = urllib.request.Request(lite.url, b"{}", {"Authorization": "Bearer " + base.TOKEN, "Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=10) as answer:
                answer.read()
        finally:
            lite.close()
            second.close()
        self.assertEqual(second.with_token(), ["Bearer " + base.TOKEN])

    def proxy_problems(self):
        """What goes wrong when the environment names a proxy on this machine and does not leave out the loopback address. The
        proxy must get no request, and the recorded Lite must get the calls and give its tool data back (#635)."""
        # The replay is its own process, as the runner starts it, because it builds OPENER when it is imported: a process of
        # this case has read an environment with no proxy long before the case sets one. NO_PROXY is empty, so the loopback
        # address of Lite is not left out of the proxy (claude_cli.add_no_proxy would add it, and the case takes it out again).
        proxy = Stand(lambda h: (502, {"Content-Type": "text/plain"}, b"proxy"))
        problems = []
        try:
            environ = {**{name: proxy.url for name in PROXY_NAMES}, "NO_PROXY": "", "no_proxy": ""}
            cli = self.child(environ)
            out = self.step("investigation-step", self.findings[ANSWER_B]["investigate"], cli)
        finally:
            proxy.close()
        if proxy.seen:
            problems.append(f"the proxy got {len(proxy.seen)} requests, {len(proxy.with_token())} with a token")
        if (out["status"], out["continue"], out["messages"]) != ("ok", True, []):
            problems.append(f"the step gave {(out['status'], out['continue'], out['messages'])}")
        calls = recorded("investigation-step", ANSWER_B)["tool_calls"]
        if [(t["tool"], t["input"]) for t in out["tool_data"]] != [(c["tool"], c["arguments"]) for c in calls]:
            problems.append("the tool data is not the recorded calls")
        for entry in out["tool_data"]:
            if entry["result"] != base.lite(self.lite, entry["tool"], **entry["input"]):
                problems.append(f"the recorded Lite did not give the result of {entry['tool']}")
        return problems

    def test_the_call_to_lite_goes_through_no_proxy_of_the_environment(self):
        self.assertEqual(self.proxy_problems(), [])

    def answer_problems(self, on_call, text, hidden=(), token=None):
        """What goes wrong when the recorded Lite answers the call as on_call(request) says. The tool result and the reason must be
        exactly `text`, the step must end in the error result, and no word of `hidden` (in any letter case) may be in the output.
        With `plant` set, the replay runs as a process with that edit of its source. `token` is the Lite token of the run (the
        usual test token when None)."""
        lite = Stand(self.forwarding(on_call))
        try:
            cli = self.child() if self.plant else InProcess()
            out = self.step("investigation-step", self.findings[ANSWER_B]["investigate"], cli, lite=lite, token=token)
        finally:
            lite.close()
        problems = []
        result = [(t["tool"], t["is_error"], t["result"]) for t in out["tool_data"]]
        if result != [("get_blocked_process_reports", True, text)]:
            problems.append(f"the tool data is {result}")
        if (out["status"], out["continue"], out["messages"]) != ("error", False, [run_failed(cli)]):
            problems.append(f"the step gave {(out['status'], out['continue'], out['messages'])}")
        if cli.reason() != ("replay_claude: the recorded call of get_blocked_process_reports for investigation-step, finding "
                            f"blocking-lab-b gave an error result: {text}"):
            problems.append(f"the reason is {cli.reason()}")
        if cli.code != 1:
            problems.append(f"the exit code is {cli.code}")
        for output in (json.dumps(out), cli.stream, cli.stderr):
            for word in hidden:
                if word.lower() in output.lower():
                    problems.append(f"the text holds {word}")
        return problems

    NO_ANSWER = "the call did not get an answer: "
    ECHO = 'Lite refused the call: {"code": -32000, "message": "bad header Bearer [hidden]"}'

    @staticmethod
    def echoing(token):
        """A Lite that answers a call with a JSON-RPC error whose text quotes the header of the request, with `token` in it."""
        return RulesOfTheReplay.failing_with({"code": -32000, "message": "bad header Bearer " + token})

    @staticmethod
    def failing_with(error):
        """A Lite that answers a call with this JSON-RPC error (json.dumps writes a letter outside ASCII as a backslash-u escape)."""
        def on_call(h):
            return 200, {"Content-Type": "application/json"}, json.dumps({"jsonrpc": "2.0", "id": 1, "error": error}).encode()

        return on_call

    def test_a_jsonrpc_error_that_quotes_the_token_does_not_put_it_in_the_tool_result_or_the_reason(self):
        self.assertEqual(self.answer_problems(self.echoing(base.TOKEN), self.ECHO, (base.TOKEN,)), [])

    def test_a_jsonrpc_error_that_quotes_the_token_in_capitals_does_not_put_it_in_the_tool_result_or_the_reason(self):
        self.assertEqual(self.answer_problems(self.echoing(base.TOKEN.upper()), self.ECHO, (base.TOKEN,)), [])

    # The token with the long s (U+017F) for its s, and with the Kelvin sign (U+212A) for its k. A case-insensitive match folds both to
    # the letter, and json.dumps writes both as a backslash-u escape, so a hide on the JSON text cannot read them (#660).
    LONG_S = base.TOKEN.replace("s", chr(0x17F))
    KELVIN = base.TOKEN.replace("k", chr(0x212A))
    # Every form of the token that the reason must not hold: as written, and as the JSON text writes it.
    FOLDED = (LONG_S, KELVIN, LONG_S.encode("ascii", "backslashreplace").decode(), KELVIN.encode("ascii", "backslashreplace").decode())

    def test_a_jsonrpc_error_that_quotes_the_token_with_a_long_s_does_not_put_it_in_the_tool_result_or_the_reason(self):
        self.assertEqual(self.answer_problems(self.echoing(self.LONG_S), self.ECHO, (base.TOKEN,) + self.FOLDED), [])

    def test_a_jsonrpc_error_that_quotes_the_token_with_a_kelvin_sign_does_not_put_it_in_the_tool_result_or_the_reason(self):
        self.assertEqual(self.answer_problems(self.echoing(self.KELVIN), self.ECHO, (base.TOKEN,) + self.FOLDED), [])

    def test_a_jsonrpc_error_that_quotes_the_token_in_a_key_and_a_list_does_not_put_it_in_the_tool_result_or_the_reason(self):
        # Short, as the message of the step is cut at 300 characters and the cases pin it whole.
        # "c" holds a dict straight under a dict key, as a list holds the dict under "b" (#677).
        error = {"code": 1, self.LONG_S: ["a " + self.KELVIN, {"b": self.LONG_S}], "c": {"d": self.LONG_S}}
        text = 'Lite refused the call: {"code": 1, "[hidden]": ["a [hidden]", {"b": "[hidden]"}], "c": {"d": "[hidden]"}}'
        self.assertEqual(self.answer_problems(self.failing_with(error), text, (base.TOKEN,) + self.FOLDED), [])

    # A token of digits is valid (read_token takes printable ASCII with no space or quote), and a Lite that quotes it as a JSON number
    # gives an int that hide_in_value leaves alone, so only the hide on the JSON text reaches it (#677). A token that holds `", "` or
    # `": "` is refused by read_token, so no run can split a token across two strings.
    NUMBER_TOKEN = "730951428613"

    def test_a_jsonrpc_error_that_quotes_the_token_as_a_json_number_does_not_put_it_in_the_tool_result_or_the_reason(self):
        error = {"code": -32000, "message": "bad header", "data": int(self.NUMBER_TOKEN)}
        text = 'Lite refused the call: {"code": -32000, "message": "bad header", "data": [hidden]}'
        self.assertEqual(self.answer_problems(self.failing_with(error), text, (self.NUMBER_TOKEN,), token=self.NUMBER_TOKEN), [])

    # Past the recursion limit of Python 3.10 (1000 frames, and two frames for each level of hide_in_value), and under that of json
    # on every version, so the reply parses and the hide is what would run out of stack.
    DEEP = 600
    DEEP_TEXT = "Lite refused the call: the error nests more than 50 levels, so it is not shown"

    def test_a_jsonrpc_error_nested_past_the_recursion_limit_is_a_refused_call_with_no_token_and_no_traceback(self):
        nested = base.TOKEN
        for _ in range(self.DEEP):
            nested = [nested]
        error = {"code": -32000, "message": "bad header", "data": nested}
        self.assertEqual(self.answer_problems(self.failing_with(error), self.DEEP_TEXT, (base.TOKEN, "Traceback", "RecursionError")), [])

    @staticmethod
    def chain(levels, leaf="x"):
        """A value of `levels` lists and dicts, one inside the other, with the string `leaf` inside the deepest. Built with a loop."""
        value = leaf
        for n in range(levels):
            value = [value] if n % 2 else {"k": value}
        return value

    def test_the_depth_check_counts_lists_and_dicts_as_the_levels_and_at_any_depth(self):
        # claude_cli.nested_deeper_than gives False at 50 and True at 51. The string in the deepest list is not a level.
        for levels, deeper in ((0, False), (1, False), (49, False), (50, False), (51, True), (52, True), (100000, True)):
            with self.subTest(levels=levels):
                self.assertEqual(replay_claude.nested_deeper_than(self.chain(levels), 50), deeper)
        self.assertEqual(replay_claude.nested_deeper_than("x", 50), False)
        self.assertEqual(replay_claude.nested_deeper_than({"a": [1, 2, {"b": None}], "c": 3}, 50), False)

    ECHO_RESULT = "bad header Bearer [hidden]"
    QUOTE_RESULT = "header seen: Bearer [hidden]"

    @staticmethod
    def quoting(text, is_error):
        """A Lite that answers a call with a tool result (not a JSON-RPC error) whose one text block is `text`, and with isError as given."""
        def on_call(h):
            result = {"content": [{"type": "text", "text": text}], "isError": is_error}
            return 200, {"Content-Type": "application/json"}, json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}).encode()

        return on_call

    def test_an_error_result_that_quotes_the_token_does_not_put_it_in_the_tool_result_or_the_reason(self):
        on_call = self.quoting("bad header Bearer " + base.TOKEN, True)
        self.assertEqual(self.answer_problems(on_call, self.ECHO_RESULT, (base.TOKEN,)), [])

    def test_an_error_result_that_quotes_the_token_in_capitals_does_not_put_it_in_the_tool_result_or_the_reason(self):
        on_call = self.quoting("bad header Bearer " + base.TOKEN.upper(), True)
        self.assertEqual(self.answer_problems(on_call, self.ECHO_RESULT, (base.TOKEN,)), [])

    def success_problems(self, on_call, text, hidden):
        """What goes wrong when the recorded Lite answers every call with a success text, as on_call(request) says. Each result of the
        tool data must be exactly `text`, and no word of `hidden` (in any letter case) may be in the output or the stream."""
        lite = Stand(self.forwarding(on_call))
        try:
            cli = self.child() if self.plant else InProcess()
            out = self.step("investigation-step", self.findings[ANSWER_B]["investigate"], cli, lite=lite)
        finally:
            lite.close()
        problems = []
        results = [(t["is_error"], t["result"]) for t in out["tool_data"]]
        if not results or any(r != (False, text) for r in results):
            problems.append(f"the tool data is {results}")
        for output in (json.dumps(out), cli.stream, cli.stderr):
            for word in hidden:
                if word.lower() in output.lower():
                    problems.append(f"the text holds {word}")
        return problems

    def test_a_success_text_that_quotes_the_token_does_not_put_it_in_the_tool_data(self):
        on_call = self.quoting("header seen: Bearer " + base.TOKEN, False)
        self.assertEqual(self.success_problems(on_call, self.QUOTE_RESULT, (base.TOKEN,)), [])

    def test_a_success_text_that_quotes_the_token_in_capitals_does_not_put_it_in_the_tool_data(self):
        on_call = self.quoting("header seen: Bearer " + base.TOKEN.upper(), False)
        self.assertEqual(self.success_problems(on_call, self.QUOTE_RESULT, (base.TOKEN,)), [])

    NOT_AN_OBJECT = "the answer is not a JSON-RPC object"
    RESULT_NOT_AN_OBJECT = "the result of the answer is not an object"

    def test_a_reply_that_is_an_empty_list_is_an_error_result_and_not_a_traceback(self):
        self.assertEqual(self.answer_problems(lambda h: (200, {"Content-Type": "application/json"}, b"[]"), self.NOT_AN_OBJECT), [])

    def test_a_reply_that_is_a_number_is_an_error_result_and_not_a_traceback(self):
        self.assertEqual(self.answer_problems(lambda h: (200, {"Content-Type": "application/json"}, b"5"), self.NOT_AN_OBJECT), [])

    def test_a_reply_that_is_a_string_is_an_error_result_and_not_a_traceback(self):
        self.assertEqual(self.answer_problems(lambda h: (200, {"Content-Type": "application/json"}, b'"x"'), self.NOT_AN_OBJECT), [])

    def test_a_reply_that_is_null_is_an_error_result_and_not_a_traceback(self):
        self.assertEqual(self.answer_problems(lambda h: (200, {"Content-Type": "application/json"}, b"null"), self.NOT_AN_OBJECT), [])

    def test_a_result_that_is_a_number_is_an_error_result_and_not_a_traceback(self):
        self.assertEqual(self.answer_problems(lambda h: (200, {"Content-Type": "application/json"}, b'{"result": 5}'),
                                              self.RESULT_NOT_AN_OBJECT), [])

    def test_a_result_that_is_a_list_is_an_error_result_and_not_a_traceback(self):
        self.assertEqual(self.answer_problems(lambda h: (200, {"Content-Type": "application/json"}, b'{"result": [1]}'),
                                              self.RESULT_NOT_AN_OBJECT), [])

    def test_a_reply_that_stops_after_the_headers_is_an_error_result_and_not_a_traceback(self):
        def cut_short(h):
            return None, None, b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{\"result\":"

        self.assertEqual(self.answer_problems(cut_short, self.NO_ANSWER + "IncompleteRead"), [])

    def test_a_reply_with_a_bad_status_line_is_an_error_result_and_not_a_traceback(self):
        self.assertEqual(self.answer_problems(lambda h: (None, None, b"NOT-HTTP 200 OK\r\n\r\n"), self.NO_ANSWER + "BadStatusLine"), [])

    def test_a_reply_of_deeply_nested_json_is_an_error_result_and_not_a_traceback(self):
        self.assertEqual(self.answer_problems(lambda h: (200, {"Content-Type": "application/json"}, b"[" * 100000),
                                              self.NO_ANSWER + "RecursionError"), [])

    def _settings(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "fix-test.json"
        path.write_text(json.dumps({"server": "test-instance", "database": "CopyDb", "copy_of": "StackOverflow2013",
                                    "approver_key_owner": "test.approver"}), encoding="utf-8")
        return str(path)

    def test_an_answer_file_that_the_replay_cannot_use_is_refused_with_its_name(self):
        def break_it(model):
            (model / "investigation-step" / f"{ANSWER_B}.json").write_text(json.dumps({"tool_calls": []}), encoding="utf-8")
            (model / "investigation-step" / f"{ANSWER_A}.json").write_text("{not json", encoding="utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            folder = self.answer_folder(tmp, break_it)
            for fid, text in ((ANSWER_B, "the recorded answer of investigation-step for finding blocking-lab-b in night "
                                         "lab-night-1 must be an object with a tool_calls list of {tool, arguments} and an "
                                         "answer object"),
                              (ANSWER_A, "the recorded answer of investigation-step for finding cpu_regression-lab-a in night "
                                         "lab-night-1 cannot be read as JSON")):
                with self.subTest(finding=fid):
                    cli = InProcess(folder)
                    out = self.step("investigation-step", self.findings[fid]["investigate"], cli)
                    self.assertEqual((out["status"], out["continue"], out["messages"]), ("error", False, [run_failed(cli)]))
                    self.assertEqual(cli.reason(), "replay_claude: " + text)

    def test_a_recorded_answer_whose_number_is_not_in_its_tool_data_fails_the_number_check(self):
        def wrong_number(model):
            path = model / "investigation-step" / f"{ANSWER_A}.json"
            doc = json.loads(path.read_text(encoding="utf-8"))
            summary = doc["answer"]["summary"]
            self.assertIn("to 1310.4 ms for each run", summary)
            doc["answer"]["summary"] = summary.replace("to 1310.4 ms for each run", "to 1410.4 ms for each run")
            path.write_text(json.dumps(doc), encoding="utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            out = self.step("investigation-step", self.findings[ANSWER_A]["investigate"],
                            InProcess(self.answer_folder(tmp, wrong_number)))
        self.assertEqual((out["status"], out["continue"], out["messages"]), ("ok", True, []))
        ci, nc = number_check(self.findings[ANSWER_A], out)
        self.assertEqual((ci["status"], ci["continue"]), ("ok", True))
        self.assertEqual((nc["status"], nc["continue"], [u["number"] for u in nc["unsupported"]]), ("ok", False, ["1410.4"]))

    def test_the_answer_is_the_recorded_answer_and_never_changed(self):
        cli = InProcess()
        out = self.step("investigation-step", self.findings[ANSWER_A]["investigate"], cli)
        self.assertEqual(out["result"], recorded("investigation-step", ANSWER_A)["answer"])
        self.assertEqual(cli.final()["structured_output"], recorded("investigation-step", ANSWER_A)["answer"])

    def test_an_input_for_another_window_gets_no_answer(self):
        doc = json.loads(json.dumps(self.findings[ANSWER_B]["investigate"]))
        doc["finding"].update(window_start="2026-01-15T18:00:00Z", window_end="2026-01-16T06:00:00Z")
        out = self.step("investigation-step", doc, InProcess())
        self.assertEqual((out["status"], out["continue"], out["result"]), ("error", False, None))
        self.assertTrue(out["messages"][0].startswith("the result does not repeat the input"), out["messages"])

    def test_an_argument_that_the_runner_does_not_give_the_cli_today_is_refused(self):
        with unittest.mock.patch.object(sys, "stderr", io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                replay_claude.run(["-p", "--output-format", "stream-json", "--mcp-config", "{}", "--system-prompt-file",
                                   str(INVESTIGATION / "prompt.md"), "--a-flag-of-a-later-cli"], "{}", {}, io.StringIO(),
                                  io.StringIO())
        self.assertEqual(caught.exception.code, 2)


class Plants(unittest.TestCase):
    """Each rule of replay_claude.py has a defective copy here, and the case that guards the rule must fail on it. The same
    case passes on the unchanged replay in RulesOfTheReplay."""

    @classmethod
    def setUpClass(cls):
        cls.lite = base.Running()
        cls.findings = {f["id"]: f for f in night_findings()["findings"]}

    @classmethod
    def tearDownClass(cls):
        cls.lite.close()

    def caught(self, method, plant=None):
        """True when the case fails or errors with the plant in place (the patches of the caller are active). `plant` is an
        (old, new) pair of source text for a case that runs the replay as a process: that process runs the edited source."""
        case = RulesOfTheReplay(method)
        case.lite = self.lite
        case.findings = self.findings
        case.plant = plant
        result = unittest.TestResult()
        with unittest.mock.patch.object(sys, "stderr", io.StringIO()):
            case.run(result)
        return not result.wasSuccessful()

    def test_a_replay_that_answers_for_a_finding_with_no_recorded_answer_fails_its_two_cases(self):
        real = replay_claude.load_answer

        def lenient(night, component, finding_id):
            try:
                return real(night, component, finding_id)
            except replay_claude.Refused:
                return {"tool_calls": [], "answer": {}}

        with unittest.mock.patch.object(replay_claude, "load_answer", lenient):
            for method in ("test_a_finding_with_no_recorded_answer_is_an_error_result_that_names_the_component_and_the_finding",
                           "test_the_night_comes_from_the_environment_and_a_night_with_no_answers_gives_the_error"):
                with self.subTest(case=method):
                    self.assertTrue(self.caught(method), "the case passed on the plant")

    def test_a_replay_that_ignores_the_night_of_the_environment_fails_its_case(self):
        real = replay_claude.run

        def ignores(argv, prompt, environ, out, err):
            return real(argv, prompt, {k: v for k, v in environ.items() if k != replay_claude.NIGHT_ENV}, out, err)

        with unittest.mock.patch.object(replay_claude, "run", ignores):
            self.assertTrue(self.caught("test_the_night_comes_from_the_environment_and_a_night_with_no_answers_gives_the_error"))

    def test_a_replay_that_accepts_any_name_as_a_file_name_fails_its_case(self):
        with unittest.mock.patch.object(replay_claude, "SAFE_NAME", re.compile(r".*")):
            self.assertTrue(self.caught("test_a_finding_id_that_is_a_path_finds_no_answer"))

    def test_a_replay_that_takes_dots_as_a_name_fails_its_case(self):
        with unittest.mock.patch.object(replay_claude, "plain_name", lambda text: replay_claude.SAFE_NAME.fullmatch(text) is not None):
            self.assertTrue(self.caught("test_a_name_of_dots_is_not_a_name_for_the_night_the_component_or_the_finding"))

    def test_a_replay_that_writes_an_error_as_a_result_text_fails_its_cases(self):
        real = replay_claude.emit

        def old_shape(out, event):
            if event.get("type") == "result" and "errors" in event:
                event = {**{k: v for k, v in event.items() if k != "errors"}, "result": event["errors"][0]}
            real(out, event)

        with unittest.mock.patch.object(replay_claude, "emit", old_shape):
            for method in ("test_a_finding_with_no_recorded_answer_is_an_error_result_that_names_the_component_and_the_finding",
                           "test_the_night_comes_from_the_environment_and_a_night_with_no_answers_gives_the_error"):
                with self.subTest(case=method):
                    self.assertTrue(self.caught(method), "the case passed on the plant")

    def test_a_replay_that_answers_a_call_from_the_answer_and_not_from_lite_fails_the_cases_of_the_tool_data(self):
        real = replay_claude.load_answer
        held = {}

        def remember(night, component, finding_id):
            held["doc"] = real(night, component, finding_id)
            return held["doc"]

        def from_the_answer(url, token, tool, arguments):
            # A result that holds every number of the write-up, so the numbers are always "in the tool data".
            numbers = re.findall(r"\d+(?:\.\d+)?", json.dumps(held["doc"]["answer"]))
            return json.dumps({"server": arguments["server_name"], "numbers": [float(n) for n in numbers]}), False

        with unittest.mock.patch.object(replay_claude, "load_answer", remember), \
                unittest.mock.patch.object(replay_claude, "call_lite", from_the_answer):
            for method in ("test_a_recorded_call_is_made_against_lite_and_reaches_tool_data_as_the_cli_gives_it",
                           "test_a_recorded_answer_whose_number_is_not_in_its_tool_data_fails_the_number_check"):
                with self.subTest(case=method):
                    self.assertTrue(self.caught(method), "the case passed on the plant")

    def test_a_replay_that_goes_on_after_an_error_result_of_lite_fails_its_case(self):
        real = replay_claude.call_lite

        def goes_on(url, token, tool, arguments):
            text, _ = real(url, token, tool, arguments)
            return text, False

        with unittest.mock.patch.object(replay_claude, "call_lite", goes_on):
            self.assertTrue(self.caught("test_a_recorded_call_that_the_night_has_no_recording_for_gives_isError_in_the_stream_and_no_ok"))

    def test_a_replay_that_makes_a_call_off_the_allow_list_fails_its_case(self):
        real = replay_claude.run

        def allows_all(argv, prompt, environ, out, err):
            every = ",".join("mcp__lite__" + t["name"] for t in base.lite_replay.load_tools())
            wide = list(argv)
            wide[wide.index("--allowedTools") + 1] = every
            return real(wide, prompt, environ, out, err)

        with unittest.mock.patch.object(replay_claude, "run", allows_all):
            self.assertTrue(self.caught("test_a_recorded_call_of_a_tool_that_is_not_on_the_allow_list_is_refused"))

    def test_a_replay_that_gives_variants_for_another_query_text_fails_its_case(self):
        """The guard is one comparison in run(). The plant takes the original_sql out of the input before run() looks at it,
        so the answer is given for any text."""
        real = replay_claude.input_doc

        def without_text(prompt):
            doc = real(prompt)
            doc.pop("original_sql", None)
            return doc

        with unittest.mock.patch.object(replay_claude, "input_doc", without_text):
            self.assertTrue(self.caught("test_the_variants_of_an_answer_are_given_only_for_the_query_text_they_were_written_for"))

    def test_a_replay_that_changes_the_answer_fails_its_case(self):
        real = replay_claude.load_answer

        def drops_the_fix(night, component, finding_id):
            doc = real(night, component, finding_id)
            answer = {k: v for k, v in doc["answer"].items() if k != "proposed_fix"}
            return {**doc, "answer": answer}

        with unittest.mock.patch.object(replay_claude, "load_answer", drops_the_fix):
            self.assertTrue(self.caught("test_the_answer_is_the_recorded_answer_and_never_changed"))

    def test_a_replay_that_skips_a_file_it_cannot_use_fails_its_case(self):
        real = replay_claude.load_answer

        def lenient(night, component, finding_id):
            try:
                return real(night, component, finding_id)
            except replay_claude.Refused as e:
                if "cannot be read" in str(e) or "must be an object" in str(e):
                    return {"tool_calls": [], "answer": {}}
                raise

        with unittest.mock.patch.object(replay_claude, "load_answer", lenient):
            self.assertTrue(self.caught("test_an_answer_file_that_the_replay_cannot_use_is_refused_with_its_name"))

    def test_a_replay_that_ignores_arguments_it_does_not_know_fails_its_case(self):
        real = replay_claude.parser

        def lenient():
            p = real()
            p.parse_args = lambda argv: p.parse_known_args(argv)[0]
            return p

        with unittest.mock.patch.object(replay_claude, "parser", lenient):
            self.assertTrue(self.caught("test_an_argument_that_the_runner_does_not_give_the_cli_today_is_refused"))

    def test_a_replay_that_calls_lite_with_the_default_opener_fails_the_cases_of_redirect(self):
        # The plant puts urllib's own opener back. A 307 and a 308 are not in the list: urllib refuses them for a POST itself.
        with unittest.mock.patch.object(replay_claude, "OPENER", PlainOpener):
            for method in ("test_a_301_from_lite_is_not_followed_and_the_token_goes_nowhere_else",
                           "test_a_302_from_lite_is_not_followed_and_the_token_goes_nowhere_else",
                           "test_a_303_from_lite_is_not_followed_and_the_token_goes_nowhere_else"):
                with self.subTest(case=method):
                    self.assertTrue(self.caught(method), "the case passed on the plant")

    # The proxy plants edit the line that builds OPENER, which the replay reads when it is imported, so they run the replay as a
    # process with the edited source. The module-level opener is the shape that a later edit is most likely to break (PR 642).
    OPENER_LINE = "urllib.request.build_opener(urllib.request.ProxyHandler({}), FollowNoRedirect)"

    def test_a_replay_whose_opener_has_no_empty_proxy_handler_fails_the_proxy_case(self):
        self.assertTrue(self.caught("test_the_call_to_lite_goes_through_no_proxy_of_the_environment",
                                    (self.OPENER_LINE, "urllib.request.build_opener(FollowNoRedirect)")))

    def test_a_replay_whose_opener_is_the_default_one_fails_the_proxy_case(self):
        self.assertTrue(self.caught("test_the_call_to_lite_goes_through_no_proxy_of_the_environment",
                                    (self.OPENER_LINE, "urllib.request.build_opener()")))

    def test_a_replay_that_calls_lite_through_urlopen_fails_the_proxy_case(self):
        self.assertTrue(self.caught("test_the_call_to_lite_goes_through_no_proxy_of_the_environment",
                                    ("OPENER.open(", "urllib.request.urlopen(")))

    def test_the_proxy_case_passes_when_the_plant_changes_nothing(self):
        # The control of the three plants above: the same process with an edit that changes no behavior must pass.
        self.assertFalse(self.caught("test_the_call_to_lite_goes_through_no_proxy_of_the_environment", (self.OPENER_LINE, self.OPENER_LINE)))

    CATCH = "(OSError, ValueError, http.client.HTTPException, RecursionError)"

    def test_a_replay_that_does_not_catch_an_http_exception_fails_the_cases_of_a_cut_reply_and_a_bad_status_line(self):
        plant = (self.CATCH, "(OSError, ValueError, RecursionError)")
        for method in ("test_a_reply_that_stops_after_the_headers_is_an_error_result_and_not_a_traceback",
                       "test_a_reply_with_a_bad_status_line_is_an_error_result_and_not_a_traceback"):
            with self.subTest(case=method):
                self.assertTrue(self.caught(method, plant), "the case passed on the plant")

    def test_a_replay_that_does_not_catch_a_recursion_error_fails_the_case_of_nested_json(self):
        self.assertTrue(self.caught("test_a_reply_of_deeply_nested_json_is_an_error_result_and_not_a_traceback",
                                    (self.CATCH, "(OSError, ValueError, http.client.HTTPException)")))

    def test_a_replay_that_does_not_hide_the_token_fails_the_cases_of_a_quoting_error(self):
        plant = ("hide_token(json.dumps(hide_in_value(reply['error'], token)), token)[:200]", "json.dumps(reply['error'])[:200]")
        for method in ("test_a_jsonrpc_error_that_quotes_the_token_does_not_put_it_in_the_tool_result_or_the_reason",
                       "test_a_jsonrpc_error_that_quotes_the_token_in_capitals_does_not_put_it_in_the_tool_result_or_the_reason"):
            with self.subTest(case=method):
                self.assertTrue(self.caught(method, plant), "the case passed on the plant")

    LONG_S_CASE = "test_a_jsonrpc_error_that_quotes_the_token_with_a_long_s_does_not_put_it_in_the_tool_result_or_the_reason"
    KELVIN_CASE = "test_a_jsonrpc_error_that_quotes_the_token_with_a_kelvin_sign_does_not_put_it_in_the_tool_result_or_the_reason"
    KEY_CASE = "test_a_jsonrpc_error_that_quotes_the_token_in_a_key_and_a_list_does_not_put_it_in_the_tool_result_or_the_reason"

    def test_a_replay_that_hides_the_token_only_after_the_json_step_fails_the_cases_of_a_folded_letter(self):
        # The plant of #660: the hide is back on the JSON text only, where a long s or a Kelvin sign is already a backslash-u escape.
        plant = ("hide_token(json.dumps(hide_in_value(reply['error'], token)), token)[:200]", "hide_token(json.dumps(reply['error']), token)[:200]")
        for method in (self.LONG_S_CASE, self.KELVIN_CASE, self.KEY_CASE):
            with self.subTest(case=method):
                self.assertTrue(self.caught(method, plant), "the case passed on the plant")

    def test_a_replay_that_hides_the_token_in_the_values_of_an_error_only_fails_the_case_of_a_key(self):
        plant = ("{hide_token(k, token): hide_in_value(v, token)", "{k: hide_in_value(v, token)")
        self.assertTrue(self.caught(self.KEY_CASE, plant))

    NUMBER_CASE = "test_a_jsonrpc_error_that_quotes_the_token_as_a_json_number_does_not_put_it_in_the_tool_result_or_the_reason"
    DEEP_CASE = "test_a_jsonrpc_error_nested_past_the_recursion_limit_is_a_refused_call_with_no_token_and_no_traceback"

    def test_a_replay_that_does_not_hide_the_token_on_the_json_text_fails_the_case_of_a_number(self):
        # The plant of #677: the decoded strings are hidden and the JSON text is not, so a token that is a JSON number stays.
        plant = ("hide_token(json.dumps(hide_in_value(reply['error'], token)), token)[:200]", "json.dumps(hide_in_value(reply['error'], token))[:200]")
        self.assertTrue(self.caught(self.NUMBER_CASE, plant))

    def test_a_replay_that_does_not_refuse_a_deep_error_fails_the_case_of_an_error_nested_past_the_limit(self):
        # The plant of #677: no depth check, so hide_in_value recurses into the error (a RecursionError on 3.10 and 3.11, and a cut of
        # the JSON text on 3.12 and 3.13, and neither is the refusal that the case pins).
        plant = ("if nested_deeper_than(reply[\"error\"], ERROR_DEPTH):", "if False:")
        self.assertTrue(self.caught(self.DEEP_CASE, plant))

    DEPTH_CASE = "test_the_depth_check_counts_lists_and_dicts_as_the_levels_and_at_any_depth"

    @staticmethod
    def counting(rounds):
        """The depth check with its loop run `rounds(limit)` times: the plant of a count that is one too many or one too few."""
        def count(value, limit):
            level = [value] if isinstance(value, (dict, list)) else []
            for _ in range(rounds(limit)):
                children = [c for item in level for c in (item.values() if isinstance(item, dict) else item)]
                level = [c for c in children if isinstance(c, (dict, list))]
                if not level:
                    return False
            return True

        return count

    @staticmethod
    def recursing(value, limit):
        """The plant of a depth check that recurses, as hide_in_value does: it runs out of stack on the chain of 100000 levels."""
        def depth(v):
            if not isinstance(v, (dict, list)):
                return 0
            return 1 + max((depth(c) for c in (v.values() if isinstance(v, dict) else v)), default=0)

        return depth(value) > limit

    def test_a_depth_check_that_counts_one_level_too_many_or_too_few_or_recurses_fails_its_case(self):
        for name, plant in (("one level too many", self.counting(lambda limit: limit + 1)),
                            ("one level too few", self.counting(lambda limit: limit - 1)),
                            ("a recursive count", self.recursing)):
            with self.subTest(plant=name):
                with unittest.mock.patch.object(replay_claude, "nested_deeper_than", plant):
                    self.assertTrue(self.caught(self.DEPTH_CASE), "the case passed on the plant")
        # The control: the same loop with the right count passes, so the case fails on the count and not on the plant's shape.
        with unittest.mock.patch.object(replay_claude, "nested_deeper_than", self.counting(lambda limit: limit)):
            self.assertFalse(self.caught(self.DEPTH_CASE), "the case failed on the right count")

    def test_a_replay_that_leaves_a_dict_under_a_dict_key_as_it_is_fails_the_case_of_a_key_and_a_list(self):
        plant = ("{hide_token(k, token): hide_in_value(v, token)", "{hide_token(k, token): (v if isinstance(v, dict) else hide_in_value(v, token))")
        self.assertTrue(self.caught(self.KEY_CASE, plant))

    def test_a_replay_that_does_not_hide_the_token_of_a_tool_result_fails_the_cases_of_a_quoting_result(self):
        plant = ("hide_token(texts[0], token), bool(", "texts[0], bool(")
        for method in ("test_an_error_result_that_quotes_the_token_does_not_put_it_in_the_tool_result_or_the_reason",
                       "test_an_error_result_that_quotes_the_token_in_capitals_does_not_put_it_in_the_tool_result_or_the_reason",
                       "test_a_success_text_that_quotes_the_token_does_not_put_it_in_the_tool_data",
                       "test_a_success_text_that_quotes_the_token_in_capitals_does_not_put_it_in_the_tool_data"):
            with self.subTest(case=method):
                self.assertTrue(self.caught(method, plant), "the case passed on the plant")

    def test_a_replay_that_does_not_check_that_the_reply_is_an_object_fails_the_cases_of_a_reply_that_is_not(self):
        plant = ("if not isinstance(reply, dict):", "if False:")
        for method in ("test_a_reply_that_is_an_empty_list_is_an_error_result_and_not_a_traceback",
                       "test_a_reply_that_is_a_number_is_an_error_result_and_not_a_traceback",
                       "test_a_reply_that_is_a_string_is_an_error_result_and_not_a_traceback",
                       "test_a_reply_that_is_null_is_an_error_result_and_not_a_traceback"):
            with self.subTest(case=method):
                self.assertTrue(self.caught(method, plant), "the case passed on the plant")

    def test_a_replay_that_does_not_check_that_the_result_is_an_object_fails_the_cases_of_a_result_that_is_not(self):
        plant = ("if not isinstance(result, dict):", "if False:")
        for method in ("test_a_result_that_is_a_number_is_an_error_result_and_not_a_traceback",
                       "test_a_result_that_is_a_list_is_an_error_result_and_not_a_traceback"):
            with self.subTest(case=method):
                self.assertTrue(self.caught(method, plant), "the case passed on the plant")

    def test_a_replay_that_hides_the_token_in_its_own_letter_case_only_fails_the_case_of_capitals(self):
        plant = ("flags=re.IGNORECASE", "flags=0")
        self.assertTrue(self.caught("test_a_jsonrpc_error_that_quotes_the_token_in_capitals_does_not_put_it_in_the_tool_result_or_the_reason", plant))
        self.assertFalse(self.caught("test_a_jsonrpc_error_that_quotes_the_token_does_not_put_it_in_the_tool_result_or_the_reason", plant),
                         "the case of the token's own letter case fails with the plant, so the capitals case adds nothing")


if __name__ == "__main__":
    unittest.main()
