"""A mutation report on the changed lines of a pull request (#673): a report, never a gate.

    python tools/mutate_changed.py --base origin/main --head HEAD

Reads the lines that HEAD changed against the merge base of BASE and HEAD (`git diff -U0`) in each .py file that is not a test
file. For each changed line it makes the mutants that the syntax tree allows there:

- a comparison operator flipped (< and <=, > and >=, == and !=, is and is not, in and not in)
- `and` and `or` swapped
- a `not` dropped
- an integer constant plus one and minus one
- `return <expr>` turned into `return None`
- `True` turned into `False`

A mutant is written into a copy of the tree (one copy for each worker, never the checkout itself), the test files that cover that
file run against it, and the file is put back in the copy whatever happens.
A mutant that makes any covering test file fail (or run over its own limit) is killed. One that every covering test file lets through
survived: no test caught that change (a survivor that a covering file could not run for is counted apart, as that file might have
caught it). A run that the cap shortened and that then timed out says nothing about the change, so that
mutant is not run (#673): the cap never makes a kill. A mutant whose covering test files all failed or ran too long on the unmutated
code is not judged (no test looked at it), apart from a survivor and from a line that no test file covers. A survivor and a mutant that
was not judged are listed in the run summary (file, line, the change, the test files that ran or that could not) and never fail the
run: only a script error does (exit 2).

Which test files cover a file: the selection of tools/ci_select.py for that one changed path (`select`, called as it is, so a
change to its rules follows here), narrowed to the files that import it or name its .py file, or (a quoted name only) that sit in its
component or engine folder. A test file that only sits in the same folder and does not import or name the file is no cover, and the
summary names it (#673). A test file that fails (or takes over 30 seconds) before anything is mutated is no judge, so it is left out
and listed. The two server files and the files that ci_select.py skips are left out too.

The unmutated run of every covering test file comes first, side by side. Then the mutants run side by side, one worker for each core
(at most 4), each in its own copy of the tree, and their results are merged in a fixed order, so the report is the same for any number
of workers. The mutants run in turn across the files and, within a file, across its functions, so the cap does not spend itself on the
top of the first file. The run stops starting mutants after --cap-seconds (600 by default, baseline runs included) and says how many it
did not run, for each file.
Python 3.10 or later, standard library only.
"""

import argparse
import ast
import bisect
import concurrent.futures
import io
import os
import pathlib
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tokenize

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import ci_select  # noqa: E402

CAP_SECONDS = 600
# The most that one run of one test file may take, and the least. A mutant can make a loop that never ends, so a file gets five
# times what it took unmutated (and is killed when it runs over).
MAX_FILE_SECONDS = 120
# A test file that takes longer than this unmutated is no judge: each mutant would cost more than the cap allows. A scratch run (#673)
# had four of ten covering files run their whole 60 seconds and judge nothing (240 of the 600), while the six that judged left 372 seconds
# for the baselines and four mutants, so a judge took about 15 seconds or less. 30 is twice that, and a file over it judges nothing.
BASELINE_SECONDS = 30
# baseline_of drops the cut flag of limit(): that is safe only while BASELINE_SECONDS does not pass GRACE_SECONDS (a baseline starts
# before the cap, so the cap leaves it at least GRACE_SECONDS, and a timeout at the limit then always means the file is slow).
# The most workers: each runs the mutants in its own copy of the tree.
MAX_WORKERS = 4
MIN_FILE_SECONDS = 20
# A run in flight at the cap may take this much longer, so the job's own timeout stays out of reach.
GRACE_SECONDS = 30
SUMMARY_ROWS = 200
TEST_FOLDERS = ("tests", "test-data")

COMPARE = {
    ast.Lt: ("<", "<="), ast.LtE: ("<=", "<"), ast.Gt: (">", ">="), ast.GtE: (">=", ">"), ast.Eq: ("==", "!="),
    ast.NotEq: ("!=", "=="), ast.Is: ("is", "is not"), ast.IsNot: ("is not", "is"), ast.In: ("in", "not in"),
    ast.NotIn: ("not in", "in"),
}
BOOL = {ast.And: ("and", "or"), ast.Or: ("or", "and")}


class Mutant:
    """One change of one file: the text of [start, end) becomes `replacement`. `line` is where the change sits."""

    def __init__(self, path, line, before, after, start, end, replacement, scope=0):
        self.path, self.line, self.before, self.after = path, line, before, after
        self.start, self.end, self.replacement = start, end, replacement
        # The line of the innermost function that holds the change (0 at the top of the module), for the order the cap spreads over.
        self.scope = scope

    @property
    def change(self):
        return f"`{self.before}` dropped" if self.after == "" else f"`{self.before}` to `{self.after}`"

    def apply(self, text):
        return text[:self.start] + self.replacement + text[self.end:]


class Source:
    """The text of a file with what the mutants need: where each line starts and the operator and name tokens with their offsets."""

    def __init__(self, text):
        self.text = text
        self.lines = text.split("\n")
        self.starts = [0]
        for line in self.lines[:-1]:
            self.starts.append(self.starts[-1] + len(line) + 1)
        self.tokens = []
        try:
            for tok in tokenize.generate_tokens(io.StringIO(text).readline):
                if tok.type in (tokenize.OP, tokenize.NAME):
                    self.tokens.append((self.starts[tok.start[0] - 1] + tok.start[1], self.starts[tok.end[0] - 1] + tok.end[1], tok.string,
                                        tok.start[0]))
        except (tokenize.TokenError, SyntaxError):
            pass
        self.token_starts = [t[0] for t in self.tokens]

    def start_of(self, node):
        return self.offset(node.lineno, node.col_offset)

    def end_of(self, node):
        return self.offset(node.end_lineno, node.end_col_offset)

    def offset(self, row, byte_col):
        # ast counts columns in UTF-8 bytes, the text in characters.
        line = self.lines[row - 1]
        return self.starts[row - 1] + len(line.encode("utf-8")[:byte_col].decode("utf-8", "ignore"))

    def find(self, low, high, words):
        """(start, end, row) of the first run of tokens spelling `words` that lies inside [low, high), or None."""
        i = bisect.bisect_left(self.token_starts, low)
        while i + len(words) <= len(self.tokens) and self.tokens[i][0] < high:
            run = self.tokens[i:i + len(words)]
            if [t[2] for t in run] == list(words) and run[-1][1] <= high:
                return run[0][0], run[-1][1], run[0][3]
            i += 1
        return None


def make_mutants(rel, text, changed):
    """The mutants of one file on the lines in `changed` (a set of line numbers), in the order of the text. A mutant whose result
    does not parse is not made. A line that is not in `changed` is never touched."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    src = Source(text)
    found = {}

    def add(row, start, end, replacement, before, after):
        if row in changed and text[start:end] != replacement:
            found.setdefault((start, end, replacement), (row, before, after))

    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            operands = [node.left] + node.comparators
            for i, op in enumerate(node.ops):
                if type(op) not in COMPARE:
                    continue
                before, after = COMPARE[type(op)]
                spot = src.find(src.end_of(operands[i]), src.start_of(operands[i + 1]), before.split())
                if spot:
                    add(spot[2], spot[0], spot[1], after, before, after)
        elif isinstance(node, ast.BoolOp):
            before, after = BOOL[type(node.op)]
            for left, right in zip(node.values, node.values[1:]):
                spot = src.find(src.end_of(left), src.start_of(right), [before])
                if spot:
                    add(spot[2], spot[0], spot[1], after, before, after)
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            start = src.start_of(node)
            if text[start:start + 3] == "not":
                end = start + 3
                while end < len(text) and text[end] in " \t":
                    end += 1
                add(node.lineno, start, end, "", "not", "")
        elif isinstance(node, ast.Constant) and type(node.value) is int:
            start, end = src.start_of(node), src.end_of(node)
            try:
                same = int(text[start:end].replace("_", ""), 0) == node.value
            except ValueError:
                same = False
            if same:
                for new in (node.value + 1, node.value - 1):
                    add(node.lineno, start, end, str(new), str(node.value), str(new))
        elif isinstance(node, ast.Constant) and node.value is True:
            start, end = src.start_of(node), src.end_of(node)
            if text[start:end] == "True":
                add(node.lineno, start, end, "False", "True", "False")
        elif isinstance(node, ast.Return) and node.value is not None:
            if not (isinstance(node.value, ast.Constant) and node.value.value is None):
                start, end = src.start_of(node.value), src.end_of(node.value)
                shown = " ".join(text[start:end].split())
                shown = shown if len(shown) <= 40 else shown[:37] + "..."
                add(node.lineno, start, end, "None", f"return {shown}", "return None")

    spans = [(n.lineno, n.end_lineno) for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    mutants = []
    for (start, end, replacement), (row, before, after) in sorted(found.items(), key=lambda kv: (kv[1][0], kv[0])):
        mutant = Mutant(rel, row, before, after, start, end, replacement, max([first for first, last in spans if first <= row <= last], default=0))
        try:
            ast.parse(mutant.apply(text))
        except (SyntaxError, ValueError):
            continue
        mutants.append(mutant)
    return mutants


def is_test_path(rel):
    """True for a test file and for the support files in a tests folder (fakes and hosts): none of them is mutated. The program that
    a test file tests but whose name looks like a test (ci_select.NOT_TESTS) is code."""
    parts = pathlib.PurePosixPath(rel).parts
    named = ci_select.looks_like_test(parts[-1]) and rel not in ci_select.NOT_TESTS
    return named or any(folder in parts[:-1] for folder in TEST_FOLDERS)


def leaves_the_tree(tree, rel):
    """True when a changed path is a link, or lands outside the tree once links are followed: a mutant written there would change a
    file that is not part of the pull request."""
    path = tree / rel
    return path.is_symlink() or not path.resolve().is_relative_to(tree)


def changed_lines(root, base, head):
    """{path: set of line numbers} of the lines of each .py file (not a test file, not a link) that HEAD added or changed since the
    merge base of base and head. Raises RuntimeError when git cannot say."""
    flags = ["-c", "core.quotepath=off", "diff", "--no-color", "--no-renames", "--diff-filter=AM"]
    try:
        fork = subprocess.run(["git", "merge-base", base, head], cwd=root, capture_output=True, text=True, check=True, timeout=60)
        diff = subprocess.run(["git", *flags, "-U0", fork.stdout.strip(), head, "--", "*.py"], cwd=root, capture_output=True, check=True,
                              timeout=120)
        # The names come from -z, never from the `+++` lines: git ends a `+++` name that holds a space with a tab and quotes one that
        # holds a quote or a control character, and either read as a file that is not a .py file. The patch lists the files in the
        # order of this list.
        listed = subprocess.run(["git", *flags, "--name-only", "-z", fork.stdout.strip(), head, "--", "*.py"], cwd=root,
                                capture_output=True, check=True, timeout=120)
    except (subprocess.SubprocessError, OSError) as error:
        raise RuntimeError(f"git could not read the changes of {head} against {base}: {error}") from error
    names = [name for name in listed.stdout.decode("utf-8", "replace").split("\0") if name]
    result, current, index = {}, None, -1
    # split on "\n" only: splitlines would also cut a changed line at a form feed or a line separator inside it.
    for line in diff.stdout.decode("utf-8", "replace").split("\n"):
        if line.startswith("diff --git "):
            index += 1
            current = names[index] if index < len(names) else None
            if current is not None and (is_test_path(current) or not current.endswith(".py")):
                current = None
        elif line.startswith("@@"):
            hunk = re.match(r"@@ -\S+ \+(\d+)(?:,(\d+))? @@", line) if current is not None else None
            if hunk:
                first, count = int(hunk.group(1)), int(hunk.group(2) if hunk.group(2) is not None else 1)
                if count:
                    result.setdefault(current, set()).update(range(first, first + count))
    tree = pathlib.Path(root).resolve()
    return {rel: lines for rel, lines in result.items() if not leaves_the_tree(tree, rel)}


def folder_of(rel):
    """The component or engine folder of a path: its first two folders under components or engines, else its first folder."""
    parts = pathlib.PurePosixPath(rel).parts[:-1]
    return parts[:2] if parts and parts[0] in ("components", "engines") else parts[:1]


def covering_tests(rel, tests, root):
    """The test files that cover one changed file: ci_select's selection for that path, narrowed to the files of the same folder and
    to the files that import it or name its .py file, and, for a file of its own component or engine folder, one that holds its name
    in quotes. A quoted name in another folder is a word in a string (a dict key called "gate"), not a reference, so it is no cover.
    A test file that only sits in the same folder, and neither imports nor names the file, is no cover either (#673): it would run for
    every mutant and judge nothing. The two server files and the skipped files are left out.
    Returns (the covering test files, the test files of the same folder that were dropped for not naming the file)."""
    chosen = ci_select.select([rel], tests, "changed")[0]
    path = pathlib.PurePosixPath(rel)
    stem = re.escape(path.stem)
    names = re.compile(rf"\b{stem}\.py\b|\b(?:import|from)\s+(?:[\w.]+\.)?{stem}\b")
    quoted = re.compile(rf"[\"']{stem}[\"']")
    covering, dropped = [], []
    for test in chosen:
        if test in ci_select.SKIPPED or test in ci_select.SQL_FILES:
            continue
        try:
            body = (pathlib.Path(root) / test).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        near = bool(folder_of(rel)) and folder_of(test) == folder_of(rel)
        if names.search(body) or (near and quoted.search(body)):
            covering.append(test)
        elif pathlib.PurePosixPath(test).parent == path.parent:
            dropped.append(test)
    return covering, dropped


def run_test_file(rel, root, env, timeout):
    """'pass', 'fail' or 'timeout' for one test file run as a script from the root of the tree."""
    try:
        run = subprocess.run([sys.executable, rel], cwd=root, env=env, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return "timeout"
    return "pass" if run.returncode == 0 else "fail"


# The baseline of a test file that the cap kept from running: no verdict on the file, so it is neither a judge nor a failure.
CUT = object()


def interleave(groups):
    """The items of each group in turn: the first of each, then the second of each, and so on."""
    groups = [list(group) for group in groups]
    return [group[i] for i in range(max(map(len, groups), default=0)) for group in groups if i < len(group)]


def spread(work):
    """The mutants in turn across the files (in the order of their names) and, inside a file, in turn across its functions, so a run
    that the cap stops has looked at every file and not only at the top of the first one."""
    per_file = {}
    for item in work:
        per_file.setdefault(item[0].path, {}).setdefault(item[0].scope, []).append(item)
    return interleave([interleave([scopes[scope] for scope in sorted(scopes)]) for _, scopes in sorted(per_file.items())])


def usable_cores():
    """The cores this process may run on: the affinity mask where the platform has one (a container or taskset narrows it, and
    os.cpu_count() still counts the host), else the count of the host."""
    getter = getattr(os, "sched_getaffinity", None)
    return len(getter(0)) if getter else (os.cpu_count() or 1)


def worker_count(workers=None):
    """How many workers run at once: one per usable core, at most MAX_WORKERS, or the number asked for."""
    if workers is not None:
        return max(1, workers)
    return max(1, min(MAX_WORKERS, usable_cores()))


def fan_out(function, items, count):
    """[function(item) for each item], with `count` calls at once, in the order of the items whatever the order they finish in."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=count) as pool:
        return list(pool.map(function, items))


def run_mutants(root, changed, cap_seconds=CAP_SECONDS, runner=run_test_file, clock=time.monotonic, tests=None, workers=None):
    """Run every mutant of every changed file and return the report, with the results in the order of file and line:
    {"results": [{"file", "line", "change", "tests" (the files that ran), "could_not_run" (the covering files that failed or ran too
                  long unmutated, for a mutant that was not judged and for a survivor), "status" (killed, survived or not judged)}],
     "not_run": the mutants not started or not finished when the cap came, "not_run_files": {file: [not run, made]},
     "unusable": {test file: why}, "dropped": {test file: the changed files it only shares a folder with}, "mutants": all made}.
    The unmutated run of every covering test file comes first, `workers` at a time (one per core, at most MAX_WORKERS by default).
    Then the mutants run `workers` at a time, each worker in its own copy of the tree: a mutant is written into the copy and never
    into `root`. The results are merged in the order of the mutants, so the report is the same for any number of workers."""
    root = pathlib.Path(root)
    tests = ci_select.find_test_files(root) if tests is None else tests
    deadline = clock() + cap_seconds
    work = []
    for rel in sorted(changed):
        raw = (root / rel).read_bytes()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        for mutant in make_mutants(rel, text, changed[rel]):
            work.append((mutant, raw, text))
    work = spread(work)
    made, left = {}, {}
    for mutant, _, _ in work:
        made[mutant.path] = made.get(mutant.path, 0) + 1
    covers, dropped = {}, {}
    for rel in sorted(made):
        covers[rel], not_naming = covering_tests(rel, tests, root)
        for test in not_naming:
            dropped.setdefault(test, []).append(rel)
    report = {"results": [], "not_run": 0, "not_run_files": {}, "unusable": {}, "dropped": dropped, "mutants": len(work)}
    needed = sorted({test for rel in covers for test in covers[rel]})
    count = worker_count(workers)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as scratch:
        # Nothing writes a compiled file, so a compiled copy of the file from an earlier mutant (same size, same second) is never read
        # back. No cache prefix is set: a prefix that points at an empty folder makes every Python process compile the standard library
        # and each package it imports from source, and a scratch run (#673) saw that take an 11 s test file past 31 s.
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        env.pop("PYTHONPYCACHEPREFIX", None)
        # One copy of the tree for each worker, without .git (no test file reads it) and without the compiled files of the checkout
        # (none is read). A worker takes a copy for a run and puts it back.
        trees = queue.Queue()
        for number in range(min(count, max(len(needed), len(work))) if needed else 0):
            copy = pathlib.Path(scratch) / f"tree{number}"
            shutil.copytree(root, copy, symlinks=True, ignore=shutil.ignore_patterns(".git", "__pycache__"))
            trees.put(copy)

        def limit(seconds):
            """(the seconds one run may take, True when the cap and not the file's own time set that limit). A timeout under a limit
            that the cap set says nothing about the file."""
            own = min(seconds, MAX_FILE_SECONDS)
            cap = deadline - clock() + GRACE_SECONDS
            return max(1, min(own, cap)), cap < own

        def baseline_of(test):
            """(the seconds of one unmutated run, or None when the file is no judge, or CUT, and why it is no judge). A file that fails
            unmutated or runs past BASELINE_SECONDS is no judge. CUT: the cap came before the run started, so no verdict on the file."""
            if clock() >= deadline:
                return CUT, None
            tree = trees.get()
            try:
                started = clock()
                status = runner(test, tree, env, limit(BASELINE_SECONDS)[0])
                seconds = clock() - started
            finally:
                trees.put(tree)
            if status == "pass":
                return seconds, None
            return None, "failed" if status == "fail" else "ran past its time"

        baseline = {}
        for test, (seconds, why) in zip(needed, fan_out(baseline_of, needed, count)):
            baseline[test] = seconds
            if why:
                report["unusable"][test] = why

        def judge(item):
            """(killed, survived, not judged or None for not run, the test files that ran, the covering files that could not run)"""
            mutant, saved, text = item
            blocked = covers[mutant.path]
            if any(baseline[test] is CUT for test in blocked):
                return None, [], []
            judges = sorted((baseline[test], test) for test in blocked if baseline[test] is not None)
            if not judges:
                # Every covering file failed or ran too long unmutated, so no test looked at this change. That is not a survivor.
                # A line that no test file covers at all is one.
                return ("not judged" if blocked else "survived"), [], blocked
            tree = trees.get()
            try:
                status, ran = run_one(tree, mutant, saved, text, [test for _, test in judges], {test: s for s, test in judges}, runner,
                                      env, clock, deadline, limit)
            finally:
                trees.put(tree)
            # A survivor with a cover that could not run is not the same as one that every cover let through: that file might have
            # caught it, so the report names it.
            return status, ran, [test for test in blocked if baseline[test] is None]

        outcomes = fan_out(judge, work, count)

    for (mutant, _, _), (status, ran, blocked) in zip(work, outcomes):
        if status is None:
            report["not_run"] += 1
            left[mutant.path] = left.get(mutant.path, 0) + 1
        else:
            report["results"].append({"file": mutant.path, "line": mutant.line, "change": mutant.change, "tests": ran, "status": status,
                                      "could_not_run": list(blocked)})
    report["results"].sort(key=lambda r: (r["file"], r["line"]))
    report["not_run_files"] = {rel: [number, made[rel]] for rel, number in sorted(left.items())}
    return report


def run_one(tree, mutant, saved, text, judges, seconds, runner, env, clock, deadline, limit):
    """(killed or survived, the test files that ran) for one mutant, or (None, []) when the cap came before it finished. A run that
    timed out under a limit that the cap set is not a kill. `tree` is the copy of this worker: the file is written with the mutant
    there and put back in the finally, so an error out of the runner leaves the copy as it was."""
    path = tree / mutant.path
    ran = []
    path.write_bytes(mutant.apply(text).encode("utf-8"))
    try:
        for test in judges:
            if clock() >= deadline:
                return None, []
            ran.append(test)
            allowed, cut = limit(max(MIN_FILE_SECONDS, 5 * seconds[test]))
            status = runner(test, tree, env, allowed)
            if status == "timeout" and cut:
                return None, []
            if status != "pass":
                return "killed", ran
        return "survived", ran
    finally:
        path.write_bytes(saved)


def cell(value):
    return str(value).replace("|", "\\|").replace("\n", " ")


def summary_lines(report, files):
    """The markdown of the run summary: the counts, the files that the cap left mutants unrun in, then the survivors and the mutants
    that no test judged, each as a table."""
    results = report["results"]
    survived = [r for r in results if r["status"] == "survived"]
    unjudged = [r for r in results if r["status"] == "not judged"]
    killed = len(results) - len(survived) - len(unjudged)
    # A survivor that a covering file could not run for: that file might have caught it, so it is counted apart from the plain ones.
    partial = [r for r in survived if r["could_not_run"]]
    lines = ["## Mutation report on the changed lines", "",
             "A report, not a gate: a survivor is a changed line that every covering test file that could run let through, and it fails "
             "nothing. A survivor with a covering test file that could not run is counted apart, because that file might have caught it.", ""]
    if not files:
        return lines + ["No .py file that is not a test file changed, so there is nothing to mutate."]
    if not report["mutants"]:
        return lines + [f"{len(files)} changed .py files, and no changed line allows a mutant."]
    lines += [f"Mutants: {report['mutants']}. Killed: {killed}. Survived: {len(survived) - len(partial)}. "
              f"Survived with a covering file that could not run: {len(partial)}. Not judged: {len(unjudged)}. "
              f"Not run (the cap): {report['not_run']}.", ""]
    if report["not_run"]:
        lines.append(f"The run stopped starting mutants at its cap, so {report['not_run']} of {report['mutants']} mutants were not run, by file:")
        for rel, (count, made) in sorted(report["not_run_files"].items()):
            lines.append(f"- {rel}: {count} of {made} mutants not run.")
        lines.append("")
    for test, why in sorted(report["unusable"].items()):
        lines.append(f"- {test} {why} on the unmutated code, so it judged no mutant.")
    if report["unusable"]:
        lines.append("")
    for test, names in sorted(report["dropped"].items()):
        lines.append(f"- {test} only shares the folder of {', '.join(names)} and does not import or name it, so it covers nothing and judged no mutant.")
    if report["dropped"]:
        lines.append("")
    if survived:
        lines += ["| File | Line | The change | Test files run | Covering test files that could not run |", "| --- | --- | --- | --- | --- |"]
        for row in survived[:SUMMARY_ROWS]:
            lines.append(f"| {cell(row['file'])} | {row['line']} | {cell(row['change'])} | {cell(', '.join(row['tests']) or 'none: no test file covers it')} "
                         f"| {cell(', '.join(row['could_not_run']))} |")
        if len(survived) > SUMMARY_ROWS:
            lines += ["", f"{len(survived) - SUMMARY_ROWS} more survivors are not listed."]
    else:
        lines.append("No mutant survived.")
    if unjudged:
        lines += ["", "Not judged: every test file that covers these changes failed or ran too long on the unmutated code, so no test looked at them.", "",
                  "| File | Line | The change | Covering test files that could not run |", "| --- | --- | --- | --- |"]
        for row in unjudged[:SUMMARY_ROWS]:
            lines.append(f"| {cell(row['file'])} | {row['line']} | {cell(row['change'])} | {cell(', '.join(row['could_not_run']))} |")
        if len(unjudged) > SUMMARY_ROWS:
            lines += ["", f"{len(unjudged) - SUMMARY_ROWS} more mutants that were not judged are not listed."]
    return lines


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--base", required=True, help="the base ref of the pull request, for example origin/main")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--root", default=str(ROOT), help="the checked-out tree of --head (default: the tree of this script)")
    parser.add_argument("--cap-seconds", type=float, default=CAP_SECONDS)
    parser.add_argument("--workers", type=int, default=None, help="how many runs at once (default: one per core, at most 4)")
    parser.add_argument("--summary", default=os.environ.get("GITHUB_STEP_SUMMARY", ""), help="a file to append the markdown to (default: $GITHUB_STEP_SUMMARY)")
    args = parser.parse_args(argv)
    try:
        changed = changed_lines(args.root, args.base, args.head)
        changed = {rel: lines for rel, lines in changed.items() if (pathlib.Path(args.root) / rel).is_file()}
        report = run_mutants(args.root, changed, cap_seconds=args.cap_seconds, workers=args.workers)
    except RuntimeError as error:
        print(f"mutate_changed: {error}", file=sys.stderr)
        return 2
    lines = summary_lines(report, changed)
    print("\n".join(lines))
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
