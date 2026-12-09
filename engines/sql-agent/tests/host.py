"""A test host for run_alarm.py: a folder with the config, the schedules, the state, a fake sqlcmd
and a fake alarm.py, and a fixed clock. Shared by test_run_alarm.py."""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import run_alarm  # noqa: E402

REAL_ALARM = os.path.join(os.path.dirname(os.path.dirname(HERE)), os.pardir, "components", "missed-run-alarm", "alarm.py")
REAL_ALARM = os.path.normpath(REAL_ALARM)
FAKE_SQLCMD = os.path.join(HERE, "fake_sqlcmd.py")
FAKE_ALARM = os.path.join(HERE, "fake_alarm.py")

MORNING = {"workflow": "morning-check", "daily_at": ["07:00"], "utc_offset": "Z", "due_within_seconds": 3600, "enabled": True}
STATE = "2026-01-14T08:10:00Z"
READ_STARTED = datetime(2026, 1, 15, 9, 10, 0, 250000, tzinfo=timezone.utc)
AS_OF = datetime(2026, 1, 15, 9, 10, 2, 750000, tzinfo=timezone.utc)
EMPTY = {"result": {"status": "empty", "runs": []}}
UNCHANGED = object()


def good_run(workflow="morning-check", scheduled="2026-01-15T07:00:00.000+00:00", key="run-1"):
    """One run record as run_ledger_read_runs returns it, on time, with enough steps to be longer than 256 characters."""
    started = scheduled.replace("T07:00:00.000", "T07:00:03.510")
    finished = scheduled.replace("T07:00:00.000", "T07:09:40.120")
    steps = [
        {"step_name": f"step-{number}", "step_status": "finished", "finished_at": scheduled.replace("T07:00:00.000", f"T07:0{number}:00.000")}
        for number in range(1, 5)
    ]
    return {
        "workflow": workflow, "run_key": key, "started_by": "schedule", "scheduled_for": scheduled, "started_at": started,
        "finished_at": finished, "status": "succeeded", "attempts": 1, "open_step": None, "steps": steps,
    }


def ledger_with(runs):
    return {"result": {"status": "ok", "runs": runs}}


class Result:
    def __init__(self, code, lines):
        self.code = code
        self.lines = lines


def windows_path():
    """PATH with the Windows system folder first. A test run started from Git Bash finds GNU whoami first, which does not take /user,
    and the check then does not know the account of the job (#488). The job on a real host runs with the Windows PATH."""
    system = os.path.join(os.environ.get("SystemRoot", "C:\\Windows"), "System32")
    return system + os.pathsep + os.environ.get("PATH", "")


def windows_tool(name):
    """A program of Windows by its full path, as the job calls it. The host does not use run_alarm.py for this, so a plant of the job's lookup
    cannot change how the test sets up its folders."""
    return os.path.join(os.environ.get("SystemRoot", "C:\\Windows"), "System32", name)


def windows_account_sid():
    shown = subprocess.run([windows_tool("whoami.exe"), "/user", "/fo", "csv", "/nh"], capture_output=True, check=True, text=True).stdout
    return shown.strip().strip('"').split('","')[-1]


def step_environment(source):
    """The environment of the test process without any variable whose name starts with SQLCMD, in any case."""
    return {name: value for name, value in source.items() if not name.upper().startswith("SQLCMD")}


class Host:
    def __init__(self, schedules=None, state=STATE, ledger=None, config=None, alarm=None, real_acl=False, folder=None):
        # folder is the folder to make the host's folder in, for a case about the folders above an install.
        self.directory = tempfile.TemporaryDirectory(dir=folder)
        # The check reads each path as the file it really is, so the folder is named by its real path.
        self.path = os.path.realpath(self.directory.name)
        # The check of who can write the files is off for a host, because the repo files that it names belong to whoever
        # cloned it. A host with real_acl keeps its own copy of run_alarm.py and alarm.py in its folder, with the rights
        # of a good install, and runs the check as it is (#488).
        self.real_acl = real_acl
        self.schedules = [MORNING] if schedules is None else schedules
        self.ledger = ledger or {}
        self.alarm = alarm
        self.config = {"server": "test-server", "sqlcmd": [sys.executable, FAKE_SQLCMD], "alarm_script": REAL_ALARM}
        if alarm is not None:
            self.config["alarm_script"] = FAKE_ALARM
        self.config.update(config or {})
        if real_acl:
            self.copy_scripts()
        self.write("schedules.json", self.schedules)
        if state is not None:
            self.write("state.json", {"check_from": state})
        self.write("alarm-host.json", self.config)
        self.environment = {}
        if real_acl:
            if os.name == "nt":
                self.environment["PATH"] = windows_path()
            self.lock_down()

    def copy_scripts(self):
        """Copies of run_alarm.py and alarm.py in the folder, which lock_down gives the rights of a good install."""
        shutil.copyfile(run_alarm.SELF, self.where("run_alarm.py"))
        shutil.copyfile(REAL_ALARM, self.where("alarm.py"))
        if self.alarm is None:
            self.config["alarm_script"] = "alarm.py"

    def lock_down(self, path=None):
        """The rights of a good install: only the owner can write the folder or any file in it. path is another folder to give them."""
        path = path or self.path
        if os.name == "nt":
            # The folder and every file in it: no inherited entry, and full control for SYSTEM, administrators and this account only.
            sid = windows_account_sid()
            icacls = windows_tool("icacls.exe")
            for command in (
                [icacls, path, "/inheritance:r"],
                [icacls, path, "/grant:r", "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F", f"*{sid}:(OI)(CI)F"],
            ):
                subprocess.run(command, capture_output=True, check=True)
            return
        os.chmod(path, 0o755)
        for name in os.listdir(path):
            os.chmod(os.path.join(path, name), 0o644)

    def close(self):
        self.directory.cleanup()

    def where(self, name):
        return os.path.join(self.path, name)

    def write(self, name, doc):
        with open(self.where(name), "w", encoding="utf-8") as handle:
            handle.write(doc if isinstance(doc, str) else json.dumps(doc))

    def read(self, name):
        try:
            with open(self.where(name), encoding="utf-8") as handle:
                return handle.read()
        except FileNotFoundError:
            return None

    def read_json(self, name):
        text = self.read(name)
        return None if text is None else json.loads(text)

    def lines_of(self, name):
        text = self.read(name)
        return [] if text is None else text.splitlines()

    def scenario(self):
        workflows = {}
        for schedule in self.schedules:
            if isinstance(schedule, dict) and schedule.get("workflow") not in workflows:
                workflows[schedule["workflow"]] = self.ledger.get(schedule["workflow"], EMPTY)
        self.write(
            "sqlcmd-scenario.json",
            {"calls": self.where("calls.jsonl"), "events": self.where("events.txt"), "workflows": workflows},
        )
        self.environment["FAKE_SQLCMD_SCENARIO"] = self.where("sqlcmd-scenario.json")
        if self.alarm is not None:
            self.write("alarm-scenario.json", dict(self.alarm, copy_to=self.where("alarm-saw.json"), environment_to=self.where("alarm-environment.json")))
            self.environment["FAKE_ALARM_SCENARIO"] = self.where("alarm-scenario.json")

    def run(self, times=(READ_STARTED, AS_OF), argv=None, patches=()):
        """Run one check with a clock that returns times, one for each call. Return a Result."""
        self.scenario()
        clock = iter(times)

        def tick():
            with open(self.where("events.txt"), "a", encoding="utf-8") as handle:
                handle.write("clock\n")
            return next(clock)

        stdout = io.StringIO()
        arguments = ["run_alarm.py", "--config", self.where("alarm-host.json")] if argv is None else argv
        # No SQLCMD variable in the shell that runs the test reaches a case: a case sets the ones it needs in self.environment.
        environment = step_environment(os.environ)
        environment.update(self.environment)
        with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(run_alarm, "utc_now", tick):
            stack = []
            if self.real_acl:
                stack.append(mock.patch.object(run_alarm, "SELF", self.where("run_alarm.py")))
            else:
                stack.append(mock.patch.object(run_alarm, "others_can_write", lambda path, parent=False: None))
            stack.extend(mock.patch.object(run_alarm, target, replacement) for target, replacement in patches)
            for patch in stack:
                patch.start()
            try:
                code = run_alarm.main(arguments, stdout)
            finally:
                for patch in reversed(stack):
                    patch.stop()
        return Result(code, stdout.getvalue().splitlines())

    def calls(self):
        return [json.loads(line) for line in self.lines_of("calls.jsonl")]

    def events(self):
        return self.lines_of("events.txt")

    def state(self):
        doc = self.read_json("state.json")
        return None if doc is None else doc["check_from"]

    def sent(self):
        doc = self.read_json("sent.json")
        return None if doc is None else [[entry["code"], entry["workflow"], entry["scheduled_for"]] for entry in doc["sent"]]

    def output(self):
        return self.read_json("last-output.json")
