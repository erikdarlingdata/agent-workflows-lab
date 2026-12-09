"""Check staged changes, and any other files you name, for the names on your deny list.

usage: python tools/deny_check.py <deny list> [file ...]

Run it before every commit. Name your pull request body or commit message file too.
The deny list has one name per line. Blank lines and lines that start with # are skipped.
It can be UTF-8 or UTF-16, with Windows or Unix line endings, so a file that
PowerShell or Notepad saved works. A grep over a UTF-16 deny list prints nothing
(Git Bash's grep aborts on one), so a leak reads as clean. That is why this script exists.

The output names the place and the line number of each hit and the number of the
deny list entry, never the name itself, so the output is safe to paste.

Exit codes: 0 clean, 1 a name was found, 2 the deny list is missing, unreadable or empty,
or a git command failed.
"""
import subprocess
import sys


def decode_text(raw):
    # UTF-16 with no BOM: ASCII text has a NUL in every second byte, which UTF-8 text never has.
    head = raw[:200]
    head = head[: len(head) // 2 * 2]
    if head and all(b == 0 for b in head[1::2]):
        return raw.decode("utf-16-le", errors="replace")
    if head and all(b == 0 for b in head[0::2]):
        return raw.decode("utf-16-be", errors="replace")
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def read_text(path):
    return decode_text(open(path, "rb").read())


def load_names(path):
    names = []
    for line in read_text(path).splitlines():
        name = line.strip()
        if name and not name.startswith("#"):
            names.append(name.casefold())
    return names


def run_git(args):
    result = subprocess.run(["git", *args], capture_output=True)
    if result.returncode != 0:
        sys.stderr.write(result.stderr.decode("utf-8", errors="replace"))
        raise SystemExit(2)
    return result.stdout


def staged_files():
    """Each staged path (deleted files skipped, a rename or copy gives the new path) with its staged content.

    The diff text is no use for this: git prints a UTF-16 or other binary file as one
    "Binary files differ" line, and it quotes a path that holds a non-ASCII character.
    The paths come NUL-separated (never quoted) and each blob is read as bytes.
    """
    # --ignore-submodules=all: a submodule pointer has no blob to read. --no-relative: with
    # diff.relative set, a run from a subfolder would list paths that cat-file cannot find.
    base = ["diff", "--cached", "--name-only", "-z", "--ignore-submodules=all", "--no-relative"]
    anything_staged = bool(run_git(base).strip(b"\0"))
    listing = run_git(base + ["--diff-filter=d"])
    files = []
    for raw_path in listing.split(b"\0"):
        if not raw_path:
            continue
        path = raw_path.decode("utf-8", errors="replace")
        files.append((path, decode_text(run_git(["cat-file", "blob", ":" + path]))))
    return files, anything_staged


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

    files, anything_staged = staged_files()
    if not anything_staged and len(argv) == 2:
        print("Nothing is staged. Stage your changes, then run the check again.")
    hits = 0
    for number, (path, text) in enumerate(files, start=1):
        # A path that holds a name is never printed, so the output stays safe to paste.
        path_hits = 0
        for entry, name in enumerate(names, start=1):
            if name in path.casefold():
                print(f"staged file {number}: its path: deny list entry {entry}")
                path_hits += 1
        hits += path_hits
        label = f"staged file {number}" if path_hits else f"staged file {path}"
        # Split on \n only, so the line number is the one an editor and git show.
        hits += scan(label, text.split("\n"), names)
    for path in argv[2:]:
        hits += scan(path, read_text(path).splitlines(), names)

    if hits:
        print(f"{hits} hit(s). Remove those names before you commit.")
        return 1
    print(f"Clean: {len(names)} names checked.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
