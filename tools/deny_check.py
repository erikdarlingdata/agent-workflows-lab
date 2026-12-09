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
    # UTF-16 with no BOM: text whose first hundred characters are all Latin-1 (ASCII included) has
    # a NUL in every second byte, which UTF-8 text never has. Text with a character above U+00FF
    # in its first hundred characters has no such NULs, so it is not read as UTF-16 unless it has a BOM.
    # The text side must hold no NUL (#27): a head that is all NUL, or mostly NUL, says nothing
    # about the encoding. Such a file goes to the fallback, which drops every NUL byte before it
    # decodes, so UTF-8 or UTF-16 text after a NUL run is found. A NUL is never a newline,
    # so the line numbers stay.
    head = raw[:200]
    head = head[: len(head) // 2 * 2]
    if head and all(head[0::2]) and not any(head[1::2]):
        return raw.decode("utf-16-le", errors="replace")
    if head and all(head[1::2]) and not any(head[0::2]):
        return raw.decode("utf-16-be", errors="replace")
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    raw = raw.replace(b"\0", b"")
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


def run_git(args, data=None):
    result = subprocess.run(["git", *args], input=data, capture_output=True)
    if result.returncode != 0:
        sys.stderr.write(result.stderr.decode("utf-8", errors="replace"))
        raise SystemExit(2)
    return result.stdout


def read_blobs(ids):
    """The content of each blob id, in order, from one git process."""
    if not ids:
        return []
    out = run_git(["cat-file", "--batch"], "".join(i + "\n" for i in ids).encode("ascii"))
    blobs = []
    pos = 0
    for blob_id in ids:
        end = out.index(b"\n", pos)
        header = out[pos:end].split()
        if len(header) != 3 or header[1] != b"blob":
            sys.stderr.write(f"git cat-file could not read the staged blob {blob_id}\n")
            raise SystemExit(2)
        start = end + 1
        blobs.append(out[start:start + int(header[2])])
        pos = start + int(header[2]) + 1
    return blobs


def staged_files():
    """Each staged path (deleted files skipped) with its staged content. With --no-renames a rename is a delete plus an add.

    The diff text is no use for this: git prints a UTF-16 or other binary file as one
    "Binary files differ" line, and it quotes a path that holds a non-ASCII character.
    The paths come NUL-separated (never quoted) and each blob is read as bytes.
    A submodule pointer has a path to check and no blob to read, so its text is empty (#27).
    """
    # --ignore-submodules=none: the pointer stays in the listing even when a config or .gitmodules
    # says to ignore submodules. --no-relative: with diff.relative set, a run from a subfolder
    # would list paths that git cannot find. --no-renames: a rename is a delete and an add, so
    # every entry has one path. --raw gives each entry's mode and blob id, so the blobs are read
    # by id in one git process and not by path, one process for each file.
    listing = run_git(["diff", "--cached", "--raw", "-z", "--no-abbrev", "--no-renames",
                       "--ignore-submodules=none", "--no-relative"])
    tokens = listing.split(b"\0")
    anything_staged = len(tokens) > 1
    paths = []
    blob_ids = []
    for meta, raw_path in zip(tokens[0::2], tokens[1::2]):
        # meta is ":<old mode> <new mode> <old id> <new id> <status>"
        _, mode, _, blob_id, status = meta.split()
        if status.startswith(b"D"):
            continue
        paths.append(raw_path.decode("utf-8", errors="replace"))
        blob_ids.append(None if mode == b"160000" else blob_id.decode("ascii"))
    blobs = iter(read_blobs([i for i in blob_ids if i]))
    files = [(path, decode_text(next(blobs)) if blob_id else "") for path, blob_id in zip(paths, blob_ids)]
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
