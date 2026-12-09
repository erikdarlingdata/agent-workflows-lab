"""What the steps of the morning check share: reading Lite's answers, times, the config and the command line.

Python 3.10 or later, standard library only. This file names no workflow engine. The folder is under engines/, so
a step may name the engine that calls it in its own text.
"""
import bisect
import builtins
import functools
import json
import os
import re
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent

# The status words of Lite's envelopes. `invalid` and `refused` are Lite's words for a request it turned down.
NON_DATA = ("empty", "unavailable", "not_collected", "precondition", "error", "invalid", "refused")
# Worst first, as the gate orders its own words.
WORST_FIRST = ("precondition", "error", "unavailable", "not_collected")
# The Unicode categories that shown() writes as escapes, the set of Windmill's lite_call.py (#378): controls (Cc), format
# characters such as U+202E, which turns the text after it around (Cf), surrogates (Cs), private use (Co), unassigned (Cn),
# and the line and paragraph separators (Zl, Zp).
HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})
# An escape as shown() writes it, which cut_whole_escapes() never splits.
ESCAPE = re.compile(r"\\u[0-9a-f]{4}|\\U[0-9a-f]{8}")
# The most characters of a server name in a text for a reader, a message or a line of the report, counted after the
# escapes of shown(). The JSON keeps the name exact, because it is data (#378).
NAME_LIMIT = 128


def load_config(path=None):
    path = Path(path) if path else HERE / "config.json"
    return json.loads(path.read_text(encoding="utf-8"))


# The runner puts the path of the config file it was started with in this variable (the name is the one in step_runner.py),
# so that a step reads the same settings as the runner, including a local file outside the repository.
RUNNER_CONFIG_ENV = "STEP_RUNNER_CONFIG"


def load_runner_config(path=None):
    """The settings of the step runner (engines/step-runner/config.json). A step that needs a host, a login or another
    local setting reads it here. `path` wins, then the file the runner was started with, then the config.json of the
    repository, which holds placeholders only."""
    path = path or os.environ.get(RUNNER_CONFIG_ENV) or HERE.parent / "step-runner" / "config.json"
    return json.loads(Path(path).read_text(encoding="utf-8"))


# The most seconds that lite_to_gate and build_findings wait for the token command of the runner (#457). Their timeout in
# steps.json is 30 seconds, and the runner's token reader waits 60 by default, so a token command that hangs would stop them.
TOKEN_SECONDS = 10

# What a step writes in place of Lite's free text when Lite's token could not be read. The step cannot hide a token that
# it does not know, so it fails closed and shows none of that text (the ruling on PR 553). It is 40 characters long, so
# the cut of a status word at 40 keeps it whole.
NOT_SHOWN = "[not shown: the token could not be read]"
# What status_text writes for a status that is not text, in place of its repr (#425). It reads as what Lite answered:
# "<tool> answered a status that is not text".
STATUS_NOT_TEXT = "a status that is not text"


def lite_token(read):
    """Lite's token and a list of messages, for a step that hides the token in Lite's text and does not call Lite (#457).
    `read` takes no argument and gives the token of the runner's token command, as read_collection_log reads it. None reads
    no token and gives the empty token, which hides nothing. A read that fails gives the token None and one message that
    says so. With the token None, hidden_token gives NOT_SHOWN for Lite's text, so the step goes on, keeps its status
    words and shows none of Lite's free text. The message holds the text of a RuntimeError, which the runner's token reader
    writes with no token, and only the class of any other error."""
    if read is None:
        return "", []
    try:
        return read(), []
    except Exception as e:
        reason = str(e) if type(e) is RuntimeError else error_kind(e)
        return None, [f"Lite's token could not be read, so Lite's text is not shown: {reason}"]


def unwrap(value):
    """Lite's answer as a dict. It can arrive as the JSON object, as a string that holds the JSON, or as the content
    blocks that an MCP client step hands over ([{"type": "text", "text": "..."}], or {"content": [...]}). Raises
    ValueError when there is no JSON object in it, and RecursionError for JSON nested too deep for json.loads (#412)."""
    if isinstance(value, dict) and isinstance(value.get("content"), list) and "status" not in value:
        value = value["content"]
    if isinstance(value, list):
        texts = [b.get("text") for b in value if isinstance(b, dict) and b.get("type") == "text"]
        if len(texts) != 1:
            raise ValueError("expected one text block")
        value = texts[0]
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, dict):
        raise ValueError("not a JSON object")
    return value


# What a token's white space and hidden characters look like in a text that quoted or wrapped it: an escape of Python's
# repr or of shown() (\n, \x1b, \u000a). Mirrors TOKEN_ESCAPES of engines/step-runner/agents/claude_cli.py (#474).
TOKEN_ESCAPES = r"\\[nrt]|\\x[0-9a-f]{2}|\\u[0-9a-f]{4}|\\U[0-9a-f]{8}"


def has_hidden_characters(token):
    """True when the token holds white space or a character that shown() writes as an escape."""
    return any(c.isspace() or unicodedata.category(c) in HIDDEN_CATEGORIES for c in token)


def without_leading_run(token):
    """The token with its leading white space and hidden characters taken off. A token that is only such characters is
    kept whole, because nothing would be left to search for."""
    start = 0
    while start < len(token) and (token[start].isspace() or unicodedata.category(token[start]) in HIDDEN_CATEGORIES):
        start += 1
    return token[start:] or token


# The text after the backslash of each escape of TOKEN_ESCAPES that dominated_starts looks for, one pattern per character.
# Mirrors TOKEN_ESCAPE_TAILS of engines/step-runner/agents/claude_cli.py.
# TOKEN_ESCAPES in any letter case reads the first 6 characters of a \U escape of 10 as an escape too, so a chain can
# end inside it. The escape of 10 comes last, for dominated_starts to use it only when the text after the token cannot
# start inside the escape (#552).
TOKEN_ESCAPE_TAILS = (("[nrt]",), ("x",) + ("[0-9a-f]",) * 2, ("u",) + ("[0-9a-f]",) * 4, ("u",) + ("[0-9a-f]",) * 8)


def fits_end(tail, piece):
    """True when the plain characters `piece` can be the last characters of an escape whose text after the backslash is
    `tail` (one pattern per character)."""
    n, m = len(tail), len(piece)
    return m <= n and all(re.fullmatch(tail[n - m + k], c, re.IGNORECASE) for k, c in enumerate(piece))


def dominated_starts(lead, last):
    r"""A pattern (negative look-behinds, no characters) that fails at a place where a match of the token would start with
    its plain part `lead` taken from the end of an escape, right after the same plain part and that one escape: the n of
    \n in n\n, the 1 of \x01 in 1\x01. The match that starts one escape earlier reads the same run to the same end
    and has the same next character, so when this one fails that one failed already, and when that one succeeded the
    search is past this place. Without it a text of \n or \x01 repeated, with no match, starts a match at every escape
    and each reads to the end of the text, so the search takes the square of its length (#552).

    That holds only when the search tried the earlier start. It did not when a match before it ended after that start and
    up to this place, so that the earlier start is inside the match before it, and then this start must stay (field-1's
    review of PR 578). The look-behind spans the earlier start, the escape and the characters of the escape before this
    start (the `window`), so a match before it can end inside the window only in these ways, and a look-behind that
    one of them can reach is left out, which makes the search for that token the one it was before #552:
    - `last` is the plain part at the end of the token and is not empty. The match ends with it, so its final character
      stands inside the window. Left out when that character can be any character of the window, as the plain part `n\`
      ends in the backslash of `n\` and the `1` of `01<LF>1` is the second character of `01`.
    - `last` is empty, so the match ends with a run, which stops at the first character that no escape or white space
      starts. A run that ends after the first j characters of `lead` (j from 1 up to one less than the length of `lead`)
      stands inside the window, when some escape can end with those characters (the 0 of \x10 in `01<LF>`). Left out then.
    - The escape of 10 is read as one of 6 as well, so a run can end inside it: see the rule below."""
    guards = []
    for tail in TOKEN_ESCAPE_TAILS:
        n, m = len(tail), len(lead)
        # The escape of 10 has a chain end inside it, after its first 6 characters, where the plain part that ends the
        # token can start only when its first character is a hex digit. An empty one ends the match there as well.
        if tail is TOKEN_ESCAPE_TAILS[-1] and (not last or re.fullmatch("[0-9a-f]", last[0], re.IGNORECASE)):
            continue
        if not fits_end(tail, lead):
            continue
        window = [re.escape(c) for c in lead] + ["\\\\"] + list(tail[:n - m])
        if last:
            if any(re.fullmatch(w, last[-1], re.IGNORECASE) for w in window):
                continue
        elif any(fits_end(t, lead[:j]) for t in TOKEN_ESCAPE_TAILS for j in range(1, m)):
            continue
        guards.append("(?<!" + "".join(window) + ")")
    return "".join(guards)


@functools.lru_cache(maxsize=None)
def format_characters():
    """The code points of Unicode category Cf in the Unicode data of this Python, as a tuple. Only the planes that hold any
    (0, 1 and 14) are read, the first time it is asked, so a process that hides no token never reads them (#620)."""
    return tuple(cp for plane in (0, 1, 14) for cp in range(plane << 16, (plane + 1) << 16)
                 if unicodedata.category(chr(cp)) == "Cf")


def hex_alternatives(codes):
    """A pattern for exactly these strings of lower case hex digits, all of one length: strings that start alike share
    their start, so at most one branch fits at each digit. The search runs with re.IGNORECASE, so it reads upper case too."""
    if len(codes[0]) == 1:
        return codes[0] if len(codes) == 1 else "[" + "".join(codes) + "]"
    groups = {}
    for code in codes:
        groups.setdefault(code[0], []).append(code[1:])
    parts = [digit + hex_alternatives(rest) for digit, rest in sorted(groups.items())]
    return parts[0] if len(parts) == 1 else "(?:" + "|".join(parts) + ")"


@functools.lru_cache(maxsize=None)
def format_run_units():
    """The patterns of one format character (Unicode category Cf) of a text, in the ways that a text can hold it, as a dict
    from the number of characters of a way to its patterns: as itself (1), as shown() writes it (\\u200b, 6, and \\U000e0001,
    10) and as JSON writes it (\\u200b, and a pair of surrogates above U+FFFF, \\udb40\\udc01, 12), the hex digits in either
    letter case, and as %XX of each byte of its UTF-8 (6, 9 and 12 characters). No way is the start of another, so at most
    one way fits at each place (#620)."""
    chars = format_characters()
    astral = [c for c in chars if c > 0xFFFF]
    units = {1: ["[" + "".join(re.escape(chr(c)) for c in chars) + "]"],
             6: [ESCAPE_U + hex_alternatives([f"{c:04x}" for c in chars if c <= 0xFFFF])],
             10: [ESCAPE_BIG_U + hex_alternatives([f"{c:08x}" for c in chars])]}
    if astral:
        pairs = {}
        for c in astral:
            pairs.setdefault(0xD800 + ((c - 0x10000) >> 10), []).append(f"{0xDC00 + ((c - 0x10000) & 0x3FF):04x}")
        units[12] = [ESCAPE_U + f"{high:04x}" + ESCAPE_U + hex_alternatives(lows) for high, lows in sorted(pairs.items())]
    by_length = {}
    for c in chars:
        by_length.setdefault(len(chr(c).encode("utf-8")), []).append("".join(f"%{b:02x}" for b in chr(c).encode("utf-8")))
    for size, codes in sorted(by_length.items()):
        units.setdefault(3 * size, []).append(hex_alternatives(codes))
    return units


@functools.lru_cache(maxsize=None)
def format_run_unit():
    """The pattern of one format character of a text, in every way of format_run_units (#620)."""
    units = format_run_units()
    return "|".join(way for size in sorted(units) for way in units[size])


@functools.lru_cache(maxsize=None)
def inside_a_unit():
    """A pattern with no characters (look-behinds and look-aheads) that fails at a place where a split match must not
    start: the first character of the written form of a format character of 2 or more characters (\\u200b, \\U000e0001,
    \\udb40\\udc01, %E2%80%8B), or any place after some of its characters and before its end. The look-behind of each
    distance back, from 1 to one less than the longest form, holds a look-ahead that reads a whole form from there, so the
    place after \\u20 stands guarded only when the next characters complete the form of a format character (\\u200b), and
    not for \\u20 and 1.

    Without it a run of escapes (\\u200b repeated) starts a match at each hex digit of each escape that the first characters
    of the token end (the 0b of \\u200b), and each match reads the rest of the run and gives it back, so the search takes
    the square of the length of the run (#620). With it a match starts at the first character of a form only when the token
    starts with a backslash or a percent sign, and the look-ahead of distance 0 stops those too (#620)."""
    units = format_run_units()

    def longer_than(n):
        return "|".join(way for size in sorted(units) if size > n for way in units[size])

    return "(?!" + longer_than(1) + ")" + "".join(f"(?<!(?={longer_than(k)})[\\s\\S]{{{k}}})" for k in range(1, max(units)))


# The u of an escape is read in this letter case only: \u has 4 hex digits and \U has 8, and the search runs with
# re.IGNORECASE, which would read each as the other (#620).
ESCAPE_U = r"(?-i:\\u)"
ESCAPE_BIG_U = r"(?-i:\\U)"
# The characters that the written form of a format character holds other than its first: a hex digit, the u of \u and \U, the
# percent sign of a %XX in the middle of a form and the backslash of the second half of a pair. A token that starts with any
# other character cannot start inside such a form, so its split match is not guarded (#620).
INSIDE_A_UNIT = frozenset("0123456789abcdefABCDEFuU%\\")
# A JSON encoder that escapes the slash (PHP's json_encode does by default) writes it as a backslash and a slash (#698). It is a
# way of the slash in both families. It starts like the escapes of Unicode, but its second character is a slash, so it never fits
# where one of them fits, and a run of format characters never holds it, so no match starts inside it that a run could feed.
JSON_SLASH = r"\\/"


def plain_way(c, first):
    """The pattern of the character c of the token written as itself. The first character of the token, `first`, when it
    is a character that a form of a format character holds (INSIDE_A_UNIT), gets inside_a_unit(), so that no split match
    starts inside a form. The look-ahead for c stands in front of it, so that only a place that holds c pays for the
    look-behinds (#620)."""
    way = re.escape(c)
    return ("(?=" + way + ")" + inside_a_unit() + way) if first and c in INSIDE_A_UNIT else way


def case_forms(c):
    """The characters that the search reads as c in an escape: c, and c in lower and in upper case when each is one character
    (the plain character is read in either case by re.IGNORECASE, but \\u0054 and \\u0074 are different text)."""
    return [x for x in dict.fromkeys((c, c.lower(), c.upper())) if len(x) == 1]


def unicode_ways(c, first=False):
    """The ways that a text can write the character c of the token in the family of escapes of Unicode: as itself, as
    \\uXXXX, as \\UXXXXXXXX (8 digits, also below U+10000) and as a pair of surrogates, each in the letter cases of c. A
    backslash has no escape, because it is the start of the others. For the first character of the token, `first`, the
    plain way is the one that plain_way guards."""
    ways = [plain_way(c, first)] + ([JSON_SLASH] if c == "/" else [])
    if c != "\\":
        for x in case_forms(c):
            if ord(x) <= 0xFFFF:
                ways += [rf"{ESCAPE_U}{ord(x):04x}", rf"{ESCAPE_BIG_U}{ord(x):08x}"]
            else:
                high, low = 0xD800 + ((ord(x) - 0x10000) >> 10), 0xDC00 + ((ord(x) - 0x10000) & 0x3FF)
                ways += [rf"{ESCAPE_BIG_U}{ord(x):08x}", rf"{ESCAPE_U}{high:04x}{ESCAPE_U}{low:04x}"]
    return ways


def percent_ways(c, first=False):
    """The ways that a text can write the character c of the token in the family of %-encoding: as %XX of each byte of its
    UTF-8, in the letter cases of c, and as itself, except a percent sign, because %25, its own way, starts with it. `first`
    is as for unicode_ways."""
    ways = ["".join(f"%{b:02x}" for b in x.encode("utf-8")) for x in case_forms(c)]
    return ways if c == "%" else [plain_way(c, first)] + ([JSON_SLASH] if c == "/" else []) + ways


@functools.lru_cache(maxsize=None)  # #705: write_report hides one token in each string of a wide value, so the pattern is built once
def split_token_regex(token):
    """The regular expression that finds a token with no white space or hidden character when a run of format characters
    (Unicode category Cf) stands between any two of its characters, and each character is written as itself, as an escape
    of Unicode (\\u0074, \\U00000074) or as %XX (#620). The plain token is the first alternative, with no guard, so a token
    inside a raw escape (the hex digits 1c of \\u0b1c) is found as before. The others are one pattern for each family of
    ways, so that at most one way fits at each place, and the search takes time in step with the text for every text: the run
    is a repeat of one alternative that no other alternative of the run starts like, no way to write a character starts like
    another way of the same character, and no split match starts inside the written form of a format character
    (inside_a_unit), where a run of escapes would start one match at each of its escapes. A split token whose first characters
    stand inside such a form (\\u20, then 0b3 and a raw zero width space, then f9a2c7d, which reads as \\u200b, 3 and the space)
    is not found. A text that mixes the families (a \\u0074 and a %74 in one
    echo) is not found. A slash is also read as a backslash and a slash (\\/), as a JSON encoder that escapes it writes it
    (#698), in either family. That way starts like the escapes but never fits where one of them fits, and no run of
    format characters holds it, so it adds one failed step to a place and no start. The split token written twice (\\\\u200b
    after a second JSON pass, with the slash as \\\\/ after a second pass of an encoder that leaves the slash alone or as
    \\\\\\/ after a second pass of one that escapes it, and %25 for each percent sign) is not found here, because each form
    of a run and of a character written twice would need its own look-behind distance in inside_a_unit. hidden_token finds
    it by searching the text again with one level undone (%25 as %, two backslashes as one, a backslash and a slash as a
    slash). A match is the span from the first character to the last, so the text around it
    stays, and the span is hidden as it was written. The search runs with re.IGNORECASE. Mirrors split_token_regex() of claude_cli.py."""
    run = "(?:" + format_run_unit() + ")*"
    chains = [run.join("(?:" + "|".join(ways(c, i == 0)) + ")" for i, c in enumerate(token)) for ways in (unicode_ways, percent_ways)]
    return re.escape(token) + "|" + "|".join(chains)


def token_regex(token):
    """The regular expression that finds the token in a text. Its plain characters stand for themselves. Each run of its
    white space or hidden characters stands for any run of white space, escapes (\\n, \\x1b, \\u000a) and those characters,
    so a token with a line break, a carriage return or a tab is found whole in the quoted text of an exception (which
    writes the line break as \\n) and in a message that wrapped it across lines (#474). A token with no white space or hidden character, which is every token of the reader, makes a plain
    search. A run at the start of the token is left out of the pattern, because a pattern that starts
    with a run begins a match at every place of a long run of white space and reads to its end each time, so the search
    takes the square of the length of the run. The text keeps that leading white space. When the plain part before the
    first run can stand at the end of an escape of the text (the n of \\n, the 1 of \\x01), a match that starts there would
    read the same run to its end as the match that started one escape earlier, so a start that comes right after the
    plain part and one escape is left out (#552, see dominated_starts), unless a match before it can end inside that place,
    and then the search is the plain one. Mirrors token_regex() of claude_cli.py."""
    if token and not has_hidden_characters(token):
        return split_token_regex(token)
    pieces, run = [], None
    token = without_leading_run(token)
    lead, lead_open, last = "", True, ""
    for c in token:
        if c.isspace() or unicodedata.category(c) in HIDDEN_CATEGORIES:
            lead_open, last = False, ""
            if run is None:
                run = []
                pieces.append(run)
            if not c.isspace():
                run.append(re.escape(c))
        else:
            run = None
            pieces.append(re.escape(c))
            if lead_open:
                lead += c
            else:
                last += c
    # A token with no run makes a plain search, and a token of only a run has no plain part before it (`lead` empty).
    guard = dominated_starts(lead, last) if lead and not lead_open else ""
    return guard + "".join("(?:\\s|" + TOKEN_ESCAPES + "".join("|" + c for c in p) + ")+" if isinstance(p, list) else p
                          for p in pieces)


def shown(text, limit=None, token=""):
    """The text with each character of HIDDEN_CATEGORIES written as \\uXXXX, in 4 lower case hex digits, or as \\UXXXXXXXX,
    in 8, above U+FFFF, so that Lite's text cannot break a line, turn the text around, hide a part of it or stop it from
    being written as UTF-8 (a lone surrogate) (#378). Other text, a backslash that the text holds included, is kept.

    First, when `token` is not empty, the token becomes [hidden] in any letter case, before the cut, so that a token that
    the cut would split is still found whole. With `limit`, the text then keeps at most `limit` characters counted after
    the escapes: an escape that would pass the limit is left out whole, and the text after it too, so the text never ends
    in a part of an escape. This is the rule of one_line in engines/langgraph/morning_check.py (PR 371)."""
    text = str(text)
    if token:
        text = re.sub(token_regex(token), "[hidden]", text, flags=re.IGNORECASE)
    kept, size = [], 0
    for c in text:
        if unicodedata.category(c) in HIDDEN_CATEGORIES:
            piece = f"\\u{ord(c):04x}" if ord(c) <= 0xFFFF else f"\\U{ord(c):08x}"
        else:
            piece = c
        if limit is not None and size + len(piece) > limit:
            break
        kept.append(piece)
        size += len(piece)
    return "".join(kept)


NO_NAME = "*(no name)*"  # #621: a blank name, in italics and outside a code span, so no real name (not even "(empty)") shows as it
NO_SERVER = "*(no server)*"  # #621: an entry with no server at all, outside a code span, so it never shows as a server named None
CUT_MARK = " (cut)"  # #621: written after the closing backtick of a cut text, outside the code span, so no name can show it
# What a backslash must not be followed by, as written: a backslash, or the start of an escape (u and 4 hex digits, U and 8).
ESCAPE_LOOKALIKE = re.compile(r"\\|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}")


def written(text):
    """The pieces of a text as the report writes it, one piece for each character, so a cut never splits one (#621). Each hidden
    character is the escape that shown writes. Each white space character that the report's one_line would join, trim or replace
    is written as its escape too: one at either end, each one in a run of two or more, and any other than U+0020 (a no-break
    space, an ideographic space). A single U+0020 between two other characters stays a space, except the space of a name's closing
    CUT_MARK (" (cut)"), which is written as its escape too (#650).

    A backslash is written as two only when the written characters after it start with a backslash, or with `u` and 4 hex
    digits, or with `U` and 8 hex digits. The escapes this function writes count as written characters, so a backslash before a
    no-break space is `\\\\` and then `\\u00a0`. Any other backslash stays single, so HOST\\INSTANCE shows as written. The mapping
    stays one to one, and the text reads back to the name: scan from the left, `\\\\` is one backslash, `\\uXXXX` and `\\UXXXXXXXX`
    (any letter case in the hex digits) are the character with that code point, and any other backslash is itself."""
    pieces = [c if c == "\\" else shown(c) for c in text]
    white = [len(c) == 1 and c.isspace() and len(p) == 1 for c, p in zip(text, pieces)]  # shown left it as it was
    last = len(pieces) - 1
    for i, c in enumerate(text):
        if white[i] and (c != " " or i in (0, last) or white[i - 1] or white[i + 1]):
            pieces[i] = f"\\u{ord(c):04x}"
    if CUT_MARK and text.endswith(CUT_MARK):  # the plant of the cases sets CUT_MARK to "", and "" ends every text
        # #650: the space of a closing CUT_MARK is its escape, so a name that ends in " (cut)" never shows as a cut name in a message,
        # where the mark is plain text. It comes before the backslash rule below, which sees the escape as written characters.
        pieces[len(text) - len(CUT_MARK)] = "\\u0020"
    for i, c in enumerate(text):
        # Either form of a backslash starts with a backslash and every other piece after this one is final, so the order does not matter.
        if c == "\\" and ESCAPE_LOOKALIKE.match("".join(pieces[i + 1:i + 11])):
            pieces[i] = "\\\\"
    return pieces


def cut_text(text, limit):
    """The text as written (see `written`) up to `limit` characters, and True when it was cut. A piece that would pass the limit is
    left out whole with everything after it, so the cut never splits an escape or a doubled backslash. A single space that the
    cut leaves last is trimmed by the report's code(), so it is not shown."""
    kept, size = [], 0
    for piece in written(text):
        if size + len(piece) > limit:
            return "".join(kept), True
        kept.append(piece)
        size += len(piece)
    return "".join(kept), False


def name_text(name, span=None):
    """A server name as text for a reader: each hidden character written as an escape (the same \\uXXXX that shown writes), and at
    most NAME_LIMIT characters after the escapes, so a name with a line feed, ESC, a bidi override or a lone surrogate cannot
    break a line, and a long one cannot fill it. The json keeps the name exact (#378).

    Each distinct name shows distinctly (#621, #650): see `written` for the white space and backslash rules, which keep the mapping
    from name to text one to one, and which write no white space but a single space between two other characters, so the
    report's one_line, which joins runs of white space, never changes the text. A blank name, "", is NO_NAME, and None (an entry
    with no server) is NO_SERVER, both outside a code span. A name cut at NAME_LIMIT has CUT_MARK after it (after the closing
    backtick with a span), so it never shows as a shorter name. Two names that agree in the characters shown before the mark show
    the same text with the mark, and the json keeps them apart.

    `span` writes the text as a code span: the report's name_text passes its code(), so a name with Markdown or HTML in it shows as
    text and never renders as a link, an image or a tag (#494 item 6). With no span the text is plain, for a message that the
    report then writes in one code span of its own (the messages of build_findings, #650)."""
    if name is None:
        return NO_SERVER
    name = str(name)
    if not name:
        return NO_NAME
    text, cut = cut_text(name, NAME_LIMIT)
    if span:
        return span(text) + (CUT_MARK if cut else "")
    # No span: a single space that the cut leaves last is dropped here, as the report's code() drops it on its other lines, so the
    # plain text never holds it beside the mark (two spaces that the report's code span would join into one, #650).
    return (text.rstrip(" ") + CUT_MARK) if cut else text


def hidden_outside_escapes(text, token):
    """The text with the token replaced by [hidden] in any letter case, only in the parts between the escapes that ESCAPE
    matches. So a step that hides the token again never changes an escape that an earlier step wrote, such as
    \\U000e0001 for the token 1 (field-1's review of PR 404). A token split by a run of format characters or written as
    escapes is hidden with the escapes that stand inside it (#620, see split_token_regex). An empty token hides nothing."""
    text = str(text)
    if not token:
        return text
    if has_hidden_characters(token):
        # The token's own line break, tab or control character can stand as an escape in the text, so the search covers
        # the escapes too (#474). The runner's token command never gives such a token (read_token refuses it), so this
        # is the second line of defence, and it may hide a part of an escape that holds the token's plain characters.
        return re.sub(token_regex(token), "[hidden]", text, flags=re.IGNORECASE)
    # The token can be split by a run of format characters or written as escapes, and the format characters of a run can
    # be escapes that shown wrote, so the search reads the whole text and no longer the parts between the escapes. A
    # match that starts inside an escape, the token 1 in \U000e0001, is left alone, as a search of the parts did. A match
    # that holds whole escapes is hidden with them (#620). A token with a hidden character returned above, so it is never
    # looked for in the split forms here.
    pattern = re.compile(re.escape(token) if has_hidden_characters(token) else split_token_regex(token), re.IGNORECASE)
    escapes = [m.span() for m in ESCAPE.finditer(text)]
    starts = [start for start, _ in escapes]
    parts, done, at = [], 0, 0
    while True:
        m = pattern.search(text, at)
        if m is None:
            break
        if inside_an_escape(escapes, starts, m.start()):
            at = 1 + m.start()
            continue
        parts += [text[done:m.start()], "[hidden]"]
        done = at = m.end()
    parts.append(text[done:])
    return "".join(parts)


def inside_an_escape(escapes, starts, place):
    """True when `place` of the text is inside an escape: after its first character and before its end. `escapes` are the
    spans of ESCAPE in the text, and `starts` their first places."""
    i = bisect.bisect_left(starts, place) - 1
    return i >= 0 and place < escapes[i][1]


def hidden_token(text, token):
    """The text with the token replaced by [hidden] in any letter case (#457). The text can come raw from Lite, or it can
    hold escapes that shown or an engine's Lite client wrote. Every match is hidden, a match inside an escape too: Lite's
    raw text can hold a literal \\uXXXX, \\UXXXXXXXX or \\xXX whose digits are a short hex token, and a match kept there
    stays readable (#574). So the token 1 in \\U000e0001 becomes \\U000e000[hidden], and a hex token right after a
    literal \\u in Lite's raw text is hidden as well; hidden_outside_escapes finds neither. A token with no white space or
    hidden character is also found split by a run of format characters and written as escapes, as split_token_regex finds
    it (#620). Its plain token is the first alternative with no guard, so the match inside an escape is hidden as it was
    before, and the guard of the split forms only keeps a split match from starting inside the written form of a format
    character. The search is one pass over the text, so its time grows with the length of the text. The text is the one
    that the token step of shown gives, for a token with no white space or hidden character. An empty token hides nothing.
    The token None says that the token could not be read (lite_token), so a text that is not empty gives NOT_SHOWN, and an
    empty text stays empty."""
    text = str(text)
    if token is None:
        return NOT_SHOWN if text else text
    if not token:
        return text
    # A token with white space or a hidden character is looked for as it is. Any other token is also looked for split by a
    # run of format characters and written as escapes (#620).
    pattern = re.escape(token) if has_hidden_characters(token) else split_token_regex(token)
    if "%25" in text or "\\\\" in text:
        return hidden_with_one_level_undone(text, pattern)
    return re.sub(pattern, "[hidden]", text, flags=re.IGNORECASE)


# One level of the ways that a text writes its own escape characters: %25 for a percent sign, two backslashes for one, and a
# backslash and a slash for a slash (#698). The last is how a second pass of an encoder that escapes the slash (PHP's
# json_encode) writes it: \\\/ is two backslashes, then a backslash and a slash, so it comes out as \/ .
UNDO_ONE_LEVEL = re.compile(r"%25|\\\\|\\/")
UNDONE_AS = {"%25": "%", "\\\\": "\\", "\\/": "/"}


def hidden_with_one_level_undone(text, pattern):
    """The text with [hidden] over each span that `pattern` finds in it as written, and over each span that it finds after one
    level of %25 (to %), of two backslashes (to one) and of a backslash and a slash (to a slash) is undone. So the token
    written as %25XX per character (%-encoding applied twice) and as \\\\u00XX (an escape that JSON wrote twice) is hidden,
    which split_token_regex does not find (#648, #634), and so is a slash written as \\\\/ or, after two passes of an
    encoder that escapes the slash, as \\\\\\/ (#698). The search runs on the undone text, and each span it finds is mapped back to the text as written, so the
    text around it stays as written. The undone text is as long as the text or shorter, so the search is as linear as the
    one on the text. Only a text that holds %25 or two backslashes comes here, so any other text is searched as before."""
    undone, size, delta = [], 0, 0
    # For each substitution: where its character stands in the undone text, how many characters it took in the text as
    # written, and the sum of what the substitutions before it took in excess of one character each.
    places, widths, before, done = [], [], [], 0
    for m in UNDO_ONE_LEVEL.finditer(text):
        kept = text[done:m.start()]
        undone.append(kept)
        size += len(kept)
        places.append(size)
        widths.append(m.end() - m.start())
        before.append(delta)
        delta += m.end() - m.start() - 1
        undone.append(UNDONE_AS[m.group()])
        size += 1
        done = m.end()
    undone.append(text[done:])
    spans = [m.span() for m in re.finditer(pattern, text, flags=re.IGNORECASE)]
    for m in re.finditer(pattern, "".join(undone), flags=re.IGNORECASE):
        first, last = m.start(), m.end() - 1
        i = bisect.bisect_left(places, first)
        start = first + (before[i] if i < len(places) else delta)
        j = bisect.bisect_left(places, last)
        at = last + (before[j] if j < len(places) else delta)
        end = at + (widths[j] if j < len(places) and places[j] == last else 1)
        spans.append((start, end))
    # Spans that overlap are one match, and spans that only touch stay two, as the matches of re.sub do.
    merged = []
    for start, end in sorted(spans):
        if merged and start < merged[-1][1]:
            merged[-1][1] = max(end, merged[-1][1])
        else:
            merged.append([start, end])
    parts, done = [], 0
    for start, end in merged:
        parts += [text[done:start], "[hidden]"]
        done = end
    parts.append(text[done:])
    return "".join(parts)


def cut_whole_escapes(text, limit):
    """The first `limit` characters of a text whose escapes shown() already wrote, or fewer: an escape (\\u202e, \\U000e0001)
    that the cut would split is left out whole, so a second cut of escaped text, such as a step that cuts a message that
    another step escaped, never ends in a part of one (#378). Text with no escape at the cut is cut as text[:limit]."""
    text = str(text)
    for m in ESCAPE.finditer(text, 0, limit + 10):
        if m.start() < limit < m.end():
            return text[:m.start()]
    return text[:limit]


def status_text(status, token):
    """A status of Lite as a step writes it into a message (#457). One of Lite's own words (NON_DATA and `ok`) stays as
    it is. A status that is not text (a list, an object, a number, a boolean or null) gives STATUS_NOT_TEXT, because
    its repr writes escapes of its own (\\x1b, \\n) that the cut does not know, as message_text does for a message
    (#425). Any other text is Lite's free text: hidden_token hides the token in it first, then shown writes the
    escapes, and the text keeps at most 40 characters after them. So with the token None (it could not be read), a word
    of Lite and the fixed text stay, and any other status is NOT_SHOWN. classify, lite_to_gate and controls.read_doc
    write a status this way."""
    if not isinstance(status, str):
        return STATUS_NOT_TEXT
    if status in NON_DATA or status == "ok":
        return status
    return cut_whole_escapes(shown(hidden_token(status, token)), 40)


def message_text(doc):
    """Lite's message of an envelope when it is text, and "" when there is none. A message that is not text would be
    written through its repr, whose own escapes (\\x1b, \\n) the cut does not know, so it gives a fixed text (field-1's
    second review of PR 404). classify, both envelopes of lite_to_gate and the first page of read_collection_log read
    the message through it. It is here and not in lite_to_gate, because lite_to_gate imports this file."""
    message = doc.get("message")
    if isinstance(message, str):
        return message
    return "" if message is None else "the message is not text"


def classify(value, list_key=None, limit=None, token=""):
    """Sorts one answer of Lite into ("data", dict) or (word, message).

    With `token`, hidden_token hides Lite's token in the message and in a status word that Lite does not use (#457). It
    runs before the escapes and the cut, so a token that the cut would split is still found whole. With the token None
    (it could not be read), a message that is not empty and such a status word are NOT_SHOWN, and the word that classify
    gives stays the same.

    The word is the `status` of an envelope (empty, unavailable, not_collected, precondition, error, invalid or
    refused), and the message is Lite's `message` with its hidden characters written as escapes by shown(), cut to at most
    `limit` characters after the escapes when a limit is given, and not cut without one (#378). A message that is not text
    gives "the message is not text" and a missing one gives "", as message_text() reads them. The cut is
    cut_whole_escapes(), because an engine can give a text that already holds escapes, and the cut leaves those out whole
    too (#405). An answer that cannot be read, or that has a status other than the words above and `ok` with a list,
    is `error` with the word named (#481), and a status that is not text gives "the answer has a status that is not
    text" (#425). With list_key, a data page whose list is empty counts as `empty`, and a page with no such list is
    `error`. So is a page that has a message and an empty list, with `ok` or with no status, and a page with `status`
    empty and anything but null or an empty list under the list key (#550). `ok` with a message and rows is data."""
    try:
        doc = unwrap(value)
    except (ValueError, TypeError, RecursionError):
        return "error", "the answer is not JSON"
    status = doc.get("status")
    if status is not None:
        if status in NON_DATA:
            # A page that says empty and holds rows disagrees with itself, so it is not a clean answer (#550). Lite's empty answer
            # has no list, and that stays nothing found. A list key whose value is neither null nor an empty list is not nothing
            # found either: an object or text under the key is a page this step cannot read, so it is could not check.
            if status == "empty" and list_key is not None and doc.get(list_key) is not None and doc[list_key] != []:
                if isinstance(doc[list_key], list):
                    return "error", f"the status says empty but the answer holds {len(doc[list_key])} {list_key} rows, so the status and the list disagree"
                return "error", f"the status says empty but the answer holds a {list_key} that is not a list, so the status and the list disagree"
            message = shown(hidden_token(message_text(doc), token))
            return status, (message if limit is None else cut_whole_escapes(message, limit))
        # Only the words Lite documents are read as what they say (#481). A data page has no status, or `ok`, and a list,
        # with or without a message (a message with an empty list is read below, #550). Any other word, with or without a list, is not an answer the step can read, so it is `error` with the
        # word named, and an empty list under it is never nothing found.
        if status != "ok" or list_key is None:
            if not isinstance(status, str):
                # The fixed text of status_text is no word of Lite, so it is not quoted as one (#425).
                return "error", f"the answer has {status_text(status, token)}"
            return "error", f"unknown status {status_text(status, token)!r}"
    if list_key is not None:
        rows = doc.get(list_key)
        if not isinstance(rows, list):
            return "error", f"the answer has no {list_key} list"
        if not rows:
            # A message with no rows is not a clean answer, with `ok` or with no status (#550). A message with rows is data and
            # stays in the page. The message gets the token step of an envelope's message, before the escapes and the cut (#457).
            if message_text(doc):
                message = shown(hidden_token(message_text(doc), token))
                message = message if limit is None else cut_whole_escapes(message, limit)
                return "error", f"the answer has a message and no {list_key} rows, so it is not nothing found: {message}"
            return "empty", ""
    # A data page goes whole into the findings, so its message gets the token step and no other step: no escapes and no
    # cut (#457). The rows, the other keys and a message that is null or missing stay. A message that is not text becomes
    # the fixed text of message_text, because the token can be in any string inside it. With no token, the page is whole.
    if token != "" and doc.get("message") is not None:
        return "data", {**doc, "message": hidden_token(message_text(doc), token)}
    return "data", doc


def parse_time(text, require_offset=False):
    """An ISO 8601 time as an aware UTC datetime. No offset reads as UTC (Lite writes UTC without a Z), unless
    require_offset is true: a time that the workflow supplies must say its zone, because a time with no offset is UTC on
    one machine and local time on another. The fraction is cut to 6 digits, because Python 3.10 reads only 3 or 6 and
    Lite writes 7. Hour 24 is refused: Python 3.14 reads it as the next midnight and 3.9 rejects it."""
    if not isinstance(text, str):
        raise ValueError("a time must be a string")
    m = re.fullmatch(r"(\d{4}-\d\d-\d\dT(?:[01]\d|2[0-3]):\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)?", text.strip())
    if not m:
        raise ValueError(f"not an ISO 8601 time: {text[:40]!r}")
    base, fraction, offset = m.groups()
    if require_offset and offset is None:
        raise ValueError(f"a time with no UTC offset or Z is not accepted here: {text[:40]!r}")
    fraction = (fraction or "")[:6].ljust(6, "0") if fraction else ""
    dt = datetime.fromisoformat(base + ("." + fraction if fraction else "") + ("+00:00" if offset in (None, "Z") else offset))
    try:
        return dt.astimezone(timezone.utc)
    except OverflowError:
        # Year 1 with a positive offset, or year 9999 with a negative one, has no UTC value. It is a bad time like any
        # other, so every caller that catches ValueError for a bad time answers for it the same way.
        raise ValueError(f"a time with no UTC value: {text[:40]!r}") from None


def iso_z(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + "Z"


def window_of(doc):
    """(window_start, window_end, as_of) from window_end and window_hours (and as_of, which defaults to window_end).
    Raises ValueError with a message for a missing or bad field."""
    for key in ("window_end", "window_hours"):
        if key not in doc:
            raise ValueError(f"{key} is required")
    hours = doc["window_hours"]
    if isinstance(hours, bool) or not isinstance(hours, int) or hours < 1:
        raise ValueError("window_hours must be a whole number of hours, 1 or more")
    end = parse_time(doc["window_end"], require_offset=True)
    as_of = parse_time(doc["as_of"], require_offset=True) if doc.get("as_of") else end
    try:
        start = end - timedelta(hours=hours)
    except OverflowError:
        # A window_hours too big for timedelta, or one that reaches before year 1, is a bad window_hours like any other.
        raise ValueError("window_hours is too large: the window would start before the year 1") from None
    return start, end, as_of


def worst(words):
    """The worst status word of a list, in the order of WORST_FIRST. None for an empty list."""
    for w in WORST_FIRST:
        if w in words:
            return w
    return None


def read_input(argv):
    """The input document: the file named on the command line, or standard input. UTF-8, or UTF-16 as PowerShell 5
    writes it."""
    raw = Path(argv[1]).read_bytes() if len(argv) > 1 else sys.stdin.buffer.read()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16")
    return raw.decode("utf-8-sig")


def refuse_constant(name):
    raise ValueError(f"{name} is not a JSON number")


def output_text(out):
    """The JSON a step prints. The output can hold text that UTF-8 cannot encode, such as a lone surrogate from a path in
    config.json (in a message) or from the input (a copied claim in `decisions`), and writing it as it is raises
    UnicodeEncodeError: no JSON and a traceback (#158). Then every non-ASCII character is written as a JSON escape, so a
    step always prints JSON. NaN, Infinity and -Infinity raise ValueError, because JSON has no such number and a strict
    reader refuses the text (#439)."""
    text = json.dumps(out, indent=2, ensure_ascii=False, allow_nan=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = json.dumps(out, indent=2, ensure_ascii=True, allow_nan=False)
    return text + "\n"


# The kinds of an output that is not an object that the stop names. Any other kind is "another type", so the name of a
# class that a step made, or a __class__ that an object claims, never reaches the stop. type() is read, and each kind is
# matched with "is", so no method of the value runs.
OUTPUT_KINDS = ((list, "list"), (type(None), "NoneType"), (str, "str"), (int, "int"), (float, "float"),
                (bool, "bool"), (tuple, "tuple"))


def output_kind(value):
    """The word for the kind of an output that is not an object (#439)."""
    kind = type(value)
    return next((word for cls, word in OUTPUT_KINDS if kind is cls), "another type")


# The built-in errors, which the stop names. Any other class is "another error". It is read once from builtins, so no
# class that a step makes is in it.
BUILTIN_ERRORS = tuple(cls for cls in vars(builtins).values()
                       if isinstance(cls, type) and issubclass(cls, BaseException))


def error_kind(problem):
    """The class name of a built-in error, such as TypeError, and "another error" for any other class (#439). The class
    must be a built-in, so a class that only calls itself so, or holds other text in its name, is not named. It reads
    type() and matches the class with "is", as output_kind does. Only the name of a built-in is read, so no code of the
    class runs. So a class whose __name__ raises is "another error", even when the error that it raises is not an
    Exception, such as SystemExit (#486)."""
    kind = type(problem)
    return kind.__name__ if any(kind is cls for cls in BUILTIN_ERRORS) else "another error"


def unwritable_output(problem):
    """The output when output_text raised: status error, with the class of the error and no part of the output, which can
    hold a token from the input. The text is the JSON of one flat object of ASCII strings, so its own write cannot fail."""
    out = {"status": "error", "continue": False,
           "messages": [f"the step failed: its output could not be written as JSON: {error_kind(problem)}"]}
    return out, json.dumps(out, indent=2, ensure_ascii=True) + "\n"


def main(run, argv=None, strict=False):
    """Runs a step: input JSON in, output JSON out, exit code 0 when "continue" is true and 1 otherwise. A crash is a
    stop with status error, never a pass. With strict, an input that holds NaN, Infinity or -Infinity (which Python's
    reader accepts and JSON does not have) is a precondition. An output that cannot be written as JSON is a stop with
    status error too (#421), and so is an output that holds NaN or Infinity, or that is not an object, such as a list or
    None from a defect in the step (#439). On Python 3.12, json.loads reads deeper than json.dumps with an indent writes
    (on Linux about 10,000 levels and 1,000), so an answer can be read as data and then not be written."""
    argv = sys.argv if argv is None else argv
    try:
        doc = json.loads(read_input(argv), parse_constant=refuse_constant if strict else None)
    except ValueError as e:  # only the reading of the input: a ValueError from inside a step is a defect, not bad input
        out = {"status": "precondition", "continue": False, "messages": [f"the input is not valid JSON: {e}"]}
    except Exception as e:  # the input could not be read at all
        out = {"status": "error", "continue": False, "messages": [f"the step failed: {e.__class__.__name__}: {e}"]}
    else:
        try:
            if not isinstance(doc, dict):
                out = {"status": "precondition", "continue": False, "messages": ["the input must be a JSON object"]}
            else:
                out = run(doc, load_config())
        except Exception as e:  # a step that crashes must not let the workflow continue
            out = {"status": "error", "continue": False, "messages": [f"the step failed: {e.__class__.__name__}: {e}"]}
    try:  # an object whose __class__ raises makes isinstance raise
        is_object = isinstance(out, dict)
    except Exception:
        is_object = False
    if not is_object:  # a defect in the step, such as a list or None: the stop, and never the value (#439)
        out = {"status": "error", "continue": False,
               "messages": [f"the step failed: its output is not a JSON object: {output_kind(out)}"]}
    sys.stdout.reconfigure(encoding="utf-8")
    # The text is made before anything is written, so a failure leaves nothing on stdout but the one JSON of the stop.
    try:
        text = output_text(out)
    except Exception as e:  # such as RecursionError for a value nested deeper than json.dumps goes
        out, text = unwritable_output(e)
    sys.stdout.write(text)
    return 0 if out.get("continue") is True else 1
