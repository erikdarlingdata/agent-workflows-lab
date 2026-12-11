"""Test of the Windmill wiring of the morning check: push.py, the timed checks of hide and the TLS cases. One of the files of the flow test (#720), which share flow_support.py.

    python engines/windmill/tests/test_morning_check_flow_push.py

The checks, the fake servers and the data are in flow_support.py. Windmill is not started. Standard library only,
and the cases that run Node.js are skipped without node.
"""

import ast
import copy
import io
import json
import os
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import flow_support
from flow_support import (
    FLOW_DIR,
    FLOW_TEST_PREFIX,
    FakeServer,
    HERE,
    HIDDEN,
    LoopbackServer,
    LoopbackTcp,
    NO_CTRL_C,
    NO_PROXY,
    PLAIN_TEXT,
    ROOT,
    STAND_INS,
    TIMED_HIDE,
    TOKEN_IN_ERROR,
    WINDMILL,
    alert_problems,
    answer_problems,
    connection_problems,
    context_problems,
    echo_problems,
    escape_run_problems,
    family_problems,
    forms_684_problems,
    hide_problems,
    interrupted_read_problems,
    kinds_problems,
    load,
    long_run_problems,
    lookup_problems,
    no_answer_problems,
    opener_problems,
    pair_problems,
    plain_text_problems,
    planted_push,
    proxy_problems,
    read_both_problems,
    read_error_problems,
    redirect_problems,
    one_flow_path_problems,
    refused_flow_name_problems,
    refused_read_problems,
    refused_workflow_file_problems,
    secret_problems,
    ssl_line,
    time_problems,
    timed_problems,
    tls_handshake,
    tls_lines,
    two_workflow_files_problems,
    windows_stop_problems,
)


def flow_test_files():
    return sorted(HERE.glob(FLOW_TEST_PREFIX + "*.py")) + [HERE / "flow_support.py"]


def name_problems(source):
    """What goes wrong when a file of tests gives one name to two functions or classes at its top level (#570): the
    second def binds the name again, so a later call by that name gets the second one. One line for each such name."""
    names = [node.name for node in ast.parse(source).body if isinstance(node, (ast.FunctionDef, ast.ClassDef))]
    return [f"{name} is defined {names.count(name)} times" for name in sorted(set(names)) if names.count(name) > 1]


def timed_stop_problems(push):
    """What goes wrong with the stop of timed_problems, which must be a bound on CPU time. A busy box, such as a runner of
    CI, can make a process wait for a CPU for longer than it runs. Two planted copies of push.py, with a stop of 1 s. In
    the first, the first hide() waits 2 s, which is wall time and no CPU time: the process must not stop. In the second,
    hide() runs with no end: the process must stop after 1 s of CPU time, and name the echo. With a stop of 5 s and 1 s
    of CPU time in all, it must stop after the 1 s."""
    first = "        secrets = sorted({secret for secret in self.hidden if secret}, key=len, reverse=True)\n"
    waits = planted_push(first, '        if not hasattr(Api, "waited"):\n            Api.waited = True\n            time.sleep(2)\n' + first)
    runs = planted_push(first, "        while True:\n            pass\n" + first)
    echoes = [["an echo of the value", "value-for-the-stop", "value-for-the-stop", HIDDEN]]
    problems = [f"a hide() that waits 2 s: {problem}" for problem in timed_problems(waits, echoes, stop=1)]
    stopped = timed_problems(runs, echoes, stop=1)
    if stopped != ["an echo of the value: did not end in 1 s of CPU time, so the process stopped"]:
        problems.append(f"a hide() with no end gives {stopped}")
    stopped = timed_problems(runs, echoes, stop=5, spent=1)
    if stopped != ["an echo of the value: did not end before the process ran 1 s of CPU time in all, so it stopped"]:
        problems.append(f"a hide() with no end and 1 s in all gives {stopped}")
    return problems


# What README.md says of it.
REFUSAL_README = ("A server can cut or stall after the status line of a refusal, so that its body cannot be read. That gives "
                  "the line of no answer too, with no traceback and without the reason phrase (#536). A Ctrl-C while "
                  "`push.py` waits for such a body gives the traceback of the `KeyboardInterrupt` only, without the reason "
                  "phrase.")


def sent_in_clear_after_the_handshake(second_connection):
    """A plant of field-1's round 1 on PR 540, as a patch of the handshake. When the handshake fails, the plant sends in
    clear the header with the token on the same connection, or with second_connection a request line with no token on a
    second connection to the server. Then it raises the error of the handshake."""
    real = ssl.SSLSocket.do_handshake

    def do_handshake(sock, *args, **kwargs):
        try:
            return real(sock, *args, **kwargs)
        except OSError:
            if second_connection:
                with socket.create_connection(sock.getpeername(), timeout=5) as other:
                    other.sendall(b"GET /api/w/lab/folders/exists/lab HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            else:
                # The send and the reads of socket.socket, past the TLS of the SSLSocket. The plant reads the answer to its
                # end, so that the close sends a FIN after the token. A close with bytes not read sends a reset, and then
                # the server missed the token in 2 of 90 runs.
                socket.socket.sendall(sock, b"Authorization: Bearer " + TOKEN_IN_ERROR.encode("ascii") + b"\r\n")
                while socket.socket.recv(sock, 65536):
                    pass
            raise
    return mock.patch.object(ssl.SSLSocket, "do_handshake", do_handshake)


def self_signed(folder):
    """A certificate for 127.0.0.1 and its key, which openssl makes in folder. None when openssl is missing or fails."""
    crt, key = Path(folder) / "server.pem", Path(folder) / "server.key"
    if shutil.which("openssl") is None:
        return None
    made = subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                           "-keyout", str(key), "-out", str(crt), "-days", "2", "-subj", "/CN=lab-test",
                           "-addext", "subjectAltName=IP:127.0.0.1"], capture_output=True)
    return (str(crt), str(key)) if made.returncode == 0 and crt.exists() and key.exists() else None


def certificate_problems(push, chain, folder):
    """What goes wrong in the line of no answer for a TLS server on the loopback address with a self-signed certificate
    (#437). The push must answer 1 with the line that names SSLCertVerificationError and CERTIFICATE_VERIFY_FAILED, as
    _ssl raises it. So must a push whose CA store, as OpenSSL reads it from SSL_CERT_FILE, is a file that is not a
    certificate or a file that is missing: OpenSSL loads no certificate from it, and raises nothing until the check."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*chain)
    not_a_certificate = Path(folder) / "not-a-certificate.pem"
    not_a_certificate.write_text("not a certificate\n", encoding="utf-8")
    empty = Path(folder) / "empty"
    empty.mkdir()
    want = "GET /w/lab/folders/exists/lab got no answer from the instance: SSLCertVerificationError (CERTIFICATE_VERIFY_FAILED)\n"
    server, problems = LoopbackTcp(tls_handshake(context)), []
    try:
        for name, env in (("a self-signed certificate", None),
                          ("a CA store that is not a certificate", {"SSL_CERT_FILE": str(not_a_certificate),
                                                                    "SSL_CERT_DIR": str(empty)}),
                          ("a CA store that is missing", {"SSL_CERT_FILE": str(Path(folder) / "missing.pem"),
                                                          "SSL_CERT_DIR": str(empty)})):
            code, text, errors, failed = tls_lines(push, server.url, env)
            if code != 1 or text != want or ssl_line(failed)[0] != want:
                problems.append(f"{name}: answered {code} and printed {ascii(text)}, and must answer 1 with {ascii(want)}")
            if "Traceback" in errors or TOKEN_IN_ERROR in text + errors:
                problems.append(f"{name}: printed a traceback or the token")
    finally:
        server.close()
    return problems


class Push(unittest.TestCase):
    def setUp(self):
        self.push = load(WINDMILL / "push.py", "push")
        patcher = mock.patch.dict(os.environ, NO_PROXY)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_dry_run_lists_the_flow_and_the_schedule_and_needs_no_instance(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"WINDMILL_URL": "", "WINDMILL_TOKEN": ""}):
            self.assertEqual(self.push.main(["push", "--dry-run"], out), 0)
        self.assertIn("flow     f/lab/morning_check", out.getvalue())
        self.assertIn("flow     f/lab/oncall", out.getvalue())
        self.assertIn("schedule f/lab/morning_check_daily (new: enabled False)", out.getvalue())
        self.assertIn("schedule f/lab/change_review_hourly (new: enabled False)", out.getvalue())
        self.assertEqual(out.getvalue().count("schedule "), 2)

    def one_file_schedule_problems(self):
        """What goes wrong when `push --workflow <file>` does not send the schedule of that file's flow alone (#147 part 9b). A
        schedule of another flow would point Windmill at a flow that this push did not make, and it gets one line."""
        problems = []
        for name, sent in (("morning-check.json", ["f/lab/morning_check_daily"]),
                           ("change-review.json", ["f/lab/change_review_hourly"]), ("oncall.json", [])):
            calls = []

            def answer(h, path, body):
                calls.append(path)
                return 200, b"false" if "/exists/" in path else b"\"ok\"", "application/json"
            server = FakeServer(answer)
            out = io.StringIO()
            env = {"WINDMILL_URL": server.url, "WINDMILL_WORKSPACE": "lab", "WINDMILL_TOKEN": "test-token-never-printed"}
            try:
                with mock.patch.dict(os.environ, env), mock.patch.object(self.push.time, "sleep"):
                    code = self.push.main(["push", "--workflow", str(ROOT / "workflows" / name)], out)
            finally:
                server.close()
            prefix = "/api/w/lab/schedules/exists/"
            touched = [p[len(prefix):] for p in calls if p.startswith(prefix)]
            if code != 0 or touched != sent:
                problems.append(f"{name}: answered {code} and sent the schedules {touched}, must send {sent}")
            for other in {"f/lab/morning_check_daily", "f/lab/change_review_hourly"} - set(sent):
                if f"schedule {other} not pushed: its flow " not in out.getvalue():
                    problems.append(f"{name}: no line says that {other} was not pushed")
        return problems

    def test_a_push_of_one_workflow_file_sends_only_the_schedule_of_its_flow(self):
        self.assertEqual(self.one_file_schedule_problems(), [])
        # The plant: the push sends every schedule file again, as it did before #147 part 9b.
        with mock.patch.object(self.push, "schedules_of", lambda paths, out: self.push.schedules()):
            self.assertNotEqual(self.one_file_schedule_problems(), [])

    def test_a_push_needs_the_three_settings(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"WINDMILL_URL": "", "WINDMILL_WORKSPACE": "", "WINDMILL_TOKEN": ""}):
            self.assertEqual(self.push.main(["push"], out), 2)
        self.assertIn("WINDMILL_URL", out.getvalue())

    def test_every_inline_file_is_put_in_its_place_and_a_file_outside_the_folder_is_refused(self):
        flows = dict(self.push.flows())
        self.assertIn("f/lab/oncall", flows)
        for path in flows:
            self.assertNotIn("!inline ", json.dumps(flows[path]), path)
        self.assertIn("def main(step: str", json.dumps(flows["f/lab/morning_check"]))
        with self.assertRaises(self.push.ApiError):
            self.push.resolve_inline({"content": "!inline ../push.py"}, FLOW_DIR)

    def test_a_push_creates_the_flow_and_a_switched_off_schedule_and_never_prints_the_token(self):
        calls = []

        def answer(h, path, body):
            calls.append((h.command, path, json.loads(body) if body else None, h.headers.get("Authorization")))
            return 200, b"false" if "/exists/" in path else b"\"ok\"", "application/json"
        server = FakeServer(answer)
        self.addCleanup(server.close)
        out = io.StringIO()
        env = {"WINDMILL_URL": server.url, "WINDMILL_WORKSPACE": "lab", "WINDMILL_TOKEN": "test-token-never-printed"}
        with mock.patch.dict(os.environ, env), mock.patch.object(self.push.time, "sleep"):
            self.assertEqual(self.push.main(["push"], out), 0)
        self.assertNotIn("test-token-never-printed", out.getvalue())
        self.assertTrue(all(auth == "Bearer test-token-never-printed" for _, _, _, auth in calls))
        paths = [p for _, p, _, _ in calls]
        self.assertIn("/api/w/lab/flows/create", paths)
        create = next(b for _, p, b, _ in calls if p == "/api/w/lab/schedules/create")
        self.assertIs(create["enabled"], False)
        self.assertEqual(next(b for _, p, b, _ in calls if p.startswith("/api/w/lab/schedules/setenabled/")), {"enabled": False})

    def workflow_push(self, doc, *flags):
        """Push of a workflow file made from doc to a fake instance. Returns the exit code, the printed text and the calls."""
        calls = []

        def answer(h, path, body):
            calls.append((h.command, path))
            return 200, b"false" if "/exists/" in path else b"\"ok\"", "application/json"
        server = FakeServer(answer)
        self.addCleanup(server.close)
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        path = Path(folder) / "workflow.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        out = io.StringIO()
        env = {"WINDMILL_URL": server.url, "WINDMILL_WORKSPACE": "lab", "WINDMILL_TOKEN": "test-token-never-printed"}
        with mock.patch.dict(os.environ, env), mock.patch.object(self.push.time, "sleep"):
            code = self.push.main(["push", "--workflow", str(path), *flags], out)
        return code, out.getvalue(), calls

    def refused_workflow_docs(self):
        """(case, file) for a file the checker refuses and a file the builder refuses."""
        base = json.loads((ROOT / "workflows" / "morning-check.json").read_text(encoding="utf-8"))
        checker = copy.deepcopy(base)
        checker["ledger"]["not_a_key"] = "window.output.run_key"
        builder = copy.deepcopy(base)
        next(e for e in builder["parts"] if e["id"] == "window")["in"]["a-b"] = "$run.rerun"
        return (("checker", checker, "refused by check_workflow.py"), ("builder", builder, "cannot be built"))

    def test_push_says_which_check_refused_a_workflow_file_and_prints_no_flow_for_it(self):
        # #223: push.py takes the verdict of check_workflow.py as its own. Without the refusal a file with a key that the
        # checker names builds, and --print gives a flow for it.
        for case, doc, said in self.refused_workflow_docs()[:1]:
            with self.subTest(case=case):
                code, text, calls = self.workflow_push(doc, "--print")
                self.assertEqual(code, 1, text[:300])
                self.assertIn(said, text)
                self.assertIn("ledger.not_a_key", text)
                self.assertNotIn('"modules"', text)
                self.assertEqual(calls, [])

    def test_the_builder_refuses_an_input_key_that_is_not_a_plain_name_and_push_says_so_without_a_traceback(self):
        # #223: the checker lets such a key through, so only the name check of the builder stops it. A key such as a-b would
        # reach the flow as a-b: ..., which is no object key in JavaScript.
        for key in ("a-b", "a b", "\u00e9", "1a"):
            with self.subTest(key=key):
                base = json.loads((ROOT / "workflows" / "morning-check.json").read_text(encoding="utf-8"))
                next(e for e in base["parts"] if e["id"] == "window")["in"][key] = "$run.rerun"
                code, text, _ = self.workflow_push(base, "--print")
                self.assertEqual(code, 1, text[:300])
                self.assertIn("plain name", text)
                self.assertNotIn("Traceback", text)

    def test_a_workflow_file_that_is_refused_makes_no_call_to_windmill(self):
        # #223: push built the flows after ensure_folder, so a refused file still looked up (and could create) the folder.
        for case, doc, said in self.refused_workflow_docs():
            with self.subTest(case=case):
                code, text, calls = self.workflow_push(doc)
                self.assertEqual(code, 1, text[:300])
                self.assertIn(said, text)
                self.assertEqual(calls, [])

    def test_a_workflow_file_that_builds_is_pushed_after_the_folder_is_looked_up(self):
        base = json.loads((ROOT / "workflows" / "morning-check.json").read_text(encoding="utf-8"))
        code, text, calls = self.workflow_push(base)
        self.assertEqual(code, 0, text[:300])
        self.assertEqual(calls[0], ("GET", "/api/w/lab/folders/exists/lab"))
        self.assertIn(("POST", "/api/w/lab/flows/create"), calls)

    def test_the_push_pushes_every_file_of_workflows_and_the_schedule_files_only(self):
        # #148 part 9: a folder of two files gives two flows, and the schedule of the morning
        # check only. The on-call flow is new to Windmill and gets no schedule. The plants are in PUSH_PLANTS.
        self.assertEqual(two_workflow_files_problems(self.push), [])

    def test_a_file_of_workflows_that_the_checker_refuses_stops_the_push_with_its_reason_before_a_call(self):
        self.assertEqual(refused_workflow_file_problems(self.push), [])

    def test_a_workflow_key_that_is_not_a_plain_flow_name_stops_the_push_before_a_call(self):
        # A review of PR 268: the name goes into the request path as it is. The plants are in PUSH_PLANTS.
        self.assertEqual(refused_flow_name_problems(self.push), [])

    def test_two_files_that_give_one_flow_path_stop_the_push_before_a_call(self):
        # A review of PR 268: the second file would send flows/update over the first. The plant is in PUSH_PLANTS.
        self.assertEqual(one_flow_path_problems(self.push), [])

    def push_over_a_schedule(self, get_status, get_body, schedules=None, update_status=200):
        """Push over a schedule that is already there, the `schedules/get` answering get_status and get_body, and the
        `schedules/update` answering update_status. Returns the exit code, the calls as (path, body), the printed text and
        the token."""
        calls = []
        token = "test-token-never-printed"

        def answer(h, path, body):
            calls.append((path, json.loads(body) if body else None))
            if "/exists/" in path:
                return 200, b"true", "application/json"
            if "/schedules/get/" in path:
                return get_status, get_body, "application/json"
            if "/schedules/update/" in path:
                return update_status, b"boom test-token-never-printed" if update_status != 200 else b"\"ok\"", "application/json"
            return 200, b"\"ok\"", "application/json"
        server = FakeServer(answer)
        self.addCleanup(server.close)
        out = io.StringIO()
        env = {"WINDMILL_URL": server.url, "WINDMILL_WORKSPACE": "lab", "WINDMILL_TOKEN": token}
        with mock.patch.dict(os.environ, env), mock.patch.object(self.push.time, "sleep"):
            if schedules is not None:
                with mock.patch.object(self.push, "schedules", lambda: iter(schedules)):
                    code = self.push.main(["push"], out)
            else:
                code = self.push.main(["push"], out)
        return code, calls, out.getvalue(), token

    def test_a_push_over_a_schedule_that_is_switched_on_leaves_it_on_and_says_so(self):
        # #49: the push set every schedule to the file's `enabled: false`, so a switch the student turned on was lost.
        # The line shows only a bool that the get answered: a switch it did not read is never named (#100 review).
        path = "f/lab/morning_check_daily"
        for get_body, shown in ((b"{\"enabled\": true}", "enabled: True, left as it is"),
                                (b"{\"enabled\": false}", "enabled: False, left as it is"),
                                (b"{\"enabled\": \"true\"}", "enabled: not read, left as it is")):
            with self.subTest(get_body=get_body):
                code, calls, text, _ = self.push_over_a_schedule(200, get_body)
                self.assertEqual(code, 0)
                paths = [p for p, _ in calls]
                self.assertIn(f"/api/w/lab/schedules/update/{path}", paths)
                self.assertIn(f"/api/w/lab/schedules/get/{path}", paths)
                self.assertEqual([p for p in paths if "/schedules/setenabled/" in p or "/schedules/create" in p], [])
                update_body = next(b for p, b in calls if p.startswith("/api/w/lab/schedules/update/"))
                self.assertNotIn("enabled", update_body)
                line = next(l for l in text.splitlines() if l.startswith("schedule "))
                self.assertIn(f"pushed ({shown})", line)

    def test_a_schedule_that_cannot_be_read_back_shows_not_read_and_the_push_goes_on(self):
        # The get only informs and comes after the update was applied, so its error must not end the push (#100 review).
        schedules = [(f"f/lab/{name}", {"schedule": "0 0 6 * * *", "timezone": "UTC", "enabled": False,
                                        "script_path": "f/lab/morning_check", "is_flow": True, "args": {}})
                     for name in ("morning_check_daily", "morning_check_later")]
        code, calls, text, token = self.push_over_a_schedule(500, b"boom test-token-never-printed", schedules)
        self.assertEqual(code, 0)
        self.assertNotIn(token, text)
        lines = [l for l in text.splitlines() if l.startswith("schedule ")]
        self.assertEqual(len(lines), 2)
        self.assertTrue(all("enabled: not read, left as it is" in l for l in lines))
        self.assertIn("/api/w/lab/schedules/update/f/lab/morning_check_later", [p for p, _ in calls])

    def test_a_schedule_update_that_answers_500_ends_the_push_with_exit_1_and_no_read_is_sent(self):
        # C1.1 of #123: only the get of a schedule was failed by a case, so an except around the update stayed green. The read
        # comes after the update was applied (the comment in push.py), so a failed update must end the push before it.
        schedules = [(f"f/lab/{name}", {"schedule": "0 0 6 * * *", "timezone": "UTC", "enabled": False,
                                        "script_path": "f/lab/morning_check", "is_flow": True, "args": {}})
                     for name in ("morning_check_daily", "morning_check_later")]
        code, calls, text, token = self.push_over_a_schedule(200, b"{\"enabled\": true}", schedules, update_status=500)
        self.assertEqual(code, 1, text[:300])
        paths = [p for p, _ in calls]
        self.assertEqual([p for p in paths if "/schedules/get/" in p], [], "a read was sent after a failed update")
        self.assertEqual(len([p for p in paths if "/schedules/update/" in p]), 1, "the push went on to the next schedule")
        self.assertNotIn(token, text)
        self.assertEqual([l for l in text.splitlines() if l.startswith("schedule ")], [])

    def test_a_variable_is_read_from_its_file_and_its_value_is_never_printed(self):
        calls = []
        server = FakeServer(lambda h, p, b: (calls.append((p, json.loads(b) if b else None)) or 200,
                                             b"false" if "/exists/" in p else b"\"ok\"", "application/json"))
        self.addCleanup(server.close)
        with tempfile.TemporaryDirectory() as folder:
            value_file = Path(folder) / "value"
            value_file.write_text("test-secret-value\n", encoding="utf-8")
            out = io.StringIO()
            env = {"WINDMILL_URL": server.url, "WINDMILL_WORKSPACE": "lab", "WINDMILL_TOKEN": "t"}
            with mock.patch.dict(os.environ, env):
                self.assertEqual(self.push.main(["variable", "f/lab/step_runner_key", "--value-file", str(value_file), "--secret"], out), 0)
        self.assertNotIn("test-secret-value", out.getvalue())
        body = next(b for p, b in calls if p == "/api/w/lab/variables/create")
        self.assertEqual((body["value"], body["is_secret"]), ("test-secret-value", True))


    def test_a_key_is_never_stored_plain_and_a_secret_never_turns_plain(self):
        self.assertEqual(secret_problems(self.push), [])

    def test_no_answer_from_the_instance_gives_one_line_with_no_traceback(self):
        self.assertEqual(connection_problems(self.push), [])

    def test_an_answer_that_is_not_http_or_an_address_that_cannot_be_used_gives_one_line_without_the_password(self):
        self.assertEqual(answer_problems(self.push), [])

    def test_a_refused_answer_that_echoes_the_request_shows_neither_the_token_nor_the_value(self):
        self.assertEqual(echo_problems(self.push), [])

    def test_hide_takes_out_hex_and_base64_from_8_bytes_on_and_reads_only_what_it_shows(self):
        self.assertEqual(hide_problems(self.push), [])

    def test_hide_ends_in_under_1_second_on_a_whole_or_cut_echo_of_40_backslashes(self):
        self.assertEqual(time_problems(self.push), [])

    def test_hide_ends_in_under_1_second_on_a_whole_or_cut_echo_of_40_pairs_of_a_space_and_a_plus_or_a_percent_20(self):
        self.assertEqual(pair_problems(self.push), [])

    def test_hide_reads_each_family_of_forms_one_way_so_a_cut_echo_of_40_units_of_its_worst_run_matches_in_a_tenth_of_a_second(self):
        self.assertEqual(family_problems(self.push), [])

    def test_hide_ends_in_under_3_seconds_on_an_answer_of_1_mb_with_a_long_run_after_the_first_characters_of_the_value(self):
        self.assertEqual(long_run_problems(self.push), [])

    def test_hide_ends_in_under_3_seconds_on_a_cut_echo_in_50000_escapes_that_can_each_be_the_backslash_and_the_n_of_the_value(self):
        self.assertEqual(escape_run_problems(self.push), [])

    def test_read_both_ends_each_match_where_a_reading_of_each_run_one_part_at_a_time_ends_it(self):
        self.assertEqual(read_both_problems(self.push), [])

    def test_no_two_functions_or_classes_of_this_file_share_a_name(self):
        source = "\n".join(path.read_text(encoding="utf-8") for path in flow_test_files())
        self.assertEqual(name_problems(source), [])
        # The plant: the timed check of the stop under the name of another check of the stop of push.py again (the flow rule
        # stop_problems that this plant used to repeat is gone, #148 part 9).
        planted = source.replace("def timed_stop_problems(push):", "def windows_stop_problems(push):")
        self.assertEqual(name_problems(planted), ["windows_stop_problems is defined 2 times"])

    @unittest.skipUnless(hasattr(signal, "setitimer"), "the stop on CPU time needs signal.setitimer, which Windows does not have")
    def test_the_timed_checks_stop_a_hide_after_its_cpu_time_and_not_after_its_wall_time(self):
        self.assertEqual(timed_stop_problems(self.push), [])
        # The plant: the stop on wall time as before, which also stops the hide() that waits.
        wall = TIMED_HIDE.replace('hasattr(signal, "setitimer")', "False").replace("6 * seconds", "seconds")
        with mock.patch.dict(vars(flow_support), TIMED_HIDE=wall):
            problems = timed_stop_problems(self.push)
        self.assertTrue(any("a hide() that waits 2 s: an echo of the value" in problem for problem in problems), problems)

    def test_on_windows_a_plant_ends_at_its_first_slow_hide_and_a_process_stops_at_twice_its_cpu_time(self):
        self.assertEqual(windows_stop_problems(self.push), [])
        # The plant: no end at the first hide() past its bound, so the plant of 0.3 s runs all three echoes.
        whole = TIMED_HIDE.replace("bounds = [float(bound) for bound in sys.argv[4:6]]", "bounds = []")
        with mock.patch.dict(vars(flow_support), TIMED_HIDE=whole):
            problems = windows_stop_problems(self.push)
        self.assertTrue(any(problem.startswith("a plant of 0.3 s gives") for problem in problems), problems)

    def test_a_redirect_is_refused_with_one_line_and_the_token_goes_nowhere_else(self):
        self.assertEqual(redirect_problems(self.push), [])

    def test_a_push_to_an_instance_on_this_machine_never_goes_through_a_proxy_of_the_environment(self):
        self.assertEqual(proxy_problems(self.push), [])

    def test_a_fake_server_start_and_a_push_make_no_lookup_that_is_slow_on_windows(self):
        self.assertEqual(lookup_problems(self.push), [])
        # The plant: the server_bind of HTTPServer back in FakeServer, which calls socket.getfqdn.
        with mock.patch.object(LoopbackServer, "server_bind", ThreadingHTTPServer.server_bind):
            problems = lookup_problems(self.push)
        self.assertTrue(any("FakeServer start" in problem for problem in problems), problems)

    def test_a_failed_build_of_the_opener_gives_the_one_line_of_no_answer_and_the_next_push_builds_it(self):
        self.assertEqual(opener_problems(self.push), [])

    def test_an_error_of_no_answer_with_the_token_in_its_text_gives_the_fixed_line_without_it(self):
        self.assertEqual(no_answer_problems(self.push), [])

    def test_a_refusal_whose_body_cannot_be_read_gives_the_one_line_of_no_answer_and_not_the_reason_phrase(self):
        self.assertEqual(refused_read_problems(self.push), [])
        readme = (WINDMILL / "README.md").read_text(encoding="utf-8")
        self.assertIn(REFUSAL_README, readme)

    @unittest.skipIf(sys.platform == "win32", NO_CTRL_C)
    def test_a_ctrl_c_during_a_stall_after_the_head_of_a_refusal_prints_no_reason_phrase(self):
        """The case does not run on Windows. There, a test cannot send a Ctrl-C to one child process only. CTRL_C_EVENT
        goes to each process of the console, the test too, and a child in a process group of its own ignores it."""
        self.assertEqual(interrupted_read_problems(self.push), [])

    def test_an_error_from_the_read_of_a_refused_body_that_is_not_a_failed_read_prints_no_reason_phrase(self):
        self.assertEqual(read_error_problems(self.push), [])

    def test_the_kinds_that_a_line_can_name_are_the_errors_of_builtins_and_of_four_modules(self):
        self.assertEqual(kinds_problems(self.push), [])

    def test_the_tls_context_of_the_opener_needs_a_certificate_and_checks_the_host_name(self):
        self.assertEqual(context_problems(self.push), [])

    def test_each_alert_of_a_tls_server_gives_its_kind_and_a_reason_in_ssl_reasons(self):
        self.assertEqual(alert_problems(self.push), [])

    def test_a_plain_text_answer_at_an_https_address_is_refused_with_or_without_a_reason_and_nothing_goes_in_clear(self):
        self.assertEqual(plain_text_problems(self.push), [])

    def test_the_run_with_the_ssl_of_this_python_finds_the_ssl_reasons_plant_where_ssl_sets_the_reason(self):
        # The plant of the plant list that takes WRONG_VERSION_NUMBER out of SSL_REASONS. The stand-in that sets the reason
        # finds it on every computer. The run with the _ssl of this Python can find it only where that _ssl sets the
        # reason (#532). Where it sets none, the test says so and stops there.
        seen, lacks = {}, "set the reason WRONG_VERSION_NUMBER, which SSL_REASONS lacks"
        problems = plain_text_problems(planted_push('"WRONG_VERSION_NUMBER", ', ""), seen)
        self.assertTrue(any(problem.startswith(f"{STAND_INS[1][0]}: the stand-in {lacks}") for problem in problems), problems)
        if seen.get(PLAIN_TEXT) is None:
            self.skipTest(f"the _ssl of this Python ({ssl.OPENSSL_VERSION}) sets no reason for {PLAIN_TEXT}, so only the "
                          "stand-in can find the plant here")
        self.assertTrue(any(problem.startswith(f"{PLAIN_TEXT}: _ssl {lacks}") for problem in problems), problems)

    def test_each_run_of_the_plain_text_case_finds_bytes_in_clear_after_the_handshake_on_each_connection(self):
        # field-1's round 1 on PR 540: the token in clear on the same connection after the failed handshake, and a request
        # line with no token on a second connection. Each of the three runs must find each plant.
        for second_connection, found in ((False, "the server read the token in clear, on connection 1"),
                                         (True, "on connection 2, which is an HTTP request line")):
            with self.subTest(second_connection=second_connection):
                with sent_in_clear_after_the_handshake(second_connection):
                    problems = plain_text_problems(self.push)
                for name in [PLAIN_TEXT] + [shape[0] for shape in STAND_INS]:
                    self.assertTrue(any(problem.startswith(f"{name}: ") and found in problem for problem in problems),
                                    (name, problems))

    def test_a_self_signed_certificate_gives_certificate_verify_failed_and_the_cases_find_a_reason_left_out(self):
        with tempfile.TemporaryDirectory() as folder:
            chain = self_signed(folder)
            if chain is None:
                self.skipTest("openssl is missing or cannot make a certificate, so no TLS server can run")
            self.assertEqual(certificate_problems(self.push, chain, folder), [])
            with tempfile.TemporaryDirectory() as planted_folder:
                planted = planted_push('"CERTIFICATE_VERIFY_FAILED", ', "")
                self.assertTrue(any("CERTIFICATE_VERIFY_FAILED" in problem
                                    for problem in certificate_problems(planted, chain, planted_folder)))

    def test_hide_takes_out_the_four_shapes_of_684(self):
        self.assertEqual(forms_684_problems(self.push), [])


if __name__ == "__main__":
    unittest.main()
