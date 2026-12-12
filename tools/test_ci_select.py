"""Cases for tools/ci_select.py: the rules that pick the test files, pack the shards and run the files.

    python tools/test_ci_select.py

Each case takes the module and returns a list of problems, and an empty list passes. Then the planted defects: each one is
the module with one exact edit, and the case that names it must fail on it, while the unchanged module passes every case.
Some cases run over the whole tree (HERE.parent) and not over a fixed list, so a test file or a folder the plan misses fails one.
Python 3.10 or later, standard library only.
"""

import argparse
import ast
import contextlib
import io
import json
import os
import pathlib
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import types
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
TREE = HERE.parent
SOURCE = HERE / "ci_select.py"
RUNNER = HERE / "ci_case_runner.py"

STEP_RUNNER = "engines/step-runner/tests/test_step_runner.py"
CLAUDE_CLI = "engines/step-runner/tests/test_claude_cli.py"
CHECK_RESUME = "components/approval-gate/test_check_resume.py"
SIGN = "components/approval-gate/test_sign_approval.py"
FIX_TEST = "components/fix-test/test_fix_test.py"
RACE = "components/run-ledger/test_race.py"
EVENTS = "components/overnight-events-reader/test_events.py"
PLANT_SELF_TEST = "components/overnight-events-reader/test_plant_self_test.py"
# The plant-only files of the Windmill flow test (a pull request runs them only for a change under engines/windmill).
WINDMILL_PLANTS = [f"engines/windmill/tests/test_morning_check_flow_push_plants_{n}.py" for n in (1, 2, 3)]
RESTART = "components/overnight-events-reader/test-restart.sql"
SELECTOR = "tools/test_ci_select.py"
DENY = "tools/test_deny_check.py"
WIRING = "engines/langgraph/tests/test_wiring.py"
IMPORTER = "engines/n8n/tests/test_generated_oncall_parity.py"
REQUIREMENTS = "engines/langgraph/tests/test_requirements.py"
LIVE = "engines/langgraph/tests/test_live.py"
WINDMILL = "engines/windmill/tests/test_morning_check_flow.py"
N8N = "engines/n8n/tests/test_n8n_files.py"
LITE = "engines/lite-replay/tests/test_lite_replay.py"
LEDGER_STEP = "engines/morning-check/tests/test_ledger_step.py"
NUMBER_CHECK = "components/number-check/test_check.py"
GATE = "components/collection-health-gate/test_gate.py"
CHECK_TOOLS = "components/investigation-step/test_check_tools.py"
TESTS = [SIGN, CHECK_RESUME, FIX_TEST, RACE, EVENTS, DENY, WIRING, REQUIREMENTS, LIVE, WINDMILL, N8N, LITE, LEDGER_STEP,
         STEP_RUNNER, CLAUDE_CLI, NUMBER_CHECK, GATE, CHECK_TOOLS]
# The files with no server case, for the cases of the one-job run (a server file starts the sql job, so it is never inline).
NO_SERVER_TESTS = [t for t in TESTS if t not in (RACE, EVENTS)]
WEIGHTS = {"default_seconds": 5, "seconds": {}}
# The Pythons, written out: four on Linux for a release (the schedule and a manual full run), the newest for a push (the merge run),
# the oldest alone for every pull request event, ready_for_review included, and for a manual changed run. Windows runs the oldest
# and the newest, and a push to main and a ready pull request the newest (#173).
FOUR = ["3.10", "3.11", "3.12", "3.13"]
ONE = ["3.10"]
NEWEST = ["3.13"]
WINDOWS_PUSH_PY = ["3.13"]
REQUIREMENTS_OF = {"3.10": "engines/langgraph/requirements-py310.txt", "3.11": "engines/langgraph/requirements.txt",
                   "3.12": "engines/langgraph/requirements.txt", "3.13": "engines/langgraph/requirements.txt"}
DRAFT = ("3.10",)
WINDOWS_PY = ["3.10", "3.13"]
WINDOWS_TESTS = sorted([CHECK_RESUME, CLAUDE_CLI, STEP_RUNNER, WINDMILL, LEDGER_STEP])
# The Windows set of the whole tree, written out: sockets, resets, file permissions, paths and processes.
WINDOWS_ALL = sorted([
    "components/approval-gate/test_check_resume.py", "components/missed-run-alarm/test_alarm.py",
    "engines/change-review/tests/test_cr_write_note.py", "engines/langgraph/tests/test_cli_guards.py", "engines/langgraph/tests/test_http_answers.py",
    "engines/langgraph/tests/test_listen_wake.py", "engines/langgraph/tests/test_wait.py", "engines/morning-check/tests/test_ledger_step.py",
    # The planted defects of the ledger step test and of the runner test run in these files (#343).
    *[f"engines/morning-check/tests/test_ledger_step_plants_{k}.py" for k in (1, 2, 3)],
    "engines/sql-agent/tests/test_run_alarm.py", "engines/step-runner/tests/test_claude_cli.py",
    *[f"engines/step-runner/tests/test_claude_cli_plants_{k}.py" for k in (1, 2, 3)],
    "engines/step-runner/tests/test_step_runner.py", "engines/windmill/tests/test_morning_check_flow.py",
    # The Windmill flow test runs in these files, so that none of them nears the cap of a file on Windows (#720).
    *[f"engines/windmill/tests/test_morning_check_flow_{part}.py" for part in (
        "resume", "scripts", "wait_step", "list_servers", "semicolons", "push_keys", "push",
        "push_plants_1", "push_plants_2", "push_plants_3", "split_token")]])


def is_exactly(what, got, want):
    return [] if got == want else [f"{what}: got {got!r}, wanted {want!r}"]


def as_json(files):
    """A list of test files as the plan writes it for a job: one line of JSON, no spaces."""
    return json.dumps(list(files), separators=(",", ":"))


def chosen(m, changed, scope, tests=TESTS):
    return sorted(m.select(changed, tests, scope)[0])


def windows_of(m, changed, scope, windows, tests=TESTS):
    plan = m.build_plan(changed, tests, scope, windows, WEIGHTS)
    return sorted(f for shard in plan["windows"] for f in shard)


# ---- the selection rules

def case_any_change_that_is_not_top_level_documentation_runs_every_file(m):
    """No map of dependents: a change in a component, an engine, the tools, a prompt, a .md file inside a folder, .gitignore or a
    new path runs every file, because a test reaches code through imports that no map of folders follows (#554)."""
    problems = []
    for path in ("components/fix-test/install.sql", "components/query-variants/check_variants.py", "engines/morning-check/mc_common.py",
                 "engines/windmill/README.md", "components/investigation-step/prompt.md", "components/new-step/step.py",
                 "components/new-step/notes.md", "tools/deny_check.py", ".gitignore", "LICENSE", "somewhere/else.txt"):
        problems += is_exactly("change to " + path, chosen(m, [path], "changed"), sorted(TESTS))
    problems += is_exactly("documentation next to code", chosen(m, ["README.md", "engines/step-runner/steps.json"], "changed"), sorted(TESTS))
    return problems


def case_full_scope_runs_every_file(m):
    """Scope full ignores the changed paths, also when they are all documentation."""
    problems = is_exactly("full, notes changed", chosen(m, ["README.md"], "full"), sorted(TESTS))
    problems += is_exactly("full, no change", chosen(m, [], "full"), sorted(TESTS))
    return problems


def case_the_plant_tool_self_test_runs_for_a_change_in_its_folder_and_in_the_full_scope_and_not_for_top_level_documentation(m):
    """The self-test of plant_defects.py runs as a test file of the tree (#596), so it is selected for any change in its folder
    (code, install.sql or its own README) and in the full scope, and a change of top-level documentation alone selects no file. This
    reads the real tree: a deleted or renamed file, or a selection that skips the folder, leaves a broken plant file unrun."""
    tests = m.find_test_files()
    problems = [] if PLANT_SELF_TEST in tests else [f"find_test_files does not find {PLANT_SELF_TEST}"]
    for path in ("components/overnight-events-reader/plant_defects.py", "components/overnight-events-reader/install.sql",
                 "components/overnight-events-reader/README.md"):
        got = PLANT_SELF_TEST in m.select([path], tests, "changed")[0]
        problems += [] if got else [f"a change to {path} does not select {PLANT_SELF_TEST}"]
    problems += [] if PLANT_SELF_TEST in m.select([], tests, "full")[0] else [f"scope full does not select {PLANT_SELF_TEST}"]
    problems += is_exactly("top-level documentation", m.select(["README.md"], tests, "changed")[0], [])
    plan = m.build_plan(["components/overnight-events-reader/plant_defects.py"], tests, "changed", "no", WEIGHTS)
    problems += [] if PLANT_SELF_TEST in [f for shard in plan["linux"] for f in shard] + plan["inline"] else [
        f"the plan runs {PLANT_SELF_TEST} on no Linux job"]
    problems += [] if PLANT_SELF_TEST not in plan["sql"] else [f"the plan runs {PLANT_SELF_TEST} on the sql job, which it does not need"]
    return problems


def case_the_schedule_runs_full_with_windows_and_a_manual_run_takes_its_inputs(m):
    """The daily run is scope full with Windows. A manual run with no inputs is changed and auto. Its inputs are kept."""
    problems = is_exactly("schedule", m.settings_for("schedule", "", ""), ("full", "yes"))
    problems += is_exactly("manual, defaults", m.settings_for("workflow_dispatch", "", ""), ("changed", "auto"))
    problems += is_exactly("manual, inputs", m.settings_for("workflow_dispatch", "full", "no"), ("full", "no"))
    problems += is_exactly("pull request, draft", m.settings_for("pull_request", "", "", True), ("changed", "no"))
    problems += is_exactly("pull request, ready", m.settings_for("pull_request", "", "", False), ("changed", "auto"))
    return problems


def case_a_change_to_the_check_or_the_workflow_runs_every_file(m):
    """.github/, the script, the weights and the cases of the script each run every file."""
    problems = []
    for path in (".github/workflows/ci.yml", ".github/README.md", "tools/ci_select.py", "tools/ci_weights.json", "tools/test_ci_select.py"):
        problems += is_exactly("change to " + path, chosen(m, [path], "changed"), sorted(TESTS))
    return problems


def case_an_unreadable_change_runs_every_file(m):
    """A change that git could not read (None) runs every file."""
    return is_exactly("unreadable change", chosen(m, None, "changed"), sorted(TESTS))


def case_a_manual_run_that_finds_no_changed_path_runs_as_scope_full_and_no_other_event_does(m):
    """A manual run on main is counted from main itself and finds no changed path: it runs every file on four Pythons, as scope full
    does, with the input empty too, and says why in the summary. A manual run that lists a documentation change still runs none, and
    an empty change on a pull request or a push is still documentation only (select itself reads no event)."""
    problems = is_exactly("widened", m.scope_for_changes("workflow_dispatch", "changed", []), ("full", True))
    problems += is_exactly("input empty", m.scope_for_changes("workflow_dispatch", "", []), ("full", True))
    problems += is_exactly("already full", m.scope_for_changes("workflow_dispatch", "full", []), ("full", False))
    problems += is_exactly("a documentation change", m.scope_for_changes("workflow_dispatch", "changed", ["README.md"]), ("changed", False))
    problems += is_exactly("unreadable", m.scope_for_changes("workflow_dispatch", "changed", None), ("changed", False))
    for scope in ("changed", ""):
        code, out = run_plan(m, "workflow_dispatch", scope, "auto", [])
        what = f"manual run, scope {scope!r}, no changed path"
        problems += is_exactly(what + ": exit code", code, 0) + is_exactly(what + ": selected", out["selected"], str(len(TESTS)))
        problems += is_exactly(what + ": docs_only", out["docs_only"], "false") + is_exactly(what + ": linux_run", out["linux_run"], "true")
        problems += is_exactly(what + ": Pythons", sorted({j["python"] for j in matrix_of(out, "linux")}), FOUR)
        problems += [] if "no changed path" in " ".join(SUMMARY_SEEN) else [what + ": the summary does not say why"]
    code, out = run_plan(m, "workflow_dispatch", "changed", "auto", ["README.md"])
    problems += is_exactly("manual run, documentation change: selected", out["selected"], "0")
    for what, settings in (("pull request", dict(event="pull_request", draft="false", base_ref="main")),
                           ("push to main", dict(event="push", ref_name="main", before="abc"))):
        code, out = run_plan(m, scope="", windows="", changed=[], **settings)
        problems += is_exactly(what + ", no changed path: selected", out["selected"], "0") + is_exactly(what + ": docs_only", out["docs_only"], "true")
    return problems


def case_a_change_that_is_only_top_level_documentation_runs_no_test_file(m):
    """Every changed path a .md file in the top folder, or no change at all: no file runs, and the plan says documentation. This is
    the selection itself, which reads no event: a manual run with no changed path never gets here, it runs as scope full."""
    problems = []
    for changed in (["README.md"], ["CONTRIBUTING.md", "AGENTS.md", "CLAUDE.md"], []):
        problems += is_exactly("selected for " + repr(changed), chosen(m, changed, "changed"), [])
        plan = m.build_plan(changed, TESTS, "changed", "yes", WEIGHTS)
        problems += is_exactly("jobs for " + repr(changed), [plan["linux"], plan["inline"], plan["windows"], plan["sql"], plan["docs_only"]],
                               [[], [], [], [], True])
    plan = m.build_plan(["engines/windmill/README.md"], TESTS, "changed", "yes", WEIGHTS)
    problems += is_exactly("a .md file in a folder is not documentation", plan["docs_only"], False)
    return problems


# ---- Windows

def case_windows_auto_and_yes_run_the_whole_windows_set_for_any_code_change(m):
    """A change in number-check, which no Windows file lives in, still runs every Windows file: the Windows files read shared code
    through imports (a change to mc_common.py is read by the windmill flow test and test_wait.py). auto and yes are the same."""
    problems = []
    for windows in ("auto", "yes"):
        for path in ("components/number-check/check.py", "engines/morning-check/mc_common.py", "engines/windmill/README.md"):
            problems += is_exactly(f"windows {windows}, change to {path}", windows_of(m, [path], "changed", windows), WINDOWS_TESTS)
    return problems


def case_windows_runs_no_file_for_documentation_only(m):
    """auto and yes start no Windows job when only top-level documentation changed."""
    problems = is_exactly("auto, docs only", windows_of(m, ["README.md"], "changed", "auto"), [])
    problems += is_exactly("yes, docs only", windows_of(m, ["README.md"], "changed", "yes"), [])
    return problems


def case_windows_no_runs_no_windows_file(m):
    """no runs none, also for a full run and for a change in a Windows folder."""
    problems = is_exactly("full", windows_of(m, [], "full", "no"), [])
    problems += is_exactly("step-runner change", windows_of(m, ["engines/step-runner/steps.json"], "changed", "no"), [])
    return problems


def case_windows_auto_runs_the_whole_windows_set_for_a_full_run_and_a_workflow_change(m):
    """A full run and a change to the workflow select every file, so auto runs every Windows file."""
    problems = is_exactly("full", windows_of(m, [], "full", "auto"), WINDOWS_TESTS)
    problems += is_exactly("workflow change", windows_of(m, [".github/workflows/ci.yml"], "changed", "auto"), WINDOWS_TESTS)
    return problems


def case_the_windows_set_of_the_tree_is_pinned(m):
    """On the whole tree, a code change with Windows auto runs exactly these files: a file dropped from WINDOWS_SET (or one
    that find_test_files stops finding) is never run on Windows again."""
    tests = m.find_test_files()
    return is_exactly("Windows files of the tree", windows_of(m, ["engines/step-runner/steps.json"], "changed", "auto", tests), WINDOWS_ALL)


def case_every_file_of_the_windmill_flow_test_is_in_the_windows_set(m):
    """#720: the flow test is a dozen files that run on Windows, and a new part (a fourth plants file) left out of WINDOWS_SET runs on
    Linux only while the pin above, which lists the same names by hand, is edited with it. Each test_morning_check_flow*.py of the
    tree is in the set, and the tree has some."""
    files = [f for f in m.find_test_files() if f.startswith("engines/windmill/tests/test_morning_check_flow")]
    problems = [] if files else ["the tree has no test_morning_check_flow file"]
    return problems + [f"{f} is not in WINDOWS_SET" for f in files if f not in m.WINDOWS_SET]


class Holds:
    """The value the finder gives a name it does not know (shutil, HAVE_TOOL): truthy, and itself for any attribute or call, so that
    `os.name == "nt" and shutil.which("cmd")` is taken as `os.name == "nt"` and the other part is taken to hold."""

    def __getattr__(self, name):
        return self

    def __call__(self, *args, **kwargs):
        return self

    def __bool__(self):
        return True


class Scope(dict):
    """The names a skip condition is evaluated with: os and sys of one system, and Holds for any other name."""

    def __missing__(self, name):
        return Holds()


def call_name(node):
    """The name a call or a raised exception goes by: `skipTest` of self.skipTest(...), `SkipTest` of unittest.SkipTest."""
    node = node.func if isinstance(node, ast.Call) else node
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")


def skips_the_test(statement):
    """Whether a statement skips: `raise unittest.SkipTest(...)` or `raise SkipTest`, or a call of skipTest, also as `return self.skipTest(...)`."""
    if isinstance(statement, ast.Raise):
        return statement.exc is not None and call_name(statement.exc) == "SkipTest"
    if isinstance(statement, (ast.Expr, ast.Return)):
        return isinstance(statement.value, ast.Call) and call_name(statement.value) == "skipTest"
    return False


def skip_conditions(tree):
    """(line, kind, the condition) of each skip in a parsed file, where kind is "skipIf" when the skip holds if the condition does and
    "skipUnless" when it holds if the condition does not: the decorators and calls of skipUnless and skipIf, and an `if` whose body
    skips (at module level, in setUpClass or in a case), which is a skipIf on the test of the `if`, and one whose else branch skips,
    which is a skipUnless on it. In an elif chain the else belongs to the last if, so an else that skips is a skipUnless on the last test alone; a skip in the body of any if of the chain is a skipIf on that if's test."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and node.args and call_name(node) in ("skipUnless", "skipIf"):
            yield node.lineno, call_name(node), node.args[0]
        elif isinstance(node, ast.If):
            if any(skips_the_test(statement) for statement in node.body):
                yield node.lineno, "skipIf", node.test
            if any(skips_the_test(statement) for statement in node.orelse):
                yield node.lineno, "skipUnless", node.test


def windows_only_skip_files():
    """The test files of the tree with a unittest skip that holds on Linux and not on Windows: a skipUnless or a skipIf on os.name
    or sys.platform, or an `if` on one that raises SkipTest or calls skipTest. Each condition is run once with the values of each
    system, so skipUnless(os.name == "nt"), skipIf(os.name != "nt") and skipUnless(sys.platform.startswith("win")) all count, and
    skipIf(os.name == "nt") does not. A name other than os and sys is taken to hold (Holds) when it stands alone, as an attribute or
    as a call (X, X.y, shutil.which("cmd")). After `and` such a part is not the reason a skip is missed. After `or` it makes the whole
    condition hold, so skipUnless(os.name == "nt" or X) is missed. A comparison of one with ==, `in` or `is`, and `not X`, is False,
    so a skip behind `and` is missed. A comparison with != or `is not` holds."""
    systems = {"Windows": ("nt", "win32"), "Linux": ("posix", "linux")}
    found = {}
    for rel in tree_test_files():
        for line, kind, condition in skip_conditions(ast.parse((TREE / rel).read_text(encoding="utf-8"))):
            source = ast.unparse(condition)
            if "os.name" not in source and "sys.platform" not in source:
                continue
            skipped = {}
            for system, (os_name, platform_name) in systems.items():
                scope = Scope(os=types.SimpleNamespace(name=os_name), sys=types.SimpleNamespace(platform=platform_name))
                try:
                    # The scope is the globals, not the locals: a lambda and (before 3.12) a comprehension read their names from the
                    # globals, and with locals they would raise NameError for os and sys, which the except below takes as "skip not found".
                    holds = bool(eval(source, Scope(scope, __builtins__={})))
                except Exception:
                    break
                skipped[system] = holds if kind == "skipIf" else not holds
            else:
                if skipped["Linux"] and not skipped["Windows"]:
                    found.setdefault(rel, []).append(line)
    return found


def case_every_test_file_with_a_windows_only_skip_is_in_the_windows_set(m):
    """A file whose cases run only on Windows (a skipUnless on os.name or sys.platform) is skipped on Linux, and a file with skips
    passes, so a file left out of WINDOWS_SET is green and has never run those cases in CI (#63: test_ledger_step.py). Each such
    file of the tree is in the set, and the tree has some."""
    files = windows_only_skip_files()
    problems = [] if files else ["the tree has no test file with a Windows-only skip, so the case checks nothing"]
    return problems + [f"{f} has a Windows-only skip at line {lines[0]} and is not in WINDOWS_SET" for f, lines in sorted(files.items()) if f not in m.WINDOWS_SET]


def case_the_windows_only_skip_finder_counts_a_skip_unless_and_not_a_skip_if_on_windows(m):
    """The finder is what the case above stands on: a skip that holds on Linux only is found, and a skip of Windows is not. The decorators
    come first. After them a condition with a second part that is an attribute or a call of a name other than os and sys, and the skips that
    are no decorator: an `if` on os.name or sys.platform that raises SkipTest or calls skipTest, at module level, in setUpClass and in a
    case, in the body or the else branch, also as `return self.skipTest(...)` (a skip of Windows, or an `if` with no skip in it, is not
    found). Last the condition itself: one with a lambda or a comprehension in it reads os and sys from the globals."""
    problems = []
    on_class = "import os, sys, unittest\n@{}\nclass T(unittest.TestCase):\n    pass\n"
    in_class = "import os, sys, unittest\nclass T(unittest.TestCase):\n{}"
    forms = [(on_class.format(decorator), decorator, want) for decorator, want in (
        ('unittest.skipUnless(os.name == "nt", "x")', True), ('unittest.skipIf(os.name != "nt", "x")', True),
        ('unittest.skipUnless(sys.platform.startswith("win"), "x")', True), ('unittest.skipIf(os.name == "nt", "x")', False),
        ('unittest.skipUnless(sys.platform.startswith("linux"), "x")', False), ('unittest.skipIf(sys.platform == "win32", "x")', False),
        ('unittest.skipIf(not HAVE_TOOL, "x")', False),
        ('unittest.skipUnless(os.name == "nt" and shutil.which("cmd"), "x")', True),
        ('unittest.skipIf(os.name != "nt" or not HAVE_TOOL, "x")', True),
        ('unittest.skipUnless(os.name == "posix" and shutil.which("sh"), "x")', False))]
    forms += [
        ('import os, unittest\nif os.name != "nt":\n    raise unittest.SkipTest("x")\n', "module level raise of unittest.SkipTest", True),
        ('import os\nfrom unittest import SkipTest\nif os.name != "nt":\n    raise SkipTest\n', "module level raise of SkipTest", True),
        ('import os, unittest\nif os.name == "nt":\n    raise unittest.SkipTest("x")\n', "module level raise on Windows", False),
        (in_class.format('    @classmethod\n    def setUpClass(cls):\n        if sys.platform != "win32":\n            raise unittest.SkipTest("x")\n'),
         "setUpClass raise", True),
        (in_class.format('    def test_a(self):\n        if os.name != "nt":\n            self.skipTest("x")\n'), "skipTest in a case", True),
        (in_class.format('    def test_a(self):\n        if os.name == "nt":\n            self.skipTest("x")\n'), "skipTest in a case on Windows", False),
        (in_class.format('    def test_a(self):\n        if os.name != "nt" and HAVE_TOOL:\n            self.skipTest("x")\n'),
         "skipTest in a case with a second part", True),
        (in_class.format('    def test_a(self):\n        if os.name != "nt":\n            print("x")\n'), "an if with no skip", False),
        (in_class.format('    def test_a(self):\n        if not HAVE_TOOL:\n            self.skipTest("x")\n'), "skipTest on no system", False),
        # The else branch of an if on the system skips on the other system (skipUnless on the test of the if), and a skip can be returned.
        (in_class.format('    def test_a(self):\n        if os.name == "nt":\n            pass\n        else:\n            self.skipTest("x")\n'),
         "skipTest in the else branch of a test of Windows", True),
        ('import os, unittest\nif os.name == "nt":\n    pass\nelse:\n    raise unittest.SkipTest("x")\n',
         "module level raise in the else branch of a test of Windows", True),
        (in_class.format('    def test_a(self):\n        if os.name != "nt":\n            pass\n        else:\n            self.skipTest("x")\n'),
         "skipTest in the else branch of a test of Linux", False),
        (in_class.format('    def test_a(self):\n        if os.name == "nt":\n            pass\n        else:\n            print("x")\n'),
         "an else branch with no skip", False),
        (in_class.format('    def test_a(self):\n        if os.name != "nt":\n            return self.skipTest("x")\n'), "return of skipTest", True),
        (in_class.format('    def test_a(self):\n        if os.name == "nt":\n            return self.skipTest("x")\n'), "return of skipTest on Windows", False),
        (in_class.format('    def test_a(self):\n        if os.name != "nt":\n            return 1\n'), "a return that is no skip", False),
        # A lambda reads its names from the globals, and so does a comprehension before Python 3.12: the scope must be the globals.
        (on_class.format('unittest.skipUnless((lambda: os.name == "nt")(), "x")'), "skipUnless with a lambda", True),
        (on_class.format('unittest.skipIf((lambda: os.name == "nt")(), "x")'), "skipIf of Windows with a lambda", False),
        (on_class.format('unittest.skipUnless([os.name == name for name in ("nt",)][0], "x")'), "skipUnless with a comprehension", True),
        (on_class.format('unittest.skipIf([sys.platform == name for name in ("win32",)][0], "x")'), "skipIf of Windows with a comprehension", False)]
    for text, what, want in forms:
        with tempfile.TemporaryDirectory() as tmp:
            folder = pathlib.Path(tmp)
            (folder / "test_x.py").write_text(text, encoding="utf-8")
            with mock.patch.object(sys.modules[__name__], "TREE", folder), mock.patch.object(sys.modules[__name__], "tree_test_files", lambda: ["test_x.py"]):
                got = bool(windows_only_skip_files())
        problems += [] if got == want else [f"{what}: found {got}, wanted {want}"]
    return problems


# ---- one job for a small run

def case_a_small_linux_run_is_run_inside_the_plan_job(m):
    """One Linux shard and no Windows or SQL file: the files are inline and no Linux shard is left."""
    plan = m.build_plan(["components/number-check/check.py"], NO_SERVER_TESTS, "changed", "no", WEIGHTS, DRAFT)
    return is_exactly("inline", plan["inline"], sorted(NO_SERVER_TESTS)) + is_exactly("linux shards", plan["linux"], [])


def case_a_run_with_windows_files_is_not_inline(m):
    """The same selection with windows yes has Windows files, so the Linux files stay in a shard."""
    plan = m.build_plan(["components/number-check/check.py"], NO_SERVER_TESTS, "changed", "yes", WEIGHTS, DRAFT)
    return is_exactly("inline", plan["inline"], []) + is_exactly("linux files", sorted(f for sh in plan["linux"] for f in sh),
                                                                   sorted(NO_SERVER_TESTS))


def case_a_run_with_a_server_file_is_not_inline(m):
    """A selection with a server file has the sql job, so the Linux files stay in a shard. Each T-SQL test file and the install.sql
    of its component starts the sql job too, because the sql job runs them (#587)."""
    plan = m.build_plan(["components/run-ledger/install.sql"], TESTS, "changed", "no", WEIGHTS, DRAFT)
    problems = is_exactly("inline", plan["inline"], []) + is_exactly("sql", plan["sql"], [EVENTS, RACE]) + is_exactly(
        "linux files", sorted(f for sh in plan["linux"] for f in sh), sorted(NO_SERVER_TESTS))
    for path in ("components/overnight-events-reader/test.sql", "components/overnight-events-reader/test-restart.sql",
                 "components/overnight-events-reader/install.sql", "components/run-ledger/test.sql",
                 "components/quoted-identifier-check/test.sql", "components/quoted-identifier-check/install.sql"):
        problems += is_exactly("sql job for a change to " + path, m.build_plan([path], TESTS, "changed", "no", WEIGHTS, DRAFT)["sql"], [EVENTS, RACE])
    return problems


def case_a_run_that_needs_more_than_one_shard_is_not_inline(m):
    """Sixteen files of 300 seconds each need the most shards there are for one Python (8), so none runs in the plan job."""
    plan = m.build_plan(["components/number-check/check.py"], NO_SERVER_TESTS, "changed", "no", {"default_seconds": 300, "seconds": {}}, DRAFT)
    return is_exactly("inline", plan["inline"], []) + is_exactly("shards", len(plan["linux"]), 8)


BASES_SEEN = []
# The job summary that the last run_plan wrote (one string, or none).
SUMMARY_SEEN = []


def run_plan(m, event, scope, windows, changed, draft="false", ref_name="", before="", base_ref="", tests=TESTS, action="", argv=None):
    """The outputs plan_command writes, as a dict, for the changed paths and a fixed list of test files (None: the real tree).
    BASES_SEEN holds the base that plan_command asked git to count the changes from."""
    BASES_SEEN.clear()
    with tempfile.TemporaryDirectory() as folder:
        out = pathlib.Path(folder) / "output.txt"
        weights = pathlib.Path(folder) / "weights.json"
        weights.write_text(json.dumps(WEIGHTS), encoding="utf-8")
        env = {"GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(pathlib.Path(folder) / "summary.md")}
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, env))
            stack.enter_context(mock.patch.object(m, "changed_paths", lambda base: BASES_SEEN.append(base) or changed))
            if tests is not None:
                stack.enter_context(mock.patch.object(m, "find_test_files", lambda: tests))
            stack.enter_context(mock.patch.object(m, "WEIGHTS_FILE", weights))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            # argv: the arguments the workflow itself passes (see the wiring case), else the values given here.
            code = m.main(argv) if argv is not None else m.plan_command(argparse.Namespace(
                event=event, scope=scope, windows=windows, draft=draft, action=action, ref_name=ref_name, before=before,
                base_ref=base_ref, base=""))
        values = dict(line.split("=", 1) for line in out.read_text(encoding="utf-8").splitlines())
        summary = pathlib.Path(folder) / "summary.md"
        SUMMARY_SEEN[:] = [summary.read_text(encoding="utf-8")] if summary.exists() else []
    return code, values


def case_the_plan_outputs_start_one_job_for_a_small_run(m):
    """A small run: inline_run true with its files, no Linux, Windows or sql job, and the count of selected files. LangGraph is
    installed for a LangGraph test."""
    code, out = run_plan(m, "pull_request", "", "", ["components/number-check/check.py"], draft="true", base_ref="main", tests=NO_SERVER_TESTS)
    keys = ("linux_run", "windows_run", "sql_run", "inline_run", "inline_files", "inline_pip", "selected", "docs_only")
    return is_exactly("exit code", code, 0) + is_exactly("outputs", [out[k] for k in keys], [
        "false", "false", "false", "true", as_json(sorted(NO_SERVER_TESTS)), "true", str(len(NO_SERVER_TESTS)), "false"])


def case_the_plan_outputs_of_a_docs_only_run_start_no_job(m):
    """Top-level documentation only: every job output is false, nothing is selected, docs_only is true and the plan passes."""
    code, out = run_plan(m, "workflow_dispatch", "changed", "auto", ["README.md", "CONTRIBUTING.md"])
    keys = ("linux_run", "windows_run", "sql_run", "inline_run", "inline_files", "inline_pip", "selected", "docs_only")
    return is_exactly("exit code", code, 0) + is_exactly("outputs", [out[k] for k in keys],
                                                          ["false", "false", "false", "false", "[]", "false", "0", "true"])


def case_the_schedule_plan_starts_the_linux_windows_and_sql_jobs(m):
    """The daily run is full with Windows: Linux shards, Windows shards and the sql job, and nothing inline."""
    code, out = run_plan(m, "schedule", "", "", ["README.md"])
    keys = ("linux_run", "windows_run", "sql_run", "inline_run", "sql")
    return is_exactly("exit code", code, 0) + is_exactly("outputs", [out[k] for k in keys], ["true", "true", "true", "false", as_json([EVENTS, RACE])])


def case_a_draft_pull_request_runs_linux_only_and_a_ready_one_adds_the_windows_files(m):
    """The same change to step-runner: a draft starts no Windows job, a pull request that is not a draft starts one."""
    change = ["engines/step-runner/steps.json"]
    draft = run_plan(m, "pull_request", "", "", change, draft="true", base_ref="main", tests=NO_SERVER_TESTS)[1]
    ready = run_plan(m, "pull_request", "", "", change, draft="false", base_ref="main", tests=NO_SERVER_TESTS)[1]
    keys = ("windows_run", "linux_run", "inline_run")
    return is_exactly("draft", [draft[k] for k in keys], ["false", "false", "true"]) + is_exactly(
        "ready", [ready[k] for k in keys], ["true", "true", "false"])


def case_a_push_to_main_or_to_a_train_branch_runs_the_changed_scope_with_windows(m):
    """A push is not a full run: documentation runs nothing, a code change runs every file and the Windows set."""
    problems = is_exactly("push settings", m.settings_for("push", "", ""), ("changed", "auto"))
    for ref in ("main", "train/2026-12-07"):
        out = run_plan(m, "push", "", "", ["engines/step-runner/steps.json"], ref_name=ref, before="abc")[1]
        problems += is_exactly("windows job of a push to " + ref, out["windows_run"], "true")
        docs = run_plan(m, "push", "", "", ["README.md"], ref_name=ref, before="abc")[1]
        problems += is_exactly("jobs of a docs push to " + ref, [docs[k] for k in ("linux_run", "windows_run", "sql_run", "inline_run")],
                               ["false"] * 4)
    return problems


def case_the_changes_are_counted_from_the_commit_before_a_push_to_main_and_from_main_otherwise(m):
    """base_for: the commit before a push to main, the base branch of a pull request, main for a train branch or a manual run.
    plan_command asks git for that base."""
    problems = is_exactly("push to main", m.base_for("push", "main", "abc123", ""), "abc123")
    problems += is_exactly("push to a train branch", m.base_for("push", "train/x", "abc123", ""), "origin/main")
    problems += is_exactly("pull request to dev", m.base_for("pull_request", "5/merge", "", "dev"), "origin/dev")
    problems += is_exactly("pull request to main", m.base_for("pull_request", "5/merge", "", "main"), "origin/main")
    problems += is_exactly("manual run", m.base_for("workflow_dispatch", "ci", "", ""), "origin/main")
    run_plan(m, "push", "", "", ["README.md"], ref_name="main", before="abc123")
    problems += is_exactly("base asked of git for a push to main", list(BASES_SEEN), ["abc123"])
    run_plan(m, "pull_request", "", "", ["README.md"], base_ref="dev")
    problems += is_exactly("base asked of git for a pull request", list(BASES_SEEN), ["origin/dev"])
    return problems


# ---- the whole tree

def tree_test_files():
    """Every test_*.py under the tree, found with os.walk and not with the code under test, outside .git."""
    found = []
    for folder, dirs, names in os.walk(TREE):
        dirs[:] = [d for d in dirs if d != ".git"]
        found += [(pathlib.Path(folder) / n).relative_to(TREE).as_posix() for n in names if n.startswith("test_") and n.endswith(".py")]
    return sorted(found)


def case_find_test_files_finds_every_test_file_of_the_tree(m):
    """The plan's list is every test_*.py of the tree, and each component and each engine tests folder that holds one has a file in
    it. A find that skips a folder, or finds nothing, starts no job and a run could be green with nothing run."""
    found = m.find_test_files()
    problems = is_exactly("test files of the tree", found, tree_test_files())
    for kind, pattern in (("components", "components/*/test_*.py"), ("engines", "engines/*/tests/test_*.py")):
        holders = sorted({pathlib.PurePosixPath(p.relative_to(TREE).as_posix()).parent.as_posix() for p in TREE.glob(pattern)})
        problems += [] if holders else [f"no folder under {kind} holds a test file, so the case checks nothing"]
        for folder in holders:
            problems += [] if any(f.startswith(folder + "/") for f in found) else [f"find_test_files finds no file under {folder}"]
    return problems


def case_every_file_the_sets_name_exists_and_is_a_test_file_of_the_tree(m):
    """Each member of WINDOWS_SET, SQL_FILES, SKIPPED and LANGGRAPH_IMPORTER_TESTS is a test file of the tree: a renamed file would drop out silently."""
    tree = set(tree_test_files())
    problems = []
    for name, members in (("WINDOWS_SET", m.WINDOWS_SET), ("SQL_FILES", m.SQL_FILES), ("SKIPPED", m.SKIPPED),
                          ("LANGGRAPH_IMPORTER_TESTS", m.LANGGRAPH_IMPORTER_TESTS)):
        for member in sorted(members):
            problems += [] if member in tree and (TREE / member).is_file() else [f"{name} names {member}, which is not a test file of the tree"]
    return problems


def case_every_entry_of_not_tests_and_all_skip_allowed_is_real_and_gives_its_reason(m):
    """NOT_TESTS names a file of the tree that looks like a test and is not one, and ALL_SKIP_ALLOWED names a test file of the tree
    with a system and a reason. An entry for a renamed file would hide nothing and say nothing (#572)."""
    tree = set(tree_test_files())
    problems = []
    for member, reason in sorted(m.NOT_TESTS.items()):
        problems += [] if (TREE / member).is_file() and m.LOOKS_LIKE_TEST.fullmatch(pathlib.PurePosixPath(member).name) else [f"NOT_TESTS names {member}, which is not a file of the tree that looks like a test"]
        problems += [] if reason.strip() else [f"NOT_TESTS gives no reason for {member}"]
    for member, entry in sorted(m.ALL_SKIP_ALLOWED.items()):
        problems += [] if member in tree else [f"ALL_SKIP_ALLOWED names {member}, which is not a test file of the tree"]
        problems += [] if isinstance(entry, tuple) and len(entry) == 2 and entry[0] in ("Linux", "Windows", "Darwin") and entry[1].strip() else [
            f"ALL_SKIP_ALLOWED gives {member} no system (Linux, Windows or Darwin) and reason: {entry!r}"]
    return problems + ([] if m.NOT_TESTS else ["NOT_TESTS is empty, but components/fix-test/fix_test.py looks like a test"])


# ---- discovery: one rule, test_*.py

def can_make_links():
    """True when this account can make a symbolic link (a Windows account without the right cannot)."""
    with tempfile.TemporaryDirectory() as folder:
        try:
            os.symlink(pathlib.Path(folder) / "gone", pathlib.Path(folder) / "link")
        except (OSError, NotImplementedError):
            return False
    return True


def tree_plan(m, files, dirs=(), links=(), **patches):
    """(exit code, the lines the plan printed to stderr, the outputs it wrote) of plan_command on a small tree of empty files and
    folders in a folder of its own, for a manual run of scope changed with no Windows file. links is (name, target) pairs, each a
    symbolic link to a path relative to the tree (a target that is not there makes a broken link)."""
    real_find = m.find_test_files
    with tempfile.TemporaryDirectory() as folder:
        root = pathlib.Path(folder) / "tree"
        for rel in files:
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text("", encoding="utf-8")
        for rel in dirs:
            (root / rel).mkdir(parents=True, exist_ok=True)
        for rel, target in links:
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            os.symlink(root / target, root / rel)
        weights = pathlib.Path(folder) / "weights.json"
        weights.write_text(json.dumps(WEIGHTS), encoding="utf-8")
        out = pathlib.Path(folder) / "output.txt"
        env = {"GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(pathlib.Path(folder) / "summary.md")}
        err = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, env))
            stack.enter_context(mock.patch.object(m, "ROOT", root))
            stack.enter_context(mock.patch.object(m, "WEIGHTS_FILE", weights))
            stack.enter_context(mock.patch.object(m, "changed_paths", lambda base: None))
            stack.enter_context(mock.patch.object(m, "find_test_files", lambda: real_find(root)))
            for name, value in patches.items():
                stack.enter_context(mock.patch.object(m, name, value))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            stack.enter_context(contextlib.redirect_stderr(err))
            code = m.plan_command(argparse.Namespace(event="workflow_dispatch", scope="changed", windows="no", draft="false", action="", ref_name="",
                                                     before="", base_ref="", base=""))
            found = real_find(root)
        outputs = out.read_text(encoding="utf-8") if out.exists() else ""
    return code, err.getvalue().splitlines(), outputs, found


def refusal(rel):
    return f"ci plan error: {rel} looks like a test file but only test_*.py runs, so it never runs: rename it to test_*.py"


def refusal_of_a_link(rel):
    return f"ci plan error: {rel} is named like a test file but is not a file (a broken link?), so it never runs: fix or remove it"


# Names that read as a test and are not test_*.py: each is refused, and the plan exits 1 with one line that names it.
REFUSED_NAMES = ["pkg/x_test.py", "pkg/tests.py", "pkg/Test_x.py", "pkg/test-x.py", "pkg/test_x.PY", "pkg/test.py", "pkg/x_tests.py",
                 "pkg/tests_x.py", "pkg/x-test.py", "pkg/TESTS.py", "pkg/te" + chr(0x17F) + "t_x.py", ".hid/x_test.py"]
# Names with another ending: test_*.pyw, test_*.py.<anything> and a trailing space (not made on Windows, which drops the space and the dot).
REFUSED_ENDINGS = ["pkg/test_x.pyw", "pkg/test_x.py.bak", "pkg/test_x.PYW"] + ([] if os.name == "nt" else ["pkg/test_x.py ", "pkg/test_x.py."])
# Names that read as words, or are not Python: passed, not refused.
WORD_NAMES = ["pkg/testing_utils.py", "pkg/latest.py", "pkg/contest.py", "pkg/conftest.py", "pkg/testx.py", "pkg/xtest.py", "pkg/test_data.json",
              "pkg/attest.py", "pkg/protest_x.py"]


def case_a_file_that_looks_like_a_test_by_another_name_fails_the_plan_and_the_plan_names_it(m):
    """*_test.py, tests.py, test.py, x_tests.py, tests_x.py, x-test.py, Test_x.py, TESTS.py, test-x.py, test_x.PY, a name whose s is
    U+017F and a file in a dotted folder are never picked up, so a file named so never ran and CI stayed green. Each makes the plan
    exit 1 with a line that names it, and writes no output, so ci-ok fails (#572)."""
    problems = []
    for rel in ("pkg/x_test.py", "pkg/tests.py", "pkg/Test_x.py", "pkg/test-x.py", "pkg/test_x.PY") + tuple(REFUSED_NAMES[5:]):
        code, err, outputs, _ = tree_plan(m, ["test_ok.py", rel])
        problems += is_exactly(rel + ": exit code", code, 1) + is_exactly(rel + ": stderr", err, [refusal(rel)])
        problems += is_exactly(rel + ": outputs written", outputs, "")
    code, err, _, _ = tree_plan(m, ["test_ok.py", "b/tests.py", "a/x_test.py"])
    return problems + is_exactly("two files: exit code", code, 1) + is_exactly("two files: stderr", err, [refusal("a/x_test.py"), refusal("b/tests.py")])


def case_a_test_name_with_another_ending_or_a_broken_link_or_a_link_fails_the_plan_and_the_plan_names_it(m):
    """test_x.pyw, test_x.py.bak, a name with a trailing space, a broken link named test_gone.py, and a link named like a test
    that points at a real file (link_test.py) are never run, so each makes the plan exit 1 with a line that names it (#572)."""
    problems = []
    for rel in REFUSED_ENDINGS:
        code, err, outputs, _ = tree_plan(m, ["test_ok.py", rel])
        problems += is_exactly(rel + ": exit code", code, 1) + is_exactly(rel + ": stderr", err, [refusal(rel)])
        problems += is_exactly(rel + ": outputs written", outputs, "")
    # A name with trailing white space is not made on Windows, so the rule that reads it is given the names as strings, on every system.
    for name, want in (("test_x.py ", True), ("x_test.py ", True), ("test_x.pyw ", True), ("test_x.py.bak	", True), ("latest.py ", False)):
        problems += is_exactly("looks_like_test of " + repr(name), m.looks_like_test(name), want)
    if can_make_links():
        code, err, outputs, _ = tree_plan(m, ["test_ok.py"], links=[("pkg/test_gone.py", "nothing")])
        problems += is_exactly("broken link: exit code", code, 1) + is_exactly("broken link: stderr", err, [refusal_of_a_link("pkg/test_gone.py")])
        problems += is_exactly("broken link: outputs written", outputs, "")
        code, err, _, _ = tree_plan(m, ["test_ok.py", "real.py"], links=[("pkg/link_test.py", "real.py")])
        problems += is_exactly("link named like a test: exit code", code, 1) + is_exactly("link named like a test: stderr", err, [refusal("pkg/link_test.py")])
        code, err, _, found = tree_plan(m, ["test_ok.py", "real.py"], links=[("pkg/test_link.py", "real.py")])
        problems += is_exactly("link named test_*.py to a real file: exit code", code, 0) + is_exactly("link named test_*.py: found", found, ["pkg/test_link.py", "test_ok.py"])
    return problems


def case_the_one_rule_is_test_star_py_and_a_folder_is_never_a_test_file_or_a_refusal(m):
    """test_*.py files run, a folder named like a test is not listed and not refused, .git is not read, a file that is not a test by
    any name or reads as a word (testing_utils.py, latest.py, contest.py, conftest.py, testx.py, xtest.py) is left alone, and a
    file of NOT_TESTS is not refused (#572)."""
    files = ["test_ok.py", "pkg/test_two.py", "pkg/helper.py", "pkg/fix_test.py", ".git/hooks/test-x.py"] + WORD_NAMES
    code, err, outputs, found = tree_plan(m, files, dirs=["pkg/test_dir.py", "pkg/sub_test.py", "pkg/tests.py"],
                                          NOT_TESTS={"pkg/fix_test.py": "the program a test file tests"})
    problems = is_exactly("exit code", code, 0) + is_exactly("stderr", err, [])
    problems += is_exactly("test files", found, ["pkg/test_two.py", "test_ok.py"])
    problems += [] if "\nselected=2\n" in "\n" + outputs else ["the plan did not select the two test files: " + outputs]
    code, err, _, _ = tree_plan(m, files, dirs=["pkg/test_dir.py"])
    return problems + is_exactly("without NOT_TESTS: stderr", err, [refusal("pkg/fix_test.py")])


def case_the_plan_of_a_code_change_on_the_tree_selects_every_file_and_passes_ci_ok(m):
    """The real plan of a change in engines/ on the real tree: every test file, the server files in the sql job, a count, and
    ci-ok finds no problem for jobs that all succeeded. A plan that selects no file gives ci-ok a problem."""
    code, out = run_plan(m, "workflow_dispatch", "changed", "auto", ["engines/step-runner/steps.json"], tests=None)
    # Every file but the selector's own cases, which the plan job runs and no shard does.
    problems = is_exactly("exit code", code, 0) + is_exactly("selected", out["selected"], str(len(tree_test_files()) - 1))
    problems += is_exactly("sql", out["sql"], as_json(sorted(m.SQL_FILES)))
    jobs = {"linux": (out["linux_run"], "success"), "windows": (out["windows_run"], "success"), "sql": (out["sql_run"], "success")}
    problems += is_exactly("ci-ok problems", m.check_problems("success", jobs, out["inline_run"], "true" if out["inline_run"] == "true" else "",
                                                              out["selected"], out["docs_only"]), [])
    return problems


def case_a_plan_that_selects_no_file_for_a_code_change_fails_ci_ok(m):
    """The plan of a code change when no test file is found: selected 0 and docs_only false, which ci-ok reports."""
    code, out = run_plan(m, "workflow_dispatch", "changed", "auto", ["engines/step-runner/steps.json"], tests=[])
    jobs = {"linux": (out["linux_run"], "skipped"), "windows": (out["windows_run"], "skipped"), "sql": (out["sql_run"], "skipped")}
    got = m.check_problems("success", jobs, out["inline_run"], "", out["selected"], out["docs_only"])
    return is_exactly("exit code", code, 0) + is_exactly("ci-ok problems", got, ["a change that is not documentation selected no test file"])


UNSAFE_TEST_PATHS = [("pkg/test_a b.py", "white space"), ("pkg/test_a\tb.py", "white space"), ("my dir/test_x.py", "white space"),
                     ("pkg/test_a*.py", "a glob character"), ("pkg/test_a?.py", "a glob character"), ("pkg/test_a[1].py", "a glob character"),
                     ("pkg/test_a]b.py", "a glob character"), ("-h/test_x.py", "a part that starts with -"),
                     ("pkg/--help/test_x.py", "a part that starts with -"), ("pkg/-test_x.py", "a part that starts with -")]


def case_the_plan_refuses_a_test_path_with_white_space_a_glob_character_or_a_part_that_starts_with_a_dash(m):
    """Such a path is split, expanded or read as an option by a shell that is handed a list of words, so the plan fails and names
    it, as it does for a file with an odd name: exit 1, one error line for the path, no output written. A path with a dash inside a
    name and ordinary paths pass."""
    problems = []
    for rel, why in UNSAFE_TEST_PATHS:
        code, err, outputs, _ = tree_plan(m, [], find_test_files=lambda rel=rel: ["pkg/test_ok.py", rel])
        problems += is_exactly(f"{rel!r}: exit code", code, 1) + is_exactly(f"{rel!r}: stderr", len(err), 1)
        problems += [] if err and repr(rel) in err[0] and why in err[0] else [f"{rel!r}: the error line does not name it and say {why!r}: {err}"]
        problems += is_exactly(f"{rel!r}: outputs", outputs, "")
    code, err, outputs, _ = tree_plan(m, [], find_test_files=lambda: ["pkg/test_ok.py", "my-pkg/sub-dir/test_a-b.py", "pkg/test_a_b.py"])
    return problems + is_exactly("ordinary paths: exit code", code, 0) + is_exactly("ordinary paths: stderr", err, [])


def case_run_reads_its_files_from_the_json_in_ci_test_files_so_a_path_is_never_split(m):
    """The files are a JSON list in CI_TEST_FILES: a name with a space, and a name that reads as an option, run as the one file each is,
    in the order given, and the run ends with the count of the files it was given."""
    names = ["has space.py", "--help.py", "plain.py"]
    scripts = {name: "print('PASS fine')\n" for name in names}
    code, text, _ = run_files(m, scripts, environ={"CI_TEST_FILES": as_json(names), "CI_TEST_COUNT": str(len(names))})
    lines = [line.split(" rc=0 ")[0] for line in text.splitlines()]
    problems = is_exactly("exit code", code, 0) + is_exactly("lines", lines[:3], [f"OK   {name}" for name in names])
    return problems + [] if text.splitlines() and text.splitlines()[-1].startswith("TOTAL files=3 skipped_files=0 failed=0") else problems + [
        "the last line is not the TOTAL of three files: " + text]


def case_run_refuses_a_list_that_is_missing_malformed_empty_repeating_or_given_twice_and_runs_no_file(m):
    """Each of these ends with exit 1, a `ci run error` line and no file run (no OK line)."""
    one = {"ok.py": "print('PASS fine')\n"}
    problems = []
    for what, environ, positional in (
            ("no list at all", {}, []), ("an empty variable", {"CI_TEST_FILES": ""}, []), ("not JSON", {"CI_TEST_FILES": "ok.py"}, []),
            ("an object", {"CI_TEST_FILES": '{"ok.py": 1}'}, []), ("an empty list", {"CI_TEST_FILES": "[]"}, []),
            ("a number in the list", {"CI_TEST_FILES": '["ok.py", 3]'}, []), ("an empty name", {"CI_TEST_FILES": '["ok.py", ""]'}, []),
            ("a name twice", {"CI_TEST_FILES": '["ok.py", "ok.py"]'}, []),
            ("the list and a command line", {"CI_TEST_FILES": '["ok.py"]'}, ["ok.py"])):
        if environ.get("CI_TEST_FILES"):
            # A count that matches the list, so the refusal is the list's own and not the count's.
            try:
                listed = json.loads(environ["CI_TEST_FILES"])
            except ValueError:
                listed = [environ["CI_TEST_FILES"]]
            environ = {**environ, "CI_TEST_COUNT": str(len(listed) if isinstance(listed, list) else 1)}
        code, text, _ = run_files(m, one, environ=environ, positional=positional)
        problems += is_exactly(what + ": exit code", code, 1)
        problems += [] if text.startswith("ci run error: ") and "no file ran" in text and "OK   " not in text and "CI_TEST_COUNT" not in text else [
            what + ": output " + repr(text)]
    return problems


def case_run_fails_when_the_files_it_handled_are_not_the_files_it_was_given(m):
    """A file that the loop passed over (the stand-in removes the next file from the list while the first one runs) ends the run with
    exit 1 and a line that names both lists, though every file it ran passed."""
    names = ["a.py", "b.py", "c.py"]
    listed = list(names)
    real = m.run_one

    def removes_the_next_file(rel, env):
        if rel == "a.py":
            listed.remove("b.py")
        return real(rel, env)

    code, text, _ = run_files(m, {name: "print('PASS fine')\n" for name in names}, positional=[], environ={"CI_TEST_FILES": as_json(names), "CI_TEST_COUNT": str(len(names))},
                              given_files=lambda positional: (listed, ""), run_one=removes_the_next_file)
    problems = is_exactly("exit code", code, 1)
    return problems + ([] if "ci run error: the run handled ['a.py', 'c.py'] and was given ['a.py', 'b.py', 'c.py']" in text else [
        "the run did not name the lists: " + repr(text)])



def case_run_fails_when_the_count_beside_the_list_is_not_the_files_on_its_total_line(m):
    """The plan writes its count of each list beside it, and the call site passes it in CI_TEST_COUNT. A count one too high or one too
    low ends the run with exit 1 and a line that names both numbers, though every file passed; the right count passes (#46)."""
    names = ["a.py", "b.py"]
    scripts = {name: "print('PASS fine')\n" for name in names}
    problems = []
    for count, wanted in (("3", 1), ("1", 1), ("2", 0)):
        code, text, _ = run_files(m, scripts, environ={"CI_TEST_FILES": as_json(names), "CI_TEST_COUNT": count})
        problems += is_exactly(f"count {count}: exit code", code, wanted)
        line = f"ci run error: the TOTAL line counts 2 files and the plan's CI_TEST_COUNT is {count}"
        if wanted:
            problems += [] if line in text and "TOTAL files=2 " in text else [f"count {count}: the run did not name both numbers: {text[-200:]!r}"]
        else:
            problems += [] if "ci run error" not in text else [f"count {count}: {text[-200:]!r}"]
    return problems


def case_run_refuses_a_count_that_is_missing_or_not_a_whole_number_and_runs_no_file(m):
    """A list in CI_TEST_FILES with no CI_TEST_COUNT beside it, or with one that is not a whole number (a word, a sign, a point, white
    space, a digit outside ASCII) or has ten digits or more (5000 digits are past int()'s digit limit), ends with exit 1, a `ci run error`
    line that names the count and the files, and no file run. A count of nine digits is taken. A local run with the files on the command
    line needs no count (#46)."""
    scripts = {"a.py": "print('PASS fine')\n", "b.py": "print('PASS fine')\n"}
    files = as_json(["a.py", "b.py"])
    missing = "CI_TEST_COUNT is missing and CI_TEST_FILES names 2 files"
    shapes = [("missing", {"CI_TEST_FILES": files}, missing), ("empty", {"CI_TEST_FILES": files, "CI_TEST_COUNT": ""}, missing)]
    shapes += [(repr(bad), {"CI_TEST_FILES": files, "CI_TEST_COUNT": bad}, f"CI_TEST_COUNT is {bad!r}, not a whole number, and CI_TEST_FILES names 2 files")
               for bad in ("two", "-2", "+2", "2.0", " 2", "2 ", chr(0x0662))]
    shapes += [(f"{len(bad)} digits", {"CI_TEST_FILES": files, "CI_TEST_COUNT": bad}, f"CI_TEST_COUNT is {bad!r}, not a whole number, and CI_TEST_FILES names 2 files")
               for bad in ("1000000000", "2" * 5000)]
    problems = []
    for what, environ, needle in shapes:
        code, text, _ = run_files(m, scripts, environ=environ)
        problems += is_exactly(what + ": exit code", code, 1)
        problems += [] if text.startswith("ci run error: ") and needle in text and "no file ran" in text and "OK   " not in text else [
            what + ": output " + repr(text[:200])]
    code, text, _ = run_files(m, scripts, environ={"CI_TEST_FILES": files, "CI_TEST_COUNT": "999999999"})
    problems += is_exactly("9 digits: exit code", code, 1)
    problems += [] if "ci run error: the TOTAL line counts 2 files and the plan's CI_TEST_COUNT is 999999999" in text else [
        "9 digits: the count was not read: " + repr(text[-200:])]
    code, text, _ = run_files(m, scripts)
    return problems + is_exactly("files on the command line and no count: exit code", code, 0)


def case_the_plan_writes_a_count_beside_each_file_list_it_hands_a_job(m):
    """Each Linux and Windows matrix entry has the count of its files, and inline_count and sql_count count inline_files and sql, so
    `run` checks the list it got against the plan's own count (#46)."""
    code, out = run_plan(m, "schedule", "", "", ["README.md"])
    problems = is_exactly("exit code", code, 0)
    for os_name in ("linux", "windows"):
        entries = matrix_of(out, os_name)
        problems += [] if entries else [os_name + ": no matrix entry"]
        problems += [f"{entry['name']}: count {entry.get('count')!r} for {len(json.loads(entry['files']))} files" for entry in entries
                     if entry.get("count") != len(json.loads(entry["files"]))]
    problems += is_exactly("sql_count", out.get("sql_count"), str(len(json.loads(out["sql"]))))
    code, out = run_plan(m, "pull_request", "", "", ["components/number-check/check.py"], draft="true", base_ref="main", tests=NO_SERVER_TESTS)
    return problems + is_exactly("inline_count", out.get("inline_count"), str(len(json.loads(out["inline_files"]))))

# ---- ci-ok

def case_ci_ok_names_a_job_the_plan_asked_for_that_did_not_succeed(m):
    """A job asked for that failed, was skipped or was cancelled is a problem naming it. A job not asked for ends skipped and is
    none. A run with every asked job green has no problem."""
    def got(**changes):
        args = dict(plan_result="success", jobs={"linux": ("true", "success"), "windows": ("false", "skipped"), "sql": ("false", "skipped")},
                    inline_run="false", inline_ran="", selected="40", docs_only="false")
        args.update(changes)
        return m.check_problems(**args)
    problems = is_exactly("all green", got(), [])
    for result in ("failure", "skipped", "cancelled"):
        jobs = {"linux": ("true", "success"), "windows": ("true", result), "sql": ("false", "skipped")}
        problems += is_exactly("windows " + result, got(jobs=jobs), [f"the windows job was asked for and ended {result}"])
    jobs = {"linux": ("true", "failure"), "windows": ("false", "skipped"), "sql": ("true", "failure")}
    problems += is_exactly("two jobs", got(jobs=jobs), ["the linux job was asked for and ended failure", "the sql job was asked for and ended failure"])
    problems += is_exactly("plan failed", got(plan_result="failure", selected=""), ["the plan job ended failure"])
    return problems


def case_ci_ok_fails_when_the_plan_job_was_to_run_the_files_and_did_not(m):
    """The plan job runs a small run itself. When it was to and its run step never ran, the run is not green."""
    jobs = {"linux": ("false", "skipped"), "windows": ("false", "skipped"), "sql": ("false", "skipped")}
    problems = is_exactly("ran", m.check_problems("success", jobs, "true", "true", "9", "false"), [])
    problems += is_exactly("never ran", m.check_problems("success", jobs, "true", "", "9", "false"),
                           ["the plan job was to run the files itself and did not"])
    return problems


def case_ci_ok_fails_when_a_change_selected_no_file_or_the_count_is_missing(m):
    """Selected 0 passes only for documentation. No count at all (an output that drifted) fails. Files selected and no job asked
    to run them fail."""
    jobs = {"linux": ("false", "skipped"), "windows": ("false", "skipped"), "sql": ("false", "skipped")}
    problems = is_exactly("documentation only", m.check_problems("success", jobs, "false", "", "0", "true"), [])
    problems += is_exactly("code, nothing selected", m.check_problems("success", jobs, "false", "", "0", "false"),
                           ["a change that is not documentation selected no test file"])
    problems += is_exactly("no count", m.check_problems("success", jobs, "false", "", "", "false"), ["the plan wrote no count of selected files"])
    problems += is_exactly("selected, no job", m.check_problems("success", jobs, "false", "", "12", "false"),
                           ["12 test files were selected and no job was asked to run them"])
    return problems


def case_the_check_command_exits_one_and_names_the_job(m):
    """`check` prints the reason and exits 1 for a failed Linux job, with each result read from its own argument, and exits 0
    when every job the plan asked for succeeded."""
    out = io.StringIO()
    with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(pathlib.Path(folder) / "s.md")}), \
            contextlib.redirect_stdout(out):
        listing = pathlib.Path(folder) / "jobs.json"
        listing.write_text(api_pages([("linux-1 py3.10", "success")]), encoding="utf-8")
        jobs = ["--linux-jobs", '["linux-1 py3.10"]', "--windows-jobs", "[]", "--jobs-file", str(listing)]
        base = ["check", "--plan", "success", "--linux", "success", "--windows", "skipped", "--sql", "skipped", "--linux-run", "true",
                "--windows-run", "false", "--sql-run", "false", "--inline-run", "false", "--selected", "40", "--docs-only", "false"] + jobs
        green = m.main(base)
        red = m.main(["check", "--plan", "success", "--linux", "failure", "--windows", "skipped", "--sql", "skipped", "--linux-run", "true",
                      "--windows-run", "false", "--sql-run", "false", "--inline-run", "false", "--selected", "40", "--docs-only", "false"] + jobs)
    return is_exactly("exit code", green, 0) + is_exactly("exit code with a failed Linux job", red, 1) + (
        [] if "ci-ok FAIL: the linux job was asked for and ended failure" in out.getvalue() else ["the log does not name the job: " + out.getvalue()])



# ---- the Pythons (#554)

def matrix_of(out, os_name):
    return json.loads(out[os_name])["include"]


def case_four_pythons_run_on_the_schedule_and_a_manual_full_run_3_13_on_a_push_and_3_10_on_every_pull_request_event(m):
    """Linux gets 3.10, 3.11, 3.12 and 3.13 for each shard, as parallel jobs with the Python in the name and the pinned requirements
    file for 3.10 only, for the daily schedule and a manual run with scope full. A push (to main or to a train branch) gets 3.13
    alone. Every pull request event gets 3.10 alone, ready_for_review included, and so does a manual run with scope changed. Windows (named by the plan for every run that has Windows files) gets 3.13 for a push and a ready pull request and
    3.10 and 3.13 for the rest. The plan names every job (#554, #173)."""
    problems = []
    pr = dict(event="pull_request", scope="", windows="", base_ref="main")
    # (what, the run, the Linux Pythons, the Windows Pythons, whether the plan has Windows files for it)
    runs = [
        ("draft push", dict(pr, draft="true", action="synchronize"), ONE, WINDOWS_PY, False),
        ("draft opened", dict(pr, draft="true", action="opened"), ONE, WINDOWS_PY, False),
        ("ready push", dict(pr, draft="false", action="synchronize"), ONE, WINDOWS_PUSH_PY, True),
        ("marked ready", dict(pr, draft="false", action="ready_for_review"), ONE, WINDOWS_PUSH_PY, True),
        ("push to main", dict(event="push", scope="", windows="", ref_name="main", before="abc"), NEWEST, WINDOWS_PUSH_PY, True),
        ("push to a train branch", dict(event="push", scope="", windows="", ref_name="train/t-1", before="abc"), NEWEST, WINDOWS_PUSH_PY, True),
        ("schedule", dict(event="schedule", scope="", windows=""), FOUR, WINDOWS_PY, True),
        ("manual full", dict(event="workflow_dispatch", scope="full", windows="no"), FOUR, WINDOWS_PY, False),
        ("manual changed, windows no", dict(event="workflow_dispatch", scope="changed", windows="no"), ONE, WINDOWS_PY, False),
        ("manual changed, windows yes", dict(event="workflow_dispatch", scope="changed", windows="yes"), ONE, WINDOWS_PY, True),
    ]
    for what, settings, linux_py, windows_py, has_windows in runs:
        code, out = run_plan(m, changed=["engines/step-runner/steps.json"], **settings)
        problems += is_exactly(what + ": exit code", code, 0)
        linux = matrix_of(out, "linux")
        shards = len({j["name"].split(" ")[0] for j in linux})
        problems += is_exactly(what + ": Linux job names", [j["name"] for j in linux],
                               [f"linux-{i} py{p}" for i in range(1, shards + 1) for p in linux_py])
        problems += is_exactly(what + ": requirements", sorted({(j["python"], j["requirements"]) for j in linux}),
                               sorted((p, REQUIREMENTS_OF[p]) for p in linux_py))
        problems += is_exactly(what + ": the Linux jobs the plan names", json.loads(out["linux_jobs"]), [j["name"] for j in linux])
        problems += is_exactly(what + ": inline", out["inline_run"], "false")
        windows = matrix_of(out, "windows")
        wshards = len({j["name"].split(" ")[0] for j in windows})
        problems += is_exactly(what + ": Windows job names", [j["name"] for j in windows],
                               [f"windows-{i} py{p}" for i in range(1, wshards + 1) for p in windows_py] if has_windows else [])
        problems += is_exactly(what + ": the Windows jobs the plan names", json.loads(out["windows_jobs"]), [j["name"] for j in windows])
    # A small run (one shard, no Windows or server file) runs in the plan job on one Python, and never on four.
    small = run_plan(m, "workflow_dispatch", "changed", "no", ["engines/step-runner/steps.json"], tests=NO_SERVER_TESTS)[1]
    problems += is_exactly("a small manual changed run: inline and Linux jobs", [small["inline_run"], small["linux_run"]], ["true", "false"])
    full = run_plan(m, "workflow_dispatch", "full", "no", ["engines/step-runner/steps.json"], tests=NO_SERVER_TESTS)[1]
    return problems + is_exactly("a small manual full run: inline and Linux jobs", [full["inline_run"], full["linux_run"]], ["false", "true"])


def case_a_draft_pull_request_gives_python_3_10_alone_on_linux_and_no_windows_job(m):
    """A draft has the oldest Python only and no Windows job. The same change on a ready pull request keeps the oldest Python, for a
    push and for the ready_for_review event alike."""
    code, out = run_plan(m, "pull_request", "", "", ["engines/step-runner/steps.json"], draft="true", base_ref="main", action="synchronize")
    linux = matrix_of(out, "linux")
    problems = is_exactly("exit code", code, 0) + is_exactly("Pythons", sorted({j["python"] for j in linux}), ["3.10"])
    problems += is_exactly("names", [j["name"].split(" ")[1] for j in linux], ["py3.10"] * len(linux))
    problems += is_exactly("the jobs the plan names", json.loads(out["linux_jobs"]), [j["name"] for j in linux])
    problems += is_exactly("Windows jobs", [out["windows_run"], out["windows_jobs"]], ["false", "[]"])
    for action, wanted in (("synchronize", ONE), ("ready_for_review", ONE)):
        ready = run_plan(m, "pull_request", "", "", ["engines/step-runner/steps.json"], draft="false", base_ref="main", action=action)[1]
        problems += is_exactly("the same change, ready, " + action, sorted({j["python"] for j in matrix_of(ready, "linux")}), wanted)
    return problems


def case_a_ready_pull_request_runs_windows_on_3_13_and_ci_ok_asks_for_it_and_a_draft_runs_none(m):
    """#173: the same change on a draft and on a pull request that is ready or has just been marked ready. The draft plan names no
    Windows job and ci-ok passes without one. The ready plan names the Windows jobs on Python 3.13 alone, and ci-ok fails when one of
    them did not succeed or never appeared in the run."""
    change = ["engines/step-runner/steps.json"]
    draft = run_plan(m, "pull_request", "", "", change, draft="true", base_ref="main", action="synchronize")[1]
    problems = is_exactly("draft: Windows jobs", [draft["windows_run"], draft["windows_jobs"]], ["false", "[]"])
    green = {"linux": (draft["linux_run"], "success"), "windows": (draft["windows_run"], "skipped"), "sql": (draft["sql_run"], "success")}
    linux = json.loads(draft["linux_jobs"])
    problems += is_exactly("draft: ci-ok", m.check_problems("success", green, draft["inline_run"], "", draft["selected"], draft["docs_only"],
                                                            {"linux": linux, "windows": []}, {name: "success" for name in linux}), [])
    for action in ("synchronize", "ready_for_review"):
        ready = run_plan(m, "pull_request", "", "", change, draft="false", base_ref="main", action=action)[1]
        names = json.loads(ready["windows_jobs"])
        problems += is_exactly(f"ready, {action}: windows_run", ready["windows_run"], "true")
        problems += is_exactly(f"ready, {action}: Python of the Windows jobs", sorted({j["python"] for j in matrix_of(ready, "windows")}), ["3.13"])
        problems += [] if names and all(name.endswith(" py3.13") for name in names) else [f"ready, {action}: the Windows jobs are {names}"]
        linux = json.loads(ready["linux_jobs"])
        jobs = {"linux": (ready["linux_run"], "success"), "windows": (ready["windows_run"], "success"), "sql": (ready["sql_run"], "success")}
        expected = {"linux": linux, "windows": names}
        run = {name: "success" for name in linux + names}
        problems += is_exactly(f"ready, {action}: ci-ok with Windows green", m.check_problems(
            "success", jobs, ready["inline_run"], "", ready["selected"], ready["docs_only"], expected, run), [])
        red = dict(run, **{names[0]: "failure"})
        problems += is_exactly(f"ready, {action}: ci-ok with a Windows job red", m.check_problems(
            "success", jobs, ready["inline_run"], "", ready["selected"], ready["docs_only"], expected, red),
            [f"the windows job {names[0]} was asked for and ended failure"])
        absent = {name: result for name, result in run.items() if name != names[0]}
        problems += is_exactly(f"ready, {action}: ci-ok with a Windows job that never started", m.check_problems(
            "success", jobs, ready["inline_run"], "", ready["selected"], ready["docs_only"], expected, absent),
            [f"the windows job {names[0]} was asked for and the run has no job of that name"])
        skipped = dict(jobs, windows=(ready["windows_run"], "skipped"))
        problems += is_exactly(f"ready, {action}: ci-ok with the Windows job skipped", m.check_problems(
            "success", skipped, ready["inline_run"], "", ready["selected"], ready["docs_only"], expected, run),
            ["the windows job was asked for and ended skipped"])
    return problems


# ---- the pull request gate: what a pull request skips and the merge run, a manual run and the schedule run

WITH_PLANTS = TESTS + WINDMILL_PLANTS
# The runs that skip nothing, as run_plan takes them (a change that selects every file, so any path would do).
FULL_RUNS = [
    ("push to main", dict(event="push", scope="", windows="", ref_name="main", before="abc")),
    ("push to a train branch", dict(event="push", scope="", windows="", ref_name="train/t-1", before="abc")),
    ("manual changed", dict(event="workflow_dispatch", scope="changed", windows="auto")),
    ("manual full", dict(event="workflow_dispatch", scope="full", windows="auto")),
    ("schedule", dict(event="schedule", scope="", windows="")),
]
PULL_REQUESTS = [
    ("draft pull request", dict(event="pull_request", scope="", windows="", draft="true", base_ref="main", action="synchronize")),
    ("ready pull request", dict(event="pull_request", scope="", windows="", draft="false", base_ref="main", action="synchronize")),
    ("pull request marked ready", dict(event="pull_request", scope="", windows="", draft="false", base_ref="main", action="ready_for_review")),
]


def plan_files(out):
    """Every test file that a plan's outputs send to a job: the Linux and Windows shards, the plan job and the sql job."""
    names = set(json.loads(out["inline_files"])) | set(json.loads(out["sql"]))
    for os_name in ("linux", "windows"):
        for job in matrix_of(out, os_name):
            names |= set(json.loads(job["files"]))
    return names


def case_every_file_a_pull_request_skips_is_still_selected_on_a_push_a_manual_run_and_the_schedule(m):
    """The plant files and the restart test run on the merge run (a push to main, a push to a train branch), on a manual run and on
    the schedule, for a change that is nowhere near engines/windmill or the events reader, and the summary says nothing is skipped."""
    problems = []
    for what, settings in FULL_RUNS:
        code, out = run_plan(m, changed=["components/number-check/check.py"], tests=WITH_PLANTS, **settings)
        problems += is_exactly(what + ": exit code", code, 0)
        problems += [] if set(WINDMILL_PLANTS) <= plan_files(out) else [what + ": the plant files are not all in a job"]
        problems += is_exactly(what + ": selected", out["selected"], str(len(WITH_PLANTS)))
        problems += is_exactly(what + ": sql_restart", out["sql_restart"], "true")
        problems += [] if "skipped on this run: nothing" in SUMMARY_SEEN[0] else [what + ": the summary does not say nothing is skipped"]
    # Scope full on a pull request cannot happen, and a change that git could not read runs everything: the same for a pull request.
    code, out = run_plan(m, "pull_request", "", "", None, draft="false", base_ref="main", tests=WITH_PLANTS)
    problems += [] if set(WINDMILL_PLANTS) <= plan_files(out) else ["the paths could not be read: the plant files are not all in a job"]
    return problems + is_exactly("the paths could not be read: sql_restart", out["sql_restart"], "true")


def case_a_pull_request_that_changes_a_file_under_engines_windmill_selects_the_plant_files_and_any_other_change_does_not(m):
    """A change to a file under engines/windmill (code, a test, its README) selects the three plant files, on a draft and on a ready
    pull request alike. A docs-only change, a change in another engine, a folder named like it (engines/windmill-x) and a change to
    the workflow select none of them, and every other file is still selected."""
    problems = []
    others = sorted(TESTS)
    for what, settings in PULL_REQUESTS:
        for paths in (["engines/windmill/flow.py"], ["engines/windmill/README.md"], ["engines/windmill/tests/flow_support.py"],
                      ["components/number-check/check.py", "engines/windmill/flow.py"]):
            code, out = run_plan(m, changed=paths, tests=WITH_PLANTS, **settings)
            problems += is_exactly(f"{what}, {paths}: exit code", code, 0)
            problems += is_exactly(f"{what}, {paths}: files", sorted(plan_files(out)), sorted(WITH_PLANTS))
        for paths in (["engines/windmill-x/flow.py"], [".github/workflows/ci.yml"],
                      ["tools/ci_select.py"], ["components/overnight-events-reader/install.sql"], ["Windmill/flow.py"]):
            code, out = run_plan(m, changed=paths, tests=WITH_PLANTS, **settings)
            problems += is_exactly(f"{what}, {paths}: files", sorted(plan_files(out)), others)
            problems += [] if "plant files (3): no engines/windmill change" in SUMMARY_SEEN[0] else [f"{what}, {paths}: the summary does not name the plants"]
        # Docs only selects no file at all, so none of the plants.
        problems += is_exactly(what + ", docs only: files", sorted(plan_files(run_plan(m, changed=["README.md"], tests=WITH_PLANTS, **settings)[1])), [])
    return problems


def case_the_restart_output_is_true_for_a_change_to_the_events_reader_or_the_workflow_and_for_every_run_but_a_pull_request(m):
    """sql_restart is true for a pull request that changes a file under components/overnight-events-reader or the workflow, false for
    any other pull request change (the summary says so), and true for a push, a manual run and the schedule whatever changed."""
    problems = []
    for what, settings in PULL_REQUESTS:
        for paths, wanted in ((["components/overnight-events-reader/install.sql"], "true"), (["components/overnight-events-reader/test-restart.sql"], "true"),
                              ([".github/workflows/ci.yml"], "true"), (["components/number-check/check.py", ".github/workflows/ci.yml"], "true"),
                              (["components/run-ledger/install.sql"], "false"), (["components/overnight-events-reader-x/a.py"], "false"),
                              (["engines/windmill/flow.py"], "false"), ([".github/workflows/repeat-timed.yml"], "false"), (["README.md"], "false")):
            out = run_plan(m, changed=paths, tests=WITH_PLANTS, **settings)[1]
            problems += is_exactly(f"{what}, {paths}: sql_restart", out["sql_restart"], wanted)
            if wanted == "false" and out["sql_run"] == "true":
                problems += [] if "skipped on this run: " + RESTART in SUMMARY_SEEN[0] else [f"{what}, {paths}: the summary does not name {RESTART}"]
            if wanted == "true":
                problems += [] if "skipped on this run: " + RESTART not in SUMMARY_SEEN[0] else [f"{what}, {paths}: the summary names {RESTART} as skipped"]
    for what, settings in FULL_RUNS:
        out = run_plan(m, changed=["components/number-check/check.py"], tests=WITH_PLANTS, **settings)[1]
        problems += is_exactly(what + ": sql_restart", out["sql_restart"], "true")
    return problems


def case_pythons_for_gives_3_10_to_every_pull_request_event_3_13_to_a_push_and_four_to_the_schedule_and_a_manual_full_run(m):
    """One answer for each event, written out: the action of a pull request never changes it, ready_for_review included."""
    problems = []
    for action in ("opened", "synchronize", "reopened", "ready_for_review", ""):
        problems += is_exactly("pull request " + action, list(m.pythons_for("pull_request", action)), ONE)
    problems += is_exactly("push", list(m.pythons_for("push")), NEWEST)
    problems += is_exactly("schedule", list(m.pythons_for("schedule")), FOUR)
    problems += is_exactly("manual full", list(m.pythons_for("workflow_dispatch", scope="full")), FOUR)
    problems += is_exactly("manual changed", list(m.pythons_for("workflow_dispatch", scope="changed")), ONE)
    problems += is_exactly("manual, no scope", list(m.pythons_for("workflow_dispatch")), ONE)
    return problems + is_exactly("Windows on a push", list(m.windows_pythons_for("push")), WINDOWS_PUSH_PY) + is_exactly(
        "Windows on a pull request", list(m.windows_pythons_for("pull_request")), WINDOWS_PUSH_PY) + is_exactly(
        "Windows on the schedule", list(m.windows_pythons_for("schedule")), WINDOWS_PY) + is_exactly(
        "Windows on a manual run", list(m.windows_pythons_for("workflow_dispatch")), WINDOWS_PY)


PLANT_READS = ["engines/morning-check/config.json", "engines/morning-check/mc_common.py", "engines/morning-check/tests/clock_behind.py",
               "engines/morning-check/approval_decide.py", "engines/step-runner/steps.json", "engines/step-runner/agents/claude_cli.py",
               "components/approval-gate/approval_gate.py", "components/approval-gate/sign_approval.py", "components/fix-test/fix_test.py",
               "components/clean-result-control/clean_result_control.py", "workflows/morning-check.json", "workflows/oncall.json",
               "components/workflow-spec/check_workflow.py", "components/workflow-spec/README.md"]


def case_a_pull_request_that_changes_a_path_the_plant_files_read_or_import_selects_them_and_a_near_miss_does_not(m):
    """The plant files read engines/morning-check/config.json and engines/step-runner/steps.json, and
    import the morning-check code and the component folders it imports. A change to any of them can stop a plant from being caught,
    so it selects the three plant files on every pull request event. A folder or file named like one of them does not."""
    problems = []
    others = sorted(TESTS)
    for what, settings in PULL_REQUESTS:
        for path in PLANT_READS:
            code, out = run_plan(m, changed=[path], tests=WITH_PLANTS, **settings)
            problems += is_exactly(f"{what}, {path}: files", sorted(plan_files(out)), sorted(WITH_PLANTS))
        for path in ("engines/morning-check-x/a.py", "engines/step-runner-x/steps.json", "engines/n8n/workflows/other.json",
                     "engines/n8n/workflows/morning-check.generated.json", "components/approval-gate-x/a.py", "components/number-check/check.py", "workflows-x/morning-check.json",
                     "components/workflow-spec-x/check_workflow.py"):
            code, out = run_plan(m, changed=[path], tests=WITH_PLANTS, **settings)
            problems += is_exactly(f"{what}, {path}: files", sorted(plan_files(out)), others)
    return problems


def case_every_file_of_the_checkout_that_flow_support_imports_is_a_path_that_selects_the_plant_files(m):
    """Runs the shared module of the Windmill flow tests in a child process and lists the files of the checkout that it loaded.
    Each one must be a path that selects the plant files, so a new import there that PLANT_INPUTS misses fails here."""
    code = ("import json, sys\nsys.path.insert(0, sys.argv[1])\nimport flow_support\n"
            "print(json.dumps([getattr(mod, '__file__', None) or '' for mod in list(sys.modules.values())]))")
    done = subprocess.run([sys.executable, "-c", code, str(m.ROOT / "engines" / "windmill" / "tests")], capture_output=True, text=True,
                          timeout=180, cwd=tempfile.gettempdir())
    if done.returncode != 0:
        return [f"flow_support did not import: {done.stderr[-300:]}"]
    root = m.ROOT.resolve()
    loaded = []
    for name in json.loads(done.stdout.splitlines()[-1]):
        path = pathlib.Path(name).resolve() if name else None
        if path and root in path.parents and "site-packages" not in path.parts:
            loaded.append(path.relative_to(root).as_posix())
    problems = [] if len(loaded) > 3 else [f"too few files of the checkout loaded: {loaded}"]
    return problems + [f"{rel} is imported by flow_support.py and no change to it selects the plant files" for rel in loaded
                       if not m.reads_plant_input(rel)]


def case_a_pull_request_that_changes_a_langgraph_requirements_file_runs_3_10_and_3_13_and_any_other_change_runs_3_10(m):
    """pythons_for, the plan outputs and the summary: a pull request that changes either requirements file gets both Pythons, each
    with its own requirements file, in the jobs ci-ok requires. Any other pull request keeps 3.10 and the summary says 3.13 is skipped.
    A push, the schedule and a manual run do not follow the changed paths."""
    both = ["3.10", "3.13"]
    problems = []
    for path in ("engines/langgraph/requirements.txt", "engines/langgraph/requirements-py310.txt"):
        for changed in ([path], [path, "README.md"]):
            problems += is_exactly(f"pythons_for, {changed}", list(m.pythons_for("pull_request", "synchronize", "", changed)), both)
        for what, settings in PULL_REQUESTS:
            out = run_plan(m, changed=[path], tests=TESTS, **settings)[1]
            linux = matrix_of(out, "linux")
            problems += is_exactly(f"{what}, {path}: Pythons", sorted({j["python"] for j in linux}), both)
            problems += is_exactly(f"{what}, {path}: requirements", sorted({(j["python"], j["requirements"]) for j in linux}),
                                   sorted((p, REQUIREMENTS_OF[p]) for p in both))
            problems += is_exactly(f"{what}, {path}: linux jobs named", sorted(json.loads(out["linux_jobs"])), sorted(j["name"] for j in linux))
            problems += is_exactly(f"{what}, {path}: plan job runs none", out["inline_run"], "false")
            problems += [] if "Python 3.13" not in SUMMARY_SEEN[0] else [f"{what}, {path}: the summary lists 3.13 as skipped"]
    for changed in (["engines/langgraph/README.md"], ["engines/langgraph/requirements-py311.txt"], ["engines/langgraph/x/requirements.txt"], None):
        problems += is_exactly(f"pythons_for, {changed}", list(m.pythons_for("pull_request", "synchronize", "", changed)), ONE)
    for what, settings in PULL_REQUESTS:
        out = run_plan(m, changed=["engines/langgraph/README.md"], tests=TESTS, **settings)[1]
        problems += is_exactly(f"{what}, no requirements change: Pythons", sorted({j["python"] for j in matrix_of(out, "linux")}), ONE)
        problems += [] if "skipped on this run: Python 3.13: no engines/langgraph requirements change" in SUMMARY_SEEN[0] else [
            f"{what}: the summary does not give the reason 3.13 is skipped"]
    req = ["engines/langgraph/requirements.txt"]
    problems += is_exactly("push", list(m.pythons_for("push", "", "", req)), NEWEST)
    problems += is_exactly("schedule", list(m.pythons_for("schedule", "", "", req)), FOUR)
    problems += is_exactly("manual full", list(m.pythons_for("workflow_dispatch", "", "full", req)), FOUR)
    return problems + is_exactly("manual changed", list(m.pythons_for("workflow_dispatch", "", "changed", req)), ONE)


def case_a_run_of_one_python_has_up_to_8_linux_shards_and_a_run_of_several_up_to_5(m):
    """40 files of 300 seconds each ask for more shards than any cap: one Python gets 8, two and four get 5. The cap counts the
    Pythons and not the event, so a plan of a push (3.13 alone) and of the schedule (four) follow it too."""
    heavy = {"default_seconds": 300, "seconds": {}}
    files = [f"engines/x/tests/test_{i}.py" for i in range(40)]
    problems = is_exactly("cap of one", [m.shard_cap(p) for p in (ONE, NEWEST)], [8, 8])
    problems += is_exactly("cap of several", [m.shard_cap(p) for p in (["3.10", "3.13"], FOUR)], [5, 5])
    for label, pythons, wanted in (("one", ONE, 8), ("the newest", NEWEST, 8), ("two", ["3.10", "3.13"], 5), ("four", FOUR, 5)):
        plan = m.build_plan(["components/number-check/check.py"], files, "changed", "no", heavy, pythons)
        problems += is_exactly(f"Linux shards for {label} Python(s)", len(plan["linux"]), wanted)
    for what, settings in (("push", FULL_RUNS[0][1]), ("schedule", FULL_RUNS[4][1]), ("pull request", PULL_REQUESTS[0][1])):
        with mock.patch.dict(WEIGHTS, {"default_seconds": 300}):
            code, out = run_plan(m, changed=["components/number-check/check.py"], tests=files, **settings)
        linux = matrix_of(out, "linux")
        shards = len({j["name"].split(" ")[0] for j in linux})
        problems += is_exactly(f"{what}: shards", shards, 5 if what == "schedule" else 8)
        problems += is_exactly(f"{what}: jobs", len(linux), shards * len(m.pythons_for(settings["event"], settings.get("action", ""), settings["scope"])))
    return problems


def case_the_selector_cases_run_in_the_plan_job_and_in_no_shard_while_find_test_files_still_lists_them(m):
    """tools/test_ci_select.py is in no job a plan names, on any event, on the real tree: the plan job already runs it. The plan
    leaves it out and find_test_files does not, because tools/mutate_changed.py uses that list to find the cases that cover
    tools/ci_select.py."""
    problems = [] if SELECTOR in m.find_test_files() else [f"find_test_files no longer lists {SELECTOR}"]
    for what, settings in FULL_RUNS + PULL_REQUESTS:
        code, out = run_plan(m, changed=["engines/windmill/flow.py", "tools/ci_select.py"], tests=None, **settings)
        problems += is_exactly(what + ": exit code", code, 0)
        problems += [] if SELECTOR not in plan_files(out) else [what + ": the selector's own cases are in a shard"]
        problems += is_exactly(what + ": selected", out["selected"], str(len(tree_test_files()) - 1))
    return problems


def case_a_pull_request_on_the_real_tree_leaves_out_the_plants_and_the_merge_run_keeps_them(m):
    """On the real tree, a pull request for a change outside engines/windmill sends none of the three plant files to a job, and a
    push to main, a manual run and the schedule send all three, so a change that renames or moves a plant file shows here."""
    problems = []
    for what, settings in PULL_REQUESTS:
        out = run_plan(m, changed=["tools/ci_select.py"], tests=None, **settings)[1]
        problems += is_exactly(what + ": plants in a job", sorted(plan_files(out) & set(WINDMILL_PLANTS)), [])
    for what, settings in FULL_RUNS:
        out = run_plan(m, changed=["tools/ci_select.py"], tests=None, **settings)[1]
        problems += is_exactly(what + ": plants in a job", sorted(plan_files(out) & set(WINDMILL_PLANTS)), sorted(WINDMILL_PLANTS))
    return problems


def case_a_run_that_is_not_a_pull_request_never_skips_and_gate_skips_says_why_for_one_that_does(m):
    """gate_skips answers for a pull request only, and a change that could not be read or a full scope skips nothing."""
    none = {"plants": None, "restart": None, "newest_python": None}
    problems = is_exactly("a push", m.gate_skips(["README.md"], "changed", False), none)
    problems += is_exactly("full scope", m.gate_skips(["README.md"], "full", True), none)
    problems += is_exactly("unreadable paths", m.gate_skips(None, "changed", True), none)
    got = m.gate_skips(["README.md"], "changed", True)
    problems += [] if got["plants"] and got["restart"] and got["newest_python"] else [f"a pull request that changes none of the paths skips all three: {got}"]
    all_three = m.gate_skips(["engines/windmill/a.py", "components/overnight-events-reader/a.sql", "engines/langgraph/requirements.txt"], "changed", True)
    return problems + is_exactly("a pull request that changes a path of each", all_three, none)


def case_a_run_of_the_plan_names_what_the_run_skips_in_the_job_summary(m):
    """The plan summary has one `skipped on this run:` line for each part a pull request leaves out, and `nothing` for a run that
    leaves none out. It also says which test file is in no shard."""
    run_plan(m, "pull_request", "", "", ["tools/ci_select.py"], draft="false", base_ref="main", tests=WITH_PLANTS)
    text = SUMMARY_SEEN[0]
    problems = [] if "skipped on this run: plant files (3): no engines/windmill change" in text else ["no line for the plants: " + text]
    problems += [] if f"skipped on this run: {RESTART}: " in text else ["no line for the restart test: " + text]
    problems += [] if "skipped on this run: Python 3.13: no engines/langgraph requirements change" in text else ["no line for Python 3.13: " + text]
    run_plan(m, "pull_request", "", "", ["engines/windmill/a.py", ".github/workflows/ci.yml", "engines/langgraph/requirements.txt"], draft="false", base_ref="main", tests=WITH_PLANTS)
    problems += [] if "skipped on this run: nothing" in SUMMARY_SEEN[0] else ["a pull request that skips nothing does not say so: " + SUMMARY_SEEN[0]]
    return problems + ([] if SELECTOR in SUMMARY_SEEN[0] else ["the summary does not name the file that is in no shard"])


def case_a_run_fails_before_any_file_when_the_python_is_not_the_expected_one(m):
    """EXPECTED_PYTHON is the Python in the job's name: a run on another version (also another minor of the same major) runs no file
    and exits 1 with a line naming both, and a run with none given (a local run) is not checked (#554)."""
    major, minor = sys.version_info[0], sys.version_info[1]
    problems = []
    for label, expected, wanted in (("the running one", f"{major}.{minor}", 0), ("the next minor", f"{major}.{minor + 1}", 1),
                                    ("another major", "2.7", 1), ("none given", "", 0)):
        code, text, _ = run_files(m, {"ok.py": "print('PASS fine')\n"}, environ={"EXPECTED_PYTHON": expected})
        problems += is_exactly(label + ": exit code and whether the file ran", (code, "OK   ok.py" in text), (wanted, wanted == 0))
        if wanted:
            problems += [] if f"ci run error: this job is named for Python {expected} and runs Python " in text else [label + ": no reason printed: " + text]
    return problems


def api_pages(*pages):
    """What gh api --paginate writes for the jobs of a run: one JSON object with a jobs list for each page, one after the other.
    A job is (name, conclusion), or (name, conclusion, run_attempt) for a run listed with filter=all (#667)."""
    return "".join(json.dumps({"total_count": len(jobs), "jobs": [dict({"id": i, "name": job[0], "conclusion": job[1], "steps": []},
                                                                       **({"run_attempt": job[2]} if len(job) > 2 else {}))
                                                                  for i, job in enumerate(jobs)]}) for jobs in pages)


def case_ci_ok_names_a_python_job_that_is_missing_or_did_not_succeed(m):
    """The jobs of a matrix have one result for all their Pythons, so ci-ok looks each job name the plan asked for up in the jobs
    of the run: a Python that never ran, one that failed or was cancelled, a list of jobs that could not be read, and a plan that
    asked for a job and named none are each a problem naming the job."""
    names = [f"linux-1 py{p}" for p in FOUR]
    jobs = {"linux": ("true", "success"), "windows": ("false", "skipped"), "sql": ("false", "skipped")}

    def got(expected, finished):
        return m.check_problems("success", jobs, "false", "", "40", "false", expected, finished)

    every = {name: "success" for name in names}
    problems = is_exactly("every Python succeeded", got({"linux": names, "windows": []}, every), [])
    problems += is_exactly("3.12 never ran", got({"linux": names, "windows": []}, {k: v for k, v in every.items() if not k.endswith("py3.12")}),
                           ["the linux job linux-1 py3.12 was asked for and the run has no job of that name"])
    for conclusion in ("failure", "cancelled", "skipped"):
        problems += is_exactly("3.11 " + conclusion, got({"linux": names, "windows": []}, dict(every, **{"linux-1 py3.11": conclusion})),
                               [f"the linux job linux-1 py3.11 was asked for and ended {conclusion}"])
    problems += is_exactly("3.13 has no conclusion", got({"linux": names, "windows": []}, dict(every, **{"linux-1 py3.13": None})),
                           ["the linux job linux-1 py3.13 was asked for and ended with no result"])
    problems += is_exactly("jobs not readable", got({"linux": names, "windows": []}, None),
                           ["the jobs of the run could not be read, so the linux jobs were not checked"])
    problems += is_exactly("no job named", got({"linux": [], "windows": []}, every), ["the linux job was asked for and the plan named no job for it"])
    problems += is_exactly("list not readable", got({"linux": None, "windows": []}, every), ["the plan wrote no readable list of linux jobs"])
    windows = {"linux": ("true", "success"), "windows": ("true", "success"), "sql": ("false", "skipped")}
    problems += is_exactly("a Windows job missing", m.check_problems("success", windows, "false", "", "40", "false",
                           {"linux": names, "windows": ["windows-1 py3.10", "windows-1 py3.13"]}, dict(every, **{"windows-1 py3.10": "success"})),
                           ["the windows job windows-1 py3.13 was asked for and the run has no job of that name"])
    problems += is_exactly("no names given", m.check_problems("success", jobs, "false", "", "40", "false"), [])
    # Each asked name is reported when the run has no job at all (a page with an empty jobs list), for every job kind with names.
    problems += is_exactly("a run with no jobs", got({"linux": names, "windows": []}, {}),
                           [f"the linux job {n} was asked for and the run has no job of that name" for n in names])
    # Windows is asked for and the plan named no job for it: a problem naming Windows, as for Linux.
    problems += is_exactly("Windows asked and none named", m.check_problems("success", windows, "false", "", "40", "false",
                           {"linux": names, "windows": []}, every), ["the windows job was asked for and the plan named no job for it"])
    # The command reads the plan's lists and the file of the run's jobs, as the API pages (one JSON object a page, none between).
    with tempfile.TemporaryDirectory() as folder:
        listing = pathlib.Path(folder) / "jobs.json"

        def write(*pages):
            listing.write_text(api_pages(*pages), encoding="utf-8")

        partial = [(n, "success") for n in names if not n.endswith("py3.12")]
        write(partial[:2], partial[2:] + [("ci-ok", None)])
        base = ["check", "--plan", "success", "--linux", "success", "--windows", "skipped", "--sql", "skipped", "--linux-run", "true",
                "--windows-run", "false", "--sql-run", "false", "--inline-run", "false", "--selected", "40", "--docs-only", "false",
                "--linux-jobs", json.dumps(names), "--windows-jobs", "[]"]
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(pathlib.Path(folder) / "s.md")}), contextlib.redirect_stdout(out):
            missing = m.main(base + ["--jobs-file", str(listing)])
            none_file = m.main(base + ["--jobs-file", str(pathlib.Path(folder) / "absent.json")])
            write([(n, "failure" if n.endswith("py3.11") else "success") for n in names])
            failed = m.main(base + ["--jobs-file", str(listing)])
            every_job = [(n, "success") for n in names]
            write(every_job[:3], every_job[3:])
            full = m.main(base + ["--jobs-file", str(listing)])
        problems += is_exactly("exit code, a Python missing", missing, 1) + is_exactly("exit code, no jobs file", none_file, 1)
        problems += is_exactly("exit code, a Python failed", failed, 1)
        problems += is_exactly("exit code, every Python over two pages", full, 0)
        problems += [] if "ci-ok FAIL: the linux job linux-1 py3.12 was asked for and the run has no job of that name" in out.getvalue() else [
            "the log does not name the missing Python job: " + out.getvalue()]
        # A job name twice would let the last line decide: the file is refused whichever order the two conclusions come in.
        rest = [(n, "success") for n in names[1:]]
        for first, second in (("failure", "success"), ("success", "failure")):
            write([(names[0], first), (names[0], second)] + rest)
            problems += is_exactly(f"a name twice, {first} then {second}", m.read_finished_jobs(listing), None)
            with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(pathlib.Path(folder) / "s.md")}), contextlib.redirect_stdout(io.StringIO()):
                problems += is_exactly(f"exit code, a name twice, {first} then {second}", m.main(base + ["--jobs-file", str(listing)]), 1)
        # A run read with filter=all lists the jobs of every attempt, and a name's entry is the one of its highest run_attempt, whichever
        # order the entries come in (#667). A rerun of ci-ok alone: the other jobs are listed once, in attempt 1, and count as passed.
        rest1 = [(n, "success", 1) for n in names[1:]]
        scenarios = [
            ("only ci-ok in attempt 2", [(names[0], "success", 1)] + rest1 + [("ci-ok", "failure", 1), ("ci-ok", None, 2)], 0, []),
            ("failed in 1, passed in 2", [(names[0], "failure", 1), (names[0], "success", 2)] + rest1 + [("ci-ok", None, 2)], 0, []),
            ("failed in 1, passed in 2, attempt 2 listed first", [(names[0], "success", 2), (names[0], "failure", 1)] + rest1, 0, []),
            ("passed in 1, failed in 2", [(names[0], "success", 1), (names[0], "failure", 2)] + rest1 + [("ci-ok", None, 2)], 1,
             [f"ci-ok FAIL: the linux job {names[0]} was asked for and ended failure"]),
            ("passed in 1, failed in 2, attempt 2 listed first", [(names[0], "failure", 2), (names[0], "success", 1)] + rest1, 1,
             [f"ci-ok FAIL: the linux job {names[0]} was asked for and ended failure"]),
            ("passed in 1, no result yet in 2", [(names[0], "success", 1), (names[0], None, 2)] + rest1, 1,
             [f"ci-ok FAIL: the linux job {names[0]} was asked for and ended with no result"]),
        ]
        for label, rows, want_code, want_lines in scenarios:
            write(rows[:3], rows[3:])
            attempts_out = io.StringIO()
            with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(pathlib.Path(folder) / "s.md")}), contextlib.redirect_stdout(attempts_out):
                code = m.main(base + ["--jobs-file", str(listing)])
            problems += is_exactly("exit code, " + label, code, want_code)
            problems += is_exactly("log lines, " + label, [line for line in attempts_out.getvalue().splitlines() if line.startswith("ci-ok FAIL")], want_lines)
        write([(names[0], "failure", 1), (names[0], "success", 2), ("ci-ok", None, 2)])
        problems += is_exactly("the latest attempt decides", m.read_finished_jobs(listing), {names[0]: "success", "ci-ok": None})
        # A name twice in one attempt is refused whichever attempt it is and wherever the two entries stand among the others (#667).
        for label, rows in (("attempt 2", [(names[0], "success", 2), (names[0], "failure", 2)]),
                            ("attempt 1, then a later attempt between", [(names[0], "success", 1), (names[0], "success", 2), (names[0], "failure", 1)]),
                            ("attempt 1, a later attempt first", [(names[0], "success", 2), (names[0], "success", 1), (names[0], "failure", 1)]),
                            ("attempt 1 apart, the other order", [(names[0], "failure", 1), (names[0], "success", 2), (names[0], "success", 1)])):
            write(rows)
            problems += is_exactly("a name twice in " + label, m.read_finished_jobs(listing), None)
        # An entry with no run_attempt is attempt 1: it is refused beside an attempt 1 entry of its name, and it loses to attempt 2.
        write([(names[0], "success"), (names[0], "failure", 1)])
        problems += is_exactly("no attempt then attempt 1, one name", m.read_finished_jobs(listing), None)
        write([(names[0], "failure", 1), (names[0], "success")])
        problems += is_exactly("attempt 1 then no attempt, one name", m.read_finished_jobs(listing), None)
        write([(names[0], "failure"), (names[0], "success", 2)])
        problems += is_exactly("no attempt, then attempt 2", m.read_finished_jobs(listing), {names[0]: "success"})
        write([(names[0], "success", 2), (names[0], "failure")])
        problems += is_exactly("attempt 2, then no attempt", m.read_finished_jobs(listing), {names[0]: "success"})
        # The jobs of run 48193645915 (#741): attempt 1 was cancelled before plan finished, so it lists the unexpanded name matrix.name
        # twice, both cancelled, with plan, sql and ci-ok around them. The full rerun (attempt 2) passed every job and lists matrix.name
        # once, skipped. That file reads, and the later attempt decides every name the plan asked for.
        placeholder = "matrix.name"
        rerun = ([("plan", "cancelled", 1), (placeholder, "cancelled", 1), ("sql", "cancelled", 1), ("ci-ok", "failure", 1),
                  (placeholder, "cancelled", 1), ("plan", "success", 2), ("sql", "success", 2)] + [(n, "success", 2) for n in names] +
                 [(placeholder, "skipped", 2), ("ci-ok", None, 2)])
        write(rerun[:3], rerun[3:])
        problems += is_exactly("a cancelled run's two placeholders", m.read_finished_jobs(listing),
                               dict({"plan": "success", "sql": "success", placeholder: "skipped", "ci-ok": None}, **{n: "success" for n in names}))
        rerun_out = io.StringIO()
        with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(pathlib.Path(folder) / "s.md")}), contextlib.redirect_stdout(rerun_out):
            problems += is_exactly("exit code, a full rerun of a cancelled run", m.main(base + ["--jobs-file", str(listing)]), 0)
        problems += is_exactly("log lines, a full rerun of a cancelled run", [line for line in rerun_out.getvalue().splitlines() if line.startswith("ci-ok FAIL")], [])
        # Two entries of one name in one attempt still refuse the file when their conclusions differ, wherever the odd one stands.
        for label, rows in (("cancelled then success", [(placeholder, "cancelled", 1), (placeholder, "success", 1)]),
                            ("success then cancelled", [(placeholder, "success", 1), (placeholder, "cancelled", 1)]),
                            ("two cancelled, then a success", [(placeholder, "cancelled", 1), (placeholder, "cancelled", 1), (placeholder, "success", 1)]),
                            ("a name asked for, failure then failure then success", [(names[0], "failure", 2), (names[0], "failure", 2), (names[0], "success", 2)])):
            write(rows)
            problems += is_exactly("a name twice with different conclusions, " + label, m.read_finished_jobs(listing), None)
        # Two entries of a name the plan asked for, one conclusion: they count once, and a failure shows once.
        write([(names[0], "failure", 1), (names[0], "failure", 1)] + [(n, "success", 1) for n in names[1:]])
        problems += is_exactly("a name twice with one conclusion", m.read_finished_jobs(listing),
                               dict({names[0]: "failure"}, **{n: "success" for n in names[1:]}))
        # An empty file, and a page with no jobs: each fails the check, and the second names every job as missing.
        listing.write_text("", encoding="utf-8")
        empty = io.StringIO()
        with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(pathlib.Path(folder) / "s.md")}), contextlib.redirect_stdout(empty):
            problems += is_exactly("exit code, an empty jobs file", m.main(base + ["--jobs-file", str(listing)]), 1)
        problems += [] if "ci-ok FAIL: the jobs of the run could not be read, so the linux jobs were not checked" in empty.getvalue() else [
            "an empty jobs file is not reported as unreadable: " + empty.getvalue()]
        write([])
        nothing = io.StringIO()
        with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(pathlib.Path(folder) / "s.md")}), contextlib.redirect_stdout(nothing):
            problems += is_exactly("exit code, a page with no jobs", m.main(base + ["--jobs-file", str(listing)]), 1)
        problems += is_exactly("log lines, a page with no jobs", nothing.getvalue().splitlines(),
                               [f"ci-ok FAIL: the linux job {n} was asked for and the run has no job of that name" for n in names])
    return problems


# ---- the shards


def case_files_are_packed_longest_first(m):
    """Greedy, longest first, into the lightest shard."""
    weights = {"default_seconds": 5, "seconds": {"z": 7, "y": 5, "x": 4, "w": 3, "v": 3}}
    return is_exactly("two shards", m.pack(list("vwxyz"), weights, max_shards=2, target=1), [["v", "z"], ["w", "x", "y"]])


def case_the_shard_count_follows_the_seconds_and_stops_at_five(m):
    """One shard for a small selection, more as the seconds grow, never over five, none for no files."""
    many = {"default_seconds": 100, "seconds": {}}
    problems = is_exactly("no files", m.pack([], many), [])
    problems += is_exactly("one file", len(m.pack(["a"], many)), 1)
    problems += is_exactly("seconds of two shards", len(m.pack(list("abcd"), many, target=240)), 2)
    problems += is_exactly("a long list", len(m.pack([f"f{i}" for i in range(40)], many)), 5)
    return problems


def case_the_windows_files_go_into_fewer_shards_than_the_linux_files(m):
    """800 seconds of Windows files make 2 shards (a Windows minute counts double), and the same files on Linux would make 3. Nine
    files of 208 seconds (1872 in all, the size of the Windows set, #14) make 4 Windows shards: a target that made 5 of them put one
    more Windows job into every run on the shared Windows runner pool (the case below holds the other side: 3 shards are too long)."""
    weights = {"default_seconds": 5, "seconds": {CLAUDE_CLI: 300, STEP_RUNNER: 300, WINDMILL: 200}}
    plan = m.build_plan(["engines/step-runner/steps.json"], TESTS, "changed", "yes", weights)
    nine = [f"w{n}.py" for n in range(9)]
    return is_exactly("windows shards", len(plan["windows"]), 2) + is_exactly("shards of the same files on Linux", len(m.pack(
        [CLAUDE_CLI, STEP_RUNNER, WINDMILL], weights)), 3) + is_exactly("windows shards of nine files of 208 seconds", len(m.pack(
            nine, {"default_seconds": 2, "seconds": {f: 208 for f in nine}}, target=m.WINDOWS_SHARD_TARGET_SECONDS)), 4)


# The seconds that the Windows job spends outside its test step: checkout, setup-python, pip install and the post steps. Push run
# 48328713314 of main spent at most 35 s there on a Windows job (#121), so 60 s is that figure with room. It is an allowance and not
# a reading of the workflow: nothing in the repository records it.
SETUP_ALLOWANCE_SECONDS = 60
# The slowdown of a runner that is slow as a whole, and not for one file (#21 saw a runner two to four times slower than usual).
SLOW_RUNNER_FACTOR = 2


def windows_job_timeout_seconds():
    """The timeout-minutes of the `windows:` job of ci.yml in seconds, or None when the job does not have exactly one."""
    lines = workflow_text().splitlines()
    start = lines.index("  windows:")
    end = next(i for i in range(start + 1, len(lines)) if re.match(r"  [\w-]+:\s*$", lines[i]))
    minutes = [int(mt.group(1)) for mt in (re.match(r"\s+timeout-minutes:\s*(\d+)\s*$", ln) for ln in lines[start:end]) if mt]
    return minutes[0] * 60 if len(minutes) == 1 else None


def case_the_windows_shards_of_the_tree_fit_the_job_timeout_on_a_slow_runner_and_with_a_hung_file(m):
    """The whole Windows set, packed as the plan packs it, with the weights of the tree and the setup allowance, stays under the job's
    timeout-minutes (read from ci.yml) for two inputs. (1) A runner that is slow as a whole: every file of the largest shard takes twice
    its weight. 650 s made three shards of about 625 s, which is 1250 s at twice the weights, and the job was stopped before its setup
    was counted (#21). (2) A file that hangs: it runs to the cap of FILE_TIMEOUT_SECONDS before the run kills it and goes on to its
    table, so a shard takes its weights with the lightest file replaced by the cap, in the worst shard. Over 1200 s the job is stopped
    first, and the FAIL line and the table are lost (#121)."""
    limit = windows_job_timeout_seconds()
    if limit is None:
        return ["the windows job of ci.yml has no single timeout-minutes line"]
    weights = m.load_weights()
    plan = m.build_plan(["engines/step-runner/steps.json"], m.find_test_files(), "full", "yes", weights)
    each = [[weights["seconds"].get(f, weights["default_seconds"]) for f in shard] for shard in plan["windows"]]
    slow = SLOW_RUNNER_FACTOR * max(sum(s) for s in each) + SETUP_ALLOWANCE_SECONDS
    hung = max(sum(s) - min(s) + m.FILE_TIMEOUT_SECONDS for s in each) + SETUP_ALLOWANCE_SECONDS
    shown = f"shards of {[sum(s) for s in each]} s, setup {SETUP_ALLOWANCE_SECONDS} s, job limit {limit} s"
    return ([] if slow < limit else [f"a runner {SLOW_RUNNER_FACTOR}x slower takes the largest shard to {slow} s: {shown}"]) + (
        [] if hung < limit else [f"a hung file takes the worst shard to {hung} s: {shown}"])


def case_a_file_with_no_weight_counts_the_default(m):
    """The shard of a file that the weights do not list is packed with default_seconds."""
    weights = {"default_seconds": 100, "seconds": {"a": 60}}
    shards = m.pack(["a", "b", "c", "d"], weights, max_shards=2, target=1)
    return is_exactly("shards", shards, [["b", "d"], ["a", "c"]])


def case_the_server_files_leave_the_linux_shards(m):
    """The two files with server cases go to the sql job and are in no shard, and every other file stays in the shards."""
    plan = m.build_plan(["components/run-ledger/install.sql"], TESTS, "changed", "no", WEIGHTS, DRAFT)
    in_shards = sorted(f for shard in plan["linux"] for f in shard)
    return is_exactly("sql files", plan["sql"], [EVENTS, RACE]) + is_exactly("linux files", in_shards, sorted(NO_SERVER_TESTS)) + is_exactly(
        "inline", plan["inline"], [])


def case_a_shard_installs_langgraph_only_when_a_file_needs_it(m):
    """pip is true for a shard with a LangGraph test, and false for test_requirements.py, the skipped live file and any other file."""
    problems = []
    for files, want in (([WIRING], True), ([REQUIREMENTS], False), ([LIVE], False), ([STEP_RUNNER], False), ([STEP_RUNNER, WIRING], True)):
        got = m.matrix("linux", [files], DRAFT)["include"][0]["pip"]
        problems += is_exactly("pip of " + " ".join(files), got, want)
    problems += is_exactly("shard name and files", m.matrix("windows", [[SIGN, WIRING]], ["3.13"])["include"][0]["name"], "windows-1 py3.13")
    return problems


def case_a_plan_whose_only_file_is_a_test_outside_the_langgraph_tests_that_imports_langgraph_code_installs_the_packages(m):
    """test_generated_oncall_parity.py imports the LangGraph on-call test and so morning_check: a shard that holds it installs the
    packages, and so does the one-job run of a pull request that selects only it (#261)."""
    problems = is_exactly("pip of the importer alone", m.matrix("linux", [[IMPORTER]], ["3.13"])["include"][0]["pip"], True)
    problems += is_exactly("pip of the importer beside a file with no packages", m.matrix("linux", [[STEP_RUNNER, IMPORTER]], ["3.13"])["include"][0]["pip"], True)
    problems += is_exactly("needs_langgraph of the importer", m.needs_langgraph(IMPORTER), True)
    code, out = run_plan(m, "pull_request", "", "", [IMPORTER], draft="true", base_ref="main", tests=[IMPORTER])
    return problems + is_exactly("exit code", code, 0) + is_exactly("inline run and its pip", (out["inline_run"], out["inline_files"], out["inline_pip"]),
                                                                    ("true", as_json([IMPORTER]), "true"))


def imported_modules(tree):
    """The first name of every module that a parsed file imports, at any depth (a lazy import inside a function counts)."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.split(".")[0])
    return names


def langgraph_package_modules(root):
    """The modules in engines/langgraph and engines/langgraph/tests whose code imports the langgraph package, or imports one of
    these modules (to a fixed point): the code a test reaches the pinned packages through."""
    imports = {}
    for folder in ("engines/langgraph", "engines/langgraph/tests"):
        for path in sorted((root / folder).glob("*.py")):
            imports[path.stem] = imported_modules(ast.parse(path.read_text(encoding="utf-8")))
    reaching = {name for name, found in imports.items() if "langgraph" in found}
    while True:
        more = {name for name, found in imports.items() if name not in reaching and found & reaching}
        if not more:
            return reaching
        reaching |= more


def langgraph_importers(root):
    """{test file: the modules it imports that reach the langgraph package} for each test_*.py outside engines/langgraph/tests that
    puts an engines/langgraph folder on sys.path (a line with sys.path and langgraph) and imports one of those modules."""
    reaching = langgraph_package_modules(root)
    found = {}
    for path in sorted(root.rglob("test_*.py")):
        rel = path.relative_to(root).as_posix()
        if ".git" in path.relative_to(root).parts or rel.startswith("engines/langgraph/tests/"):
            continue
        text = path.read_text(encoding="utf-8")
        if not any("sys.path" in line and "langgraph" in line for line in text.splitlines()):
            continue
        hits = sorted(imported_modules(ast.parse(text)) & reaching)
        if hits:
            found[rel] = hits
    return found


def unmarked_langgraph_importers(m, root):
    """One problem for each file of langgraph_importers(root) that needs_langgraph does not mark."""
    return [f"{rel} puts an engines/langgraph folder on sys.path and imports {', '.join(hits)}, which reach the langgraph package, but "
            "needs_langgraph does not mark it: a shard that holds it and no marked file installs no packages (add it to LANGGRAPH_IMPORTER_TESTS)"
            for rel, hits in langgraph_importers(root).items() if not m.needs_langgraph(rel)]


def case_every_test_outside_the_langgraph_tests_that_imports_langgraph_code_is_marked_as_needing_the_packages(m):
    """The tree's test files outside engines/langgraph/tests that put an engines/langgraph folder on sys.path and import code that
    reaches the langgraph package are all marked by needs_langgraph, so the next one cannot land on a shard with no packages (#261).
    The census finds test_generated_oncall_parity.py, and the modules it reads include morning_check."""
    reaching = langgraph_package_modules(TREE)
    found = langgraph_importers(TREE)
    problems = [] if "morning_check" in reaching and "test_oncall_parity" in reaching else [f"the modules that reach the package are {sorted(reaching)}: no morning_check or no test_oncall_parity"]
    problems += [] if IMPORTER in found else [f"the census finds {sorted(found)} and not {IMPORTER}, so it checks nothing"]
    return problems + unmarked_langgraph_importers(m, TREE)


def case_a_new_test_that_imports_langgraph_code_planted_in_a_copy_of_the_tree_is_named_by_the_census(m):
    """A copy of the two langgraph folders holds no unmarked importer; the same copy with a new test file that inserts engines/langgraph
    on sys.path and imports morning_check gets one problem that names the file; and a file that imports a module with no packages
    (a plain helper) is left alone."""
    planted = "engines/zzz/tests/test_planted_importer.py"
    plain = "engines/zzz/tests/test_planted_plain.py"
    head = "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[2] / \"engines\" / \"langgraph\"))\n"
    with tempfile.TemporaryDirectory() as folder:
        root = pathlib.Path(folder)
        for sub in ("engines/langgraph", "engines/langgraph/tests"):
            (root / sub).mkdir(parents=True)
            for source in (TREE / sub).glob("*.py"):
                shutil.copy(source, root / sub / source.name)
        (root / "engines/zzz/tests").mkdir(parents=True)
        (root / plain).write_text(head + "import json\n", encoding="utf-8")
        problems = [f"the copy with no planted importer: {p}" for p in unmarked_langgraph_importers(m, root)]
        (root / planted).write_text(head + "import morning_check\n", encoding="utf-8")
        got = unmarked_langgraph_importers(m, root)
    if len(got) != 1 or not got[0].startswith(planted + " ") or "morning_check" not in got[0]:
        problems += [f"the planted importer is not named alone: {got}"]
    return problems


def case_a_base_that_git_cannot_read_gives_no_paths(m):
    """A missing base, the all-zero base of a new branch and a base that is not in the clone each give None."""
    problems = []
    for base in ("", "0" * 40, "1234567890abcdef1234567890abcdef12345678"):
        problems += is_exactly("changed paths of base " + repr(base), m.changed_paths(base), None)
    return problems

def temp_repo(folder):
    """(git, write, commit) helpers for a temporary repository in folder, with an identity and no signing."""
    who = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    env = dict(os.environ, **who)

    def git(*args):
        return subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=folder, env=env, check=True, capture_output=True).stdout.decode().strip()

    def write(name, text):
        path = pathlib.Path(folder) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def commit(message):
        git("add", "-A")
        git("commit", "-q", "-m", message)

    git("init", "-q")
    git("checkout", "-q", "-b", "main")
    return git, write, commit


def case_changes_are_counted_from_the_merge_base(m):
    """A file that main gained after the branch left it is not a change of the branch."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        git, write, commit = temp_repo(folder)
        write("base.txt", "base")
        commit("base")
        git("checkout", "-q", "-b", "feature")
        write("branch.txt", "branch")
        commit("branch")
        git("checkout", "-q", "main")
        write("later-on-main.txt", "later")
        commit("later")
        git("checkout", "-q", "feature")
        with mock.patch.object(m, "ROOT", pathlib.Path(folder)):
            got = m.changed_paths("main")
    return is_exactly("changed paths", got, ["branch.txt"])


def case_a_move_out_of_a_folder_and_a_delete_count_their_old_paths_and_run_every_file(m):
    """A .md file moved out of a folder into a top-level .md file is a delete of the old path and an add of the new one, so every
    file runs: the new path alone is documentation. A deleted file is a change too, and git is asked for it whole."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        git, write, commit = temp_repo(folder)
        write("components/investigation-step/prompt.md", "a prompt that a test reads, with enough lines to be a rename\n" * 8)
        write("engines/morning-check/mc_common.py", "x = 1\n")
        commit("base")
        git("checkout", "-q", "-b", "move")
        git("mv", "components/investigation-step/prompt.md", "PROMPT.md")
        commit("move out of the folder")
        git("checkout", "-q", "-b", "delete", "main")
        git("rm", "-q", "engines/morning-check/mc_common.py")
        commit("delete")
        with mock.patch.object(m, "ROOT", pathlib.Path(folder)):
            git("checkout", "-q", "move")
            moved = m.changed_paths("main")
            git("checkout", "-q", "delete")
            deleted = m.changed_paths("main")
    problems = is_exactly("paths of the move", moved, ["PROMPT.md", "components/investigation-step/prompt.md"])
    problems += is_exactly("paths of the delete", deleted, ["engines/morning-check/mc_common.py"])
    problems += is_exactly("files for the move", chosen(m, moved, "changed"), sorted(TESTS))
    problems += is_exactly("files for the delete", chosen(m, deleted, "changed"), sorted(TESTS))
    return problems


def case_a_name_with_a_trailing_space_or_a_newline_is_not_documentation_and_runs_every_file(m):
    """git is asked for NUL-ended paths, so `README.md ` (a trailing space) and `a<newline>README.md` reach the rule as they are and
    each runs every file. Read by line and stripped, the first was a top-level README.md and the second was cut in two (#558). The
    commit is made from a tree built by git mktree and never checked out: a working tree on Windows cannot hold either name."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        git, write, commit = temp_repo(folder)
        write("base.txt", "base")
        commit("base")
        blob = git("rev-parse", "HEAD:base.txt")
        who = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
        entries = b"".join(f"100644 blob {blob}\t{name}".encode() + b"\0" for name in ("base.txt", "README.md ", "a\nREADME.md"))
        tree = subprocess.run(["git", "mktree", "-z"], cwd=folder, input=entries, check=True, capture_output=True).stdout.decode().strip()
        odd = subprocess.run(["git", "commit-tree", tree, "-p", "HEAD", "-m", "odd names"], cwd=folder, env=dict(os.environ, **who), check=True,
                             capture_output=True).stdout.decode().strip()
        with mock.patch.object(m, "ROOT", pathlib.Path(folder)):
            got = m.changed_paths("main", odd)
    problems = is_exactly("changed paths", got, ["README.md ", "a\nREADME.md"])
    for name in ("README.md ", " README.md", "a\nREADME.md", "README.md\n", "tab\tREADME.md"):
        problems += is_exactly("files for " + repr(name), chosen(m, [name], "changed"), sorted(TESTS))
    problems += is_exactly("files for a plain README.md", chosen(m, ["README.md", "my notes.md"], "changed"), [])
    return problems


def case_a_change_to_the_selector_on_the_real_tree_is_not_documentation(m):
    """The real plan of a change to the selector, its cases, its weights or the workflow selects every test file of the tree the
    pull request gate keeps (not the selector's own cases, which the plan job runs, and not the three plant files, which a pull
    request runs only for engines/windmill) and says the change is not documentation: a selector that called itself documentation
    would select none, and ci-ok would pass (#558). The plan job runs this file first, so a change that breaks this case fails the
    plan job."""
    problems = []
    for path in ("tools/ci_select.py", "tools/test_ci_select.py", "tools/ci_weights.json", ".github/workflows/ci.yml"):
        code, out = run_plan(m, "pull_request", "", "", [path], base_ref="main", tests=None)
        problems += is_exactly("plan of " + path, [code, out["selected"], out["docs_only"]],
                               [0, str(len(tree_test_files()) - 1 - len(WINDMILL_PLANTS)), "false"])
    return problems


def case_a_weight_that_is_not_a_positive_number_fails_the_plan_naming_the_file_and_key(m):
    """A negative weight packs every file into one shard, zero, a string, NaN, a boolean and a missing object stop or skew the
    packing. Each is a plan error that names the file and the key, and the plan writes no output. The weights of the tree load."""
    bad = [({"default_seconds": 2, "seconds": {"a.py": -5}}, "weights.json: seconds['a.py'] is -5, not a positive number"),
           ({"default_seconds": 2, "seconds": {"a.py": 0}}, "weights.json: seconds['a.py'] is 0, not a positive number"),
           ({"default_seconds": 2, "seconds": {"a.py": "fast"}}, "weights.json: seconds['a.py'] is 'fast', not a positive number"),
           ({"default_seconds": 2, "seconds": {"a.py": float("nan")}}, "weights.json: seconds['a.py'] is nan, not a positive number"),
           ({"default_seconds": 2, "seconds": {"a.py": True}}, "weights.json: seconds['a.py'] is True, not a positive number"),
           ({"default_seconds": -1, "seconds": {}}, "weights.json: default_seconds is -1, not a positive number"),
           ({"seconds": {}}, "weights.json: default_seconds is None, not a positive number"),
           ({"default_seconds": 2}, "weights.json: no seconds object")]
    problems = []
    with tempfile.TemporaryDirectory() as folder:
        path = pathlib.Path(folder) / "weights.json"
        for weights, message in bad:
            path.write_text(json.dumps(weights), encoding="utf-8")
            try:
                m.load_weights(path)
                got = "no error"
            except ValueError as error:
                got = str(error)
            problems += is_exactly("load of " + message, got, message)
            output = pathlib.Path(folder) / "output.txt"
            err = io.StringIO()
            env = {"GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(pathlib.Path(folder) / "summary.md")}
            with mock.patch.object(m, "WEIGHTS_FILE", path), mock.patch.dict(os.environ, env), contextlib.redirect_stderr(err):
                code = m.plan_command(argparse.Namespace(event="schedule", scope="", windows="", draft="false", action="", ref_name="", before="",
                                                         base_ref="", base=""))
            problems += is_exactly("plan of " + message, [code, err.getvalue(), output.exists()], [1, "ci plan error: " + message + "\n", False])
        path.write_text(json.dumps({"default_seconds": 2, "seconds": {"a.py": 0.5, "b.py": 30}}), encoding="utf-8")
        problems += is_exactly("good weights", m.load_weights(path)["seconds"], {"a.py": 0.5, "b.py": 30})
    problems += [] if m.load_weights()["seconds"] else ["the weights of the tree hold no seconds"]
    return problems


def case_every_action_of_the_workflow_is_pinned_to_a_commit(m):
    """A `uses:` on a tag moves when the tag does: each one names a full 40-hex commit, with the tag in a comment (#548)."""
    text = (TREE / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    uses = re.findall(r"^\s*(?:-\s+)?uses:\s*(\S+)", text, re.MULTILINE)
    problems = [] if uses else ["the workflow has no uses: line, so the case checks nothing"]
    problems += [f"uses: {u} is not an action at a 40-hex commit" for u in uses if not re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", u)]
    return problems


# ---- the step of the workflow that runs the cases of the selector (#572)

STEP_NAME = "- name: Cases of the selector"
STEP_ERROR = ("::error::the cases of the selector must report Ran N tests with N above 0 and end in OK "
              "(Ran: '{ran}', last line: '{last}')")
SUMMARY_OK = "sys.stderr.write('.\\n----\\nRan 3 tests in 0.1s\\n\\nOK\\n')\n"
# (name, what the file tools/test_ci_select.py of the folder does, the exit code of the step, its ::error:: lines). The cases print to
# stdout and unittest prints its summary to stderr, as the real file does, and a buffered stdout is written after the summary.
STEP_SCENARIOS = [
    ("good output with the cases' prints written after the summary", "import sys\nprint('the plan of a case')\n" + SUMMARY_OK, 0, []),
    ("no output at all", "", 1, [STEP_ERROR.format(ran="", last="")]),
    ("output with no Ran line", "import sys\nprint('hello')\nsys.stderr.write('OK\\n')\n", 1, [STEP_ERROR.format(ran="", last="OK")]),
    ("a summary printed to stdout only", "print('Ran 3 tests in 0.1s')\nprint('OK')\n", 1, [STEP_ERROR.format(ran="", last="")]),
    ("Ran 0 tests", "import sys\nsys.stderr.write('Ran 0 tests in 0.0s\\n\\nOK\\n')\n", 1, [STEP_ERROR.format(ran="0", last="OK")]),
    ("every case skipped", "import sys\nsys.stderr.write('Ran 3 tests in 0.1s\\n\\nOK (skipped=3)\\n')\n", 1,
     [STEP_ERROR.format(ran="3", last="OK (skipped=3)")]),
    ("a FAILED summary", "import sys\nsys.stderr.write('Ran 3 tests in 0.1s\\n\\nFAILED (failures=1)\\n')\nsys.exit(1)\n", 1, []),
    ("an exit 1 after a good summary", "import sys\n" + SUMMARY_OK + "sys.exit(1)\n", 1, []),
]


def step_script(text, step_name=STEP_NAME):
    """The `run: |` block of the step Cases of the selector (or the step named) in the text of the workflow, dedented."""
    lines = text.splitlines()
    start = [i for i, line in enumerate(lines) if line.strip() == step_name]
    if len(start) != 1:
        raise ValueError(f"the workflow has {len(start)} steps named {step_name[8:]!r}")
    run = next((i for i in range(start[0], len(lines)) if lines[i].strip() == "run: |"), None)
    if run is None:
        raise ValueError("the step has no run: | block")
    indent = len(lines[run]) - len(lines[run].lstrip())
    body = []
    for line in lines[run + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        body.append(line)
    return textwrap.dedent("\n".join(body)) + "\n"


def run_step(script, source):
    """(exit code, the ::error:: lines) of the step script under bash -e -o pipefail, as the runner starts it, with a python3 on
    the PATH that runs the given source as tools/test_ci_select.py of a folder of its own."""
    with tempfile.TemporaryDirectory() as folder:
        root = pathlib.Path(folder)
        (root / "tools").mkdir()
        (root / "tools" / "test_ci_select.py").write_text(source, encoding="utf-8")
        (root / "bin").mkdir()
        (root / "runner").mkdir()
        stub = root / "bin" / "python3"
        stub.write_text(f'#!/bin/sh\nexec "{pathlib.Path(sys.executable).as_posix()}" "$@"\n', encoding="utf-8")
        stub.chmod(0o755)
        (root / "step.sh").write_text(script, encoding="utf-8")
        env = dict(os.environ, PATH=str(root / "bin") + os.pathsep + os.environ.get("PATH", ""), RUNNER_TEMP=str(root / "runner"))
        done = subprocess.run(["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "step.sh"], cwd=root, env=env,
                              capture_output=True, text=True, encoding="utf-8", timeout=120)
    return done.returncode, [line for line in done.stdout.splitlines() if line.startswith("::error::")]


def step_problems(text):
    """What the step of the workflow text gets wrong, one line for each scenario, each starting with the scenario name. The
    step runs on ubuntu only, so a laptop with no bash on Windows checks nothing here."""
    if os.name == "nt":
        return []
    if shutil.which("bash") is None:
        return ["bash is not on the PATH, so the step cannot be run"]
    try:
        script = step_script(text)
    except ValueError as error:
        return [str(error)]
    problems = []
    for name, source, want_code, want_errors in STEP_SCENARIOS:
        code, errors = run_step(script, source)
        problems += [f"{name}: exit code {code}, wanted {want_code}"] if code != want_code else []
        problems += [f"{name}: ::error:: lines {errors!r}, wanted {want_errors!r}"] if errors != want_errors else []
    # Dropping or adding -u must not change the verdict on good output: the rule reads stderr alone.
    good = STEP_SCENARIOS[0]
    for label, changed in (("with -u", script.replace("python3 tools/", "python3 -u tools/")), ("without -u", script.replace("python3 -u tools/", "python3 tools/"))):
        code, errors = run_step(changed, good[1])
        problems += [f"good output {label}: exit code {code}, ::error:: lines {errors!r}"] if (code, errors) != (0, []) else []
    return problems


def case_the_step_that_runs_the_cases_of_the_selector_prints_its_reason_and_reads_stderr_alone(m):
    """The step of the workflow, run under bash -e -o pipefail with a stand-in file in place of the cases: no output at all and
    output with no Ran line still print the ::error:: line (the greps end in || true), the summary is read from stderr alone, so a
    stdout written after it, or a summary printed to stdout, changes nothing, and a Ran 0 or a skipped case fails (#572)."""
    return step_problems((TREE / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))


def workflow_text():
    return (TREE / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")


JOBS_STEP_NAME = "- name: List the jobs of the run"
JOBS_READ = "repos/o/r/actions/runs/123/jobs?per_page=100&filter=all"
GH_STUB = """#!/bin/sh
echo "$*" >> "$STUB_DIR/gh.log"
n=$(wc -l < "$STUB_DIR/gh.log" | tr -d ' ')
cat "$STUB_DIR/serve/$n.json"
"""
SLEEP_STUB = """#!/bin/sh
echo "$*" >> "$STUB_DIR/sleep.log"
"""


def run_jobs_step(script, reads):
    """(exit code, stdout lines, the arguments of each gh call, the arguments of each sleep call, the jobs file at the end) of the
    step that lists the jobs, under bash -e -o pipefail, with a gh that answers its first call with reads[0], its second with
    reads[1] and so on (the text of api_pages), and a sleep that waits for nothing (#667)."""
    with tempfile.TemporaryDirectory() as folder:
        root = pathlib.Path(folder)
        for sub in ("bin", "runner", "serve"):
            (root / sub).mkdir()
        for number, text in enumerate(reads, start=1):
            (root / "serve" / f"{number}.json").write_text(text, encoding="utf-8")
        for name, body in (("gh", GH_STUB), ("sleep", SLEEP_STUB),
                           ("python3", f'#!/bin/sh\nexec "{pathlib.Path(sys.executable).as_posix()}" "$@"\n')):
            (root / "bin" / name).write_text(body, encoding="utf-8", newline="\n")
            (root / "bin" / name).chmod(0o755)
        (root / "step.sh").write_text(script, encoding="utf-8", newline="\n")
        env = dict(os.environ, PATH=str(root / "bin") + os.pathsep + os.environ.get("PATH", ""), RUNNER_TEMP=str(root / "runner"),
                   STUB_DIR=str(root), GH_TOKEN="not-a-token", REPOSITORY="o/r", RUN_ID="123")
        done = subprocess.run(["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "step.sh"], cwd=root, env=env,
                              capture_output=True, text=True, encoding="utf-8", timeout=120)

        def lines(name):
            path = root / name
            return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

        return done.returncode, done.stdout.splitlines(), lines("gh.log"), lines("sleep.log"), (root / "runner" / "jobs.json").read_text(encoding="utf-8")


def jobs_step_problems(text):
    """What the step that lists the jobs of the run gets wrong in the workflow text, one line for each scenario. It runs on ubuntu,
    so a Windows machine with no bash on the PATH (or only the Windows Subsystem for Linux one in System32) checks nothing here and
    says so."""
    if os.name == "nt":
        found = shutil.which("bash")
        if found is None or "system32" in found.lower():
            return []
    elif shutil.which("bash") is None:
        return ["bash is not on the PATH, so the step cannot be run"]
    try:
        script = step_script(text, JOBS_STEP_NAME)
    except ValueError as error:
        return [str(error)]
    lagging = api_pages([("linux-1 py3.10", "success", 1), ("linux-1 py3.11", None, 1), ("ci-ok", None, 1)])
    full = api_pages([("linux-1 py3.10", "success", 1), ("linux-1 py3.11", "success", 1), ("ci-ok", None, 1)])
    only_ci_ok = api_pages([("linux-1 py3.10", "success", 1), ("ci-ok", None, 2)])
    only_ci_draft = api_pages([("linux-1 py3.10", "success", 1), ("ci-draft", None, 1)])
    scenarios = (
        # (label, what gh serves in turn, gh calls wanted, sleeps wanted, stdout wanted, the file at the end)
        ("a full first read", [full], 1, [], [], full),
        ("only ci-ok has no result", [only_ci_ok], 1, [], [], only_ci_ok),
        # A draft pull request's last job is named ci-draft: it never has a result while it reads, and must not be waited for.
        ("only ci-draft has no result", [only_ci_draft], 1, [], [], only_ci_draft),
        ("lag then full", [lagging, full], 2, ["10"], ["jobs list read 2: 0 jobs with no result yet"], full),
        ("lag twice then full", [lagging, lagging, full], 3, ["10", "10"],
         ["jobs list read 2: 1 jobs with no result yet", "jobs list read 3: 0 jobs with no result yet"], full),
        # 7 lagging reads, then the full list on the 8th read, is read through (#264).
        ("lag on the first 7 reads then full", [lagging] * 7 + [full], 8, ["10"] * 7,
         [f"jobs list read {n}: 1 jobs with no result yet" for n in range(2, 8)] + ["jobs list read 8: 0 jobs with no result yet"], full),
        ("lag on every read", [lagging] * 19 + [full], 19, ["10"] * 18, [f"jobs list read {n}: 1 jobs with no result yet" for n in range(2, 20)], lagging),
    )
    problems = []
    for label, reads, want_reads, want_sleeps, want_out, want_file in scenarios:
        code, out, gh_calls, sleeps, listed = run_jobs_step(script, reads)
        problems += [f"{label}: exit code {code}, wanted 0"] if code != 0 else []
        problems += [f"{label}: gh was called with {gh_calls!r}, wanted {want_reads} reads of {JOBS_READ}"] if gh_calls != [
            "api --paginate " + JOBS_READ] * want_reads else []
        problems += [f"{label}: sleeps {sleeps!r}, wanted {want_sleeps!r}"] if sleeps != want_sleeps else []
        problems += [f"{label}: stdout {out!r}, wanted {want_out!r}"] if out != want_out else []
        problems += [f"{label}: the jobs file is not the last read"] if listed != want_file else []
    return problems


def case_the_step_that_lists_the_jobs_reads_again_while_a_job_has_no_result_and_stops_at_19_reads(m):
    """The step of ci-ok that lists the jobs of the run, run under bash -e -o pipefail with a gh that serves prepared answers in
    turn and a sleep that does not wait: a first read with every job done is the only read, a job other than ci-ok with no result reads
    again after a 10 second sleep until none is left, a list that lags on every read stops at 19 reads and 18 sleeps with exit 0 (ci_select.py
    then fails the job with no result), a list that lags on the first 7 reads is read to its full list on the 8th, the file is the
    last read, and every read pages the jobs of all attempts with filter=all (#667, #264)."""
    return jobs_step_problems(workflow_text())


SQLCMD_STEP_NAME = "- name: Install sqlcmd"
# A sudo that logs what it was asked and fails the first FAILS apt-get updates, as a package server that does not answer does. A
# dpkg --configure -a fails too, so a step that did not allow it to fail stops there.
SUDO_STUB = """#!/bin/sh
echo "$*" >> "$STUB_DIR/sudo.log"
case "$*" in
  dpkg*) exit 1 ;;
  *"apt-get update"*) [ "$(grep -c 'apt-get update' "$STUB_DIR/sudo.log")" -le "$FAILS" ] || exit 0; exit 1 ;;
esac
exit 0
"""
# A curl that writes what the mode in CURL_MODE says to the file named after its -o, as the real one does, and refuses a file
# outside RUNNER_TEMP so a step that wrote to the machine's /tmp fails its try. Modes: ok (a key and a list with a deb line), page
# (the list is an error page, as a package server that answers 200 with one would give), fail22 (nothing written, exit 22 as curl -f
# exits on an HTTP error), page_once (the first fetch of the list is an error page and every later one a list with a deb line, so
# only a step that fetches again on a later try passes) (#368).
CURL_STUB = """#!/bin/sh
out=""
prev=""
for arg in "$@"; do
  [ "$prev" = "-o" ] && out="$arg"
  prev="$arg"
done
case "$out" in "$RUNNER_TEMP"/*) ;; *) echo "curl: $out is outside RUNNER_TEMP" >&2; exit 1 ;; esac
case "$CURL_MODE" in
  fail22) exit 22 ;;
  page) case "$out" in *.list) echo "<html><body>503 Service Unavailable</body></html>" > "$out" ;; *) echo "key" > "$out" ;; esac ;;
  page_once) case "$out" in
    *.list)
      echo x >> "$STUB_DIR/list_fetches"
      if [ "$(wc -l < "$STUB_DIR/list_fetches")" -le 1 ]; then echo "<html><body>503 Service Unavailable</body></html>" > "$out"
      else echo "deb [arch=amd64] https://packages.example.invalid/ubuntu/24.04/prod noble main" > "$out"; fi ;;
    *) echo "key" > "$out" ;; esac ;;
  *) case "$out" in *.list) echo "deb [arch=amd64] https://packages.example.invalid/ubuntu/24.04/prod noble main" > "$out" ;; *) echo "key" > "$out" ;; esac ;;
esac
exit 0
"""
SQLCMD_ERROR = "::error::the mssql-tools18 install failed after three tries"


def run_sqlcmd_step(script, fails, curl_mode="ok"):
    """(the sudo calls of the step that installs sqlcmd in order, as update, install, dpkg, cp or rm, the sleeps, the exit code and
    the standard output) under bash -e -o pipefail with a sudo that fails the first `fails` apt-get updates and every dpkg call, a
    sleep that waits for nothing (#123), a curl in the given mode and RUNNER_TEMP set to a folder of its own. The check at the end of
    the step looks for sqlcmd at the path its script names, which the stubs do not install, so every scenario ends with the step's error."""
    with tempfile.TemporaryDirectory() as folder:
        root = pathlib.Path(folder)
        (root / "bin").mkdir()
        (root / "runner_temp").mkdir()
        for name, body in (("sudo", SUDO_STUB), ("sleep", SLEEP_STUB), ("curl", CURL_STUB)):
            (root / "bin" / name).write_text(body, encoding="utf-8", newline="\n")
            (root / "bin" / name).chmod(0o755)
        (root / "step.sh").write_text(script, encoding="utf-8", newline="\n")
        env = dict(os.environ, PATH=str(root / "bin") + os.pathsep + os.environ.get("PATH", ""), STUB_DIR=str(root),
                   FAILS=str(fails), GITHUB_PATH=str(root / "github_path"), RUNNER_TEMP=str(root / "runner_temp"), CURL_MODE=curl_mode)
        done = subprocess.run(["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "step.sh"], cwd=root, env=env,
                              capture_output=True, text=True, encoding="utf-8", timeout=120)

        def lines(name):
            path = root / name
            return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

        # A line that is none of these is kept as the step wrote it, so `dpkg --configure` without -a, `dpkg --audit` or a dpkg
        # with another environment in front shows as itself and not as the retry (#123, review of PR 298). A cp counts only from
        # the file in RUNNER_TEMP to its place under /etc/apt, and the rm only as the removal of the list.
        copies = (r"cp .+/microsoft\.asc /etc/apt/trusted\.gpg\.d/microsoft\.asc",
                  r"cp .+/mssql-release\.list /etc/apt/sources\.list\.d/mssql-release\.list")
        calls = [("update" if "apt-get update" in line else "install" if "apt-get install" in line
                  else "dpkg" if line == "dpkg --configure -a"
                  else "cp" if any(re.fullmatch(pattern, line) for pattern in copies)
                  else "rm" if line == "rm -f /etc/apt/sources.list.d/mssql-release.list" else line)
                 for line in lines("sudo.log")]
        return calls, lines("sleep.log"), done.returncode, done.stdout


def case_the_step_that_installs_sqlcmd_runs_dpkg_configure_before_each_retry_and_goes_on_when_it_fails(m):
    """The step that installs sqlcmd, run under bash -e -o pipefail with a sudo that fails the first apt-get updates and every dpkg
    call: a first try that works runs no dpkg and no sleep, a first try that fails runs dpkg --configure -a once and sleeps 20
    seconds before the second try, and two failed tries run dpkg after each of them and not after the third (a dpkg that fails
    does not stop the step, #123). Each try fetches the key and the list into RUNNER_TEMP and copies both into place, and a try that
    fails removes the list again. A list with no deb line (an error page) and a curl that exits 22 fail every try before any copy,
    so the step makes three tries and ends with its error and exit 1. A list that is an error page on the first fetch only gives a
    second try that fetches it again and installs, after one rm, one dpkg and one sleep (#368). The check for sqlcmd under /opt
    is pointed at a path under the case's own folder, so a machine that has mssql-tools18 does not change the result."""
    if os.name == "nt":
        found = shutil.which("bash")
        if found is None or "system32" in found.lower():
            return []
    elif shutil.which("bash") is None:
        return ["bash is not on the PATH, so the step cannot be run"]
    try:
        script = step_script(workflow_text(), SQLCMD_STEP_NAME)
    except ValueError as error:
        return [str(error)]
    fetched = ["cp", "cp", "update"]
    scenarios = (
        # (label, curl mode, apt-get updates that fail, the calls wanted, the sleeps wanted, whether the step ends in its error)
        ("the first try works", "ok", 0, fetched + ["install"], [], False),
        ("the first try fails", "ok", 1, fetched + ["rm", "dpkg"] + fetched + ["install"], ["20"], False),
        ("two tries fail", "ok", 2, 2 * (fetched + ["rm", "dpkg"]) + fetched + ["install"], ["20", "20"], False),
        ("every try fails", "ok", 3, 2 * (fetched + ["rm", "dpkg"]) + fetched + ["rm"], ["20", "20"], True),
        ("the list is an error page", "page", 0, ["rm", "dpkg", "rm", "dpkg", "rm"], ["20", "20"], True),
        ("curl exits 22", "fail22", 0, ["rm", "dpkg", "rm", "dpkg", "rm"], ["20", "20"], True),
        # Only a step that fetches the list again on the second try gets the deb list, so one that fetched once before the loop fails.
        ("the list is an error page on the first fetch only", "page_once", 0, ["rm", "dpkg"] + fetched + ["install"], ["20"], False),
    )
    # The check at the end of the step looks under /opt, so a machine that has mssql-tools18 would end the three failed tries with exit
    # 0 and no error line. The case points it at a path under its own RUNNER_TEMP that is never created, as the folder is its own (#368).
    check = "[ ! -x /opt/mssql-tools18/bin/sqlcmd ]"
    if check not in script:
        return [f"the step has no line {check!r}, which the case points at a path that does not exist"]
    script = script.replace(check, '[ ! -x "$RUNNER_TEMP/no-such-folder/sqlcmd" ]')
    problems = []
    for label, curl_mode, fails, want_calls, want_sleeps, want_error in scenarios:
        calls, sleeps, code, out = run_sqlcmd_step(script, fails, curl_mode)
        problems += [f"{label}: calls {calls!r}, wanted {want_calls!r}"] if calls != want_calls else []
        problems += [f"{label}: sleeps {sleeps!r}, wanted {want_sleeps!r}"] if sleeps != want_sleeps else []
        if want_error:
            problems += [f"{label}: exit code {code} and stdout {out!r}, wanted 1 and {SQLCMD_ERROR!r}"] if (
                code != 1 or SQLCMD_ERROR not in out) else []
    return problems




# ---- the hardening of the workflow (#554)

def indent_of(line):
    return len(line) - len(line.lstrip())


def mapping(lines):
    """{key: value} of the `key: value` lines of a block (a `with` or an `env` of a step), values as written."""
    found = {}
    for line in lines:
        match = re.match(r"([\w-]+):\s*(.*)$", line)
        if match:
            found[match.group(1)] = match.group(2).strip()
    return found


def job_steps(text):
    """The steps of each job of the workflow text: a list for each `steps:` line, and for each step a dict with its `line` and its
    top-level `keys` ({key: (value on the key's line, the lines below it)}). A step is read the same whether it starts with
    `- uses:` or with `- name:` and then `uses:`."""
    lines = text.splitlines()
    jobs = []
    i = 0
    while i < len(lines):
        if not re.fullmatch(r"\s*steps:\s*", lines[i]):
            i += 1
            continue
        base, item, rows = indent_of(lines[i]), None, []
        i += 1
        while i < len(lines):
            stripped = lines[i].strip()
            if stripped and not stripped.startswith("#"):
                indent = indent_of(lines[i])
                if indent <= base:
                    break
                item = indent if item is None else item
                if indent == item and stripped.startswith("- "):
                    rows.append({"line": i + 1, "rows": [(item + 2, stripped[2:].strip())]})
                elif rows:
                    rows[-1]["rows"].append((indent, stripped))
            i += 1
        steps = []
        for row in rows:
            keys, last = {}, None
            for indent, content in row["rows"]:
                match = re.match(r"([\w-]+):\s*(.*)$", content) if indent == row["rows"][0][0] else None
                if match:
                    last = match.group(1)
                    keys[last] = (match.group(2), [])
                elif last is not None:
                    keys[last][1].append(content)
            steps.append({"line": row["line"], "keys": keys})
        jobs.append(steps)
    return jobs


def checkout_problems(text):
    """Each actions/checkout step of the workflow text, written with or without a name before its `uses`, has persist-credentials:
    false in its own `with` block (not in another block of the step), so the token is not kept in .git/config while the tests
    run. No job pushes."""
    problems = []
    found = 0
    for steps in job_steps(text):
        for step in steps:
            uses = step["keys"].get("uses")
            if uses and uses[0].startswith("actions/checkout@"):
                found += 1
                if mapping(step["keys"].get("with", ("", []))[1]).get("persist-credentials") != "false":
                    problems.append(f"the checkout at line {step['line']} keeps the token")
    return problems + ([] if found else ["the workflow has no checkout step, so the case checks nothing"])


def python_problems(text):
    """In each job with a setup-python step, each step that runs `ci_select.py run` has EXPECTED_PYTHON equal to the python-version
    of the setup step, so a job named for a Python runs that Python or fails (#554). A job whose Python is the matrix entry also
    takes the requirements file of the matrix entry, in its setup step and in its install step."""
    problems = []
    found = 0
    for steps in job_steps(text):
        setups = [mapping(s["keys"]["with"][1]) for s in steps if s["keys"].get("uses", ("",))[0].startswith("actions/setup-python@") and "with" in s["keys"]]
        if not setups:
            continue
        version = setups[0].get("python-version")
        for step in steps:
            keys = step["keys"]
            env = mapping(keys.get("env", ("", []))[1])
            if "run" in keys and "ci_select.py run" in " ".join([keys["run"][0]] + keys["run"][1]):
                found += 1
                if env.get("EXPECTED_PYTHON") != version:
                    problems.append(f"the run at line {step['line']} expects Python {env.get('EXPECTED_PYTHON')!r}, the job sets up {version!r}")
            if version == "${{ matrix.python }}" and "REQUIREMENTS" in env and env["REQUIREMENTS"] != "${{ matrix.requirements }}":
                problems.append(f"the install at line {step['line']} does not read the requirements file of the matrix entry")
        if version == "${{ matrix.python }}" and setups[0].get("cache-dependency-path") != "${{ matrix.requirements }}":
            problems.append(f"the setup of a matrix Python near line {steps[0]['line']} does not cache by the requirements file of the matrix entry")
    return problems + ([] if found else ["the workflow has no ci_select.py run step, so the case checks nothing"])


def selector_python_problems(text):
    """The job with the step "Cases of the selector" has a setup-python step before it, and the last one before it sets up Python
    3.10, the lab minimum: without it the cases run on the runner's own python3, and a 3.10 break shows nowhere."""
    for steps in job_steps(text):
        names = [s["keys"].get("name", ("",))[0] for s in steps]
        if "Cases of the selector" not in names:
            continue
        before = steps[:names.index("Cases of the selector")]
        setups = [mapping(s["keys"].get("with", ("", []))[1]) for s in before if s["keys"].get("uses", ("",))[0].startswith("actions/setup-python@")]
        if not setups:
            return ["the cases of the selector have no setup-python step before them"]
        version = setups[-1].get("python-version", "").strip("\"'")
        return [] if version == "3.10" else [f"the cases of the selector run on Python {version!r}, wanted '3.10'"]
    return ["the workflow has no step named Cases of the selector, so the case checks nothing"]


# The count the plan writes beside each list it hands a job: a call site takes both from the same matrix entry or job output.
COUNT_BESIDE = {"${{matrix.files}}": "${{matrix.count}}",
                "${{steps.plan.outputs.inline_files}}": "${{steps.plan.outputs.inline_count}}",
                "${{needs.plan.outputs.sql}}": "${{needs.plan.outputs.sql_count}}"}


def expression(value):
    """An env value with no quotes around it and no white space in it, so `${{ x }}`, `${{x}}` and `"${{ x }}"` read the same."""
    return re.sub(r"\s+", "", value.strip().strip("\"'"))


def run_files_problems(text):
    """Each step that runs `ci_select.py run` names no file on its command line and takes the list as the JSON in its env value
    CI_TEST_FILES, so no shell splits a test path (a path with white space is two words, and one that reads as an option is not a file),
    and the plan's count of those files in CI_TEST_COUNT, apart from the list, so `run` checks the list against the count (#46). The
    count is the one the plan writes beside that list (COUNT_BESIDE): a count from another list or a fixed number is reported, since the
    Windows and inline runs never start on a pull request and a wrong count there shows first on a push to main."""
    problems = []
    found = 0
    for steps in job_steps(text):
        for step in steps:
            keys = step["keys"]
            if "run" not in keys:
                continue
            script = " ".join([keys["run"][0]] + keys["run"][1])
            match = re.search(r"ci_select\.py run(.*)$", script)
            if not match:
                continue
            found += 1
            if match.group(1).strip():
                problems.append(f"the run at line {step['line']} names files on its command line: {match.group(1).strip()!r}")
            env = mapping(keys.get("env", ("", []))[1])
            if not env.get("CI_TEST_FILES"):
                problems.append(f"the run at line {step['line']} has no CI_TEST_FILES in its env")
            if not env.get("CI_TEST_COUNT"):
                problems.append(f"the run at line {step['line']} has no CI_TEST_COUNT in its env, so the plan's count of its files is not checked")
            elif expression(env["CI_TEST_COUNT"]) != COUNT_BESIDE.get(expression(env.get("CI_TEST_FILES", ""))):
                wanted = COUNT_BESIDE.get(expression(env.get("CI_TEST_FILES", "")))
                problems.append(f"the run at line {step['line']} takes its count from {env['CI_TEST_COUNT']!r}, not from {wanted!r}, the count "
                                f"beside its list {env.get('CI_TEST_FILES', '')!r}")
    return problems + ([] if found else ["the workflow has no ci_select.py run step, so the case checks nothing"])


def case_the_plan_job_sets_up_python_3_10_before_the_cases_of_the_selector(m):
    """A removed, moved or changed setup-python step of the plan job is reported (the cases of the selector are their only run)."""
    return selector_python_problems(workflow_text())


def case_every_run_step_gets_its_files_as_json_in_the_environment_and_none_on_the_command_line(m):
    """The four calls of `ci_select.py run` (plan job, Linux, Windows, sql) pass the list through CI_TEST_FILES."""
    return run_files_problems(workflow_text())


def run_expression_problems(text):
    """Each `${{ }}` that sits in a run script (inline, or a | or > block). A value reaches a script through an env value: the
    shell then reads it as data, never as part of the script."""
    lines = text.splitlines()
    problems = []
    found = 0
    for i, line in enumerate(lines):
        match = re.match(r"(\s*)(-\s+)?run:\s*(.*)$", line)
        if not match:
            continue
        found += 1
        key_indent = len(match.group(1)) + (len(match.group(2)) if match.group(2) else 0)
        script = [match.group(3)] if match.group(3) not in ("|", "|-", ">", ">-", "") else []
        for following in lines[i + 1:]:
            if following.strip() and indent_of(following) <= key_indent:
                break
            script.append(following)
        problems += [f"the run script at line {i + 1} holds an expression" for text_line in script if "${{" in text_line][:1]
    return problems + ([] if found else ["the workflow has no run script, so the case checks nothing"])


IMAGE_TAG = re.compile(r"20\d\d-CU\d+(?:-GDR\d+)?-ubuntu-\d+\.\d+(?:@sha256:[0-9a-f]{64})?")


def image_problems(text):
    """The SQL Server image names a fixed cumulative update tag (with its security update number when it has one, and a digest
    when it is pinned), never a tag that moves such as 2022-latest."""
    tags = re.findall(r"mcr\.microsoft\.com/mssql/server:(\S+)", text)
    return [f"the SQL Server image tag {tag!r} is not a fixed 20NN-CUnn[-GDRn]-ubuntu-NN.NN[@sha256:digest] tag" for tag in tags
            if not IMAGE_TAG.fullmatch(tag)] + ([] if tags else ["the workflow names no SQL Server image, so the case checks nothing"])


def pull_request_types(text):
    """The `types` of the pull_request trigger, sorted (None when the trigger or its types are not found)."""
    match = re.search(r"^  pull_request:\n\s+types: \[([^\]]*)\]", text, re.MULTILINE)
    return sorted(word.strip() for word in match.group(1).split(",")) if match else None


def pull_request_branches(text):
    """The `branches` of the pull_request trigger as written (None when the trigger has no branches line)."""
    match = re.search(r"^  pull_request:\n(?:    \S.*\n)*?    branches: \[([^\]]*)\]", text, re.MULTILINE)
    return [word.strip() for word in match.group(1).split(",")] if match else None


def pull_request_problems(text):
    """A draft that is marked ready starts a run only when ready_for_review is among the types, and that run is the one every pull
    request waits on (3.10 and 3.13), so the trigger names all four events. Its branches are exactly main and train/** (#46): with no
    filter, or a wider one, a pull request into any branch starts a ci run, and a narrower one leaves a train branch's pull requests unrun."""
    return is_exactly("the types of the pull_request trigger", pull_request_types(text), sorted(["opened", "synchronize", "reopened", "ready_for_review"])) + is_exactly(
        "the branches of the pull_request trigger", pull_request_branches(text), ["main", '"train/**"'])


def case_every_checkout_of_the_workflow_keeps_no_token(m):
    """persist-credentials: false on each checkout, since no job pushes (#554)."""
    return checkout_problems(workflow_text())


def case_no_run_script_of_the_workflow_holds_an_expression_and_the_sql_image_has_a_fixed_tag(m):
    """Every value reaches a run script through env, never as ${{ }} in the script text (#554), and the SQL Server image is a
    fixed 2022 cumulative update tag."""
    return run_expression_problems(workflow_text()) + image_problems(workflow_text())



def windows_event_tests(text=None):
    """(the event test in the windows job's `if`, the one in ci-ok's WINDOWS_RUN, the one in its WINDOWS_JOBS), each with its spaces
    folded."""
    text = workflow_text() if text is None else text
    job = re.search(r"^  windows:\n(?:.*\n)*?    if: >-\n\s+needs\.plan\.outputs\.windows_run == 'true'\n\s+&& (\(.*\))\n", text, re.MULTILINE)
    ok = re.search(r"^\s+WINDOWS_RUN: \$\{\{ (\(.*\)) && needs\.plan\.outputs\.windows_run \|\| 'false' \}\}\n", text, re.MULTILINE)
    names = re.search(r"^\s+WINDOWS_JOBS: \$\{\{ (\(.*\)) && needs\.plan\.outputs\.windows_jobs \|\| '\[\]' \}\}\n", text, re.MULTILINE)
    return tuple(" ".join(m.group(1).split()) if m else None for m in (job, ok, names))


def windows_event_problems(text):
    """The windows job's `if`, ci-ok's WINDOWS_RUN and its WINDOWS_JOBS hold one event test. A job that runs on a test ci-ok reads as
    false is a red Windows job that ci-ok passes, and the reverse is a green run that fails (#554, #587): a WINDOWS_JOBS that asks for
    names on a run that starts no Windows job fails every such run."""
    job, ok, names = windows_event_tests(text)
    if job is None or ok is None or names is None:
        return [f"the windows job's `if`, ci-ok's WINDOWS_RUN or its WINDOWS_JOBS was not found (job {job!r}, WINDOWS_RUN {ok!r}, WINDOWS_JOBS {names!r})"]
    return is_exactly("the event test of the windows job and of WINDOWS_RUN", ok, job) + is_exactly(
        "the event test of the windows job and of WINDOWS_JOBS", names, job)


def case_the_windows_job_and_ci_ok_read_the_same_event_test(m):
    """The three lines hold one test."""
    return windows_event_problems(workflow_text())


def gate_check_name(text, event, draft):
    """The name the last job of the workflow text reports under for an event and the draft flag of its pull request (None when the
    job has no name expression). The expression is read from the text and evaluated with `&&` and `||` as and and or, which give
    the same operand the workflow expression does for these strings and booleans."""
    found = re.search(r"^  ci-ok:\n    name: \$\{\{ (.*?) \}\}\n", text, re.MULTILINE)
    if found is None:
        return None
    python = found.group(1).replace("github.event_name", "event").replace("github.event.pull_request.draft", "draft")
    python = python.replace("&&", " and ").replace("||", " or ")
    if "github." in python:
        return None  # a context this reader does not know
    return eval(python, {"__builtins__": {}}, {"event": event, "draft": draft})  # the workflow's own text, checked above


def case_a_draft_pull_request_reports_its_gate_as_ci_draft_and_only_a_run_that_can_include_windows_reports_ci_ok(m):
    """A draft run has no Windows job and its last job is green, so under the name ci-ok it would satisfy a required ci-ok check on a
    head that Windows has not run on. A draft reports ci-draft. A ready pull request and every other event report ci-ok (the plan of
    a draft names no Windows job and the plan of a ready pull request does, see the Windows case above)."""
    text = workflow_text()
    wanted = [("pull_request", True, "ci-draft"), ("pull_request", False, "ci-ok"), ("push", None, "ci-ok"),
              ("schedule", None, "ci-ok"), ("workflow_dispatch", None, "ci-ok")]
    return is_exactly("event, draft flag and the name of the gate", [(e, d, gate_check_name(text, e, d)) for e, d, _ in wanted], wanted)


def case_the_pull_request_trigger_names_all_four_events_so_a_draft_marked_ready_runs(m):
    """opened, synchronize, reopened and ready_for_review."""
    return pull_request_problems(workflow_text())


def case_a_checkout_is_read_in_either_shape_and_by_its_own_with_block(m):
    """The checkout rule, on small workflows: `- uses:` and `- name:` then `uses:` both pass with the flag in `with` and both fail
    without it, and the flag in another block of the step (env) is not the flag."""
    def workflow(head, tail):
        return f"jobs:\n  a:\n    steps:\n{head}      - run: echo done\n" + tail

    uses = "      - uses: actions/checkout@abc # v1\n"
    named = "      - name: Check out\n        uses: actions/checkout@abc # v1\n"
    flag = "        with:\n          persist-credentials: false\n"
    other = "        with:\n          fetch-depth: 0\n"
    in_env = "        env:\n          persist-credentials: false\n"
    problems = []
    for what, head, wanted in (("dash uses with the flag", uses + flag, False), ("name then uses with the flag", named + flag, False),
                               ("dash uses with no with", uses, True), ("name then uses with no with", named, True),
                               ("name then uses with another with", named + other, True), ("name then uses, flag in env", named + in_env, True)):
        problems += is_exactly(what + ": reported", bool(checkout_problems(workflow(head, ""))), wanted)
    return problems + is_exactly("two checkouts, the second without the flag", len(checkout_problems(workflow(uses + flag + named, ""))), 1)


def case_the_image_check_takes_a_security_update_tag_and_a_digest_and_refuses_a_moving_tag(m):
    """2022-CU27, 2022-CU27-GDR1 and -GDR2 pass, each with a 64 digit digest too. 2022-latest, a short digest, an upper case digest,
    a GDR with no number and no tag are refused."""
    digest = "@sha256:" + "ab12" * 16
    problems = []
    for tag, wanted in (("2022-CU27-ubuntu-22.04", False), ("2022-CU27-GDR1-ubuntu-22.04", False), ("2022-CU27-GDR2-ubuntu-22.04", False),
                        ("2022-CU27-ubuntu-22.04" + digest, False), ("2022-CU27-GDR2-ubuntu-22.04" + digest, False),
                        ("2022-latest", True), ("2022-CU27-ubuntu-22.04@sha256:" + "ab12" * 15, True),
                        ("2022-CU27-ubuntu-22.04@sha256:" + "AB12" * 16, True), ("2022-CU27-GDR-ubuntu-22.04", True), ("latest", True)):
        problems += is_exactly(tag + ": refused", bool(image_problems(f"        mcr.microsoft.com/mssql/server:{tag}\n")), wanted)
    return problems + is_exactly("no image", bool(image_problems("jobs:\n")), True)


def case_every_run_step_expects_the_python_of_its_job_and_the_matrix_requirements_follow_the_matrix_python(m):
    """EXPECTED_PYTHON equals the python-version of the job in the plan job, Linux, Windows and sql, so a job that sets up a Python
    other than the one it is named for fails by this rule or when it runs."""
    return python_problems(workflow_text())


PLAN_SCENARIOS = [
    # (what, the values of the workflow's expressions, the Linux Pythons, the Windows Pythons, whether the plan names Windows files)
    ("draft push", dict(event="pull_request", draft="true", action="synchronize", base_ref="main", ref_name="5/merge"), ONE, WINDOWS_PY, False),
    ("ready push", dict(event="pull_request", draft="false", action="synchronize", base_ref="main", ref_name="5/merge"), ONE, WINDOWS_PUSH_PY, True),
    ("marked ready", dict(event="pull_request", draft="false", action="ready_for_review", base_ref="main", ref_name="5/merge"), ONE, WINDOWS_PUSH_PY, True),
    ("push to main", dict(event="push", ref_name="main", before="abc"), NEWEST, WINDOWS_PUSH_PY, True),
    ("schedule", dict(event="schedule", ref_name="main"), FOUR, WINDOWS_PY, True),
    ("manual full", dict(event="workflow_dispatch", scope="full", windows="auto", ref_name="fix/x"), FOUR, WINDOWS_PY, True),
    ("manual changed", dict(event="workflow_dispatch", scope="changed", windows="auto", ref_name="fix/x"), ONE, WINDOWS_PY, True),
]


def wiring_problems(text, m=None):
    """The plan step's own env and command, with each `${{ }}` of its env replaced by the value an event gives it, are run through
    the selector: each event gets the Pythons and the Windows files of the table, so a value the step drops or passes as another
    (the draft flag, the action, the scope) is a problem."""
    import shlex
    m = m or load(SOURCE.read_text(encoding="utf-8"))
    plan = [s for steps in job_steps(text) for s in steps if s["keys"].get("id", ("",))[0] == "plan"]
    if len(plan) != 1:
        return [f"the workflow has {len(plan)} steps with id plan, wanted 1"]
    env = mapping(plan[0]["keys"].get("env", ("", []))[1])
    command = " ".join(plan[0]["keys"]["run"][1])
    problems = []
    for what, values, linux_py, windows_py, has_windows in PLAN_SCENARIOS:
        context = {"github.event_name": values["event"], "inputs.scope": values.get("scope", ""), "inputs.windows": values.get("windows", ""),
                   "github.event.pull_request.draft": values.get("draft", ""), "github.event.action": values.get("action", ""),
                   "github.ref_name": values.get("ref_name", ""), "github.event.before": values.get("before", ""),
                   "github.base_ref": values.get("base_ref", "")}
        words = command
        for name, expression in env.items():
            found = re.fullmatch(r"\$\{\{\s*(.+?)\s*\}\}", expression)
            if not found or found.group(1) not in context:
                return [f"the plan step's env value {name}: {expression} is not one this case knows"]
            words = words.replace(f'"${name}"', shlex.quote(context[found.group(1)]))
        argv = shlex.split(words)
        if argv[:3] != ["python3", "tools/ci_select.py", "plan"]:
            return [f"the plan step runs {argv[:3]}, wanted python3 tools/ci_select.py plan"]
        code, out = run_plan(m, None, None, None, ["engines/step-runner/steps.json"], argv=argv[2:])
        problems += is_exactly(what + ": exit code", code, 0)
        problems += is_exactly(what + ": Linux Pythons", sorted({j["python"] for j in matrix_of(out, "linux")}), linux_py)
        problems += is_exactly(what + ": Windows files named", out["windows_run"], "true" if has_windows else "false")
        if has_windows:
            problems += is_exactly(what + ": Windows Pythons", sorted({j["python"] for j in matrix_of(out, "windows")}), windows_py)
    return problems


def case_the_plan_step_passes_each_event_value_to_the_argument_the_plan_reads(m):
    """The workflow's own plan step, run for seven events: the draft flag, the action and the scope reach the selector."""
    return wiring_problems(workflow_text(), m)


def case_windows_starts_on_a_pull_request_a_push_to_main_the_schedule_and_a_manual_yes_only(m):
    """The event test, evaluated for each event: a pull request passes it (a draft has no Windows job because the plan names none,
    which the case of the ready pull request holds) and a push to a train branch never does (#173)."""
    job = windows_event_tests()[0]
    if job is None:
        return ["the windows job's `if` was not found"]
    python = job.replace("&&", " and ").replace("||", " or ")
    python = python.replace("github.event_name", "event").replace("github.ref", "ref").replace("inputs.windows", "windows")

    def starts(event, ref="", windows=""):
        return bool(eval(python, {"__builtins__": {}}, {"event": event, "ref": ref, "windows": windows}))  # the workflow's own text

    wanted = [
        ("pull_request", "refs/pull/1/merge", "", True), ("push", "refs/heads/main", "", True),
        ("push", "refs/heads/train/t-1", "", False), ("schedule", "refs/heads/main", "", True),
        ("workflow_dispatch", "refs/heads/fix/x", "yes", True), ("workflow_dispatch", "refs/heads/fix/x", "auto", False),
        ("workflow_dispatch", "refs/heads/fix/x", "no", False), ("workflow_dispatch", "refs/heads/main", "", False),
    ]
    got = [(event, ref, windows, starts(event, ref, windows)) for event, ref, windows, _ in wanted]
    return is_exactly("event, ref and windows input, and whether Windows starts", got, wanted)


T_SQL_FILES = ["components/quoted-identifier-check/test.sql", "components/run-ledger/test.sql",
               "components/overnight-events-reader/test.sql", "engines/sql-agent/tests/proxy_check_test.sql",
               "engines/sql-agent/tests/install_stops_test.sql", "components/overnight-events-reader/test-restart.sql"]
T_SQL_PASSED = ["ALL CASES PASSED\n", "ALL CASES PASSED\n", "ALL CASES PASSED, 3 SKIPPED\n", "ALL CASES PASSED\n",
                "ALL CASES PASSED\n", "RESTART TEST PASSED\n"]


def t_sql_step_script():
    """The run: block of the step "Run the T-SQL test files", as the runner would write it to its script file."""
    lines = workflow_text().splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == "- name: Run the T-SQL test files")
    run = next(i for i in range(start, len(lines)) if lines[i].strip() == "run: |")
    indent = len(lines[run + 1]) - len(lines[run + 1].lstrip())
    body = []
    for line in lines[run + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) < indent:
            break
        body.append(line[indent:])
    return "\n".join(body) + "\n"


def is_sql_test_file(path):
    """A tracked .sql file that is a test and not an install script or test data: its name is test, starts with test- or test_, or
    ends with -test or _test, and no folder of its path is test-data."""
    parts = path.split("/")
    if not path.endswith(".sql") or "test-data" in parts[:-1]:
        return False
    stem = parts[-1][:-len(".sql")]
    return stem == "test" or stem.startswith(("test-", "test_")) or stem.endswith(("-test", "_test"))


def sql_test_file_problems(tracked, script):
    """The tracked SQL test files that the step does not run, and the files the step runs that are not tracked SQL test files.
    A component added with a test.sql that nobody added to the step would otherwise pass CI with a test that never ran."""
    listed = sorted(path for path in tracked if is_sql_test_file(path))
    run = sorted(re.findall(r"^\s*run_sql_file (\S+) ", script, re.MULTILINE))
    return [f"{path} is a tracked SQL test file and the step does not run it" for path in listed if path not in run] + [
        f"the step runs {path}, which is not a tracked SQL test file" for path in run if path not in listed]


def case_every_tracked_sql_test_file_is_run_by_the_t_sql_step(m):
    """Lists the tracked .sql files of the checkout (git ls-files, test-data folders left out) and compares the tests among them
    with the files the step runs, so a new test.sql that the step does not name fails here and not as a green run that skipped it.
    The comparison itself is run on small lists as well: a new test file is reported, and an install script, a file under test-data
    and a file the step runs that is not tracked are each judged the right way."""
    done = subprocess.run(["git", "ls-files", "-z", "--", "*.sql"], cwd=TREE, capture_output=True, text=True, timeout=60)
    if done.returncode != 0:
        return [f"git ls-files failed: {done.stderr[-300:]}"]
    tracked = [path for path in done.stdout.split("\0") if path]
    script = t_sql_step_script()
    problems = sql_test_file_problems(tracked, script)
    problems += [] if len([p for p in tracked if is_sql_test_file(p)]) >= len(T_SQL_FILES) else ["fewer SQL test files are tracked than the step runs"]
    small = "run_sql_file a/test.sql '^OK$'\nrun_sql_file b/t/x_test.sql '^OK$' master\n"
    for what, files, want in (
        ("every file is run", ["a/test.sql", "b/t/x_test.sql", "a/install.sql", "a/test-data/rows.sql"], []),
        ("a new test.sql", ["a/test.sql", "b/t/x_test.sql", "c/test.sql"], ["c/test.sql is a tracked SQL test file and the step does not run it"]),
        ("a new test-restart.sql", ["a/test.sql", "b/t/x_test.sql", "c/test-restart.sql"],
         ["c/test-restart.sql is a tracked SQL test file and the step does not run it"]),
        ("a file the step runs is not tracked", ["a/test.sql"], ["the step runs b/t/x_test.sql, which is not a tracked SQL test file"]),
    ):
        problems += is_exactly(what, sql_test_file_problems(files, small), want)
    return problems


def run_t_sql_step(outputs, restart="true"):
    """(exit code, the files sqlcmd was asked to run, the ::error lines) of the real step under `bash -eo pipefail`, with a
    stand-in sqlcmd that exits 0 and prints the given text for each file (nothing is sent to a server)."""
    with tempfile.TemporaryDirectory() as folder:
        root = pathlib.Path(folder)
        (root / "bin").mkdir()
        stub = root / "bin" / "sqlcmd"
        stub.write_text('#!/bin/bash\nwhile [ $# -gt 0 ]; do if [ "$1" = "-i" ]; then f="$2"; fi; shift; done\n'
                        'echo "$f" >> "$STUB_LOG"\ncat "$STUB_DIR/$(echo "$f" | tr / -).out"\n', encoding="utf-8", newline="\n")
        stub.chmod(0o755)
        for name, text in zip(T_SQL_FILES, outputs):
            (root / (name.replace("/", "-") + ".out")).write_text(text, encoding="utf-8", newline="\n")
        script = root / "step.sh"
        script.write_text(t_sql_step_script(), encoding="utf-8", newline="\n")
        env = dict(os.environ, PATH=f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}", RUNNER_TEMP=str(root),
                   STUB_LOG=str(root / "log.txt"), STUB_DIR=str(root), SQL_RESTART=restart)
        done = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)], env=env, cwd=root,
                              capture_output=True, text=True, timeout=60)
        log = root / "log.txt"
        ran = log.read_text(encoding="utf-8").split() if log.exists() else []
        return done.returncode, ran, [line for line in done.stdout.splitlines() if line.startswith("::error")]


def case_the_t_sql_step_runs_all_the_files_and_names_each_red_one_even_when_a_file_prints_nothing(m):
    """A file whose output has no non-blank line must be named with ::error and must not stop the files after it: grep -v
    exits 1 there, and without `|| true` the step's -e and pipefail ended the step at that file (#587)."""
    problems = []
    blank = list(T_SQL_PASSED)
    blank[1] = "\n   \n\n"
    empty_first = ["", *T_SQL_PASSED[1:]]
    error = "::error file={0}::{0} failed: sqlcmd exit 0, last line ''"
    for what, outputs, want_exit, want_errors in (
        ("every file passes", T_SQL_PASSED, 0, []),
        ("the first file prints nothing", empty_first, 1, [error.format(T_SQL_FILES[0])]),
        ("the second file prints blank lines only", blank, 1, [error.format(T_SQL_FILES[1])]),
    ):
        code, ran, errors = run_t_sql_step(outputs)
        problems += is_exactly(f"{what}: exit code", code, want_exit)
        problems += is_exactly(f"{what}: files run", ran, T_SQL_FILES)
        problems += is_exactly(f"{what}: ::error lines", errors, want_errors)
    # sql_restart false (a pull request that changes neither the reader nor the workflow): the restart test is not run, the rest are.
    code, ran, errors = run_t_sql_step(T_SQL_PASSED, "false")
    problems += is_exactly("no restart: exit code and errors", (code, errors), (0, []))
    problems += is_exactly("no restart: files run", ran, [f for f in T_SQL_FILES if f != RESTART])
    # An empty or missing value is not the word false: the restart test runs (a value that fails to arrive must not turn a test off).
    for what, value in (("empty", ""), ("not a boolean", "no")):
        code, ran, errors = run_t_sql_step(T_SQL_PASSED, value)
        problems += is_exactly(f"sql_restart {what}: exit code and errors", (code, errors), (0, []))
        problems += is_exactly(f"sql_restart {what}: files run", ran, T_SQL_FILES)
    return problems


# ---- running files

def run_files(m, scripts, environ=None, positional=None, **patches):
    """(exit code, printed text, the summary) of run_command on small scripts in a folder of their own. The scripts are named on the
    command line unless environ gives CI_TEST_FILES (the workflow's way) or positional lists the names to put there."""
    named = list(scripts) if positional is None and "CI_TEST_FILES" not in (environ or {}) else list(positional or [])
    with tempfile.TemporaryDirectory() as folder:
        root = pathlib.Path(folder)
        for name, text in scripts.items():
            (root / name).write_text(text, encoding="utf-8")
        summary = root / "summary.md"
        out = io.StringIO()
        base = {"GITHUB_STEP_SUMMARY": str(summary), **(environ or {})}
        # The patches are undone on exit: the module is shared by every case, and a kept SKIPPED would hide a later file.
        with mock.patch.object(m, "ROOT", root), mock.patch.dict(os.environ, base), contextlib.redirect_stdout(out),                 contextlib.ExitStack() as stack:
            for name, value in patches.items():
                stack.enter_context(mock.patch.object(m, name, value))
            code = m.run_command(argparse.Namespace(files=named))
        return code, out.getvalue(), summary.read_text(encoding="utf-8") if summary.exists() else ""


# A unittest file of three cases, one of them skipped: it prints "Ran 3 tests" and "OK (skipped=1)" on every Python.
THREE_CASES = ("import unittest\n"
               "print('Ran 9 tests in 0.1s\\nOK')\n"
               "class T(unittest.TestCase):\n"
               "    def test_a(self): pass\n"
               "    def test_b(self): pass\n"
               "    @unittest.skip('needs a server')\n"
               "    def test_c(self): pass\n"
               "unittest.main()\n")


def case_a_passing_file_prints_ok_and_the_run_exits_zero(m):
    code, text, _ = run_files(m, {"ok.py": "print('PASS fine')\n"})
    lines = text.splitlines()
    return is_exactly("exit code", code, 0) + is_exactly(
        "lines", [lines[0].split(" rc=0 ")[0], lines[1].split(" seconds=")[0]],
        ["OK   ok.py", "TOTAL files=1 skipped_files=0 failed=0 cases=0 skipped_cases=0"])


def case_a_unittest_file_prints_its_run_and_skip_counts_and_the_summary_has_a_row_for_it(m):
    """The file's line, the TOTAL line and a per-file table in the job summary all carry the counts of cases run and skipped, and a
    file with no unittest summary shows a dash and keeps its exit code as the verdict."""
    code, text, summary = run_files(m, {"three.py": THREE_CASES, "points.py": "print('PASS 3 points')\n"})
    lines = text.splitlines()
    problems = is_exactly("exit code", code, 0)
    problems += is_exactly("file line", lines[0].split(" rc=0 ")[0] + " " + lines[0].split("s ", 1)[1], "OK   three.py run=3 skipped=1")
    problems += is_exactly("script line", lines[1].split(" rc=0 ")[0] + " " + lines[1].split("s")[-1], "OK   points.py ")
    problems += is_exactly("total", lines[2].split(" seconds=")[0], "TOTAL files=2 skipped_files=0 failed=0 cases=3 skipped_cases=1")
    rows = [line for line in summary.splitlines() if line.startswith("| ")]
    problems += is_exactly("table head", rows[0], "| file | Python | system | result | run | skipped |")
    version, system = platform.python_version(), platform.system()
    problems += is_exactly("rows", rows[1:], [f"| three.py | {version} | {system} | OK | 3 | 1 |", f"| points.py | {version} | {system} | OK | - | - |"])
    return problems


def case_a_unittest_file_that_ran_no_case_fails(m):
    """Python 3.10 exits 0 for a unittest file with no case, and prints Ran 0 tests. That checked nothing, so the file fails and
    the log and the summary say so."""
    code, text, summary = run_files(m, {"empty.py": "import sys\nsys.stderr.write('Ran 0 tests in 0.000s\\n\\nOK\\n')\n"})
    problems = is_exactly("exit code", code, 1)
    problems += [] if text.startswith("FAIL empty.py rc=0 ") and " ran no case" in text.splitlines()[0] else ["the first line is not the FAIL line: " + text[:90]]
    problems += [] if "| empty.py |" in summary and "| FAIL | 0 | 0 |" in summary else ["the summary has no FAIL row with no case: " + summary]
    return problems


# Script-style test files (no unittest import). A file that runs a case prints a PASS line, the way every such file of the tree does.
SCRIPT_NO_CASE = {
    "exits.py": ("import sys\nsys.exit(0)\nprint('PASS never reached')\n", "does not import unittest and printed no PASS line"),
    "guard.py": ("def main():\n    print('FLAG never-run PASS: never reached')\nif __name__ == 'main':\n    main()\n",
                 "does not import unittest and printed no PASS line"),
    "quits.py": ("import os\nos._exit(0)\nprint('PASS never reached')\n", "left before the runner counted its cases"),
    # A PASS line is PASS or `FLAG <name> PASS` at the start of a line, as a word: none of these is one.
    "password.py": ("print('PASSWORD is not set, so no case ran')\n", "does not import unittest and printed no PASS line"),
    "late.py": ("print('no case ran, so nothing to PASS')\n", "does not import unittest and printed no PASS line"),
    "skipflag.py": ("print('FLAG one-case SKIP: no server')\n", "does not import unittest and printed no PASS line"),
}
SCRIPT_ONE_CASE = {
    "flag.py": "import sys\nok = 1 + 1 == 2\nprint('FLAG one-case ' + ('PASS' if ok else 'FAIL') + ': one and one are two')\nsys.exit(0 if ok else 1)\n",
    "plain.py": "print('PASS one case: one and one are two')\n",
}


def case_a_script_file_that_ran_no_case_fails_and_one_that_ran_a_case_passes(m):
    """A test file with no unittest import that exits 0 having run no case (a sys.exit(0) at the top, a __main__ guard that never
    holds, an os._exit(0) before the first case) is FAIL with a reason, the same as a unittest file that ran no case. One that ran a
    case and printed its PASS line, in either form the script files of the tree print, passes (#47)."""
    problems = []
    for name, (script, reason) in SCRIPT_NO_CASE.items():
        code, text, _ = run_files(m, {name: script})
        first = text.splitlines()[0] if text else ""
        problems += is_exactly(name + ": exit code", code, 1)
        problems += [] if first.startswith(f"FAIL {name} rc=0 ") and reason in first else [name + ": the first line is not a FAIL line with its reason: " + first[:160]]
    for name, script in SCRIPT_ONE_CASE.items():
        code, text, _ = run_files(m, {name: script})
        problems += is_exactly(name + ": exit code", code, 0)
        problems += [] if text.startswith(f"OK   {name} rc=0 ") else [name + ": " + text[:160]]
    return problems


SLOW_PAIR = ("engines/change-review/tests/test_change_review_flow.py", "engines/langgraph/tests/test_wiring.py")


def case_the_two_slowest_files_are_not_packed_into_one_linux_shard_by_the_weights_of_the_tree(m):
    """#725: weights of 15 s and 190 s for two files that took 301 s and 485 s put both in one shard, and that shard was the critical
    path of every ready run. The 485 s file was the Windmill flow test, which #720 split into files of at most 88 s on Linux. The two
    slowest files of the tree on Linux are now test_change_review_flow.py (348 s) and test_wiring.py (334 s) by tools/ci_weights.json,
    and no other file has a weight above 262 s. The plan of the whole tree, with the weights file of the tree, keeps them apart."""
    plan = m.build_plan([], m.find_test_files(), "full", "no", m.load_weights())
    together = [shard for shard in plan["linux"] if all(f in shard for f in SLOW_PAIR)]
    problems = [] if all(any(f in shard for shard in plan["linux"]) for f in SLOW_PAIR) else ["a slow file is in no Linux shard"]
    return problems + ([f"one shard holds {SLOW_PAIR[0]} and {SLOW_PAIR[1]}"] if together else [])


class FakeClock:
    """The seconds that run_command reads from time.time(): the start of the run, then the start and the end of each file, then the end."""

    def __init__(self, *readings):
        self.readings = list(readings)

    def time(self):
        return self.readings.pop(0)


def case_a_file_over_twice_its_weight_and_60_seconds_writes_a_stale_weight_line_to_the_summary_and_never_fails_the_run(m):
    """#725: the line names the file, its seconds and its weight. At exactly twice the weight, under 60 s, and with the weights file
    unreadable there is none, and the run exits 0 in every case. A file that is not in the weights counts default_seconds."""
    weights = {"default_seconds": 2, "seconds": {"slow.py": 50, "edge.py": 50, "short.py": 1, "heavy.py": 29, "fine.py": 100}}
    ok = "print('PASS fine')\n"
    names = ["slow.py", "edge.py", "short.py", "heavy.py", "fine.py", "unlisted.py"]
    # slow 150 s (3 x), edge 100 s (2 x, not over), short 59 s (59 x but under 60), heavy 60 s (just over 2 x 29), fine 100 s (under its
    # weight), unlisted 60 s (30 x the default of 2).
    spans = [150, 100, 59, 60, 100, 60]
    readings = [0]
    for span in spans:
        readings += [0, span]
    readings.append(0)
    problems = []
    with tempfile.TemporaryDirectory() as folder:
        path = pathlib.Path(folder) / "weights.json"
        path.write_text(json.dumps(weights), encoding="utf-8")
        code, _, summary = run_files(m, {name: ok for name in names}, WEIGHTS_FILE=path, time=FakeClock(*readings))
        stale = [line for line in summary.splitlines() if line.startswith("#### Stale weight")]
        problems += is_exactly("exit code", code, 0)
        problems += is_exactly("stale lines", stale, [
            "#### Stale weight: slow.py took 150 s and its weight in tools/ci_weights.json is 50 s",
            "#### Stale weight: heavy.py took 60 s and its weight in tools/ci_weights.json is 29 s",
            "#### Stale weight: unlisted.py took 60 s and its weight in tools/ci_weights.json is 2 s"])
        path.write_text("{not json", encoding="utf-8")
        code, _, summary = run_files(m, {"slow.py": ok}, WEIGHTS_FILE=path, time=FakeClock(0, 0, 150, 150))
        problems += is_exactly("exit code with unreadable weights", code, 0)
        problems += is_exactly("stale lines with unreadable weights", [ln for ln in summary.splitlines() if ln.startswith("#### Stale weight")], [])
        # #14: a summary that cannot take the warning (read-only, or a folder that is gone) loses the line from the summary only: the run
        # does not stop, and the line is in the log.
        path.write_text(json.dumps(weights), encoding="utf-8")
        real = m.write_summary

        # The first warning meets a read-only summary (PermissionError) and the second a folder that is gone (FileNotFoundError): each is
        # an OSError, and a catch narrowed to one of them would stop the run at the other.
        refusals = [PermissionError("the summary file is read-only"), FileNotFoundError("the folder of the summary is gone")]

        def refuses_the_warning(text):
            if text.startswith("#### Stale weight"):
                raise refusals.pop(0)
            real(text)

        code, text, summary = run_files(m, {"slow.py": ok, "gone.py": ok, "after.py": ok}, WEIGHTS_FILE=path,
                                        time=FakeClock(0, 0, 150, 0, 150, 0, 1, 0), write_summary=refuses_the_warning)
        problems += is_exactly("exit code with a summary that refuses the warning", code, 0)
        problems += is_exactly("each refusal was raised", refusals, [])
        problems += is_exactly("the warnings in the log", [ln for ln in text.splitlines() if ln.startswith("#### Stale weight")],
                               ["#### Stale weight: slow.py took 150 s and its weight in tools/ci_weights.json is 50 s",
                                "#### Stale weight: gone.py took 150 s and its weight in tools/ci_weights.json is 2 s"])
        problems += is_exactly("the files after it run", [ln.split(" rc=")[0] for ln in text.splitlines() if " rc=" in ln],
                               ["OK   slow.py", "OK   gone.py", "OK   after.py"])
        problems += is_exactly("the table is still written", "| after.py |" in summary, True)
    return problems


FAILING_CASE = ("class Bad(unittest.TestCase):\n"
                "    def test_a(self): self.fail('a case that fails')\n")
PASSING_CASE = ("class Good(unittest.TestCase):\n"
                "    def test_a(self): pass\n")
# (a file that exits 0, the FAIL line it must get with the seconds cut out): none of these ran its cases or hid a failure.
SILENT_SHAPES = {
    "no main": ("import unittest\n" + FAILING_CASE,
                "FAIL silent.py rc=0 imports unittest and printed no Ran line, so no case ran"),
    "wrong guard": ("import unittest\n" + FAILING_CASE + "if __name__ == '__mian__':\n    unittest.main()\n",
                    "FAIL silent.py rc=0 imports unittest and printed no Ran line, so no case ran"),
    "exit=False over a failure": ("import unittest\n" + FAILING_CASE + "unittest.main(exit=False)\n",
                                  "FAIL silent.py rc=0 run=1 skipped=0 printed a FAILED summary but exited 0"),
    "two suites, the last OK": ("import unittest\n" + FAILING_CASE + PASSING_CASE +
                                "load = unittest.defaultTestLoader.loadTestsFromTestCase\n"
                                "unittest.TextTestRunner().run(load(Bad))\n"
                                "unittest.TextTestRunner().run(load(Good))\n",
                                "FAIL silent.py rc=0 run=1 skipped=0 printed a FAILED summary but exited 0"),
    "a FAILED summary at exit 0": ("import sys\nsys.stderr.write('Ran 2 tests in 0.1s\\n\\nFAILED (failures=1)\\n')\n",
                                   "FAIL silent.py rc=0 run=2 skipped=0 printed a FAILED summary but exited 0"),
}


def case_a_unittest_file_whose_cases_never_ran_or_whose_failure_exits_zero_fails(m):
    """A file with no unittest.main(), a __main__ guard that never holds, unittest.main(exit=False) over a failure, two suites
    with the last one OK, and a FAILED summary at exit 0 each exit 0 and each fail the run, with a FAIL line that names the file
    and the reason, and a job summary that carries the reason too (#558). A unittest file that ran its cases still passes."""
    problems = []
    for shape, (script, line) in SILENT_SHAPES.items():
        code, text, summary = run_files(m, {"silent.py": script})
        first = re.sub(r"(rc=0) \d+s", r"\1", text.splitlines()[0])
        problems += is_exactly(shape + ": exit code", code, 1)
        problems += is_exactly(shape + ": first line", first, line)
        reason = line.split("rc=0 ", 1)[1].split("skipped=0 ")[-1]
        problems += [] if f"#### FAIL silent.py (rc=0, " in summary and f", {reason})" in summary else [f"{shape}: the summary does not name the file and the reason: " + summary[:200]]
    code, text, _ = run_files(m, {"three.py": THREE_CASES})
    problems += is_exactly("a unittest file that ran its cases: exit code", code, 0)
    return problems


ALL_SKIPPED = ("import unittest\n"
               "class T(unittest.TestCase):\n"
               "    @unittest.skip('needs a Windows service')\n"
               "    def test_a(self): pass\n"
               "    @unittest.skip('needs a Windows service')\n"
               "    def test_b(self): pass\n"
               "unittest.main()\n")


def case_a_file_whose_every_case_was_skipped_fails_unless_it_is_allowed_on_this_system(m):
    """Python prints OK (skipped=2) and exits 0 for a file with two cases and both skipped, which checked nothing (#572). The run
    fails it with a FAIL line and a summary that name the reason. A file with only some cases skipped passes. A file on
    ALL_SKIP_ALLOWED passes on the system the entry names and fails on any other."""
    problems = []
    code, text, summary = run_files(m, {"allskip.py": ALL_SKIPPED})
    first = re.sub(r"(rc=0) \d+s", r"\1", text.splitlines()[0])
    problems += is_exactly("exit code", code, 1) + is_exactly("first line", first, "FAIL allskip.py rc=0 run=2 skipped=2 no case passed, every case was skipped")
    problems += [] if "#### FAIL allskip.py (rc=0, " in summary and ", no case passed, every case was skipped)" in summary and "| FAIL | 2 | 2 |" in summary else [
        "the summary does not name the file and the reason: " + summary[:200]]
    here = platform.system()
    there = "Windows" if here != "Windows" else "Linux"
    code, text, summary = run_files(m, {"allskip.py": ALL_SKIPPED}, ALL_SKIP_ALLOWED={"allskip.py": (here, "needs a Windows service")})
    problems += is_exactly("allowed here: exit code", code, 0) + is_exactly("allowed here: first line", text.splitlines()[0].split(" rc=0 ")[0], "OK   allskip.py")
    problems += [] if "| allskip.py |" in summary and "| OK | 2 | 2 |" in summary else ["the summary has no OK row for the allowed file: " + summary]
    code, text, _ = run_files(m, {"allskip.py": ALL_SKIPPED}, ALL_SKIP_ALLOWED={"allskip.py": (there, "needs a Windows service")})
    problems += is_exactly("allowed on another system: exit code", code, 1)
    code, text, _ = run_files(m, {"three.py": THREE_CASES})
    return problems + is_exactly("one case of three skipped: exit code", code, 0)


def verdict(text):
    """The first line a run printed, with the seconds cut out."""
    return re.sub(r"(rc=0) \d+s", r"\1", text.splitlines()[0])


# ---- the runner counts the cases that passed (#572): the summary text a file prints proves nothing

# One case passes, and a class whose setUpClass raises SkipTest skips its two: Python prints `Ran 1 test` and `OK (skipped=1)`.
SETUP_CLASS_SKIPS = ("import unittest\n"
                     "class A(unittest.TestCase):\n"
                     "    def test_a(self): pass\n"
                     "class B(unittest.TestCase):\n"
                     "    @classmethod\n"
                     "    def setUpClass(cls): raise unittest.SkipTest('no server')\n"
                     "    def test_b(self): pass\n"
                     "    def test_c(self): pass\n"
                     "unittest.main()\n")
# One case with two subtests: the first passes and the second skips, so the case never gets addSuccess and a subtest passed.
ONE_SUBTEST_PASSES = ("import unittest\n"
                      "class T(unittest.TestCase):\n"
                      "    def test_a(self):\n"
                      "        with self.subTest(n=1):\n"
                      "            pass\n"
                      "        with self.subTest(n=2):\n"
                      "            self.skipTest('no server')\n"
                      "unittest.main()\n")
# One case with three subtests that each skip: Python prints `Ran 1 test` and `OK (skipped=3)` and nothing was checked.
SUBTESTS_ALL_SKIP = ("import unittest\n"
                     "class T(unittest.TestCase):\n"
                     "    def test_a(self):\n"
                     "        for n in (1, 2, 3):\n"
                     "            with self.subTest(n=n):\n"
                     "                self.skipTest('no server')\n"
                     "unittest.main()\n")
EXPECTED_FAILURE_ONLY = ("import unittest\n"
                         "class T(unittest.TestCase):\n"
                         "    @unittest.expectedFailure\n"
                         "    def test_a(self): self.fail('a known defect')\n"
                         "unittest.main()\n")
# Every case skips, and a second summary of the file's own, `Ran 5 tests` and `OK`, is written after the real one.
SKIPS_THEN_FAKE_SUMMARY = ("import sys, unittest\n"
                           "class T(unittest.TestCase):\n"
                           "    @unittest.skip('needs a server')\n"
                           "    def test_a(self): pass\n"
                           "try:\n"
                           "    unittest.main()\n"
                           "finally:\n"
                           "    sys.stderr.write('Ran 5 tests in 0.0s\\n\\nOK\\n')\n")
# The one case skips after it ran a passing case on a result object of its own (as several test files do to plant a defect).
INNER_RESULT_PASSES = ("import unittest\n"
                       "class T(unittest.TestCase):\n"
                       "    def test_a(self):\n"
                       "        class Inner(unittest.TestCase):\n"
                       "            def test_in(self): pass\n"
                       "        result = unittest.TestResult()\n"
                       "        unittest.defaultTestLoader.loadTestsFromTestCase(Inner).run(result)\n"
                       "        self.assertEqual(result.testsRun, 1)\n"
                       "        self.skipTest('no server')\n"
                       "unittest.main()\n")
# A file that runs as python runs it: a module next to it imports, __name__ is __main__, __file__ is its own, argv holds only it.
RUNS_AS_A_SCRIPT = ("import os, sys, unittest\n"
                    "import helper\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_a(self):\n"
                    "        self.assertEqual(helper.VALUE, 1)\n"
                    "        self.assertEqual(os.path.basename(__file__), 'script.py')\n"
                    "        self.assertEqual(len(sys.argv), 1)\n"
                    "if __name__ == '__main__':\n"
                    "    unittest.main()\n")
# A file that prints a unittest summary of its own and quits with os._exit(0), so nothing after it runs.
QUITS_WITH_A_SUMMARY = ("import os, sys\n"
                        "sys.stderr.write('Ran 3 tests in 0.1s\\n\\nOK\\n')\n"
                        "sys.stderr.flush()\n"
                        "os._exit(0)\n")
REAL_CASE_THEN_QUIT = ("import os, sys, unittest\n"
                       "class T(unittest.TestCase):\n"
                       "    def test_a(self): pass\n"
                       "unittest.main(exit=False)\n"
                       "sys.stderr.flush()\n"
                       "os._exit(0)\n")


def case_a_file_in_which_a_case_passed_passes_whatever_else_skipped(m):
    """The count comes from the test result and not from the two numbers of the summary: a class whose setUpClass skips next to a
    case that passed, a case whose one subtest passed and another skipped, a file whose only case is an expected failure, and a
    file that runs as python runs it (a module next to it imports, __name__ is __main__) each pass (#572)."""
    problems = []
    for label, script in (("setUpClass skip next to a passing case", SETUP_CLASS_SKIPS), ("one subtest passes, one skips", ONE_SUBTEST_PASSES),
                          ("an expected failure only", EXPECTED_FAILURE_ONLY)):
        code, text, _ = run_files(m, {"kept.py": script})
        problems += is_exactly(label + ": exit code", code, 0) + is_exactly(label + ": first line", text.splitlines()[0].split(" rc=0 ")[0], "OK   kept.py")
    code, text, _ = run_files(m, {"script.py": RUNS_AS_A_SCRIPT, "helper.py": "VALUE = 1\n"}, positional=["script.py"])
    return problems + is_exactly("a file that runs as a script: exit code", code, 0) + is_exactly(
        "a file that runs as a script: first line", text.splitlines()[0].split(" rc=0 ")[0], "OK   script.py")


def case_a_file_in_which_no_case_passed_fails_whatever_the_summary_reads(m):
    """One case whose every subtest skips (the summary reads OK (skipped=3)), a file that skips every case and then writes a
    `Ran 5 tests` and `OK` of its own after the real summary, and a case that skips after a passing case ran on a result object of
    its own each fail, with a FAIL line that says no case passed (#572)."""
    reason = "no case passed, every case was skipped"
    problems = []
    for label, script, shown in (("every subtest skips", SUBTESTS_ALL_SKIP, "run=1 skipped=3"),
                                 ("a second summary of its own", SKIPS_THEN_FAKE_SUMMARY, "run=5 skipped=0"),
                                 ("a passing case on a result object of its own", INNER_RESULT_PASSES, "run=1 skipped=1")):
        code, text, _ = run_files(m, {"none.py": script})
        problems += is_exactly(label + ": exit code", code, 1) + is_exactly(label + ": first line", verdict(text), f"FAIL none.py rc=0 {shown} {reason}")
    return problems


def case_a_file_that_quits_before_the_runner_counts_fails(m):
    """A file that prints its own `Ran 3 tests` and `OK` and calls os._exit(0) exits 0 with a summary that reads as a pass. The
    runner never writes its count file for it, so the file fails, also when a real case ran before the quit (#572)."""
    problems = []
    reason = "left before the runner counted its cases, so the summary it printed proves nothing"
    code, text, summary = run_files(m, {"quit.py": QUITS_WITH_A_SUMMARY})
    problems += is_exactly("a summary of its own: exit code", code, 1) + is_exactly("a summary of its own: first line", verdict(text), f"FAIL quit.py rc=0 run=3 skipped=0 {reason}")
    problems += [] if f", {reason})" in summary else ["the summary does not name the reason: " + summary[:200]]
    code, text, _ = run_files(m, {"quit.py": REAL_CASE_THEN_QUIT})
    return problems + is_exactly("a real case before the quit: exit code", code, 1) + is_exactly(
        "a real case before the quit: first line", verdict(text), f"FAIL quit.py rc=0 run=1 skipped=0 {reason}")


def case_the_count_file_reads_as_none_unless_it_holds_two_whole_numbers(m):
    """A count file that is missing, empty, not JSON, not an object, or that holds a boolean, a float, a negative number or a missing
    key reads as None, which fails the file. Two whole numbers read as they are (#572)."""
    problems = []
    with tempfile.TemporaryDirectory() as folder:
        path = pathlib.Path(folder) / "counts.json"
        problems += is_exactly("missing file", m.read_case_counts(path), None)
        for label, text in (("empty", ""), ("not JSON", "Ran 3 tests"), ("a list", "[3, 2]"), ("a boolean", '{"started": true, "passed": 1}'),
                            ("a float", '{"started": 3, "passed": 1.5}'), ("a negative number", '{"started": 3, "passed": -1}'),
                            ("a missing key", '{"started": 3}'), ("a string", '{"started": "3", "passed": 3}')):
            path.write_text(text, encoding="utf-8")
            problems += is_exactly(label, m.read_case_counts(path), None)
        path.write_text('{"started": 3, "passed": 2}', encoding="utf-8")
        problems += is_exactly("two whole numbers", m.read_case_counts(path), (3, 2))
        path.write_text('{"started": 0, "passed": 0}', encoding="utf-8")
        problems += is_exactly("zero and zero", m.read_case_counts(path), (0, 0))
    return problems


def case_a_failing_file_prints_fail_exits_one_and_writes_its_last_lines_to_the_summary(m):
    code, text, summary = run_files(m, {"bad.py": "print('first')\nraise SystemExit('second')\n"})
    problems = is_exactly("exit code", code, 1)
    problems += [] if text.startswith("FAIL bad.py rc=1 ") else ["the first line is not the FAIL line: " + text[:60]]
    problems += [] if "second" in summary and "#### FAIL bad.py" in summary else ["the summary does not name the file and its last lines: " + summary]
    return problems


def case_a_failing_file_whose_log_cannot_be_encoded_still_prints_its_log_and_exits_one(m):
    """A Windows runner prints in cp1252, and a failing file's log with a character outside it (U+3164) ended the run on a
    UnicodeEncodeError before the line that names the file. The character prints as a question mark and the run exits one."""
    with tempfile.TemporaryDirectory() as folder:
        root = pathlib.Path(folder)
        script = "print('before " + chr(0x3164) + " after')\nraise SystemExit(3)\n"
        (root / "bad.py").write_text(script, encoding="utf-8")
        raw = io.BytesIO()
        console = io.TextIOWrapper(raw, encoding="cp1252", write_through=True)
        env = {"GITHUB_STEP_SUMMARY": str(root / "summary.md")}
        with mock.patch.object(m, "ROOT", root), mock.patch.dict(os.environ, env), contextlib.redirect_stdout(console):
            code = m.run_command(argparse.Namespace(files=["bad.py"]))
        text = raw.getvalue().decode("cp1252")
    problems = is_exactly("exit code", code, 1)
    return problems + ([] if "before ? after" in text and text.startswith("FAIL bad.py rc=3 ") else ["the log is not printed: " + text[:100]])


def case_a_skipped_file_next_to_a_failing_one_exits_one(m):
    """A file that is never run (test_live.py needs a harness) does not hide the failure of the file next to it."""
    code, text, _ = run_files(m, {"live.py": "raise SystemExit('ran')\n", "bad.py": "raise SystemExit(3)\n"}, SKIPPED={"live.py": "needs a harness"})
    return is_exactly("exit code", code, 1) + is_exactly("first line", text.splitlines()[0], "SKIP live.py (needs a harness)")


def case_a_file_over_the_time_limit_fails(m):
    code, text, _ = run_files(m, {"slow.py": "import time\nprint('start', flush=True)\ntime.sleep(8)\n"}, FILE_TIMEOUT_SECONDS=1)
    return is_exactly("exit code", code, 1) + ([] if "FAIL slow.py rc=TIMEOUT" in text else ["no TIMEOUT line: " + text[:80]])


def case_a_skipped_file_prints_skip_with_its_reason_and_is_not_run(m):
    code, text, _ = run_files(m, {"live.py": "raise SystemExit('ran')\n"}, SKIPPED={"live.py": "needs a harness"})
    return is_exactly("exit code", code, 0) + is_exactly("first line", text.splitlines()[0], "SKIP live.py (needs a harness)")


def case_the_files_run_with_utf8_and_without_the_api_key(m):
    """A test file runs with PYTHONUTF8=1 and without ANTHROPIC_API_KEY, CI_TEST_FILES and CI_TEST_COUNT: the list and the
    count are the run's own, so a test file that runs `run` itself (tools/test_ci_select.py) does not read them."""
    script = ("import os, sys\n"
              "ok = os.environ.get('PYTHONUTF8') == '1' and not {'ANTHROPIC_API_KEY', 'CI_TEST_FILES', 'CI_TEST_COUNT'} & set(os.environ)\n"
              "print('PASS the environment' if ok else 'FAIL the environment')\n"
              "sys.exit(0 if ok else 3)\n")
    env = {"ANTHROPIC_API_KEY": "not-a-key"}
    with mock.patch.dict(os.environ, env):
        os.environ.pop("PYTHONUTF8", None)
        code, text, _ = run_files(m, {"env.py": script}, environ={"CI_TEST_FILES": as_json(["env.py"]), "CI_TEST_COUNT": "1"})
    return is_exactly("exit code", code, 0) + ([] if "rc=0" in text else ["the file saw the wrong environment: " + text[:80]])


CASES = [value for name, value in sorted(globals().items()) if name.startswith("case_")]
CASES_BY_NAME = {case.__name__: case for case in CASES}


def load(source):
    module = types.ModuleType("ci_select_under_test")
    module.__file__ = str(SOURCE)
    sys.modules.setdefault("ci_select_under_test", module)
    exec(compile(source, str(SOURCE), "exec"), module.__dict__)
    return module


FULL = 'if scope == "full":\n        return list(tests), "every file: scope full"'
DOCS_PLAIN = '"/" not in path and path.endswith(".md")'
DOCS = "return " + DOCS_PLAIN + " and path.isprintable() and path == path.strip()"
SELECTOR_CASE = "case_a_change_to_the_selector_on_the_real_tree_is_not_documentation"
ODD_NAME_CASE = "case_a_name_with_a_trailing_space_or_a_newline_is_not_documentation_and_runs_every_file"
STALE_CASE = "case_a_file_over_twice_its_weight_and_60_seconds_writes_a_stale_weight_line_to_the_summary_and_never_fails_the_run"
WEIGHT_CASE = "case_a_weight_that_is_not_a_positive_number_fails_the_plan_naming_the_file_and_key"
SILENT_CASE = "case_a_unittest_file_whose_cases_never_ran_or_whose_failure_exits_zero_fails"
WINDOWS_RETURN = 'return [] if windows == "no" else [f for f in chosen if f in WINDOWS_SET]'
FIND = 'if ".git" not in rel.parts)'
FIND_HEAD = 'as posix paths from the root, as lab-suite.py found them."""\n'
SETTINGS = 'return scope or "changed", windows or "auto"'
PUSH = 'if event == "push":\n        return "changed", "auto"'
PUSH_BASE = 'if event == "push" and ref_name == "main":'
TOTAL_END = "return 1 if failed else 0\n\n\ndef check_problems"
EVERY_FILE_CASE = "case_any_change_that_is_not_top_level_documentation_runs_every_file"
DOCS_CASE = "case_a_change_that_is_only_top_level_documentation_runs_no_test_file"
TREE_CASE = "case_find_test_files_finds_every_test_file_of_the_tree"
NAME_CASE = "case_a_file_that_looks_like_a_test_by_another_name_fails_the_plan_and_the_plan_names_it"
NAME_CLEAN_CASE = "case_the_one_rule_is_test_star_py_and_a_folder_is_never_a_test_file_or_a_refusal"
ALL_SKIP_CASE = "case_a_file_whose_every_case_was_skipped_fails_unless_it_is_allowed_on_this_system"
PASS_CASE = "case_a_file_in_which_a_case_passed_passes_whatever_else_skipped"
NO_PASS_CASE = "case_a_file_in_which_no_case_passed_fails_whatever_the_summary_reads"
QUIT_CASE = "case_a_file_that_quits_before_the_runner_counts_fails"
COUNT_READ_CASE = "case_the_count_file_reads_as_none_unless_it_holds_two_whole_numbers"
ENDING_CASE = "case_a_test_name_with_another_ending_or_a_broken_link_or_a_link_fails_the_plan_and_the_plan_names_it"
PLANT_SELF_TEST_CASE = "case_the_plant_tool_self_test_runs_for_a_change_in_its_folder_and_in_the_full_scope_and_not_for_top_level_documentation"
STEP_CASE = "case_the_step_that_runs_the_cases_of_the_selector_prints_its_reason_and_reads_stderr_alone"
WINDOWS_PIN = "case_the_windows_set_of_the_tree_is_pinned"
CI_OK_JOB = "case_ci_ok_names_a_job_the_plan_asked_for_that_did_not_succeed"
CI_OK_COUNT = "case_ci_ok_fails_when_a_change_selected_no_file_or_the_count_is_missing"
RUN_CASE = "case_a_failing_file_prints_fail_exits_one_and_writes_its_last_lines_to_the_summary"
MERGE_BASE = "case_the_changes_are_counted_from_the_commit_before_a_push_to_main_and_from_main_otherwise"
DRAFT_CASE = "case_a_draft_pull_request_runs_linux_only_and_a_ready_one_adds_the_windows_files"
MOVE_CASE = "case_a_move_out_of_a_folder_and_a_delete_count_their_old_paths_and_run_every_file"
SETTINGS_CASE = "case_the_schedule_runs_full_with_windows_and_a_manual_run_takes_its_inputs"
PYTHONS_CASE = "case_four_pythons_run_on_the_schedule_and_a_manual_full_run_3_13_on_a_push_and_3_10_on_every_pull_request_event"
PYTHONS_FOR_CASE = "case_pythons_for_gives_3_10_to_every_pull_request_event_3_13_to_a_push_and_four_to_the_schedule_and_a_manual_full_run"
SHARD_CAP_CASE = "case_a_run_of_one_python_has_up_to_8_linux_shards_and_a_run_of_several_up_to_5"
PLANT_READS_CASE = "case_a_pull_request_that_changes_a_path_the_plant_files_read_or_import_selects_them_and_a_near_miss_does_not"
REQUIREMENTS_CASE = "case_a_pull_request_that_changes_a_langgraph_requirements_file_runs_3_10_and_3_13_and_any_other_change_runs_3_10"
PLANT_CASE = "case_a_pull_request_that_changes_a_file_under_engines_windmill_selects_the_plant_files_and_any_other_change_does_not"
MERGE_RUN_CASE = "case_every_file_a_pull_request_skips_is_still_selected_on_a_push_a_manual_run_and_the_schedule"
GATE_SKIPS_CASE = "case_a_run_that_is_not_a_pull_request_never_skips_and_gate_skips_says_why_for_one_that_does"
RESTART_CASE = "case_the_restart_output_is_true_for_a_change_to_the_events_reader_or_the_workflow_and_for_every_run_but_a_pull_request"
SELECTOR_SHARD_CASE = "case_the_selector_cases_run_in_the_plan_job_and_in_no_shard_while_find_test_files_still_lists_them"
SUMMARY_CASE = "case_a_run_of_the_plan_names_what_the_run_skips_in_the_job_summary"
EXPECTED_CASE = "case_a_run_fails_before_any_file_when_the_python_is_not_the_expected_one"
PYTHONS_DRAFT_CASE = "case_a_draft_pull_request_gives_python_3_10_alone_on_linux_and_no_windows_job"
CI_OK_PYTHON = "case_ci_ok_names_a_python_job_that_is_missing_or_did_not_succeed"
COUNT_CASE = "case_run_fails_when_the_count_beside_the_list_is_not_the_files_on_its_total_line"
COUNT_REFUSED_CASE = "case_run_refuses_a_count_that_is_missing_or_not_a_whole_number_and_runs_no_file"
PLAN_COUNT_CASE = "case_the_plan_writes_a_count_beside_each_file_list_it_hands_a_job"
SCRIPT_CASE = "case_a_script_file_that_ran_no_case_fails_and_one_that_ran_a_case_passes"
ENV_CASE = "case_the_files_run_with_utf8_and_without_the_api_key"

# (name, the text it replaces, the text that goes in, the case that must fail)
PLANTS = [
    ("a log the console cannot encode ends the run", 'sys.stdout.reconfigure(errors="replace")', "pass",
     "case_a_failing_file_whose_log_cannot_be_encoded_still_prints_its_log_and_exits_one"),
    ("a code change selects no file", 'return list(tests), f"every file: {len(code)}',
     'return [], f"every file: {len(code)}', EVERY_FILE_CASE),
    ("a change in the plant tool's folder selects no plant self-test", "code = [path for path in changed if not is_documentation(path)]",
     'code = [path for path in changed if not is_documentation(path) and not path.startswith("components/overnight-events-reader/")]',
     PLANT_SELF_TEST_CASE),
    ("scope full leaves out the plant self-test", 'return list(tests), "every file: scope full"',
     'return [t for t in tests if "plant" not in t], "every file: scope full"', PLANT_SELF_TEST_CASE),
    ("top-level documentation runs the plant self-test", 'return [], "no test file: only documentation changed" if changed',
     'return [t for t in tests if "plant" in t], "no test file: only documentation changed" if changed', PLANT_SELF_TEST_CASE),
    ("scope full follows the changed paths", FULL, 'if False:\n        return list(tests), "every file: scope full"', "case_full_scope_runs_every_file"),
    ("the schedule runs the changed folders only", 'return "full", "yes"', 'return "changed", "auto"', SETTINGS_CASE),
    ("a manual run with no scope runs every file", SETTINGS, 'return scope or "full", windows or "auto"', SETTINGS_CASE),
    ("a manual run with no windows input runs Windows", SETTINGS, 'return scope or "changed", windows or "yes"', SETTINGS_CASE),
    ("an unreadable change selects nothing", 'if changed is None:\n        return list(tests), "every file: the changed paths could not be read"',
     'if changed is None:\n        return [], "no"', "case_an_unreadable_change_runs_every_file"),
    ("a top-level .md file is not documentation", DOCS, "return False", DOCS_CASE),
    ("a .md file in a folder is documentation", DOCS, 'return path.endswith(".md")', EVERY_FILE_CASE),
    ("a change under tools/ is documentation", DOCS, "return " + DOCS_PLAIN + ' or path.startswith("tools/")', SELECTOR_CASE),
    ("a name with a newline is documentation", " and path.isprintable()", "", ODD_NAME_CASE),
    ("a name with a trailing space is documentation", " and path == path.strip()", "", ODD_NAME_CASE),
    ("git is asked for paths separated by newlines", '"git", "diff", "-z", ', '"git", "diff", ', ODD_NAME_CASE),
    ("the paths are read by line and stripped", 'out.stdout.decode("utf-8", "replace").split("\\0") if path]',
     'out.stdout.decode("utf-8", "replace").splitlines() if path.strip()]', ODD_NAME_CASE),
    ("a negative weight is accepted", " or value <= 0:", ":", WEIGHT_CASE),
    ("a zero weight is accepted", " or value <= 0:", " or value < 0:", WEIGHT_CASE),
    ("a NaN weight is accepted", " or not math.isfinite(value)", "", WEIGHT_CASE),
    ("a boolean weight is accepted", "isinstance(value, bool) or not isinstance(value, (int, float))", "not isinstance(value, (int, float))", WEIGHT_CASE),
    ("the plan reads the weights without checking them", "weights = load_weights()",
     'weights = json.loads(WEIGHTS_FILE.read_text(encoding="utf-8"))', WEIGHT_CASE),
    ("a file over twice its weight writes no stale weight line", "        if stale:\n            try:\n                write_summary(stale)",
     "        if False:\n            try:\n                write_summary(stale)", STALE_CASE),
    ("a stale weight line that cannot be written stops the run", "            except OSError:\n                # A summary file", "            except ZeroDivisionError:\n                # A summary file", STALE_CASE),
    ("a stale weight line in a summary whose folder is gone stops the run (only PermissionError is caught)",
     "            except OSError:\n                # A summary file", "            except PermissionError:\n                # A summary file", STALE_CASE),
    ("a stale weight line that cannot be written is lost", "                print(stale, flush=True)\n", "                pass\n", STALE_CASE),
    ("a file at exactly twice its weight is stale", "seconds <= STALE_WEIGHT_FACTOR * weight", "seconds < STALE_WEIGHT_FACTOR * weight", STALE_CASE),
    ("a file under 60 s is stale", "seconds < STALE_WEIGHT_MIN_SECONDS", "seconds < 0", STALE_CASE),
    ("a file that is not in the weights is never stale", 'weight = weights["seconds"].get(rel, weights["default_seconds"])',
     'weight = weights["seconds"].get(rel, 10 ** 6)', STALE_CASE),
    ("a stale weight fails the run", "write_summary(stale)", "write_summary(stale)\n                failed += 1", STALE_CASE),
    ("weights that cannot be read stop the run", "    except (OSError, ValueError):\n        weights = None", "    except OSError:\n        weights = None",
     STALE_CASE),
    ("a file that prints a FAILED summary at exit 0 passes", "if any(UNITTEST_FAILED.match(line.strip()) for line in lines):", "if False:",
     SILENT_CASE),
    ("a unittest file that printed no Ran line passes", "if UNITTEST_IMPORT.search(source) and not any(", "if False and not any(", SILENT_CASE),
    ("only a file that ran no case fails when it exits 0", "reason = file_problem(rel, rc, lines, no_case, case_counts)",
     'reason = "ran no case" if no_case else ""', SILENT_CASE),
    ("a file in which no case passed passes", "case_counts[0] > 0 and case_counts[1] == 0 and not skips_all_allowed(rel)",
     "case_counts[0] > 0 and False and not skips_all_allowed(rel)", NO_PASS_CASE),
    ("a file with some cases skipped fails", "case_counts[1] == 0 and not skips_all_allowed(rel)", "case_counts[1] < case_counts[0] and not skips_all_allowed(rel)",
     ALL_SKIP_CASE),
    ("a file that quit before the count passes", "    if case_counts is None:\n        return \"left before the runner counted its cases, so the summary it printed proves nothing\"\n",
     "", QUIT_CASE),
    ("a missing count file reads as two cases passed", "    except (OSError, ValueError):\n        return None", "    except (OSError, ValueError):\n        return (1, 1)",
     QUIT_CASE),
    ("the runner is not used", "[sys.executable, str(CASE_RUNNER), str(count_file), rel]", "[sys.executable, rel]", PASS_CASE),
    ("a count file that is not an object is read", "    if not isinstance(data, dict):\n        return None\n", "", COUNT_READ_CASE),
    ("a boolean count is read", "isinstance(value, bool) or not isinstance(value, int)", "not isinstance(value, int)", COUNT_READ_CASE),
    ("a float count is read", "or not isinstance(value, int) or value < 0", "or value < 0", COUNT_READ_CASE),
    ("a negative count is read", "not isinstance(value, int) or value < 0:", "not isinstance(value, int):", COUNT_READ_CASE),
    ("the list of files allowed to skip all is ignored", "    return entry is not None and entry[0] == platform.system()", "    return False", ALL_SKIP_CASE),
    ("a file may skip every case on any system", "    return entry is not None and entry[0] == platform.system()", "    return entry is not None", ALL_SKIP_CASE),
    ("every file may skip every case", "    return entry is not None and entry[0] == platform.system()", "    return True", ALL_SKIP_CASE),
    ("a folder named test_x.py is a test file", "rglob(TEST_NAME) if p.is_file())", "rglob(TEST_NAME))", NAME_CLEAN_CASE),
    ("a folder named like a test is refused", "        for name in names:\n", "        for name in names + dirs:\n", NAME_CLEAN_CASE),
    ("the .git folder is read for test names", 'dirs[:] = [d for d in dirs if d != ".git"]', "dirs[:] = list(dirs)", NAME_CLEAN_CASE),
    ("a file of NOT_TESTS is refused", " and rel not in NOT_TESTS", "", NAME_CLEAN_CASE),
    ("a test file with a wrong name passes the plan", "    if unpicked:\n        return 1", "    if False:\n        return 1", NAME_CASE),
    ("a test file with a wrong name is not named", "    for rel in unpicked:\n", "    for rel in []:\n", NAME_CASE),
    ("a name in another case is not refused", r'.*[_-]tests?)\.py", re.IGNORECASE)', r'.*[_-]tests?)\.py", 0)', NAME_CASE),
    ("test.py and tests.py are not refused", "tests?(?:[_-].*)?|", "tests?[_-].*|", NAME_CASE),
    ("tests_x.py is not refused", "tests?(?:[_-].*)?|", "test(?:[_-].*)?|", NAME_CASE),
    ("test-x.py is not refused", "tests?(?:[_-].*)?|", "tests?(?:_.*)?|", NAME_CASE),
    ("x_tests.py is not refused", r".*[_-]tests?)\.py", r".*[_-]test)\.py", NAME_CASE),
    ("x-test.py is not refused", r".*[_-]tests?)\.py", r".*_tests?)\.py", NAME_CASE),
    ("testing_utils.py is refused", "tests?(?:[_-].*)?|", "tests?.*|", NAME_CLEAN_CASE),
    ("latest.py is refused", r".*[_-]tests?)\.py", r".*tests?)\.py", NAME_CLEAN_CASE),
    ("test_x.pyw is not refused", r"\.(?:pyw|py\..*)", r"\.(?:py\..*)", ENDING_CASE),
    ("test_x.py.bak is not refused", r"\.(?:pyw|py\..*)", r"\.(?:pyw)", ENDING_CASE),
    ("an ending in another case is not refused", r'\.(?:pyw|py\..*)", re.IGNORECASE)', r'\.(?:pyw|py\..*)", 0)', ENDING_CASE),
    ("a trailing space is part of the name", "    stem = name.rstrip()", "    stem = name", ENDING_CASE),
    ("a broken link named test_*.py is picked up", "fnmatch.fnmatchcase(name, TEST_NAME) and path.is_file()", "fnmatch.fnmatchcase(name, TEST_NAME)", ENDING_CASE),
    ("a broken link is told to be renamed", " and not (ROOT / rel).is_file():", " and False:", ENDING_CASE),
    ("a file that is picked up is refused", "looks_like_test(name) and not picked and", "looks_like_test(name) and", NAME_CLEAN_CASE),
    ("NOT_TESTS is empty", '    "components/fix-test/fix_test.py": "the program that components/fix-test/test_fix_test.py tests",\n', "",
     "case_every_entry_of_not_tests_and_all_skip_allowed_is_real_and_gives_its_reason"),
    ("documentation next to code is ignored with the code", "code = [path for path in changed if not is_documentation(path)]",
     "code = [path for path in changed if is_documentation(path)]", EVERY_FILE_CASE),
    ("a documentation-only change runs every file", "    if not code:\n        return [],", "    if False:\n        return [],", DOCS_CASE),
    ("the plan does not say a change is documentation", '"docs_only": only_documentation(changed, scope),', '"docs_only": False,', DOCS_CASE),
    ("auto runs no Windows file", WINDOWS_RETURN, 'return [] if windows != "yes" else [f for f in chosen if f in WINDOWS_SET]',
     "case_windows_auto_and_yes_run_the_whole_windows_set_for_any_code_change"),
    ("no still runs the Windows files", WINDOWS_RETURN, "return [f for f in chosen if f in WINDOWS_SET]", "case_windows_no_runs_no_windows_file"),
    ("a documentation-only change runs the Windows set", WINDOWS_RETURN, "return [f for f in WINDOWS_SET]", "case_windows_runs_no_file_for_documentation_only"),
    ("WINDOWS_SET loses test_wait.py", '    "engines/langgraph/tests/test_wait.py",\n', "", WINDOWS_PIN),
    ("WINDOWS_SET loses test_run_alarm.py", '    "engines/sql-agent/tests/test_run_alarm.py",\n', "", WINDOWS_PIN),
    ("WINDOWS_SET loses test_ledger_step.py", '    "engines/morning-check/tests/test_ledger_step.py",\n', "", WINDOWS_PIN),
    ("WINDOWS_SET loses test_ledger_step.py, a file with a Windows-only skip", '    "engines/morning-check/tests/test_ledger_step.py",\n', "",
     "case_every_test_file_with_a_windows_only_skip_is_in_the_windows_set"),
    ("WINDOWS_SET loses test_run_alarm.py, a file with a Windows-only skip", '    "engines/sql-agent/tests/test_run_alarm.py",\n', "",
     "case_every_test_file_with_a_windows_only_skip_is_in_the_windows_set"),
    ("WINDOWS_SET loses the third plants file of the flow test", '    "engines/windmill/tests/test_morning_check_flow_push_plants_3.py",\n', "",
     "case_every_file_of_the_windmill_flow_test_is_in_the_windows_set"),
    ("the packer puts every file into one shard", "    shards = [[0, []] for _ in range(count)]\n", "    shards = [[0, []]]\n",
     "case_the_two_slowest_files_are_not_packed_into_one_linux_shard_by_the_weights_of_the_tree"),
    ("WINDOWS_SET loses the first file of the flow test", '    "engines/windmill/tests/test_morning_check_flow.py",\n', "",
     "case_every_file_of_the_windmill_flow_test_is_in_the_windows_set"),
    ("WINDOWS_SET names a file that does not exist", '    "components/missed-run-alarm/test_alarm.py",\n',
     '    "components/missed-run-alarm/test_alarms.py",\n', "case_every_file_the_sets_name_exists_and_is_a_test_file_of_the_tree"),
    ("SQL_FILES names a file that does not exist", '"components/run-ledger/test_race.py")', '"components/run-ledger/test_races.py")',
     "case_every_file_the_sets_name_exists_and_is_a_test_file_of_the_tree"),
    ("find_test_files skips every tests folder", FIND, 'if ".git" not in rel.parts and "tests" not in rel.parts)', TREE_CASE),
    ("find_test_files finds only component files", FIND, 'if ".git" not in rel.parts and rel.parts[0] == "components")', TREE_CASE),
    ("find_test_files finds no file", FIND_HEAD, FIND_HEAD + "    return []\n", TREE_CASE),
    ("find_test_files finds no file, and ci-ok must say so", FIND_HEAD, FIND_HEAD + "    return []\n",
     "case_the_plan_of_a_code_change_on_the_tree_selects_every_file_and_passes_ci_ok"),
    ("the plan does not count the selected files", 'write_output("selected", str(len(plan["selected"])))', 'write_output("selected", "")',
     "case_the_plan_outputs_start_one_job_for_a_small_run"),
    ("the plan job runs a selection with Windows files", " and not on_windows", "", "case_a_run_with_windows_files_is_not_inline"),
    ("the plan job runs a selection with a server file", " and not sql else", " else", "case_a_run_with_a_server_file_is_not_inline"),
    ("the plan job runs the first of several shards", "len(linux_shards) == 1 and ", "", "case_a_run_that_needs_more_than_one_shard_is_not_inline"),
    ("an inline run also starts the Linux job", "[] if inline else linux_shards", "linux_shards", "case_a_small_linux_run_is_run_inside_the_plan_job"),
    ("the inline run is not announced", 'write_output("inline_run", "true" if plan["inline"] else "false")', 'write_output("inline_run", "false")',
     "case_the_plan_outputs_start_one_job_for_a_small_run"),
    ("the inline files are not written", 'write_output("inline_files", file_list_json(plan["inline"]))', 'write_output("inline_files", "")',
     "case_the_plan_outputs_start_one_job_for_a_small_run"),
    ("the inline files are written as words", 'write_output("inline_files", file_list_json(plan["inline"]))', 'write_output("inline_files", " ".join(plan["inline"]))',
     "case_the_plan_outputs_start_one_job_for_a_small_run"),
    ("the sql files are written as words", 'write_output("sql", file_list_json(plan["sql"]))', 'write_output("sql", " ".join(plan["sql"]))',
     "case_the_schedule_plan_starts_the_linux_windows_and_sql_jobs"),
    ("the shard files are written as words", '"files": file_list_json(files)', '"files": " ".join(files)',
     "case_every_file_a_pull_request_skips_is_still_selected_on_a_push_a_manual_run_and_the_schedule"),
    ("the inline run never installs LangGraph", 'write_output("inline_pip", "true" if any(needs_langgraph(f) for f in plan["inline"]) else "false")',
     'write_output("inline_pip", "false")', "case_the_plan_outputs_start_one_job_for_a_small_run"),
    ("a docs-only plan starts the Linux job", 'return [], "no test file: only documentation changed" if changed',
     'return list(tests), "no test file: only documentation changed" if changed', "case_the_plan_outputs_of_a_docs_only_run_start_no_job"),
    ("a draft pull request has Windows files", 'return "changed", "no" if draft else "auto"', 'return "changed", "auto"', DRAFT_CASE),
    ("a pull request that is not a draft has no Windows files", 'return "changed", "no" if draft else "auto"', 'return "changed", "no"', DRAFT_CASE),
    ("a push runs every file", PUSH, 'if event == "push":\n        return "full", "yes"',
     "case_a_push_to_main_or_to_a_train_branch_runs_the_changed_scope_with_windows"),
    ("a push has no Windows files", PUSH, 'if event == "push":\n        return "changed", "no"',
     "case_a_push_to_main_or_to_a_train_branch_runs_the_changed_scope_with_windows"),
    ("a push to main is counted from main", PUSH_BASE, "if False:", MERGE_BASE),
    ("a train branch is counted from the commit before the push", PUSH_BASE, 'if event == "push":', MERGE_BASE),
    ("a pull request is counted from main", 'if event == "pull_request" and base_ref:', "if False:", MERGE_BASE),
    ("the plan ignores the base of the event", "args.base or base_for(args.event, args.ref_name, args.before, args.base_ref)", 'args.base or "origin/main"',
     MERGE_BASE),
    ("the plan ignores that a pull request is a draft", "args.windows, draft)", "args.windows, False)", DRAFT_CASE),
    ("a ready_for_review run runs two Pythons", "    return OLDEST_PYTHONS\n\n\ndef shard_cap",
     '    if event == "pull_request" and action == "ready_for_review":\n        return ("3.10", "3.13")\n    return OLDEST_PYTHONS\n\n\ndef shard_cap',
     PYTHONS_CASE),
    ("a ready_for_review run runs two Pythons, and the direct case sees it", "    return OLDEST_PYTHONS\n\n\ndef shard_cap",
     '    if event == "pull_request" and action == "ready_for_review":\n        return ("3.10", "3.13")\n    return OLDEST_PYTHONS\n\n\ndef shard_cap',
     PYTHONS_FOR_CASE),
    ("every pull request run runs two Pythons", "    return OLDEST_PYTHONS\n\n\ndef shard_cap",
     '    if event == "pull_request":\n        return ("3.10", "3.13")\n    return OLDEST_PYTHONS\n\n\ndef shard_cap', PYTHONS_DRAFT_CASE),
    ("a push to main runs four Pythons", 'if event == "schedule" or (event == "workflow_dispatch"', 'if event in ("push", "schedule") or (event == "workflow_dispatch"',
     PYTHONS_CASE),
    ("a push to main runs the oldest Python", "    if event == \"push\":\n        return NEWEST_PYTHONS", "    if event == \"push\":\n        return OLDEST_PYTHONS",
     PYTHONS_FOR_CASE),
    ("a push to main runs 3.12", 'NEWEST_PYTHONS = ("3.13",)', 'NEWEST_PYTHONS = ("3.12",)', PYTHONS_CASE),
    ("the schedule runs one Python", 'if event == "schedule" or (event == "workflow_dispatch"', 'if event == "never" or (event == "workflow_dispatch"',
     PYTHONS_CASE),
    ("a run of one Python has the cap of several", "return MAX_SHARDS_ONE_PYTHON if len(tuple(pythons)) == 1 else MAX_SHARDS", "return MAX_SHARDS",
     SHARD_CAP_CASE),
    ("a run of several Pythons has the cap of one", "return MAX_SHARDS_ONE_PYTHON if len(tuple(pythons)) == 1 else MAX_SHARDS",
     "return MAX_SHARDS_ONE_PYTHON", SHARD_CAP_CASE),
    ("the plan packs the shards with the old cap", "max_shards=shard_cap(linux_pythons))", "max_shards=MAX_SHARDS)", SHARD_CAP_CASE),
    ("a pull request runs the plant files", 'if not any(reads_plant_input(path) for path in changed):', "if False:", PLANT_CASE),
    ("a pull request skips the plant files for a change under engines/windmill", 'if not any(reads_plant_input(path) for path in changed):',
     "if True:", PLANT_CASE),
    ("the plant gate ignores what the plants read", ' or any(path.startswith(i) if i.endswith("/") else path == i for i in PLANT_INPUTS)', "",
     PLANT_READS_CASE),
    ("the plant gate matches a folder of what the plants read by its name only", 'path.startswith(i) if i.endswith("/") else path == i',
     "path.startswith(i.rstrip('/'))", PLANT_READS_CASE),
    ("a requirements change runs one Python", 'if event == "pull_request" and requirements_changed(changed):', "if False:", REQUIREMENTS_CASE),
    ("every pull request runs both Pythons", 'if event == "pull_request" and requirements_changed(changed):', 'if event == "pull_request":',
     REQUIREMENTS_CASE),
    ("a push runs both Pythons for a requirements change", 'if event == "push":\n        return NEWEST_PYTHONS',
     'if event == "push":\n        return REQUIREMENTS_PYTHONS if requirements_changed(changed) else NEWEST_PYTHONS', REQUIREMENTS_CASE),
    ("the plan gives pythons_for no changed paths", "pythons_for(args.event, args.action, scope if widened else args.scope, changed)",
     "pythons_for(args.event, args.action, args.scope)", REQUIREMENTS_CASE),
    ("the py310 requirements file does not count", "REQUIREMENTS_FILES = (REQUIREMENTS_PY310, REQUIREMENTS_OTHER)",
     "REQUIREMENTS_FILES = (REQUIREMENTS_OTHER,)", REQUIREMENTS_CASE),
    ("the summary never says 3.13 is skipped", '    if skips["newest_python"] and NEWEST_PYTHONS[0] not in linux_pythons:', "    if False:",
     SUMMARY_CASE),
    ("the plant gate reads a folder named like engines/windmill", "WINDMILL_FOLDER = \"engines/windmill/\"", "WINDMILL_FOLDER = \"engines/windmill\"", PLANT_CASE),
    ("the plant files are never taken out of a pull request", "        chosen = [f for f in chosen if f not in WINDMILL_PLANT_FILES]", "        pass",
     PLANT_CASE),
    ("the merge run skips the plant files", "if not pull_request or scope == \"full\" or changed is None:", "if scope == \"full\" or changed is None:",
     MERGE_RUN_CASE),
    ("a change that could not be read skips on a pull request", "if not pull_request or scope == \"full\" or changed is None:",
     "if not pull_request or scope == \"full\":", MERGE_RUN_CASE),
    ("scope full skips on a pull request", "if not pull_request or scope == \"full\" or changed is None:", "if not pull_request or changed is None:",
     GATE_SKIPS_CASE),
    ("a pull request never runs the restart test", 'if not any(path.startswith(SQL_RESTART_FOLDER) or path == SQL_RESTART_WORKFLOW for path in changed):',
     "if True:", RESTART_CASE),
    ("a pull request always runs the restart test", 'if not any(path.startswith(SQL_RESTART_FOLDER) or path == SQL_RESTART_WORKFLOW for path in changed):',
     "if False:", RESTART_CASE),
    ("a change to the workflow does not run the restart test", " or path == SQL_RESTART_WORKFLOW for path in changed):", " for path in changed):",
     RESTART_CASE),
    ("the plan never writes the restart output", 'write_output("sql_restart", "true" if plan["sql_restart"] else "false")',
     'write_output("sql_restart", "true")', RESTART_CASE),
    ("the plan job does not take the selector cases out of the shards", "tests = shardable_test_files(found)", "tests = found",
     SELECTOR_SHARD_CASE),
    ("find_test_files leaves out the selector cases", FIND_HEAD, FIND_HEAD + "    return [f for f in find_test_files_all(root) if f not in NOT_SHARDED]\n\n\ndef find_test_files_all(root=ROOT):\n",
     SELECTOR_SHARD_CASE),
    ("the summary never says what is skipped", 'lines += ["skipped on this run: " + text for text in plan["skipped"]] or ["skipped on this run: nothing"]',
     "pass", SUMMARY_CASE),
    ("a manual full run runs one Python", '(event == "workflow_dispatch" and scope == "full")', "False", PYTHONS_CASE),
    ("every manual run runs four Pythons", '(event == "workflow_dispatch" and scope == "full")', 'event == "workflow_dispatch"', PYTHONS_CASE),
    ("a push to a pull request runs four Pythons", "return OLDEST_PYTHONS", 'return LINUX_PYTHONS if event == "pull_request" else OLDEST_PYTHONS',
     PYTHONS_CASE),
    ("the plan ignores the scope of a manual run", "pythons_for(args.event, args.action, scope if widened else args.scope, changed)", 'pythons_for(args.event, args.action, "", changed)', PYTHONS_CASE),
    ("a push to main runs both Windows Pythons", "return WINDOWS_PUSH_PYTHONS if event in (\"push\", \"pull_request\") else WINDOWS_PYTHONS",
     "return WINDOWS_PYTHONS", PYTHONS_CASE),
    ("a ready pull request runs both Windows Pythons", "return WINDOWS_PUSH_PYTHONS if event in (\"push\", \"pull_request\") else WINDOWS_PYTHONS",
     "return WINDOWS_PUSH_PYTHONS if event == \"push\" else WINDOWS_PYTHONS", PYTHONS_CASE),
    ("a ready pull request runs both Windows Pythons, and the direct case sees it",
     "return WINDOWS_PUSH_PYTHONS if event in (\"push\", \"pull_request\") else WINDOWS_PYTHONS",
     "return WINDOWS_PUSH_PYTHONS if event == \"push\" else WINDOWS_PYTHONS", PYTHONS_FOR_CASE),
    ("the schedule runs the newest Windows Python only", "return WINDOWS_PUSH_PYTHONS if event in (\"push\", \"pull_request\") else WINDOWS_PYTHONS",
     "return WINDOWS_PUSH_PYTHONS if event in (\"push\", \"pull_request\", \"schedule\") else WINDOWS_PYTHONS", PYTHONS_CASE),
    ("the plan gives Windows the Pythons of no event", "\"windows\": windows_pythons_for(args.event)}", "\"windows\": WINDOWS_PYTHONS}", PYTHONS_CASE),
    ("a run on another Python runs its files", '    if expected and f"{sys.version_info[0]}.{sys.version_info[1]}" != expected:', "    if False:", EXPECTED_CASE),
    ("the expected Python is compared by its major only", 'f"{sys.version_info[0]}.{sys.version_info[1]}" != expected', 'str(sys.version_info[0]) != expected[:1]',
     EXPECTED_CASE),
    ("Linux runs 3.10 and 3.13 only", 'LINUX_PYTHONS = ("3.10", "3.11", "3.12", "3.13")', 'LINUX_PYTHONS = ("3.10", "3.13")', PYTHONS_CASE),
    ("Windows runs 3.13 only", 'WINDOWS_PYTHONS = ("3.10", "3.13")', 'WINDOWS_PYTHONS = ("3.13",)', PYTHONS_CASE),
    ("Windows runs all four Pythons", 'WINDOWS_PYTHONS = ("3.10", "3.13")', 'WINDOWS_PYTHONS = ("3.10", "3.11", "3.12", "3.13")', PYTHONS_CASE),
    ("the plan job runs a run of four Pythons itself", " and tuple(linux_pythons) == OLDEST_PYTHONS", "", PYTHONS_CASE),
    ("the plan uses the draft Pythons for every run", "pythons = {\"linux\": linux_pythons,", "pythons = {\"linux\": OLDEST_PYTHONS,", PYTHONS_CASE),
    ("the job name does not show its Python", 'f"{prefix}-{i} py{python}"', 'f"{prefix}-{i}"', PYTHONS_CASE),
    ("a matrix entry has no Python", '"python": python, "requirements"', '"python": "3.10", "requirements"', PYTHONS_CASE),
    ("3.10 installs the other requirements file", 'return REQUIREMENTS_PY310 if python == "3.10" else REQUIREMENTS_OTHER',
     "return REQUIREMENTS_OTHER", PYTHONS_CASE),
    ("3.13 installs the 3.10 requirements file", 'return REQUIREMENTS_PY310 if python == "3.10" else REQUIREMENTS_OTHER',
     "return REQUIREMENTS_PY310", PYTHONS_CASE),
    ("the plan names no jobs", 'write_output(os_name + "_jobs", json.dumps([job["name"] for job in jobs["include"]], separators=(",", ":")))',
     'write_output(os_name + "_jobs", "[]")', PYTHONS_CASE),
    ("ci-ok does not look for the jobs of a Python", "                for job in names:\n                    if job not in finished:",
     "                for job in []:\n                    if job not in finished:", CI_OK_PYTHON),
    ("ci-ok accepts a Python job that is not in the run", "                    if job not in finished:", "                    if False:", CI_OK_PYTHON),
    ("ci-ok accepts a Python job that did not succeed", "                    elif finished[job] != \"success\":",
     "                    elif finished[job] == \"failure\":", CI_OK_PYTHON),
    ("ci-ok accepts jobs it could not read", "            elif names and finished is None:", "            elif False:", CI_OK_PYTHON),
    ("ci-ok accepts a plan that named no job", "            elif asked == \"true\" and not names:", "            elif False:", CI_OK_PYTHON),
    ("ci-ok accepts a list of jobs it cannot read", "            if names is None:", "            if False:", CI_OK_PYTHON),
    ("the check command ignores the jobs file", "read_finished_jobs(args.jobs_file))", "{})", CI_OK_PYTHON),
    ("ci-ok skips the no-name rule for Windows", '            elif asked == "true" and not names:', '            elif asked == "true" and not names and name == "linux":',
     CI_OK_PYTHON),
    ("a duplicate job name keeps the last line", '                if (name, attempt) in seen and seen[(name, attempt)] != job["conclusion"]:\n                    return None\n', "", CI_OK_PYTHON),
    ("a duplicate is refused only beside the entry now standing", "                if (name, attempt) in seen and", "                if name in finished and attempts[name] == attempt and",
     CI_OK_PYTHON),
    ("a duplicate with one conclusion is refused", ' and seen[(name, attempt)] != job["conclusion"]:', ":", CI_OK_PYTHON),
    ("a duplicate is refused only when the first entry failed", ' and seen[(name, attempt)] != job["conclusion"]:',
     ' and seen[(name, attempt)] != job["conclusion"] and "failure" in (seen[(name, attempt)], job["conclusion"]):', CI_OK_PYTHON),    ("an entry with no run_attempt is attempt 0", 'job.get("run_attempt", 1)', 'job.get("run_attempt", 0)', CI_OK_PYTHON),
    ("an entry with no run_attempt is the highest attempt", 'job.get("run_attempt", 1)', 'job.get("run_attempt", 10**9)', CI_OK_PYTHON),
    ("a later attempt does not replace an earlier one", "                if name not in finished or attempt > attempts[name]:", "                if name not in finished:",
     CI_OK_PYTHON),
    ("the last entry of a name decides, whatever its attempt", "                if name not in finished or attempt > attempts[name]:", "                if True:",
     CI_OK_PYTHON),
    ("ci-ok skips the name check when the run has no job", "            elif names:\n                for job in names:", "            elif names and finished:\n                for job in names:",
     CI_OK_PYTHON),
    ("an empty jobs file reads as a run with no jobs", "return finished if pages else None", "return finished", CI_OK_PYTHON),
    ("the jobs file reader stops after the first page", "            pages += 1\n", "            pages += 1\n            index = len(text)\n", CI_OK_PYTHON),
    ("the jobs file reads a failed job as succeeded", 'finished[name] = job["conclusion"]', 'finished[name] = "success"', CI_OK_PYTHON),
    ("the schedule plan has no Windows job", 'return "full", "yes"', 'return "full", "no"', "case_the_schedule_plan_starts_the_linux_windows_and_sql_jobs"),
    ("changes are counted from the base itself", 'fork.stdout.strip(), head]', 'base, head]', "case_changes_are_counted_from_the_merge_base"),
    ("a rename lists only its new path", '"--no-renames", ', "", MOVE_CASE),
    ("a delete is not a change", '"--no-renames", ', '"--diff-filter=AMR", "--no-renames", ', MOVE_CASE),
    ("shards are packed in name order", "sorted(files, key=lambda f: (-seconds[f], f))", "sorted(files)",
     "case_files_are_packed_longest_first"),
    ("there is no limit of five shards", "min(max_shards, len(files), math.ceil", "min(99, len(files), math.ceil",
     "case_the_shard_count_follows_the_seconds_and_stops_at_five"),
    ("the Windows files are packed with the Linux target", "pack(on_windows, weights, target=WINDOWS_SHARD_TARGET_SECONDS)",
     "pack(on_windows, weights)", "case_the_windows_files_go_into_fewer_shards_than_the_linux_files"),
    ("the Windows target makes five shards of the Windows set", "WINDOWS_SHARD_TARGET_SECONDS = 500", "WINDOWS_SHARD_TARGET_SECONDS = 330",
     "case_the_windows_files_go_into_fewer_shards_than_the_linux_files"),
    ("the Windows target makes three shards too long for a slow runner", "WINDOWS_SHARD_TARGET_SECONDS = 500", "WINDOWS_SHARD_TARGET_SECONDS = 650",
     "case_the_windows_shards_of_the_tree_fit_the_job_timeout_on_a_slow_runner_and_with_a_hung_file"),
    ("a file always counts a fixed time", 'weights["seconds"].get(f, weights["default_seconds"])', 'weights["seconds"].get(f, 5)',
     "case_a_file_with_no_weight_counts_the_default"),
    ("the server files are dropped from the plan", "sql = [f for f in SQL_FILES if f in chosen]", "sql = []",
     "case_the_server_files_leave_the_linux_shards"),
    ("the server files stay in the Linux shards", "linux = [f for f in chosen if f not in sql]", "linux = list(chosen)",
     "case_the_server_files_leave_the_linux_shards"),
    ("a LangGraph shard never installs", "any(needs_langgraph(f) for f in files)", "False",
     "case_a_shard_installs_langgraph_only_when_a_file_needs_it"),
    ("every shard installs", "any(needs_langgraph(f) for f in files)", "True",
     "case_a_shard_installs_langgraph_only_when_a_file_needs_it"),
    ("the importer list loses test_generated_oncall_parity.py", 'LANGGRAPH_IMPORTER_TESTS = ("engines/n8n/tests/test_generated_oncall_parity.py",)',
     "LANGGRAPH_IMPORTER_TESTS = ()", "case_a_plan_whose_only_file_is_a_test_outside_the_langgraph_tests_that_imports_langgraph_code_installs_the_packages"),
    ("the importer list loses test_generated_oncall_parity.py (the census)", 'LANGGRAPH_IMPORTER_TESTS = ("engines/n8n/tests/test_generated_oncall_parity.py",)',
     "LANGGRAPH_IMPORTER_TESTS = ()", "case_every_test_outside_the_langgraph_tests_that_imports_langgraph_code_is_marked_as_needing_the_packages"),
    ("needs_langgraph marks only the files under engines/langgraph/tests",
     'return path in LANGGRAPH_IMPORTER_TESTS or (path.startswith("engines/langgraph/tests/") and path not in NO_PACKAGE_LANGGRAPH_TESTS)',
     'return path.startswith("engines/langgraph/tests/") and path not in NO_PACKAGE_LANGGRAPH_TESTS', "case_a_plan_whose_only_file_is_a_test_outside_the_langgraph_tests_that_imports_langgraph_code_installs_the_packages"),
    ("needs_langgraph marks only the files under engines/langgraph/tests (the census)",
     'return path in LANGGRAPH_IMPORTER_TESTS or (path.startswith("engines/langgraph/tests/") and path not in NO_PACKAGE_LANGGRAPH_TESTS)',
     'return path.startswith("engines/langgraph/tests/") and path not in NO_PACKAGE_LANGGRAPH_TESTS', "case_every_test_outside_the_langgraph_tests_that_imports_langgraph_code_is_marked_as_needing_the_packages"),
    ("a git error reads as no change", "except (subprocess.SubprocessError, OSError):\n        return None",
     "except (subprocess.SubprocessError, OSError):\n        return []", "case_a_base_that_git_cannot_read_gives_no_paths"),
    ("a failed file does not fail the run", TOTAL_END, "return 0\n\n\ndef check_problems", RUN_CASE),
    ("a failure next to a skipped file passes", TOTAL_END, "return 1 if failed and not skipped else 0\n\n\ndef check_problems",
     "case_a_skipped_file_next_to_a_failing_one_exits_one"),
    ("a failed file is not in the summary", 'write_summary(f"#### FAIL', 'print(f"#### FAIL', RUN_CASE),
    ("a file that ran no case passes", '    if no_case:\n        return "ran no case"\n', '    if False:\n        return "ran no case"\n',
     "case_a_unittest_file_that_ran_no_case_fails"),
    ("the skipped cases are not counted", "case_skips += counts[1]", "case_skips += 0",
     "case_a_unittest_file_prints_its_run_and_skip_counts_and_the_summary_has_a_row_for_it"),
    ("the per-file table is not written", 'write_summary("\\n".join(table))', "pass",
     "case_a_unittest_file_prints_its_run_and_skip_counts_and_the_summary_has_a_row_for_it"),
    ("the run counts are read from the first Ran line", "for i in range(len(lines) - 1, -1, -1):", "for i in range(len(lines)):",
     "case_a_unittest_file_prints_its_run_and_skip_counts_and_the_summary_has_a_row_for_it"),
    ("a file has no time limit", "errors=\"replace\", timeout=FILE_TIMEOUT_SECONDS)", "errors=\"replace\")",
     "case_a_file_over_the_time_limit_fails"),
    ("a skipped file runs", "if rel in SKIPPED:", "if False:", "case_a_skipped_file_prints_skip_with_its_reason_and_is_not_run"),
    ("the API key stays in the environment", 'env.pop("ANTHROPIC_API_KEY", None)', "pass",
     "case_the_files_run_with_utf8_and_without_the_api_key"),
    ("the files do not run with UTF-8", 'env["PYTHONUTF8"] = "1"', "pass", "case_the_files_run_with_utf8_and_without_the_api_key"),
    ("ci-ok accepts a skipped job the plan asked for", 'if asked == "true" and result != "success":', 'if asked == "true" and result == "failure":', CI_OK_JOB),
    ("ci-ok ignores a failed plan job", 'if plan_result != "success":', "if False:", CI_OK_JOB),
    ("ci-ok accepts a code change that selected nothing", 'elif int(selected) == 0 and docs_only != "true":', "elif False:", CI_OK_COUNT),
    ("ci-ok accepts a missing count", "if not selected.isdigit():", "if False:", CI_OK_COUNT),
    ("ci-ok accepts files nobody was asked to run", 'elif int(selected) > 0 and inline_run != "true" and not any(', 'elif False and not any(', CI_OK_COUNT),
    ("ci-ok accepts an inline run that never happened", 'if inline_run == "true" and inline_ran != "true":', "if False:",
     "case_ci_ok_fails_when_the_plan_job_was_to_run_the_files_and_did_not"),
    ("ci-ok exits zero on a problem", "        return 1\n    print(f\"ci-ok: every job", "        return 0\n    print(f\"ci-ok: every job",
     "case_the_check_command_exits_one_and_names_the_job"),
    ("ci-ok reads the Linux result from the Windows argument", '"linux": (args.linux_run, args.linux)', '"linux": (args.linux_run, args.windows)',
     "case_the_check_command_exits_one_and_names_the_job"),
    ("a manual run with no changed path is not widened", '    if event == "workflow_dispatch" and scope != "full" and changed == []:', "    if False:",
     "case_a_manual_run_that_finds_no_changed_path_runs_as_scope_full_and_no_other_event_does"),
    ("a manual run with no changed path is widened on every event", '    if event == "workflow_dispatch" and scope != "full" and changed == []:',
     '    if changed == []:', "case_a_manual_run_that_finds_no_changed_path_runs_as_scope_full_and_no_other_event_does"),
    ("a widened run keeps the Pythons of scope changed", "scope if widened else args.scope", "args.scope",
     "case_a_manual_run_that_finds_no_changed_path_runs_as_scope_full_and_no_other_event_does"),
    ("a widened run does not say why", '        plan["why"] = "every file: a manual run found no changed path, so it runs as scope full"\n', "        pass\n",
     "case_a_manual_run_that_finds_no_changed_path_runs_as_scope_full_and_no_other_event_does"),
    ("the plan passes a test path with an unsafe name", "    if unsafe:\n        return 1", "    if False:\n        return 1",
     "case_the_plan_refuses_a_test_path_with_white_space_a_glob_character_or_a_part_that_starts_with_a_dash"),
    ("white space is not refused", "    if any(c.isspace() for c in rel):", "    if False:",
     "case_the_plan_refuses_a_test_path_with_white_space_a_glob_character_or_a_part_that_starts_with_a_dash"),
    ("a closing bracket is not refused", 'any(c in "*?[]" for c in rel)', 'any(c in "*?[" for c in rel)',
     "case_the_plan_refuses_a_test_path_with_white_space_a_glob_character_or_a_part_that_starts_with_a_dash"),
    ("a glob character is not refused", 'any(c in "*?[]" for c in rel)', "False",
     "case_the_plan_refuses_a_test_path_with_white_space_a_glob_character_or_a_part_that_starts_with_a_dash"),
    ("only the first part of a path may not start with a dash", 'any(part.startswith("-") for part in rel.split("/"))', 'rel.startswith("-")',
     "case_the_plan_refuses_a_test_path_with_white_space_a_glob_character_or_a_part_that_starts_with_a_dash"),
    ("a name with a dash inside is refused", 'any(part.startswith("-") for part in rel.split("/"))', 'any("-" in part for part in rel.split("/"))',
     "case_the_plan_refuses_a_test_path_with_white_space_a_glob_character_or_a_part_that_starts_with_a_dash"),
    ("run ignores CI_TEST_FILES", "    text = os.environ.get(FILES_ENV)", "    text = None",
     "case_run_reads_its_files_from_the_json_in_ci_test_files_so_a_path_is_never_split"),
    ("run reads an empty list", ' or not files or not all(isinstance(f, str) and f for f in files)', " or not all(isinstance(f, str) and f for f in files)",
     "case_run_refuses_a_list_that_is_missing_malformed_empty_repeating_or_given_twice_and_runs_no_file"),
    ("run reads a name that is not a string or is empty", " or not files or not all(isinstance(f, str) and f for f in files)", " or not files",
     "case_run_refuses_a_list_that_is_missing_malformed_empty_repeating_or_given_twice_and_runs_no_file"),
    ("run reads a file twice", "    if len(set(files)) != len(files):", "    if False:",
     "case_run_refuses_a_list_that_is_missing_malformed_empty_repeating_or_given_twice_and_runs_no_file"),
    ("run takes the list and the command line together", '    if positional:\n        return [], f"files were given on the command line', '    if False:\n        return [], f"files were given on the command line',
     "case_run_refuses_a_list_that_is_missing_malformed_empty_repeating_or_given_twice_and_runs_no_file"),
    ("run does not compare the files it handled with the files it was given", "    if handled != given:", "    if False:",
     "case_run_fails_when_the_files_it_handled_are_not_the_files_it_was_given"),
    # The plan's count beside each list, checked by `run` against its TOTAL line (#46).
    ("the count beside the list is not checked", "    if len(handled) != count:\n", "    if False:\n", COUNT_CASE),
    ("a missing count is taken as the length of the list", "        if os.environ.get(FILES_ENV):\n            return None, f\"{COUNT_ENV} is missing",
     "        if False:\n            return None, f\"{COUNT_ENV} is missing", COUNT_REFUSED_CASE),
    ("a count that is not a whole number is read", "    if not WHOLE_NUMBER.fullmatch(text):\n", "    if not text.strip().lstrip(\"-\").isdigit():\n",
     COUNT_REFUSED_CASE),
    ("a shard's count is not its files", '"count": len(files),', '"count": len(files) + 1,', PLAN_COUNT_CASE),
    ("the inline count is not the inline files", 'write_output("inline_count", str(len(plan["inline"])))', 'write_output("inline_count", "1")', PLAN_COUNT_CASE),
    ("the sql count is not the sql files", 'write_output("sql_count", str(len(plan["sql"])))', 'write_output("sql_count", str(len(plan["selected"])))',
     PLAN_COUNT_CASE),
    ("the list stays in the environment of the files", "    env.pop(FILES_ENV, None)\n", "", ENV_CASE),
    ("the count stays in the environment of the files", "    env.pop(COUNT_ENV, None)\n", "", ENV_CASE),
    # A script-style file that ran no case fails (#47).
    ("a script-style file that ran no case passes",
     "    if not UNITTEST_IMPORT.search(source) and not any(SCRIPT_PASS.match(line.strip()) for line in lines):\n", "    if False:\n", SCRIPT_CASE),
    ("a PASS line needs no word edge", 'SCRIPT_PASS = re.compile(r"(?:PASS|FLAG [^:]*? PASS)\\b")', 'SCRIPT_PASS = re.compile(r"(?:PASS|FLAG [^:]*? PASS)")', SCRIPT_CASE),
    ("a PASS anywhere in a line is a PASS line", "SCRIPT_PASS.match(line.strip())", "SCRIPT_PASS.search(line.strip())", SCRIPT_CASE),
    ("any FLAG line is a PASS line", 'SCRIPT_PASS = re.compile(r"(?:PASS|FLAG [^:]*? PASS)\\b")', 'SCRIPT_PASS = re.compile(r"(?:PASS\\b|FLAG )")', SCRIPT_CASE),
    # A count of ten digits or more is refused, so no count reaches int() past its digit limit.
    ("a count of any length is read", 'WHOLE_NUMBER = re.compile(r"[0-9]{1,9}")', 'WHOLE_NUMBER = re.compile(r"[0-9]+")', COUNT_REFUSED_CASE),
]


# (name, the text of the step that it replaces, the text that goes in, the scenario of STEP_SCENARIOS that must go wrong): a plant of the
# workflow is caught by the step's case when the scenario it names fails.
WORKFLOW_PLANTS = [
    ("the read of the Ran line fails the step before its reason prints", "-f2 || true)", "-f2)", "output with no Ran line"),
    ("the read of the last line fails the step before its reason prints", "tail -n 1 || true)", "tail -n 1)", "no output at all"),
    ("stderr goes into the file of stdout", '> "$out" 2> "$err" ||', '> "$out" 2>&1 ||', "good output with the cases' prints"),
    ("the summary is read from stdout as well", 'python3 tools/test_ci_select.py > "$out" 2> "$err" ||',
     'python3 tools/test_ci_select.py > "$out" 2> "$err"; cat "$out" >> "$err" ||', "a summary printed to stdout only"),
    ("a failing exit of the cases passes", '|| { cat "$out" "$err"; exit 1; }', "|| true", "an exit 1 after a good summary"),
    ("Ran 0 tests passes", '[ "${ran:-0}" -le 0 ] || ', "", "Ran 0 tests"),
    ("a skipped case passes", ' || [ "$last" != "OK" ]', "", "every case skipped"),
]


# (name, the text of the workflow that it replaces, the text that goes in): a plant of the step that lists the jobs of the run is
# caught by the case of that step, which names the scenario that goes wrong.
JOBS_STEP_PLANTS = [
    ("the read is not repeated", 'while [ "$pending" -gt 0 ] && [ "$reads" -lt 19 ]; do', "while false; do"),
    ("the reads are not capped", '[ "$reads" -lt 19 ]', '[ "$reads" -lt 60 ]'),
    ("the reads stop one early", '[ "$reads" -lt 19 ]', '[ "$reads" -lt 18 ]'),
    ("the wait between reads is dropped", "            sleep 10\n", ""),
    ("the first read lists the latest attempt only",
     'reads=1\n          gh api --paginate "repos/$REPOSITORY/actions/runs/$RUN_ID/jobs?per_page=100&filter=all"',
     'reads=1\n          gh api --paginate "repos/$REPOSITORY/actions/runs/$RUN_ID/jobs?per_page=100"'),
    ("a read again lists the latest attempt only",
     'reads=$((reads + 1))\n            gh api --paginate "repos/$REPOSITORY/actions/runs/$RUN_ID/jobs?per_page=100&filter=all"',
     'reads=$((reads + 1))\n            gh api --paginate "repos/$REPOSITORY/actions/runs/$RUN_ID/jobs?per_page=100&filter=latest"'),
    ("the read does not page", 'reads=1\n          gh api --paginate "', 'reads=1\n          gh api "'),
    ("a job with no result is not counted", 'if name not in ("ci-ok", "ci-draft") and conclusion is None', "if False"),
    ("the draft gate is waited for", 'name not in ("ci-ok", "ci-draft")', 'name != "ci-ok"'),
]


# (name, the text of tools/ci_case_runner.py that it replaces, the text that goes in, the case that must fail): the case runs the
# unchanged tools/ci_select.py against the planted runner.
RUNNER_PLANTS = [
    ("a passed case is not counted", '    def addSuccess(self, test):\n        if depth[0] == 1:\n            counts["passed"] += 1\n        return success(self, test)',
     "    def addSuccess(self, test):\n        return success(self, test)", PASS_CASE),
    ("an expected failure is not counted", '    def addExpectedFailure(self, test, err):\n        if depth[0] == 1:\n            counts["passed"] += 1\n',
     "    def addExpectedFailure(self, test, err):\n", PASS_CASE),
    ("a passed subtest is not counted", '        if err is None and depth[0] == 1:\n            counts["passed"] += 1\n', "", PASS_CASE),
    ("a started case counts as passed", '            counts["started"] += 1\n', '            counts["started"] += 1\n            counts["passed"] += 1\n', NO_PASS_CASE),
    ("the cases of a result a test builds are counted", "    def addSuccess(self, test):\n        if depth[0] == 1:", "    def addSuccess(self, test):\n        if True:",
     NO_PASS_CASE),
    ("the count file is written before the file runs",
     '    try:\n        runpy.run_path(path, run_name="__main__")\n    finally:\n        with open(count_file, "w", encoding="utf-8") as handle:\n            json.dump(counts, handle)\n',
     '    with open(count_file, "w", encoding="utf-8") as handle:\n        json.dump(counts, handle)\n    runpy.run_path(path, run_name="__main__")\n', QUIT_CASE),
    ("the count file is not written when the file ends in SystemExit", "    finally:\n", "    except Exception:\n        raise\n    else:\n", PASS_CASE),
    ("the folder of the file is not first on the path", "    sys.path[0] = os.path.dirname(path)\n", "    pass\n", PASS_CASE),
    ("the file does not run as __main__", 'run_name="__main__"', 'run_name="a_test_file"', PASS_CASE),
    ("the file gets the runner's own arguments", "sys.argv = [path] + argv[3:]", "sys.argv = [path] + argv[1:]", PASS_CASE),
]


# (name, the text of the workflow that it replaces, the text that goes in, the problem function that must report it)
EVENT_TEST = ("((github.event_name == 'push' && github.ref == 'refs/heads/main') || github.event_name == 'schedule' || "
              "github.event_name == 'pull_request' || (github.event_name == 'workflow_dispatch' && inputs.windows == 'yes'))")
# The same test as before #173, with no pull request in it.
OLD_EVENT_TEST = ("((github.event_name == 'push' && github.ref == 'refs/heads/main') || github.event_name == 'schedule' || "
                  "(github.event_name == 'workflow_dispatch' && inputs.windows == 'yes'))")
HARDENING_PLANTS = [
    ("the plan job's checkout keeps the token", "          fetch-depth: 0\n          persist-credentials: false\n", "          fetch-depth: 0\n",
     checkout_problems),
    ("the Linux checkout keeps the token", "        with:\n          persist-credentials: false\n      # The Python of the matrix entry",
     "      # The Python of the matrix entry", checkout_problems),
    ("the Windows checkout keeps the token", "        with:\n          persist-credentials: false\n      # The oldest and the newest Python",
     "      # The oldest and the newest Python", checkout_problems),
    ("the sql checkout keeps the token", "        with:\n          persist-credentials: false\n      - uses: actions/setup-python",
     "      - uses: actions/setup-python", checkout_problems),
    ("the ci-ok checkout keeps the token", "        with:\n          persist-credentials: false\n      # The jobs of this run",
     "      # The jobs of this run", checkout_problems),
    ("the Linux files go into the script", "      - env:\n          CI_TEST_FILES: ${{ matrix.files }}\n          EXPECTED_PYTHON: ${{ matrix.python }}\n          CI_TEST_COUNT: ${{ matrix.count }}\n        run: python tools/ci_select.py run",
     "      - run: python tools/ci_select.py run ${{ matrix.files }}", run_expression_problems),
    ("the Windows files go into the script", "      - shell: bash\n        env:\n          CI_TEST_FILES: ${{ matrix.files }}\n          EXPECTED_PYTHON: ${{ matrix.python }}\n          CI_TEST_COUNT: ${{ matrix.count }}\n        run: python tools/ci_select.py run",
     "      - shell: bash\n        run: python tools/ci_select.py run ${{ matrix.files }}", run_expression_problems),
    ("the inline files go into the script", 'CI_TEST_FILES: ${{ steps.plan.outputs.inline_files }}\n          EXPECTED_PYTHON: "3.10"\n          CI_TEST_COUNT: ${{ steps.plan.outputs.inline_count }}\n        run: python tools/ci_select.py run',
     'EXPECTED_PYTHON: "3.10"\n        run: python tools/ci_select.py run ${{ steps.plan.outputs.inline_files }}', run_expression_problems),
    ("the sql files go into the script", 'CI_TEST_FILES: ${{ needs.plan.outputs.sql }}\n          EXPECTED_PYTHON: "3.10"\n          CI_TEST_COUNT: ${{ needs.plan.outputs.sql_count }}\n        run: python tools/ci_select.py run',
     'EXPECTED_PYTHON: "3.10"\n        run: python tools/ci_select.py run ${{ needs.plan.outputs.sql }}', run_expression_problems),
    # The files reach `run` as the JSON in CI_TEST_FILES and never as words on its command line.
    ("the Linux files are words on the command line again", "          CI_TEST_FILES: ${{ matrix.files }}\n          EXPECTED_PYTHON: ${{ matrix.python }}\n          CI_TEST_COUNT: ${{ matrix.count }}\n        run: python tools/ci_select.py run\n\n  # A ready pull request, a push to main",
     "          FILES: ${{ matrix.files }}\n          EXPECTED_PYTHON: ${{ matrix.python }}\n          CI_TEST_COUNT: ${{ matrix.count }}\n        run: python tools/ci_select.py run $FILES\n\n  # A ready pull request, a push to main", run_files_problems),
    ("the sql files are words on the command line again", 'CI_TEST_FILES: ${{ needs.plan.outputs.sql }}\n          EXPECTED_PYTHON: "3.10"\n          CI_TEST_COUNT: ${{ needs.plan.outputs.sql_count }}\n        run: python tools/ci_select.py run',
     'SQL_TESTS: ${{ needs.plan.outputs.sql }}\n          EXPECTED_PYTHON: "3.10"\n          CI_TEST_COUNT: ${{ needs.plan.outputs.sql_count }}\n        run: python tools/ci_select.py run $SQL_TESTS', run_files_problems),
    ("the inline run reads no list from the environment", 'CI_TEST_FILES: ${{ steps.plan.outputs.inline_files }}', "INLINE_FILES: ${{ steps.plan.outputs.inline_files }}",
     run_files_problems),
    ("the repository goes into the script of a block", 'reads=1\n          gh api --paginate "repos/$REPOSITORY/', 'reads=1\n          gh api --paginate "repos/${{ github.repository }}/',
     run_expression_problems),
    ("a result goes into the folded script of ci-ok", '--plan "$PLAN_RESULT"', '--plan "${{ needs.plan.result }}"', run_expression_problems),
    ("a value goes into a literal block", 'echo "SQLCMDPASSWORD=$password" >> "$GITHUB_ENV"', 'echo "SQLCMDPASSWORD=$password-${{ github.run_id }}" >> "$GITHUB_ENV"',
     run_expression_problems),
    ("the SQL Server image floats", "mssql/server:2022-CU27-GDR2-ubuntu-22.04", "mssql/server:2022-latest", image_problems),
    ("a checkout written as a name and then uses keeps the token",
     "      - uses: actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803 # v6.1.0\n        with:\n          persist-credentials: false\n      - uses: actions/setup-python",
     "      - name: Check out\n        uses: actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803 # v6.1.0\n      - uses: actions/setup-python", checkout_problems),
    ("the token flag of a checkout is in env and not in with", "        with:\n          persist-credentials: false\n      # The Python of the matrix entry",
     "        env:\n          persist-credentials: false\n      # The Python of the matrix entry", checkout_problems),
    ("ready_for_review is not a pull request type", "types: [opened, synchronize, reopened, ready_for_review]", "types: [opened, synchronize, reopened]",
     pull_request_problems),
    ("WINDOWS_JOBS asks for Windows names on every event", "WINDOWS_JOBS: ${{ " + EVENT_TEST + " && needs.plan.outputs.windows_jobs || '[]' }}",
     "WINDOWS_JOBS: ${{ needs.plan.outputs.windows_jobs }}", windows_event_problems),
    ("WINDOWS_JOBS leaves the Windows names of a pull request out", "WINDOWS_JOBS: ${{ " + EVENT_TEST + " && needs.plan.outputs.windows_jobs",
     "WINDOWS_JOBS: ${{ " + OLD_EVENT_TEST + " && needs.plan.outputs.windows_jobs", windows_event_problems),
    ("WINDOWS_RUN leaves the Windows run of a pull request out", "WINDOWS_RUN: ${{ " + EVENT_TEST + " && needs.plan.outputs.windows_run",
     "WINDOWS_RUN: ${{ " + OLD_EVENT_TEST + " && needs.plan.outputs.windows_run", windows_event_problems),
    ("the Windows job does not run on a pull request", "&& " + EVENT_TEST + "\n    runs-on: windows-latest",
     "&& " + OLD_EVENT_TEST + "\n    runs-on: windows-latest", windows_event_problems),
    ("the Linux job sets up 3.10 whatever its name says",
     "and the requirements file that goes with it.\n      - uses: actions/setup-python@ece7cb06caefa5fff74198d8649806c4678c61a1 # v6.3.0\n        with:\n          python-version: ${{ matrix.python }}",
     "and the requirements file that goes with it.\n      - uses: actions/setup-python@ece7cb06caefa5fff74198d8649806c4678c61a1 # v6.3.0\n        with:\n          python-version: \"3.10\"",
     python_problems),
    ("the Windows job sets up 3.13 whatever its name says",
     "from the matrix).\n      - uses: actions/setup-python@ece7cb06caefa5fff74198d8649806c4678c61a1 # v6.3.0\n        with:\n          python-version: ${{ matrix.python }}",
     "from the matrix).\n      - uses: actions/setup-python@ece7cb06caefa5fff74198d8649806c4678c61a1 # v6.3.0\n        with:\n          python-version: \"3.13\"",
     python_problems),
    ("the Linux run does not expect its Python", "      - env:\n          CI_TEST_FILES: ${{ matrix.files }}\n          EXPECTED_PYTHON: ${{ matrix.python }}\n",
     "      - env:\n          CI_TEST_FILES: ${{ matrix.files }}\n", python_problems),
    ("the Windows run does not expect its Python", "        env:\n          CI_TEST_FILES: ${{ matrix.files }}\n          EXPECTED_PYTHON: ${{ matrix.python }}\n",
     "        env:\n          CI_TEST_FILES: ${{ matrix.files }}\n", python_problems),
    ("the inline run expects another Python", 'CI_TEST_FILES: ${{ steps.plan.outputs.inline_files }}\n          EXPECTED_PYTHON: "3.10"',
     'CI_TEST_FILES: ${{ steps.plan.outputs.inline_files }}\n          EXPECTED_PYTHON: "3.11"', python_problems),
    ("the sql run does not expect its Python", 'CI_TEST_FILES: ${{ needs.plan.outputs.sql }}\n          EXPECTED_PYTHON: "3.10"',
     "CI_TEST_FILES: ${{ needs.plan.outputs.sql }}", python_problems),
    # The first setup-python of the plan job sets the Python that the cases of the selector run on (3.10, the lab minimum).
    ("the plan job has no setup-python before the cases of the selector",
     '      - uses: actions/setup-python@ece7cb06caefa5fff74198d8649806c4678c61a1 # v6.3.0\n        with:\n          python-version: "3.10"\n      - name: Cases of the selector',
     "      - name: Cases of the selector", selector_python_problems),
    ("the cases of the selector run on another Python", '          python-version: "3.10"\n      - name: Cases of the selector',
     '          python-version: "3.11"\n      - name: Cases of the selector', selector_python_problems),
    ("the setup-python of the plan job comes after the cases of the selector",
     '      - uses: actions/setup-python@ece7cb06caefa5fff74198d8649806c4678c61a1 # v6.3.0\n        with:\n          python-version: "3.10"\n      - name: Cases of the selector',
     '      - name: Cases of the selector\n      - uses: actions/setup-python@ece7cb06caefa5fff74198d8649806c4678c61a1 # v6.3.0\n        with:\n          python-version: "3.10"\n      - name: Cases moved', selector_python_problems),
    ("the Linux job installs one requirements file for every Python", "      - if: matrix.pip\n        env:\n          REQUIREMENTS: ${{ matrix.requirements }}\n",
     "      - if: matrix.pip\n        env:\n          REQUIREMENTS: engines/langgraph/requirements.txt\n", python_problems),
    ("the plan step passes the draft flag false", '--draft "$DRAFT"', '--draft "false"', wiring_problems),
    ("the plan step reads the scope as changed", "SCOPE: ${{ inputs.scope }}", "SCOPE: changed", wiring_problems),
    # The plan's count reaches each call site in CI_TEST_COUNT (#46).
    ("the inline run has no count", 'EXPECTED_PYTHON: "3.10"\n          CI_TEST_COUNT: ${{ steps.plan.outputs.inline_count }}\n', 'EXPECTED_PYTHON: "3.10"\n',
     run_files_problems),
    ("the Linux run has no count", "      - env:\n          CI_TEST_FILES: ${{ matrix.files }}\n          EXPECTED_PYTHON: ${{ matrix.python }}\n          CI_TEST_COUNT: ${{ matrix.count }}\n",
     "      - env:\n          CI_TEST_FILES: ${{ matrix.files }}\n          EXPECTED_PYTHON: ${{ matrix.python }}\n", run_files_problems),
    ("the Windows run has no count", "        env:\n          CI_TEST_FILES: ${{ matrix.files }}\n          EXPECTED_PYTHON: ${{ matrix.python }}\n          CI_TEST_COUNT: ${{ matrix.count }}\n",
     "        env:\n          CI_TEST_FILES: ${{ matrix.files }}\n          EXPECTED_PYTHON: ${{ matrix.python }}\n", run_files_problems),
    ("the sql run has no count", "          CI_TEST_COUNT: ${{ needs.plan.outputs.sql_count }}\n", "", run_files_problems),
    # Each call site takes its count from beside its own list (#46).
    ("the Windows run takes the sql count", "        env:\n          CI_TEST_FILES: ${{ matrix.files }}\n          EXPECTED_PYTHON: ${{ matrix.python }}\n          CI_TEST_COUNT: ${{ matrix.count }}\n",
     "        env:\n          CI_TEST_FILES: ${{ matrix.files }}\n          EXPECTED_PYTHON: ${{ matrix.python }}\n          CI_TEST_COUNT: ${{ needs.plan.outputs.sql_count }}\n",
     run_files_problems),
    ("the Windows run takes a fixed count of 4", "        env:\n          CI_TEST_FILES: ${{ matrix.files }}\n          EXPECTED_PYTHON: ${{ matrix.python }}\n          CI_TEST_COUNT: ${{ matrix.count }}\n",
     "        env:\n          CI_TEST_FILES: ${{ matrix.files }}\n          EXPECTED_PYTHON: ${{ matrix.python }}\n          CI_TEST_COUNT: 4\n", run_files_problems),
    ("the Linux run takes a fixed count of 8", "      - env:\n          CI_TEST_FILES: ${{ matrix.files }}\n          EXPECTED_PYTHON: ${{ matrix.python }}\n          CI_TEST_COUNT: ${{ matrix.count }}\n",
     "      - env:\n          CI_TEST_FILES: ${{ matrix.files }}\n          EXPECTED_PYTHON: ${{ matrix.python }}\n          CI_TEST_COUNT: 8\n", run_files_problems),
    ("the sql run takes the inline count", "          CI_TEST_COUNT: ${{ needs.plan.outputs.sql_count }}\n", "          CI_TEST_COUNT: ${{ needs.plan.outputs.inline_count }}\n",
     run_files_problems),
    ("the inline run takes the sql count", "          CI_TEST_COUNT: ${{ steps.plan.outputs.inline_count }}\n", "          CI_TEST_COUNT: ${{ steps.plan.outputs.sql_count }}\n",
     run_files_problems),
    # The pull_request trigger's branches are exactly main and train/** (#46).
    ("the pull_request branches line is removed", 'ready_for_review]\n    branches: [main, "train/**"]\n  push:', "ready_for_review]\n  push:", pull_request_problems),
    ("the pull_request branches are narrowed to main", 'ready_for_review]\n    branches: [main, "train/**"]\n  push:', "ready_for_review]\n    branches: [main]\n  push:",
     pull_request_problems),
    ("the pull_request branches are widened to every branch", 'ready_for_review]\n    branches: [main, "train/**"]\n  push:',
     'ready_for_review]\n    branches: ["**"]\n  push:', pull_request_problems),
]


class Cases(unittest.TestCase):
    def test_every_case_passes_on_the_unchanged_script(self):
        module = load(SOURCE.read_text(encoding="utf-8"))
        for case in CASES:
            with self.subTest(case.__name__):
                self.assertEqual(case(module), [], case.__name__)

    def test_every_plant_is_caught_by_its_case(self):
        source = SOURCE.read_text(encoding="utf-8")
        for name, old, new, case_name in PLANTS:
            with self.subTest(name):
                self.assertEqual(source.count(old), 1, f"plant {name!r}: the text to replace is not in the script exactly once")
                planted = load(source.replace(old, new))
                try:
                    found = CASES_BY_NAME[case_name](planted)
                except Exception as error:  # a plant that makes the case crash is caught too
                    found = [repr(error)]
                self.assertNotEqual(found, [], f"plant {name!r} passed {case_name}")

    def test_every_plant_of_the_runner_is_caught_by_its_case(self):
        module = load(SOURCE.read_text(encoding="utf-8"))
        source = RUNNER.read_text(encoding="utf-8")
        for name, old, new, case_name in RUNNER_PLANTS:
            with self.subTest(name):
                self.assertEqual(source.count(old), 1, f"plant {name!r}: the text to replace is not in the runner exactly once")
                with tempfile.TemporaryDirectory() as folder:
                    planted = pathlib.Path(folder) / "ci_case_runner.py"
                    planted.write_text(source.replace(old, new), encoding="utf-8")
                    with mock.patch.object(module, "CASE_RUNNER", planted):
                        try:
                            found = CASES_BY_NAME[case_name](module)
                        except Exception as error:  # a plant that makes the case crash is caught too
                            found = [repr(error)]
                self.assertNotEqual(found, [], f"plant {name!r} passed {case_name}")

    def test_every_plant_of_the_workflow_is_caught_by_the_step_case(self):
        if os.name == "nt":
            self.skipTest("the step runs on ubuntu only")
        text = (TREE / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        for name, old, new, scenario in WORKFLOW_PLANTS:
            with self.subTest(name):
                self.assertEqual(text.count(old), 1, f"plant {name!r}: the text to replace is not in the workflow exactly once")
                found = step_problems(text.replace(old, new))
                self.assertTrue([p for p in found if p.startswith(scenario)], f"plant {name!r} did not fail the scenario {scenario!r}: {found}")

    def test_every_plant_of_the_jobs_step_is_caught_by_its_case(self):
        text = workflow_text()
        case = CASES_BY_NAME["case_the_step_that_lists_the_jobs_reads_again_while_a_job_has_no_result_and_stops_at_19_reads"]
        module = load(SOURCE.read_text(encoding="utf-8"))
        if os.name == "nt" and (shutil.which("bash") is None or "system32" in shutil.which("bash").lower()):
            self.skipTest("the step runs on ubuntu, and this Windows machine has no bash of its own on the PATH")
        self.assertEqual(case(module), [], "the case reports the unchanged workflow")
        for name, old, new in JOBS_STEP_PLANTS:
            with self.subTest(name):
                self.assertEqual(text.count(old), 1, f"plant {name!r}: the text to replace is not in the workflow exactly once")
                self.assertNotEqual(jobs_step_problems(text.replace(old, new)), [], f"plant {name!r} passed the case")

    def test_every_plant_of_the_hardening_is_reported(self):
        text = workflow_text()
        for name, old, new, check in HARDENING_PLANTS:
            with self.subTest(name):
                self.assertEqual(text.count(old), 1, f"plant {name!r}: the text to replace is not in the workflow exactly once")
                self.assertEqual(check(text), [], f"{check.__name__} reports the unchanged workflow")
                self.assertNotEqual(check(text.replace(old, new)), [], f"plant {name!r} was not reported by {check.__name__}")

    def test_the_script_parses_as_python_3_10(self):
        ast.parse(SOURCE.read_text(encoding="utf-8"), feature_version=(3, 10))
        ast.parse(RUNNER.read_text(encoding="utf-8"), feature_version=(3, 10))
        ast.parse(pathlib.Path(__file__).read_text(encoding="utf-8"), feature_version=(3, 10))


if __name__ == "__main__":
    unittest.main()
