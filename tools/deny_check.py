"""Check staged changes, and any other files you name, for the names on your deny list.

usage: python tools/deny_check.py <deny list> [file ...]

Run it before every commit. Name your pull request body or commit message file too.
The deny list has one name per line. Blank lines and lines that start with # are skipped.
It can be UTF-8 or UTF-16, with Windows or Unix line endings, so a file that
PowerShell or Notepad saved works. A grep over a UTF-16 deny list prints nothing
(Git Bash's grep aborts on one), so a leak reads as clean. That is why this script exists.
Save a UTF-16 deny list with a BOM (Notepad and PowerShell do). A UTF-16 list with no BOM is read right
only when most of its NUL bytes sit in one byte position, which a list of names with no Latin-1 character
and no line break does not have, and then its names may not be found.

A file to check is read under every plausible encoding, and a name found in any of them is a hit.

The output names the place and the line number of each hit and the number of the
deny list entry, never the name itself, so the output is safe to paste.

Exit codes: 0 clean, 1 a name was found, 2 the deny list is missing, unreadable or empty,
a git command failed, or nothing was checked (nothing staged and no file named).
"""
import re
import subprocess
import sys

# A named file splits on CRLF, CR or LF and nothing else. str.splitlines also splits on U+0085, U+2028
# and the control characters 0x0B, 0x0C and 0x1C to 0x1E. A decoding that reads those bytes as such a
# character counts one more line than another that does not, so the same line got two numbers (#112).
LINE_BREAK = re.compile(r"\r\n|\r|\n")


def decode_text(raw):
    # UTF-16 with no BOM: text whose first hundred characters are all Latin-1 (ASCII included) has
    # a NUL in every second byte, which UTF-8 text never has. Text with a character above U+00FF
    # in its first hundred characters has no such NULs, so it is not read as UTF-16 unless it has a BOM.
    # The text side must hold no NUL (#27): a head that is all NUL, or mostly NUL, says nothing
    # about the encoding. Such a file goes to the fallback, which drops every NUL byte before it
    # decodes, so UTF-8 text, and UTF-16 text that is Latin-1 (every high byte NUL), after a NUL run is found.
    # A NUL is never a newline, so the line numbers stay. This is one reading of the bytes: a file
    # is scanned under every plausible reading, which is decodings() (#112).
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


def decodings(raw):
    """Every plausible text of a file's bytes, each one a different reading of the same bytes (#112).

    decode_text picks one decoding for the whole file from its head. A file that changes encoding
    after the head, or whose text the chosen decoding garbles, reads as Clean under that one pick.
    So a file is scanned under all of these, and a name found in any of them is a hit:
      - the head's pick (decode_text);
      - UTF-8, with a bad byte replaced and not turned into a cp1252 reading of the whole file,
        and cp1252, each with the NUL bytes dropped, so Latin-1 text in UTF-16 or after a NUL run reads as text;
      - UTF-16 little-endian and big-endian, each from byte 0 and from byte 1, because an odd
        run of bytes before UTF-16 text (a NUL run, one stray byte) moves the pairs by one.
    A decoding that gives the same text as an earlier one is dropped. Dropping a NUL or replacing a
    bad byte never adds or removes a newline, and each hit is numbered in the decoding that found it.
    The UTF-8 and cp1252 readings of UTF-16 text take it one byte at a time, so a code unit that holds
    a 0x0A byte in either half (U+0A00 to U+0AFF, or U+xx0A) counts as an extra line, and a 0x0D byte
    does too in a named file. One name can then print at two line numbers, and the right one is always among them.
    """
    stripped = raw.replace(b"\0", b"")
    texts = [
        decode_text(raw),
        stripped.decode("utf-8-sig", errors="replace"),
        stripped.decode("cp1252", errors="replace"),
    ]
    for start in (0, 1):
        texts.append(raw[start:].decode("utf-16-le", errors="replace"))
        texts.append(raw[start:].decode("utf-16-be", errors="replace"))
    return list(dict.fromkeys(texts))


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def read_text(path):
    return decode_text(read_bytes(path))


def deny_list_readings(raw):
    """The texts a deny list can be read as, the UTF-16 one first when there are two, and the one decode_text gives last. decode_text reads UTF-16 with no BOM only when the first hundred characters are all Latin-1, so a
    list with a Cyrillic, Greek or CJK name read as garbage: the NULs were dropped, the rest was read as cp1252, no name matched
    anything, and every file passed. A list is short and is read whole, so a list with no BOM is read as UTF-16 when its NULs sit
    mostly in one byte position of each pair (the high byte of the Latin-1 characters and of each line break).

    That test also fires for a UTF-8 or cp1252 list that holds a single NUL byte, and the UTF-16 reading of such a list is garbage
    that holds no name of the list. So when the test picks UTF-16 the list has both readings, the UTF-16 one and the one decode_text gives
    (the reading before this test existed). For a list with stray NULs the wrong reading adds garbage names that match nothing
    and never takes a right one away. That does not hold the other way: for a UTF-16 list with no BOM the main reading can cut a
    name in two (at a character whose low byte is a line end), and the fragments are names of it. A fragment can hit a tracked file,
    which is loud, the same as on main before the UTF-16 reading existed. The UTF-16 reading takes an even number of bytes: an odd last byte would read as U+FFFD, a name on its own line.
    A list needs a BOM to be read as UTF-16 in every case: with no BOM it is read right only when its NULs sit mostly in one byte
    position, which a list with no Latin-1 character and no line break does not have (#362).
    The readings are kept apart, and not joined into one text, so each name is numbered in its own reading (see load_names)."""
    main_reading = decode_text(raw)
    if not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        low_nuls = raw[0::2].count(0)
        high_nuls = raw[1::2].count(0)
        even = raw[: len(raw) // 2 * 2]
        if high_nuls > 2 * low_nuls:
            return [even.decode("utf-16-le", errors="replace"), main_reading]
        if low_nuls > 2 * high_nuls:
            return [even.decode("utf-16-be", errors="replace"), main_reading]
    return [main_reading]


def names_of(text):
    """The names of one reading of a deny list, casefolded, each with its entry number: its place among the names of that reading."""
    names = []
    for line in text.splitlines():
        name = line.strip()
        # A name that is only U+FFFD (a byte that did not decode) is in every file that has a bad byte, so it is no name.
        if name.strip("\ufffd").strip() and not name.startswith("#"):
            names.append(name.casefold())
    return list(enumerate(names, start=1))


def load_names(path):
    """A list of (entry number, name). An entry number is the name's place in its own reading. When there are two readings the
    UTF-16 one is first, and it is the one that counts the names as the file has them, so its numbers match the file (the main
    reading can cut a name in two at a UTF-16 low byte that is a line end). A name that another reading has too is kept once,
    under the number of the first reading that has it. A name repeated inside one reading keeps each of its entries."""
    entries = []
    seen = set()
    # The UTF-16 reading goes first, as deny_list_readings lists it. The main reading cuts a name in two at a character whose
    # low byte is a line-end byte (U+040A), and every later name then has a number one too high in it. When the UTF-16 reading is the
    # file, it is the right one to number from. When it is garbage (a stray NUL in a UTF-8 list) it holds no name of the main
    # reading, so it takes no number from one.
    for text in deny_list_readings(read_bytes(path)):
        found = names_of(text)
        entries.extend((entry, name) for entry, name in found if name not in seen)
        seen.update(name for _, name in found)
    return entries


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
    A submodule pointer has a path to check and no blob to read, so its content is empty (#27).
    The content stays bytes here, because the scan reads it under every decoding (#112).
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
    files = [(path, next(blobs) if blob_id else b"") for path, blob_id in zip(paths, blob_ids)]
    return files, anything_staged


def scan(source, raw, names, split):
    """Print each place a name is found in raw, under any decoding of it, and return the number of places.

    split cuts a text into lines. A place is a line number and a deny list entry, so two decodings
    that find the same name on the same line count once.
    """
    found = set()
    for text in decodings(raw):
        # One casefold and one search per name for the whole text, then the lines only for a name that is in it.
        whole = text.casefold()
        present = [(entry, name) for entry, name in names if name in whole]
        if not present:
            continue
        for number, line in enumerate(split(text), start=1):
            folded = line.casefold()
            for entry, name in present:
                if name in folded:
                    found.add((number, entry))
    for number, entry in sorted(found):
        print(f"{source}: line {number}: deny list entry {entry}")
    return len(found)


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
        # Nothing was read, so a clean answer would say a check happened that did not.
        print("Nothing is staged and no file is named, so nothing was checked. Stage your changes, then run the check again.")
        return 2
    hits = 0
    for number, (path, raw) in enumerate(files, start=1):
        # A path that holds a name is never printed, so the output stays safe to paste.
        path_hits = 0
        for entry, name in names:
            if name in path.casefold():
                print(f"staged file {number}: its path: deny list entry {entry}")
                path_hits += 1
        hits += path_hits
        label = f"staged file {number}" if path_hits else f"staged file {path}"
        # Split on \n only, so the line number is the one an editor and git show.
        hits += scan(label, raw, names, lambda text: text.split("\n"))
    for path in argv[2:]:
        hits += scan(path, read_bytes(path), names, LINE_BREAK.split)

    if hits:
        print(f"{hits} hit(s). Remove those names before you commit.")
        return 1
    print(f"Clean: {len(names)} names checked.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
