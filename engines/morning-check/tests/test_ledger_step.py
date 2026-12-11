"""Test of ledger_step.py: the two steps that call the run ledger, run against a fake sqlcmd on the PATH.

    python engines/morning-check/tests/test_ledger_step.py

The fake (fake_sqlcmd.py) keeps runs and claims in a file and answers like the ledger, so a retry in these cases meets the
claim of the first call. Each CHECK is one scenario that returns a list of problems, empty when the step did right. The
planted defects replace one rule of ledger_step.py each, and each names the check that must catch it.
"""
import contextlib
import copy
import importlib.util
import json
import locale
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import casebase as cb

sys.path.insert(0, str(cb.MC))
import build_findings  # noqa: E402
import ledger_step  # noqa: E402
import mc_common  # noqa: E402
import write_report  # noqa: E402

HERE = Path(__file__).resolve().parent
CONFIG = mc_common.load_config()
PASSWORD = "Test-Password-0123456789"
FULL = cb.load(cb.MC / "cases" / "write_report" / "report-shows-every-part-and-never-calls-a-stop-clean.json")["input"]
WINDOW_KEY = FULL["run_key"]
RUN = "n8n-100-20261205T070000Z"
OTHER_RUN = "n8n-101-20261205T071500Z"
SETTINGS = {"ledger_server": "test-server", "ledger_database": "AgentWorkflowsLab", "ledger_sqlcmd": None,
            "ledger_login": "test_login", "ledger_password_command": [sys.executable, "-c", f"print({PASSWORD!r})"]}


@contextlib.contextmanager
def fake_ledger(fail=None, with_sqlcmd=True):
    """The fake sqlcmd first on the PATH. Yields the folder with state.json and calls.jsonl."""
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        fake = HERE / "fake_sqlcmd.py"
        if os.name == "nt":
            (folder / "sqlcmd.cmd").write_text(f'@"{sys.executable}" "{fake}" %*\r\n')
        else:
            (folder / "sqlcmd").write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "$@"\n')
            (folder / "sqlcmd").chmod(folder.joinpath("sqlcmd").stat().st_mode | stat.S_IXUSR)
        path = str(folder) + os.pathsep + os.environ["PATH"] if with_sqlcmd else str(folder / "nothing-here")
        env = {"PATH": path, "FAKE_SQLCMD_DIR": str(folder), "FAKE_SQLCMD_FAIL": json.dumps(fail or {})}
        with mock.patch.dict(os.environ, env):
            os.environ.pop("SQLCMDPASSWORD", None)
            yield folder


def calls(folder):
    path = folder / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def procedures(folder):
    return [c["procedure"] for c in calls(folder)]


def ledger(doc, settings=SETTINGS):
    return ledger_step.run_ledger(doc, CONFIG, settings)


def write(doc, folder, settings=SETTINGS, **extra):
    """write-report-with-ledger on a copy of FULL, with the reports in a folder of this check."""
    full = dict(copy.deepcopy(FULL), ledger_run_key=RUN, **extra)
    return ledger_step.write_report_with_ledger(full, CONFIG, settings, report_dir=str(folder / "reports"))


def reports(folder):
    return sorted(p.name for p in (folder / "reports").glob("*")) if (folder / "reports").exists() else []


def is_exactly(label, actual, expect):
    return [] if actual == expect else [f"{label}: expected {expect!r}, got {actual!r}"]


# ---------------------------------------------------------------------------------------------------- the checks


def check_start_run_decisions():
    problems = []
    with fake_ledger() as folder:
        out = ledger({"call": "start_run", "run_key": RUN, "scheduled_for": "2026-12-05T07:00:00Z", "started_by": "schedule"})
        problems += is_exactly("started", (out["status"], out["continue"], out["decision"], out["started_by"], out["messages"]),
                               ("ok", True, "started", "schedule", []))
        problems += is_exactly("the time sent", calls(folder)[0]["scheduled_for"], "2026-12-05T07:00:00+00:00")
        out = ledger({"call": "start_run", "run_key": RUN})
        problems += is_exactly("resumed", (out["status"], out["continue"], out["decision"]), ("ok", True, "resumed"))
        ledger({"call": "finish_run", "run_key": RUN, "run_status": "failed"})
        out = ledger({"call": "start_run", "run_key": RUN})
        problems += is_exactly("restarted", (out["status"], out["continue"], out["decision"]), ("ok", True, "restarted"))
    return problems


def check_manual_start_has_no_time():
    with fake_ledger() as folder:
        out = ledger({"call": "start_run", "run_key": RUN})
        sent = calls(folder)[0]["tsql"]
        return is_exactly("a start with no time", (out["started_by"], "@scheduled_for = NULL" in sent, "'manual'" in sent), ("manual", True, True))


def check_already_succeeded_stops_the_run():
    with fake_ledger():
        ledger({"call": "start_run", "run_key": RUN})
        ledger({"call": "finish_run", "run_key": RUN, "run_status": "succeeded"})
        out = ledger({"call": "start_run", "run_key": RUN})
        return is_exactly("already_succeeded", (out["status"], out["continue"], out["decision"], out["messages"]),
                          ("ok", False, "already_succeeded",
                           [f"run key {RUN} already ended as succeeded, so this run is stopped before any step"]))


def check_an_unknown_decision_stops():
    with fake_ledger(fail={"start_run": "decision:perhaps"}):
        out = ledger({"call": "start_run", "run_key": RUN})
        return is_exactly("unknown decision", (out["status"], out["continue"], out["messages"]),
                          ("error", False, ["start_run answered the decision 'perhaps'"]))


def check_finish_run():
    with fake_ledger() as folder:
        ledger({"call": "start_run", "run_key": RUN})
        out = ledger({"call": "finish_run", "run_key": RUN, "run_status": "succeeded"})
        problems = is_exactly("finish_run", (out["status"], out["continue"], out["run_status"], out["messages"]), ("ok", True, "succeeded", []))
        return problems + is_exactly("status sent", calls(folder)[-1]["run_status"], "succeeded")


def check_finish_run_takes_incomplete_and_a_restart_reopens_it():
    """#418: the run ended and its report went out, but its list of findings was incomplete. A retry may build the whole list."""
    problems = []
    with fake_ledger() as folder:
        ledger({"call": "start_run", "run_key": RUN})
        out = ledger({"call": "finish_run", "run_key": RUN, "run_status": "incomplete"})
        problems += is_exactly("finish_run incomplete", (out["status"], out["continue"], out.get("run_status"), out["messages"]),
                               ("ok", True, "incomplete", []))
        problems += is_exactly("status sent", calls(folder)[-1]["run_status"], "incomplete")
        out = ledger({"call": "start_run", "run_key": RUN})
        problems += is_exactly("restarted", (out["status"], out["continue"], out["decision"]), ("ok", True, "restarted"))
    with fake_ledger() as folder:
        out = ledger({"call": "finish_run", "run_key": RUN, "run_status": "partial"})
        problems += is_exactly("another word", (out["status"], out["continue"], out["messages"], procedures(folder)),
                               ("precondition", False, ["run_status must be succeeded, failed or incomplete"], []))
    return problems


def check_an_error_of_the_ledger_stops():
    problems = []
    for call, doc in (("start_run", {"call": "start_run", "run_key": RUN}),
                      ("finish_run", {"call": "finish_run", "run_key": RUN, "run_status": "failed"})):
        with fake_ledger(fail={call: "error"}):
            out = ledger(doc)
            problems += is_exactly(call, (out["status"], out["continue"], out["messages"]),
                                   ("error", False, [f"{call} failed with exit code 1: Msg 50033, Level 16, State 1, Server test, Line 1 The ledger refused this call."]))
    return problems


def check_a_timeout_stops_and_is_not_an_error_of_the_ledger():
    with fake_ledger(fail={"start_run": "timeout"}):
        with mock.patch.object(ledger_step, "CALL_TIMEOUT_SECONDS", 2):
            out = ledger({"call": "start_run", "run_key": RUN})
    return is_exactly("timeout", (out["status"], out["continue"], out["messages"]),
                      ("unavailable", False, ["start_run timed out after 2 s, so its outcome is unknown"]))


def check_no_sqlcmd_stops():
    with fake_ledger(with_sqlcmd=False):
        out = ledger({"call": "start_run", "run_key": RUN})
    return is_exactly("no sqlcmd", (out["status"], out["continue"], out["messages"]),
                      ("unavailable", False, ["sqlcmd was not found on the PATH"]))


def check_an_answer_with_no_row_stops():
    with fake_ledger(fail={"start_run": "garbage"}):
        out = ledger({"call": "start_run", "run_key": RUN})
    return is_exactly("no row", (out["status"], out["continue"], out["messages"]),
                      ("error", False, ["start_run did not answer with one result row"]))


BAD_VALUES = ["x'; DROP TABLE dbo.run_ledger_run; --", 'x" y', "x y", "x;y", "", "a" * 201, "x\ny", "xé", "x~y"]


def check_a_value_that_fails_the_character_rule_never_reaches_the_tsql():
    problems = []
    for bad in BAD_VALUES:
        for doc in ({"call": "start_run", "run_key": bad},
                    {"call": "start_run", "run_key": RUN, "workflow_name": bad},
                    {"call": "finish_run", "run_key": bad, "run_status": "failed"}):
            with fake_ledger() as folder:
                out = ledger(doc)
                problems += is_exactly(f"bad value {bad[:12]!r}", (out["status"], out["continue"], procedures(folder)), ("precondition", False, []))
        with fake_ledger() as folder:
            out = ledger_step.write_report_with_ledger(dict(copy.deepcopy(FULL), ledger_run_key=bad), CONFIG, SETTINGS,
                                                       report_dir=str(folder / "reports"))
            problems += is_exactly(f"bad ledger_run_key {bad[:12]!r}", (out["status"], procedures(folder), reports(folder)), ("precondition", [], []))
        with fake_ledger() as folder:
            out = ledger_step.write_report_with_ledger(dict(copy.deepcopy(FULL), ledger_run_key=RUN, run_key=bad), CONFIG, SETTINGS,
                                                       report_dir=str(folder / "reports"))
            problems += is_exactly(f"bad window key {bad[:12]!r}", (out["status"], procedures(folder), reports(folder)), ("precondition", [], []))
    return problems


def check_an_input_that_is_not_an_object_answers_precondition_with_no_call_and_no_report():
    """A loop id as the whole `in` reaches the step as a list (#341). It raised AttributeError at doc.get; it answers a status, as a
    bad value does, and the answer still carries the two fields the engines read."""
    problems = []
    for bad in ([], [{"id": "a"}], "text", 5, None):
        with fake_ledger() as folder:
            out = ledger_step.write_report_with_ledger(bad, CONFIG, SETTINGS, report_dir=str(folder / "reports"))
            problems += is_exactly(f"input {bad!r}", (out["status"], out["continue"], out["findings_complete"], out["history_failed"],
                                                      procedures(folder), reports(folder)),
                                   ("precondition", False, False, False, [], []))
            problems += is_exactly(f"message of input {bad!r}", f"got {type(bad).__name__}" in out["messages"][0], True)
    return problems


def check_a_run_key_that_fails_the_character_rule_never_reaches_the_tsql_of_an_effect_call():
    """effect_call checks the run key itself (#191), so a caller that does not check it (the note step of the change review) cannot
    send a quote to the ledger."""
    problems = []
    begin = {"step_name": "write-report", "effect_key": "key-1", "stale_after_seconds": 900, "take_over_stale": 1}
    finish = {"effect_key": "key-1", "attempt": 1, "step_status": "finished"}
    for bad in BAD_VALUES:
        for call, doc in (("begin_step", begin), ("finish_step", finish)):
            with fake_ledger() as folder:
                out = ledger_step.effect_call(doc, call, bad, SETTINGS)
                problems += is_exactly(f"{call} with run key {bad[:12]!r}", (out["status"], out["continue"], procedures(folder)),
                                       ("precondition", False, []))
    return problems


def check_a_bad_time_or_started_by_never_reaches_the_tsql():
    problems = []
    for doc in ({"call": "start_run", "run_key": RUN, "scheduled_for": "2026-12-05'; DROP TABLE x; --"},
                {"call": "start_run", "run_key": RUN, "scheduled_for": "2026-12-05T07:00:00"},
                {"call": "start_run", "run_key": RUN, "started_by": "me'; --"},
                {"call": "finish_run", "run_key": RUN, "run_status": "done"},
                {"call": "drop_run", "run_key": RUN}):
        with fake_ledger() as folder:
            out = ledger(doc)
            problems += is_exactly(str(doc), (out["status"], out["continue"], procedures(folder)), ("precondition", False, []))
    return problems


def check_the_password_reaches_only_the_sqlcmd_child_environment():
    problems = []
    with fake_ledger() as folder:
        before = dict(os.environ)
        out = ledger({"call": "start_run", "run_key": RUN})
        problems += is_exactly("the call went through", out["continue"], True)
        call = calls(folder)[0]
        problems += is_exactly("the child saw the password", call["password_seen"], PASSWORD)
        problems += [f"the password is on the command line: {call['args']}" for arg in call["args"] if PASSWORD in arg]
        problems += [] if "-P" not in call["args"] else ["-P is on the command line"]
        problems += is_exactly("the login", call["args"][call["args"].index("-U") + 1], "test_login")
        problems += [] if os.environ.get("SQLCMDPASSWORD") is None else ["the password is in the environment of the runner"]
        problems += is_exactly("the environment of the runner", dict(os.environ), before)
        problems += [] if PASSWORD not in json.dumps(out) else ["the password is in the answer"]
    return problems


def check_the_password_is_not_in_an_answer_that_stops():
    with fake_ledger(fail={"start_run": "error"}):
        out = ledger({"call": "start_run", "run_key": RUN})
    return [] if PASSWORD not in json.dumps(out) else ["the password is in the answer"]


def check_no_login_uses_windows_authentication_and_no_password():
    with fake_ledger() as folder:
        out = ledger({"call": "start_run", "run_key": RUN}, dict(SETTINGS, ledger_login=None, ledger_password_command=None))
        call = calls(folder)[0]
        return is_exactly("no login", (out["continue"], "-E" in call["args"], "-U" in call["args"], call["password_seen"]),
                          (True, True, False, None))


def check_a_login_with_no_password_command_is_a_precondition():
    with fake_ledger() as folder:
        out = ledger({"call": "start_run", "run_key": RUN}, dict(SETTINGS, ledger_password_command=None))
        return is_exactly("login without password", (out["status"], out["continue"], out["messages"], procedures(folder)),
                          ("precondition", False, ["ledger_login is set, so ledger_password_command must be a command as a list"], []))


def check_a_password_with_an_undecodable_byte_names_no_byte_and_no_position():
    """From the wave's code review: text=True made the decode error of the password command's output the step's message, and
    that text names the byte and its place. The byte 0x81 is refused by UTF-8 and by cp1252. The step stops, runs no sqlcmd,
    and its answer holds neither the byte nor a position."""
    code = "import sys; sys.stdout.buffer.write(b'pass\\x81word\\n')"
    with fake_ledger() as folder:
        out = ledger({"call": "start_run", "run_key": RUN}, dict(SETTINGS, ledger_password_command=[sys.executable, "-c", code]))
        problems = is_exactly("the stop", (out["status"], out["continue"], procedures(folder), out["messages"]),
                              ("unavailable", False, [], ["the ledger password command gave output that could not be decoded"]))
    text = json.dumps(out)
    for part in ("0x81", "position", "byte", "codec"):
        if part in text:
            problems.append(f"the answer holds {part!r}: {text}")
    return problems


def check_a_go_writes_the_report_and_ends_the_claim_as_finished():
    with fake_ledger() as folder:
        out = write(folder, folder)
        problems = is_exactly("go", (out["status"], out["continue"], out["written"], out["ledger"]),
                              ("ok", True, True, {"decision": "go", "attempts": 1, "holder_run_key": RUN}))
        problems += is_exactly("the calls", procedures(folder), ["begin_step", "finish_step"])
        problems += is_exactly("the report", reports(folder), [f"{WINDOW_KEY}.json", f"{WINDOW_KEY}.md"])
        sent = calls(folder)
        problems += is_exactly("the claim", (sent[0]["effect_key"], sent[1]["effect_key"], sent[1]["attempt"], sent[1]["step_status"]),
                               (f"write-report:{WINDOW_KEY}", f"write-report:{WINDOW_KEY}", 1, "finished"))
        problems += is_exactly("the claim is stale after 600 s and may be taken over",
                               ("@stale_after_seconds = 600" in sent[0]["tsql"], "@take_over_stale = 1" in sent[0]["tsql"]), (True, True))
        return problems


def clean_night_build():
    """A build of a quiet night, as build_findings writes it: every server and category in nothing_found, no finding, status
    empty and continue false. The write of it gives no investigations, because the build has no finding to name."""
    build = dict(copy.deepcopy(FULL["build"]), status="empty", findings=[], **{"continue": False})
    build["could_not_check"], build["not_investigated"] = [], []
    build["nothing_found"] = [{"server": s["server"], "category": c} for s in FULL["servers"]
                              for c in ("deadlock", "blocking", "cpu_regression")]
    return build


def check_findings_complete_follows_the_status_of_the_build():
    """#418, #431, #430 item 8: true only for a build that went on with the status ok or empty (the whole answer of the runner at
    the exit code that mc.main gives for its output, 0 for continue true and 1 for false, or a bare output, with continue a
    boolean, true for ok, and no findings for empty) and that leaves no server out of every list. Every
    other status, no status, a build that is no object, an ok that did not go on (continue the text true, continue 1, exit
    code 1) and a server left out are false, so the last step of an engine ends the run as incomplete and not as succeeded."""
    problems = []
    wrapped = {"exit_code": 0, "stderr_tail": "", "output": dict(copy.deepcopy(FULL["build"]), status="ok")}
    server_left_out = dict(copy.deepcopy(FULL["build"]), status="ok")
    server_left_out["could_not_check"] = [x for x in server_left_out["could_not_check"] if x["server"] != "test-server-3"]
    builds = [("ok", dict(FULL["build"], status="ok"), True),
              ("empty with the findings of the full night", dict(FULL["build"], status="empty"), False),
              ("empty, a clean night", clean_night_build(), True),
              ("the runner's wrapper of a clean night, exit code 1", {"exit_code": 1, "stderr_tail": "", "output": clean_night_build()}, True),
              ("the runner's wrapper of a clean night, exit code 0", {"exit_code": 0, "stderr_tail": "", "output": clean_night_build()}, False),
              ("unavailable", dict(FULL["build"], status="unavailable"), False),
              ("not_collected", dict(FULL["build"], status="not_collected"), False),
              ("precondition", dict(FULL["build"], status="precondition"), False),
              ("error", dict(FULL["build"], status="error"), False),
              ("no status", {k: v for k, v in FULL["build"].items() if k != "status"}, False),
              ("a runner refusal", {"error": "the step timed out"}, False),
              ("the runner's wrapper of ok", wrapped, True),
              ("ok, continue the text true", dict(FULL["build"], status="ok", **{"continue": "true"}), False),
              ("ok, continue 1", dict(FULL["build"], status="ok", **{"continue": 1}), False),
              ("ok, continue false", dict(FULL["build"], status="ok", **{"continue": False}), False),
              ("the runner's wrapper of ok at exit code 1", {**wrapped, "exit_code": 1}, False),
              ("empty with findings, continue false", dict(FULL["build"], status="empty", **{"continue": False}), False),
              ("ok with a server left out of every list", server_left_out, False)]
    for label, build, expect in builds:
        with fake_ledger() as folder:
            quiet = "clean night" in label
            out = write(folder, folder, build=build, **({"investigations": []} if quiet else {}))
            problems += is_exactly(f"findings_complete for {label}", out.get("findings_complete"), expect)
            if label == "ok":
                problems += is_exactly("a go carries it", (out["status"], out["written"], out.get("findings_complete")), ("ok", True, True))
                again = write(folder, folder, build=build)
                problems += is_exactly("already_done carries it", (again["status"], again["already_written"], again.get("findings_complete")),
                                       ("ok", True, True))
    with fake_ledger() as folder:
        full = dict(copy.deepcopy(FULL), build=dict(FULL["build"], status="ok"))
        out = ledger_step.write_report_with_ledger(full, CONFIG, SETTINGS, report_dir=str(folder / "reports"))
        problems += is_exactly("a stop has the field too", (out["status"], out["continue"], out.get("findings_complete")), ("precondition", False, True))
    return problems


def check_already_done_takes_findings_complete_from_the_report_on_disk():
    """#418, round 1 of PR 424: an already_done call writes nothing and keeps the report of the first attempt, so the field
    follows that report and not the build of the retry. Both orders, for the run key of the first attempt and for a new one."""
    problems = []
    ok, error = dict(FULL["build"], status="ok"), dict(FULL["build"], status="error")
    stopped = dict(FULL["build"], status="ok", **{"continue": "true"})
    left_out = dict(copy.deepcopy(FULL["build"]), status="ok")
    left_out["could_not_check"] = [x for x in left_out["could_not_check"] if x["server"] != "test-server-3"]
    for label, first, retry, expect in (("an error build first and an ok retry", error, ok, False),
                                        ("an ok build first and an error retry", ok, error, True),
                                        ("an ok build that did not go on first and an ok retry", stopped, ok, False),
                                        ("an ok build that left a server out first and an ok retry", left_out, ok, False)):
        for run in (RUN, OTHER_RUN):
            with fake_ledger() as folder:
                write(folder, folder, build=first)
                out = ledger_step.write_report_with_ledger(dict(copy.deepcopy(FULL), build=retry, ledger_run_key=run), CONFIG, SETTINGS,
                                                           report_dir=str(folder / "reports"))
                problems += is_exactly(f"{label}, run {run}", (out["ledger"]["decision"], out["already_written"], out["findings_complete"]),
                                       ("already_done", True, expect))
    for label, content in (("a json that is not json", b"{not json"), ("a json that is not utf-8", b"\xff\xfe\x00\x80"),
                           ("an empty json", b""), ("a json that is a list", b"[]"),
                           ("a json with no build_status", b"{}"), ("a json with build_status null", b'{"build_status": null}')):
        with fake_ledger() as folder:
            write(folder, folder, build=dict(FULL["build"], status="ok"))
            (folder / "reports" / f"{WINDOW_KEY}.json").write_bytes(content)
            out = write(folder, folder, build=dict(FULL["build"], status="ok"))
            problems += is_exactly(f"findings_complete for {label}", (out["ledger"]["decision"], out["findings_complete"]), ("already_done", False))
    with fake_ledger() as folder:
        write(folder, folder, build=clean_night_build(), investigations=[])
        out = write(folder, folder, build=dict(clean_night_build(), status="error"), investigations=[])
        problems += is_exactly("a build that answered empty", out["findings_complete"], True)
    return problems


def cannot_read(path):
    try:
        Path(path).read_bytes()
    except OSError:
        return True
    return False


@contextlib.contextmanager
def unreadable(path):
    """Takes the read right of the file at `path` away as far as the platform lets a test do it, and yields whether the file
    is now unreadable. Windows: a byte range lock held by this process, which another handle cannot read through. Elsewhere: mode 0,
    which does not stop root. The caller says so when it yields False (#430)."""
    if os.name == "nt":
        import msvcrt
        with open(path, "r+b") as held:
            try:
                msvcrt.locking(held.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                yield False
                return
            try:
                yield cannot_read(path)
            finally:
                held.seek(0)
                msvcrt.locking(held.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        mode = Path(path).stat().st_mode
        Path(path).chmod(0)
        try:
            yield cannot_read(path)
        finally:
            Path(path).chmod(mode)


@contextlib.contextmanager
def read_raises_permission_error(path):
    """The read of `path`, and of no other file, raises PermissionError through a patch of Path.read_text. It runs on every
    platform and for every user, root included, which the mode 0 file does not (#430, review of PR 440)."""
    real_read_text = Path.read_text

    def read_text(self, *args, **kwargs):
        if self == Path(path):
            raise PermissionError(13, "Permission denied", str(path))
        return real_read_text(self, *args, **kwargs)

    with mock.patch.object(Path, "read_text", read_text):
        yield


def check_a_json_that_is_there_and_cannot_be_read_is_not_complete():
    """#430, from the review of PR 424: report_on_disk_is_complete meets an OSError when the json is there and cannot be read
    (a folder in its place, a lock, no read right). The report that went out cannot be shown to be complete, so the field is false.
    The folder case and the patched read (PermissionError) run everywhere. The unreadable file runs when the platform lets the
    test take the read right away (the lock on Windows, mode 0 for a user who is not root) and says so on stderr when it did not."""
    problems = []
    ok = dict(FULL["build"], status="ok")
    with fake_ledger() as folder:
        write(folder, folder, build=ok)
        json_path = folder / "reports" / f"{WINDOW_KEY}.json"
        json_path.unlink()
        json_path.mkdir()
        out = write(folder, folder, build=ok)
        problems += is_exactly("a folder in the place of the json", (out["ledger"]["decision"], out["already_written"], out["findings_complete"]),
                               ("already_done", True, False))
    with fake_ledger() as folder:
        write(folder, folder, build=ok)
        json_path = folder / "reports" / f"{WINDOW_KEY}.json"
        with read_raises_permission_error(json_path):
            out = write(folder, folder, build=ok)
        problems += is_exactly("a json whose read raises PermissionError", (out["ledger"]["decision"], out["already_written"], out["findings_complete"]),
                               ("already_done", True, False))
    with fake_ledger() as folder:
        write(folder, folder, build=ok)
        json_path = folder / "reports" / f"{WINDOW_KEY}.json"
        with unreadable(json_path) as made:
            if made:
                out = write(folder, folder, build=ok)
                problems += is_exactly("a json that cannot be read", (out["ledger"]["decision"], out["already_written"], out["findings_complete"]),
                                       ("already_done", True, False))
            else:
                print(f"note: this platform ({os.name}) could not make the json unreadable, so that part of {__name__} did not run", file=sys.stderr)
    return problems


def check_only_the_boolean_true_in_the_json_on_disk_counts_as_complete():
    """#431: the json on disk is complete only when it holds `findings_complete` the boolean true, the field that write_report.py
    writes from the one rule of the banner. A build_status of ok or empty beside it does not count (a report with that word and
    no field, as an older write left it), and neither does a value that is not the boolean true (the text true, 1, a list)."""
    problems = []
    for label, content in (("true", {"findings_complete": True}), ("false", {"findings_complete": False}),
                           ("the text true", {"findings_complete": "true"}), ("1", {"findings_complete": 1}),
                           ("null", {"findings_complete": None}), ("a list that holds true", {"findings_complete": [True]}),
                           ("no field, build_status ok", {"build_status": "ok"}), ("no field, build_status empty", {"build_status": "empty"}),
                           ("false, build_status ok", {"findings_complete": False, "build_status": "ok"})):
        with fake_ledger() as folder:
            write(folder, folder, build=dict(FULL["build"], status="ok"))
            (folder / "reports" / f"{WINDOW_KEY}.json").write_text(json.dumps(content), encoding="utf-8")
            out = write(folder, folder, build=dict(FULL["build"], status="ok"))
            problems += is_exactly(f"findings_complete for a json with {label}", (out["ledger"]["decision"], out["findings_complete"]),
                                   ("already_done", label == "true"))
    return problems


def check_the_history_of_the_night_reaches_the_report():
    """write-report-with-ledger forwards every field but its own two, so the answer of "Finding history" is in both files."""
    line = "New: blocking on test-server-1 (test-server-1/blocking)."
    history = {"status": "ok", "continue": True, "exit_code": 0, "stderr_tail": "",
               "output": {"status": "ok", "continue": True, "complete": True, "stored": True, "run_key": f"morning-check:{WINDOW_KEY}",
                          "reasons": [], "report": [line], "messages": []}}
    with fake_ledger() as folder:
        out = write(None, folder, history=history)
        problems = is_exactly("go", (out["status"], out["continue"], out["written"]), ("ok", True, True))
        if out.get("written"):
            on_disk = json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))
            problems += is_exactly("the history in the JSON report", on_disk.get("history"),
                                   {"ran": True, "status": "ok", "complete": True, "stored": True, "report": [line], "reasons": []})
            problems += is_exactly("the line in the Markdown report",
                                   f"- `{line}`" in Path(out["md_path"]).read_text(encoding="utf-8"), True)
        return problems


def history_of_status(status, stored):
    """The answer of the history step, as the runner gives it, with one status word and its `stored`."""
    return {"status": status, "continue": True, "exit_code": 0, "stderr_tail": "",
            "output": {"status": status, "continue": True, "complete": status == "ok", "stored": stored,
                       "run_key": f"morning-check:{WINDOW_KEY}", "reasons": ["a reason of the step"], "report": [],
                       "messages": ["a reason of the step"]}}


def check_a_failed_history_ends_the_night_as_incomplete_and_a_history_that_was_stored_does_not():
    """#494 item 5: the engines end the night from `findings_complete` of the report write, so a history that could not be stored
    makes it false, with `history_failed` true beside it, and the build is ok in every row so only the history differs. A history that
    did not run, one that was updated, and one that could not compare but stored the new history leave it true. A partial page
    (no `stored`, a `stored` that is not the boolean true) and a word the step never gives end it as incomplete too."""
    problems = []
    ok = dict(FULL["build"], status="ok")
    for label, history, expect_failed in (("no history input", None, False),
                                          ("ok and stored", history_of_status("ok", True), False),
                                          ("empty and stored", history_of_status("empty", True), False),
                                          ("unavailable and stored", history_of_status("unavailable", True), False),
                                          ("not_collected and stored", history_of_status("not_collected", True), False),
                                          ("unavailable and not stored", history_of_status("unavailable", False), True),
                                          ("not_collected and not stored", history_of_status("not_collected", False), True),
                                          ("precondition", history_of_status("precondition", False), True),
                                          ("error", history_of_status("error", False), True),
                                          ("a refusal of the runner", {"error": "the step timed out"}, True),
                                          # field-2 Low 1 of round 1: a page that is partial, and a word the step never gives. Only a
                                          # status of the four words with `stored` the boolean true is a history that the report can
                                          # stand on.
                                          ("ok with no stored", {"status": "ok"}, True),
                                          ("ok and not stored", {"status": "ok", "stored": False}, True),
                                          ("empty and stored as text", {"status": "empty", "stored": "true"}, True),
                                          ("a word the step never gives, stored", history_of_status("bogus", True), True)):
        with fake_ledger() as folder:
            out = write(folder, folder, build=ok, history=history)
            problems += is_exactly(f"{label}", (out["status"], out["findings_complete"], out["history_failed"]),
                                   ("ok", not expect_failed, expect_failed))
    return problems


def check_an_already_done_answer_reads_the_history_of_the_report_that_went_out():
    """#494 item 5: the retry of a night meets already_done and keeps the first report, and the history step of the retry answers
    precondition (the report is on disk, #482), so its own answer must not end the night as incomplete, and a first attempt whose
    history failed still does, whatever history the retry brings."""
    problems = []
    ok = dict(FULL["build"], status="ok")
    for label, first, retry, expect_failed in (("a stored history first, a precondition retry", history_of_status("ok", True),
                                                history_of_status("precondition", False), False),
                                               ("a failed history first, an ok retry", history_of_status("error", False),
                                                history_of_status("ok", True), True),
                                               ("a failed history first, no history on the retry", history_of_status("precondition", False),
                                                None, True)):
        with fake_ledger() as folder:
            write(folder, folder, build=ok, history=first)
            out = write(folder, folder, build=ok, history=retry)
            problems += is_exactly(label, (out["ledger"]["decision"], out["findings_complete"], out["history_failed"]),
                                   ("already_done", not expect_failed, expect_failed))
    with fake_ledger() as folder:
        write(folder, folder, build=ok, history=history_of_status("ok", True))
        (folder / "reports" / f"{WINDOW_KEY}.json").write_bytes(b"{not json")
        out = write(folder, folder, build=ok, history=history_of_status("error", False))
        problems += is_exactly("a json that cannot be read", (out["findings_complete"], out["history_failed"]), (False, False))
    return problems


def check_the_investigations_of_the_night_reach_the_report():
    """write-report-with-ledger forwards every field but its own two, so the investigations, which carry the verdict of each finding,
    are in the report. Without them every finding reads as not investigated (#72, plant L2 of the review of PR 51)."""
    with fake_ledger() as folder:
        out = write(None, folder)
        problems = is_exactly("go", (out["status"], out["continue"], out["written"]), ("ok", True, True))
        if out.get("written"):
            on_disk = json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))
            problems += is_exactly("the verdict of each finding in the JSON report",
                                   [(f["id"], f["verdict"], f["investigation_status"]) for f in on_disk.get("findings", [])],
                                   [("blocking-test-server-1", "numbers supported", "ok"),
                                    ("deadlock-test-server-1", "stopped by the number check", "ok"),
                                    ("cpu_regression-test-server-1", "numbers not verified", "unavailable")])
    return problems


def records_of_full():
    """FULL with its servers and investigations as the records of a for_each (#170): `{srv, ...}` and `{f, investigation, ...}`."""
    doc = copy.deepcopy(FULL)
    doc["servers"] = [{"srv": {"server": s["server"], "display_name": s.get("display_name")},
                       **{k: v for k, v in s.items() if k not in ("server", "display_name")}} for s in doc["servers"]]
    by_id = {f["id"]: f for f in doc["build"]["findings"]}
    doc["investigations"] = [{"f": by_id[i["finding_id"]], **{k: v for k, v in i.items() if k != "finding_id"}}
                             for i in doc["investigations"]]
    return doc


def check_write_report_with_ledger_takes_the_records_of_a_for_each():
    """The same night as records writes the same report, with the same claim, as the entries of today (L1 of PR 172)."""
    problems = []
    written = []
    for label, doc in (("entries", copy.deepcopy(FULL)), ("records", records_of_full())):
        with fake_ledger() as folder:
            out = ledger_step.write_report_with_ledger(dict(doc, ledger_run_key=RUN), CONFIG, SETTINGS,
                                                       report_dir=str(folder / "reports"))
            problems += is_exactly(f"{label}: go", (out["status"], out["continue"], out["written"]), ("ok", True, True))
            files = [(folder / "reports" / n).read_text(encoding="utf-8").replace(str(folder), "<dir>").replace(
                str(folder).replace("\\", "\\\\"), "<dir>") for n in reports(folder)] if out.get("written") else []
            written.append((files, procedures(folder)))
    return problems + is_exactly("the files and the calls of records and of entries", written[1], written[0])


def check_the_key_of_the_window_comes_from_window_end():
    with fake_ledger() as folder:
        doc = {k: v for k, v in copy.deepcopy(FULL).items() if k != "run_key"}
        out = ledger_step.write_report_with_ledger(dict(doc, window_end="2026-01-15T06:00:00Z", ledger_run_key=RUN), CONFIG, SETTINGS,
                                                   report_dir=str(folder / "reports"))
        return is_exactly("window key", (calls(folder)[0]["effect_key"], out.get("run_key")), ("write-report:2026-01-15T06Z", "2026-01-15T06Z"))


def check_a_second_run_of_the_window_gets_already_done_and_writes_nothing():
    with fake_ledger() as folder:
        write(folder, folder)
        files = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in (folder / "reports").iterdir()}
        sent = len(calls(folder))
        out = ledger_step.write_report_with_ledger(dict(copy.deepcopy(FULL), ledger_run_key=OTHER_RUN), CONFIG, SETTINGS,
                                                   report_dir=str(folder / "reports"))
        problems = is_exactly("already_done", (out["status"], out["continue"], out["written"], out["already_written"], out["ledger"]),
                              ("ok", True, False, True, {"decision": "already_done", "attempts": 1, "holder_run_key": RUN}))
        problems += is_exactly("the message", out["messages"], [
            f"write-report:{WINDOW_KEY} was already done by run {RUN}, so nothing was written. "
            "To write the night again, move its files out and send rerun with a number that this night has not used yet, from 1 to 9"])
        problems += is_exactly("the paths of the night", (Path(out["md_path"]).name, Path(out["json_path"]).name),
                               (f"{WINDOW_KEY}.md", f"{WINDOW_KEY}.json"))
        problems += is_exactly("only begin_step ran", procedures(folder)[sent:], ["begin_step"])
        problems += is_exactly("the files", {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in (folder / "reports").iterdir()}, files)
        return problems


def check_a_rerun_claims_its_own_key_and_writes_again():
    problems = []
    with fake_ledger() as folder:
        write(folder, folder)
        for p in (folder / "reports").iterdir():  # the READMEs rerun a night by moving its files out
            p.unlink()
        out = ledger_step.write_report_with_ledger(dict(copy.deepcopy(FULL), ledger_run_key=OTHER_RUN, rerun=1), CONFIG, SETTINGS,
                                                   report_dir=str(folder / "reports"))
        problems += is_exactly("rerun 1", (out["status"], out["continue"], out.get("written"), out["ledger"]["decision"]), ("ok", True, True, "go"))
        problems += is_exactly("the key", calls(folder)[-2]["effect_key"], f"write-report:{WINDOW_KEY}:r1")
        problems += is_exactly("the report", reports(folder), [f"{WINDOW_KEY}.json", f"{WINDOW_KEY}.md"])
        again = ledger_step.write_report_with_ledger(dict(copy.deepcopy(FULL), ledger_run_key=RUN, rerun=1), CONFIG, SETTINGS,
                                                     report_dir=str(folder / "reports"))
        problems += is_exactly("rerun 1 twice", again["ledger"]["decision"], "already_done")
    return problems


def check_a_rerun_outside_1_to_9_is_a_precondition():
    problems = []
    for bad in (0, 10, -1, "1", 1.5, True):
        with fake_ledger() as folder:
            out = ledger_step.write_report_with_ledger(dict(copy.deepcopy(FULL), ledger_run_key=RUN, rerun=bad), CONFIG, SETTINGS,
                                                       report_dir=str(folder / "reports"))
            problems += is_exactly(f"rerun {bad!r}", (out["status"], out["continue"], out["messages"], procedures(folder), reports(folder)),
                                   ("precondition", False, ["rerun must be a whole number from 1 to 9"], [], []))
    return problems


def check_a_claim_that_is_in_progress_writes_nothing():
    with fake_ledger() as folder:
        ledger_step.sqlcmd_call("begin_step", f"EXECUTE dbo.run_ledger_begin_step @run_key = N'{OTHER_RUN}', @step_name = N'write-report', "
                                f"@effect_key = N'write-report:{WINDOW_KEY}';", SETTINGS)
        out = write(folder, folder)
        problems = is_exactly("in_progress", (out["status"], out["continue"], out["messages"], out["ledger"]["decision"]),
                              ("unavailable", False,
                               [f"write-report:{WINDOW_KEY} is held by run {OTHER_RUN} and has not ended, so nothing was written"],
                               "in_progress"))
        return problems + is_exactly("nothing written or ended", (reports(folder), procedures(folder)), ([], ["begin_step", "begin_step"]))


def check_a_stale_answer_writes_nothing():
    with fake_ledger(fail={"begin_step": "decision:stale"}) as folder:
        out = write(folder, folder)
        return is_exactly("stale", (out["status"], out["continue"], out["messages"], reports(folder), procedures(folder)),
                          ("error", False, ["begin_step answered the decision 'stale', so nothing was written"], [], ["begin_step"]))


def check_an_error_or_a_timeout_of_begin_step_writes_nothing():
    problems = []
    with fake_ledger(fail={"begin_step": "error"}) as folder:
        out = write(folder, folder)
        problems += is_exactly("error", (out["status"], out["continue"], out["messages"], reports(folder)),
                               ("error", False, ["begin_step failed with exit code 1: Msg 50033, Level 16, State 1, Server test, Line 1 The ledger refused this call."], []))
    with fake_ledger(fail={"begin_step": "timeout"}) as folder:
        with mock.patch.object(ledger_step, "CALL_TIMEOUT_SECONDS", 2):
            out = write(folder, folder)
        problems += is_exactly("timeout", (out["status"], out["continue"], out["messages"], reports(folder)),
                               ("unavailable", False, ["begin_step timed out after 2 s, so its outcome is unknown"], []))
    with fake_ledger(fail={"begin_step": "garbage"}) as folder:
        out = write(folder, folder)
        problems += is_exactly("no row", (out["status"], out["continue"], reports(folder)), ("error", False, []))
    return problems


def check_a_failed_write_ends_the_claim_as_failed_so_the_next_call_may_write():
    problems = []
    with fake_ledger() as folder:
        bad = dict(copy.deepcopy(FULL), ledger_run_key=RUN)
        bad["servers"] = []
        out = ledger_step.write_report_with_ledger(bad, CONFIG, SETTINGS, report_dir=str(folder / "reports"))
        problems += is_exactly("a refused write", (out["status"], out["continue"], out["ledger"]["decision"]), ("precondition", False, "go"))
        problems += is_exactly("the claim ended as failed", [c["step_status"] for c in calls(folder) if c["procedure"] == "finish_step"], ["failed"])
        good = write(folder, folder)
        problems += is_exactly("the next call", (good["status"], good["continue"], good.get("written"), good["ledger"]["decision"],
                                                 good["ledger"]["attempts"]), ("ok", True, True, "go", 2))
        # the second claim is attempt 2, and finish_step must say so or the ledger refuses it
        problems += is_exactly("the attempts sent", [c["attempt"] for c in calls(folder) if c["procedure"] == "finish_step"], [1, 2])
    return problems


def check_a_claim_that_could_not_be_ended_after_the_write_is_an_error_and_keeps_the_report():
    with fake_ledger(fail={"finish_step": "error"}) as folder:
        out = write(folder, folder)
        return is_exactly("finish_step error", (out["status"], out["continue"], out["written"], out["messages"], reports(folder)),
                          ("error", False, True,
                           [f"the claim write-report:{WINDOW_KEY} was not ended: finish_step failed with exit code 1: "
                            "Msg 50033, Level 16, State 1, Server test, Line 1 The ledger refused this call."],
                           [f"{WINDOW_KEY}.json", f"{WINDOW_KEY}.md"]))


def check_a_retry_after_a_write_meets_the_claim_of_the_first():
    with fake_ledger() as folder:
        write(folder, folder)
        second = ledger_step.write_report_with_ledger(dict(copy.deepcopy(FULL), ledger_run_key=OTHER_RUN), CONFIG, SETTINGS,
                                                      report_dir=str(folder / "reports"))
        return is_exactly("retry", (second["ledger"]["decision"], second["written"]), ("already_done", False))


def check_the_command_line_gives_the_exit_code_of_continue():
    problems = []
    with fake_ledger() as folder:
        config = folder / "config.json"
        config.write_text(json.dumps(SETTINGS))
        env = dict(os.environ, STEP_RUNNER_CONFIG=str(config))
        for stdin, code, word in ((json.dumps({"call": "start_run", "run_key": RUN}), 0, "ok"),
                                  (json.dumps({"call": "start_run", "run_key": "a b"}), 1, "precondition")):
            r = subprocess.run([sys.executable, str(cb.MC / "ledger_step.py"), "run-ledger"], input=stdin.encode(), env=env,
                               capture_output=True, cwd=str(cb.MC.parents[1]))
            problems += is_exactly("exit code and word", (r.returncode, json.loads(r.stdout)["status"]), (code, word))
        r = subprocess.run([sys.executable, str(cb.MC / "ledger_step.py"), "no-such-step"], input=b"{}", env=env, capture_output=True)
        problems += is_exactly("an unknown step", (r.returncode, json.loads(r.stdout)["status"]), (1, "precondition"))
        problems += [] if PASSWORD not in r.stdout.decode() + r.stderr.decode() else ["the password is in the output"]
    return problems


def check_a_claim_that_is_done_with_no_files_in_the_report_folder_is_an_error_and_never_a_go_on():
    problems = []
    for gone in (("md", "json"), ("md",), ("json",)):
        with fake_ledger() as folder:
            write(folder, folder)
            for ext in gone:
                (folder / "reports" / f"{WINDOW_KEY}.{ext}").unlink()
            out = ledger_step.write_report_with_ledger(dict(copy.deepcopy(FULL), ledger_run_key=OTHER_RUN), CONFIG, SETTINGS,
                                                       report_dir=str(folder / "reports"))
            problems += is_exactly(f"files gone {gone}", (out["status"], out["continue"], out["messages"], out["ledger"]["decision"]),
                                   ("error", False,
                                    [f"write-report:{WINDOW_KEY} was already done by run {RUN}, but its files are not in the report folder, "
                                     "so nothing was written. Send rerun with a number that this night has not used yet, from 1 to 9"],
                                    "already_done"))
            problems += is_exactly(f"nothing written {gone}", len(reports(folder)), 2 - len(gone))
    return problems


def check_a_rerun_that_found_a_different_report_ends_its_claim_as_failed_so_the_next_rerun_of_that_number_writes():
    problems = []
    with fake_ledger() as folder:
        write(folder, folder)
        other = copy.deepcopy(FULL)
        other["build"]["not_investigated"] = []
        out = ledger_step.write_report_with_ledger(dict(other, ledger_run_key=OTHER_RUN, rerun=1), CONFIG, SETTINGS,
                                                   report_dir=str(folder / "reports"))
        problems += is_exactly("differs", (out["status"], out["continue"], out["written"], out["differs"], out["ledger"]["decision"]),
                               ("ok", False, False, True, "go"))
        problems += is_exactly("the claim of the rerun", [c["step_status"] for c in calls(folder) if c["procedure"] == "finish_step"],
                               ["finished", "failed"])
        for p in (folder / "reports").iterdir():  # the person moves the files out, as the message says, and sends the same number
            p.unlink()
        again = ledger_step.write_report_with_ledger(dict(copy.deepcopy(FULL), ledger_run_key=OTHER_RUN, rerun=1), CONFIG, SETTINGS,
                                                     report_dir=str(folder / "reports"))
        problems += is_exactly("the same number again", (again["status"], again["continue"], again.get("written"), again["ledger"]["decision"],
                                                         again["ledger"]["attempts"]), ("ok", True, True, "go", 2))
    return problems


def check_a_rerun_that_found_the_same_report_ends_its_claim_as_finished():
    with fake_ledger() as folder:
        write(folder, folder)
        out = ledger_step.write_report_with_ledger(dict(copy.deepcopy(FULL), ledger_run_key=OTHER_RUN, rerun=1), CONFIG, SETTINGS,
                                                   report_dir=str(folder / "reports"))
        return is_exactly("same report", (out["status"], out["continue"], out["written"], out["already_written"], out["differs"],
                                          [c["step_status"] for c in calls(folder) if c["procedure"] == "finish_step"]),
                          ("ok", True, False, True, False, ["finished", "finished"]))


LOGIN_SCRIPT = cb.MC / "ledger_login.sql"
PASSWORD_VARIABLE = "$(LedgerPassword)"
PASSWORD_LINE = "PASSWORD = N'$(LedgerPassword)',"
# sqlcmd scripting variables are not case sensitive, and neither are the names of Windows environment variables, so every search
# for the variable ignores case (from the review of PR 52).
VARIABLE_ANY_CASE = re.compile(re.escape(PASSWORD_VARIABLE), re.IGNORECASE)
# The code of the guard batch with its comments removed, as it must stand in ledger_login.sql: one text, so that the login it names,
# the order of the disable and the throw, and the conditions of the three arms are all pinned (from the review of PR 52).
GUARD_CODE = r"""DECLARE
    @message nvarchar(400) = NULL,
    @password nvarchar(128) = N'',
    @sql nvarchar(max) = N'';

SELECT
    @message =
        CASE
            WHEN sl.password_hash IS NULL
            THEN N'The runner cannot read the password hash of lab_ledger_writer, so the password was not checked and the login is now disabled. Run this script as a login with CONTROL SERVER (or, from SQL Server 2022, VIEW ANY CRYPTOGRAPHICALLY SECURED DEFINITION), then run ALTER LOGIN lab_ledger_writer ENABLE.'
            WHEN PWDCOMPARE(N'', sl.password_hash) = 1
            THEN N'The password of lab_ledger_writer was empty, so the login is now disabled. Set LedgerPassword, run this script again, then run ALTER LOGIN lab_ledger_writer ENABLE.'
            WHEN PWDCOMPARE(N'$' + N'(LedgerPassword)', sl.password_hash) = 1
            THEN N'The password of lab_ledger_writer was the name of the variable, so the login is now disabled. Set LedgerPassword, run this script again, then run ALTER LOGIN lab_ledger_writer ENABLE.'
        END
FROM sys.sql_logins AS sl
WHERE sl.name = N'lab_ledger_writer';

IF @message IS NOT NULL
BEGIN
    ALTER LOGIN
        lab_ledger_writer
    DISABLE;

    SELECT
        @password = CONVERT(nvarchar(64), CRYPT_GEN_RANDOM(32), 2) + N'-a!';

    SELECT
        @sql = N'ALTER LOGIN lab_ledger_writer WITH PASSWORD = N''' + @password + N''';';

    EXECUTE sys.sp_executesql
        @sql;

    THROW 50002, @message, 1;
END;"""


def login_script_text():
    return LOGIN_SCRIPT.read_text(encoding="utf-8")


def check_the_login_script_holds_the_password_only_as_the_value_of_password():
    """#47: on the lab SQL Server 2022 an Extended Events session held the password from an IF in the batch that sets it, as the
    statement and as the batch. The script has no sqlcmd to run here, so this reads the text: the variable may stand only as the
    value of PASSWORD, in the two statements that make or change the login. The empty check is a step before sqlcmd."""
    lines = [line.strip() for line in login_script_text().splitlines() if VARIABLE_ANY_CASE.search(line)]
    # The whole line, not its start: from the review of PR 52, an IF after the value on the same line was passed by a start check.
    return (is_exactly("the lines that hold the variable", [line for line in lines if line != PASSWORD_LINE], [])
            + is_exactly("the statements that set the password", len(lines), 2))


def check_the_batch_after_the_password_batch_disables_a_login_whose_password_is_the_text_of_the_variable():
    """#47, from the review of PR 52: the step before sqlcmd is the first guard, and a reader who runs sqlcmd some other way has
    none. Then the Go sqlcmd leaves the text of the variable in the script, and that text, which is in this repository, becomes
    the password of a login with the rights of the writer role. The batch after the password batch compares that text with the
    password hash of the login, and it holds no variable itself, so sqlcmd cannot replace it. It was run on the lab SQL Server
    2022 with a throwaway login: the variable unset disables the login and stops with 50002, a real password passes."""
    batches = re.split(r"^GO\s*$", login_script_text(), flags=re.M)
    password_batches = [i for i, batch in enumerate(batches) if PASSWORD_LINE in batch]
    guards = [i for i, batch in enumerate(batches) if "PWDCOMPARE" in batch]
    if len(password_batches) != 1 or guards != [password_batches[0] + 1]:
        return [f"the batches: the password batch is {password_batches}, the batches with PWDCOMPARE are {guards}, expected one each and the second right after"]
    guard = batches[guards[0]]
    code = re.sub(r"/\*.*?\*/", "", guard, flags=re.S).strip()
    return (is_exactly("the guard holds no variable", VARIABLE_ANY_CASE.search(guard) is not None, False)
            + is_exactly("the code of the guard", code, GUARD_CODE)
            # SQL Server nests block comments, so the strip above, which ends a comment at the first closing mark, does not read the
            # guard as the server does. A guard with one comment, and so one opening and one closing mark, is read the same by both
            # (from the review of PR 52, plants C1 and C2).
            + is_exactly("the comment marks of the guard", (guard.count("/*"), guard.count("*/")), (1, 1)))


def check_a_time_with_another_offset_is_sent_as_the_same_moment_in_utc():
    with fake_ledger() as folder:
        out = ledger({"call": "start_run", "run_key": RUN, "scheduled_for": "2026-12-05T09:00:00+02:00", "started_by": "schedule"})
        return (is_exactly("the call went through", out["continue"], True)
                + is_exactly("the time sent", calls(folder)[0]["scheduled_for"], "2026-12-05T07:00:00+00:00"))


def check_a_password_of_the_host_never_reaches_a_call_that_uses_windows_authentication():
    with fake_ledger() as folder:
        with mock.patch.dict(os.environ, {ledger_step.PASSWORD_ENV: "a-password-of-the-host"}):
            out = ledger({"call": "start_run", "run_key": RUN}, dict(SETTINGS, ledger_login=None, ledger_password_command=None))
            call = calls(folder)[0]
            return is_exactly("no login", (out["continue"], "-E" in call["args"], call["password_seen"]), (True, True, None))


def check_the_step_reads_the_settings_of_the_file_the_runner_was_started_with():
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "runner.json"
        config.write_text(json.dumps({"ledger_server": "server-of-the-runner-file"}))
        with mock.patch.dict(os.environ, {"STEP_RUNNER_CONFIG": str(config)}):
            return is_exactly("settings", ledger_step.mc.load_runner_config(), {"ledger_server": "server-of-the-runner-file"})


def check_the_waits_inside_a_step_stay_under_the_limit_of_the_runner_for_it():
    """One call is the password command plus sqlcmd. run-ledger makes one call. write-report-with-ledger makes two, and the write
    reads the token for at most mc_common.TOKEN_SECONDS (#648) and is otherwise quick, so it must still end under its limit: a stuck call then says so itself and the runner does not stop the step first."""
    steps = json.loads((cb.MC.parent / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]
    limits = {s["name"]: s["timeout_seconds"] for s in steps}
    one_call = ledger_step.PASSWORD_COMMAND_TIMEOUT_SECONDS + ledger_step.CALL_TIMEOUT_SECONDS
    return (is_exactly("run-ledger", one_call < limits["morning-check-run-ledger"], True)
            + is_exactly("write-report-with-ledger", 2 * one_call + mc_common.TOKEN_SECONDS < limits["morning-check-write-report-with-ledger"], True))


def check_the_report_written_through_the_ledger_hides_the_token_in_the_gates():
    """#648: the write of this step is a report too, so it gets the token reader, and the text of a gate is hidden in it."""
    problems = []
    with fake_ledger() as folder:
        full = dict(copy.deepcopy(FULL), ledger_run_key=RUN)
        full["servers"][0]["gate"] = {"status": "error", "continue": False,
                                      "messages": [f"list_servers answered error: {cb.TOKEN.upper()} tail"]}
        out = ledger_step.write_report_with_ledger(full, CONFIG, SETTINGS, report_dir=str(folder / "reports"),
                                                   token_reader=lambda: cb.TOKEN)
        problems += is_exactly("the write", (out["status"], out.get("written")), ("ok", True))
        text = Path(out["md_path"]).read_text(encoding="utf-8") if out.get("md_path") else ""
        problems += is_exactly("the message in the report", "  - `list_servers answered error: [hidden] tail`" in text.splitlines(), True)
        problems += is_exactly("a leak of the token", cb.leaks(text), [])
    return problems


def check_the_command_line_of_the_report_step_hides_the_token_of_the_runner():
    """#648: write-report-with-ledger, run as the runner runs it, reads the token with the token command of the runner (claude_cli.read_token,
    replaced here) and hides it in the gates. mc_common.main is replaced, so the input is a document and the answer is read here."""
    problems = []
    with fake_ledger() as folder:
        settings_file = folder / "runner.json"
        settings_file.write_text(json.dumps(SETTINGS))
        doc = dict(copy.deepcopy(FULL), ledger_run_key=RUN)
        doc["servers"][0]["gate"] = {"status": "error", "continue": False,
                                     "messages": [f"list_servers answered error: {cb.TOKEN.upper()} tail"]}
        answers = []

        def main(run, argv=None, strict=False):
            answers.append(run(doc, dict(CONFIG, report_dir=str(folder / "reports"))))
            return 0
        with mock.patch.dict(os.environ, {"STEP_RUNNER_CONFIG": str(settings_file)}), mock.patch.object(mc_common, "main", main), \
                mock.patch.object(build_findings.claude_cli, "load_config", lambda: {}), \
                mock.patch.object(build_findings.claude_cli, "read_token", lambda config, timeout=60: cb.TOKEN):
            code = ledger_step.main(["ledger_step.py", "write-report-with-ledger"])
        problems += is_exactly("the exit code", code, 0)
        if len(answers) != 1 or answers[0].get("status") != "ok" or not answers[0].get("md_path"):
            return problems + [f"the report was not written: {answers}"]
        text = Path(answers[0]["md_path"]).read_text(encoding="utf-8")
        problems += is_exactly("the message in the report", "  - `list_servers answered error: [hidden] tail`" in text.splitlines(), True)
        problems += is_exactly("a leak of the token", cb.leaks(text), [])
    return problems


# ----------------------------------------------- finish_run, new form: one table picks the word (#155, part 3 of #148)

REPORT_COMPLETE = {"status": "ok", "continue": True, "exit_code": 0,
                   "output": {"status": "ok", "continue": True, "findings_complete": True}}


def report_with(**output):
    """The answer of the report step with another findings_complete (or none): `findings_complete=...` replaces the field."""
    body = {"status": "ok", "continue": True, **output}
    return {"status": "ok", "continue": True, "exit_code": 0, "output": body}


def stop_with(status, outcome="stopped_here"):
    return {"step": "a-step", "status": status, "outcome": outcome}


def finish_new(workflow=None, **fields):
    """start_run, then finish_run in the new form. Returns the answer, the word the ledger got, and the calls after start_run."""
    doc = {"call": "finish_run", "run_key": RUN, **({"workflow_name": workflow} if workflow else {}), **fields}
    with fake_ledger() as folder:
        ledger({"call": "start_run", "run_key": RUN, **({"workflow_name": workflow} if workflow else {})})
        out = ledger(doc)
        sent = [c.get("run_status") for c in calls(folder)[1:]]
    return out, sent


def word_of(label, expect_word, expect_row, **fields):
    """The answer of finish_new must be ok, name the row, and send exactly the word of the table to the ledger."""
    workflow = fields.pop("workflow", None)
    out, sent = finish_new(workflow, **fields)
    return is_exactly(label, (out.get("status"), out.get("run_status"), out.get("table_row"), sent),
                      ("ok", expect_word, expect_row, [expect_word]))


def check_finish_run_new_form_a_report_that_went_on_ends_succeeded_or_incomplete():
    """No stop and the report ok: succeeded when findings_complete is the boolean true, incomplete for any other value, as the
    three wirings read it (#418). A clean stop with that report ends by the report."""
    problems = word_of("complete", "succeeded", "report_ok", stop=None, report=REPORT_COMPLETE)
    for label, value in (("false", False), ("null", None), ("text true", "true"), ("one", 1), ("a list", [True])):
        problems += word_of("findings_complete " + label, "incomplete", "report_ok", stop=None, report=report_with(findings_complete=value))
    problems += word_of("no findings_complete", "incomplete", "report_ok", stop=None, report=report_with())
    problems += word_of("clean stop, complete report", "succeeded", "report_ok", stop=stop_with("empty", "no_change"), report=REPORT_COMPLETE)
    problems += word_of("clean stop, incomplete report", "incomplete", "report_ok", stop=stop_with("ok"), report=report_with())
    return problems


def check_finish_run_new_form_a_clean_stop_ends_succeeded():
    """GW5: a stop with status ok or empty, with no report and no outcomes, ends the run succeeded when the workflow has no report
    step (M2 of the review of PR 160: for morning-check and oncall the report is missing, see the no_report check)."""
    problems = []
    for status, outcome in (("ok", "already_succeeded"), ("empty", "no_request"), ("empty", None)):
        problems += word_of(f"stop {status} {outcome}", "succeeded", "clean_stop", workflow="other-flow", stop=stop_with(status, outcome),
                            report=None)
    return problems


def check_finish_run_new_form_a_stop_with_no_report_ends_failed_for_a_workflow_with_a_report_step():
    """M2 of the review of PR 160: the report step runs after start_run on every path of morning-check and oncall, so a stop with ok
    or empty and a null report is a report that is missing, and the run ends failed. The answer `differs` of the write step is ok
    with continue false: sent as the stop, with report null by mistake, it must not end the run succeeded."""
    differs = {"step": "morning-check-write-report", "status": "ok", "outcome": "differs"}
    problems = word_of("differs as the stop, report null", "failed", "no_report", stop=differs, report=None)
    for workflow in ("morning-check", "oncall"):
        for status, outcome in (("ok", "already_succeeded"), ("empty", "no_request"), ("empty", None)):
            problems += word_of(f"{workflow} stop {status} {outcome}", "failed", "no_report", workflow=workflow, stop=stop_with(status, outcome),
                                report=None)
    problems += word_of("a report step answer is there", "incomplete", "stop_outcome", workflow="oncall", stop=stop_with("empty", "no_request"),
                        report=report_with())
    # GW32: a file's on-call flow sends {stop, report}, and the report step of on-call has no findings_complete, so the outcome of
    # the stop decides (a word of the on-call tables), where report_ok alone would end a submitted run incomplete.
    for outcome, word in (("submitted", "succeeded"), ("already_submitted", "succeeded"), ("submit_in_progress", "incomplete")):
        problems += word_of(f"oncall stop {outcome}, report went on", word, "stop_outcome", workflow="oncall", stop=stop_with("ok", outcome),
                            report=report_with())
    # GW33 point 2: a word of no table, and null, end the run failed, as R5 and oc_common.ledger_end do.
    for status in ("ok", "empty"):
        for outcome in ("differs", "reported", None):
            problems += word_of(f"oncall stop {status} {outcome}, report went on", "failed", "stop_outcome", workflow="oncall",
                                stop=stop_with(status, outcome), report=report_with())
    problems += word_of("morning-check stop submitted, report went on", "incomplete", "report_ok", stop=stop_with("ok", "submitted"),
                        report=report_with())
    return problems


def check_finish_run_new_form_oncall_with_no_stop_and_a_report_that_went_on_ends_succeeded():
    """GW33 point 1: a file's on-call flow sends stop null when every entry went on, and the report of on-call has no
    findings_complete. The went_on row ends that run succeeded, and the morning check with the same body keeps report_ok."""
    problems = word_of("oncall, no stop, report went on", "succeeded", "went_on", workflow="oncall", stop=None, report=report_with())
    problems += word_of("morning-check, no stop, same report", "incomplete", "report_ok", workflow="morning-check", stop=None,
                        report=report_with())
    problems += word_of("morning-check, no stop, complete report", "succeeded", "report_ok", workflow="morning-check", stop=None,
                        report=REPORT_COMPLETE)
    # the row is for a report that went on: a report that did not, a stop that is not clean and a list of outcomes keep their rows.
    failed_report = {"exit_code": 1, "output": None}
    problems += word_of("oncall, no stop, report did not go on", "failed", "report_failed", workflow="oncall", stop=None, report=failed_report)
    problems += word_of("oncall, no stop, no report", "failed", "nothing_ran", workflow="oncall", stop=None, report=None)
    problems += word_of("oncall, no stop, outcomes win", "failed", "outcomes", workflow="oncall", stop=None, report=report_with(),
                        outcomes=["differs"])
    return problems


def check_finish_run_new_form_a_stop_with_any_other_status_ends_failed():
    """GW9: a stop with any status but ok or empty ends the run failed, a runner-made stop (error, unavailable, a 429 answer, an
    outcome of null) included, whatever the report or the outcomes say."""
    problems = []
    for status in ("error", "unavailable", "not_collected", "precondition", "invalid", "refused", None):
        problems += word_of(f"stop {status}, outcome null", "failed", "stop_failed", stop=stop_with(status, None), report=None)
    problems += word_of("a 429 answer", "failed", "stop_failed", stop={"step": "a-step", "status": "error", "outcome": None, "http_status": 429},
                        report=None)
    problems += word_of("stop with a word of its own", "failed", "stop_failed", stop=stop_with("error", "submit_refused"), report=None)
    problems += word_of("failed stop, report complete", "failed", "stop_failed", stop=stop_with("unavailable", None), report=REPORT_COMPLETE)
    # Field-1, review of PR 160: a stop with no status is not clean, and when the stop and the report both fail the row is stop_failed.
    problems += word_of("stop with no status", "failed", "stop_failed", stop={}, report=None)
    problems += word_of("failed stop, report did not go on", "failed", "stop_failed", stop=stop_with("error", None),
                        report={**REPORT_COMPLETE, "exit_code": 1})
    problems += word_of("failed stop, clean outcomes", "failed", "stop_failed", workflow="oncall", stop=stop_with("error", None),
                        report=None, outcomes=["submitted"])
    for workflow, words in (("oncall", ["submitted"]), ("change-review", ["noted"])):
        problems += word_of(f"{workflow}: failed stop, empty outcomes", "failed", "stop_failed", workflow=workflow, stop=stop_with("error", None),
                            report=None, outcomes=[])
        problems += word_of(f"{workflow}: failed stop, outcomes with null", "failed", "stop_failed", workflow=workflow,
                            stop=stop_with("error", None), report=None, outcomes=words + [None])
    return problems


def check_finish_run_new_form_a_report_that_did_not_go_on_ends_failed():
    """The report step's answer without exit code 0, an output object, a status word and continue the boolean true is a report that
    did not go on, as the wirings end that night: failed. It beats a clean stop, and it beats outcomes that are all clean."""
    ok = REPORT_COMPLETE
    bad = {
        "exit code 1": {**ok, "exit_code": 1},
        "no exit code": {k: v for k, v in ok.items() if k != "exit_code"},
        "exit code false": {**ok, "exit_code": False},
        "exit code 0.0": {**ok, "exit_code": 0.0},
        "output null": {**ok, "output": None},
        "output not an object": {**ok, "output": "text"},
        "continue false": {**ok, "output": {**ok["output"], "continue": False}},
        "continue text true": {**ok, "output": {**ok["output"], "continue": "true"}},
        "continue one": {**ok, "output": {**ok["output"], "continue": 1}},
        "not a status word": {**ok, "output": {**ok["output"], "status": "fine"}},
        "no status": {**ok, "output": {"continue": True, "findings_complete": True}},
    }
    problems = []
    for label, report in bad.items():
        problems += word_of(label, "failed", "report_failed", stop=None, report=report)
    problems += word_of("clean stop, report did not go on", "failed", "report_failed", stop=stop_with("ok"), report=bad["exit code 1"])
    problems += word_of("clean outcomes, report did not go on", "failed", "report_failed", workflow="change-review", stop=None,
                        report=bad["continue false"], outcomes=["noted"])
    return problems


def check_finish_run_new_form_oncall_outcomes_follow_r5():
    """R5 on #126 (M3 of the review of PR 160): submitted and already_submitted end the run succeeded, an outcome whose R1 row has
    status ok or empty (a stop after the claim and before the submit) ends it incomplete, an outcome with error, unavailable or
    precondition, or a word of no table, ends it failed. The list decides before the report."""
    problems = []
    for word in ("submitted", "already_submitted"):
        problems += word_of(f"oncall {word}", "succeeded", "outcomes", workflow="oncall", stop=None, report=None, outcomes=[word])
    problems += word_of("both submit words", "succeeded", "outcomes", workflow="oncall", stop=None, report=None,
                        outcomes=["submitted", "already_submitted", "submitted"])
    for word in ("no_request", "claim_refused", "already_succeeded", "submit_in_progress"):
        problems += word_of(f"oncall {word}", "incomplete", "outcomes", workflow="oncall", stop=None, report=None, outcomes=[word])
    problems += word_of("an incomplete word with a submit word", "incomplete", "outcomes", workflow="oncall", stop=None, report=None,
                        outcomes=["submitted", "claim_refused"])
    # The error, unavailable and precondition words of R1 and of the on-call steps (oncall_claim, oncall_submit, oncall_window,
    # oncall_write_report).
    for word in ("could_not_list", "claim_not_served", "claim_failed", "submit_refused", "submit_failed", "submit_not_served",
                 "window_failed", "write_failed", "bad_input", "noted", "a_word_of_no_table"):
        problems += word_of(f"oncall {word}", "failed", "outcomes", workflow="oncall", stop=None, report=None, outcomes=[word])
    problems += word_of("one failure among submit words", "failed", "outcomes", workflow="oncall", stop=None, report=None,
                        outcomes=["submitted", "submit_refused", "already_submitted"])
    problems += word_of("a failure beats an incomplete word", "failed", "outcomes", workflow="oncall", stop=None, report=None,
                        outcomes=["claim_refused", "submit_failed"])
    problems += word_of("clean outcomes beat an incomplete report", "succeeded", "outcomes", workflow="oncall", stop=None,
                        report=report_with(), outcomes=["submitted"])
    problems += word_of("clean stop and clean outcomes", "succeeded", "outcomes", workflow="oncall", stop=stop_with("empty", "no_request"),
                        report=None, outcomes=["submitted"])
    return problems


def check_finish_run_new_form_change_review_outcomes_follow_cr6_and_cr7():
    """CR6 and CR7 on #147 section 2 and the table of #191: succeeded when every item is noted, already noted, already reviewed, too
    recent or without change, otherwise failed: a held set (a claim that is started, the run's own on a retry included) and a note that
    was not written leave a claim started, which only failed can end. Change review never ends incomplete (CR6a on #147)."""
    problems = []
    for word in ("noted", "already_noted", "already_reviewed", "too_recent", "no_change"):
        problems += word_of(f"change review {word}", "succeeded", "outcomes", workflow="change-review", stop=None, report=None, outcomes=[word])
    problems += word_of("all five words", "succeeded", "outcomes", workflow="change-review", stop=None, report=None,
                        outcomes=["noted", "already_noted", "already_reviewed", "too_recent", "no_change", "noted"])
    for word in ("held", "note_not_written", "changes_not_watched", "ledger_failed", "submitted", "a_word_of_no_table"):
        problems += word_of(f"change review {word}", "failed", "outcomes", workflow="change-review", stop=None, report=None, outcomes=[word])
    problems += word_of("one failure among noted sets", "failed", "outcomes", workflow="change-review", stop=None, report=None,
                        outcomes=["noted", "note_not_written", "too_recent"])
    problems += word_of("a held set among noted sets", "failed", "outcomes", workflow="change-review", stop=None, report=None,
                        outcomes=["noted", "held", "already_reviewed"])
    problems += word_of("a held set beside a failure", "failed", "outcomes", workflow="change-review", stop=None, report=None,
                        outcomes=["held", "note_not_written"])
    problems += word_of("noted with the run report ok", "succeeded", "outcomes", workflow="change-review", stop=None,
                        report=report_with(), outcomes=["noted"])
    problems += word_of("a held set with the run report ok", "failed", "outcomes", workflow="change-review", stop=None,
                        report=report_with(), outcomes=["held"])
    return problems


def check_finish_run_new_form_change_review_with_no_outcomes_reads_the_list_of_the_run_report():
    """#147 part 9a: a file's change review flow sends {stop, report} and no `outcomes`. The `outcomes` list of the run report's
    output decides, by outcomes_end as the outcomes row does. A report with no list, or with a value that is not a list, ends the
    run failed, findings_complete or not. The row is for change review alone, and `outcomes` given beside the report keep their row."""
    cr = "change-review"
    problems = []
    for words in (["noted"], ["no_change", "already_reviewed", "noted"], ["too_recent", "already_noted"]):
        problems += word_of(f"report outcomes {words}", "succeeded", "report_outcomes", workflow=cr, stop=None,
                            report=report_with(outcomes=words))
    for label, words in (("held", ["noted", "held"]), ("step_failed", ["step_failed"]), ("empty", []), ("a null item", ["noted", None]),
                         ("a word of no change review table", ["submitted"]), ("changes_not_watched", ["changes_not_watched"])):
        problems += word_of(f"report outcomes {label}", "failed", "report_outcomes", workflow=cr, stop=None, report=report_with(outcomes=words))
    for label, report in (("no list", report_with()), ("a null list", report_with(outcomes=None)), ("a word", report_with(outcomes="noted")),
                          ("an object", report_with(outcomes={"noted": 1})), ("no list, findings complete", report_with(findings_complete=True))):
        problems += word_of(f"report {label}", "failed", "report_outcomes", workflow=cr, stop=None, report=report)
    problems += word_of("a clean stop, the list noted", "succeeded", "report_outcomes", workflow=cr, stop=stop_with("ok", "held"),
                        report=report_with(outcomes=["noted"]))
    problems += word_of("outcomes given win", "failed", "outcomes", workflow=cr, stop=None, report=report_with(outcomes=["noted"]),
                        outcomes=["held"])
    problems += word_of("a report that did not go on", "failed", "report_failed", workflow=cr, stop=None,
                        report={"exit_code": 1, "output": {"status": "error", "continue": False, "outcomes": ["noted"]}})
    problems += word_of("morning-check keeps report_ok", "succeeded", "report_ok", workflow="morning-check", stop=None,
                        report=report_with(outcomes=["held"], findings_complete=True))
    problems += word_of("oncall keeps went_on", "succeeded", "went_on", workflow="oncall", stop=None, report=report_with(outcomes=["held"]))
    return problems


def check_finish_run_new_form_an_outcomes_list_that_is_not_clean_ends_failed():
    """M1 of the review of PR 160: an empty list, or an item that is not a word of the workflow (the null outcome of an item that a
    stop ended, a number, a boolean, a list, an object), is a list that is not clean. The run ends failed by the outcomes row, not
    as a precondition that leaves it running."""
    problems = []
    for workflow, word in (("oncall", "submitted"), ("change-review", "noted")):
        for label, outcomes in (("empty", []), ("null", [None]), ("word and null", [word, None]), ("null and word", [None, word]),
                                ("a number", [1]), ("a boolean", [True]), ("a list", [[word]]), ("an object", [{}]),
                                ("word and a number", [word, 1])):
            problems += word_of(f"{workflow} outcomes {label}", "failed", "outcomes", workflow=workflow, stop=None, report=None, outcomes=outcomes)
        problems += word_of(f"{workflow} one word", "succeeded", "outcomes", workflow=workflow, stop=None, report=None, outcomes=[word])
    return problems


def check_finish_run_new_form_a_run_with_no_stop_report_or_outcomes_ends_failed():
    """Nothing says the run's work happened, so the table does not call it a success."""
    return word_of("nothing", "failed", "nothing_ran", stop=None, report=None)


def check_finish_run_new_form_an_input_that_is_not_valid_is_a_precondition_and_sends_nothing():
    cases = {
        "no stop key": {"report": None},
        "no report key": {"stop": None},
        "stop is text": {"stop": "error", "report": None},
        "report is a list": {"stop": None, "report": [REPORT_COMPLETE]},
        "run_status with the new form": {"stop": None, "report": None, "run_status": "succeeded"},
        "outcomes with morning-check": {"stop": None, "report": None, "outcomes": ["noted"]},
        "outcomes for another workflow": {"workflow_name": "other-flow", "stop": None, "report": None, "outcomes": ["noted"]},
        "outcomes not a list": {"workflow_name": "oncall", "stop": None, "report": None, "outcomes": "submitted"},
        "outcomes an object": {"workflow_name": "change-review", "stop": None, "report": None, "outcomes": {"noted": 1}},
    }
    problems = []
    for label, fields in cases.items():
        with fake_ledger() as folder:
            out = ledger({"call": "finish_run", "run_key": RUN, **fields})
            problems += is_exactly(label, (out["status"], out["continue"], procedures(folder)), ("precondition", False, []))
    return problems


def check_finish_run_old_form_still_takes_the_word_of_the_caller_as_given():
    """#155 keeps the old form: run_status given, none of stop, report and outcomes. The word goes as given, with no table row."""
    problems = []
    for word in ("succeeded", "failed", "incomplete"):
        with fake_ledger() as folder:
            ledger({"call": "start_run", "run_key": RUN})
            out = ledger({"call": "finish_run", "run_key": RUN, "run_status": word})
            problems += is_exactly("old form " + word, (out["status"], out.get("run_status"), "table_row" in out, (calls(folder) or [{}])[-1].get("run_status")),
                                   ("ok", word, False, word))
    with fake_ledger() as folder:
        out = ledger({"call": "finish_run", "run_key": RUN})
        problems += is_exactly("no word at all", (out["status"], out["messages"], procedures(folder)),
                               ("precondition", ["run_status must be succeeded, failed or incomplete"], []))
    return problems


def check_the_effect_key_calls_of_an_engine():
    """begin_step and finish_step for a key that the engine names (the on-call submit, #133): only `go` goes on, the attempt is
    handed back, a bad field sends nothing, and a refused finish_step is an error."""
    problems = []
    key = "submit:req-1"
    begin = {"call": "begin_step", "run_key": RUN, "step_name": "oncall-submit", "effect_key": key, "stale_after_seconds": 900,
             "take_over_stale": 1}
    with fake_ledger() as folder:
        out = ledger(begin)
        problems += is_exactly("go", (out["status"], out["continue"], out["decision"], out["attempts"]), ("ok", True, "go", 1))
        problems += is_exactly("the step name is a quoted text in the T-SQL", "@step_name = N'oncall-submit'," in calls(folder)[0]["tsql"], True)
        out = ledger(begin)
        problems += is_exactly("second begin", (out["status"], out["continue"], out["decision"]), ("ok", False, "in_progress"))
        out = ledger({"call": "finish_step", "run_key": RUN, "effect_key": key, "attempt": 1, "step_status": "finished"})
        problems += is_exactly("finish", (out["status"], out["continue"]), ("ok", True))
        out = ledger(begin)
        problems += is_exactly("done", (out["status"], out["continue"], out["decision"]), ("ok", False, "already_done"))
        out = ledger({"call": "finish_step", "run_key": RUN, "effect_key": key, "attempt": 2, "step_status": "failed"})
        problems += is_exactly("refused finish", (out["status"], out["continue"]), ("error", False))
        sent = len(calls(folder))
        for label, change in (("stale 0", {"stale_after_seconds": 0}), ("stale 86401", {"stale_after_seconds": 86401}), ("stale 1.5", {"stale_after_seconds": 1.5}), ("take over 2", {"take_over_stale": 2}),
                              ("key with a quote", {"effect_key": "submit:'x"}), ("no step name", {"step_name": None}),
                              ("step name with a quote", {"step_name": "oncall'submit"}),
                              # review of PR 200, L3: a bool is not a whole number (True would go into the T-SQL as the text True)
                              ("take over true", {"take_over_stale": True}), ("stale after true", {"stale_after_seconds": True})):
            out = ledger({**begin, **change})
            problems += is_exactly(label, (out["status"], out["continue"], len(calls(folder))), ("precondition", False, sent))
        out = ledger({"call": "finish_step", "run_key": RUN, "effect_key": key, "attempt": 1, "step_status": "done"})
        problems += is_exactly("bad step_status", (out["status"], len(calls(folder))), ("precondition", sent))
        out = ledger({"call": "finish_step", "run_key": RUN, "effect_key": key, "attempt": True, "step_status": "failed"})
        problems += is_exactly("attempt true", (out["status"], len(calls(folder))), ("precondition", sent))
    return problems


def check_a_second_begin_step_from_the_same_run_for_the_same_effect_key_is_not_a_go():
    """What the ledger answers when one run begins the same effect key twice (the change review claim, #147 CR4): in_progress with the
    attempt of the first claim, never go, until the claim ends. Finished is already_done, and a claim that ended failed is a go with
    the next attempt. The call is the one of the change review, with step_name change-review-note, 1800 seconds and a take over."""
    problems = []
    key = "change-review:" + "ab" * 32
    begin = {"call": "begin_step", "run_key": RUN, "step_name": "change-review-note", "effect_key": key, "stale_after_seconds": 1800,
             "take_over_stale": 1}

    def finish(status, attempt):
        return ledger({"call": "finish_step", "run_key": RUN, "effect_key": key, "attempt": attempt, "step_status": status})

    with fake_ledger() as folder:
        first, second = ledger(begin), ledger(begin)
        problems += is_exactly("first", (first["continue"], first["decision"], first["attempts"]), (True, "go", 1))
        problems += is_exactly("second", (second["status"], second["continue"], second["decision"], second["attempts"]), ("ok", False, "in_progress", 1))
        problems += is_exactly("both calls came from one run", {c["run_key"] for c in calls(folder)}, {RUN})
        finish("failed", 1)
        third = ledger(begin)
        problems += is_exactly("after failed", (third["continue"], third["decision"], third["attempts"]), (True, "go", 2))
        finish("finished", 2)
        fourth = ledger(begin)
        problems += is_exactly("after finished", (fourth["continue"], fourth["decision"], fourth["attempts"]), (False, "already_done", 2))
    return problems


CHECKS = {name: fn for name, fn in globals().items() if name.startswith("check_")}


# ----------------------------------------------------------------------------------------- the planted defects

REAL_SQLCMD_CALL = ledger_step.sqlcmd_call


def stop_that_continues(word, message, **more):
    return {"status": word, "continue": True, **more, "messages": [message]}


def accepts_anything(name, value):
    return value


REAL_CHECK_VALUE = ledger_step.check_value
REAL_WHOLE_NUMBER = ledger_step.whole_number


REAL_N = ledger_step.n


def n_that_leaves_the_step_name_bare(text):
    return text if text == "oncall-submit" else REAL_N(text)


def step_name_is_not_checked(name, value):
    return value if name == "step_name" and isinstance(value, str) else REAL_CHECK_VALUE(name, value)


def run_key_is_not_checked_by_effect_call(name, value):
    """C61.2 on #123: effect_call takes the run key it was given, as it did before the check of #191 (run_ledger checks its own)."""
    return value if name == "run_key" and sys._getframe(1).f_code.co_name == "effect_call" else REAL_CHECK_VALUE(name, value)


def whole_number_takes_a_bool(name, value, low, high):
    return value if isinstance(value, bool) and low <= value <= high else REAL_WHOLE_NUMBER(name, value, low, high)


def key_with_the_run(doc, config):
    window_key = doc.get("run_key")
    return f"write-report:{window_key}:{doc['ledger_run_key']}", window_key


def key_ignoring_the_rerun(doc, config):
    window_key = doc.get("run_key")
    return f"write-report:{window_key}", window_key


def password_on_the_command_line(exe, settings, password, tsql):
    command = [exe, "-S", settings["ledger_server"], "-d", settings["ledger_database"], "-U", settings["ledger_login"]]
    if password is not None:
        command += ["-P", password]
    return command + ledger_step.SQLCMD_ARGS + ["-Q", "SET NOCOUNT ON; " + tsql]


def password_in_the_runner_environment(password):
    os.environ[ledger_step.PASSWORD_ENV] = password or ""
    return dict(os.environ)


def no_password_in_the_child(password):
    return dict(os.environ)


REAL_PARSE_ROW = ledger_step.parse_row
REAL_ACTION_OF = ledger_step.action_of


def no_row_is_a_go(text, procedure):
    try:
        return REAL_PARSE_ROW(text, procedure)
    except ledger_step.LedgerFailure:
        return ["go", "x", "x", "write-report", "x", "NULL", "1"] if procedure == "begin_step" else ["started", "x", "x", "x", "x", "x", "1", "schedule"]


def always_finished(out):
    return "finished"


def always_failed(out):
    return "failed"


def time_sent_as_given(value):
    return "'" + value + "'"


def always_write(decision, attempts):
    return "write"


def in_progress_is_skipped(decision, attempts):
    return "skip" if decision == "in_progress" else REAL_ACTION_OF(decision, attempts)


def already_done_is_written(decision, attempts):
    return "write" if decision == "already_done" else REAL_ACTION_OF(decision, attempts)


def stale_is_waited(decision, attempts):
    return "wait" if decision == "stale" else REAL_ACTION_OF(decision, attempts)


def failed_first_line_only(text):
    return next((line.strip() for line in text.splitlines() if line.strip()), "no output")[:200]


def files_always_there(md_path, json_path):
    return True


def failed_when_nothing_was_written(out):
    return "finished" if out.get("written") else "failed"


def password_reader_that(decode, decode_message):
    """read_password with its decode replaced: decode(bytes) gives the text, decode_message(error) the message of a refusal."""
    def read_password(settings):
        if not settings.get("ledger_login"):
            return None
        r = subprocess.run(settings["ledger_password_command"], capture_output=True)
        try:
            text = decode(r.stdout)
        except UnicodeDecodeError as e:
            raise ledger_step.LedgerFailure("unavailable", decode_message(e)) from None
        lines = text.strip().splitlines()
        if r.returncode != 0 or not lines or not lines[0].strip():
            raise ledger_step.LedgerFailure("unavailable", f"the ledger password command gave no password (exit code {r.returncode})")
        return lines[0].strip()
    return read_password


def decoded_as_the_host_does(data, **options):
    return data.decode(locale.getpreferredencoding(False), **options)


REAL_LOGIN_SCRIPT_TEXT = login_script_text


EMPTY_CHECK = ("IF N'$(LedgerPassword)' IN (N'', N'$' + N'(LedgerPassword)')",
               "    THROW 50002, N'Set the environment variable LedgerPassword before you run this script.', 1;")


def login_script_with_the_empty_check():
    return os.linesep.join(EMPTY_CHECK) + os.linesep + REAL_LOGIN_SCRIPT_TEXT()


def login_script_with_the_empty_check_on_the_password_line():
    return REAL_LOGIN_SCRIPT_TEXT().replace(
        PASSWORD_LINE, PASSWORD_LINE + " IF N'$(LedgerPassword)' = N'' THROW 50002, N'Set it.', 1;", 1)


def login_script_without_the_guard_batch():
    batches = re.split(r"^(GO\s*)$", REAL_LOGIN_SCRIPT_TEXT(), flags=re.M)
    return "".join(b for b in batches if "PWDCOMPARE" not in b)


def login_script_with_the_variable_in_the_guard():
    return REAL_LOGIN_SCRIPT_TEXT().replace("N'$' + N'(LedgerPassword)'", "N'$(LedgerPassword)'")


def login_script_with_a_guard_that_only_stops():
    return re.sub(r"ALTER LOGIN\s+lab_ledger_writer\s+DISABLE;", "", REAL_LOGIN_SCRIPT_TEXT())


def login_script_with_the_guard_before_the_password_batch():
    batches = re.split(r"^(GO\s*)$", REAL_LOGIN_SCRIPT_TEXT(), flags=re.M)
    pairs = ["".join(batches[i:i + 2]) for i in range(0, len(batches), 2)]
    guard = next(i for i, p in enumerate(pairs) if "PWDCOMPARE" in p)
    pairs[guard - 1], pairs[guard] = pairs[guard], pairs[guard - 1]
    return "".join(pairs)


GUARD_THROW = "THROW 50002, @message, 1;"


def login_script_with_a_guard_that_throws_before_the_disable():
    # From the review of PR 52: the throw ends the batch, so the disable never runs and the login keeps the text as its password.
    text = REAL_LOGIN_SCRIPT_TEXT()
    disable = re.search(r"    ALTER LOGIN\s+lab_ledger_writer\s+DISABLE;\n", text).group(0)
    return text.replace(disable, "", 1).replace(GUARD_THROW, GUARD_THROW + "\n" + disable, 1)


def login_script_with_a_guard_comment_that_names_a_glob():
    # C1: SQL Server opens a second comment at the /* of the glob, so the comment never ends and the guard never runs. The strip
    # of the test ends the comment at the first closing mark and still finds the code.
    return REAL_LOGIN_SCRIPT_TEXT().replace("/*This batch holds no password.", "/*This batch holds no password, see tests/*.py.", 1)


def login_script_with_arms_hidden_by_strings_that_hold_comment_marks():
    # C2: the first message ends with an opening mark and an added arm holds the closing mark. The strip removes both added arms,
    # and SQL Server runs them, because a mark inside a string is not a comment.
    first = "then run ALTER LOGIN lab_ledger_writer ENABLE.'"
    return REAL_LOGIN_SCRIPT_TEXT().replace(
        first, first[:-1] + "/*'\n            WHEN 1 = 1 THEN NULL\n            WHEN 2 = 2 THEN N'*/'", 1)


def login_script_with_a_guard_that_resets_the_password_before_the_disable():
    # From the review of PR 52, finding 1 (issue 65): with XACT_ABORT ON a refusal of the reset ends the batch, so the disable
    # after it never runs.
    text = REAL_LOGIN_SCRIPT_TEXT()
    disable = re.search(r"    ALTER LOGIN\s+lab_ledger_writer\s+DISABLE;\n\n", text).group(0)
    return text.replace(disable, "", 1).replace("    THROW 50002", disable + "    THROW 50002", 1)


def login_script_with_a_guard_for_another_login():
    return REAL_LOGIN_SCRIPT_TEXT().replace("WHERE sl.name = N'lab_ledger_writer'", "WHERE sl.name = N'lab_ledger_reader'", 1)


def login_script_with_the_empty_check_in_lower_case_on_the_password_line():
    return REAL_LOGIN_SCRIPT_TEXT().replace(
        PASSWORD_LINE, PASSWORD_LINE + " IF N'$(ledgerpassword)' = N'' THROW 50002, N'Set it.', 1;", 1)


def login_script_with_the_empty_arm_comparing_the_variable_in_lower_case():
    return REAL_LOGIN_SCRIPT_TEXT().replace("WHEN PWDCOMPARE(N'', sl.password_hash) = 1", "WHEN N'$(ledgerpassword)' = N''", 1)


def login_script_with_a_guard_that_runs_when_nothing_is_wrong():
    return REAL_LOGIN_SCRIPT_TEXT().replace("IF @message IS NOT NULL", "IF @message IS NULL", 1)


def login_script_with_the_guard_in_a_block_comment():
    return REAL_LOGIN_SCRIPT_TEXT().replace("IF @message IS NOT NULL", "/*IF @message IS NOT NULL", 1).replace(
        GUARD_THROW + "\nEND;", GUARD_THROW + "\nEND;*/", 1)


def login_script_without_the_arm_for_a_hash_the_runner_cannot_read():
    return re.sub(r"WHEN sl\.password_hash IS NULL\s+THEN N'[^\n]*\n\s*", "", REAL_LOGIN_SCRIPT_TEXT(), count=1)


def login_script_without_the_arm_for_an_empty_password():
    return re.sub(r"WHEN PWDCOMPARE\(N'', sl\.password_hash\) = 1\s+THEN N'[^\n]*\n\s*", "", REAL_LOGIN_SCRIPT_TEXT(), count=1)


def login_script_that_leaves_the_known_password_on_the_disabled_login():
    return re.sub(r"    EXECUTE sys\.sp_executesql\s+@sql;\n\n", "", REAL_LOGIN_SCRIPT_TEXT(), count=1)


def finished_whatever_the_write_said(out):
    return "finished" if out.get("status") == "ok" else "failed"


def finish_always_attempt_1(ledger_run_key, effect_key, attempts, finished):
    return REAL_FINISH_TSQL(ledger_run_key, effect_key, 1, finished)


def time_keeping_its_clock(value):
    return "'" + value[:19] + "+00:00'"


class RunnerConfigIgnored:
    """Stands in for mc_common: the loader reads the config.json of the repository and never the file the runner was started with."""

    @staticmethod
    def load_runner_config(path=None):
        return json.loads((cb.MC.parent / "step-runner" / "config.json").read_text(encoding="utf-8"))


def report_on_disk_that_counts_as_complete_when_unreadable(json_path):
    """The planted form of report_on_disk_is_complete: a json that cannot be read, is not an object or has no findings_complete is
    taken as a complete report. Only a findings_complete that is there and is not true counts as a gap."""
    try:
        report = json.loads(Path(json_path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return True
    return not (isinstance(report, dict) and report.get("findings_complete") is not None
                and report["findings_complete"] is not True)


def report_on_disk_that_counts_as_complete_when_it_cannot_be_read(json_path):
    """The planted form of report_on_disk_is_complete that counts an OSError (the json is there and cannot be read) as complete.
    Everything else is the rule: a json that is not json or has no findings_complete is not complete."""
    try:
        report = json.loads(Path(json_path).read_text(encoding="utf-8-sig"))
    except OSError:
        return True
    except (ValueError, RecursionError):
        return False
    return isinstance(report, dict) and report.get("findings_complete") is True


def report_on_disk_that_counts_a_permission_error_as_complete(json_path):
    """The planted form of report_on_disk_is_complete that counts only a PermissionError as complete. Every other OSError, a
    bad json and a missing findings_complete are the rule, so only the patched read of the check can catch it as root (#430)."""
    try:
        report = json.loads(Path(json_path).read_text(encoding="utf-8-sig"))
    except PermissionError:
        return True
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(report, dict) and report.get("findings_complete") is True


def report_on_disk_that_reads_the_status_word(json_path):
    """The planted form of report_on_disk_is_complete from before #431: the build_status in the json, ok or empty, is the answer."""
    try:
        report = json.loads(Path(json_path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(report, dict) and report.get("build_status") in ("ok", "empty")


def report_on_disk_that_reads_the_field_as_truthy(json_path):
    """The planted form of report_on_disk_is_complete that takes any truthy findings_complete (the text true, 1, a list)."""
    try:
        report = json.loads(Path(json_path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(report, dict) and bool(report.get("findings_complete"))


_WENT_ON = write_report.build_went_on


def went_on_for_ok_only(build):
    """The planted form of the rule that calls a build that answered empty incomplete."""
    return bool(_WENT_ON(build) and write_report.step_output(build).get("status") == "ok")


def went_on_for_any_status(build):
    """The planted form of the rule that counts any build that has a status word as complete."""
    out = write_report.step_output(build)
    return isinstance(out, dict) and out.get("status") is not None


def went_on_by_the_status_word(build):
    """The planted form of the rule before #431: ok or empty is complete, whatever continue and the exit code say."""
    out = write_report.step_output(build)
    return isinstance(out, dict) and out.get("status") in ("ok", "empty")


class HistoryLeftOut:
    """Stands in for write_report in ledger_step: the history is lost on the way."""
    key_of_window = staticmethod(write_report.key_of_window)
    report_paths = staticmethod(write_report.report_paths)
    history_of = staticmethod(write_report.history_of)
    history_failed = staticmethod(write_report.history_failed)

    @staticmethod
    def run(doc, config, report_dir=None):
        return write_report.run({k: v for k, v in doc.items() if k != "history"}, config, report_dir)


class InvestigationsLeftOut:
    """Stands in for write_report in ledger_step: the investigations are lost on the way, as in plant L2 on the line of ledger_step that
    drops the two fields of its own (#72)."""
    key_of_window = staticmethod(write_report.key_of_window)
    report_paths = staticmethod(write_report.report_paths)
    history_of = staticmethod(write_report.history_of)
    history_failed = staticmethod(write_report.history_failed)

    @staticmethod
    def run(doc, config, report_dir=None):
        return write_report.run({k: v for k, v in doc.items() if k != "investigations"}, config, report_dir)


def history_failed_that_trusts_ok_and_empty_without_stored(h):
    """The planted form of the rule before round 1 of PR 604: ok and empty are an updated history whatever `stored` says."""
    if not isinstance(h, dict) or h.get("ran") is not True:
        return False
    status = h.get("status")
    return not (status in write_report.OK_WORDS or (status in write_report.COULD_NOT_COMPARE and h.get("stored") is True))


def history_failed_that_names_only_the_words_the_step_gives(h):
    """The planted form of a rule that fails a history for precondition and error only, so a word the step never gives passes."""
    if not isinstance(h, dict) or h.get("ran") is not True:
        return False
    status = h.get("status")
    return status in ("precondition", "error") or (status in write_report.COULD_NOT_COMPARE and h.get("stored") is not True)


REAL_FINISH_TSQL = ledger_step.finish_tsql

REAL_PICK = ledger_step.pick_run_status
REAL_WENT_ON = ledger_step.report_went_on
REAL_OUTCOMES_END = ledger_step.outcomes_end


def pick_ignoring_a_stop_that_has_a_report_or_outcomes(doc, workflow):
    if doc.get("report") is not None or doc.get("outcomes") is not None:
        doc = {**doc, "stop": None}
    return REAL_PICK(doc, workflow)


def pick_ignoring_the_stop(doc, workflow):
    return REAL_PICK({**doc, "stop": None}, workflow)


def pick_with_a_stop_with_no_status_ignored(doc, workflow):
    stop = doc.get("stop")
    if isinstance(stop, dict) and "status" not in stop:
        doc = {**doc, "stop": None}
    return REAL_PICK(doc, workflow)


def pick_with_the_report_failed_row_before_the_stop_failed_row(doc, workflow):
    report = doc.get("report")
    if isinstance(report, dict) and not REAL_WENT_ON(report):
        return "failed", "report_failed"
    return REAL_PICK(doc, workflow)


def report_went_on_with_an_exit_code_that_equals_zero(report):
    output = report.get("output")
    return (report.get("exit_code") == 0 and isinstance(output, dict) and output.get("status") in ledger_step.STATUS_WORDS
            and output.get("continue") is True)


def report_ok_of(doc):
    return ("succeeded" if ledger_step.findings_are_complete(doc["report"]) else "incomplete"), "report_ok"


def pick_without_the_went_on_row(doc, workflow):
    word, row = REAL_PICK(doc, workflow)
    return report_ok_of(doc) if row == "went_on" else (word, row)


def pick_with_the_word_test_of_stop_outcome(doc, workflow):
    """The old stop_outcome row: it decided only for a word of the on-call tables, so any other word fell to report_ok."""
    word, row = REAL_PICK(doc, workflow)
    known = ledger_step.CLEAN_OUTCOMES["oncall"] + ledger_step.INCOMPLETE_OUTCOMES["oncall"]
    if row == "stop_outcome" and doc["stop"].get("outcome") not in known:
        return report_ok_of(doc)
    return word, row


def pick_with_a_clean_stop_failed(doc, workflow):
    word, row = REAL_PICK(doc, workflow)
    return ("failed", row) if row == "clean_stop" else (word, row)


def pick_with_nothing_ran_succeeded(doc, workflow):
    word, row = REAL_PICK(doc, workflow)
    return ("succeeded", row) if row == "nothing_ran" else (word, row)


def pick_with_the_report_never_incomplete(doc, workflow):
    word, row = REAL_PICK(doc, workflow)
    return ("succeeded", row) if row == "report_ok" else (word, row)


def pick_with_the_report_before_the_outcomes(doc, workflow):
    report = doc.get("report")
    if isinstance(report, dict) and REAL_WENT_ON(report):
        doc = {**doc, "outcomes": None}
    return REAL_PICK(doc, workflow)


def pick_that_always_succeeds(doc, workflow):
    return "succeeded", "report_ok"


def report_went_on_ignoring_the_status_word(report):
    output = report.get("output")
    return report.get("exit_code") == 0 and isinstance(output, dict) and output.get("continue") is True


def report_went_on_ignoring_the_exit_code(report):
    output = report.get("output")
    return isinstance(output, dict) and output.get("status") in ledger_step.STATUS_WORDS and output.get("continue") is True


def report_went_on_ignoring_continue(report):
    output = report.get("output")
    return report.get("exit_code") == 0 and isinstance(output, dict) and output.get("status") in ledger_step.STATUS_WORDS


def findings_complete_when_truthy(report):
    return bool(report["output"].get("findings_complete"))


def findings_never_complete(report):
    return False


def outcomes_succeed_when_any_is_clean(outcomes, workflow):
    return "succeeded" if any(o in ledger_step.CLEAN_OUTCOMES[workflow] for o in outcomes) else "failed"


def outcomes_that_succeed_when_empty(outcomes, workflow):
    return "succeeded" if not outcomes else REAL_OUTCOMES_END(outcomes, workflow)


def outcomes_that_skip_an_item_that_is_not_text(outcomes, workflow):
    return REAL_OUTCOMES_END([o for o in outcomes if isinstance(o, str)], workflow)


def pick_with_outcomes_that_are_not_a_list_taken_as_one_word(doc, workflow):
    if isinstance(doc.get("outcomes"), str):
        doc = {**doc, "outcomes": [doc["outcomes"]]}
    return REAL_PICK(doc, workflow)


def pick_with_incomplete_outcomes_succeeded(doc, workflow):
    word, row = REAL_PICK(doc, workflow)
    return ("succeeded", row) if row == "outcomes" and word == "incomplete" else (word, row)


def pick_with_incomplete_outcomes_failed(doc, workflow):
    word, row = REAL_PICK(doc, workflow)
    return ("failed", row) if row == "outcomes" and word == "incomplete" else (word, row)


def pick_with_no_report_succeeded(doc, workflow):
    word, row = REAL_PICK(doc, workflow)
    return ("succeeded", row) if row == "no_report" else (word, row)


def list_of_the_report(doc):
    report = doc.get("report")
    output = report.get("output") if isinstance(report, dict) else None
    return output.get("outcomes") if isinstance(output, dict) else None


def pick_without_the_report_outcomes_row(doc, workflow):
    word, row = REAL_PICK(doc, workflow)
    return report_ok_of(doc) if row == "report_outcomes" else (word, row)


def pick_with_a_missing_report_list_read_by_findings_complete(doc, workflow):
    word, row = REAL_PICK(doc, workflow)
    if row == "report_outcomes" and not isinstance(list_of_the_report(doc), list):
        return report_ok_of(doc)[0], row
    return word, row


def pick_with_the_report_list_succeeded_when_any_word_is_clean(doc, workflow):
    word, row = REAL_PICK(doc, workflow)
    if row == "report_outcomes" and isinstance(list_of_the_report(doc), list):
        return outcomes_succeed_when_any_is_clean(list_of_the_report(doc), workflow), row
    return word, row


def pick_with_the_report_list_for_every_workflow(doc, workflow):
    word, row = REAL_PICK(doc, workflow)
    if row in ("report_ok", "went_on") and isinstance(list_of_the_report(doc), list):
        return REAL_OUTCOMES_END(list_of_the_report(doc), "change-review"), "report_outcomes"
    return word, row


def pick_with_the_report_list_before_the_given_outcomes(doc, workflow):
    report = doc.get("report")
    if workflow == "change-review" and isinstance(report, dict) and REAL_WENT_ON(report) and isinstance(list_of_the_report(doc), list):
        doc = {**doc, "outcomes": None}
    return REAL_PICK(doc, workflow)


class EveryWord:
    def __contains__(self, word):
        return True


def outcomes_end_by_one_table(outcomes, workflow):
    union = sum(ledger_step.CLEAN_OUTCOMES.values(), ())
    return "succeeded" if outcomes and all(o in union for o in outcomes) else "failed"


def words_with(table, workflow, **change):
    """A table of outcome words (CLEAN_OUTCOMES or INCOMPLETE_OUTCOMES) with the words of one workflow replaced: drop=<word> leaves
    one out, add=<word> adds one."""
    words = list(table[workflow])
    if "drop" in change:
        words.remove(change["drop"])
    if "add" in change:
        words.append(change["add"])
    return {**table, workflow: tuple(words)}


def clean_outcomes_with(workflow, **change):
    return words_with(ledger_step.CLEAN_OUTCOMES, workflow, **change)


def incomplete_outcomes_with(workflow, **change):
    return words_with(ledger_step.INCOMPLETE_OUTCOMES, workflow, **change)


# (what went wrong, the name in ledger_step, the replacement, the check that catches it)
ORIGINAL_CLAIM_AND_WRITE = ledger_step.claim_and_write
DEFECTS = [
    ("a stop answers continue true", "stop", stop_that_continues, "check_an_error_of_the_ledger_stops"),
    ("a stop answers continue true, for a timeout", "stop", stop_that_continues, "check_a_timeout_stops_and_is_not_an_error_of_the_ledger"),
    ("a value is not checked against the character rule", "check_value", accepts_anything,
     "check_a_value_that_fails_the_character_rule_never_reaches_the_tsql"),
    ("the time is sent as given, so the offset is not required and a quote can reach the T-SQL", "tsql_time", time_sent_as_given,
     "check_a_bad_time_or_started_by_never_reaches_the_tsql"),
    ("the effect key holds the run key", "effect_key_of", key_with_the_run, "check_a_second_run_of_the_window_gets_already_done_and_writes_nothing"),
    ("the effect key leaves out the rerun", "effect_key_of", key_ignoring_the_rerun, "check_a_rerun_claims_its_own_key_and_writes_again"),
    ("the password is on the command line", "command_line", password_on_the_command_line,
     "check_the_password_reaches_only_the_sqlcmd_child_environment"),
    ("the password is set in the environment of the runner", "child_env", password_in_the_runner_environment,
     "check_the_password_reaches_only_the_sqlcmd_child_environment"),
    ("the child does not get the password", "child_env", no_password_in_the_child,
     "check_the_password_reaches_only_the_sqlcmd_child_environment"),
    ("an answer with no result row counts as a go", "parse_row", no_row_is_a_go, "check_an_answer_with_no_row_stops"),
    ("an exit code is not an error", "call_failed", lambda returncode: False, "check_an_error_of_the_ledger_stops"),
    ("every decision lets the report be written", "action_of", always_write, "check_a_claim_that_is_in_progress_writes_nothing"),
    ("a second begin of the same run and key is a go", "action_of", always_write,
     "check_a_second_begin_step_from_the_same_run_for_the_same_effect_key_is_not_a_go"),
    ("every decision lets the report be written, stale too", "action_of", always_write, "check_a_stale_answer_writes_nothing"),
    ("in_progress skips the write and says the night is done", "action_of", in_progress_is_skipped,
     "check_a_claim_that_is_in_progress_writes_nothing"),
    ("already_done writes again", "action_of", already_done_is_written, "check_a_second_run_of_the_window_gets_already_done_and_writes_nothing"),
    ("stale waits as in_progress does, so a person is not told to look", "action_of", stale_is_waited, "check_a_stale_answer_writes_nothing"),
    ("the claim always ends as finished", "step_status_of", always_finished,
     "check_a_failed_write_ends_the_claim_as_failed_so_the_next_call_may_write"),
    ("the claim always ends as failed", "step_status_of", always_failed, "check_a_second_run_of_the_window_gets_already_done_and_writes_nothing"),
    ("the first line of an error is all that is kept, and it is only the header", "error_lines", failed_first_line_only,
     "check_an_error_of_the_ledger_stops"),
    ("a claim that is done counts as written when the files are gone", "report_files_are_there", files_always_there,
     "check_a_claim_that_is_done_with_no_files_in_the_report_folder_is_an_error_and_never_a_go_on"),
    ("a different report ends the claim as finished", "step_status_of", finished_whatever_the_write_said,
     "check_a_rerun_that_found_a_different_report_ends_its_claim_as_failed_so_the_next_rerun_of_that_number_writes"),
    ("finish_step always sends attempt 1", "finish_tsql", finish_always_attempt_1,
     "check_a_failed_write_ends_the_claim_as_failed_so_the_next_call_may_write"),
    ("a time with another offset keeps its clock and is sent as UTC", "tsql_time", time_keeping_its_clock,
     "check_a_time_with_another_offset_is_sent_as_the_same_moment_in_utc"),
    ("the child keeps the password of the host", "child_env", no_password_in_the_child,
     "check_a_password_of_the_host_never_reaches_a_call_that_uses_windows_authentication"),
    ("the loader of the settings ignores the file the runner was started with", "mc", RunnerConfigIgnored,
     "check_the_step_reads_the_settings_of_the_file_the_runner_was_started_with"),
    ("a claim ends as failed for every call that wrote nothing, a rerun that found the same report included", "step_status_of",
     failed_when_nothing_was_written, "check_a_rerun_that_found_the_same_report_ends_its_claim_as_finished"),
    ("the login script checks the password in an IF of the batch that sets it", (sys.modules[__name__], "login_script_text"),
     login_script_with_the_empty_check, "check_the_login_script_holds_the_password_only_as_the_value_of_password"),
    # From the review of PR 52.
    ("the empty check comes back on the line that holds the password", (sys.modules[__name__], "login_script_text"),
     login_script_with_the_empty_check_on_the_password_line, "check_the_login_script_holds_the_password_only_as_the_value_of_password"),
    ("the login script has no batch that fails closed for the text of the variable", (sys.modules[__name__], "login_script_text"),
     login_script_without_the_guard_batch, "check_the_batch_after_the_password_batch_disables_a_login_whose_password_is_the_text_of_the_variable"),
    ("the guard batch holds the variable, so sqlcmd replaces it", (sys.modules[__name__], "login_script_text"),
     login_script_with_the_variable_in_the_guard, "check_the_batch_after_the_password_batch_disables_a_login_whose_password_is_the_text_of_the_variable"),
    ("the guard batch stops and leaves the login enabled", (sys.modules[__name__], "login_script_text"),
     login_script_with_a_guard_that_only_stops, "check_the_batch_after_the_password_batch_disables_a_login_whose_password_is_the_text_of_the_variable"),
    ("the guard batch runs before the password batch", (sys.modules[__name__], "login_script_text"),
     login_script_with_the_guard_before_the_password_batch, "check_the_batch_after_the_password_batch_disables_a_login_whose_password_is_the_text_of_the_variable"),
    # From the second review of PR 52. The names in brackets are the plants of the two reviews.
    ("the guard throws before it disables the login, so the login keeps the text as its password [N5, G4]", (sys.modules[__name__], "login_script_text"),
     login_script_with_a_guard_that_throws_before_the_disable, "check_the_batch_after_the_password_batch_disables_a_login_whose_password_is_the_text_of_the_variable"),
    # From the third review of PR 52 (issue 65). The reset before the disable is the one finding 1 names.
    ("the guard resets the password before it disables the login, so a refused reset leaves it enabled [C-order]", (sys.modules[__name__], "login_script_text"),
     login_script_with_a_guard_that_resets_the_password_before_the_disable, "check_the_batch_after_the_password_batch_disables_a_login_whose_password_is_the_text_of_the_variable"),
    ("the comment of the guard names a glob, which opens a second comment [C1]", (sys.modules[__name__], "login_script_text"),
     login_script_with_a_guard_comment_that_names_a_glob, "check_the_batch_after_the_password_batch_disables_a_login_whose_password_is_the_text_of_the_variable"),
    ("two strings that hold comment marks hide an arm that the server runs [C2]", (sys.modules[__name__], "login_script_text"),
     login_script_with_arms_hidden_by_strings_that_hold_comment_marks, "check_the_batch_after_the_password_batch_disables_a_login_whose_password_is_the_text_of_the_variable"),
    ("the guard looks at another login [N6, G1]", (sys.modules[__name__], "login_script_text"),
     login_script_with_a_guard_for_another_login, "check_the_batch_after_the_password_batch_disables_a_login_whose_password_is_the_text_of_the_variable"),
    ("the empty check comes back on the password line, with the variable in lower case [S5]", (sys.modules[__name__], "login_script_text"),
     login_script_with_the_empty_check_in_lower_case_on_the_password_line, "check_the_login_script_holds_the_password_only_as_the_value_of_password"),
    ("the empty arm of the guard compares the variable in lower case [S9]", (sys.modules[__name__], "login_script_text"),
     login_script_with_the_empty_arm_comparing_the_variable_in_lower_case, "check_the_batch_after_the_password_batch_disables_a_login_whose_password_is_the_text_of_the_variable"),
    ("the guard runs when nothing is wrong [G2]", (sys.modules[__name__], "login_script_text"),
     login_script_with_a_guard_that_runs_when_nothing_is_wrong, "check_the_batch_after_the_password_batch_disables_a_login_whose_password_is_the_text_of_the_variable"),
    ("the code of the guard is inside a block comment [G5]", (sys.modules[__name__], "login_script_text"),
     login_script_with_the_guard_in_a_block_comment, "check_the_batch_after_the_password_batch_disables_a_login_whose_password_is_the_text_of_the_variable"),
    ("the guard has no arm for a hash that the runner cannot read", (sys.modules[__name__], "login_script_text"),
     login_script_without_the_arm_for_a_hash_the_runner_cannot_read, "check_the_batch_after_the_password_batch_disables_a_login_whose_password_is_the_text_of_the_variable"),
    ("the guard has no arm for an empty password", (sys.modules[__name__], "login_script_text"),
     login_script_without_the_arm_for_an_empty_password, "check_the_batch_after_the_password_batch_disables_a_login_whose_password_is_the_text_of_the_variable"),
    ("the guard leaves the known password on the login it disables", (sys.modules[__name__], "login_script_text"),
     login_script_that_leaves_the_known_password_on_the_disabled_login, "check_the_batch_after_the_password_batch_disables_a_login_whose_password_is_the_text_of_the_variable"),
    ("the password command may wait as long as a call", "PASSWORD_COMMAND_TIMEOUT_SECONDS", 60,
     "check_the_waits_inside_a_step_stay_under_the_limit_of_the_runner_for_it"),
    ("already_succeeded lets the run go on", "START_DECISIONS", ("started", "restarted", "resumed", "already_succeeded"),
     "check_already_succeeded_stops_the_run"),
    ("an unknown decision of start_run lets the run go on", "START_DECISIONS", ("started", "restarted", "resumed", "perhaps"),
     "check_an_unknown_decision_stops"),
    ("the history is left out of the fields sent to write_report", "write_report", HistoryLeftOut,
     "check_the_history_of_the_night_reaches_the_report"),
    # From the last review of PR 51 (#72): nothing pinned that the investigations, which carry each verdict, reach the report.
    ("L2 the investigations are left out of the fields sent to write_report", "write_report", InvestigationsLeftOut,
     "check_the_investigations_of_the_night_reach_the_report"),
    ("finish_run refuses the end status incomplete", "RUN_END_STATUSES", ("succeeded", "failed"),
     "check_finish_run_takes_incomplete_and_a_restart_reopens_it"),
    ("findings_complete is always true", "findings_complete", lambda doc: True,
     "check_findings_complete_follows_the_status_of_the_build"),
    ("findings_complete is false for a build that answered empty", (write_report, "build_went_on"), went_on_for_ok_only,
     "check_findings_complete_follows_the_status_of_the_build"),
    ("findings_complete is true for any build that has a status", (write_report, "build_went_on"), went_on_for_any_status,
     "check_findings_complete_follows_the_status_of_the_build"),
    # From #431 and #430 item 8.
    ("findings_complete reads the status word alone, as before #431", (write_report, "build_went_on"), went_on_by_the_status_word,
     "check_findings_complete_follows_the_status_of_the_build"),
    ("findings_complete leaves a server out of every list unseen", (write_report, "servers_left_out"), lambda build, servers: [],
     "check_findings_complete_follows_the_status_of_the_build"),
    ("a json on disk is complete by its build_status word, as before #431", "report_on_disk_is_complete",
     report_on_disk_that_reads_the_status_word, "check_already_done_takes_findings_complete_from_the_report_on_disk"),
    ("a json on disk is complete by any truthy findings_complete", "report_on_disk_is_complete",
     report_on_disk_that_reads_the_field_as_truthy, "check_only_the_boolean_true_in_the_json_on_disk_counts_as_complete"),
    ("findings_complete is left off every answer", "write_report_with_ledger",
     lambda doc, config, settings=None, report_dir=None: ledger_step.claim_and_write(doc, config, settings, report_dir),
     "check_findings_complete_follows_the_status_of_the_build"),
    # From round 1 of PR 424 (#418).
    ("findings_complete is taken from the build of this call, also for already_done", "write_report_with_ledger",
     lambda doc, config, settings=None, report_dir=None: {**ledger_step.claim_and_write(doc, config, settings, report_dir),
                                                          "findings_complete": ledger_step.findings_complete(doc)},
     "check_already_done_takes_findings_complete_from_the_report_on_disk"),
    ("a json on disk that cannot be read counts as a complete report", "report_on_disk_is_complete",
     report_on_disk_that_counts_as_complete_when_unreadable,
     "check_already_done_takes_findings_complete_from_the_report_on_disk"),
    ("a json on disk that is there and cannot be read counts as a complete report (only the OSError, not a bad json)",
     "report_on_disk_is_complete", report_on_disk_that_counts_as_complete_when_it_cannot_be_read,
     "check_a_json_that_is_there_and_cannot_be_read_is_not_complete"),
    # From round 1 of PR 440 (#430, field-2 Low 3): the part that runs as root too.
    ("a json on disk whose read raises PermissionError counts as a complete report", "report_on_disk_is_complete",
     report_on_disk_that_counts_a_permission_error_as_complete, "check_a_json_that_is_there_and_cannot_be_read_is_not_complete"),
    ("the json on disk is complete by its build_status word, with no field", "report_on_disk_is_complete",
     report_on_disk_that_reads_the_status_word, "check_only_the_boolean_true_in_the_json_on_disk_counts_as_complete"),
    # From round 1 of PR 604 (#494, field-2 Low 1).
    ("an ok or empty history counts as stored, whatever its stored word", (write_report, "history_failed"),
     history_failed_that_trusts_ok_and_empty_without_stored,
     "check_a_failed_history_ends_the_night_as_incomplete_and_a_history_that_was_stored_does_not"),
    ("a word the step never gives is a history that the report can stand on", (write_report, "history_failed"),
     history_failed_that_names_only_the_words_the_step_gives,
     "check_a_failed_history_ends_the_night_as_incomplete_and_a_history_that_was_stored_does_not"),
    # From #648: the write of the ledger step is a report too.
    ("the write of the ledger step gives the report no token reader", "claim_and_write",
     lambda doc, config, settings=None, report_dir=None, token_reader=None: ORIGINAL_CLAIM_AND_WRITE(doc, config, settings, report_dir),
     "check_the_report_written_through_the_ledger_hides_the_token_in_the_gates"),
    # From round 1 of PR 688: the command line of the step passes no token reader (field-2 and field-1).
    ("the command line of the report step gives the write no token reader", (write_report, "runner_token"), None,
     "check_the_command_line_of_the_report_step_hides_the_token_of_the_runner"),
    # From round 1 of PR 57 (field-1): the check looked only for words, so a changed message or a codec name passed.
    ("the message of an output that could not be decoded holds the text of the decode error", "read_password",
     password_reader_that(decoded_as_the_host_does, lambda e: f"the ledger password command gave output that could not be decoded: {e}"),
     "check_a_password_with_an_undecodable_byte_names_no_byte_and_no_position"),
    ("an output that could not be decoded is decoded with a replacement character and the step goes on", "read_password",
     password_reader_that(lambda data: decoded_as_the_host_does(data, errors="replace"), lambda e: "unused"),
     "check_a_password_with_an_undecodable_byte_names_no_byte_and_no_position"),
    # #155: one plant for each decision line of the finish_run table.
    ("a stop is ignored when a report or outcomes are given", "pick_run_status", pick_ignoring_a_stop_that_has_a_report_or_outcomes,
     "check_finish_run_new_form_a_stop_with_any_other_status_ends_failed"),
    ("a stop is ignored", "pick_run_status", pick_ignoring_the_stop, "check_finish_run_new_form_a_stop_with_any_other_status_ends_failed"),
    ("a stop with unavailable is a clean stop", "CLEAN_STOP_STATUSES", ("ok", "empty", "unavailable"),
     "check_finish_run_new_form_a_stop_with_any_other_status_ends_failed"),
    ("a stop with empty is not a clean stop", "CLEAN_STOP_STATUSES", ("ok",), "check_finish_run_new_form_a_clean_stop_ends_succeeded"),
    ("a clean stop ends the run failed", "pick_run_status", pick_with_a_clean_stop_failed,
     "check_finish_run_new_form_a_clean_stop_ends_succeeded"),
    ("a report went on with no status word", "report_went_on", report_went_on_ignoring_the_status_word,
     "check_finish_run_new_form_a_report_that_did_not_go_on_ends_failed"),
    ("a report went on with any exit code", "report_went_on", report_went_on_ignoring_the_exit_code,
     "check_finish_run_new_form_a_report_that_did_not_go_on_ends_failed"),
    ("a report went on with continue not true", "report_went_on", report_went_on_ignoring_continue,
     "check_finish_run_new_form_a_report_that_did_not_go_on_ends_failed"),
    # From the review of PR 160 (field-1): the exit code test, the stop with no status, the order of the two failing rows.
    ("a report went on with an exit code that equals 0 (false, 0.0)", "report_went_on", report_went_on_with_an_exit_code_that_equals_zero,
     "check_finish_run_new_form_a_report_that_did_not_go_on_ends_failed"),
    ("a stop with no status is ignored", "pick_run_status", pick_with_a_stop_with_no_status_ignored,
     "check_finish_run_new_form_a_stop_with_any_other_status_ends_failed"),
    ("the report_failed row comes before the stop_failed row", "pick_run_status",
     pick_with_the_report_failed_row_before_the_stop_failed_row, "check_finish_run_new_form_a_stop_with_any_other_status_ends_failed"),
    ("a report that went on is never incomplete", "pick_run_status", pick_with_the_report_never_incomplete,
     "check_finish_run_new_form_a_report_that_went_on_ends_succeeded_or_incomplete"),
    ("findings_complete counts when it is truthy", "findings_are_complete", findings_complete_when_truthy,
     "check_finish_run_new_form_a_report_that_went_on_ends_succeeded_or_incomplete"),
    ("findings are never complete", "findings_are_complete", findings_never_complete,
     "check_finish_run_new_form_a_report_that_went_on_ends_succeeded_or_incomplete"),
    ("every outcome word is clean", "CLEAN_OUTCOMES", {"oncall": EveryWord(), "change-review": EveryWord()},
     "check_finish_run_new_form_oncall_outcomes_follow_r5"),
    ("one clean outcome is enough to succeed", "outcomes_end", outcomes_succeed_when_any_is_clean,
     "check_finish_run_new_form_oncall_outcomes_follow_r5"),
    ("claim_refused is a failure for oncall", "INCOMPLETE_OUTCOMES", incomplete_outcomes_with("oncall", drop="claim_refused"),
     "check_finish_run_new_form_oncall_outcomes_follow_r5"),
    ("submit_in_progress is a failure for oncall", "INCOMPLETE_OUTCOMES", incomplete_outcomes_with("oncall", drop="submit_in_progress"),
     "check_finish_run_new_form_oncall_outcomes_follow_r5"),
    ("submit_refused is clean for oncall", "CLEAN_OUTCOMES", clean_outcomes_with("oncall", add="submit_refused"),
     "check_finish_run_new_form_oncall_outcomes_follow_r5"),
    # From the review of PR 160 (field-2): M3, the on-call words of R5 on #126.
    ("already_submitted is a failure for oncall", "CLEAN_OUTCOMES", clean_outcomes_with("oncall", drop="already_submitted"),
     "check_finish_run_new_form_oncall_outcomes_follow_r5"),
    ("submit_refused is incomplete for oncall", "INCOMPLETE_OUTCOMES", incomplete_outcomes_with("oncall", add="submit_refused"),
     "check_finish_run_new_form_oncall_outcomes_follow_r5"),
    ("an incomplete outcome ends the run succeeded", "pick_run_status", pick_with_incomplete_outcomes_succeeded,
     "check_finish_run_new_form_oncall_outcomes_follow_r5"),
    ("an incomplete outcome ends the run failed", "pick_run_status", pick_with_incomplete_outcomes_failed,
     "check_finish_run_new_form_oncall_outcomes_follow_r5"),
    # M1: an outcomes list that is not clean ends failed.
    ("an empty list of outcomes ends the run succeeded", "outcomes_end", outcomes_that_succeed_when_empty,
     "check_finish_run_new_form_an_outcomes_list_that_is_not_clean_ends_failed"),
    ("an outcome that is not text is skipped", "outcomes_end", outcomes_that_skip_an_item_that_is_not_text,
     "check_finish_run_new_form_an_outcomes_list_that_is_not_clean_ends_failed"),
    ("outcomes that are not a list are taken as one word", "pick_run_status", pick_with_outcomes_that_are_not_a_list_taken_as_one_word,
     "check_finish_run_new_form_an_input_that_is_not_valid_is_a_precondition_and_sends_nothing"),
    # M2: a stop with no report, for a workflow with a report step.
    ("a stop with no report ends the run succeeded", "pick_run_status", pick_with_no_report_succeeded,
     "check_finish_run_new_form_a_stop_with_no_report_ends_failed_for_a_workflow_with_a_report_step"),
    ("no workflow has a report step", "REPORT_WORKFLOWS", (),
     "check_finish_run_new_form_a_stop_with_no_report_ends_failed_for_a_workflow_with_a_report_step"),
    ("oncall has no report step", "REPORT_WORKFLOWS", ("morning-check",),
     "check_finish_run_new_form_a_stop_with_no_report_ends_failed_for_a_workflow_with_a_report_step"),
    ("every workflow has a report step", "REPORT_WORKFLOWS", ("morning-check", "oncall", "other-flow"),
     "check_finish_run_new_form_a_clean_stop_ends_succeeded"),
    ("too_recent is a failure for change review", "CLEAN_OUTCOMES", clean_outcomes_with("change-review", drop="too_recent"),
     "check_finish_run_new_form_change_review_outcomes_follow_cr6_and_cr7"),
    ("note_not_written is clean for change review", "CLEAN_OUTCOMES", clean_outcomes_with("change-review", add="note_not_written"),
     "check_finish_run_new_form_change_review_outcomes_follow_cr6_and_cr7"),
    ("already_reviewed is a failure for change review", "CLEAN_OUTCOMES", clean_outcomes_with("change-review", drop="already_reviewed"),
     "check_finish_run_new_form_change_review_outcomes_follow_cr6_and_cr7"),
    ("no_change is a failure for change review", "CLEAN_OUTCOMES", clean_outcomes_with("change-review", drop="no_change"),
     "check_finish_run_new_form_change_review_outcomes_follow_cr6_and_cr7"),
    ("held is incomplete for change review", "INCOMPLETE_OUTCOMES", incomplete_outcomes_with("change-review", add="held"),
     "check_finish_run_new_form_change_review_outcomes_follow_cr6_and_cr7"),
    ("already_reviewed is incomplete for change review", "INCOMPLETE_OUTCOMES", incomplete_outcomes_with("change-review", add="already_reviewed"),
     "check_finish_run_new_form_change_review_outcomes_follow_cr6_and_cr7"),
    ("noted is incomplete for change review", "INCOMPLETE_OUTCOMES", incomplete_outcomes_with("change-review", add="noted"),
     "check_finish_run_new_form_change_review_outcomes_follow_cr6_and_cr7"),
    ("the two workflows share one table of outcome words", "outcomes_end", outcomes_end_by_one_table,
     "check_finish_run_new_form_change_review_outcomes_follow_cr6_and_cr7"),
    ("the report is read before the outcomes", "pick_run_status", pick_with_the_report_before_the_outcomes,
     "check_finish_run_new_form_oncall_outcomes_follow_r5"),
    # GW33 points 1 and 2: the went_on row, and the stop_outcome row with no word test.
    ("the went_on row is missing", "pick_run_status", pick_without_the_went_on_row,
     "check_finish_run_new_form_oncall_with_no_stop_and_a_report_that_went_on_ends_succeeded"),
    ("stop_outcome keeps its word test", "pick_run_status", pick_with_the_word_test_of_stop_outcome,
     "check_finish_run_new_form_a_stop_with_no_report_ends_failed_for_a_workflow_with_a_report_step"),
    # #147 part 9a: the report_outcomes row of change review.
    ("the report_outcomes row is missing", "pick_run_status", pick_without_the_report_outcomes_row,
     "check_finish_run_new_form_change_review_with_no_outcomes_reads_the_list_of_the_run_report"),
    ("a report with no list ends by findings_complete", "pick_run_status", pick_with_a_missing_report_list_read_by_findings_complete,
     "check_finish_run_new_form_change_review_with_no_outcomes_reads_the_list_of_the_run_report"),
    ("the report list succeeds when any word is clean", "pick_run_status", pick_with_the_report_list_succeeded_when_any_word_is_clean,
     "check_finish_run_new_form_change_review_with_no_outcomes_reads_the_list_of_the_run_report"),
    ("the report list decides for every workflow", "pick_run_status", pick_with_the_report_list_for_every_workflow,
     "check_finish_run_new_form_change_review_with_no_outcomes_reads_the_list_of_the_run_report"),
    ("the report list beats the outcomes given", "pick_run_status", pick_with_the_report_list_before_the_given_outcomes,
     "check_finish_run_new_form_change_review_with_no_outcomes_reads_the_list_of_the_run_report"),
    ("a run with nothing ends succeeded", "pick_run_status", pick_with_nothing_ran_succeeded,
     "check_finish_run_new_form_a_run_with_no_stop_report_or_outcomes_ends_failed"),
    ("every new form ends succeeded", "pick_run_status", pick_that_always_succeeds,
     "check_finish_run_new_form_a_stop_with_any_other_status_ends_failed"),
    ("the new form is never taken", "NEW_FORM_FIELDS", (), "check_finish_run_new_form_a_clean_stop_ends_succeeded"),
    ("a run_status makes the call the new form", "NEW_FORM_FIELDS", ("stop", "report", "outcomes", "run_status"),
     "check_finish_run_old_form_still_takes_the_word_of_the_caller_as_given"),
    ("the step name is not checked against the character rule", "check_value", step_name_is_not_checked,
     "check_the_effect_key_calls_of_an_engine"),
    ("effect_call does not check the run key", "check_value", run_key_is_not_checked_by_effect_call,
     "check_a_run_key_that_fails_the_character_rule_never_reaches_the_tsql_of_an_effect_call"),
    ("a bool is a whole number", "whole_number", whole_number_takes_a_bool, "check_the_effect_key_calls_of_an_engine"),
    ("the step name goes into the T-SQL without its quotes", "n", n_that_leaves_the_step_name_bare, "check_the_effect_key_calls_of_an_engine"),
]


class Checks(unittest.TestCase):
    def test_every_check_finds_nothing_wrong_with_the_step(self):
        for name, fn in CHECKS.items():
            with self.subTest(check=name):
                self.assertEqual(fn(), [])

    def test_the_checks_cover_each_outcome_of_the_ledger_design(self):
        for name in ("check_start_run_decisions", "check_already_succeeded_stops_the_run", "check_an_error_of_the_ledger_stops",
                     "check_a_timeout_stops_and_is_not_an_error_of_the_ledger",
                     "check_a_value_that_fails_the_character_rule_never_reaches_the_tsql",
                     "check_the_password_reaches_only_the_sqlcmd_child_environment"):
            self.assertIn(name, CHECKS)


# The planted defects run in DEFECT_PARTS files, each every DEFECT_PARTS-th one by its index (#343), so that no file runs long on
# Windows (the same split as the plants of the Windmill push check, #720). If the parts grow long, raise DEFECT_PARTS and add
# one test_ledger_step_plants_<k>.py of 20 lines like the others: PlantedDefects fails when the files are not the parts 1 to DEFECT_PARTS.
DEFECT_PARTS = 3
DEFECT_FILE = re.compile(r"test_ledger_step_plants_(\d+)\.py")


def defects_of_part(path):
    """The defects of DEFECTS that the plants file at the path runs: part k, from the k in the file's name, is every DEFECT_PARTS-th
    defect from the index k - 1. A file that is not named for a part has none, which makes its case fail."""
    found = DEFECT_FILE.fullmatch(Path(path).name)
    return DEFECTS[int(found.group(1)) - 1::DEFECT_PARTS] if found else []


def check_planted_defects(test, defects):
    """Each defect of the list (DEFECTS, or one part of it) must fail the check that it names."""
    for description, target, replacement, check in defects:
        with test.subTest(defect=description):
            test.assertIn(check, CHECKS)
            owner, name = target if isinstance(target, tuple) else (ledger_step, target)
            with mock.patch.object(owner, name, replacement):
                try:
                    found = CHECKS[check]()
                finally:
                    os.environ.pop(ledger_step.PASSWORD_ENV, None)
            test.assertTrue(found, f"the planted defect '{description}' passed {check}")


def defects_a_part_hands_over(test, path):
    """The defects that the part file at the path hands to check_planted_defects when its test runs (#347), with the check swapped for
    one that keeps them and runs none. defects_of_part reads the number in the file name, so a body that hands over [], another
    part's defects or [:-1] is seen only here. The part imports this file by name: that name is this module, or a run as a script
    would load a second copy of DEFECTS and the ids would differ."""
    spec = importlib.util.spec_from_file_location(Path(path).stem, path)
    part = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {Path(__file__).stem: sys.modules[__name__]}):
        spec.loader.exec_module(part)
    handed = []
    with mock.patch.object(part, "check_planted_defects", lambda _test, defects: handed.extend(defects)):
        result = unittest.TestResult()
        unittest.defaultTestLoader.loadTestsFromModule(part).run(result)
    test.assertEqual((result.testsRun, result.errors, result.failures, result.skipped), (1, [], [], []), Path(path).name)
    return handed


class PlantedDefects(unittest.TestCase):
    def test_the_planted_defect_count_is_pinned(self):
        self.assertEqual(len(DEFECTS), 124)  # 107 on main before this branch, 6 of change review, 3 of the n8n on-call part, 2 of GW33, 5 of report_outcomes, 1 of #123

    def test_the_plants_files_are_the_parts_one_to_the_last_once_each_and_run_every_planted_defect_once(self):
        numbers = sorted(int(found.group(1)) for found in (DEFECT_FILE.fullmatch(p.name) for p in HERE.iterdir()) if found)
        self.assertEqual(numbers, list(range(1, DEFECT_PARTS + 1)))
        # What each part's test hands over, not what its name selects (#347): a body that hands over [], another part's defects
        # or all but the last runs a defect in no part or in two.
        ran = [defect for k in range(1, DEFECT_PARTS + 1) for defect in defects_a_part_hands_over(self, HERE / f"test_ledger_step_plants_{k}.py")]
        self.assertEqual(len(ran), len(DEFECTS))
        self.assertEqual(sorted(map(id, ran)), sorted(map(id, DEFECTS)))
        self.assertEqual(defects_of_part(HERE / "test_ledger_step_plants_x.py"), [])


@unittest.skipUnless(os.name == "nt", "the step before sqlcmd is a line for cmd.exe, so it runs only where cmd.exe is")
class LoginScriptStepBeforeSqlcmd(unittest.TestCase):
    """The line in the header of ledger_login.sql that stops a run when LedgerPassword is not set, run in cmd.exe with a stub in
    place of sqlcmd. A refusal has to leave a nonzero exit code: a window or a wrapper that reads the code (PR 31 did the same for
    the proxy password of the sql-agent install) must not read a refusal as a run that worked."""

    def line_with_a_stub(self, folder):
        line = next(text.strip() for text in login_script_text().splitlines() if text.strip().startswith("if not defined LedgerPassword"))
        before_sqlcmd, found, _ = line.partition(" else sqlcmd ")
        self.assertTrue(found, "the line has no sqlcmd after its else")
        marker, stub = os.path.join(folder, "ran.txt"), os.path.join(folder, "stub.py")
        with open(stub, "w", encoding="utf-8") as handle:
            handle.write(f"open({marker!r}, 'w').close()\n")
        return before_sqlcmd + f' else "{sys.executable}" "{stub}"', marker

    def run_line(self, line, password):
        env = {key: value for key, value in os.environ.items() if key.lower() != "ledgerpassword"}
        if password is not None:
            env["LedgerPassword"] = password
        return subprocess.run(f'cmd.exe /d /s /c "{line}"', env=env, capture_output=True, text=True, timeout=60)

    def test_a_refusal_exits_nonzero_and_does_not_start_sqlcmd(self):
        with tempfile.TemporaryDirectory() as folder:
            line, marker = self.line_with_a_stub(folder)
            done = self.run_line(line, None)
            self.assertIn("Set LedgerPassword first", done.stdout)
            self.assertEqual(done.returncode, 1)
            self.assertFalse(os.path.exists(marker), "sqlcmd was started with no password")

    def test_a_password_that_is_set_starts_sqlcmd_and_exits_zero(self):
        with tempfile.TemporaryDirectory() as folder:
            line, marker = self.line_with_a_stub(folder)
            done = self.run_line(line, "a-test-password")
            self.assertEqual(done.returncode, 0)
            self.assertTrue(os.path.exists(marker), "sqlcmd was not started with a password set")


if __name__ == "__main__":
    unittest.main()
