"""Check staged changes, and any other files you name, for the names on your deny list.

usage: python tools/deny_check.py <deny list> [file ...]

Run it before every commit. Name your pull request body or commit message file too.
The deny list has one name per line. Blank lines and lines that start with # are skipped.
It can be UTF-8 or UTF-16, with Windows or Unix line endings, so a file that
PowerShell or Notepad saved works. A grep over a UTF-16 deny list prints nothing
(Git Bash's grep aborts on one), so a leak reads as clean. That is why this script exists.

The output names the place and the line number of each hit and the number of the
deny list entry, never the name itself, so the output is safe to paste.

Exit codes: 0 clean, 1 a name was found, 2 the deny list is missing, unreadable or empty.
"""
import subprocess
import sys


def read_text(path):
    raw = open(path, "rb").read()
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def load_names(path):
    names = []
    for line in read_text(path).splitlines():
        name = line.strip()
        if name and not name.startswith("#"):
            names.append(name.casefold())
    return names


def staged_lines():
    result = subprocess.run(
        ["git", "diff", "--cached", "--no-color", "--unified=0"],
        capture_output=True,
    )
    if result.returncode != 0:
        sys.stderr.write(result.stderr.decode("utf-8", errors="replace"))
        raise SystemExit(2)
    text = result.stdout.decode("utf-8", errors="replace")
    # Added lines and file paths can leak a name. Removed lines cannot.
    return [line for line in text.splitlines() if line.startswith(("+", "diff --git", "rename to", "copy to"))]


def scan(source, lines, names):
    hits = 0
    for number, line in enumerate(lines, start=1):
        folded = line.casefold()
        for entry, name in enumerate(names, start=1):
            if name in folded:
                print(f"{source}: line {number}: deny list entry {entry}")
                hits += 1
    return hits


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    try:
        names = load_names(argv[1])
    except OSError as error:
        print(f"Cannot read the deny list: {error.strerror}")
        return 2
    if not names:
        print("The deny list has no names, so this check would pass everything. Add your client's names.")
        return 2

    lines = staged_lines()
    if not lines and len(argv) == 2:
        print("Nothing is staged. Stage your changes, then run the check again.")
    hits = scan("staged changes", lines, names)
    for path in argv[2:]:
        hits += scan(path, read_text(path).splitlines(), names)

    if hits:
        print(f"{hits} hit(s). Remove those names before you commit.")
        return 1
    print(f"Clean: {len(names)} names checked.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
