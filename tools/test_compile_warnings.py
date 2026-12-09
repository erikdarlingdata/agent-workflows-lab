"""Compiles every tracked .py file with each warning made an error. Run: python tools/test_compile_warnings.py

An invalid escape in a plain string (a backslash before a letter or a backtick that Python does not know, as in "\\d" written
with one backslash) is a DeprecationWarning at compile time on Python 3.10 and 3.11 and a SyntaxWarning on 3.12 and later
(the language reference, "Unrecognized escape sequences"). The filter below turns either warning into an error, and compile()
raises it as a SyntaxError, so the case fails on every Python of the CI plan and not only on the first that warns by default.
Without it, a new invalid escape in any file of the tree is a warning in a CI log and the run stays green (#697). Two other
files already compile with this filter, claude_cli.py and mc_common.py (#645), and this one covers the rest.

The files come from `git ls-files`, so a new .py file is covered with no list to keep. git ls-files reads the index and
needs no history, so a shallow checkout lists every .py file a pull request adds. A run in a folder that is not a git work tree
fails the case: it never passes by finding no file.
"""
import pathlib
import subprocess
import sys
import unittest
import warnings

ROOT = pathlib.Path(__file__).resolve().parent.parent
THIS = "tools/test_compile_warnings.py"
ESCAPE_MESSAGE = "invalid escape sequence"


def tracked_python_sources(root=ROOT):
    """[(path from the root as a posix path, the bytes of the file)] for every tracked *.py file, in the order git lists them.
    Bytes, so that compile() reads any coding line of the file itself."""
    listed = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--", "*.py"], capture_output=True, check=True).stdout
    paths = [p.decode("utf-8") for p in listed.split(b"\0") if p]
    return [(path, (pathlib.Path(root) / path).read_bytes()) for path in paths]


def compile_problems(sources):
    """[(path, message)] for each file that does not compile with every warning an error, in the order of the files. The message
    is the exception type and its text, which names the line."""
    problems = []
    for path, source in sources:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            try:
                compile(source, path, "exec")
            except (SyntaxError, Warning) as error:
                problems.append((path, f"{type(error).__name__}: {error}"))
    return problems


# (name, the text added at the end of one tracked file, which file: the index in the list), the case caught by each plant is
# case_a_planted_invalid_escape_is_named_with_its_file. "\\d" in the first text is a backslash and a d in the added source.
PLANTS = [
    ("an invalid escape in a plain string of the first file", '\nPLANTED = "\\d"\n', 0),
    ("an invalid escape in a plain string of the last file", '\nPLANTED = "\\d"\n', -1),
    ("an invalid escape in a docstring of a file in the middle", '\n"""the \\`tick of #645"""\n', 40),
]


def with_plant(sources, text, index):
    """sources with text added at the end of the file at index, and the path of that file."""
    planted = list(sources)
    path, source = planted[index]
    planted[index] = (path, source + b"\n" + text.encode("utf-8"))
    return planted, path


def case_every_tracked_file_compiles_with_warnings_as_errors():
    sources = tracked_python_sources()
    problems = compile_problems(sources)
    assert problems == [], problems
    assert THIS in [path for path, _ in sources], "the list of tracked files does not hold this file: " + repr([p for p, _ in sources][:5])


def case_a_planted_invalid_escape_is_named_with_its_file(text, index):
    sources = tracked_python_sources()
    assert len(sources) > abs(index), f"fewer than {abs(index) + 1} tracked .py files: {len(sources)}"
    planted, path = with_plant(sources, text, index)
    problems = compile_problems(planted)
    assert [p for p, _ in problems] == [path], problems
    assert ESCAPE_MESSAGE in problems[0][1], problems
    assert problems[0][1].split(":", 1)[0] in ("SyntaxError", "SyntaxWarning", "DeprecationWarning"), problems


class CompileWarnings(unittest.TestCase):
    def test_every_tracked_file_compiles_with_warnings_as_errors(self):
        case_every_tracked_file_compiles_with_warnings_as_errors()

    def test_every_plant_is_caught_by_its_case(self):
        for name, text, index in PLANTS:
            with self.subTest(name):
                case_a_planted_invalid_escape_is_named_with_its_file(text, index)

    def test_a_file_that_does_not_compile_is_named_and_the_others_are_not(self):
        sources = [("a.py", b"x = 1\n"), ("b.py", b'x = "\\d"\n'), ("c.py", b"def f(:\n"), ("d.py", b"y = 2\n")]
        problems = compile_problems(sources)
        self.assertEqual([p for p, _ in problems], ["b.py", "c.py"])

    def test_the_file_parses_as_python_3_10(self):
        import ast
        ast.parse(pathlib.Path(__file__).read_text(encoding="utf-8"), feature_version=(3, 10))


if __name__ == "__main__":
    unittest.main()
