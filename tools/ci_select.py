"""CI helper for .github/workflows/ci.yml: which test files a change needs, how to pack them into shards, and how to run them.

    python tools/ci_select.py plan --event pull_request --draft true --base-ref main
    CI_TEST_FILES='["<test file>", "<test file>"]' CI_TEST_COUNT=2 python tools/ci_select.py run

`plan` reads the changed paths (git diff from the merge base of the base and HEAD, none for scope full), picks the test files,
packs them into at most 8 shards (5 when the run has several Pythons) for each operating system by the seconds in tools/ci_weights.json, and writes the matrix to
$GITHUB_OUTPUT. When the Linux files fit one shard on one Python and no Windows or SQL Server job is needed, the plan job runs
them itself (the `inline` outputs). That holds for a draft pull request with no server file selected, and for a manual run with
windows no and no server file: every code change selects the two server files, a pull request that is ready names Windows files
and a run of four Pythons has four jobs, so no other run is inline. `run` runs the given files one after the other, prints one line for each
(OK, FAIL or SKIP and the seconds) and writes the last lines of a failed file to the job summary. Python 3.10 or later,
standard library only.

What starts a run, and with which scope and windows input (settings_for), against which base (base_for):
- A pull request (opened, pushed to, reopened, marked ready): scope changed against the base branch of the pull request. A draft
  has windows no, so Linux only. A pull request that is not a draft has windows auto. Which Pythons run is in the next section.
- A push to main: scope changed, windows auto, against the commit before the push, to catch what a merge did to the tests.
- A push to a train/** branch: scope changed, windows auto, against main, so a merge train is one push.
- workflow_dispatch: the inputs scope and windows (changed and auto when empty), against main. A manual run that finds no changed
  path (a run on main) runs as scope full, so it never reads the empty list as documentation only (scope_for_changes).
- The daily schedule: scope full, windows yes.
The plan names the Windows files of a ready pull request, a push, the schedule, and a manual run with auto or yes, but the workflow
starts the Windows job only for a pull request (the plan names none for a draft), a push to main, the daily schedule and a manual run
with windows yes (#554, #173). A push to a train/** branch never runs it.

Pythons (pythons_for, windows_pythons_for). The Actions budget is small, so four Pythons run only where they prove a release. Linux
runs 3.10, 3.11, 3.12 and 3.13 as parallel jobs for the daily schedule and a manual run with scope full. A push to main or to a
train branch (the merge run) runs 3.13. Every pull request event, ready_for_review included, runs 3.10 only, except a pull request
that changes engines/langgraph/requirements.txt or requirements-py310.txt, which runs 3.10 and 3.13 so each file is installed by a pull
request. A manual run with scope changed runs 3.10 only (the run of a plant). Windows runs 3.13 alone for a ready pull request and for
a push to main, and 3.10 and 3.13 for the daily schedule and a manual run with windows yes (#173). Each job is named for its shard and Python, and `check` requires each job the plan
named to have succeeded. A job also gets EXPECTED_PYTHON, and `run` fails before any file when the Python it runs is another one
(#554). A run of one Python packs its Linux files into at most 8 shards, a run of several into at most 5 (shard_cap).

What the pull request gate skips (gate_skips): the merge run (a push to main or to a train branch), a manual run and the schedule
run all of it.
- The three plant-only Windmill files run on a pull request only when it changes a path they read or import: a file under
  engines/windmill or one of PLANT_INPUTS (the morning-check engine and the folders it imports, the step runner's files, the n8n
  morning-check wiring, the workflow files the flow tests build flows from and the workflow checker that push.py runs on them).
- Python 3.13 runs on a pull request only when it changes one of the two LangGraph requirements files (REQUIREMENTS_FILES).
- components/overnight-events-reader/test-restart.sql runs on a pull request only when it changes a file under
  components/overnight-events-reader or .github/workflows/ci.yml. The plan writes the `sql_restart` output for the step.
- tools/test_ci_select.py is in no shard on any event (NOT_SHARDED): the plan job runs it first.
The plan summary lists what the run skips and why.

What runs (the rules the cases in tools/test_ci_select.py pin):
- Scope full, and any change that is not documentation only, run every test file, less what the pull request gate skips. The one
  rule has no map of dependents: a test can read code through an import that no map of folders follows (#554). A rename counts as
  the delete of its old path and the add of its new one, so a move out of a folder is a change to that folder.
- Documentation only is a .md file in the top folder (README.md, CONTRIBUTING.md and their like), which no test reads. A change of
  such files alone runs no test file. A .md file in a component or engine folder is read by tests, so it runs every file.
- A git error while reading the changes runs every file.
- Windows input no runs no Windows file. Inputs yes and auto run the whole Windows set (WINDOWS_SET) among the selected files, so
  a ready pull request and a push run every Windows file whenever a test file runs.
- The `ci-ok` job of the workflow runs `check` on the results of the other jobs and fails when a job the plan asked for did not
  succeed, or when a change that is not documentation selected no file. A draft pull request has no Windows job, so its job reports
  under the name ci-draft and only a run that can include Windows reports as ci-ok.
- The plan job first runs tools/test_ci_select.py, so a change to this script that called itself documentation fails the plan job
  and so ci-ok (#558). The step fails unless the unittest summary, read from stderr alone, holds `Ran N tests` with N above 0 and
  ends in a plain `OK` line, so a change that quits with 0 at load or skips every case fails it too. A step that finds no such
  line still prints its reason (#572).
- `run` fails a file that exits 0 and prints a FAILED summary, and a file that imports unittest and prints no `Ran N tests` line
  (no unittest.main(), or a __main__ guard that never holds), as well as one that ran no case (#558).
- A weight in tools/ci_weights.json that is not a positive number is a plan error that names the key (#558).
- `run` takes its files from CI_TEST_FILES, a JSON list that the plan writes (matrix `files`, `inline_files` and `sql`), so no shell
  splits a path, and the plan's count of those files from CI_TEST_COUNT (matrix `count`, `inline_count` and `sql_count`). Each guard
  of `run` catches its own fault: a missing, empty, malformed or repeating list stops the run before any file (a list cut or doubled
  on its way to the job); a missing count, or one that is not a whole number, stops it too; a count that is not the files on its
  TOTAL line fails it (a call site that reads another job's list, or a fixed one); the files it handled are checked against the files
  it was given (a loop that passes a file over). The plan fails on a test path that holds white space, a glob character (* ? [ ]) or a part that starts with -.
- A test file is a file named test_*.py, and that is the one rule. A file of the tree that looks like a test by another name
  (test.py, tests.py, x_test.py, x-tests.py, tests_x.py, Test_x.py, test-x.py, test_x.PY, test_x.pyw, test_x.py.bak, a name with
  trailing white space, or a broken link named test_*.py) is a plan error that names it, unless it is in NOT_TESTS. testing_utils.py,
  latest.py, contest.py, conftest.py, testx.py and xtest.py read as words and are not refused. A folder is never a test file (#572).
- `run` runs each file under tools/ci_case_runner.py, which counts the cases that passed from the test result itself (a case that
  got addSuccess, an expected failure or a passing subtest, outside the cases that a test starts on its own result objects). It
  fails a file in which no case passed (every case skipped, in setUpClass or in every subtest), unless the file is in
  ALL_SKIP_ALLOWED for the system it runs on, and a file whose count file is missing, so a file that prints its own `Ran` and `OK`
  and quits with os._exit(0) fails (#572). The exit code and the summary text stay as extra checks.
- `run` writes a line to the job summary for a file that took more than twice its weight in tools/ci_weights.json and at least 60 s,
  so a stale weight shows in the run that found it. It is a warning and never fails the run (#725).
"""

import argparse
import fnmatch
import json
import math
import os
import pathlib
import platform
import re
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
WEIGHTS_FILE = ROOT / "tools" / "ci_weights.json"
FILE_TIMEOUT_SECONDS = 600
# Runs a test file and counts the cases that passed from the test result itself (#572).
CASE_RUNNER = pathlib.Path(__file__).resolve().parent / "ci_case_runner.py"
# The most Linux shards of a run with more than one Python, and of a run with one (shard_cap). A free account runs 20 jobs at once:
# four Pythons of 5 shards fill it, and four of 8 would not.
MAX_SHARDS = 5
MAX_SHARDS_ONE_PYTHON = 8
SHARD_TARGET_SECONDS = 240
# A Windows minute counts double, so the Windows files go into fewer, fuller shards. 500 s packs the Windows set at its weights in
# tools/ci_weights.json (about 1900 s) into four shards of about 470 s, where 330 s made five (#14). One Windows job fewer per run
# (two fewer in the daily run, which runs two Pythons) leaves the shared Windows runner pool freer. The weights are
# seconds on a normal runner, and a runner that is slow as a whole (#21 saw two to four times) stretches every file: 650 s made three
# shards of about 625 s, which at twice the weight is 1250 s and misses the 20 minutes of the job before its setup, where a shard of
# about 470 s at twice the weight is 940 s and fits with its setup (the test of the Windows plan holds that).
WINDOWS_SHARD_TARGET_SECONDS = 500

# The Pythons a job runs (#554). The READMEs support 3.10 and later, and a result can differ by version (a regex, Unicode, sockets,
# timing), and the Actions budget is small, so four Pythons run only for a release (the schedule, pythons_for), the merge run (a push)
# runs the newest, and every pull request event runs the oldest. Windows runs the oldest and the newest, and a push to main and a
# ready pull request only the newest. The requirements file of 3.10 is the one pinned on 3.10, and the other file is for
# the rest.
LINUX_PYTHONS = ("3.10", "3.11", "3.12", "3.13")
OLDEST_PYTHONS = ("3.10",)
# The newest alone: the Python of a push to main or to a train branch (the merge run).
NEWEST_PYTHONS = ("3.13",)
# The Pythons of a pull request that changes a requirements file (REQUIREMENTS_FILES): each file is installed by one of them.
REQUIREMENTS_PYTHONS = OLDEST_PYTHONS + NEWEST_PYTHONS
WINDOWS_PYTHONS = ("3.10", "3.13")
WINDOWS_PUSH_PYTHONS = ("3.13",)
REQUIREMENTS_PY310 = "engines/langgraph/requirements-py310.txt"
REQUIREMENTS_OTHER = "engines/langgraph/requirements.txt"

# Files that test sockets, resets, file permissions, paths or processes: they also run on Windows.
WINDOWS_SET = frozenset((
    "components/approval-gate/test_check_resume.py",
    "components/missed-run-alarm/test_alarm.py",
    "engines/change-review/tests/test_cr_write_note.py",
    "engines/langgraph/tests/test_cli_guards.py",
    "engines/langgraph/tests/test_http_answers.py",
    "engines/langgraph/tests/test_listen_wake.py",
    "engines/langgraph/tests/test_wait.py",
    "engines/morning-check/tests/test_ledger_step.py",
    "engines/morning-check/tests/test_ledger_step_plants_1.py",
    "engines/morning-check/tests/test_ledger_step_plants_2.py",
    "engines/morning-check/tests/test_ledger_step_plants_3.py",
    "engines/sql-agent/tests/test_run_alarm.py",
    "engines/step-runner/tests/test_claude_cli.py",
    "engines/step-runner/tests/test_claude_cli_plants_1.py",
    "engines/step-runner/tests/test_claude_cli_plants_2.py",
    "engines/step-runner/tests/test_claude_cli_plants_3.py",
    "engines/step-runner/tests/test_step_runner.py",
    "engines/windmill/tests/test_morning_check_flow.py",
    "engines/windmill/tests/test_morning_check_flow_resume.py",
    "engines/windmill/tests/test_morning_check_flow_scripts.py",
    "engines/windmill/tests/test_morning_check_flow_wait_step.py",
    "engines/windmill/tests/test_morning_check_flow_list_servers.py",
    "engines/windmill/tests/test_morning_check_flow_semicolons.py",
    "engines/windmill/tests/test_morning_check_flow_push_keys.py",
    "engines/windmill/tests/test_morning_check_flow_push.py",
    "engines/windmill/tests/test_morning_check_flow_push_plants_1.py",
    "engines/windmill/tests/test_morning_check_flow_push_plants_2.py",
    "engines/windmill/tests/test_morning_check_flow_push_plants_3.py",
    "engines/windmill/tests/test_morning_check_flow_split_token.py",
))

# These run their server cases against the SQL Server container of the sql job, so they are not in a shard.
SQL_FILES = ("components/overnight-events-reader/test_events.py", "components/run-ledger/test_race.py")

# What a pull request skips and the merge run does not (gate_skips). The plant-only files of the Windmill flow test plant a defect
# in a copy of the flow and check that a case fails, so they test the test code and run on a pull request only when it changes
# engines/windmill (planted_push asserts that its anchor appears once in push.py). The restart test of the events reader stops and
# starts system_health, and runs on a pull request only when it changes the reader or the workflow (the image pin, the install
# steps). A push to main, a push to a train branch, a manual run and the daily schedule run both.
WINDMILL_PLANT_FILES = tuple(f"engines/windmill/tests/test_morning_check_flow_push_plants_{n}.py" for n in (1, 2, 3))
WINDMILL_FOLDER = "engines/windmill/"
# What the plant files read or import from outside engines/windmill (a folder ends in a slash, a file does not). The Windmill flow tests
# (engines/windmill/tests/flow_support.py) read engines/morning-check/config.json and engines/step-runner/steps.json (they read no
# n8n export since #148 part 9 step L5b), and import clock_behind and mc_common from engines/morning-check, which import the step
# files of that engine and, through them, components/approval-gate, components/fix-test, components/clean-result-control and the
# agents of engines/step-runner. A change to any of them can break a plant, so it runs the plant files. Add a path here when
# flow_support.py reads or imports one (a case runs flow_support in a child process and fails on an imported file this list misses).
PLANT_INPUTS = ("engines/morning-check/", "engines/step-runner/", "components/approval-gate/", "components/fix-test/",
                "components/clean-result-control/", "workflows/", "components/workflow-spec/")
# A pull request that changes one of these also runs 3.13, so each file is installed by a pull request (a pull request runs 3.10 only
# otherwise, and the 3.10 file is the only one of the two that installs).
REQUIREMENTS_FILES = (REQUIREMENTS_PY310, REQUIREMENTS_OTHER)
SQL_RESTART_FILE = "components/overnight-events-reader/test-restart.sql"
SQL_RESTART_FOLDER = "components/overnight-events-reader/"
SQL_RESTART_WORKFLOW = ".github/workflows/ci.yml"

# Test files that are in no shard, with the reason. The plan job runs tools/test_ci_select.py first on every event, so a shard
# would run it a second time (shardable_test_files).
NOT_SHARDED = {
    "tools/test_ci_select.py": "the plan job runs it first, on every event",
}

# Files that need more than a server. They print a SKIP line and the reason, and are not an error.
SKIPPED = {
    "engines/langgraph/tests/test_live.py": "needs sp_CompareQueryVariants of DarlingData in master and a copy of StackOverflow2013, "
                                            "a signing key for the test approver and a runner config",
}

# The one rule for a test file name, and the other names that look like a test and are refused (#572). A file of the tree that
# matches the second and not the first fails the plan, so a test file with a wrong name cannot sit unrun behind a green check.
TEST_NAME = "test_*.py"
# test, tests, test_x, test-x, tests_x (and so on) and x_test, x-tests (and so on), in any case. testing_utils.py, latest.py,
# contest.py, conftest.py, testx.py and xtest.py read as words and are not refused (None).
LOOKS_LIKE_TEST = re.compile(r"(?:tests?(?:[_-].*)?|.*[_-]tests?)\.py", re.IGNORECASE)
# test_x.pyw and test_x.py.bak: a test name with another ending. A name with trailing white space is read without it, so
# `test_x.py ` is test_x.py and is refused because only the exact test_*.py runs.
LOOKS_LIKE_TEST_ENDING = re.compile(r"test_.*\.(?:pyw|py\..*)", re.IGNORECASE)
# Files that match LOOKS_LIKE_TEST and are not test files: the code that a test file tests, each with the reason.
NOT_TESTS = {
    "components/fix-test/fix_test.py": "the program that components/fix-test/test_fix_test.py tests",
}

# Files allowed to skip every case on one system (a Windows-only file on Linux): path -> (platform.system() value, why). Any other
# file whose every case was skipped fails the run, because a skipped case checks nothing (#572). No file needs an entry today.
ALL_SKIP_ALLOWED = {}

# LangGraph tests that need the pinned packages. test_requirements.py reads two text files and needs nothing.
NO_PACKAGE_LANGGRAPH_TESTS = ("engines/langgraph/tests/test_requirements.py",)


# Test files outside engines/langgraph/tests that import LangGraph code (a sys.path insert of an engines/langgraph folder, then an
# import that reaches morning_check or another module that imports the packages), so a shard that holds one installs the packages
# too. A list and not a read of each test file's imports at plan time: the plan stays a function of the paths, and the import graph
# (a path insert, then modules that import modules) is read once, by a case in tools/test_ci_select.py that walks the tree and fails
# for a file that reaches the packages and is not named here.
LANGGRAPH_IMPORTER_TESTS = ("engines/n8n/tests/test_generated_oncall_parity.py",)


def needs_langgraph(path):
    if path in SKIPPED:
        return False
    return path in LANGGRAPH_IMPORTER_TESTS or (path.startswith("engines/langgraph/tests/") and path not in NO_PACKAGE_LANGGRAPH_TESTS)


def find_test_files(root=ROOT):
    """Every test_*.py in the repository outside .git, as posix paths from the root, as lab-suite.py found them."""
    return sorted(rel.as_posix() for rel in (p.relative_to(root) for p in pathlib.Path(root).rglob(TEST_NAME) if p.is_file()) if ".git" not in rel.parts)


def shardable_test_files(tests):
    """The test files the shards, the Windows job and the sql job can run: every test file but those in NOT_SHARDED. It is applied
    by the plan and not inside find_test_files, which tools/mutate_changed.py also uses to find the cases that cover a changed file
    (tools/test_ci_select.py covers tools/ci_select.py)."""
    return [f for f in tests if f not in NOT_SHARDED]


def looks_like_test(name):
    """True when a file name reads as a test: test.py, tests_x.py, x_test.py, test-x.py, Test_x.py, test_x.PY, test_x.pyw,
    test_x.py.bak, or any of them with trailing white space (#572)."""
    stem = name.rstrip()
    return bool(LOOKS_LIKE_TEST.fullmatch(stem) or LOOKS_LIKE_TEST_ENDING.fullmatch(stem))


def unpicked_test_files(root=ROOT):
    """The files of the tree that look like a test by another name (see looks_like_test) and that find_test_files does not pick
    up, as posix paths from the root. A broken link named test_*.py is one too: find_test_files lists only real files. Such a file
    never runs and CI stays green, so the plan fails on each one and names it (#572). A folder is never a test file, and a file in
    NOT_TESTS is code that a test file tests."""
    found = []
    for folder, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in names:
            path = pathlib.Path(folder) / name
            rel = path.relative_to(root).as_posix()
            picked = fnmatch.fnmatchcase(name, TEST_NAME) and path.is_file()
            if looks_like_test(name) and not picked and rel not in NOT_TESTS:
                found.append(rel)
    return sorted(found)


def is_documentation(path):
    """True for a .md file in the top folder (README.md, CONTRIBUTING.md and their like): no test reads one. A .md file in a
    component or engine folder is read by tests, so it is not documentation here (#554). A name with a trailing space or a
    control character such as a newline is not a plain .md file, so it runs every file (#558)."""
    return "/" not in path and path.endswith(".md") and path.isprintable() and path == path.strip()


def settings_for(event, scope, windows, draft=False):
    """(scope, windows) of a run: the daily schedule runs full with Windows, a pull request runs the changed scope (Linux only
    while it is a draft), a push to main or to a train branch runs the changed scope with auto, and a manual run takes its inputs
    (changed and auto when empty)."""
    if event == "schedule":
        return "full", "yes"
    if event == "pull_request":
        return "changed", "no" if draft else "auto"
    if event == "push":
        return "changed", "auto"
    return scope or "changed", windows or "auto"


def reads_plant_input(path):
    """True for a path the plant files read or import: a file under engines/windmill or one of PLANT_INPUTS."""
    return path.startswith(WINDMILL_FOLDER) or any(path.startswith(i) if i.endswith("/") else path == i for i in PLANT_INPUTS)


def requirements_changed(changed):
    """True when the changed paths include a LangGraph requirements file (None, a change that could not be read, is false)."""
    return any(path in REQUIREMENTS_FILES for path in changed or ())


def pythons_for(event, action="", scope="", changed=None):
    """The Pythons of the Linux jobs (#739). All four where a run proves a release: the daily schedule and a manual run with scope
    full. The newest (3.13) for a push to main and to a train branch, the merge run. The oldest (3.10) alone for every pull request
    event, ready_for_review included, and for a manual run with scope changed, except that a pull request that changes a requirements
    file (`changed`) runs 3.10 and 3.13, so each file is installed by a pull request. The action no longer changes the Pythons: it
    stays in the signature so the callers do not move."""
    if event == "schedule" or (event == "workflow_dispatch" and scope == "full"):
        return LINUX_PYTHONS
    if event == "push":
        return NEWEST_PYTHONS
    if event == "pull_request" and requirements_changed(changed):
        return REQUIREMENTS_PYTHONS
    return OLDEST_PYTHONS


def shard_cap(pythons):
    """The most Linux shards of a run: 8 for one Python, 5 for more than one (four Pythons of 8 shards would pass the 20 jobs that a
    free account runs at once)."""
    return MAX_SHARDS_ONE_PYTHON if len(tuple(pythons)) == 1 else MAX_SHARDS


def gate_skips(changed, scope, pull_request):
    """What a pull request leaves out that the merge run runs: {"plants": the reason or None, "restart": the reason or None,
    "newest_python": the reason or None}. A reason means skipped. Nothing is skipped for any event but a pull request, for scope full,
    or when the changed paths could not be read, so the push to main and the schedule run every file."""
    skips = {"plants": None, "restart": None, "newest_python": None}
    if not pull_request or scope == "full" or changed is None:
        return skips
    if not any(reads_plant_input(path) for path in changed):
        skips["plants"] = "no engines/windmill change and no change to what the plants read or import"
    if not any(path.startswith(SQL_RESTART_FOLDER) or path == SQL_RESTART_WORKFLOW for path in changed):
        skips["restart"] = "no components/overnight-events-reader or ci.yml change"
    if not requirements_changed(changed):
        skips["newest_python"] = "no engines/langgraph requirements change"
    return skips


def windows_pythons_for(event):
    """The Pythons of the Windows jobs: a push to main and a ready pull request run the newest alone (#173), the daily schedule and a
    manual run with windows yes run the oldest and the newest."""
    return WINDOWS_PUSH_PYTHONS if event in ("push", "pull_request") else WINDOWS_PYTHONS


def requirements_for(python):
    """The LangGraph requirements file for a Python: the one pinned on 3.10 for 3.10, the other one for the rest."""
    return REQUIREMENTS_PY310 if python == "3.10" else REQUIREMENTS_OTHER


def base_for(event, ref_name, before, base_ref):
    """What the changes are counted from: the commit before a push to main, the base branch of a pull request, else main."""
    if event == "push" and ref_name == "main":
        return before
    if event == "pull_request" and base_ref:
        return "origin/" + base_ref
    return "origin/main"


def only_documentation(changed, scope):
    """True when the run is not full and every changed path is documentation (or nothing changed)."""
    return scope != "full" and changed is not None and all(is_documentation(path) for path in changed)


def select(changed, tests, scope):
    """(the test files to run, the reason) for the changed paths (a list, or None when they could not be read): every file, or none
    when only documentation changed. No map of dependents: a test reaches code through imports that no list of folders follows."""
    if scope == "full":
        return list(tests), "every file: scope full"
    if changed is None:
        return list(tests), "every file: the changed paths could not be read"
    code = [path for path in changed if not is_documentation(path)]
    if not code:
        return [], "no test file: only documentation changed" if changed else "no test file: no changed path"
    return list(tests), f"every file: {len(code)} changed paths that are not documentation, the first is {code[0]}"


def windows_files(chosen, windows):
    """The selected files that run on Windows. no: none. yes and auto: the whole Windows set among the selected files."""
    return [] if windows == "no" else [f for f in chosen if f in WINDOWS_SET]


def pack(files, weights, max_shards=MAX_SHARDS, target=SHARD_TARGET_SECONDS):
    """Shards of files: greedy, longest first, into as many shards as the seconds ask for (at most max_shards, at least one)."""
    if not files:
        return []
    seconds = {f: weights["seconds"].get(f, weights["default_seconds"]) for f in files}
    count = max(1, min(max_shards, len(files), math.ceil(sum(seconds.values()) / target)))
    shards = [[0, []] for _ in range(count)]
    for f in sorted(files, key=lambda f: (-seconds[f], f)):
        lightest = min(shards, key=lambda s: s[0])
        lightest[0] += seconds[f]
        lightest[1].append(f)
    return [sorted(s[1]) for s in shards if s[1]]


def file_list_json(files):
    """The list of test files as one line of JSON, the form `run` reads from CI_TEST_FILES: a job hands it over in an environment
    variable, so no shell splits a path."""
    return json.dumps(list(files), separators=(",", ":"))


def matrix(prefix, shards, pythons):
    """One job for each shard and each Python (a `python` axis on the shard matrix). The name shows the Python, and ci-ok looks
    each name up in the finished jobs of the run."""
    return {"include": [{"name": f"{prefix}-{i} py{python}", "files": file_list_json(files), "count": len(files), "pip": any(needs_langgraph(f) for f in files),
                         "python": python, "requirements": requirements_for(python)}
                        for i, files in enumerate(shards, 1) for python in pythons]}


def build_plan(changed, tests, scope, windows, weights, linux_pythons=LINUX_PYTHONS, pull_request=False):
    chosen, why = select(changed, tests, scope)
    skips = gate_skips(changed, scope, pull_request)
    left_out = []
    if skips["plants"]:
        left_out = [f for f in chosen if f in WINDMILL_PLANT_FILES]
        chosen = [f for f in chosen if f not in WINDMILL_PLANT_FILES]
    sql = [f for f in SQL_FILES if f in chosen]
    linux = [f for f in chosen if f not in sql]
    on_windows = windows_files(chosen, windows)
    linux_shards = pack(linux, weights, max_shards=shard_cap(linux_pythons))
    # One Linux shard on one Python (3.10, the one the plan job has) and no Windows or SQL Server job: the plan job runs it, so a
    # small run is one billed job. A run of four Pythons is never inline.
    inline = linux_shards[0] if len(linux_shards) == 1 and tuple(linux_pythons) == OLDEST_PYTHONS and not on_windows and not sql else []
    # What this run leaves out and why, for the plan summary (a pull request only, see gate_skips).
    skipped = []
    if left_out:
        skipped.append(f"plant files ({len(left_out)}): {skips['plants']}")
    if skips["restart"] and sql:
        skipped.append(f"{SQL_RESTART_FILE}: {skips['restart']}")
    if skips["newest_python"] and NEWEST_PYTHONS[0] not in linux_pythons:
        skipped.append(f"Python {NEWEST_PYTHONS[0]}: {skips['newest_python']}")
    return {"why": why, "linux": [] if inline else linux_shards, "inline": inline,
            "windows": pack(on_windows, weights, target=WINDOWS_SHARD_TARGET_SECONDS), "sql": sql, "selected": chosen,
            "docs_only": only_documentation(changed, scope), "sql_restart": not skips["restart"], "skipped": skipped}


def changed_paths(base, head="HEAD"):
    """The paths that differ between the merge base of base and head, and head, or None when git cannot say (no base, a base that
    is not in the clone). The merge base keeps what base gained since the branch left it out of the changes. --no-renames lists
    the old path of a move or a rename as a delete, so a move out of a folder counts as a change to that folder (#554). -z ends
    each path with a NUL and quotes none, so a name with a trailing space or a newline reaches is_documentation as it is: a
    top-level `README.md ` is not a .md file and runs every file."""
    if not base or set(base) == {"0"}:
        return None
    try:
        fork = subprocess.run(["git", "merge-base", base, head], cwd=ROOT, capture_output=True, text=True, check=True, timeout=60)
        out = subprocess.run(["git", "diff", "-z", "--no-renames", "--name-only", fork.stdout.strip(), head], cwd=ROOT, capture_output=True,
                             check=True, timeout=60)
    except (subprocess.SubprocessError, OSError):
        return None
    # Bytes, decoded here: text mode would turn a carriage return in a name into a newline.
    return [path for path in out.stdout.decode("utf-8", "replace").split("\0") if path]


def scope_for_changes(event, scope, changed):
    """(the scope the run uses, whether it was widened). A manual run that finds no changed path (a run on main, which is counted
    from main itself) would read the empty list as documentation only and run no file with a green ci-ok, so it runs as scope full."""
    if event == "workflow_dispatch" and scope != "full" and changed == []:
        return "full", True
    return scope, False


def unsafe_path_reason(rel):
    """Why a test path is refused, or ''. A path with white space or a glob character (*?[]) is split or expanded by a shell that
    is handed the list as words, and a path part that starts with - can be read as an option. The workflow passes the list as JSON in
    an environment variable, so no shell reads it, and the plan still refuses such a name so that no path depends on that."""
    if any(c.isspace() for c in rel):
        return "white space"
    if any(c in "*?[]" for c in rel):
        return "a glob character (* ? [ or ])"
    if any(part.startswith("-") for part in rel.split("/")):
        return "a part that starts with -"
    return ""


def unsafe_test_files(tests):
    """[(path, reason)] for each test path that unsafe_path_reason refuses."""
    return [(rel, why) for rel, why in ((rel, unsafe_path_reason(rel)) for rel in tests) if why]


def write_output(name, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")


def write_summary(text):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")


def load_weights(path=None):
    """The seconds of tools/ci_weights.json. A weight that is not a positive number (a negative one packs every file into one
    shard, a string or NaN stops the packing) raises ValueError naming the file and the key (#558)."""
    path = pathlib.Path(path or WEIGHTS_FILE)
    try:
        weights = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise ValueError(f"{path.name}: not valid JSON ({error})") from error
    seconds = weights.get("seconds") if isinstance(weights, dict) else None
    if not isinstance(seconds, dict):
        raise ValueError(f"{path.name}: no seconds object")
    for key, value in [("default_seconds", weights.get("default_seconds"))] + [(f"seconds[{name!r}]", v) for name, v in seconds.items()]:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"{path.name}: {key} is {value!r}, not a positive number")
    return weights


def plan_command(args):
    try:
        weights = load_weights()
    except ValueError as error:
        print(f"ci plan error: {error}", file=sys.stderr)
        return 1
    unpicked = unpicked_test_files(ROOT)
    for rel in unpicked:
        if fnmatch.fnmatchcase(pathlib.PurePosixPath(rel).name, TEST_NAME) and not (ROOT / rel).is_file():
            print(f"ci plan error: {rel} is named like a test file but is not a file (a broken link?), so it never runs: fix or remove it", file=sys.stderr)
        else:
            print(f"ci plan error: {rel} looks like a test file but only {TEST_NAME} runs, so it never runs: rename it to {TEST_NAME}", file=sys.stderr)
    if unpicked:
        return 1
    found = find_test_files()
    unsafe = unsafe_test_files(found)
    for rel, why in unsafe:
        print(f"ci plan error: the test path {rel!r} holds {why}, so a shell could split or read it wrongly: rename it", file=sys.stderr)
    if unsafe:
        return 1
    draft = args.draft == "true"
    scope, windows = settings_for(args.event, args.scope, args.windows, draft)
    changed = None if scope == "full" else changed_paths(args.base or base_for(args.event, args.ref_name, args.before, args.base_ref))
    scope, widened = scope_for_changes(args.event, scope, changed)
    linux_pythons = pythons_for(args.event, args.action, scope if widened else args.scope, changed)
    tests = shardable_test_files(found)
    plan = build_plan(changed, tests, scope, windows, weights, linux_pythons, pull_request=args.event == "pull_request")
    if widened:
        plan["why"] = "every file: a manual run found no changed path, so it runs as scope full"
    pythons = {"linux": linux_pythons, "windows": windows_pythons_for(args.event)}
    for os_name in ("linux", "windows"):
        shards = plan[os_name]
        jobs = matrix(os_name, shards, pythons[os_name])
        write_output(os_name, json.dumps(jobs, separators=(",", ":")))
        write_output(os_name + "_run", "true" if shards else "false")
        # The names of the jobs the plan asks for, one for each shard and Python: ci-ok requires each of them to have succeeded.
        write_output(os_name + "_jobs", json.dumps([job["name"] for job in jobs["include"]], separators=(",", ":")))
    write_output("inline_run", "true" if plan["inline"] else "false")
    write_output("inline_files", file_list_json(plan["inline"]))
    write_output("inline_count", str(len(plan["inline"])))
    write_output("inline_pip", "true" if any(needs_langgraph(f) for f in plan["inline"]) else "false")
    write_output("sql", file_list_json(plan["sql"]))
    write_output("sql_count", str(len(plan["sql"])))
    write_output("sql_run", "true" if plan["sql"] else "false")
    write_output("sql_restart", "true" if plan["sql_restart"] else "false")
    write_output("selected", str(len(plan["selected"])))
    write_output("docs_only", "true" if plan["docs_only"] else "false")
    lines = [f"scope {scope}, windows {windows}: {plan['why']}", f"selected {len(plan['selected'])} of {len(tests)} test files"]
    if plan["inline"]:
        lines.append(f"plan job: {len(plan['inline'])} files, about {sum(weights['seconds'].get(f, weights['default_seconds']) for f in plan['inline'])} s")
    lines.append("Pythons: linux " + " ".join(linux_pythons) + ", windows " + " ".join(pythons["windows"]))
    for os_name in ("linux", "windows"):
        for i, files in enumerate(plan[os_name], 1):
            lines.append(f"{os_name}-{i}: {len(files)} files, about {sum(weights['seconds'].get(f, weights['default_seconds']) for f in files)} s")
    lines.append("sql: " + (" ".join(plan["sql"]) or "none"))
    lines += ["skipped on this run: " + text for text in plan["skipped"]] or ["skipped on this run: nothing"]
    lines.append("not in a shard: " + ", ".join(f"{name} ({why})" for name, why in NOT_SHARDED.items()))
    print("\n".join(lines))
    write_summary("### Plan\n\n" + "\n".join("- " + line for line in lines))
    return 0


def read_case_counts(path):
    """(cases started, cases passed) from the count file the runner wrote, or None when the file is missing or is not two
    non-negative whole numbers: the file left before the runner could write it, or wrote the file itself."""
    try:
        data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    started, passed = data.get("started"), data.get("passed")
    for value in (started, passed):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
    return started, passed


def run_one(rel, env):
    """(exit code or 'TIMEOUT', the output lines, the (started, passed) cases of the runner's count file or None) of one test file.
    The file runs under tools/ci_case_runner.py, which counts the cases that passed from the test result itself (#572)."""
    with tempfile.TemporaryDirectory() as folder:
        count_file = pathlib.Path(folder) / "counts.json"
        try:
            run = subprocess.run([sys.executable, str(CASE_RUNNER), str(count_file), rel], cwd=ROOT, env=env, capture_output=True,
                                 text=True, encoding="utf-8", errors="replace", timeout=FILE_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired as stopped:
            partial = stopped.stdout or ""
            partial = partial.decode("utf-8", "replace") if isinstance(partial, bytes) else partial
            return "TIMEOUT", [ln for ln in partial.splitlines() if ln.strip()], None
        return run.returncode, [ln for ln in (run.stdout + "\n" + run.stderr).splitlines() if ln.strip()], read_case_counts(count_file)


UNITTEST_RAN = re.compile(r"^Ran (\d+) tests? in ")
UNITTEST_END = re.compile(r"^(OK|FAILED)(?: \((.*)\))?$")
UNITTEST_SKIPS = re.compile(r"skipped=(\d+)")


def unittest_counts(lines):
    """(cases run, cases skipped) from the last `Ran N tests in ...` line of a file and the OK or FAILED line after it, or None for
    output with no unittest summary (the LangGraph script tests print their own points and exit 1 when one fails)."""
    for i in range(len(lines) - 1, -1, -1):
        ran = UNITTEST_RAN.match(lines[i].strip())
        if ran:
            end = UNITTEST_END.match(lines[i + 1].strip()) if i + 1 < len(lines) else None
            if not end:
                return None
            skips = UNITTEST_SKIPS.search(end.group(2) or "")
            return int(ran.group(1)), int(skips.group(1)) if skips else 0
    return None


UNITTEST_FAILED = re.compile(r"^FAILED \(")
# The line a script-style test file (no unittest import) prints for a case that passed: `PASS <what>` (the server files) or
# `FLAG <name> PASS` (the LangGraph files).
SCRIPT_PASS = re.compile(r"(?:PASS|FLAG [^:]*? PASS)\b")
UNITTEST_IMPORT = re.compile(r"^\s*(?:import\s+(?:[\w.]+\s*,\s*)*unittest\b|from\s+unittest\b)", re.MULTILINE)


def skips_all_allowed(rel):
    """True when rel is on ALL_SKIP_ALLOWED for the system this run is on."""
    entry = ALL_SKIP_ALLOWED.get(rel)
    return entry is not None and entry[0] == platform.system()


def file_problem(rel, rc, lines, no_case, case_counts=(0, 1)):
    """Why a file that exited 0 did not pass, or '' (the exit code alone speaks for a file that failed). case_counts is the runner's
    (cases started, cases passed), or None when its count file is missing. The reasons: the summary says it ran no case, its output
    holds a FAILED summary (unittest.main(exit=False), or a second suite that ended OK after a first that failed), the runner wrote
    no count file (the file quit before the end, os._exit for one, so the summary it printed proves nothing), cases started and none
    passed because every one skipped (#572), or it imports unittest and printed no `Ran N tests` line (no unittest.main(), or a
    __main__ guard that never holds), so no case ran (#558), or it does not import unittest and printed no PASS line (`PASS ...` or
    `FLAG <name> PASS`, what every script-style test file prints for a case that passed), so no case ran: a sys.exit(0) before the
    first case, or a __main__ guard that never holds (#47)."""
    if rc != 0:
        return ""
    if no_case:
        return "ran no case"
    if any(UNITTEST_FAILED.match(line.strip()) for line in lines):
        return "printed a FAILED summary but exited 0"
    if case_counts is None:
        return "left before the runner counted its cases, so the summary it printed proves nothing"
    if case_counts[0] > 0 and case_counts[1] == 0 and not skips_all_allowed(rel):
        return "no case passed, every case was skipped"
    try:
        source = (ROOT / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if UNITTEST_IMPORT.search(source) and not any(UNITTEST_RAN.match(line.strip()) for line in lines):
        return "imports unittest and printed no Ran line, so no case ran"
    if not UNITTEST_IMPORT.search(source) and not any(SCRIPT_PASS.match(line.strip()) for line in lines):
        return "does not import unittest and printed no PASS line, so no case ran"
    return ""


STALE_WEIGHT_FACTOR = 2
STALE_WEIGHT_MIN_SECONDS = 60


def stale_weight_line(rel, seconds, weights):
    """The job-summary line for a file that took more than twice its weight and at least 60 s, else None (#725). A weight this far
    below the run puts the slowest files in one shard, and the file of weights has to be refreshed from the run's per-file seconds."""
    if weights is None or seconds < STALE_WEIGHT_MIN_SECONDS:
        return None
    weight = weights["seconds"].get(rel, weights["default_seconds"])
    if seconds <= STALE_WEIGHT_FACTOR * weight:
        return None
    return f"#### Stale weight: {rel} took {seconds:.0f} s and its weight in tools/ci_weights.json is {weight:g} s"


FILES_ENV = "CI_TEST_FILES"
COUNT_ENV = "CI_TEST_COUNT"
WHOLE_NUMBER = re.compile(r"[0-9]{1,9}")


def given_files(positional):
    """(the files to run, the problem or ''). The workflow gives the list as JSON in CI_TEST_FILES, which no shell splits. Files
    named on the command line (a local run) are taken as they are, and naming both is refused. The list must be a non-empty JSON
    list of non-empty strings with no name twice, so a file the plan chose cannot be dropped or run twice without a problem."""
    text = os.environ.get(FILES_ENV)
    if text is None or text == "":
        return (list(positional), "") if positional else ([], f"no file was given: set {FILES_ENV} to a JSON list of test files")
    if positional:
        return [], f"files were given on the command line and in {FILES_ENV}: give one"
    try:
        files = json.loads(text)
    except ValueError:
        return [], f"{FILES_ENV} is not valid JSON"
    if not isinstance(files, list) or not files or not all(isinstance(f, str) and f for f in files):
        return [], f"{FILES_ENV} is not a non-empty JSON list of file names"
    if len(set(files)) != len(files):
        return [], f"{FILES_ENV} names a file twice"
    return files, ""


def given_count(files):
    """(the plan's count of the files, the problem or ''). The plan writes its count of each list beside it, and the call site passes
    it in CI_TEST_COUNT, apart from CI_TEST_FILES; `run` checks it against the files on its TOTAL line, so a call site that reads
    another job's list, or a fixed one, fails. A local run with the files on the command line needs no count, and a count given is
    checked all the same."""
    text = os.environ.get(COUNT_ENV)
    if text is None or text == "":
        if os.environ.get(FILES_ENV):
            return None, f"{COUNT_ENV} is missing and {FILES_ENV} names {len(files)} files"
        return len(files), ""
    if not WHOLE_NUMBER.fullmatch(text):
        return None, f"{COUNT_ENV} is {text!r}, not a whole number, and {FILES_ENV} names {len(files)} files"
    return int(text), ""


def run_command(args):
    # A failing file's log can hold a character that cp1252 cannot encode (a Windows runner's console), and the print of it then
    # ended the run on a traceback that hid the log (#558).
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    # The job is named for its Python, and a setup-python that resolved to another one (or a job that sets up the wrong one) would
    # run every file on it and end green under the wrong name, so the job says which Python it expects (#554).
    expected = os.environ.get("EXPECTED_PYTHON", "")
    if expected and f"{sys.version_info[0]}.{sys.version_info[1]}" != expected:
        print(f"ci run error: this job is named for Python {expected} and runs Python {platform.python_version()}: no file ran", flush=True)
        return 1
    files, problem = given_files(args.files)
    if problem:
        print(f"ci run error: {problem}: no file ran", flush=True)
        return 1
    count, problem = given_count(files)
    if problem:
        print(f"ci run error: {problem}: no file ran", flush=True)
        return 1
    env = dict(os.environ)
    env.pop("ANTHROPIC_API_KEY", None)
    # The lists are this run's own: a test file that runs `run` itself (tools/test_ci_select.py) must not read them.
    env.pop(FILES_ENV, None)
    env.pop(COUNT_ENV, None)
    # Python on a Windows runner writes cp1252 to a pipe, and a test that prints a non-ASCII test value stops.
    env["PYTHONUTF8"] = "1"
    git_tools = r"C:\Program Files\Git\mingw64\bin"
    if os.name == "nt" and os.path.isdir(git_tools):
        env["PATH"] = git_tools + os.pathsep + env.get("PATH", "")
    failed = skipped = cases = case_skips = 0
    rows = []
    # The weights only feed a warning here, so a file that cannot be read is no reason to stop the run (the plan job already fails on one).
    try:
        weights = load_weights(WEIGHTS_FILE)
    except (OSError, ValueError):
        weights = None
    started = time.time()
    given = list(files)
    for rel in files:
        if rel in SKIPPED:
            skipped += 1
            print(f"SKIP {rel} ({SKIPPED[rel]})", flush=True)
            rows.append((rel, "SKIP", "-", "-"))
            continue
        t0 = time.time()
        rc, lines, case_counts = run_one(rel, env)
        seconds = time.time() - t0
        stale = stale_weight_line(rel, seconds, weights)
        if stale:
            try:
                write_summary(stale)
            except OSError:
                # A summary file that is read-only or in a folder that is gone must not stop a run on a warning (#14): the line goes to the log.
                print(stale, flush=True)
        counts = unittest_counts(lines) if rc == 0 else None
        # A unittest file that ran no case checked nothing: Python 3.10 exits 0 for it, and 3.12 and later exit 5.
        no_case = counts is not None and counts[0] == 0
        reason = file_problem(rel, rc, lines, no_case, case_counts)
        ok = rc == 0 and not reason
        shown = "" if counts is None else f" run={counts[0]} skipped={counts[1]}"
        print(f"{'OK  ' if ok else 'FAIL'} {rel} rc={rc} {seconds:.0f}s{shown}" + (f" {reason}" if reason else ""), flush=True)
        if counts is not None:
            cases += counts[0]
            case_skips += counts[1]
        rows.append((rel, "OK" if ok else "FAIL", "-" if counts is None else counts[0], "-" if counts is None else counts[1]))
        if not ok:
            failed += 1
            # The log keeps enough lines to show every failure of a file with several (one failed run showed only the last two of nine).
            log_tail = "\n".join(lines[-400:])
            summary_tail = "\n".join(lines[-30:])
            print(log_tail, flush=True)
            write_summary(f"#### FAIL {rel} (rc={rc}, {seconds:.0f} s{', ' + reason if reason else ''})\n\n```\n{summary_tail}\n```")
    version, system = platform.python_version(), platform.system()
    table = ["#### Test files", "", "| file | Python | system | result | run | skipped |", "|---|---|---|---|---|---|"]
    table += [f"| {rel} | {version} | {system} | {result} | {run} | {skips} |" for rel, result, run, skips in rows]
    write_summary("\n".join(table))
    handled = [row[0] for row in rows]
    print(f"TOTAL files={len(handled)} skipped_files={skipped} failed={failed} cases={cases} skipped_cases={case_skips} "
          f"seconds={time.time() - started:.0f}")
    # The files that ran or were skipped are exactly the files given, in order: a file the loop passed over is a failed run.
    if handled != given:
        print(f"ci run error: the run handled {handled!r} and was given {given!r}", flush=True)
        write_summary(f"#### The run handled {len(handled)} of the {len(given)} files it was given")
        return 1
    # The plan's count, written beside the list: the files on the TOTAL line must be that many (#46).
    if len(handled) != count:
        print(f"ci run error: the TOTAL line counts {len(handled)} files and the plan's {COUNT_ENV} is {count}", flush=True)
        write_summary(f"#### The run handled {len(handled)} files and the plan's count is {count}")
        return 1
    return 1 if failed else 0


def check_problems(plan_result, jobs, inline_run, inline_ran, selected, docs_only, expected=None, finished=None):
    """The reasons the run is not good, from the results of the other jobs. jobs maps a job name to (what the plan asked for as
    'true' or 'false', the result of the job). A job the plan did not ask for ends skipped, and that is no problem. expected maps
    an operating system to the names of the jobs the plan asked for, one for each shard and Python (None for a name list that was
    not readable), and finished maps each job name of the run to its conclusion: each name asked for must have succeeded, so a
    Python that never ran is a problem even when the matrix as a whole did not fail (#554)."""
    problems = []
    if plan_result != "success":
        problems.append(f"the plan job ended {plan_result or 'with no result'}")
    for name, (asked, result) in jobs.items():
        if asked == "true" and result != "success":
            problems.append(f"the {name} job was asked for and ended {result or 'with no result'}")
    if expected is not None and plan_result == "success":
        for name, (asked, _) in jobs.items():
            if name not in expected:
                continue
            names = expected[name]
            if names is None:
                problems.append(f"the plan wrote no readable list of {name} jobs")
            elif asked == "true" and not names:
                problems.append(f"the {name} job was asked for and the plan named no job for it")
            elif names and finished is None:
                problems.append(f"the jobs of the run could not be read, so the {name} jobs were not checked")
            elif names:
                for job in names:
                    if job not in finished:
                        problems.append(f"the {name} job {job} was asked for and the run has no job of that name")
                    elif finished[job] != "success":
                        problems.append(f"the {name} job {job} was asked for and ended {finished[job] or 'with no result'}")
    if inline_run == "true" and inline_ran != "true":
        problems.append("the plan job was to run the files itself and did not")
    if plan_result == "success":
        if not selected.isdigit():
            problems.append("the plan wrote no count of selected files")
        elif int(selected) == 0 and docs_only != "true":
            problems.append("a change that is not documentation selected no test file")
        elif int(selected) > 0 and inline_run != "true" and not any(asked == "true" for asked, _ in jobs.values()):
            problems.append(f"{selected} test files were selected and no job was asked to run them")
    return problems


def read_job_names(text):
    """The list of job names the plan wrote as JSON, [] for no text, or None when it is not a list of strings."""
    try:
        names = json.loads(text or "[]")
    except ValueError:
        return None
    return names if isinstance(names, list) and all(isinstance(name, str) for name in names) else None


def read_finished_jobs(path):
    """{job name: conclusion} from the file that `gh api --paginate .../actions/runs/<id>/jobs` wrote (one JSON object with a `jobs`
    list for each page, the pages written one after the other), or None when the file is missing or is not that. The workflow
    writes the pages as they are, so no filter between the API and this reader can change a conclusion. A matrix job result alone
    does not give a result for each Python.

    The workflow reads the list with filter=all, so a rerun of the failed jobs alone (a second attempt that holds ci-ok only) still
    lists the jobs that passed in the first attempt. A name's entry is the one of its highest run_attempt (an entry with no
    run_attempt is attempt 1), so a job that was not rerun counts by its first attempt and a rerun job by its last (#667).

    A name listed twice in one attempt refuses the file (None) only when the entries' conclusions differ, because then the last
    entry would decide between a failure and a success. Entries with the same conclusion collapse to one. A run cancelled before its
    plan finished lists the unexpanded matrix name twice in attempt 1, both cancelled, and a full rerun must still read (#741)."""
    if not path:
        return None
    try:
        text = pathlib.Path(path).read_text(encoding="utf-8")
        decoder = json.JSONDecoder()
        finished = {}
        attempts = {}
        seen = {}
        index = 0
        pages = 0
        while True:
            while index < len(text) and text[index].isspace():
                index += 1
            if index >= len(text):
                break
            page, index = decoder.raw_decode(text, index)
            pages += 1
            for job in page["jobs"]:
                name, attempt = job["name"], job.get("run_attempt", 1)
                # A name twice in one attempt with two different conclusions (a failure and then a success, or the reverse) would let the
                # last line decide, so the file is refused (None), whichever attempt it is and whatever its place among the entries. Two
                # entries with one conclusion decide nothing and count once (#741). Across attempts the later attempt wins.
                if (name, attempt) in seen and seen[(name, attempt)] != job["conclusion"]:
                    return None
                seen[(name, attempt)] = job["conclusion"]
                if name not in finished or attempt > attempts[name]:
                    finished[name] = job["conclusion"]
                    attempts[name] = attempt
        return finished if pages else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def check_command(args):
    jobs = {"linux": (args.linux_run, args.linux), "windows": (args.windows_run, args.windows), "sql": (args.sql_run, args.sql)}
    expected = {"linux": read_job_names(args.linux_jobs), "windows": read_job_names(args.windows_jobs)}
    problems = check_problems(args.plan, jobs, args.inline_run, args.inline_ran, args.selected, args.docs_only, expected,
                              read_finished_jobs(args.jobs_file))
    for problem in problems:
        print("ci-ok FAIL: " + problem)
    if problems:
        write_summary("#### ci-ok failed\n\n" + "\n".join("- " + problem for problem in problems))
        return 1
    print(f"ci-ok: every job the plan asked for succeeded ({args.selected} test files selected)")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan")
    plan.add_argument("--event", required=True)
    plan.add_argument("--scope", choices=("changed", "full", ""), default="")
    plan.add_argument("--windows", choices=("auto", "yes", "no", ""), default="")
    plan.add_argument("--draft", default="false")
    plan.add_argument("--action", default="")
    plan.add_argument("--ref-name", default="")
    plan.add_argument("--before", default="")
    plan.add_argument("--base-ref", default="")
    plan.add_argument("--base", default="")
    run = commands.add_parser("run")
    run.add_argument("files", nargs="*")
    check = commands.add_parser("check")
    for name in ("plan", "linux", "windows", "sql"):
        check.add_argument("--" + name, default="")
    for name in ("linux", "windows", "sql", "inline"):
        check.add_argument("--" + name + "-run", default="")
    check.add_argument("--linux-jobs", default="")
    check.add_argument("--windows-jobs", default="")
    check.add_argument("--jobs-file", default="")
    check.add_argument("--inline-ran", default="")
    check.add_argument("--selected", default="")
    check.add_argument("--docs-only", default="")
    args = parser.parse_args(argv)
    if args.command == "plan":
        return plan_command(args)
    return run_command(args) if args.command == "run" else check_command(args)


if __name__ == "__main__":
    sys.exit(main())
