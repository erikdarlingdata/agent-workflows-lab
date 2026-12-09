"""Cases for tools/mutate_changed.py: the mutation report on the changed lines of a pull request (#673).

    python tools/test_mutate_changed.py

Each case builds a small git repository in a temporary folder (a base commit, then a head commit that changes some lines), runs
the script on it and returns a list of problems, and an empty list passes. Then the planted defects: each one is the script with
one exact edit, and the case that names it must fail on it, while the unchanged script passes every case.
Python 3.10 or later, standard library only.
"""

import ast
import contextlib
import io
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import types
import unittest
import unittest.mock

HERE = pathlib.Path(__file__).resolve().parent
SOURCE = HERE / "mutate_changed.py"


def load(source):
    module = types.ModuleType("mutate_changed_under_test")
    module.__file__ = str(SOURCE)
    exec(compile(source, str(SOURCE), "exec"), module.__dict__)
    return module


def git(root, *args):
    subprocess.run(["git", "-c", "user.name=case", "-c", "user.email=case@example.com", "-c", "commit.gpgsign=false", *args], cwd=root,
                   check=True, capture_output=True, timeout=60)


def write(root, files):
    for name, body in files.items():
        path = pathlib.Path(root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body.encode("utf-8"))


@contextlib.contextmanager
def repo(base, head, links=None):
    """A repository with the files of `base` on main, and on a topic branch the files of `head` added or replaced, and the links of
    `links` ({name: target}) added."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        git(folder, "init", "-q", "-b", "main")
        write(folder, base)
        git(folder, "add", "-A")
        git(folder, "commit", "-q", "-m", "base")
        git(folder, "checkout", "-q", "-b", "topic")
        write(folder, head)
        for name, target in (links or {}).items():
            os.symlink(target, pathlib.Path(folder) / name)
        git(folder, "add", "-A")
        git(folder, "commit", "-q", "-m", "head")
        yield pathlib.Path(folder)


def rows(report):
    return [(r["file"], r["line"], r["change"], r["status"], r["tests"]) for r in report["results"]]


def run(m, root, **options):
    # One worker unless a case asks for more: the fake clocks of the cases are not thread safe.
    options.setdefault("workers", 1)
    return m.run_mutants(root, m.changed_lines(root, "main", "HEAD"), **options)


# One function for each kind of mutant. The base has a placeholder on each line that the head rewrites, so the changed lines are
# 2, 7, 12, 17, 22 and 26 and the `return ok` lines stay as they are.
KINDS_BASE = """def lt(a, b):
    ok = None
    return ok


def both(a, b):
    ok = None
    return ok


def flip(a):
    ok = None
    return ok


def plus(a):
    ok = None
    return ok


def ret(a):
    return 0


def yes():
    ok = None
    return ok
"""
KINDS_HEAD = (KINDS_BASE.replace("def lt(a, b):\n    ok = None", "def lt(a, b):\n    ok = a < b")
              .replace("def both(a, b):\n    ok = None", "def both(a, b):\n    ok = a and b")
              .replace("def flip(a):\n    ok = None", "def flip(a):\n    ok = not a")
              .replace("def plus(a):\n    ok = None", "def plus(a):\n    ok = a + 5")
              .replace("    return 0\n", "    return a * 2\n")
              .replace("def yes():\n    ok = None", "def yes():\n    ok = True"))
# A test that kills every mutant of KINDS_HEAD. The head adds its last line, a changed line of a test file with a comparison, an
# integer and a True on it, which is never mutated. tests/helper.py is a support file of a tests folder and never mutated either.
KINDS_TEST = """import kinds
assert kinds.lt(1, 2) is True
assert kinds.lt(2, 2) is False
assert kinds.both(1, 0) == 0
assert kinds.flip(0) is True
assert kinds.flip(1) is False
assert kinds.plus(1) == 6
assert kinds.ret(3) == 6
assert kinds.yes() is True
"""
KINDS_TEST_HEAD = KINDS_TEST + "assert 1 < 2 and True\n"
HELPER = "def less(a, b):\n    return a < b\n"


def kinds_repo():
    return repo({"kinds.py": KINDS_BASE, "test_kinds.py": KINDS_TEST}, {"kinds.py": KINDS_HEAD, "test_kinds.py": KINDS_TEST_HEAD, "tests/helper.py": HELPER})


KINDS_RESULTS = [
    ("kinds.py", 2, "`<` to `<=`", "killed", ["test_kinds.py"]),
    ("kinds.py", 7, "`and` to `or`", "killed", ["test_kinds.py"]),
    ("kinds.py", 12, "`not` dropped", "killed", ["test_kinds.py"]),
    ("kinds.py", 17, "`5` to `4`", "killed", ["test_kinds.py"]),
    ("kinds.py", 17, "`5` to `6`", "killed", ["test_kinds.py"]),
    ("kinds.py", 22, "`return a * 2` to `return None`", "killed", ["test_kinds.py"]),
    ("kinds.py", 22, "`2` to `1`", "killed", ["test_kinds.py"]),
    ("kinds.py", 22, "`2` to `3`", "killed", ["test_kinds.py"]),
    ("kinds.py", 26, "`True` to `False`", "killed", ["test_kinds.py"]),
]


def case_a_test_that_catches_each_kind_of_mutant_kills_it_and_a_test_file_is_never_mutated(m):
    problems = []
    with kinds_repo() as root:
        changed = m.changed_lines(root, "main", "HEAD")
        if sorted(changed) != ["kinds.py"]:
            problems.append(f"the changed files to mutate are {sorted(changed)}, not only kinds.py (a test file and tests/helper.py are never mutated)")
        if changed.get("kinds.py") != {2, 7, 12, 17, 22, 26}:
            problems.append(f"the changed lines of kinds.py are {sorted(changed.get('kinds.py', []))}")
        report = run(m, root)
        if rows(report) != KINDS_RESULTS:
            problems.append(f"the results are {rows(report)}")
        if (report["mutants"], report["not_run"], report["unusable"]) != (9, 0, {}):
            problems.append(f"mutants, not run and unusable are {(report['mutants'], report['not_run'], report['unusable'])}")
    return problems


def case_a_survivor_is_listed_with_the_files_that_ran_and_a_line_with_no_test_survives_with_none_and_a_red_test_leaves_it_not_judged(m):
    problems = []
    base = {"weak/weak.py": "def lt(a, b):\n    ok = None\n    return ok\n", "weak/test_weak.py": "import weak\n",
            "lonely/lonely.py": "def eq(a, b):\n    ok = None\n    return ok\n",
            "red/red.py": "def gt(a, b):\n    ok = None\n    return ok\n", "red/test_red.py": "import red\n"}
    head = {"weak/weak.py": "def lt(a, b):\n    ok = a < b\n    return ok\n", "weak/test_weak.py": "import weak\nassert weak.lt(1, 2) is True\n",
            "lonely/lonely.py": "def eq(a, b):\n    ok = a == b\n    return ok\n",
            "red/red.py": "def gt(a, b):\n    ok = a > b\n    return ok\n", "red/test_red.py": "import red\nassert False\n"}
    with repo(base, head) as root:
        report = run(m, root)
        want = [("lonely/lonely.py", 2, "`==` to `!=`", "survived", []),
                ("red/red.py", 2, "`>` to `>=`", "not judged", []),
                ("weak/weak.py", 2, "`<` to `<=`", "survived", ["weak/test_weak.py"])]
        if rows(report) != want:
            problems.append(f"the results are {rows(report)}")
        if [r["could_not_run"] for r in report["results"]] != [[], ["red/test_red.py"], []]:
            problems.append(f"the covering files that could not run are {[r['could_not_run'] for r in report['results']]}")
        if report["unusable"] != {"red/test_red.py": "failed"}:
            problems.append(f"the test files that fail unmutated are {report['unusable']}")
    return problems


def case_a_test_file_of_another_folder_covers_a_file_only_when_it_names_it(m):
    problems = []
    core = "def lt(a, b):\n    ok = {}\n    return ok\n"
    test_core = ("import os\nimport sys\nsys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'src'))\nimport core\n"
                 "assert core.lt(1, 2) is True\nassert core.lt(2, 2) is False\n")
    with repo({"src/core.py": core.format("None"), "tests/test_core.py": "import core\n", "tests/test_other.py": "assert False\n"},
              {"src/core.py": core.format("a < b"), "tests/test_core.py": test_core, "tests/test_other.py": "assert False\n"}) as root:
        report = run(m, root)
        want = [("src/core.py", 2, "`<` to `<=`", "killed", ["tests/test_core.py"])]
        if rows(report) != want:
            problems.append(f"the results are {rows(report)}")
        if report["unusable"] != {}:
            problems.append(f"a test file that does not name src/core.py ran: {report['unusable']}")
    return problems


def case_an_unchanged_line_is_never_mutated(m):
    problems = []
    base = "def f(a, b):\n    ok = a <= b\n    other = a > b\n    return ok, other\n"
    head = "def f(a, b):\n    ok = a < b\n    other = a > b\n    return ok, other\n"
    test = "import mixed\nassert mixed.f(1, 2) == (True, False)\nassert mixed.f(2, 2) == (False, False)\n"
    with repo({"mixed/mixed.py": base, "mixed/test_mixed.py": test}, {"mixed/mixed.py": head, "mixed/test_mixed.py": test}) as root:
        got = rows(run(m, root))
        want = [("mixed/mixed.py", 2, "`<` to `<=`", "killed", ["mixed/test_mixed.py"])]
        if got != want:
            problems.append(f"the results are {got}: only line 2 changed, so the `>` on line 3 and the return on line 4 are left alone")
    return problems


def case_the_file_is_put_back_in_the_copy_after_each_mutant_and_the_checkout_is_never_written(m):
    problems = []
    with two_files_repo() as root:
        names = [f"{name}/{name}.py" for name in ("alpha", "beta")]
        original = {name: (root / name).read_bytes() for name in names}
        worst = [0]

        def runner(rel, tree, env, timeout):
            # One copy serves the mutants of both files in turn: a file that was not put back would show as a second changed file.
            changed = [name for name in names if (tree / name).read_bytes() != original[name]]
            worst[0] = max(worst[0], len(changed))
            if any((root / name).read_bytes() != original[name] for name in names):
                problems.append("a run saw a mutant in the checkout")
            return "pass"

        report = run(m, root, runner=runner)
        if report["mutants"] != 5 or worst[0] != 1:
            problems.append(f"{report['mutants']} mutants, and at most {worst[0]} files differed from the original in the copy that a run used")
        if any((root / name).read_bytes() != original[name] for name in names):
            problems.append("the checkout is not as it was after the run")

        def boom(rel, tree, env, timeout):
            raise OSError("the test machine went away")

        try:
            run(m, root, runner=boom)
            problems.append("an error of the runner did not come out of run_mutants")
        except OSError:
            pass
        if any((root / name).read_bytes() != original[name] for name in names):
            problems.append("the checkout is not as it was after an error")
    return problems


def case_the_cap_stops_new_mutants_and_counts_the_rest(m):
    problems = []
    with kinds_repo() as root:
        path = root / "kinds.py"
        saved = path.read_bytes()
        for cap, started in ((350, 3), (0, 0)):
            now = [0.0]
            calls = []

            def runner(rel, tree, env, timeout):
                calls.append(rel)
                now[0] += 100
                return "pass" if (tree / "kinds.py").read_bytes() == saved else "fail"

            report = run(m, root, cap_seconds=cap, runner=runner, clock=lambda: now[0])
            # Each run takes 100 seconds. With a cap of 350 the baseline and then two mutants finish by 300, and the third starts at 300.
            got = (len(report["results"]), report["not_run"], len(calls))
            want = (started, 9 - started, started + (1 if started else 0))
            if got != want:
                problems.append(f"cap {cap}: results, not run and test runs are {got}, not {want}")
            if path.read_bytes() != saved:
                problems.append(f"cap {cap}: the checkout is not as it was")
    return problems


def case_the_summary_lists_the_survivors_and_a_survivor_or_an_empty_change_never_fails_the_run_and_a_git_error_does(m):
    problems = []
    base = {"weak/weak.py": "def lt(a, b):\n    ok = None\n    return ok\n", "weak/test_weak.py": "import weak\n",
            "lonely/lonely.py": "def eq(a, b):\n    ok = None\n    return ok\n",
            "red/red.py": "def gt(a, b):\n    ok = None\n    return ok\n", "red/test_red.py": "import red\n"}
    head = {"weak/weak.py": "def lt(a, b):\n    ok = a < b\n    return ok\n", "weak/test_weak.py": "import weak\nassert weak.lt(1, 2) is True\n",
            "lonely/lonely.py": "def eq(a, b):\n    ok = a == b\n    return ok\n",
            "red/red.py": "def gt(a, b):\n    ok = a > b\n    return ok\n", "red/test_red.py": "import red\nassert False\n"}
    head_line = "## Mutation report on the changed lines"
    note = ("A report, not a gate: a survivor is a changed line that every covering test file that could run let through, and it fails "
            "nothing. A survivor with a covering test file that could not run is counted apart, because that file might have caught it.")
    with repo(base, head) as root:
        summary = root / "summary.md"
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = m.main(["--base", "main", "--head", "HEAD", "--root", str(root), "--summary", str(summary)])
        want = [head_line, "", note, "",
                "Mutants: 3. Killed: 0. Survived: 2. Survived with a covering file that could not run: 0. Not judged: 1. Not run (the cap): 0.", "",
                "- red/test_red.py failed on the unmutated code, so it judged no mutant.", "",
                "| File | Line | The change | Test files run | Covering test files that could not run |", "| --- | --- | --- | --- | --- |",
                "| lonely/lonely.py | 2 | `==` to `!=` | none: no test file covers it |  |",
                "| weak/weak.py | 2 | `<` to `<=` | weak/test_weak.py |  |", "",
                "Not judged: every test file that covers these changes failed or ran too long on the unmutated code, so no test looked at them.", "",
                "| File | Line | The change | Covering test files that could not run |", "| --- | --- | --- | --- |",
                "| red/red.py | 2 | `>` to `>=` | red/test_red.py |"]
        got = summary.read_text(encoding="utf-8").splitlines() if summary.exists() else None
        if (code, got, out.getvalue().splitlines(), err.getvalue()) != (0, want, want, ""):
            problems.append(f"two survivors and one not judged: exit {code}, summary {got}, stdout {out.getvalue().splitlines()}, stderr {err.getvalue()!r}")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = m.main(["--base", "no-such-ref", "--head", "HEAD", "--root", str(root), "--summary", str(summary)])
        if code != 2 or out.getvalue() != "" or not err.getvalue().startswith("mutate_changed: git could not read the changes of HEAD against no-such-ref"):
            problems.append(f"a base that is not in the clone: exit {code}, stdout {out.getvalue()!r}, stderr {err.getvalue()!r}")
    with repo({"README.md": "a\n", "x/x.py": "pass\n"}, {"README.md": "b\n"}) as root:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = m.main(["--base", "main", "--head", "HEAD", "--root", str(root), "--summary", ""])
        want = [head_line, "", note, "", "No .py file that is not a test file changed, so there is nothing to mutate."]
        if (code, out.getvalue().splitlines()) != (0, want):
            problems.append(f"no changed .py file: exit {code}, stdout {out.getvalue().splitlines()}")
    return problems


LT_BASE = {"lt/lt.py": "def lt(a, b):\n    ok = None\n    return ok\n", "lt/test_lt.py": "import lt\n"}
LT_HEAD = {"lt/lt.py": "def lt(a, b):\n    ok = a < b\n    return ok\n", "lt/test_lt.py": "import lt\n"}
LT_ROW = ("lt/lt.py", 2, "`<` to `<=`")


def timed_runner(now, first, later):
    """A fake test run on the fake clock: the first run (the unmutated one) takes `first` seconds and each later one `later`. A run
    times out when its limit is shorter."""
    calls = []

    def runner(rel, tree, env, timeout):
        seconds = first if not calls else later
        calls.append(rel)
        now[0] += min(seconds, timeout)
        return "timeout" if seconds > timeout else "pass"
    return runner


def case_a_run_that_the_cap_cut_short_is_not_run_and_never_a_kill_and_a_slow_file_unmutated_judges_nothing(m):
    problems = []
    with repo(LT_BASE, LT_HEAD) as root:
        # (cap, seconds of the unmutated run, seconds of a mutant run, results, not run, unusable)
        for cap, first, later, results, not_run, unusable in (
                (30, 25, 100, [], 1, {}),
                (600, 25, 100, [LT_ROW + ("survived", ["lt/test_lt.py"])], 0, {}),
                (600, 40, 1, [LT_ROW + ("not judged", [])], 0, {"lt/test_lt.py": "ran past its time"})):
            now = [0.0]
            report = run(m, root, cap_seconds=cap, runner=timed_runner(now, first, later), clock=lambda: now[0])
            got = (rows(report), report["not_run"], report["unusable"])
            if got != (results, not_run, unusable):
                problems.append(f"cap {cap}, runs of {first} and {later} seconds: results, not run and unusable are {got}, not {(results, not_run, unusable)} "
                                "(a run that the cap cut short says nothing about the change)")
    return problems


def case_a_mutant_run_that_times_out_under_its_own_limit_is_killed(m):
    problems = []
    with repo(LT_BASE, LT_HEAD) as root:
        now = [0.0]
        calls = []

        def runner(rel, tree, env, timeout):
            calls.append(rel)
            now[0] += 1
            return "pass" if len(calls) == 1 else "timeout"

        report = run(m, root, runner=runner, clock=lambda: now[0])
        if rows(report) != [LT_ROW + ("killed", ["lt/test_lt.py"])]:
            problems.append(f"a mutant that makes the test file run over its limit: {rows(report)}")
    return problems


def case_a_quoted_name_is_a_cover_only_in_the_folder_of_the_changed_file(m):
    problems = []
    base = {"components/one/gate.py": "def lt(a, b):\n    ok = None\n    return ok\n",
            "components/one/tests/test_rules.py": "pass\n", "components/two/test_two.py": "pass\n"}
    head = dict(base, **{"components/one/gate.py": "def lt(a, b):\n    ok = a < b\n    return ok\n",
                         "components/one/tests/test_rules.py": 'rules = {"gate": 1}\nassert False\n',
                         "components/two/test_two.py": 'server = {"server": 1, "gate": 2}\nassert False\n'})
    with repo(base, head) as root:
        report = run(m, root)
        got = (rows(report), [r["could_not_run"] for r in report["results"]], report["unusable"])
        want = ([("components/one/gate.py", 2, "`<` to `<=`", "not judged", [])], [["components/one/tests/test_rules.py"]],
                {"components/one/tests/test_rules.py": "failed"})
        if got != want:
            problems.append(f"a file that holds the quoted name in its own component is a cover and one in another component is not: {got}, not {want}")
    return problems


def case_a_mutant_is_run_from_the_changed_file_and_never_from_a_compiled_copy_of_an_earlier_one(m):
    problems = []
    base = {"stale/stale.py": "def plus(a):\n    ok = None\n    return ok\n", "stale/test_stale.py": "pass\n"}
    head = {"stale/stale.py": "def plus(a):\n    ok = a + 5\n    return ok\n", "stale/test_stale.py": "import stale\nassert stale.plus(1) == 6\n"}
    with repo(base, head) as root:
        def runner(rel, tree, env, timeout):
            # The same size and the same second for the unmutated file and each mutant: a compiled copy of the first run would pass
            # for the next one.
            os.utime(tree / "stale" / "stale.py", (1_700_000_000, 1_700_000_000))
            return m.run_test_file(rel, tree, env, timeout)

        want = [("stale/stale.py", 2, "`5` to `4`", "killed", ["stale/test_stale.py"]),
                ("stale/stale.py", 2, "`5` to `6`", "killed", ["stale/test_stale.py"])]
        got = rows(run(m, root, runner=runner))
        if got != want:
            problems.append(f"two mutants of the same size on one line: {got}, not {want}")
    return problems


def case_a_linked_py_file_is_never_mutated_and_a_name_with_a_space_is(m):
    problems = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as outside_folder:
        outside = pathlib.Path(outside_folder) / "outside.py"
        original = "LIMIT = 3 < 4\n"
        outside.write_bytes(original.encode("utf-8"))
        try:
            os.symlink(str(outside), pathlib.Path(outside_folder) / "probe.py")
            can_link = True
        except (OSError, NotImplementedError):
            can_link = False  # a machine that cannot make a link has no link to follow
        if can_link:
            with repo({"real.py": "ok = None\n"}, {"real.py": "ok = 1 < 2\n"}, links={"link.py": str(outside)}) as root:
                changed = m.changed_lines(root, "main", "HEAD")
                if sorted(changed) != ["real.py"]:
                    problems.append(f"the changed files to mutate are {sorted(changed)}, not only real.py: link.py is a link to a file outside the tree")
                run(m, root)
                if outside.read_bytes() != original.encode("utf-8"):
                    problems.append("a file outside the tree was written")
    spaced = "my dir/a b.py"
    base = {spaced: "def lt(a, b):\n    ok = None\n    return ok\n", "my dir/test_ab.py": "pass\n"}
    head = {spaced: "def lt(a, b):\n    ok = a < b\n    return ok\n",
            "my dir/test_ab.py": ("import os\nimport runpy\nns = runpy.run_path(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'a b.py'))\n"
                                  "assert ns['lt'](1, 2) is True\nassert ns['lt'](2, 2) is False\n")}
    with repo(base, head) as root:
        changed = m.changed_lines(root, "main", "HEAD")
        if changed != {spaced: {2}}:
            problems.append(f"the changed lines of a .py name with a space are {changed}")
        got = rows(run(m, root))
        if got != [(spaced, 2, "`<` to `<=`", "killed", ["my dir/test_ab.py"])]:
            problems.append(f"the results for a .py name with a space are {got}")
    return problems


TWO_FUNCTIONS = "def f(x, y):\n    ok = {0}\n    return ok\n\n\ndef g(x, y):\n    ok = {1}\n    return ok\n"


@contextlib.contextmanager
def two_files_repo():
    """Two files with two functions each. The first function of alpha holds two mutants (`<` and `or`), each other function one, so
    there are 5 mutants, and each test file imports its file."""
    base, head = {}, {}
    for name, first in (("alpha", "x < y or y"), ("beta", "x < y")):
        base[f"{name}/{name}.py"] = TWO_FUNCTIONS.format("None", "None")
        base[f"{name}/test_{name}.py"] = f"import {name}\n"
        head[f"{name}/{name}.py"] = TWO_FUNCTIONS.format(first, "x < y")
        head[f"{name}/test_{name}.py"] = f"import {name}\n"
    with repo(base, head) as root:
        yield root


def case_a_capped_run_takes_the_mutants_in_turn_across_files_and_functions_and_says_how_many_of_each_file_it_did_not_run(m):
    problems = []
    with two_files_repo() as root:
        now = [0.0]

        def runner(rel, tree, env, timeout):
            now[0] += 10
            return "pass"

        # The two baselines take 20 seconds and the run stops starting mutants at 45, so three mutants run. The turn is alpha f, beta f,
        # alpha g. In line order the first file would take the first two, and taking the functions of alpha in line order gives alpha f twice.
        changed = m.changed_lines(root, "main", "HEAD")
        report = m.run_mutants(root, changed, cap_seconds=45, runner=runner, clock=lambda: now[0], workers=1)
        got = ([r[:3] for r in rows(report)], report["not_run"], report["not_run_files"])
        want = ([("alpha/alpha.py", 2, "`<` to `<=`"), ("alpha/alpha.py", 7, "`<` to `<=`"), ("beta/beta.py", 2, "`<` to `<=`")], 2,
                {"alpha/alpha.py": [1, 3], "beta/beta.py": [1, 2]})
        if got != want:
            problems.append(f"results, not run and the files with mutants not run are {got}, not {want}")
        lines = m.summary_lines(report, changed)
        got = [line for line in lines if line.startswith(("Mutants:", "The run stopped", "- "))]
        want = ["Mutants: 5. Killed: 0. Survived: 3. Survived with a covering file that could not run: 0. Not judged: 0. Not run (the cap): 2.",
                "The run stopped starting mutants at its cap, so 2 of 5 mutants were not run, by file:",
                "- alpha/alpha.py: 1 of 3 mutants not run.", "- beta/beta.py: 1 of 2 mutants not run."]
        if got != want:
            problems.append(f"the summary lines about the cap are {got}, not {want}")
    return problems


def case_a_test_file_that_only_shares_the_folder_is_dropped_and_named(m):
    problems = []
    base = {"fold/f.py": "def lt(a, b):\n    ok = None\n    return ok\n", "fold/test_f.py": "pass\n", "fold/test_other.py": "pass\n"}
    head = {"fold/f.py": "def lt(a, b):\n    ok = a < b\n    return ok\n",
            "fold/test_f.py": "import f\nassert f.lt(1, 2) is True\nassert f.lt(2, 2) is False\n", "fold/test_other.py": "assert False\n"}
    with repo(base, head) as root:
        changed = m.changed_lines(root, "main", "HEAD")
        report = run(m, root)
        got = (rows(report), report["unusable"], report["dropped"])
        want = ([("fold/f.py", 2, "`<` to `<=`", "killed", ["fold/test_f.py"])], {}, {"fold/test_other.py": ["fold/f.py"]})
        if got != want:
            problems.append(f"results, unusable and dropped are {got}, not {want}: a test file that only shares the folder covers nothing")
        said = [line for line in m.summary_lines(report, changed) if "only shares" in line]
        line = "- fold/test_other.py only shares the folder of fold/f.py and does not import or name it, so it covers nothing and judged no mutant."
        if said != [line]:
            problems.append(f"the summary lines about a dropped file are {said}, not {[line]}")
    return problems


def case_a_slow_baseline_is_dropped_before_any_mutant_and_no_cover_left_stops_at_once(m):
    problems = []
    base = {"gt/gt.py": "def gt(a, b):\n    ok = None\n    return ok\n", "gt/test_gt.py": "pass\n",
            "lt/lt.py": "def lt(a, b):\n    ok = None\n    return ok\n", "lt/test_lt.py": "pass\n", "lt/test_slow.py": "pass\n"}
    head = {"gt/gt.py": "def gt(a, b):\n    ok = a > b\n    return ok\n", "gt/test_gt.py": "import gt\n",
            "lt/lt.py": "def lt(a, b):\n    ok = a < b\n    return ok\n", "lt/test_lt.py": "import lt\n", "lt/test_slow.py": "import lt\n"}
    with repo(base, head) as root:
        now = [0.0]
        calls = []

        def runner(rel, tree, env, timeout):
            calls.append(rel)
            # A file of exactly 30 seconds judges (the fake times out only past its limit) and one of 31 does not, so the limit is
            # pinned at 30: a limit of 29 fails the first and a limit of 31 or more lets the second through.
            seconds = {"lt/test_slow.py": 31, "lt/test_lt.py": 30}.get(rel, 1)
            now[0] += min(seconds, timeout)
            return "timeout" if seconds > timeout else "pass"

        report = run(m, root, runner=runner, clock=lambda: now[0])
        want = ["gt/test_gt.py", "lt/test_lt.py", "lt/test_slow.py", "gt/test_gt.py", "lt/test_lt.py"]
        if calls != want:
            problems.append(f"the test runs in turn are {calls}, not {want}: every baseline comes before the first mutant, and a slow file runs once")
        got = (rows(report), report["unusable"])
        want = ([("gt/gt.py", 2, "`>` to `>=`", "survived", ["gt/test_gt.py"]), ("lt/lt.py", 2, "`<` to `<=`", "survived", ["lt/test_lt.py"])],
                {"lt/test_slow.py": "ran past its time"})
        if got != want:
            problems.append(f"results and unusable are {got}, not {want}")
    with repo(LT_BASE, LT_HEAD) as root:
        now = [0.0]
        calls = []

        def slow(rel, tree, env, timeout):
            calls.append(rel)
            now[0] += min(40, timeout)
            return "timeout"

        report = run(m, root, runner=slow, clock=lambda: now[0])
        if calls != ["lt/test_lt.py"] or rows(report) != [LT_ROW + ("not judged", [])] or report["not_run"] != 0:
            problems.append(f"the only cover is slow: runs {calls}, results {rows(report)}, not run {report['not_run']}")
    return problems


def case_workers_run_side_by_side_each_in_its_own_copy_and_the_report_is_the_same_for_any_number_of_them(m):
    problems = []
    with two_files_repo() as root:
        names = [f"{name}/{name}.py" for name in ("alpha", "beta")]
        original = {name: (root / name).read_bytes() for name in names}
        lock = threading.Lock()
        gates = {"baseline": threading.Barrier(2), "mutant": threading.Barrier(2)}
        counts = {"baseline": 0, "mutant": 0}
        busy, seen = set(), set()

        def runner(rel, tree, env, timeout):
            changed = [name for name in names if (tree / name).read_bytes() != original[name]]
            kind = "mutant" if changed else "baseline"
            with lock:
                counts[kind] += 1
                first_two = counts[kind] <= 2
                if tree == root or str(tree) in busy:
                    problems.append("a run used the checkout, or a copy that another run was using")
                busy.add(str(tree))
                seen.add(str(tree))
            try:
                if any((root / name).read_bytes() != original[name] for name in names):
                    problems.append("a run saw a mutant in the checkout")
                if first_two:
                    gates[kind].wait(timeout=5)
            except threading.BrokenBarrierError:
                problems.append(f"the first two {kind} runs did not run side by side")
            finally:
                with lock:
                    busy.discard(str(tree))
            return "pass"

        report = run(m, root, runner=runner, workers=2)
        if len(seen) != 2:
            problems.append(f"{len(seen)} copies of the tree were used by 2 workers")
        if any((root / name).read_bytes() != original[name] for name in names):
            problems.append("the checkout is not as it was after the run")
        if report["mutants"] != 5 or len(report["results"]) != 5:
            problems.append(f"{report['mutants']} mutants and {len(report['results'])} results")

        def mixed(rel, tree, env, timeout):
            # The `<=` mutants fail and the `and` mutant passes, so the results differ by mutant, and a report that depended on the order of the workers would differ.
            body = b"".join((tree / name).read_bytes() for name in names)
            return "fail" if b"<=" in body else "pass"

        reports = [run(m, root, runner=mixed, workers=workers) for workers in (1, 2, 4)]
        if reports[0] != reports[1] or reports[0] != reports[2]:
            problems.append(f"the reports of 1, 2 and 4 workers differ: {reports}")
        if {r["status"] for r in reports[0]["results"]} != {"killed", "survived"}:
            problems.append("the runner of this case should kill some mutants and let some through")
    return problems


def case_a_survivor_names_the_cover_that_could_not_run_and_is_counted_apart_from_a_survivor_that_every_cover_let_through(m):
    problems = []
    base = dict(LT_BASE, **{"lt/test_slow.py": "pass\n", "lt/test_red.py": "pass\n"})
    head = dict(LT_HEAD, **{"lt/test_slow.py": "import lt\n", "lt/test_red.py": "import lt\n"})
    with repo(base, head) as root:
        def runner(rel, tree, env, timeout):
            if rel == "lt/test_red.py":
                return "fail"  # an import failure unmutated, the common real case besides a slow file
            seconds = 40 if rel == "lt/test_slow.py" else 1
            return "timeout" if seconds > timeout else "pass"

        changed = m.changed_lines(root, "main", "HEAD")
        report = run(m, root, runner=runner)
        got = (rows(report), [r["could_not_run"] for r in report["results"]], report["unusable"])
        want = ([LT_ROW + ("survived", ["lt/test_lt.py"])], [["lt/test_red.py", "lt/test_slow.py"]],
                {"lt/test_red.py": "failed", "lt/test_slow.py": "ran past its time"})
        if got != want:
            problems.append(f"three covers, one slow and one that fails unmutated: rows, covers that could not run and unusable are {got}, not {want}")
        lines = m.summary_lines(report, changed)
        got = [line for line in lines if line.startswith("Mutants:") or line.startswith("| lt/")]
        want = ["Mutants: 1. Killed: 0. Survived: 0. Survived with a covering file that could not run: 1. Not judged: 0. Not run (the cap): 0.",
                "| lt/lt.py | 2 | `<` to `<=` | lt/test_lt.py | lt/test_red.py, lt/test_slow.py |"]
        if got != want:
            problems.append(f"the summary of that survivor is {got}, not {want}")
        if not any(line.startswith("| File | Line | The change | Test files run | Covering test files that could not run |") for line in lines):
            problems.append("the survivor table has no column for the covering test files that could not run")
    with repo(LT_BASE, LT_HEAD) as root:
        report = run(m, root, runner=lambda rel, tree, env, timeout: "pass")
        if [r["could_not_run"] for r in report["results"]] != [[]]:
            problems.append(f"a survivor that every cover let through lists covers that could not run: {report['results']}")
    # A mutant that a judge killed stays killed when another cover could not run: it is no survivor, partial or plain.
    base = dict(LT_BASE, **{"lt/test_red.py": "pass\n"})
    head = dict(LT_HEAD, **{"lt/test_red.py": "import lt\n"})
    with repo(base, head) as root:
        def runner(rel, tree, env, timeout):
            if rel == "lt/test_red.py":
                return "fail"
            return "fail" if b"<=" in (tree / "lt" / "lt.py").read_bytes() else "pass"

        changed = m.changed_lines(root, "main", "HEAD")
        report = run(m, root, runner=runner)
        got = (rows(report), [r["could_not_run"] for r in report["results"]])
        want = ([LT_ROW + ("killed", ["lt/test_lt.py"])], [["lt/test_red.py"]])
        if got != want:
            problems.append(f"a killed mutant with a red cover: rows and covers that could not run are {got}, not {want}")
        lines = m.summary_lines(report, changed)
        got = [line for line in lines if line.startswith("Mutants:") or line.startswith("| lt/")]
        want = ["Mutants: 1. Killed: 1. Survived: 0. Survived with a covering file that could not run: 0. Not judged: 0. Not run (the cap): 0."]
        if got != want:
            problems.append(f"the summary of a killed mutant with a red cover is {got}, not {want}")
    return problems


def case_a_test_file_run_by_the_real_runner_sees_no_cache_prefix(m):
    """One short real subprocess through run_test_file: a fake runner never sees what run_test_file itself adds to the env or the
    command, so a cache prefix set there passes every other case."""
    problems = []
    probe = "import sys\nimport lt\nsys.exit(0 if sys.pycache_prefix is None else 1)\n"
    base = dict(LT_BASE, **{"lt/test_lt.py": "pass\n"})
    head = dict(LT_HEAD, **{"lt/test_lt.py": probe})
    with repo(base, head) as root:
        report = run(m, root)
        got = (rows(report), report["unusable"])
        want = ([LT_ROW + ("survived", ["lt/test_lt.py"])], {})
        if got != want:
            problems.append(f"a test file that exits 1 when sys.pycache_prefix is set: rows and unusable are {got}, not {want}")
    return problems


def case_every_run_gets_no_compiled_cache_and_the_copy_of_the_tree_holds_no_compiled_file(m):
    problems = []
    seen = []
    old = os.environ.get("PYTHONPYCACHEPREFIX")
    # A cache prefix in the caller's own environment must not reach a run either.
    os.environ["PYTHONPYCACHEPREFIX"] = str(pathlib.Path(tempfile.gettempdir()) / "cache-of-the-caller")
    try:
        with repo(LT_BASE, LT_HEAD) as root:
            write(root, {"lt/__pycache__/lt.cpython-310.pyc": "stale"})

            def runner(rel, tree, env, timeout):
                seen.append((env.get("PYTHONDONTWRITEBYTECODE"), "PYTHONPYCACHEPREFIX" in env, (tree / "lt" / "__pycache__").exists()))
                return "pass"

            run(m, root, runner=runner)
    finally:
        if old is None:
            os.environ.pop("PYTHONPYCACHEPREFIX", None)
        else:
            os.environ["PYTHONPYCACHEPREFIX"] = old
    if seen != [("1", False, False)] * 2:
        problems.append(f"(PYTHONDONTWRITEBYTECODE, a cache prefix set, a __pycache__ folder in the copy) of the baseline and the mutant run: {seen}")
    return problems


def case_the_pool_is_one_worker_for_each_usable_core_at_most_four_and_main_passes_the_number_asked_for_on(m):
    problems = []
    for affinity, count, want in ((None, 2, 2), (None, 100, 4), (None, 1, 1), ({0, 1}, 64, 2), ({0, 1, 2, 3, 4, 5, 6, 7}, 2, 4)):
        # `affinity` None is a platform with no sched_getaffinity, so the count of the host is all there is.
        with unittest.mock.patch.object(os, "cpu_count", return_value=count), \
                unittest.mock.patch.object(os, "sched_getaffinity", create=True, new=None if affinity is None else (lambda pid, mask=affinity: mask)):
            got = (m.worker_count(), m.worker_count(3), m.worker_count(0))
        if got != (want, 3, 1):
            problems.append(f"affinity {affinity}, cpu_count {count}: worker_count() and with 3 and with 0 are {got}, not {(want, 3, 1)}")
    with repo(LT_BASE, LT_HEAD) as root:
        seen = []
        original = m.run_mutants

        def fake(root_, changed, **options):
            seen.append(options.get("workers", "not passed"))
            return {"results": [], "mutants": 0, "not_run": 0}

        m.run_mutants = fake
        try:
            for argv, want in ((["--workers", "3"], 3), ([], None)):
                with contextlib.redirect_stdout(io.StringIO()):
                    code = m.main(["--base", "main", "--head", "HEAD", "--root", str(root), "--summary", "", *argv])
                if code != 0:
                    problems.append(f"main {argv}: exit {code}")
                if seen[-1:] != [want]:
                    problems.append(f"main {argv} passed workers {seen[-1:]}, not {[want]}")
        finally:
            m.run_mutants = original
    return problems


CASES = [
    case_a_test_that_catches_each_kind_of_mutant_kills_it_and_a_test_file_is_never_mutated,
    case_a_survivor_is_listed_with_the_files_that_ran_and_a_line_with_no_test_survives_with_none_and_a_red_test_leaves_it_not_judged,
    case_a_test_file_of_another_folder_covers_a_file_only_when_it_names_it,
    case_an_unchanged_line_is_never_mutated,
    case_the_file_is_put_back_in_the_copy_after_each_mutant_and_the_checkout_is_never_written,
    case_the_cap_stops_new_mutants_and_counts_the_rest,
    case_the_summary_lists_the_survivors_and_a_survivor_or_an_empty_change_never_fails_the_run_and_a_git_error_does,
    case_a_run_that_the_cap_cut_short_is_not_run_and_never_a_kill_and_a_slow_file_unmutated_judges_nothing,
    case_a_mutant_run_that_times_out_under_its_own_limit_is_killed,
    case_a_quoted_name_is_a_cover_only_in_the_folder_of_the_changed_file,
    case_a_mutant_is_run_from_the_changed_file_and_never_from_a_compiled_copy_of_an_earlier_one,
    case_a_linked_py_file_is_never_mutated_and_a_name_with_a_space_is,
    case_a_capped_run_takes_the_mutants_in_turn_across_files_and_functions_and_says_how_many_of_each_file_it_did_not_run,
    case_a_test_file_that_only_shares_the_folder_is_dropped_and_named,
    case_a_slow_baseline_is_dropped_before_any_mutant_and_no_cover_left_stops_at_once,
    case_workers_run_side_by_side_each_in_its_own_copy_and_the_report_is_the_same_for_any_number_of_them,
    case_a_survivor_names_the_cover_that_could_not_run_and_is_counted_apart_from_a_survivor_that_every_cover_let_through,
    case_every_run_gets_no_compiled_cache_and_the_copy_of_the_tree_holds_no_compiled_file,
    case_a_test_file_run_by_the_real_runner_sees_no_cache_prefix,
    case_the_pool_is_one_worker_for_each_usable_core_at_most_four_and_main_passes_the_number_asked_for_on,
]
CASES_BY_NAME = {case.__name__: case for case in CASES}

KINDS_CASE = case_a_test_that_catches_each_kind_of_mutant_kills_it_and_a_test_file_is_never_mutated.__name__
SURVIVOR_CASE = case_a_survivor_is_listed_with_the_files_that_ran_and_a_line_with_no_test_survives_with_none_and_a_red_test_leaves_it_not_judged.__name__
NAMES_CASE = case_a_test_file_of_another_folder_covers_a_file_only_when_it_names_it.__name__
UNCHANGED_CASE = case_an_unchanged_line_is_never_mutated.__name__
RESTORE_CASE = case_the_file_is_put_back_in_the_copy_after_each_mutant_and_the_checkout_is_never_written.__name__
CAP_CASE = case_the_cap_stops_new_mutants_and_counts_the_rest.__name__
SUMMARY_CASE = case_the_summary_lists_the_survivors_and_a_survivor_or_an_empty_change_never_fails_the_run_and_a_git_error_does.__name__
CUT_CASE = case_a_run_that_the_cap_cut_short_is_not_run_and_never_a_kill_and_a_slow_file_unmutated_judges_nothing.__name__
TIMEOUT_CASE = case_a_mutant_run_that_times_out_under_its_own_limit_is_killed.__name__
QUOTED_CASE = case_a_quoted_name_is_a_cover_only_in_the_folder_of_the_changed_file.__name__
STALE_CASE = case_a_mutant_is_run_from_the_changed_file_and_never_from_a_compiled_copy_of_an_earlier_one.__name__
LINK_CASE = case_a_linked_py_file_is_never_mutated_and_a_name_with_a_space_is.__name__
SPREAD_CASE = case_a_capped_run_takes_the_mutants_in_turn_across_files_and_functions_and_says_how_many_of_each_file_it_did_not_run.__name__
FOLDER_CASE = case_a_test_file_that_only_shares_the_folder_is_dropped_and_named.__name__
SLOW_CASE = case_a_slow_baseline_is_dropped_before_any_mutant_and_no_cover_left_stops_at_once.__name__
WORKERS_CASE = case_workers_run_side_by_side_each_in_its_own_copy_and_the_report_is_the_same_for_any_number_of_them.__name__
COVER_CASE = case_a_survivor_names_the_cover_that_could_not_run_and_is_counted_apart_from_a_survivor_that_every_cover_let_through.__name__
ENV_CASE = case_every_run_gets_no_compiled_cache_and_the_copy_of_the_tree_holds_no_compiled_file.__name__
REAL_RUN_CASE = case_a_test_file_run_by_the_real_runner_sees_no_cache_prefix.__name__
POOL_CASE = case_the_pool_is_one_worker_for_each_usable_core_at_most_four_and_main_passes_the_number_asked_for_on.__name__

# (name, the text of the script that it replaces, the text that goes in, the case that must fail on it)
PLANTS = [
    ("an unchanged line is mutated", "if row in changed and text[start:end] != replacement:", "if text[start:end] != replacement:", UNCHANGED_CASE),
    ("a test file and a support file of a tests folder are mutated", "    return named or any(folder in parts[:-1] for folder in TEST_FOLDERS)",
     "    return False", KINDS_CASE),
    ("a survivor is counted as killed", '        return "survived", ran\n', '        return "killed", ran\n', SURVIVOR_CASE),
    ("the file is not put back", "    finally:\n        path.write_bytes(saved)", "    finally:\n        pass", RESTORE_CASE),
    ("the cap is not checked before a test file runs", "            if clock() >= deadline:\n                return None, []",
     "            if False:\n                return None, []", CAP_CASE),
    ("the cap is not checked before an unmutated run", "            if clock() >= deadline:\n                return CUT, None",
     "            if False:\n                return CUT, None", CAP_CASE),
    ("a test file that fails unmutated judges the mutants", '            if status == "pass":\n                return seconds, None\n',
     '            if True:\n                return seconds, None\n', SURVIVOR_CASE),
    ("every test file of the tree covers every file", "        if names.search(body) or (near and quoted.search(body)):", "        if True:", NAMES_CASE),
    ("a quoted name in any folder makes a test file a cover", "(near and quoted.search(body))", "quoted.search(body)", QUOTED_CASE),
    ("a run that the cap cut short counts as a kill", '            if status == "timeout" and cut:\n                return None, []',
     '            if False:\n                return None, []', CUT_CASE),
    ("a mutant that no test judged is a survivor", '("not judged" if blocked else "survived")', '"survived"', SURVIVOR_CASE),
    ("a timeout of a mutant run is a survivor", '            if status != "pass":\n                return "killed", ran',
     '            if status == "fail":\n                return "killed", ran', TIMEOUT_CASE),
    ("the run writes compiled copies and reads them back", '        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")\n',
     '        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX")}\n', STALE_CASE),
    ("the run writes compiled copies and reads them back, case of the env", '        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")\n',
     '        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX")}\n', ENV_CASE),
    ("a cache prefix is set again", '        env.pop("PYTHONPYCACHEPREFIX", None)\n',
     '        env["PYTHONPYCACHEPREFIX"] = str(pathlib.Path(scratch) / "cache")\n', ENV_CASE),
    ("the compiled files of the checkout are copied", 'ignore=shutil.ignore_patterns(".git", "__pycache__"))', 'ignore=shutil.ignore_patterns(".git"))',
     ENV_CASE),
    ("a survivor lists no cover that could not run", "            return status, ran, [test for test in blocked if baseline[test] is None]", "            return status, ran, []",
     COVER_CASE),
    ("a survivor row puts the covers that could not run in the cell of the files that ran", "{cell(', '.join(row['tests']) or 'none: no test file covers it')} ",
     "{cell(', '.join(row['tests'] + row['could_not_run']) or 'none: no test file covers it')} ", COVER_CASE),
    ("a survivor with a cover that could not run counts as a plain survivor", "Survived: {len(survived) - len(partial)}. ", "Survived: {len(survived)}. ",
     COVER_CASE),
    ("the default is one worker", "    return max(1, min(MAX_WORKERS, usable_cores()))", "    return 1", POOL_CASE),
    ("the pool has no cap", "min(MAX_WORKERS, usable_cores())", "usable_cores()", POOL_CASE),
    ("the cap of the pool is 64", "MAX_WORKERS = 4\n", "MAX_WORKERS = 64\n", POOL_CASE),
    ("the pool counts the cores of the host and not the usable ones", "    return len(getter(0)) if getter else (os.cpu_count() or 1)",
     "    return os.cpu_count() or 1", POOL_CASE),
    ("main drops --workers", "cap_seconds=args.cap_seconds, workers=args.workers)", "cap_seconds=args.cap_seconds)", POOL_CASE),
    ("the baseline limit is 26 seconds", "BASELINE_SECONDS = 30\n", "BASELINE_SECONDS = 26\n", SLOW_CASE),
    ("the baseline limit is 39 seconds", "BASELINE_SECONDS = 30\n", "BASELINE_SECONDS = 39\n", SLOW_CASE),
    ("the baseline limit is 29 seconds", "BASELINE_SECONDS = 30\n", "BASELINE_SECONDS = 29\n", SLOW_CASE),
    ("a survivor names only the covers that ran past their time", "            return status, ran, [test for test in blocked if baseline[test] is None]",
     '            return status, ran, [test for test in blocked if baseline[test] is None and report["unusable"][test] == "ran past its time"]',
     COVER_CASE),
    ("a killed mutant with a cover that could not run joins the survivors", "            return status, ran, [test for test in blocked if baseline[test] is None]",
     '            return ("survived" if any(baseline[test] is None for test in blocked) else status), ran, [test for test in blocked if baseline[test] is None]',
     COVER_CASE),
    ("the partial survivors are picked from every judged row", '    partial = [r for r in survived if r["could_not_run"]]',
     '    partial = [r for r in results if r["could_not_run"]]', COVER_CASE),
    ("the run of a test file sets a cache prefix by the env", "        run = subprocess.run([sys.executable, rel], cwd=root, env=env, capture_output=True, timeout=timeout)",
     "        run = subprocess.run([sys.executable, rel], cwd=root, env=dict(env, PYTHONPYCACHEPREFIX=str(root)), capture_output=True, timeout=timeout)",
     REAL_RUN_CASE),
    ("the run of a test file sets a cache prefix by an option", "        run = subprocess.run([sys.executable, rel], cwd=root, env=env, capture_output=True, timeout=timeout)",
     '        run = subprocess.run([sys.executable, "-X", f"pycache_prefix={root}", rel], cwd=root, env=env, capture_output=True, timeout=timeout)',
     REAL_RUN_CASE),
    ("a linked file is mutated", "if not leaves_the_tree(tree, rel)}", "if True}", LINK_CASE),
    ("a name with a space is dropped", "current = names[index] if index < len(names) else None",
     'current = names[index] if index < len(names) and " " not in names[index] else None', LINK_CASE),
    ("the mutants run in line order", "    work = spread(work)\n", "", SPREAD_CASE),
    ("the sentence that says how many mutants were not run is dropped",
     "        lines.append(f\"The run stopped starting mutants at its cap, so {report['not_run']} of {report['mutants']} mutants were not run, by file:\")\n",
     "        pass\n", SPREAD_CASE),
    ("the count of mutants not run prints 0", "Not run (the cap): {report['not_run']}.", "Not run (the cap): 0.", SPREAD_CASE),
    ("the mutants not run of each file are not listed", '            lines.append(f"- {rel}: {count} of {made} mutants not run.")', "            pass", SPREAD_CASE),
    ("the functions of a file run in line order",
     "per_file.setdefault(item[0].path, {}).setdefault(item[0].scope, []).append(item)",
     "per_file.setdefault(item[0].path, {}).setdefault(0, []).append(item)", SPREAD_CASE),
    ("a test file that only shares the folder covers", "        if names.search(body) or (near and quoted.search(body)):",
     "        if names.search(body) or (near and quoted.search(body)) or pathlib.PurePosixPath(test).parent == path.parent:", FOLDER_CASE),
    ("the summary does not name a dropped file", '    for test, names in sorted(report["dropped"].items()):', "    for test, names in []:", FOLDER_CASE),
    ("the baseline limit is 60 seconds", "BASELINE_SECONDS = 30\n", "BASELINE_SECONDS = 60\n", SLOW_CASE),
    ("the baselines run one at a time", "fan_out(baseline_of, needed, count)", "fan_out(baseline_of, needed, 1)", WORKERS_CASE),
    ("the mutants run one at a time", "outcomes = fan_out(judge, work, count)", "outcomes = fan_out(judge, work, 1)", WORKERS_CASE),
    ("the workers share one copy of the tree", "for number in range(min(count, max(len(needed), len(work))) if needed else 0):",
     "for number in range(1 if needed else 0):", WORKERS_CASE),
    ("a mutant is written into the checkout", "status, ran = run_one(tree, mutant, saved, text,", "status, ran = run_one(root, mutant, saved, text,",
     WORKERS_CASE),
    ("a survivor fails the run", "    return 0\n\n\nif __name__", '    return 1 if any(r["status"] == "survived" for r in report["results"]) else 0\n\n\nif __name__',
     SUMMARY_CASE),
    ("a git error does not fail the run", '        print(f"mutate_changed: {error}", file=sys.stderr)\n        return 2', '        print(f"mutate_changed: {error}", file=sys.stderr)\n        return 0',
     SUMMARY_CASE),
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

    def test_the_script_parses_as_python_3_10(self):
        ast.parse(SOURCE.read_text(encoding="utf-8"), feature_version=(3, 10))
        ast.parse(pathlib.Path(__file__).read_text(encoding="utf-8"), feature_version=(3, 10))


if __name__ == "__main__":
    unittest.main()
