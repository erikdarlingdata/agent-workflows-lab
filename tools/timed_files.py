"""The test cases that a clock bounds, and the repeat job that runs each of them three times (#554).

    python tools/timed_files.py run        # three passes of each timed case, as .github/workflows/repeat-timed.yml does
    python tools/timed_files.py list       # one `path::Class.method` for each timed case
    python tools/timed_files.py gate <result>   # exit 0 only when <result> is success: the repeat-ok job of repeat-timed.yml
    python tools/timed_files.py install    # pip install -r REPEAT_REQUIREMENTS: the packages the repeat job has, and the check below
    python tools/timed_files.py imports    # import each timed file once and fail on one that cannot be imported (timed-imports.yml)

A case bounded by time.monotonic, time.perf_counter or time.process_time, or the _ns form of the first two (a wait that must end by a deadline, a call that must
return in under a second) can pass on a quiet machine and fail on a loaded one, so the repeat job runs each of them three times in a
row on a clean runner. Only these cases run, never a whole file: a file has hundreds of cases and one in ten holds a bound.
`timed_cases` finds the test methods of a file whose bound a clock reads, through the helpers that they name, in the file and in the
modules beside it that it imports when the file is in a tests folder (a helper module such as engines/windmill/tests/flow_support.py, #720). There is no list to
keep: a new timed method is found on the next push. tools/test_timed_files.py reads every test file of the tree and fails when a
file uses a clock and gives no case and is not in NOT_ALONE, so a bound cannot be left out by being written in a place that the
finder does not follow. Python 3.10 or later, standard library only.
"""

import ast
import json
import os
import pathlib
import platform
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
# Runs a test file the way `python <file>` does, with the case names that follow as the arguments of unittest.main().
CASE_RUNNER = pathlib.Path(__file__).resolve().parent / "ci_case_runner.py"
PASSES = 3
# One pass of the cases of one file. The longest file of the whole suite runs in about 5 minutes, so a pass that takes longer hangs.
PASS_TIMEOUT_SECONDS = 600
# A fixed loop of pure Python, timed in CPU time as the bounds of the timed cases are (#21). A runner that is slow for the whole job
# or for a while then shows in the log as a ratio to a normal runner, next to the pass that failed. It only logs: it never changes a
# pass or a fail. It runs at the start of the job and after at most SPEED_CHECKS_AFTER_FAILURES failed passes, so a job runs it at
# most four times, under 1 s in all on a normal runner. SPEED_REFERENCE_SECONDS is its CPU time on a normal ubuntu-24.04 runner
# with Python 3.13, the Python of the repeat job: the start line of the first repeat run that logged it, a run with no failed pass.
SPEED_LOOPS = 4_000_000
SPEED_REFERENCE_SECONDS = 0.22
SPEED_CHECKS_AFTER_FAILURES = 3

# The environment of the repeat job (#381): its Python, and the one requirements file it installs before the passes. Three files import
# morning_check, which imports langgraph, so a timed file of the LangGraph tests (test_lite_deadline.py, #380) died at import in all three
# passes of the first daily repeat after it was added, and no pull request showed it. repeat-timed.yml and timed-imports.yml (the check
# of a pull request) both install through `install`, so this is the one place that names what the repeat has. The file is the one
# that tools/ci_select.py requirements_for gives the Python (the pin of 3.10 is for 3.10 alone), and a test case holds the two together.
REPEAT_PYTHON = "3.13"
REPEAT_REQUIREMENTS = "engines/langgraph/requirements.txt"
# One import of a test file by `imports`, in the way `python <file>` sets the path up and under another module name, so the
# `if __name__ == "__main__"` of the file does not run its cases. The path of the file is the first argument.
IMPORT_ONE = """import importlib.util, os, sys
path = os.path.abspath(sys.argv[1])
sys.path[0] = os.path.dirname(path)
spec = importlib.util.spec_from_file_location("timed_import_check", path)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
"""
IMPORT_TIMEOUT_SECONDS = 120

# The clocks a bound is read from. time.time is not here: a wall clock can step, which is why the bounds use these. The _ns forms
# are the same clocks in whole nanoseconds.
CLOCKS = ("monotonic", "monotonic_ns", "perf_counter", "perf_counter_ns", "process_time")
# What unittest runs around every test of a class, and what it runs around every test of a module.
HOOKS = ("setUp", "tearDown", "setUpClass", "tearDownClass")
MODULE_HOOKS = ("setUpModule", "tearDownModule")
# What a with runs around its block.
ENTER_EXIT = ("__enter__", "__exit__", "__aenter__", "__aexit__")

# Test files that read a clock and have no case to run alone, with the reason. Each is a script with one main() and no case ids,
# so a timed point of it cannot be run by itself. ci.yml runs the LangGraph scripts in its shards and the overnight events script in its sql job (the repeat of repeat-timed.yml runs only the cases that have ids).
NOT_ALONE = {
    "engines/langgraph/tests/test_cli_guards.py": "a script with one main() and no case ids",
    "engines/langgraph/tests/test_http_answers.py": "a script with one main() and no case ids",
    "engines/langgraph/tests/test_listen_answer.py": "a script with one main() and no case ids",
    "engines/langgraph/tests/test_listen_wake.py": "a script with one main() and no case ids",
    "engines/langgraph/tests/test_token_shape.py": "a script with one main() and no case ids",
    "engines/langgraph/tests/test_wait.py": "a script with one main() and no case ids",
    "components/overnight-events-reader/test_events.py": "a script with one main() that needs a SQL Server",
}


def clock_names(tree):
    """(the names that `time` is imported as, the names that a clock is imported as) anywhere in the tree: `import time as t` and
    `from time import monotonic as m` give ({'t'}, {'m'})."""
    modules, names = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(a.asname or a.name for a in node.names if a.name == "time")
        elif isinstance(node, ast.ImportFrom) and node.module == "time" and node.level == 0:
            names.update(a.asname or a.name for a in node.names if a.name in CLOCKS)
            # `from time import *` brings in every clock under its own name (#9).
            if any(a.name == "*" for a in node.names):
                names.update(CLOCKS)
    return modules, names


def bound_names(target):
    """The names that an assignment target binds: `h` for `h`, `h` for `self.h`, and each of those in a tuple, a list or a star
    (#114). An attribute is read by its last name alone, as the helpers are everywhere in this module."""
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, ast.Attribute):
        return {target.attr}
    if isinstance(target, (ast.Tuple, ast.List)):
        return set().union(*(bound_names(e) for e in target.elts)) if target.elts else set()
    if isinstance(target, ast.Starred):
        return bound_names(target.value)
    return set()


def loop_names(tree):
    """The names that hold an event loop in the tree: a name assigned a value that says `loop` (`ev = asyncio.get_event_loop()`,
    `self.ev = self.loop`), so that `ev.time()` is a clock too (#114)."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        if "loop" in ast.unparse(value).lower():
            for target in targets:
                found |= bound_names(target)
    return found


def reads_a_clock(node, modules, names, loops=None):
    """True when the node uses a clock of those names, as `time.x` or as `x`, or the clock of an event loop, as `loop.time()` (#9). A
    call and a reference (`clock=time.monotonic`) both count, because a bound read through the reference is as timed as a bound read
    by a call. The `loops` are the names that hold an event loop (loop_names of the node when None)."""
    loops = loop_names(node) if loops is None else loops
    for sub in ast.walk(node):
        if isinstance(sub, ast.Attribute) and sub.attr in CLOCKS and isinstance(sub.value, ast.Name) and sub.value.id in modules:
            return True
        # asyncio's loop.time() is its monotonic clock. A receiver is a loop when its name says so: `loop`, `self.loop`,
        # `asyncio.get_running_loop()`, or when it is a name that was assigned one (#114).
        if isinstance(sub, ast.Attribute) and sub.attr == "time" and ("loop" in ast.unparse(sub.value).lower()
                                                                      or bool(bound_names(sub.value) & loops)):
            return True
        if isinstance(sub, ast.Name) and sub.id in names:
            return True
    return False


def string_text(node):
    """The text of a string constant, or of an f-string with a 0 for each field, or None for any other node."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(p.value if isinstance(p, ast.Constant) else "0" for p in node.values)
    return None


def runs_a_timed_child(node):
    """True when a string inside the node is a Python script that imports time and uses a clock of it: the child process that a
    test runs with `python -c` and bounds by its own clock. A string that is no Python, or does not import time, is not."""
    for sub in ast.walk(node):
        text = string_text(sub)
        if text is not None and any(clock in text for clock in CLOCKS):
            try:
                child = ast.parse(text)
            except (SyntaxError, ValueError):
                continue
            if reads_a_clock(child, *clock_names(child)):
                return True
    return False


def uses_a_clock(source):
    """True when the code of the source (not a comment, not the text of a string that is no script) uses time.monotonic,
    time.perf_counter or time.process_time: as `time.x`, as `t.x` after `import time as t`, or as `x` or `y` after `from time import
    x as y`, or in a child script that a function or a string constant of the module keeps. A list of fixture sources in a test of this
    kind of tool is no child script of its own file, so a string inside a list or a dict at module level does not count."""
    tree = ast.parse(source)
    modules, names = clock_names(tree)
    kept = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            or (isinstance(n, ast.Assign) and string_text(n.value) is not None)]
    return reads_a_clock(tree, modules, names) or any(runs_a_timed_child(n) for n in kept)


def loops_over_plants(node):
    """True when a loop in the node goes over planted defects (an iterable named for plants). Such a test runs every case of a file
    against each plant, which proves the plants and holds no bound of its own, and it costs minutes: two of them took 235 of the 357
    seconds of one pass of every timed case, and their clock is only the one that a helper of the case reads."""
    return any(isinstance(sub, ast.For) and "plant" in ast.unparse(sub.iter).lower() for sub in ast.walk(node))


def imported_siblings(source, folder, seen=None):
    """The sources of the modules that the source imports from its own folder (`import flow_support`, `from flow_support import x`), and of
    the modules those import in turn. A test file that keeps its clocks in a helper module beside it (#720) is as timed as one that keeps
    them in itself, and the helper is no test file, so nothing else reads it. A module that is not a file of the folder (the standard
    library) is skipped."""
    folder = pathlib.Path(folder)
    seen = set() if seen is None else seen
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            wanted = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            wanted = [node.module]
        else:
            continue
        for name in wanted:
            path = folder / f"{name}.py"
            if name not in seen and "." not in name and path.is_file():
                seen.add(name)
                text = path.read_text(encoding="utf-8")
                found.append(text)
                found += imported_siblings(text, folder, seen)
    return found


def own_statements(body):
    """The statements of a body and those inside its if, try, with, for, while and match blocks, but not those of a function or a
    class: what a module or a class runs when it is made (#114)."""
    for node in body:
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for block in ("body", "orelse", "finalbody"):
            yield from own_statements(getattr(node, block, []))
        for part in getattr(node, "handlers", []) + getattr(node, "cases", []):
            yield from own_statements(part.body)


def timed_cases(source, siblings=()):
    """The test methods of a source whose bound a clock reads, as `Class.method`, sorted. The `siblings` are the sources of the modules
    that the file imports from its folder (imported_siblings): their functions and clocks are followed like the file's own, and their
    classes are not cases of this file. Only the methods named test* of a
    top-level class that has a TestCase base count. A method is timed when its body, or any function it names and any function those
    name (a helper of the module, a method of `self` or `cls`, a method listed by name in a tuple or list that `self` or `cls` holds, as
    in `getattr(self, name)()` over `self.NAMES`, when the name is a function and no string constant, #13; a method of a class of the file
    that is named through a name that holds an instance of it, or through the class; a name that a module or class assigns a clock, a lambda or
    a partial around one, #9; an instance also when it is kept on `self` or the class, made by a with, a for, an annotation or a conditional,
    or declared by an annotation, when it is a tuple of them, and when it is a nested class, and making one runs the `__init__` of its class
    and a with over a call of it runs the `__enter__` and `__exit__` of its class (only a method that reads a clock itself, not one that
    only names a helper that does); a clock alias also when it is assigned under an if or a try, with an annotation, or in a tuple, or
    as an attribute, `self.clock = time.monotonic`; #114), reads a clock (`from time import *` and a loop's `loop.time()` too, and the
    `time()` of a name that was assigned a value that says loop, `ev = asyncio.get_event_loop()`) or runs a child script that does, or when a hook
    of its class (setUp, tearDown, setUpClass, tearDownClass) or of the module (setUpModule, tearDownModule) does, because a hook runs
    around every test it covers. A test that loops over planted defects is not one
    (loops_over_plants). Names are followed by name alone: two functions
    that share a name are followed both, so the list errs towards more cases and never fewer. A helper that the file reaches by another
    path is not followed: a method of an object that a function returns (`make().wait()`) or that a classmethod makes, an object kept in
    a dict or reached by an index (`helpers[0].wait()`), an object that a function receives with no annotation (`def use(h): h.wait()`)
    or with an annotation that is a string or a subscript, the `__enter__` of a with over a name that holds an instance (`with h:`), an
    instance made by `h := Helper()`, `Helper()()`, a method named by
    `getattr` with a string no tuple of the class lists, a clock kept in a dict or listed in a tuple (`(now, tick)`), and an event
    loop that a with binds from a value that does not say loop (`with make_runner() as r`, then `r.time()`), a list of instances
    kept on `self` and walked with a for, an alias of a held instance, a subclass whose base `__init__` reads a clock, a dataclass
    `__post_init__`, an instance called with `__call__`, a class alias, and a property that returns an instance. The loop rule
    goes by the name alone: a name that is assigned any value that says loop and then has `.time()` called on it counts as a clock,
    even when the value is no event loop, so it can add a case that a reading of the code would not call timed (none occurs today).
    A file that has such a
    clock and no case at all still fails tools/test_timed_files.py, and a file that has other cases does not (#9, #114)."""
    tree = ast.parse(source)
    trees = [tree] + [ast.parse(text) for text in siblings]
    modules, names = set(), set()
    for each in trees:
        found_modules, found_names = clock_names(each)
        modules |= found_modules
        names |= found_names
    # The names that a module is imported as (`import flow_support`): `flow_support.wait()` names the function wait of a module beside the file.
    imported = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    defs = {}  # a name -> the functions and the string constants of the module that have it
    for node in (n for each in trees for n in ast.walk(each)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defs.setdefault(node.name, []).append(node)
        elif isinstance(node, ast.Assign) and string_text(node.value) is not None:
            for target in node.targets:
                if isinstance(target, ast.Name):
                    defs.setdefault(target.id, []).append(node)
    loops = set().union(*(loop_names(each) for each in trees))
    # A name that a module or a class assigns a clock, or a lambda or a partial around one (`clock = time.perf_counter`), is a
    # function that reads a clock: a test that calls `clock()` or `self.clock()` is timed (#9). So is a name assigned under an if or a
    # try, with an annotation, or in a tuple, and an attribute assigned anywhere (`self.clock = time.monotonic` in an `__init__`, #114).
    for each in trees:
        holder_level = set()
        for holder in [each] + [n for n in ast.walk(each) if isinstance(n, ast.ClassDef)]:
            holder_level.update(own_statements(holder.body))
        for node in ast.walk(each):
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets, value = [node.target], node.value
            else:
                continue
            if reads_a_clock(value, modules, names, loops):
                for target in targets:
                    for name in bound_names(target):
                        if node in holder_level or isinstance(target, ast.Attribute):
                            defs.setdefault(name, []).append(node)
    # The names of the classes of the files (a nested class too), and the names that hold an instance of one (`helper = Helper()`):
    # `helper.wait()` names the method wait of a class of the file, as `self.wait()` does (#9). An instance is kept on `self`
    # (`self.helper = Helper()`), made by a with, an annotation, a loop, a tuple or a conditional, or declared by an annotation (#114).
    classes = {n.name for each in trees for n in ast.walk(each) if isinstance(n, ast.ClassDef)}

    def names_a_class(node):
        return isinstance(node, ast.Name) and node.id in classes or isinstance(node, ast.Attribute) and node.attr in classes

    def class_name(node):
        return node.id if isinstance(node, ast.Name) else node.attr

    # The methods that making an object, or a with over it, runs and that read a clock themselves, kept under `Class.method`: a name
    # that no call spells, so that the `__init__` of one class is not followed for a test that makes another. Only a method that
    # reads the clock itself: a `__init__` that calls a method of an imported module (`claude_cli.run(...)`) would follow every
    # method of that name and put more than a hundred cases of one file into the repeat (#114).
    for each in trees:
        for cls in (n for n in ast.walk(each) if isinstance(n, ast.ClassDef)):
            for item in cls.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name in ("__init__", *ENTER_EXIT) \
                        and (reads_a_clock(item, modules, names, loops) or runs_a_timed_child(item)):
                    defs.setdefault(f"{cls.name}.{item.name}", []).append(item)

    def holds_an_instance(value):
        if isinstance(value, ast.Call):
            return names_a_class(value.func)
        if isinstance(value, ast.IfExp):
            return holds_an_instance(value.body) or holds_an_instance(value.orelse)
        if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
            return any(holds_an_instance(e) for e in value.elts)
        return False

    objects = set()
    for each in trees:
        for node in ast.walk(each):
            if isinstance(node, ast.Assign) and holds_an_instance(node.value):
                for target in node.targets:
                    objects |= bound_names(target)
            elif isinstance(node, ast.AnnAssign) and (names_a_class(node.annotation) or node.value is not None and holds_an_instance(node.value)):
                objects |= bound_names(node.target)
            elif isinstance(node, ast.arg) and node.annotation is not None and names_a_class(node.annotation):
                objects.add(node.arg)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is not None and holds_an_instance(item.context_expr):
                        objects |= bound_names(item.optional_vars)
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)) and holds_an_instance(node.iter):
                objects |= bound_names(node.target)

    # A list or tuple of strings kept under a name (NAMES = ("a_problems", "b_problems")): a test that runs `getattr(self, name)()` over
    # `self.NAMES` calls each method it lists, and no `self.a_problems(` is written anywhere (#723).
    # Read for the class that holds the list: the NAMES of one class are not those of another class of the file.
    listed = {}  # a function -> {a name -> the strings of the lists and tuples of string constants that its class assigns to it}
    for cls in (n for each in trees for n in ast.walk(each)):
        if not isinstance(cls, ast.ClassDef):
            continue
        kept = {}
        for node in cls.body:
            if isinstance(node, ast.Assign) and isinstance(node.value, (ast.List, ast.Tuple)) and node.value.elts \
                    and all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.value.elts):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        kept.setdefault(target.id, set()).update(e.value for e in node.value.elts)
        for node in ast.walk(cls):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                listed[node] = kept

    def direct(node):
        return reads_a_clock(node, modules, names, loops) or runs_a_timed_child(node)

    def named_by(node):
        found = set()
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and sub.id in defs:
                found.add(sub.id)
            # Making an object of a class of the file runs the `__init__` of that class, and a with over a call of it runs its
            # `__enter__` and `__exit__` (#114).
            elif isinstance(sub, ast.Call) and names_a_class(sub.func):
                found.update(n for n in [f"{class_name(sub.func)}.__init__"] if n in defs)
            elif isinstance(sub, (ast.With, ast.AsyncWith)):
                found.update(f"{class_name(i.context_expr.func)}.{m}" for i in sub.items
                             if isinstance(i.context_expr, ast.Call) and names_a_class(i.context_expr.func)
                             for m in ENTER_EXIT if f"{class_name(i.context_expr.func)}.{m}" in defs)
            elif isinstance(sub, ast.Attribute) and (holds_an_instance(sub.value) or names_a_class(sub.value) or bound_names(sub.value) & objects
                                                     or isinstance(sub.value, ast.Name) and sub.value.id in ("self", "cls", *imported)):
                if sub.attr in defs:
                    found.add(sub.attr)
                # Only a function can be run by its name: a string constant of the module that a tuple lists is no method (#13).
                found.update(text for text in listed.get(node, {}).get(sub.attr, ())
                             if any(isinstance(d, (ast.FunctionDef, ast.AsyncFunctionDef)) for d in defs.get(text, ())))
        return found

    # The names that reach a clock: a name is in once one of its functions reads one, then every name that names one that is in,
    # until nothing new comes in. A cycle of names is no problem, as no name is followed twice.
    reaching = {name for name, nodes in defs.items() if any(direct(n) for n in nodes)}
    graph = {name: set().union(*(named_by(n) for n in nodes)) for name, nodes in defs.items()}
    grew = True
    while grew:
        grew = False
        for name, named in graph.items():
            if name not in reaching and named & reaching:
                reaching.add(name)
                grew = True

    def timed(node):
        return direct(node) or bool(named_by(node) & reaching)

    module_hooked = any(timed(n) for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in MODULE_HOOKS)
    found = []
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef) or not any("TestCase" in ast.unparse(base) for base in cls.bases):
            continue
        body = [n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        hooked = module_hooked or any(timed(n) for n in body if n.name in HOOKS)
        found += [f"{cls.name}.{n.name}" for n in body
                  if n.name.startswith("test") and (hooked or timed(n)) and not loops_over_plants(n)]
    return sorted(found)


def test_files(root=ROOT):
    """Every test_*.py of the tree outside .git, as posix paths from the root."""
    root = pathlib.Path(root)
    found = []
    for folder, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in names:
            path = pathlib.Path(folder) / name
            if name.startswith("test_") and name.endswith(".py") and path.is_file():
                found.append(path.relative_to(root).as_posix())
    return sorted(found)


def find_timed_files(root=ROOT):
    """Every test file of the tree that uses a clock, as posix paths from the root."""
    return [rel for rel in test_files(root) if uses_a_clock((pathlib.Path(root) / rel).read_text(encoding="utf-8"))]


def find_timed_cases(root=ROOT):
    """{path: [Class.method, ...]} of every test file of the tree that has a timed case."""
    found = {}
    for rel in test_files(root):
        path = pathlib.Path(root) / rel
        source = path.read_text(encoding="utf-8")
        # The helper modules of a tests folder are part of its tests. A module beside a test file elsewhere is the code under test, and
        # a deadline that it keeps is not a bound of the test.
        siblings = imported_siblings(source, path.parent) if path.parent.name == "tests" else []
        ids = timed_cases(source, siblings)
        if ids:
            found[rel] = ids
    return found


def read_counts(path):
    """(cases started, cases passed) from the count file of tools/ci_case_runner.py, or None when the file is missing or is not two
    non-negative whole numbers."""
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


def run_one(rel, ids, root=ROOT):
    """(exit code or 'TIMEOUT', the output lines, (started, passed) or None) of one pass of the cases `ids` of the file `rel`. On
    Python 3.12 and later the pass also prints the slowest cases, so the cost of the repeat can be read from its log."""
    env = dict(os.environ)
    env.pop("ANTHROPIC_API_KEY", None)
    # Python on a Windows runner writes cp1252 to a pipe, and a test that prints a non-ASCII test value stops.
    env["PYTHONUTF8"] = "1"
    extra = ["--durations", "5"] if sys.version_info >= (3, 12) else []
    with tempfile.TemporaryDirectory() as folder:
        count_file = pathlib.Path(folder) / "counts.json"
        try:
            run = subprocess.run([sys.executable, str(CASE_RUNNER), str(count_file), rel, *extra, *ids], cwd=root, env=env,
                                 capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=PASS_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired as stopped:
            partial = stopped.stdout or ""
            partial = partial.decode("utf-8", "replace") if isinstance(partial, bytes) else partial
            return "TIMEOUT", [ln for ln in partial.splitlines() if ln.strip()], None
        return run.returncode, [ln for ln in (run.stdout + "\n" + run.stderr).splitlines() if ln.strip()], read_counts(count_file)


def pass_problem(rc, counts, wanted):
    """Why one pass did not pass, or ''. It passes when the file exited 0, the runner counted its cases, exactly the `wanted` cases
    started and at least one passed. A pass that ran fewer cases than it was asked for checked less than it says, and one whose
    every case skipped checked nothing."""
    if rc != 0:
        return f"exited {rc}"
    if counts is None:
        return "left before the runner counted its cases, so nothing it printed proves anything"
    started, passed = counts
    if started != wanted:
        return f"ran {started} cases and {wanted} were asked for"
    if passed == 0:
        return "no case passed, every case was skipped"
    return ""


def python_problem(expected, version=None):
    """Why this Python is not the one the job is named for, or ''. A setup-python that resolved to another one would run every pass
    on it and end green under the wrong name (the same rule as `ci_select.py run`)."""
    version = sys.version_info if version is None else version
    if expected and f"{version[0]}.{version[1]}" != expected:
        return f"this job is named for Python {expected} and runs Python {platform.python_version()}: no case ran"
    return ""


def slowest(lines):
    """The lines of the `Slowest test durations` block that unittest prints on Python 3.12 and later, or []."""
    for i, line in enumerate(lines):
        if line.strip() == "Slowest test durations":
            block = []
            for text in lines[i + 2:]:
                if text.startswith("(durations"):
                    break
                block.append(text.strip())
            return block
    return []


def say(text):
    """A line to the log at once: the log of a job that the time limit kills must show how far it got."""
    print(text, flush=True)


def speed_seconds(loops=SPEED_LOOPS, clock=time.process_time):
    """The CPU time of the fixed loop of SPEED_LOOPS steps of pure Python."""
    start = clock()
    total = 0
    for number in range(loops):
        total += number * number % 7
    return clock() - start


def speed_line(when, seconds, reference=SPEED_REFERENCE_SECONDS):
    """One line of the log: the CPU time of the fixed loop and its ratio to the time on a normal runner."""
    return f"runner speed {when}: the fixed loop took {seconds:.2f} s of CPU time, {seconds / reference:.1f} times a normal runner"


def run_all(cases, runner, passes=PASSES, out=say, speed=None, speeds=None):
    """Run the cases of each file `passes` times in a row, and every pass even after one failed, so that one bad pass shows how many
    of the others fail. `runner(rel, ids)` is run_one. Returns ([(path, pass number, why) for each failed pass], the rows of the
    summary table: (path, cases, passes that passed, seconds)). With `speed`, a function such as speed_seconds, the speed of the
    runner is logged after each of the first SPEED_CHECKS_AFTER_FAILURES failed passes, and each line is added to `speeds`."""
    failures, rows = [], []
    speeds = [] if speeds is None else speeds
    checked = 0
    for rel, ids in sorted(cases.items()):
        passed, spent = 0, 0.0
        for number in range(1, passes + 1):
            started = time.monotonic()
            rc, lines, counts = runner(rel, ids)
            seconds = time.monotonic() - started
            spent += seconds
            problem = pass_problem(rc, counts, len(ids))
            out(f"{'FAIL' if problem else 'OK  '} {rel} pass {number} of {passes} cases={len(ids)} {seconds:.0f}s" + (f" {problem}" if problem else ""))
            if problem:
                failures.append((rel, number, problem))
                out("\n".join(lines[-200:]))
                if speed is not None and checked < SPEED_CHECKS_AFTER_FAILURES:
                    checked += 1
                    speeds.append(speed_line(f"after pass {number} of {rel}", speed()))
                    out(speeds[-1])
            else:
                passed += 1
                if number == 1:
                    for text in slowest(lines):
                        out(f"     {text}")
        rows.append((rel, len(ids), passed, spent))
    return failures, rows


def summary_text(failures, rows, passes=PASSES, speeds=()):
    """The Markdown for the job summary: one row for each file, then each failed pass, then each line of the speed of the runner."""
    lines = ["#### Timed cases, three passes each", "", "| file | cases | passes that passed | seconds |", "|---|---|---|---|"]
    lines += [f"| {rel} | {cases} | {passed} of {passes} | {seconds:.0f} |" for rel, cases, passed, seconds in rows]
    lines += ["", f"{sum(r[1] for r in rows)} cases, {sum(r[3] for r in rows):.0f} seconds in all."]
    if failures:
        lines += ["", "Failed passes:", ""] + [f"- {rel} pass {number}: {why}" for rel, number, why in failures]
    if speeds:
        lines += [""] + [f"- {line}" for line in speeds]
    return "\n".join(lines) + "\n"


def run_command(root=ROOT, runner=None, environ=None, out=say, speed=speed_seconds):
    environ = os.environ if environ is None else environ
    problem = python_problem(environ.get("EXPECTED_PYTHON", ""))
    if problem:
        out(f"repeat error: {problem}")
        return 1
    cases = find_timed_cases(root)
    if not cases:
        # A tree with no timed case is a finder that found nothing, and a green run of nothing would say the opposite.
        out("repeat error: the tree has no timed case, so nothing ran")
        return 1
    runner = runner or (lambda rel, ids: run_one(rel, ids, root))
    speeds = [speed_line("at the start", speed())]
    out(speeds[0])
    failures, rows = run_all(cases, runner, out=out, speed=speed, speeds=speeds)
    text = summary_text(failures, rows, speeds=speeds)
    out(text)
    path = environ.get("GITHUB_STEP_SUMMARY", "")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text)
    out(f"TOTAL files={len(rows)} cases={sum(r[1] for r in rows)} failed_passes={len(failures)}")
    return 1 if failures else 0


def install_command(root=ROOT, run=subprocess.run, out=say):
    """pip install -r REPEAT_REQUIREMENTS for the Python that runs this: the packages of the repeat job. A file that is missing fails
    here, with its name, and not as an import error in a pass."""
    path = pathlib.Path(root) / REPEAT_REQUIREMENTS
    if not path.is_file():
        out(f"install error: {REPEAT_REQUIREMENTS} is not in the tree, so the repeat job has nothing to install")
        return 1
    out(f"installing {REPEAT_REQUIREMENTS}")
    return run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-r", str(path)], cwd=root).returncode


def import_one(rel, root=ROOT):
    """(exit code or 'TIMEOUT', the output lines) of importing the test file `rel` once in a Python of its own, with its folder first on
    the path as `python <file>` has it. The file is imported under another name, so its cases do not run."""
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    try:
        run = subprocess.run([sys.executable, "-c", IMPORT_ONE, str(pathlib.Path(root) / rel)], cwd=root, env=env, capture_output=True,
                             text=True, encoding="utf-8", errors="replace", timeout=IMPORT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return "TIMEOUT", []
    return run.returncode, [ln for ln in (run.stdout + "\n" + run.stderr).splitlines() if ln.strip()]


def imports_command(root=ROOT, importer=None, environ=None, out=say):
    """Import every test file that the repeat runs (the keys of find_timed_cases) once, in this Python with what `install` put in it,
    and fail on each one that cannot be imported (#381). The repeat can then not start a pass that dies at import, and a pull request
    that adds a timed file the repeat job cannot import fails here the day it is opened. It never runs a case: a pass of the repeat
    takes minutes, an import takes seconds. It checks only what a file imports when it loads (its module-level imports and those of the
    modules it loads): a package imported inside a test method or a helper body is not checked, so a missing one still fails only in
    the daily repeat."""
    environ = os.environ if environ is None else environ
    problem = python_problem(environ.get("EXPECTED_PYTHON", ""))
    if problem:
        out(f"imports error: {problem}")
        return 1
    files = sorted(find_timed_cases(root))
    if not files:
        out("imports error: the tree has no timed case, so no file was checked")
        return 1
    importer = importer or (lambda rel: import_one(rel, root))
    failed = []
    for rel in files:
        rc, lines = importer(rel)
        if rc == 0:
            out(f"OK   {rel} imports")
        else:
            failed.append(rel)
            out(f"FAIL {rel} cannot be imported in the environment of the repeat job (exit {rc})")
            out("\n".join(lines[-6:]))
    out(f"TOTAL files={len(files)} cannot_be_imported={len(failed)}")
    if failed:
        out(f"imports error: the repeat would die at import in {', '.join(failed)}. Add what they import to {REPEAT_REQUIREMENTS}, "
            "which the repeat job installs, or take the file out of the repeat.")
    return 1 if failed else 0


def gate_command(result, out=print):
    """0 when the result of the repeat job is `success`, and 1 for any other word (failure, cancelled, skipped, or none)."""
    if result == "success":
        out("repeat: success")
        return 0
    out(f"repeat error: the repeat job ended as {result!r} and not as 'success', so the daily repeat is not green")
    return 1


def main(argv=None, root=ROOT):
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["run"]:
        return run_command(root)
    if argv == ["list"]:
        print("\n".join(f"{rel}::{case}" for rel, ids in sorted(find_timed_cases(root).items()) for case in ids))
        return 0
    if argv == ["install"]:
        return install_command(root)
    if argv == ["imports"]:
        return imports_command(root)
    if len(argv) == 2 and argv[0] == "gate":
        return gate_command(argv[1])
    print("usage: timed_files.py run|list|install|imports|gate <result>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
