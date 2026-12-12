"""Cases for tools/timed_files.py, the finder and the repeat of the test cases that a clock bounds (#554).

    python tools/test_timed_files.py

Each case takes the module and returns a list of problems, and an empty list passes. Then the planted defects: each one is the
module (or the workflow file) with one exact edit, and the case that names it must fail on it, while the unchanged one passes every
case. The tree cases read every test file of the tree (HERE.parent), so a new test file with a timed bound that the finder does not
follow, and that is not in NOT_ALONE, fails. Python 3.10 or later, standard library only.
"""

import ast
import contextlib
import importlib.util
import io
import pathlib
import re
import subprocess
import sys
import tempfile
import types
import unittest

HERE = pathlib.Path(__file__).resolve().parent
TREE = HERE.parent
SOURCE = HERE / "timed_files.py"
WORKFLOW = TREE / ".github" / "workflows" / "repeat-timed.yml"
IMPORTS_WORKFLOW = TREE / ".github" / "workflows" / "timed-imports.yml"


def load(source):
    module = types.ModuleType("timed_files_under_test")
    module.__file__ = str(SOURCE)
    sys.modules.setdefault("timed_files_under_test", module)
    exec(compile(source, str(SOURCE), "exec"), module.__dict__)
    return module


def is_exactly(what, got, want):
    return [] if got == want else [f"{what}: got {got!r}, wanted {want!r}"]


def case_every_file_that_cannot_run_alone_is_a_test_file_with_a_clock_and_no_case(m):
    """A file in NOT_ALONE that was renamed, no longer reads a clock, or now has cases of its own would sit in the list for nothing
    and hide that the repeat could run it."""
    problems = [] if m.NOT_ALONE else ["NOT_ALONE is empty"]
    for rel, why in m.NOT_ALONE.items():
        path = TREE / rel
        if not path.is_file():
            problems.append(f"{rel} is in NOT_ALONE and is not a file of the tree")
            continue
        source = path.read_text(encoding="utf-8")
        if not m.uses_a_clock(source):
            problems.append(f"{rel} is in NOT_ALONE and uses no clock")
        if m.timed_cases(source):
            problems.append(f"{rel} is in NOT_ALONE and has timed cases: {m.timed_cases(source)}")
        if not why:
            problems.append(f"{rel} is in NOT_ALONE with no reason")
    return problems


def case_every_test_file_of_the_tree_that_uses_a_clock_gives_a_case_or_is_named(m):
    """Over the tree: each test file that reads a clock has a timed case or is in NOT_ALONE with its reason, so a bound written in a
    place that the finder does not follow is a failure here and not a case that never repeats. The tree has timed cases, and each
    id names a class and a method that the file has."""
    found = m.find_timed_cases(TREE)
    problems = [] if found else ["the tree has no timed case, so the case checks nothing"]
    for rel in m.find_timed_files(TREE):
        if rel not in found and rel not in m.NOT_ALONE:
            problems.append(f"{rel} uses a clock, has no timed case and is not in NOT_ALONE")
    for rel, ids in found.items():
        tree = ast.parse((TREE / rel).read_text(encoding="utf-8"))
        have = {f"{c.name}.{f.name}" for c in tree.body if isinstance(c, ast.ClassDef) for f in c.body if isinstance(f, ast.FunctionDef)}
        problems += [f"{rel}: {case} is not a method of the file" for case in ids if case not in have]
        problems += is_exactly(f"the ids of {rel} are sorted and not repeated", ids, sorted(set(ids)))
    return problems


# (the file, whether it uses a clock) in a small tree made by the case.
FIXTURE = [
    ("a/test_a.py", "import time\nstart = time.monotonic()\n", True),
    ("a/test_b.py", "import time\nstart = time.perf_counter()\n", True),
    ("a/test_c.py", "import time\nstart = time.process_time()\n", True),
    ("a/test_d.py", "import time as t\nstart = t.monotonic()\n", True),
    ("a/test_e.py", "from time import perf_counter as pc\nstart = pc()\n", True),
    ("a/test_f.py", "import time\ndef wait(clock=time.monotonic):\n    return clock()\n", True),
    ("a/test_k.py", "from time import monotonic\nstart = monotonic()\n", True),
    ("a/test_m.py", "import time\nstart = time.monotonic_ns()\n", True),
    ("a/test_n.py", "import time\nstart = time.perf_counter_ns()\n", True),
    ("a/test_o.py", "from time import monotonic_ns as ns\nstart = ns()\n", True),
    ("a/test_p.py", "from time import perf_counter_ns\nstart = perf_counter_ns()\n", True),
    ("a/test_q.py", "from time import *\nstart = monotonic()\n", True),
    ("a/test_r.py", "import asyncio\nstart = asyncio.new_event_loop().time()\n", True),
    ("b/test_s.py", "import datetime\nstart = datetime.datetime.now().time()\n", False),
    ("a/test_t.py", "import asyncio\nev = asyncio.get_event_loop()\nstart = ev.time()\n", True),
    ("b/test_u.py", "import datetime\nnow = datetime.datetime.now()\nstart = now.time()\n", False),
    ("a/test_l.py", "import subprocess\nCHILD = 'import time\\nprint(time.perf_counter())'\nsubprocess.run(['python', '-c', CHILD])\n", True),
    ("b/test_g.py", "import time\nstart = time.time()\nprint('time.monotonic()')\n# time.perf_counter()\n", False),
    ("b/test_h.py", "import time\nstart = time.sleep(1)\n", False),
    ("b/test_i.py", "def monotonic():\n    return 1\nmonotonic()\n", False),
    ("b/other.py", "import time\nstart = time.monotonic()\n", False),
    (".git/test_j.py", "import time\nstart = time.monotonic()\n", False),
]


def case_the_finder_reads_code_and_not_comments_strings_or_other_names(m):
    """Over a small tree: each of the five clocks (the _ns forms too), an aliased module, an aliased name, a plain `from time import monotonic`, a
    reference without a call and a clock in a child script kept in a string are found. A clock named only in a string that is no
    script, or in a comment, time.time, a function of the same name, a file not named test_*.py and a file under .git are not."""
    with tempfile.TemporaryDirectory() as folder:
        root = pathlib.Path(folder)
        for rel, source, _ in FIXTURE:
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(source, encoding="utf-8")
        return is_exactly("the files found", m.find_timed_files(root), sorted(rel for rel, _, uses in FIXTURE if uses))


HEAD = "import time\nimport unittest\n"
# A helper class of the file whose method reads a clock, and the head of the test class that the rows of #114 add methods to.
HELPER = HEAD + "class Helper:\n    def wait(self):\n        return time.monotonic()\n"
TESTCASE = "class T(unittest.TestCase):\n"
# (what the source is, the source, the cases it gives)
CASE_FIXTURE = [
    ("a clock in the body of a test", HEAD + "class T(unittest.TestCase):\n    def test_a(self):\n        time.monotonic()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a helper of the module", HEAD + "def wait():\n    return time.perf_counter()\nclass T(unittest.TestCase):\n    def test_a(self):\n        wait()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a helper of a helper", HEAD + "def inner():\n    return time.process_time()\ndef outer():\n    return inner()\nclass T(unittest.TestCase):\n    def test_a(self):\n        outer()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a method of self", HEAD + "class T(unittest.TestCase):\n    def helper(self):\n        return time.monotonic()\n    def test_a(self):\n        self.helper()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a clock in setUp", HEAD + "class T(unittest.TestCase):\n    def setUp(self):\n        self.start = time.monotonic()\n    def test_a(self):\n        pass\n    def test_b(self):\n        pass\n",
     ["T.test_a", "T.test_b"]),
    ("a child script that a test runs", "import subprocess\nimport unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        subprocess.run(['python', '-c', 'import time\\nprint(time.perf_counter())'])\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a child script in an f-string", "import subprocess\nimport unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        n = 3\n        subprocess.run(['python', '-c', f'import time\\nx = {n}\\nprint(time.monotonic())'])\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a child script in a constant of the module", "import subprocess\nimport unittest\nCHILD = 'import time\\nprint(time.monotonic())'\nclass T(unittest.TestCase):\n    def test_a(self):\n        subprocess.run(['python', '-c', CHILD])\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a string that names a clock and is no script", "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        print('time.monotonic()')\n",
     []),
    ("a clock that no test names", HEAD + "def unused():\n    return time.monotonic()\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n",
     []),
    ("a class that is no TestCase", HEAD + "class T:\n    def test_a(self):\n        time.monotonic()\n",
     []),
    ("a timed method that is no test", HEAD + "class T(unittest.TestCase):\n    def helper(self):\n        return time.monotonic()\n    def test_a(self):\n        pass\n",
     []),
    ("a test that loops over planted defects", HEAD + "PLANTS = [1, 2]\nclass T(unittest.TestCase):\n    def test_a(self):\n        time.monotonic()\n    def test_each_plant(self):\n        for plant in PLANTS:\n            time.monotonic()\n",
     ["T.test_a"]),
    ("a clock in setUpClass", HEAD + "class T(unittest.TestCase):\n    @classmethod\n    def setUpClass(cls):\n        cls.start = time.monotonic()\n    def test_a(self):\n        pass\n    def test_b(self):\n        pass\n",
     ["T.test_a", "T.test_b"]),
    ("a clock in tearDownClass", HEAD + "class T(unittest.TestCase):\n    @classmethod\n    def tearDownClass(cls):\n        cls.end = time.perf_counter()\n    def test_a(self):\n        pass\n    def test_b(self):\n        pass\n",
     ["T.test_a", "T.test_b"]),
    ("a clock in setUpModule", HEAD + "def setUpModule():\n    time.monotonic()\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\nclass U(unittest.TestCase):\n    def test_b(self):\n        pass\n",
     ["T.test_a", "U.test_b"]),
    ("a clock in tearDownModule", HEAD + "def tearDownModule():\n    time.process_time()\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\nclass U(unittest.TestCase):\n    def test_b(self):\n        pass\n",
     ["T.test_a", "U.test_b"]),
    ("a module hook that reads no clock", HEAD + "def setUpModule():\n    pass\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n",
     []),
    ("a setUpModule that is a method of a class", HEAD + "class T(unittest.TestCase):\n    def setUpModule(self):\n        time.monotonic()\n    def test_a(self):\n        pass\n",
     []),
    ("a clock in nanoseconds in a test", HEAD + "class T(unittest.TestCase):\n    def test_a(self):\n        time.monotonic_ns()\n    def test_b(self):\n        time.perf_counter_ns()\n    def test_c(self):\n        pass\n",
     ["T.test_a", "T.test_b"]),
    ("a timed test that loops over shapes", HEAD + "SHAPES = [1, 2]\nclass T(unittest.TestCase):\n    def test_a(self):\n        for shape in SHAPES:\n            time.monotonic()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a clock through a reference", HEAD + "def wait(clock):\n    return clock()\nclass T(unittest.TestCase):\n    def test_a(self):\n        wait(clock=time.monotonic)\n",
     ["T.test_a"]),
    # #723: the shape of the problem helpers of test_write_report.py, run through getattr over a tuple of their names.
    ("a method that a test runs by its name in a tuple of the class", HEAD + "class T(unittest.TestCase):\n    def slow_problems(self):\n        return time.monotonic()\n    def fast_problems(self):\n        return []\n    NAMES = (\"fast_problems\", \"slow_problems\")\n    def test_a(self):\n        for name in self.NAMES:\n            getattr(self, name)()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a method that a test runs by its name in a list of the class", HEAD + "class T(unittest.TestCase):\n    def slow_problems(self):\n        return time.monotonic()\n    NAMES = [\"slow_problems\"]\n    def test_a(self):\n        for name in self.NAMES:\n            getattr(self, name)()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a tuple of names that no test reads", HEAD + "class T(unittest.TestCase):\n    def slow_problems(self):\n        return time.monotonic()\n    NAMES = (\"slow_problems\",)\n    def test_a(self):\n        pass\n",
     []),
    ("a test that reads another attribute than the tuple of names", HEAD + "class T(unittest.TestCase):\n    def slow_problems(self):\n        return time.monotonic()\n    NAMES = (\"slow_problems\",)\n    def test_a(self):\n        self.other\n",
     []),
    ("a tuple of names that another class of the file holds", HEAD + "class A(unittest.TestCase):\n    def slow_problems(self):\n        return time.monotonic()\n    NAMES = (\"slow_problems\",)\n    def test_a(self):\n        for name in self.NAMES:\n            getattr(self, name)()\nclass B(unittest.TestCase):\n    NAMES = (\"case-one\",)\n    def test_b(self):\n        for name in self.NAMES:\n            pass\n",
     ["A.test_a"]),
    ("a tuple of names of methods that read no clock", HEAD + "class T(unittest.TestCase):\n    def fast_problems(self):\n        return []\n    NAMES = (\"fast_problems\", \"no_such_method\")\n    def test_a(self):\n        for name in self.NAMES:\n            getattr(self, name)()\n",
     []),
    # #13: a name in the tuple that is a string constant of the module (a child script) is no method that the test runs.
    ("a tuple of names that lists a string constant of the module", HEAD + "CHILD = 'import time\\nprint(time.monotonic())'\nclass T(unittest.TestCase):\n    NAMES = (\"CHILD\",)\n    def test_a(self):\n        for name in self.NAMES:\n            getattr(self, name)\n",
     []),
    # #9: a clock reached through an assignment, a lambda, a partial, a star import, a loop, or a method of an object of a class of the file.
    ("a clock kept under a name in the class", HEAD + "class T(unittest.TestCase):\n    clock = time.perf_counter\n    def test_a(self):\n        self.clock()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a clock kept under a name in the module", HEAD + "now = time.monotonic\nclass T(unittest.TestCase):\n    def test_a(self):\n        now()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a lambda around a clock kept in the module", HEAD + "tick = lambda: time.monotonic()\nclass T(unittest.TestCase):\n    def test_a(self):\n        tick()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a partial around a clock kept in the class", "import functools\n" + HEAD + "class T(unittest.TestCase):\n    tick = functools.partial(time.monotonic)\n    def test_a(self):\n        self.tick()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a name that holds no clock", HEAD + "now = time.sleep\nclass T(unittest.TestCase):\n    def test_a(self):\n        now()\n",
     []),
    ("a clock from a star import", "from time import *\nimport unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        monotonic()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a clock of an event loop", "import asyncio\nimport unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        loop = asyncio.new_event_loop()\n        loop.time()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a clock of the running loop", "import asyncio\nimport unittest\nclass T(unittest.TestCase):\n    async def test_a(self):\n        asyncio.get_running_loop().time()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a time method of an object that is no loop", "import datetime\nimport unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        datetime.datetime.now().time()\n",
     []),
    ("a method of an object of a class of the file", HEAD + "class Helper:\n    def wait(self):\n        return time.monotonic()\nclass T(unittest.TestCase):\n    def test_a(self):\n        helper = Helper()\n        helper.wait()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a method of an object made in the call", HEAD + "class Helper:\n    def wait(self):\n        return time.monotonic()\nclass T(unittest.TestCase):\n    def test_a(self):\n        Helper().wait()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a method named through its class", HEAD + "class Helper:\n    @staticmethod\n    def wait():\n        return time.monotonic()\nclass T(unittest.TestCase):\n    def test_a(self):\n        Helper.wait()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a method of an object that is no class of the file", HEAD + "class Helper:\n    def run(self):\n        return time.monotonic()\nclass T(unittest.TestCase):\n    def test_a(self):\n        other = make()\n        other.run()\n",
     []),
    # #114: an instance that a name holds in another way than `helper = Helper()` in the test.
    ("an object of the file kept on self in setUp", HELPER + TESTCASE + "    def setUp(self):\n        self.helper = Helper()\n    def test_a(self):\n        self.helper.wait()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("an object of the file kept on the class", HELPER + TESTCASE + "    helper = Helper()\n    def test_a(self):\n        self.helper.wait()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("an object of the file with an annotation", HELPER + TESTCASE + "    def test_a(self):\n        h: Helper = Helper()\n        h.wait()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("an object of the file made by a with", HELPER + TESTCASE + "    def test_a(self):\n        with Helper() as h:\n            h.wait()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("an object of the file taken by a for", HELPER + TESTCASE + "    def test_a(self):\n        for h in [Helper()]:\n            h.wait()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("an object of the file taken by a comprehension", HELPER + TESTCASE + "    def test_a(self):\n        [h.wait() for h in (Helper(),)]\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("an object of the file made by a conditional", HELPER + TESTCASE + "    def test_a(self):\n        h = Helper() if self else None\n        h.wait()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("an object of the file in a tuple of targets", HELPER + TESTCASE + "    def test_a(self):\n        a, b = Helper(), Helper()\n        b.wait()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("an object of the file that an annotation declares", HELPER + TESTCASE + "    def use(self, h: Helper):\n        h.wait()\n    def test_a(self):\n        self.use(None)\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("an object that is made by make()", HELPER + TESTCASE + "    def test_a(self):\n        with make() as h:\n            h.wait()\n        for g in make():\n            g.wait()\n        self.helper = make()\n        self.helper.wait()\n",
     []),
    ("an annotation that is no class of the file", HELPER + TESTCASE + "    def use(self, h: Other):\n        h.wait()\n    def test_a(self):\n        self.use(None)\n",
     []),
    ("an object whose __init__ reads a clock", HEAD + "class Helper:\n    def __init__(self):\n        self.start = time.monotonic()\n" + TESTCASE + "    def test_a(self):\n        Helper()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("an object whose __init__ reads no clock", HEAD + "class Quiet:\n    def __init__(self):\n        self.count = 1\n" + TESTCASE + "    def test_a(self):\n        Quiet()\n",
     []),
    ("a with over an object whose __enter__ reads a clock", HEAD + "class Timer:\n    def __enter__(self):\n        self.begun = time.monotonic()\n        return self\n    def __exit__(self, *args):\n        pass\n" + TESTCASE + "    def test_a(self):\n        with Timer():\n            pass\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a clock set on self in the __init__ of a helper class", HEAD + "class Helper:\n    def __init__(self):\n        self.clock = time.monotonic\nhelper = Helper()\n" + TESTCASE + "    def test_a(self):\n        helper.clock()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a method of a nested class made through self", HEAD + TESTCASE + "    class Inner:\n        def wait(self):\n            return time.monotonic()\n    def test_a(self):\n        self.Inner().wait()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a method of a nested class made through the class", HEAD + TESTCASE + "    class Inner:\n        def wait(self):\n            return time.monotonic()\n    def test_a(self):\n        T.Inner().wait()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("an object of a nested class kept under a name", HEAD + TESTCASE + "    class Inner:\n        def wait(self):\n            return time.monotonic()\n    def test_a(self):\n        i = self.Inner()\n        i.wait()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a clock of an event loop kept under a name that has no loop", "import asyncio\nimport unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        ev = asyncio.get_event_loop()\n        ev.time()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a clock of an event loop kept on self under a name that has no loop", "import asyncio\nimport unittest\nclass T(unittest.TestCase):\n    def setUp(self):\n        self.ev = asyncio.new_event_loop()\n    def test_a(self):\n        self.ev.time()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a time method of a name that holds no loop", "import datetime\nimport unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        now = datetime.datetime.now()\n        now.time()\n",
     []),
    ("a clock kept under a name in an if", HEAD + "now = None\nif True:\n    now = time.monotonic\n" + TESTCASE + "    def test_a(self):\n        now()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a clock kept under a name in a try", HEAD + "try:\n    now = time.monotonic\nexcept ImportError:\n    now = None\n" + TESTCASE + "    def test_a(self):\n        now()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a clock kept under a name in an if of the class", HEAD + TESTCASE + "    if True:\n        clock = time.monotonic\n    def test_a(self):\n        self.clock()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a clock kept under a name with an annotation", HEAD + "now: object = time.monotonic\n" + TESTCASE + "    def test_a(self):\n        now()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a clock kept under a name in a tuple of targets", HEAD + "now, tick = time.monotonic, time.perf_counter\n" + TESTCASE + "    def test_a(self):\n        now()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    # #135: one row for each rule of #114 that no row above needs. Each source gives its case through that rule alone.
    ("an object of the file in a starred target", HELPER + TESTCASE + "    def test_a(self):\n        _, *rest = Helper(), Helper()\n        rest.wait()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a clock of an event loop kept under a name that has no loop, with an annotation", "import asyncio\nimport unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        ev: object = asyncio.get_event_loop()\n        ev.time()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a clock kept under a name in the else of an if", HEAD + "if False:\n    pass\nelse:\n    now = time.monotonic\n" + TESTCASE + "    def test_a(self):\n        now()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a clock kept under a name in the finally of a try", HEAD + "try:\n    pass\nfinally:\n    now = time.monotonic\n" + TESTCASE + "    def test_a(self):\n        now()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a clock kept under a name in an except handler", HEAD + "try:\n    pass\nexcept ImportError:\n    now = time.monotonic\n" + TESTCASE + "    def test_a(self):\n        now()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a clock kept under a name in a case of a match", HEAD + "match 1:\n    case 1:\n        now = time.monotonic\n" + TESTCASE + "    def test_a(self):\n        now()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a clock kept under a name in a nested class", HEAD + TESTCASE + "    class Inner:\n        clock = time.monotonic\n    def test_a(self):\n        self.clock()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a with over an object whose async __aenter__ reads a clock", HEAD + "class Timer:\n    async def __aenter__(self):\n        self.begun = time.monotonic()\n        return self\n    async def __aexit__(self, *args):\n        pass\n" + TESTCASE + "    async def test_a(self):\n        async with Timer():\n            pass\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a with over an object whose async __aexit__ alone reads a clock", HEAD + "class Timer:\n    async def __aenter__(self):\n        return self\n    async def __aexit__(self, *args):\n        self.ended = time.monotonic()\n" + TESTCASE + "    async def test_a(self):\n        async with Timer():\n            pass\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("a with over an object whose __exit__ alone reads a clock", HEAD + "class Timer:\n    def __enter__(self):\n        return self\n    def __exit__(self, *args):\n        self.ended = time.monotonic()\n" + TESTCASE + "    def test_a(self):\n        with Timer():\n            pass\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("an object of the file made by an async with", HELPER + TESTCASE + "    async def test_a(self):\n        async with Helper() as h:\n            h.wait()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("an object of the file taken by an async for", HELPER + TESTCASE + "    async def test_a(self):\n        async for h in [Helper()]:\n            h.wait()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("an object whose __init__ runs a child script that reads a clock", "import subprocess\nimport unittest\nclass Helper:\n    def __init__(self):\n        subprocess.run(['python', '-c', 'import time\\nprint(time.perf_counter())'])\n" + TESTCASE + "    def test_a(self):\n        Helper()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("an object of the file made in the else of a conditional", HELPER + TESTCASE + "    def test_a(self):\n        h = None if self else Helper()\n        h.wait()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("an object of the file in a set", HELPER + TESTCASE + "    def test_a(self):\n        for h in {Helper()}:\n            h.wait()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("an object of the file that an annotation declares with no value", HELPER + TESTCASE + "    def test_a(self):\n        h: Helper\n        h.wait()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
    ("an object of the file made with an annotation that is no class of the file", HELPER + TESTCASE + "    def test_a(self):\n        h: object = Helper()\n        h.wait()\n    def test_b(self):\n        pass\n",
     ["T.test_a"]),
]


def case_the_cases_are_the_test_methods_whose_bound_a_clock_reads_through_helpers_and_children(m):
    """Each source of CASE_FIXTURE gives exactly its cases: a clock in a body, in a helper, in a helper of a helper, in a method of
    self, in setUp, setUpClass or tearDownClass (every test of the class), in setUpModule or tearDownModule (every test of the module), in a child script (inline, in an f-string, in a constant of the module) and as a
    reference are timed. A string that names a clock and is no script, a clock that no test names, a class with no TestCase base,
    a method not named test, a setUpModule that is a method of a class and a test that loops over planted defects are not. A
    timed test that loops over anything but plants (shapes) is. A clock kept under a name (an assignment, a lambda, a partial, in the
    class or the module), from a star import, or an event loop's loop.time(), and a method of an object of a class of the file, are
    followed (#9). A string constant that a tuple of names lists is no method (#13). An object of the file kept on self or the class,
    made by a with, a for, a comprehension, an annotation or a conditional, in a tuple of targets, or declared by an argument's
    annotation is followed, and so is a nested class, the `__init__` of a class that a test makes and the `__enter__` of a with, a clock
    set on self, a clock alias under an if or a try, with an annotation or in a tuple, and an event loop kept under a name that has no
    loop in it; an object that make() returns or an annotation of a class that is not in the file is not (#114). The rows of #135 give
    each of those rules a row that needs it alone: a starred target, the annotated form of the loop rule, a clock alias under else,
    finally, an except handler, a case or a nested class, an async with or for, the async methods and `__exit__` of a class, a child script in
    an `__init__`, each branch of a conditional, a set, and each half of an annotated assignment."""
    problems = []
    for what, source, want in CASE_FIXTURE:
        problems += is_exactly(what, m.timed_cases(source), want)
    return problems


def case_pass_problem_names_why_a_pass_did_not_pass(m):
    """The reason for each way a pass can fail, and an empty reason for a pass, including one where some cases skipped."""
    table = [((0, (3, 3), 3), ""), ((0, (3, 1), 3), ""), ((1, (3, 3), 3), "exited 1"), (("TIMEOUT", None, 3), "exited TIMEOUT"),
             ((0, None, 3), "left before the runner counted its cases, so nothing it printed proves anything"),
             ((0, (2, 2), 3), "ran 2 cases and 3 were asked for"), ((0, (4, 4), 3), "ran 4 cases and 3 were asked for"),
             ((0, (3, 0), 3), "no case passed, every case was skipped")]
    problems = []
    for args, want in table:
        problems += is_exactly(f"pass_problem{args}", m.pass_problem(*args), want)
    return problems


def case_a_python_that_is_not_the_one_in_the_name_is_a_problem(m):
    """3.12 where 3.13 is expected is a problem that names both. No expected Python, or the same one, is none."""
    problems = is_exactly("a Python that is another one", m.python_problem("3.13", (3, 12, 1)).startswith("this job is named for Python 3.13 and runs Python"), True)
    problems += is_exactly("the same Python", m.python_problem("3.13", (3, 13, 0)), "")
    problems += is_exactly("no Python expected", m.python_problem("", (3, 12, 1)), "")
    return problems


def case_a_pass_that_hangs_is_stopped_and_keeps_the_output_it_had(m):
    """One pass is run with a time limit that ends before the 15 minutes of the job, and a pass that hits it comes back as TIMEOUT with
    the lines it had printed and no count. The child process is a fake that records how it was run and raises the timeout."""
    seen = {}

    def hangs(argv, **kwargs):
        seen.update(kwargs)
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"), output=b"first line\n\nsecond line\n")

    real = m.subprocess
    m.subprocess = types.SimpleNamespace(run=hangs, TimeoutExpired=subprocess.TimeoutExpired)
    try:
        got = m.run_one("x/test_a.py", ["T.test_a"], ".")
    finally:
        m.subprocess = real  # the module is shared by the cases that follow
    problems = is_exactly("a pass that hangs", got, ("TIMEOUT", ["first line", "second line"], None))
    timeout = seen.get("timeout")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout < 15 * 60:
        problems.append(f"a pass is run with timeout={timeout!r}: a case that hangs would hold the job until its own limit")
    return problems


def fake_runner(failing):
    """A runner that records its calls and fails the passes in `failing` as {(file, pass number)}, counting each file's calls."""
    calls, seen = [], {}

    def runner(rel, ids):
        calls.append(rel)
        seen[rel] = seen.get(rel, 0) + 1
        if (rel, seen[rel]) in failing:
            return 1, ["Ran 1 test", "FAILED (failures=1)"], (len(ids), len(ids) - 1)
        return 0, ["Ran test", "OK"], (len(ids), len(ids))
    return calls, runner


def case_every_pass_runs_even_after_one_failed_and_each_failed_pass_is_named(m):
    """Two files, three passes each, the second pass of the first file fails: all six passes run in order (a file's passes in a
    row), the failure names the file, the pass and why, and the rows count the passes that passed."""
    calls, runner = fake_runner({("a.py", 2)})
    lines = []
    failures, rows = m.run_all({"a.py": ["T.t1", "T.t2"], "b.py": ["T.t3"]}, runner, out=lines.append)
    problems = is_exactly("the calls", calls, ["a.py", "a.py", "a.py", "b.py", "b.py", "b.py"])
    problems += is_exactly("the failures", failures, [("a.py", 2, "exited 1")])
    problems += is_exactly("the rows", [row[:3] for row in rows], [("a.py", 2, 2), ("b.py", 1, 3)])
    problems += [] if any("FAIL a.py pass 2 of 3" in line for line in lines) else ["the output has no FAIL line for the second pass of a.py"]
    return problems


def make_tree(folder):
    """A tree with two test files that have timed cases (one case in x/test_a.py, two in x/test_c.py) and one that has none."""
    root = pathlib.Path(folder)
    (root / "x").mkdir()
    (root / "x" / "test_a.py").write_text(CASE_FIXTURE[0][1], encoding="utf-8")
    (root / "x" / "test_c.py").write_text(
        HEAD + "class T(unittest.TestCase):\n    def setUp(self):\n        self.start = time.monotonic()\n    def test_a(self):\n        pass\n    def test_b(self):\n        pass\n",
        encoding="utf-8")
    (root / "x" / "test_b.py").write_text("import unittest\nclass U(unittest.TestCase):\n    def test_a(self):\n        pass\n", encoding="utf-8")
    return root


def case_the_repeat_fails_on_a_failed_pass_on_no_timed_case_and_on_another_python(m):
    """run_command over a small tree returns 0 when every pass passes (and runs only the two files with a timed case, three passes
    of each), 1 when a pass fails, 1 with no runner call for a tree with no timed case, and 1 with no runner call on another Python. It writes the table
    to the summary file."""
    problems = []
    with tempfile.TemporaryDirectory() as folder:
        root = make_tree(folder)
        summary = root / "summary.md"
        calls, runner = fake_runner(set())
        lines = []
        rc = m.run_command(root, runner, {"GITHUB_STEP_SUMMARY": str(summary)}, lines.append)
        problems += is_exactly("the exit code of a green repeat", rc, 0)
        problems += is_exactly("the files run", calls, ["x/test_a.py"] * 3 + ["x/test_c.py"] * 3)
        written = summary.read_text(encoding="utf-8")
        problems += [] if "| x/test_a.py | 1 | 3 of 3 |" in written else ["the summary has no row for x/test_a.py"]
        problems += [] if "| x/test_c.py | 2 | 3 of 3 |" in written else ["the summary has no row for x/test_c.py"]
        calls, runner = fake_runner({("x/test_a.py", 3)})
        problems += is_exactly("the exit code of a repeat with a failed pass", m.run_command(root, runner, {}, lines.append), 1)
        calls, runner = fake_runner(set())
        problems += is_exactly("the exit code on another Python", m.run_command(root, runner, {"EXPECTED_PYTHON": "2.7"}, lines.append), 1)
        problems += is_exactly("the calls on another Python", calls, [])
        (root / "x" / "test_a.py").write_text("import unittest\n", encoding="utf-8")
        (root / "x" / "test_c.py").write_text("import unittest\n", encoding="utf-8")
        problems += is_exactly("the exit code of a tree with no timed case", m.run_command(root, runner, {}, lines.append), 1)
        problems += is_exactly("the calls for a tree with no timed case", calls, [])
    return problems


def case_the_speed_of_the_runner_is_logged_at_the_start_and_after_a_failed_pass_and_changes_no_result(m):
    """The fixed loop of #21. run_command logs its speed once at the start, before the first pass, and run_all after each failed pass
    up to SPEED_CHECKS_AFTER_FAILURES, never after a pass that passed. The lines go to the summary too. The failures, the rows and
    the exit code are the same as with no speed at all. The ratio is the time over the time of a normal runner, and the loop reads
    the clock it is given."""
    problems = []

    def speed():
        return 2 * m.SPEED_REFERENCE_SECONDS

    calls, runner = fake_runner({("a.py", 2)})
    lines, speeds = [], []
    failures, rows = m.run_all({"a.py": ["T.t1", "T.t2"], "b.py": ["T.t3"]}, runner, out=lines.append, speed=speed, speeds=speeds)
    problems += is_exactly("the failures with a speed", failures, [("a.py", 2, "exited 1")])
    problems += is_exactly("the rows with a speed", [row[:3] for row in rows], [("a.py", 2, 2), ("b.py", 1, 3)])
    logged = [line for line in lines if line.startswith("runner speed")]
    problems += is_exactly("the speed lines of one failed pass", logged, [m.speed_line("after pass 2 of a.py", speed())])
    problems += is_exactly("the speed lines kept for the summary", speeds, logged)
    fail_at = next((i for i, line in enumerate(lines) if "FAIL a.py pass 2 of 3" in line), None)
    speed_at = next((i for i, line in enumerate(lines) if line.startswith("runner speed")), None)
    problems += [] if fail_at is not None and speed_at is not None and speed_at > fail_at else ["the speed line is not after the failed pass"]
    calls, runner = fake_runner({(rel, n) for rel in ("a.py", "b.py", "c.py") for n in (1, 2, 3)})
    lines = []
    m.run_all({"a.py": ["T.t1"], "b.py": ["T.t2"], "c.py": ["T.t3"]}, runner, out=lines.append, speed=speed)
    problems += is_exactly("the speed lines of nine failed passes", sum(line.startswith("runner speed") for line in lines),
                           m.SPEED_CHECKS_AFTER_FAILURES)
    with tempfile.TemporaryDirectory() as folder:
        root = make_tree(folder)
        summary = root / "summary.md"
        for failing, want in ((set(), 0), ({("x/test_a.py", 3)}, 1)):
            calls, runner = fake_runner(failing)
            lines = []
            rc = m.run_command(root, runner, {"GITHUB_STEP_SUMMARY": str(summary)}, lines.append, speed=speed)
            problems += is_exactly(f"the exit code with a speed and {len(failing)} failed pass", rc, want)
            start = m.speed_line("at the start", speed())
            problems += [] if lines[:1] == [start] else [f"the first line is not the speed at the start: {lines[:1]!r}"]
            problems += [] if f"- {start}" in summary.read_text(encoding="utf-8") else ["the summary has no speed line"]
            summary.unlink()
    problems += [] if "2.0 times a normal runner" in m.speed_line("x", 0.5, reference=0.25) else ["the ratio is not the time over the reference"]
    ticks = iter([10.0, 10.75])
    problems += is_exactly("the time of the loop on a given clock", m.speed_seconds(loops=3, clock=lambda: next(ticks)), 0.75)
    return problems


def case_the_gate_passes_only_on_success_and_the_list_names_each_case(m):
    """The last job of the workflow passes for `success` and fails for failure, cancelled, skipped and nothing, through main as the
    workflow runs it. The `list` command prints one `path::Class.method` for each timed case of a small tree (make_tree), all of them
    and in order. It reads the small tree and not the real one: the one case that reads the real tree is the tree case."""
    problems = []
    quiet = io.StringIO()
    with contextlib.redirect_stdout(quiet):
        problems += is_exactly("gate success", m.main(["gate", "success"]), 0)
        for word in ("failure", "cancelled", "skipped", ""):
            problems += is_exactly(f"gate {word!r}", m.main(["gate", word]), 1)
    printed = io.StringIO()
    with tempfile.TemporaryDirectory() as folder:
        with contextlib.redirect_stdout(printed):
            rc = m.main(["list"], make_tree(folder))
    problems += is_exactly("the exit code of list", rc, 0)
    problems += is_exactly("the lines of list", printed.getvalue().splitlines(),
                           ["x/test_a.py::T.test_a", "x/test_c.py::T.test_a", "x/test_c.py::T.test_b"])
    return problems


def case_the_imports_check_fails_on_a_timed_file_the_repeat_cannot_import_and_names_it(m):
    """imports_command imports each file that the repeat runs (#381, test_lite_deadline.py died at import in the repeat job because
    it imports langgraph and the job installed nothing). A tree whose timed files import fine passes, and the file's own main does
    not run. A timed file that imports a package that is not installed fails the run, the output names that file and the package
    and not the files that passed, and the folder of the file is on the path (a helper beside it imports). It fails with no import
    on another Python, and on a tree with no timed case."""
    problems = []
    with tempfile.TemporaryDirectory() as folder:
        root = make_tree(folder)
        (root / "x" / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
        # Its main would end the process with 5 if the file ran as __main__, and it needs the helper beside it.
        (root / "x" / "test_e.py").write_text(
            HEAD + "import helper\nclass T(unittest.TestCase):\n    def test_a(self):\n        time.monotonic()\nif __name__ == '__main__':\n    raise SystemExit(5)\n",
            encoding="utf-8")
        lines = []
        problems += is_exactly("the exit code when every file imports", m.imports_command(root, environ={}, out=lines.append), 0)
        problems += is_exactly("the OK lines", sorted(ln for ln in lines if ln.startswith("OK")),
                               ["OK   x/test_a.py imports", "OK   x/test_c.py imports", "OK   x/test_e.py imports"])
        (root / "x" / "test_d.py").write_text(
            HEAD + "import no_such_package_of_the_repeat_job\nclass T(unittest.TestCase):\n    def test_a(self):\n        time.monotonic()\n",
            encoding="utf-8")
        lines = []
        problems += is_exactly("the exit code with a file that cannot be imported", m.imports_command(root, environ={}, out=lines.append), 1)
        text = "\n".join(lines)
        problems += [] if "FAIL x/test_d.py cannot be imported" in text else ["the output does not name x/test_d.py as failed"]
        problems += [] if "no_such_package_of_the_repeat_job" in text else ["the output does not show the missing package"]
        problems += [] if "TOTAL files=4 cannot_be_imported=1" in text else ["the total line is wrong: " + text[-300:]]
        problems += [f"the output names {name} as failed" for name in ("test_a.py", "test_c.py", "test_e.py") if f"FAIL x/{name}" in text]
        calls = []
        problems += is_exactly("the exit code on another Python", m.imports_command(root, lambda rel: calls.append(rel) or (0, []), {"EXPECTED_PYTHON": "2.7"}, lines.append), 1)
        problems += is_exactly("the imports on another Python", calls, [])
        problems += is_exactly("the files imported", (m.imports_command(root, lambda rel: calls.append(rel) or (0, []), {}, lines.append), calls),
                               (0, ["x/test_a.py", "x/test_c.py", "x/test_d.py", "x/test_e.py"]))
        for name in ("test_a.py", "test_c.py", "test_d.py", "test_e.py"):
            (root / "x" / name).write_text("import unittest\n", encoding="utf-8")
        calls.clear()
        problems += is_exactly("the exit code of a tree with no timed case", m.imports_command(root, lambda rel: calls.append(rel) or (0, []), {}, lines.append), 1)
        problems += is_exactly("the imports of a tree with no timed case", calls, [])
    return problems


def case_the_repeat_installs_the_requirements_file_of_its_python_and_the_install_names_what_is_missing(m):
    """The repeat job runs Python 3.13 and installs the file that tools/ci_select.py gives 3.13 (not the pin of 3.10), which is in
    the tree. install_command runs pip install -r on that file with the Python that runs it and returns pip's exit code, and fails with
    no call to pip for a tree that lacks the file."""
    problems = []
    spec = importlib.util.spec_from_file_location("ci_select_for_the_requirements", HERE / "ci_select.py")
    ci_select = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = ci_select
    spec.loader.exec_module(ci_select)
    problems += is_exactly("the Python of the repeat", m.REPEAT_PYTHON, "3.13")
    problems += is_exactly("the requirements of the repeat", m.REPEAT_REQUIREMENTS, ci_select.requirements_for(m.REPEAT_PYTHON))
    problems += [] if (TREE / m.REPEAT_REQUIREMENTS).is_file() else [f"{m.REPEAT_REQUIREMENTS} is not in the tree"]
    commands = []

    def fake_pip(command, cwd=None):
        commands.append((command, cwd))
        return types.SimpleNamespace(returncode=7)

    lines = []
    problems += is_exactly("the exit code of pip", m.install_command(TREE, fake_pip, lines.append), 7)
    problems += is_exactly("the pip command", [c for c, _ in commands],
                           [[sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-r", str(TREE / m.REPEAT_REQUIREMENTS)]])
    commands.clear()
    with tempfile.TemporaryDirectory() as folder:
        problems += is_exactly("the exit code of a tree with no file", m.install_command(folder, fake_pip, lines.append), 1)
    problems += is_exactly("the pip commands of a tree with no file", commands, [])
    return problems


def jobs_of(text):
    """{job name: its text} of the jobs section of a workflow file."""
    jobs, name = {}, None
    for line in text.split("\n")[text.split("\n").index("jobs:") + 1:]:
        found = re.fullmatch(r"  ([\w-]+):\s*", line)
        if found:
            name = found.group(1)
            jobs[name] = ""
        elif name:
            jobs[name] += line + "\n"
    return jobs


def top_block(text, key):
    """The lines under the top-level `key:` of a workflow file, up to the next line that starts in column 0 (a key or a comment), with
    the blank lines at the end dropped, or None when the file has no such key."""
    lines = text.split("\n")
    if key + ":" not in lines:
        return None
    block = []
    for line in lines[lines.index(key + ":") + 1:]:
        if line and not line.startswith(" "):
            break
        block.append(line)
    return "\n".join(block).rstrip("\n")


def workflow_problems(text):
    """What is wrong with the text of repeat-timed.yml: the jobs it must have, the timeout of each, the gate that fails unless the
    repeat succeeded (and runs after a failed one), no pull request in the triggers or in a job test (the draft test of the old
    pull request trigger reads null for a daily run and would skip every job), the Python, and a checkout that keeps no credential.
    The alarm job has its own cases in tools/test_ci_alarm.py."""
    problems = []
    jobs = jobs_of(text)
    problems += is_exactly("the jobs", sorted(jobs), ["alarm", "repeat", "repeat-ok"])
    repeat, gate = jobs.get("repeat", ""), jobs.get("repeat-ok", "")
    for name, job in (("repeat", repeat), ("repeat-ok", gate)):
        if not re.search(r"^    timeout-minutes: \d+$", job, re.MULTILINE):
            problems.append(f"{name} has no timeout")
        if "pull_request" in job:
            problems.append(f"{name} reads the pull request, which a daily run has none of")
    if "    if:" in repeat:
        problems.append("the repeat has a job test, so a daily run can skip it")
    for needle in ('python-version: "3.13"', 'EXPECTED_PYTHON: "3.13"', "run: python tools/timed_files.py run"):
        if needle not in repeat:
            problems.append(f"repeat has no line {needle!r}")
    # The install of the packages (#381) comes before the passes, and reads its file from tools/timed_files.py.
    if "      - run: python tools/timed_files.py install\n" not in repeat:
        problems.append("repeat does not install the packages of the timed cases")
    elif "timed_files.py run" in repeat and repeat.index("timed_files.py install") > repeat.index("timed_files.py run"):
        problems.append("repeat installs the packages after its passes")
    if "    needs: repeat\n" not in gate:
        problems.append("repeat-ok does not need repeat")
    if not re.search(r"^    if: always\(\)$", gate, re.MULTILINE):
        problems.append("repeat-ok does not run after a repeat that failed")
    for needle in ("RESULT: ${{ needs.repeat.result }}", 'run: python3 tools/timed_files.py gate "$RESULT"'):
        if needle not in gate:
            problems.append(f"repeat-ok has no line {needle!r}")
    if text.count("uses: actions/checkout@") != text.count("persist-credentials: false"):
        problems.append("a checkout keeps its credential")
    # The triggers are exactly the daily schedule and a manual run: no pull request event of any kind (a repeat on every push of a pull
    # request billed minutes for nothing), no pull_request_target (a write token and the secrets of the base) and no workflow_run (it
    # fires for the runs of fork pull requests).
    triggers = "\n".join(line for line in (top_block(text, "on") or "").split("\n") if not line.strip().startswith("#"))
    problems += is_exactly("the triggers", triggers, '  schedule:\n    - cron: "30 6 * * *"\n  workflow_dispatch:')
    problems += is_exactly("the permissions", top_block(text, "permissions"), "  contents: read")
    problems += is_exactly("the concurrency", top_block(text, "concurrency"),
                           "  group: ${{ github.workflow }}-${{ github.run_id }}\n  cancel-in-progress: false")
    # A permission of write anywhere but the alarm job, which holds issues: write and nothing else of write (checked in
    # tools/test_ci_alarm.py), would let a run change the repository.
    outside_alarm = text.replace(jobs.get("alarm", "\0").rstrip("\n"), "")
    problems += [f"a permission of write: {line.strip()}" for line in outside_alarm.split("\n")
                 if not line.strip().startswith("#") and re.search(r":\s*write\b", line)]
    # An action named by a tag or a branch can be moved to other code: each one is pinned to the 40 hex digits of a commit.
    uses = re.findall(r"^\s*(?:- )?uses: (\S+)", text, re.MULTILINE)
    problems += is_exactly("the actions", [u.split("@")[0] for u in uses], ["actions/checkout", "actions/setup-python", "actions/checkout"])
    problems += [f"an action is not pinned to a commit: {u}" for u in uses if not re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", u)]
    problems += [f"a run line reads an expression: {line.strip()}" for line in text.split("\n") if line.strip().startswith("run:") and "${{" in line]
    return problems


def imports_workflow_problems(text):
    """What is wrong with the text of timed-imports.yml (#381): it starts for a pull request alone, reads the contents and nothing
    else, runs one job on Python 3.13 that installs the packages of the repeat with the same command as repeat-timed.yml and only
    then imports the timed files on that Python, and keeps no credential and no unpinned action."""
    problems = []
    jobs = jobs_of(text)
    problems += is_exactly("the jobs", sorted(jobs), ["imports"])
    job = jobs.get("imports", "")
    if not re.search(r"^    timeout-minutes: \d+$", job, re.MULTILINE):
        problems.append("the job has no timeout")
    for needle in ('python-version: "3.13"', 'EXPECTED_PYTHON: "3.13"', "      - run: python tools/timed_files.py install\n",
                   "        run: python tools/timed_files.py imports"):
        if needle not in job:
            problems.append(f"the job has no line {needle!r}")
    if "timed_files.py install" in job and "timed_files.py imports" in job and job.index("timed_files.py install") > job.index("timed_files.py imports"):
        problems.append("the job imports before it installs")
    triggers = "\n".join(line for line in (top_block(text, "on") or "").split("\n") if not line.strip().startswith("#"))
    if not triggers.startswith("  pull_request:\n    paths:\n"):
        problems.append("the workflow does not start on a pull request with a paths list")
    problems += [f"a trigger besides pull_request: {line.strip()}" for line in triggers.split("\n")
                 if re.fullmatch(r"  [\w_]+:\s*", line) and line.strip() != "pull_request:"]
    problems += is_exactly("the permissions", top_block(text, "permissions"), "  contents: read")
    if text.count("uses: actions/checkout@") != text.count("persist-credentials: false"):
        problems.append("a checkout keeps its credential")
    problems += [f"a permission of write: {line.strip()}" for line in text.split("\n")
                 if not line.strip().startswith("#") and re.search(r":\s*write\b", line)]
    uses = re.findall(r"^\s*(?:- )?uses: (\S+)", text, re.MULTILINE)
    problems += is_exactly("the actions", [u.split("@")[0] for u in uses], ["actions/checkout", "actions/setup-python"])
    problems += [f"an action is not pinned to a commit: {u}" for u in uses if not re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", u)]
    problems += [f"a run line reads an expression: {line.strip()}" for line in text.split("\n") if line.strip().startswith("run:") and "${{" in line]
    return problems


def case_the_check_workflow_installs_like_the_repeat_and_then_imports_the_timed_files(m):
    """The text of .github/workflows/timed-imports.yml has no problem."""
    return imports_workflow_problems(IMPORTS_WORKFLOW.read_text(encoding="utf-8"))


def case_the_workflow_has_a_gate_that_fails_unless_the_repeat_succeeded(m):
    """The text of .github/workflows/repeat-timed.yml has no problem."""
    return workflow_problems(WORKFLOW.read_text(encoding="utf-8"))


# A tree of folders with test files and the modules beside them (#720): (the file, its source).
SIBLING_TREE = [
    ("a/tests/test_x.py", "import unittest\nimport helper\nclass T(unittest.TestCase):\n    def test_a(self):\n        helper.wait()\n"
                    "    def test_b(self):\n        pass\n"),
    ("a/tests/test_y.py", "import unittest\nfrom helper import wait\nclass T(unittest.TestCase):\n    def test_a(self):\n        wait()\n"
                    "    def test_b(self):\n        pass\n"),
    ("a/tests/test_deep.py", "import unittest\nfrom outer import go\nclass T(unittest.TestCase):\n    def test_a(self):\n        go()\n"),
    # #135: the module beside the file holds the event loop (`ev = asyncio.get_event_loop()`), and the file holds none.
    ("a/tests/test_loop.py", "import unittest\nimport loop_helper\nclass T(unittest.TestCase):\n    def test_a(self):\n        loop_helper.wait()\n"),
    ("a/tests/loop_helper.py", "import asyncio\nev = asyncio.get_event_loop()\ndef wait():\n    return ev.time()\n"),
    ("a/tests/test_quiet.py", "import unittest\nimport json\nfrom quiet import calm\nclass T(unittest.TestCase):\n    def test_a(self):\n        calm()\n"),
    ("a/tests/test_far.py", "import unittest\nfrom elsewhere import wait\nclass T(unittest.TestCase):\n    def test_a(self):\n        wait()\n"),
    ("a/tests/helper.py", "import time\nimport unittest\ndef wait():\n    return time.monotonic()\nclass NotACase(unittest.TestCase):\n    def test_z(self):\n        time.monotonic()\n"),
    ("a/tests/outer.py", "from inner import clocked\ndef go():\n    return clocked()\n"),
    ("a/tests/inner.py", "import time\ndef clocked():\n    return time.perf_counter()\n"),
    ("a/tests/quiet.py", "def calm():\n    return 1\n"),
    ("b/tests/elsewhere.py", "import time\ndef wait():\n    return time.monotonic()\n"),
    # Beside a test file but in a folder that is not a tests folder: the module is the code under test, and its clock is no bound of the test.
    ("c/test_p.py", "import unittest\nfrom product import run\nclass T(unittest.TestCase):\n    def test_a(self):\n        run()\n"),
    ("c/product.py", "import time\ndef run():\n    return time.monotonic()\n"),
]


def case_a_clock_in_a_module_beside_a_test_file_that_imports_it_makes_the_cases_timed(m):
    """A test file of a tests folder that keeps its clock in a module of that folder (flow_support.py of #720) has timed cases, through
    an import of the module (`import x` or `from x import y`) and through the module that one imports. A module of another folder, a
    module that is not imported, the standard library and a module beside a test file outside a tests folder (the code under test)
    add nothing, and a class of the module is no case of the file that imports it."""
    with tempfile.TemporaryDirectory() as folder:
        root = pathlib.Path(folder)
        for rel, source in SIBLING_TREE:
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(source, encoding="utf-8")
        want = {"a/tests/test_x.py": ["T.test_a"], "a/tests/test_y.py": ["T.test_a"], "a/tests/test_deep.py": ["T.test_a"],
                "a/tests/test_loop.py": ["T.test_a"]}
        return is_exactly("the timed cases of the tree", m.find_timed_cases(root), want)


CASES = [
    case_every_file_that_cannot_run_alone_is_a_test_file_with_a_clock_and_no_case,
    case_every_test_file_of_the_tree_that_uses_a_clock_gives_a_case_or_is_named,
    case_the_finder_reads_code_and_not_comments_strings_or_other_names,
    case_the_cases_are_the_test_methods_whose_bound_a_clock_reads_through_helpers_and_children,
    case_pass_problem_names_why_a_pass_did_not_pass,
    case_a_pass_that_hangs_is_stopped_and_keeps_the_output_it_had,
    case_a_python_that_is_not_the_one_in_the_name_is_a_problem,
    case_every_pass_runs_even_after_one_failed_and_each_failed_pass_is_named,
    case_the_repeat_fails_on_a_failed_pass_on_no_timed_case_and_on_another_python,
    case_the_gate_passes_only_on_success_and_the_list_names_each_case,
    case_the_workflow_has_a_gate_that_fails_unless_the_repeat_succeeded,
    case_a_clock_in_a_module_beside_a_test_file_that_imports_it_makes_the_cases_timed,
    case_the_speed_of_the_runner_is_logged_at_the_start_and_after_a_failed_pass_and_changes_no_result,
    case_the_imports_check_fails_on_a_timed_file_the_repeat_cannot_import_and_names_it,
    case_the_check_workflow_installs_like_the_repeat_and_then_imports_the_timed_files,
    case_the_repeat_installs_the_requirements_file_of_its_python_and_the_install_names_what_is_missing,
]
CASES_BY_NAME = {case.__name__: case for case in CASES}
(NOT_ALONE_CASE, TREE_CASE, FINDER, CASE_LIST, PROBLEM, HANGS, PYTHON, EVERY_PASS, REPEAT, GATE, WORKFLOW_CASE, SIBLING_CASE,
 SPEED, IMPORTS, IMPORTS_WORKFLOW_CASE, INSTALL) = (case.__name__ for case in CASES)

# The statement of timed_cases that follows the names in a tuple of the class, which several plants edit.
LISTED = ("                found.update(text for text in listed.get(node, {}).get(sub.attr, ())\n"
          "                             if any(isinstance(d, (ast.FunctionDef, ast.AsyncFunctionDef)) for d in defs.get(text, ())))\n")

# (name, the exact text to replace once, its replacement, the case that must fail on it)
PLANTS = [
    ("NOT_ALONE names a file that has timed cases", '    "engines/langgraph/tests/test_wait.py": "a script with one main() and no case ids",\n',
     '    "engines/langgraph/tests/test_wait.py": "a script with one main() and no case ids",\n    "engines/step-runner/tests/test_step_runner.py": "no",\n',
     NOT_ALONE_CASE),
    ("NOT_ALONE keeps a file that was renamed", '"engines/langgraph/tests/test_token_shape.py"', '"engines/langgraph/tests/test_token_shape_old.py"', NOT_ALONE_CASE),
    ("NOT_ALONE gives no reason", '"engines/langgraph/tests/test_wait.py": "a script with one main() and no case ids"', '"engines/langgraph/tests/test_wait.py": ""',
     NOT_ALONE_CASE),
    ("NOT_ALONE drops a script that reads a clock", '    "engines/langgraph/tests/test_wait.py": "a script with one main() and no case ids",\n', "", TREE_CASE),
    ("NOT_ALONE drops the events script that needs a SQL Server", '    "components/overnight-events-reader/test_events.py": "a script with one main() that needs a SQL Server",\n', "", TREE_CASE),
    ("a method named in a tuple of the class is not followed, in the tree", LISTED, "", TREE_CASE),
    ("the tree gives no case","        if ids:\n            found[rel] = ids\n", "        if False:\n            found[rel] = ids\n", TREE_CASE),
    ("the finder misses process_time", 'CLOCKS = ("monotonic", "monotonic_ns", "perf_counter", "perf_counter_ns", "process_time")', 'CLOCKS = ("monotonic", "monotonic_ns", "perf_counter", "perf_counter_ns")', FINDER),
    ("the finder misses perf_counter", 'CLOCKS = ("monotonic", "monotonic_ns", "perf_counter", "perf_counter_ns", "process_time")', 'CLOCKS = ("monotonic", "monotonic_ns", "perf_counter_ns", "process_time")', FINDER),
    ("the finder misses monotonic_ns", '"monotonic_ns", ', "", FINDER),
    ("the finder misses perf_counter_ns", '"perf_counter_ns", ', "", FINDER),
    ("the finder misses an aliased module", "modules.update(a.asname or a.name for a in node.names if a.name == \"time\")",
     "modules.update(a.name for a in node.names if a.name == \"time\")", FINDER),
    ("the finder misses an aliased name", "names.update(a.asname or a.name for a in node.names if a.name in CLOCKS)",
     "names.update(a.name for a in node.names if a.name in CLOCKS)", FINDER),
    ("the finder misses a plain from-import", "names.update(a.asname or a.name for a in node.names if a.name in CLOCKS)",
     "names.update(a.asname for a in node.names if a.asname and a.name in CLOCKS)", FINDER),
    ("the finder misses a clock in a child script", " or any(runs_a_timed_child(n) for n in kept)", "", FINDER),
    ("the finder reads the text of a file", 'uses_a_clock((pathlib.Path(root) / rel).read_text(encoding="utf-8"))',
     'any(c in (pathlib.Path(root) / rel).read_text(encoding="utf-8") for c in CLOCKS)', FINDER),
    ("the finder reads every Python file", 'name.startswith("test_") and name.endswith(".py")', 'name.endswith(".py")', FINDER),
    ("the finder walks into .git", 'dirs[:] = [d for d in dirs if d != ".git"]', "pass", FINDER),
    ("no helper is followed", "    reaching = {name for name, nodes in defs.items() if any(direct(n) for n in nodes)}\n", "    reaching = set()\n", CASE_LIST),
    ("a helper of a helper is not followed", "            if name not in reaching and named & reaching:", "            if False:", CASE_LIST),
    ("a method of self is not followed", '("self", "cls", *imported)', '("cls", *imported)', CASE_LIST),
    ("a function named through an imported module is not followed", '("self", "cls", *imported)',
     '("self", "cls")', SIBLING_CASE),
    ("a method named in a tuple of the class is not followed", LISTED, "", CASE_LIST),
    ("a tuple of names is read for any attribute and any string", LISTED,
     "                found.update(text for items in listed.get(node, {}).values() for text in items)\n", CASE_LIST),
    # #13
    ("a string constant in a tuple of names is followed as a method", LISTED,
     "                found.update(text for text in listed.get(node, {}).get(sub.attr, ()) if text in defs)\n", CASE_LIST),
    # #9
    ("a clock kept under a name is not a function that reads one", "            if reads_a_clock(value, modules, names, loops):\n",
     "            if False:\n", CASE_LIST),
    ("a clock kept under a name in a class is not read", "        for holder in [each] + [n for n in ast.walk(each) if isinstance(n, ast.ClassDef)]:\n",
     "        for holder in [each]:\n", CASE_LIST),
    ("a clock kept under a name in the module is not read", "        for holder in [each] + [n for n in ast.walk(each) if isinstance(n, ast.ClassDef)]:\n",
     "        for holder in [n for n in ast.walk(each) if isinstance(n, ast.ClassDef)]:\n", CASE_LIST),
    ("a star import brings in no clock", '            if any(a.name == "*" for a in node.names):\n', "            if False:\n", CASE_LIST),
    ("a star import brings in no clock, in the finder", '            if any(a.name == "*" for a in node.names):\n', "            if False:\n", FINDER),
    ("the clock of a loop is not read", '"loop" in ast.unparse(sub.value).lower()', "False", CASE_LIST),
    ("the clock of a loop is not read, in the finder", '"loop" in ast.unparse(sub.value).lower()', "False", FINDER),
    ("a time method of any object is a clock", '"loop" in ast.unparse(sub.value).lower()', "True", CASE_LIST),
    ("a method of an instance of a class is not followed", "if isinstance(node, ast.Assign) and holds_an_instance(node.value):", "if isinstance(node, ast.Assign) and False:", CASE_LIST),
    ("a method of an object made in the call is not followed", "elif isinstance(sub, ast.Attribute) and (holds_an_instance(sub.value)", "elif isinstance(sub, ast.Attribute) and (False", CASE_LIST),
    ("a method named through its class is not followed", " or names_a_class(sub.value)", "", CASE_LIST),
    ("a method is followed through any object", 'or isinstance(sub.value, ast.Name) and sub.value.id in ("self", "cls", *imported)',
     "or isinstance(sub.value, ast.Name)", CASE_LIST),
    # #114
    ("an object kept on self is not a name that holds an instance", " or bound_names(sub.value) & objects", "", CASE_LIST),
    ("an attribute is not a name that an assignment binds", "    if isinstance(target, ast.Attribute):\n        return {target.attr}\n",
     "    if False:\n        return {target.attr}\n", CASE_LIST),
    ("a tuple of targets binds no name", "    if isinstance(target, (ast.Tuple, ast.List)):\n", "    if False:\n", CASE_LIST),
    ("an object made by an annotated assignment is not read", "elif isinstance(node, ast.AnnAssign) and (names_a_class(node.annotation) or node.value is not None and holds_an_instance(node.value)):",
     "elif False:", CASE_LIST),
    ("an argument with an annotation is not read", "elif isinstance(node, ast.arg) and node.annotation is not None and names_a_class(node.annotation):", "elif False:", CASE_LIST),
    ("an annotation that is no class of the file counts", "node.annotation is not None and names_a_class(node.annotation)", "node.annotation is not None", CASE_LIST),
    ("an object made by a with is not read", "if item.optional_vars is not None and holds_an_instance(item.context_expr):", "if False:", CASE_LIST),
    ("an object taken by a for is not read", "elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)) and holds_an_instance(node.iter):", "elif False:", CASE_LIST),
    ("an object taken by a comprehension is not read", "(ast.For, ast.AsyncFor, ast.comprehension)", "(ast.For, ast.AsyncFor)", CASE_LIST),
    ("an object made by a conditional is not read", "        if isinstance(value, ast.IfExp):\n", "        if False:\n", CASE_LIST),
    ("an object in a list is not read", "(ast.List, ast.Tuple, ast.Set)", "(ast.Tuple, ast.Set)", CASE_LIST),
    ("an object in a tuple is not read", "(ast.List, ast.Tuple, ast.Set)", "(ast.List, ast.Set)", CASE_LIST),
    ("any call makes an object", "            return names_a_class(value.func)\n", "            return True\n", CASE_LIST),
    ("a nested class is no class", "isinstance(node, ast.Attribute) and node.attr in classes", "False", CASE_LIST),
    ("a nested class is not in the classes", "classes = {n.name for each in trees for n in ast.walk(each) if isinstance(n, ast.ClassDef)}",
     "classes = {n.name for each in trees for n in each.body if isinstance(n, ast.ClassDef)}", CASE_LIST),
    ("making an object runs no __init__", '[f"{class_name(sub.func)}.__init__"]', "[]", CASE_LIST),
    ("a with runs no __enter__", "for m in ENTER_EXIT if", "for m in () if", CASE_LIST),
    ("a clock set on an attribute is not a function that reads one", " or isinstance(target, ast.Attribute)", "", CASE_LIST),
    ("a clock kept under an if or a try is not read", "holder_level.update(own_statements(holder.body))", "holder_level.update(holder.body)", CASE_LIST),
    ("a clock kept under a name with an annotation is not read",
     "\n            elif isinstance(node, ast.AnnAssign) and node.value is not None:\n                targets, value = [node.target], node.value", "", CASE_LIST),
    ("an event loop under another name is not read", '        if "loop" in ast.unparse(value).lower():\n', "        if False:\n", CASE_LIST),
    ("an event loop under another name is not read, in the finder", '        if "loop" in ast.unparse(value).lower():\n', "        if False:\n", FINDER),
    ("a name that holds a loop is not a loop in a time call", "or bool(bound_names(sub.value) & loops)", "or False", CASE_LIST),
    ("every name holds a loop", '        if "loop" in ast.unparse(value).lower():\n', "        if True:\n", CASE_LIST),
    ("every name holds a loop, in the finder", '        if "loop" in ast.unparse(value).lower():\n', "        if True:\n", FINDER),
    ("the tuples of names of every class are one","        kept = {}\n", "        kept = listed.setdefault(None, {})\n", CASE_LIST),
    ("setUp is not counted for the class", "        hooked = module_hooked or any(timed(n) for n in body if n.name in HOOKS)\n", "        hooked = module_hooked\n", CASE_LIST),
    ("setUpClass is not counted for the class", '"setUpClass", ', "", CASE_LIST),
    ("tearDownClass is not counted for the class", '"tearDownClass")', ")", CASE_LIST),
    ("a method named setUpModule is a hook of its class", '"tearDownClass")\nMODULE_HOOKS', '"tearDownClass", "setUpModule")\nMODULE_HOOKS', CASE_LIST),
    ("a module hook is not counted for the module", "        hooked = module_hooked or any(", "        hooked = any(", CASE_LIST),
    ("setUpModule is not counted for the module", 'MODULE_HOOKS = ("setUpModule", "tearDownModule")', 'MODULE_HOOKS = ("tearDownModule",)', CASE_LIST),
    ("tearDownModule is not counted for the module", 'MODULE_HOOKS = ("setUpModule", "tearDownModule")', 'MODULE_HOOKS = ("setUpModule",)', CASE_LIST),
    ("any function of the module is a module hook", " and n.name in MODULE_HOOKS)", ")", CASE_LIST),
    ("every test with a loop is left out", '"plant" in ast.unparse(sub.iter).lower()', "True", CASE_LIST),
    ("a loop over any name with a p is left out", '"plant" in ast.unparse(sub.iter).lower()', '"p" in ast.unparse(sub.iter).lower()', CASE_LIST),
    ("a pass has no time limit", "timeout=PASS_TIMEOUT_SECONDS)", "timeout=None)", HANGS),
    ("a child script of a test is not read", "        return reads_a_clock(node, modules, names, loops) or runs_a_timed_child(node)\n",
     "        return reads_a_clock(node, modules, names, loops)\n", CASE_LIST),
    ("a child script in an f-string is not read", '"".join(p.value if isinstance(p, ast.Constant) else "0" for p in node.values)', '""', CASE_LIST),
    ("a string that names a clock and is no script counts", "            if reads_a_clock(child, *clock_names(child)):", "            if any(c in text for c in CLOCKS):", CASE_LIST),
    ("a class with no TestCase base counts", 'or not any("TestCase" in ast.unparse(base) for base in cls.bases)', "or False", CASE_LIST),
    ("a test that loops over planted defects counts", " and not loops_over_plants(n)", "", CASE_LIST),
    ("a method that is no test counts", 'if n.name.startswith("test") and (hooked or timed(n))', "if (hooked or timed(n))", CASE_LIST),
    ("a pass that exits 1 passes", "    if rc != 0:\n        return f\"exited {rc}\"", "    if False:\n        return f\"exited {rc}\"", PROBLEM),
    ("a pass with no count passes", "    if counts is None:\n        return \"left before", "    if False:\n        return \"left before", PROBLEM),
    ("a pass that ran fewer cases passes", "    if started != wanted:", "    if started == 0:", PROBLEM),
    ("a pass that skipped every case passes", "    if passed == 0:", "    if False:", PROBLEM),
    ("another Python passes", "    if expected and f\"{version[0]}.{version[1]}\" != expected:", "    if False:", PYTHON),
    ("the passes of a file stop at the first failure", "                failures.append((rel, number, problem))\n",
     "                failures.append((rel, number, problem))\n                break\n", EVERY_PASS),
    ("a failed pass is not named", "                failures.append((rel, number, problem))\n", "                pass\n", EVERY_PASS),
    ("each file runs once", "        for number in range(1, passes + 1):", "        for number in range(1, 2):", EVERY_PASS),
    ("a passed pass counts twice", "                passed += 1\n", "                passed += 2\n", EVERY_PASS),
    ("a repeat on another Python runs", '    if problem:\n        out(f"repeat error: {problem}")\n        return 1\n',
     '    if False:\n        return 1\n', REPEAT),
    ("a tree with no timed case is green", "    if not cases:\n", "    if False:\n", REPEAT),
    ("a failed pass leaves the exit code 0", "    return 1 if failures else 0\n", "    return 0\n", REPEAT),
    ("the summary is not written", "    if path:\n", "    if False:\n", REPEAT),
    ("the gate passes any result", '    if result == "success":', '    if result != "nothing":', GATE),
    ("main does not run the gate", "        return gate_command(argv[1])\n", "        return 0\n", GATE),
    ("the list drops the last case", "for case in ids))", "for case in ids[:-1]))", GATE),
    ("the list drops the last file", "sorted(find_timed_cases(root).items()) for case in ids))", "sorted(find_timed_cases(root).items())[:-1] for case in ids))", GATE),
    ("the list keeps only the first file", "sorted(find_timed_cases(root).items()) for case in ids))", "sorted(find_timed_cases(root).items())[:1] for case in ids))", GATE),
    ("the repeat keeps only the first file", "    cases = find_timed_cases(root)\n", "    cases = dict(list(find_timed_cases(root).items())[:1])\n", REPEAT),
    ("the repeat drops its last file", "    cases = find_timed_cases(root)\n", "    cases = dict(list(find_timed_cases(root).items())[:-1])\n", REPEAT),
    ("the cases of a file ignore the modules beside it", "ids = timed_cases(source, siblings)", "ids = timed_cases(source)", SIBLING_CASE),
    ("a plain import of a module beside the file is not read", "        if isinstance(node, ast.Import):\n            wanted = [a.name for a in node.names]\n        elif isinstance(node, ast.ImportFrom)",
     "        if False:\n            wanted = []\n        elif isinstance(node, ast.ImportFrom)", SIBLING_CASE),
    ("a from-import of a module beside the file is not read", "elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:", "elif False:", SIBLING_CASE),
    ("the module that a module beside the file imports is not read", "                found += imported_siblings(text, folder, seen)\n", "", SIBLING_CASE),
    ("a module of another folder is read", 'path = folder / f"{name}.py"', 'path = folder / f"{name}.py" if (folder / f"{name}.py").is_file() else folder.parent.parent / "b" / "tests" / f"{name}.py"', SIBLING_CASE),
    ("a class of a module beside the file is a case of the file", "    for cls in tree.body:\n        if not isinstance(cls, ast.ClassDef)",
     "    for cls in (n for each in trees for n in each.body):\n        if not isinstance(cls, ast.ClassDef)", SIBLING_CASE),
    ("the modules beside a test file of any folder are read", 'if path.parent.name == "tests" else []', "if True else []", SIBLING_CASE),
    ("a clock of a module beside the file is not read", "        modules |= found_modules\n        names |= found_names\n", "        if each is tree:\n            modules |= found_modules\n            names |= found_names\n", SIBLING_CASE),
    ("the speed is not logged at the start", "    out(speeds[0])\n", "", SPEED),
    ("the speed at the start is not in the summary", "    text = summary_text(failures, rows, speeds=speeds)\n", "    text = summary_text(failures, rows)\n", SPEED),
    ("the speed is not logged after a failed pass", "                    out(speeds[-1])\n", "", SPEED),
    ("the speed is logged with no cap", "if speed is not None and checked < SPEED_CHECKS_AFTER_FAILURES:", "if speed is not None:", SPEED),
    ("a slow runner fails the job", "    return 1 if failures else 0\n", "    return 1 if failures or speeds[0].endswith(\"2.0 times a normal runner\") else 0\n", SPEED),
    ("the ratio is upside down", "{seconds / reference:.1f} times", "{reference / seconds:.1f} times", SPEED),
    ("the loop reads another clock", "    start = clock()\n", "    start = time.process_time()\n", SPEED),
    # #135: the rules of #114 that a row of CASE_FIXTURE needed and none had. Each is taken out alone.
    ("a starred target binds no name", "    if isinstance(target, ast.Starred):\n        return bound_names(target.value)\n",
     "    if False:\n        return bound_names(target.value)\n", CASE_LIST),
    ("an annotated assignment holds no event loop", "        elif isinstance(node, ast.AnnAssign) and node.value is not None:\n            targets, value = [node.target], node.value\n        else:\n            continue\n        if \"loop\"",
     "        else:\n            continue\n        if \"loop\"", CASE_LIST),
    ("an else block is not read for a clock kept under a name", '("body", "orelse", "finalbody")', '("body", "finalbody")', CASE_LIST),
    ("a finally block is not read for a clock kept under a name", '("body", "orelse", "finalbody")', '("body", "orelse")', CASE_LIST),
    ("an except handler is not read for a clock kept under a name", 'getattr(node, "handlers", []) + getattr(node, "cases", [])',
     'getattr(node, "cases", [])', CASE_LIST),
    ("a case of a match is not read for a clock kept under a name", 'getattr(node, "handlers", []) + getattr(node, "cases", [])',
     'getattr(node, "handlers", [])', CASE_LIST),
    ("a nested class holds no clock kept under a name", "        for holder in [each] + [n for n in ast.walk(each) if isinstance(n, ast.ClassDef)]:\n",
     "        for holder in [each] + [n for n in each.body if isinstance(n, ast.ClassDef)]:\n", CASE_LIST),
    ("an async method is not keyed under its class", "if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name in", "if isinstance(item, ast.FunctionDef) and item.name in", CASE_LIST),
    ("__aenter__ is no method that a with runs", '"__aenter__", ', "", CASE_LIST),
    ("__aexit__ is no method that a with runs", '"__aexit__")', ")", CASE_LIST),
    ("__exit__ is no method that a with runs", '"__exit__", ', "", CASE_LIST),
    ("an async with does not run the methods of its class", "elif isinstance(sub, (ast.With, ast.AsyncWith)):", "elif isinstance(sub, ast.With):", CASE_LIST),
    ("an async with makes no object", "elif isinstance(node, (ast.With, ast.AsyncWith)):", "elif isinstance(node, ast.With):", CASE_LIST),
    ("an async for takes no object", "(ast.For, ast.AsyncFor, ast.comprehension)", "(ast.For, ast.comprehension)", CASE_LIST),
    ("an __init__ that runs a child script is not keyed", " or runs_a_timed_child(item)):\n", "):\n", CASE_LIST),
    ("the body of a conditional is not read for an object", "        return holds_an_instance(value.body) or holds_an_instance(value.orelse)\n",
     "        return holds_an_instance(value.orelse)\n", CASE_LIST),
    ("the else of a conditional is not read for an object", "        return holds_an_instance(value.body) or holds_an_instance(value.orelse)\n",
     "        return holds_an_instance(value.body)\n", CASE_LIST),
    ("an object in a set is not read", "(ast.List, ast.Tuple, ast.Set)", "(ast.List, ast.Tuple)", CASE_LIST),
    ("an annotation with no value declares no object", "(names_a_class(node.annotation) or node.value is not None and holds_an_instance(node.value)):",
     "(node.value is not None and holds_an_instance(node.value)):", CASE_LIST),
    ("an annotated value that makes an object is not read", "(names_a_class(node.annotation) or node.value is not None and holds_an_instance(node.value)):",
     "(names_a_class(node.annotation)):", CASE_LIST),
    ("a file that cannot be imported passes the check", "    return 1 if failed else 0\n", "    return 0\n", IMPORTS),
    ("the check runs the main of the file", '"timed_import_check"', '"__main__"', IMPORTS),
    ("the check does not put the folder of the file on the path", "sys.path[0] = os.path.dirname(path)\n", "sys.path[0] = os.getcwd()\n", IMPORTS),
    ("the check names no file that failed", 'out(f"FAIL {rel} cannot be imported', 'out(f"FAIL file cannot be imported', IMPORTS),
    ("the check runs on another Python", '        out(f"imports error: {problem}")\n        return 1\n', '        out(f"imports error: {problem}")\n', IMPORTS),
    ("the repeat installs the file pinned on 3.10", 'REPEAT_REQUIREMENTS = "engines/langgraph/requirements.txt"',
     'REPEAT_REQUIREMENTS = "engines/langgraph/requirements-py310.txt"', INSTALL),
    ("the repeat installs a file that is not there", 'REPEAT_REQUIREMENTS = "engines/langgraph/requirements.txt"',
     'REPEAT_REQUIREMENTS = "engines/langgraph/requirements-none.txt"', INSTALL),
    ("the install runs pip for another Python", '[sys.executable, "-m", "pip", "install"', '["pip", "install"', INSTALL),
    ("the install drops the exit code of pip", ".returncode\n\n\ndef import_one", ".returncode * 0\n\n\ndef import_one", INSTALL),
    ("the event loops of a module beside the file are not read", "    loops = set().union(*(loop_names(each) for each in trees))\n", "    loops = loop_names(tree)\n", SIBLING_CASE),
]

# (name, the exact text to replace once, its replacement): the workflow with one edit, and workflow_problems must report a problem.
WORKFLOW_PLANTS = [
    ("the gate does not run after a failed repeat", "    if: always()\n    runs-on: ubuntu-24.04\n    timeout-minutes: 2\n", "    if: github.event_name == 'schedule'\n    runs-on: ubuntu-24.04\n    timeout-minutes: 2\n"),
    ("the gate reads a pull request", "    if: always()\n    runs-on: ubuntu-24.04\n    timeout-minutes: 2\n", "    if: always() && github.event.pull_request.draft == false\n    runs-on: ubuntu-24.04\n    timeout-minutes: 2\n"),
    ("the gate does not need the repeat", "    needs: repeat\n", ""),
    ("the gate runs nothing", 'run: python3 tools/timed_files.py gate "$RESULT"', 'run: echo "$RESULT"'),
    ("the gate reads no result", "RESULT: ${{ needs.repeat.result }}", "RESULT: success"),
    ("the repeat has a draft test", "  repeat:\n    runs-on: ubuntu-24.04\n    timeout-minutes: 15\n",
     "  repeat:\n    if: github.event.pull_request.draft == false\n    runs-on: ubuntu-24.04\n    timeout-minutes: 15\n"),
    ("the repeat has no timeout", "    timeout-minutes: 15\n", ""),
    ("the repeat runs another Python", 'python-version: "3.13"', 'python-version: "3.12"'),
    ("the repeat does not name its Python", 'EXPECTED_PYTHON: "3.13"', 'EXPECTED_PYTHON: "3.12"'),
    ("the repeat runs one pass", "run: python tools/timed_files.py run", "run: python tools/ci_select.py run"),
    ("a checkout keeps its credential", "        with:\n          persist-credentials: false\n      - env:\n          RESULT",
     "      - env:\n          RESULT"),
    ("a run line reads an expression", 'run: python tools/timed_files.py run', 'run: python tools/timed_files.py run ${{ github.ref }}'),
    ("a job is added", "  repeat-ok:\n", "  extra:\n    runs-on: ubuntu-24.04\n  repeat-ok:\n"),
    ("the trigger is pull_request_target", "  workflow_dispatch:\n", "  pull_request_target:\n"),
    ("a pull request trigger is added", "  workflow_dispatch:\n", "  workflow_dispatch:\n  pull_request:\n    types: [opened]\n"),
    ("a workflow_run trigger is added", "  workflow_dispatch:\n", "  workflow_dispatch:\n  workflow_run:\n    workflows: [ci]\n    types: [completed]\n"),
    ("a push trigger is added", "  workflow_dispatch:\n", "  workflow_dispatch:\n  push:\n"),
    ("the schedule is gone", '  schedule:\n    - cron: "30 6 * * *"\n', ""),
    ("the schedule is weekly", '"30 6 * * *"', '"30 6 * * 0"'),
    ("the manual run is gone", "  workflow_dispatch:\n", ""),
    ("the permissions can write", "\npermissions:\n  contents: read\n", "\npermissions:\n  contents: write\n"),
    ("the permissions have no block", "permissions:\n  contents: read\n\n", ""),
    ("a permission of write is added", "\npermissions:\n  contents: read\n", "\npermissions:\n  contents: read\n  pull-requests: write\n"),
    ("one job can write", "    timeout-minutes: 15\n    steps:\n", "    timeout-minutes: 15\n    permissions:\n      contents: write\n    steps:\n"),
    ("a manual run cancels the daily run", "github.run_id }}\n  cancel-in-progress: false", "github.run_id }}\n  cancel-in-progress: true"),
    ("the runs share a group", "group: ${{ github.workflow }}-${{ github.run_id }}", "group: ${{ github.workflow }}-${{ github.ref }}"),
    ("a checkout is a tag", "actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803 # v6.1.0\n        with:\n          persist-credentials: false\n      - uses: actions/setup-python",
     "actions/checkout@v6 # v6.1.0\n        with:\n          persist-credentials: false\n      - uses: actions/setup-python"),
    ("the repeat installs nothing", "      - run: python tools/timed_files.py install\n", ""),
    ("the setup is a tag", "actions/setup-python@ece7cb06caefa5fff74198d8649806c4678c61a1 # v6.3.0", "actions/setup-python@v6 # v6.3.0"),
    ("the setup is a short hash", "actions/setup-python@ece7cb06caefa5fff74198d8649806c4678c61a1", "actions/setup-python@ece7cb06caefa5fff74198d8649806c4678c61a"),
]


# (name, the exact text to replace once in timed-imports.yml, its replacement): imports_workflow_problems must report a problem.
IMPORTS_WORKFLOW_PLANTS = [
    ("the job does not install", "      - run: python tools/timed_files.py install\n", ""),
    ("the job does not import", "        run: python tools/timed_files.py imports", "        run: python tools/timed_files.py list"),
    ("the job imports before it installs", "      - run: python tools/timed_files.py install\n",
     "      - env:\n          EXPECTED_PYTHON: \"3.13\"\n        run: python tools/timed_files.py imports\n      - run: python tools/timed_files.py install\n"),
    ("the job runs another Python", 'python-version: "3.13"', 'python-version: "3.12"'),
    ("the job does not name its Python", 'EXPECTED_PYTHON: "3.13"', 'EXPECTED_PYTHON: "3.12"'),
    ("the job has no timeout", "    timeout-minutes: 5\n", ""),
    ("the trigger is pull_request_target", "  pull_request:\n", "  pull_request_target:\n"),
    ("a push trigger is added", "  pull_request:\n", "  push:\n  pull_request:\n"),
    ("the token can write", "permissions:\n  contents: read\n", "permissions:\n  contents: write\n"),
    ("a checkout keeps its credential", "        with:\n          persist-credentials: false\n", ""),
    ("an action is a tag", "actions/setup-python@ece7cb06caefa5fff74198d8649806c4678c61a1", "actions/setup-python@v6"),
    ("a run line reads an expression", "run: python tools/timed_files.py imports", "run: python tools/timed_files.py imports ${{ github.ref }}"),
]


class Cases(unittest.TestCase):
    def test_every_case_passes_on_the_unchanged_module(self):
        module = load(SOURCE.read_text(encoding="utf-8"))
        for case in CASES:
            with self.subTest(case.__name__):
                self.assertEqual(case(module), [], case.__name__)

    def test_every_plant_is_caught_by_its_case(self):
        source = SOURCE.read_text(encoding="utf-8")
        for name, old, new, case_name in PLANTS:
            with self.subTest(name):
                self.assertEqual(source.count(old), 1, f"plant {name!r}: the text to replace is not in the module exactly once")
                planted = load(source.replace(old, new))
                try:
                    found = CASES_BY_NAME[case_name](planted)
                except Exception as error:  # a plant that makes the case crash is caught too
                    found = [repr(error)]
                self.assertNotEqual(found, [], f"plant {name!r} passed {case_name}")

    def test_every_workflow_plant_is_caught(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        for name, old, new in WORKFLOW_PLANTS:
            with self.subTest(name):
                self.assertEqual(text.count(old), 1, f"plant {name!r}: the text to replace is not in the workflow exactly once")
                self.assertNotEqual(workflow_problems(text.replace(old, new)), [], f"plant {name!r} passed the workflow case")

    def test_every_imports_workflow_plant_is_caught(self):
        text = IMPORTS_WORKFLOW.read_text(encoding="utf-8")
        for name, old, new in IMPORTS_WORKFLOW_PLANTS:
            with self.subTest(name):
                self.assertEqual(text.count(old), 1, f"plant {name!r}: the text to replace is not in the workflow exactly once")
                self.assertNotEqual(imports_workflow_problems(text.replace(old, new)), [], f"plant {name!r} passed the workflow case")

    def test_the_module_and_its_cases_parse_as_python_3_10(self):
        ast.parse(SOURCE.read_text(encoding="utf-8"), feature_version=(3, 10))
        ast.parse(pathlib.Path(__file__).read_text(encoding="utf-8"), feature_version=(3, 10))


if __name__ == "__main__":
    unittest.main()
