"""The two requirements files pin the same LangGraph: `python engines/langgraph/tests/test_requirements.py`.

`requirements.txt` (Python 3.11 or later) and `requirements-py310.txt` (Python 3.10) are two pip freezes. The other
packages may differ between them, but `langgraph` and `langgraph-checkpoint-sqlite` may not: the 3.10 runs would test
another LangGraph. Standard library only, so it runs on Python 3.10 to 3.13 with nothing installed. A name is read as
pip reads it (letter case and runs of `-`, `_` and `.` do not count, and only ASCII letters and digits make a name), and
only a line `name==version` is a pin. pip joins a line that ends in a backslash with the next line before it drops
comments, so such a line fails, unless it is a comment line (pip's own test: only white space before the `#`), which
pip does not join.
- pins-same: no line that pip would join ends in a backslash, each of the two packages is named on exactly one line of
  each file, that line pins it with `==`, and the two files pin the same version.
- plants-caught: the same check on the two texts with each change of CONTROLS passes, and with each change of PLANTS
  fails, on the files and on the texts of each control. The first control moves both files to the same new versions,
  and the plants and controls use the versions 0.0.1 and 0.0.2, which no file pins; a plant or control that rewrites a
  pin finds its line by the name, as the check does. Empty PLANTS or CONTROLS fail.
It prints one FLAG line for each and exits 1 if one fails.
"""

import re
import sys
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent
FILES = ("requirements.txt", "requirements-py310.txt")
PACKAGES = ("langgraph", "langgraph-checkpoint-sqlite")

NAME = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)(.*)", re.ASCII)
PIN = re.compile(r"\s*==\s*([A-Za-z0-9][A-Za-z0-9.+!_-]*)\s*", re.ASCII)
COMMENT_LINE = re.compile(r"(^|\s+)#")  # pip's COMMENT_RE, used with match(): white space only before the `#`


def normal(name):
    return re.sub(r"[-_.]+", "-", name, flags=re.ASCII).lower()


def specs(text):
    """{normal name: [the rest of each line that names it]} of a requirements text, comments left out."""
    found = {}
    for line in text.splitlines():
        line = re.sub(r"(^|\s)#.*", "", line).strip()
        m = NAME.fullmatch(line)
        if m:
            found.setdefault(normal(m.group(1)), []).append(m.group(2))
    return found


def joined(text):
    """The numbers of the lines of a requirements text that end in a backslash and are not comment lines."""
    return [n for n, line in enumerate(text.splitlines(), 1) if line.endswith("\\") and not COMMENT_LINE.match(line)]


def check(texts):
    """(what is wrong with the pins of PACKAGES in texts, {package: version} when nothing is); texts is {file: text}."""
    out, same = [], {}
    for name, text in texts.items():
        for n in joined(text):
            out.append(f"{name} line {n} ends in a backslash, so pip joins it with the next line")
    for package in PACKAGES:
        versions = {}
        for name, text in texts.items():
            rest = specs(text).get(package, [])
            pin = PIN.fullmatch(rest[0]) if len(rest) == 1 else None
            if len(rest) != 1:
                out.append(f"{name} names {package} on {len(rest)} lines, not one")
            elif pin is None:
                out.append(f"{name} does not pin {package} with ==: {rest[0][:60]!r}")
            else:
                versions[name] = pin.group(1)
        if len(versions) == len(texts) and len(set(versions.values())) != 1:
            out.append(f"{package}: " + ", ".join(f"{n} pins {v}" for n, v in versions.items()))
        elif len(versions) == len(texts):
            same[package] = next(iter(versions.values()))
    return out, same


def moved(package, version):
    """A change of one text: the line that names package pins version."""
    def change(text):
        return "\n".join(f"{package}=={version}" if specs(line).get(package) else line for line in text.splitlines())
    return change


def rewritten(package, form):
    """A change of one text: the line that pins package is written form.format(its version)."""
    def change(text):
        lines = []
        for line in text.splitlines():
            rest = specs(line).get(package)
            pin = PIN.fullmatch(rest[0]) if rest else None
            lines.append(form.format(pin.group(1)) if pin else line)
        return "\n".join(lines)
    return change


def removed(package):
    """A change of one text: the line that names package is taken out."""
    def change(text):
        return "\n".join(line for line in text.splitlines() if not specs(line).get(package))
    return change


def added(line_text):
    """A change of one text: line_text is added at the end."""
    def change(text):
        return text + "\n" + line_text
    return change


def inserted(package, *new_lines):
    """A change of one text: new_lines go before the line that names package."""
    def change(text):
        lines = []
        for line in text.splitlines():
            lines.extend(new_lines if specs(line).get(package) else ())
            lines.append(line)
        return "\n".join(lines)
    return change


def ended(package, end):
    """A change of one text: end is added to the line before the line that names package."""
    def change(text):
        lines = text.splitlines()
        for i in range(1, len(lines)):
            if specs(lines[i]).get(package):
                lines[i - 1] += end
        return "\n".join(lines)
    return change


def both(*changes):
    def change(text):
        for c in changes:
            text = c(text)
        return text
    return change


SAVER = "langgraph-checkpoint-sqlite"

# Each plant: (what it changes, {file: change}). Each must fail the check, on the files and on each control's texts.
PLANTS = [
    ("the langgraph pin of requirements-py310.txt moved", {"requirements-py310.txt": moved("langgraph", "0.0.1")}),
    ("the langgraph-checkpoint-sqlite pin of requirements.txt moved", {"requirements.txt": moved(SAVER, "0.0.1")}),
    ("the langgraph line of requirements.txt removed", {"requirements.txt": removed("langgraph")}),
    ("the langgraph-checkpoint-sqlite line of requirements-py310.txt removed",
     {"requirements-py310.txt": removed(SAVER)}),
    ("a second langgraph line, in other letter case, in requirements-py310.txt",
     {"requirements-py310.txt": added("LangGraph==0.0.1")}),
    ("the langgraph pin of requirements.txt made a range",
     {"requirements.txt": rewritten("langgraph", "langgraph>={}")}),
    ("the line before the langgraph line of requirements-py310.txt ends in a comment that ends in a backslash",
     {"requirements-py310.txt": ended("langgraph", "  # note \\")}),
    ("a line that ends in a backslash, with another langgraph, before the langgraph line of requirements-py310.txt",
     {"requirements-py310.txt": inserted("langgraph", "\\langgraph==0.0.1 # \\")}),
    ("another langgraph split over two lines by backslashes before the langgraph line of requirements.txt",
     {"requirements.txt": inserted("langgraph", "lang\\", "graph==0.0.1 # \\")}),
]

# Each control: (what it changes, {file: change}). Each must pass the check.
CONTROLS = [
    ("both files moved to the same new langgraph and saver",
     {f: both(moved("langgraph", "0.0.2"), moved(SAVER, "0.0.2")) for f in FILES}),
    ("the saver written with underscores in requirements.txt",
     {"requirements.txt": rewritten(SAVER, "langgraph_checkpoint_sqlite=={}")}),
    ("a line whose name starts with a full-width l added to requirements-py310.txt (not a name to pip)",
     {"requirements-py310.txt": added(chr(0xFF4C) + "anggraph==0.0.1")}),
    ("both pins of requirements.txt in other letter case, with spaces and with a run of separators",
     {"requirements.txt": both(rewritten("langgraph", "LangGraph == {}"),
                               rewritten(SAVER, "Langgraph_Checkpoint__sqlite=={}"))}),
    ("the saver written with runs of two separators in requirements-py310.txt",
     {"requirements-py310.txt": rewritten(SAVER, "langgraph__checkpoint--sqlite=={}")}),
    ("comment lines that end in a backslash (one indented, one after a no-break space) before the saver of "
     "requirements.txt", {"requirements.txt": inserted(SAVER, "# .venv\\Scripts\\", "   # note \\",
                                                       chr(0xA0) + "# note \\")}),
]


def changed(changes, texts):
    return {n: changes[n](t) if n in changes else t for n, t in texts.items()}


def main():
    results = {}

    def flag(name, ok, detail):
        results[name] = ok
        print(f"FLAG {name} {'PASS' if ok else 'FAIL'}: {detail}")

    texts = {}
    for name in FILES:
        try:
            texts[name] = (ENGINE / name).read_text(encoding="utf-8-sig")
        except (OSError, ValueError) as e:
            texts[name] = ""
            flag(f"read {name}", False, f"could not be read as UTF-8 ({type(e).__name__})")
    found, same = check(texts)
    flag("pins-same", not found and all(texts.values()),
         "; ".join(found) if found else ", ".join(f"{p}=={v}" for p, v in same.items()) + " in both files")

    bases, wrong = [("the files", texts)], []
    for description, changes in CONTROLS:
        text = changed(changes, texts)
        if text == texts or check(text)[0]:
            wrong.append(description)
        else:
            bases.append((description, text))
    missed = []
    for description, changes in PLANTS:
        for base, text in bases:
            planted = changed(changes, text)
            if planted == text or not check(planted)[0]:
                missed.append(f"{description}, on {base}")
    runs = len(PLANTS) * len(bases)
    flag("plants-caught", bool(PLANTS) and bool(CONTROLS) and not missed and not wrong,
         f"{runs - len(missed)} of {runs} plant runs fail the check ({len(PLANTS)} plants on the files and on "
         f"{len(bases) - 1} controls), {len(CONTROLS) - len(wrong)} of {len(CONTROLS)} controls pass"
         + ("; PLANTS is empty" if not PLANTS else "") + ("; CONTROLS is empty" if not CONTROLS else "")
         + (f"; missed: {missed}" if missed else "") + (f"; controls that failed: {wrong}" if wrong else ""))

    failed = [k for k, v in results.items() if not v]
    print(f"FLAG requirements PASS {len(results) - len(failed)}, FAIL {len(failed)}")
    return 1 if failed or not results else 0


if __name__ == "__main__":
    sys.exit(main())
