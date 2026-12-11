"""Pushes the Windmill flows of the workflow files to a Windmill instance through its HTTP API.

The wmill CLI needs Node.js 19 or later, so this script does the same push with the standard library:

    python engines/windmill/push.py push                  one flow for each file of workflows/, and the schedule files
                                                           (a schedule that is new is off, an old one is kept, and a new flow has none)
    python engines/windmill/push.py push --dry-run         lists what it would push, and pushes nothing
    python engines/windmill/push.py push --workflow <file>  only the flow built from that workflow file
    python engines/windmill/push.py push --workflow <file> --print
                                                           prints that flow as JSON, and pushes nothing
    python engines/windmill/push.py variable <path> --value-file <file> [--secret]
                                                           one variable, with its value read from a file outside the repo

A variable that holds a key (KEY_VARIABLES) is pushed only with --secret. So is any path whose last part, after NFKC,
casefold and the strip of spaces, has the skeleton of a key name, as it is or with one file extension (a dot and 1 to 5
letters) left out at the end. The skeleton reads 1, i and l as one letter, 0 as o and 5 as s, and leaves out each character
that is not a letter or a digit. So is a path whose last part holds a backslash, a character outside ASCII, a control
character or a % escape, or ends in a dot. That takes in other letter case, added slashes and spaces, letters that NFKC
makes plain (U+017F, U+212A), letters and marks that it keeps (U+0131, Cyrillic U+0435, U+1D0B, U+200B), and ASCII near
names such as step-runner-key, steprunnerkey, step.runner.key, LiteMcpToken, lite_mcp_token.json, 1ite_mcp_token,
Iite_mcp_token, a %2F for a slash or a NUL at the end. A variable that is a secret in Windmill stays a secret: a push of
it without --secret is refused, and nothing is written. When the instance gives no answer or an answer that is not HTTP,
or WINDMILL_URL is not an address that the script can use, the script prints one line and stops. The line holds neither
the token nor the user or the password of the address.

The script follows no redirect: urllib would send the token to the new address. A redirect is refused with one line. When
the instance refuses a call, the script prints the first 300 characters of the answer, with the token and the value taken
out first, so an instance that echoes the request does not put them on the screen. Api.hide names the forms it takes out.

Each flow is built from a workflow file by workflow_flow.py, after check_workflow.py passes the file. A file that the
checker or the builder refuses stops the push with its reason, before any call. The flow takes its name from the `workflow`
key of the file. Each step's script is a file in engines/windmill/scripts, named as "!inline <file>" in the built flow. This
script puts the text of each file in its place before the push. The schedules are the files f/lab/*.schedule.json, and the
push makes none for a flow that has no such file. A push sends only the schedules whose script_path is a flow of that push,
so `push --workflow <file>` leaves the schedules of the other flows as they are, and prints one line for each.

The address of the instance comes from WINDMILL_URL, the workspace from WINDMILL_WORKSPACE, and the token from
WINDMILL_TOKEN. The token and the values of variables are never printed. Wait a few seconds after a push before you start
a run: a run started at once can run the version before the push.
"""
import argparse
import base64
import bisect
import builtins
import functools
import gc
import http.client
import itertools
import json
import os
import re
import socket
import ssl
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
FOLDER = "lab"
TREE = HERE / "f" / FOLDER
# The workflow files that the push builds a flow from (#148 part 9). The scripts of a built flow are the files of SCRIPTS, in
# the folder engines/windmill/scripts (#148 part 9). It holds only those scripts, so it is not under f/lab, whose files
# (the schedules) are the ones the push sends as they are.
WORKFLOWS = HERE.parents[1] / "workflows"
SCRIPTS = HERE / "scripts"
INLINE = "!inline "
# The variables that hold a key. A push of one of them without --secret is refused, so a key is never stored plain.
KEY_VARIABLES = ("f/lab/step_runner_key", "f/lab/lite_mcp_token")
# What the value of a key or a token may be: printable ASCII with no space, on one line, of 1 to 1,024 characters. It
# is TOKEN_SHAPE of scripts/lite_call.py, which refuses any other Lite token before a request (#525,
# #547).
KEY_SHAPE = re.compile(r"[\x21-\x7e]{1,1024}")
# The ASCII characters that a typo puts in place of a letter of a key name: 1, i and l are read as one letter, 0 as o and
# 5 as s. skeleton() reads a last part and each key name with them in place.
SKELETON = str.maketrans("1i05", "llos")
# A file extension at the end of a last part: a dot and 1 to 5 letters.
EXTENSION = re.compile(r"\.[a-z]{1,5}$")


def skeleton(name):
    """The name read with SKELETON, with each character that is not a letter or a digit left out. So steprunnerkey,
    step.runner.key, step runner key, step__runner_key, step-runner-key, step+runner+key, 5tep_runner_key, l1te_mcp_token
    and iite_mcp_token give the skeleton of a key name, and so does LiteMcpToken once it is casefolded."""
    return re.sub("[^a-z0-9]", "", name.translate(SKELETON))


KEY_NAMES = tuple(skeleton(path.rsplit("/", 1)[1]) for path in KEY_VARIABLES)
# A % escape, after casefold: %2f for a slash, %5c for a backslash, %00 for a NUL.
ESCAPE = re.compile("%[0-9a-f]{2}")
HIDDEN = "[hidden]"
# How much of a refused answer is printed, after the hidden texts are taken out.
SHOWN = 300
# The longest token or value that hide() also reads with the split finder (#620). The pattern of split_token_regex grows by
# about 2,800 characters for each character of the text, and hide() compiles it for each answer. At 64 characters the
# compile takes about 0.15 s, and at 160 it takes about 0.4 s, most of the time a hide() may take. A longer token or value
# is read in the other forms only.
SPLIT_MAX = 64
# What an echo can put between two characters of a hidden text, in a run of any length: an LF, a CR, a space, a tab, a
# NUL (an echo in UTF-16 or UTF-32 decodes with a NUL between characters), and the JSON escapes \n, \r and \t, each
# written as two characters with a run of NULs between them.
SEPARATORS = "\t\n\r \x00"
GAP = r"[\t\n\r \x00]|\\\x00*[nrt]"
RUN = f"(?:{GAP})*"
# The GAP and the RUN of a plain echo, which writes a backslash as it is: it writes no JSON escape, so no backslash in it is
# a part of a GAP. They are made from GAP and RUN, so that a change to one of those holds for a plain echo too. The run
# just after a backslash of the text is read with GAP and RUN all the same: see json_run().
PLAIN_GAP = GAP.split("|")[0]
PLAIN_RUN = RUN.replace(GAP, PLAIN_GAP)
# A run of GAP one after another, which read_both() reads in one step. A run of SEPARATORS goes in one repeat.
GAP_STRETCH = re.compile(f"(?:{PLAIN_GAP}+|{GAP})+", re.IGNORECASE)
# What is left of an escape of GAP after its backslash: NULs and its letter. Inside a run of GAP, a place where this
# matches is inside an escape, and each other place is a SEPARATOR or a backslash that GAP_STRETCH reads from (Runs).
ESCAPE_REST = re.compile(r"\x00*[nrt]", re.IGNORECASE)
# The characters that one encoder writes as they are and another never does: quote writes a + as %2b and a % as %25, and
# quote_plus does too, but quote with safe "/+" writes a + as it is. html.escape writes an & as &amp;, and json.dumps
# writes each of them as it is. A form of a SEPARATOR can start with each of them: + or %20 for a space, %09 for a tab,
# &#32; for a space. echoes() reads each sign as it is in one pattern and never as it is in another.
URL_SIGNS = "+%"
SIGNS = URL_SIGNS + "&"
# What an echo in UTF-16 or UTF-32 puts between two characters of one form of a character, such as the \ and the " of \":
# a run of NULs. hide() puts it in the pattern only for an answer that holds a NUL.
NULS = r"\x00*"
# The named HTML entities that html.escape and other encoders write.
ENTITIES = {"<": "&lt;", ">": "&gt;", "&": "&amp;", '"': "&quot;", "'": "&apos;"}
# The encodings in which a character outside ASCII can come in an echo in UTF-16 or UTF-32.
WIDE = ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be")
# Hex and base64 are taken out only for a hidden text of 8 bytes or more, so that a short token hides no other text.
ENCODED_FROM = 8
# A text with a backslash is also read with each backslash as it is or as \\, as hide() read it before #403. A pattern
# for that reading tries each of the 2 ** n ways to read n backslashes when a match fails. So read_both() reads it, and
# keeps for each character of the text and each place of the echo what the rest of the echo can be. No reading is then
# tried twice, and the time grows with the length of the echo times the length of the text. A run of GAP counts as one
# place of the echo, with each place inside it at which a character of the text can start (run_starts()). read_both()
# reads the run in one step to the next such place or to its end, and Runs finds each run and these places once.
# The characters of base64 that the URL-safe alphabet writes in another way: - for + and _ for /.
BASE64 = {"+": "[+-]", "/": "[/_]"}


def entity(prefix, digits, nuls):
    """A pattern for a numeric HTML entity: &#, the prefix, the digits with or without zeros in front, and ;, with nuls
    between each two characters."""
    return nuls.join(["&", "#", *prefix, f"(?:0{nuls})*" + nuls.join(digits), ";"])


def widened(char):
    """The forms of a character outside ASCII in an echo in UTF-16 or UTF-32: its bytes in each of WIDE as UTF-8 decodes
    them, with the NULs left out. An ASCII character has none."""
    forms = {}
    if not char.isascii():
        for code in WIDE:
            forms[char.encode(code, "surrogatepass").decode("utf-8", "replace").replace("\x00", "")] = None
    return list(forms)


def apart(char):
    """Whether the character is read as a separator: a SEPARATOR, or a character whose each form of widened() is SEPARATORS
    only, as for U+2020 (two spaces in UTF-16) or U+2009 (a tab and a space). A RUN reads such a form too. So spelled()
    reads that character as a run of SEPARATORS, or as its other forms, or as none, as it reads a SEPARATOR."""
    forms = widened(char)
    return char in SEPARATORS or bool(forms) and all(set(form) <= set(SEPARATORS) for form in forms)


def spellings(char, nuls, skip=None, plain=False, signs=None, both=False, listed=False):
    """A pattern for one character of a hidden text, in each form that an echo can write it in: as it is, as json.dumps
    writes it, as \\uXXXX, each byte of its UTF-8 %-encoded, and as an HTML entity, by name or by its number in decimal
    or in hex, with or without zeros in front. A space can also be +, and a slash \\/. A character outside ASCII can also
    be a form of widened(). When that is one ASCII character, as for U+4100, that form counts only next to a NUL, so that
    it hides no ASCII character of an answer in UTF-8. Each form of two or more characters has nuls between each two of
    them. The forms that the pattern skip matches whole are left out. A backslash is \\\\ in a JSON echo and \\ in a plain
    echo (plain), and both only with both. In a plain echo, no form of a SEPARATOR starts with a backslash. signs
    maps a sign of SIGNS to True when the echo never writes it as it is, and to False when it does. A sign that maps to
    True is never as it is. When a sign maps to False, no form of a SEPARATOR starts with it. A sign that signs leaves out
    has no rule. A character that apart() reads as a separator follows the rules of a SEPARATOR. A form of widened() is
    text as it is: it is left out when it holds a backslash in a JSON echo or a sign that maps to True. In a run (skip), a
    form of widened() of SEPARATORS only is left out, because the GAP of the run reads the same text. With listed, the
    patterns of the forms come as a list, for read_both()."""
    signs = signs or {}
    forms = {char, json.dumps(char)[1:-1], "".join(f"%{byte:02x}" for byte in char.encode("utf-8", "surrogatepass"))}
    if ord(char) < 0x10000:
        forms.add(f"\\u{ord(char):04x}")
    if char == " ":
        forms.add("+")
    if char == "/":
        forms.add("\\/")
    if char == "\x00":
        # repr writes a NUL as \x00, and json.dumps as \u0000.
        forms.add("\\x00")
    if char == "'" and not plain:
        # repr writes an apostrophe as \' when the text holds both kinds of quote (#684). It writes a backslash as \\, so
        # the form is in the patterns of a JSON echo only.
        forms.add("\\'")
    if ord(char) < 0x100 and not char.isprintable() and char not in SEPARATORS:
        # repr writes such a character as \xHH, as \x7f for U+007F and \x85 for U+0085 (#684).
        forms.add(f"\\x{ord(char):02x}")
    if ord(char) > 0xFFFF:
        # repr writes a character past U+FFFF that is not printable as \UXXXXXXXX, as \U000e0001 for U+E0001 (#684).
        forms.add(f"\\U{ord(char):08x}")
    if char in ENTITIES:
        forms.add(ENTITIES[char])
    if char == "\\" and not both:
        # With both, \\ of an echo is one backslash of the text or two, so a run of n backslashes can be read in about
        # 2 ** n ways, and a match that fails tries each of them. So only both_steps() asks for both, for read_both().
        forms.discard("\\\\" if plain else "\\")
    elif plain and apart(char):
        # A plain echo writes no JSON escape. So the backslash of \t in it is a backslash of the text, and not a tab.
        forms = {form for form in forms if not form.startswith("\\")}
    numbers = [entity("", str(ord(char)), nuls), entity("x", f"{ord(char):x}", nuls)]
    for sign, encoded in signs.items():
        if encoded and char == sign:
            # With both, a + of an echo is a space of the text or a +, a %20 is a space or a %, a 2 and a 0, and a &#32; is
            # a space or an &, a #, a 3, a 2 and a ;. So a run of n spaces and + signs can be read in about 2 ** n ways,
            # and a match that fails tries each of them.
            forms.discard(char)
        elif encoded is False and apart(char):
            # An echo that writes the sign as it is writes no separator in a form that starts with it.
            forms = {form for form in forms if form[0] != sign}
            numbers = [number for number in numbers if number[0] != sign]
    lone = set()
    for wide in widened(char):
        # In a run, its GAP reads a form of SEPARATORS only. The rules above read a backslash or a sign in a form as it is.
        if skip and set(wide) <= set(SEPARATORS) or not plain and "\\" in wide or any(signs.get(sign) for sign in wide):
            continue
        (lone if len(wide) == 1 and wide.isascii() else forms).add(wide)
    forms = sorted((form for form in forms if not (skip and re.fullmatch(skip, form))), key=len, reverse=True)
    # The lone form takes a NUL after it, or else a NUL before it, so that it is read in one way only.
    alternatives = [*(nuls.join(map(re.escape, form)) for form in forms),
                    *(f"(?!{re.escape(one)}\\x00)(?<=\\x00){re.escape(one)}|{re.escape(one)}(?=\\x00)" for one in sorted(lone)),
                    *numbers]
    if listed:
        return alternatives
    # A separator in a plain echo that writes each sign as it is has no form left but its GAP, which skip leaves out. An
    # empty pattern would let the RUN around it repeat an empty match, so it gets one that never matches.
    return "(?:" + "|".join(alternatives or ["(?!)"]) + ")"


def json_run(plain, before):
    """Whether the run just after the character before of a text is read with GAP and RUN, and with the forms of a
    SEPARATOR of a JSON echo, in the pattern of a plain echo too: when before is a backslash. A JSON echo of a JSON echo
    writes a backslash and then a CR as \\\\\\\\\\\\r, which the pattern of a JSON echo does not read. Its last three characters,
    \\\\r, are a backslash as it is and the escape \\r. So for a text that starts with a backslash and a CR, the pattern of a
    plain echo reads such an echo from that \\\\r on, as hide() did before #403, and only the part before it is shown. When
    the next character of the text is a backslash too, a backslash of the echo can be the start of an escape of the run
    or that backslash, as on main. Such a run is read in this way all the same, so that each echo that main hides is
    hidden (field-1's review of PR 409 at f650023). FAMILY_RUNS times such runs."""
    return plain and before == "\\"


def spelled(text, nuls, plain=False, signs=None):
    """A pattern for the characters of a text, each in any of the forms of spellings(), with a RUN between each two. A run
    of characters that apart() reads as separators inside the text is read as part of the RUN at its place, which can then
    also hold each form of them that is not a GAP, or none of them. So no two runs stand side by side, no character of an
    echo can be read in two ways in a run, and a match that fails ends soon. A run of SEPARATORS at either end of the text
    is left out. A text of SEPARATORS only is read as it is. A text of other characters that apart() reads as separators
    is read as its first character, a run, and its last character. nuls, plain and signs go to spellings(). For a plain
    echo, PLAIN_GAP and PLAIN_RUN take the place of GAP and RUN, but not in a run for which json_run() is true."""
    gap, run = (PLAIN_GAP, PLAIN_RUN) if plain else (GAP, RUN)
    inner = text.strip(SEPARATORS)
    if not inner:
        return "".join(spellings(char, nuls, plain=plain, signs=signs) for char in text)
    if all(map(apart, inner)):
        # A run alone would match an empty text. So the first and the last character are in each of their forms, with the
        # run between them.
        first, last = (spellings(char, nuls, plain=plain, signs=signs) for char in (inner[0], inner[-1]))
        forms = [spellings(char, nuls, gap, plain, signs) for char in sorted(set(inner))]
        return first + "(?:" + "|".join([gap, *forms]) + ")*" + last if len(inner) > 1 else first
    pattern, at = [], 0
    for blank, chars in itertools.groupby(inner, apart):
        chars = "".join(chars)
        # The character just before the group, for json_run(). It is empty at the start of the text.
        before = inner[at - 1:at]
        at += len(chars)
        if blank:
            # Where json_run() is true, the forms of a SEPARATOR are those of a JSON echo, which plain=False gives.
            loose = json_run(plain, before)
            here = GAP if loose else gap
            forms = [spellings(char, nuls, here, plain and not loose, signs) for char in sorted(set(chars))]
            pattern.append("(?:" + "|".join([here, *forms]) + ")*")
        else:
            parts = [spellings(char, nuls, plain=plain, signs=signs) for char in chars]
            pattern.append(parts[0] + "".join((RUN if json_run(plain, one) else run) + part
                                              for one, part in zip(chars, parts[1:])))
    return "".join(pattern)


def split_signs(head):
    """The characters that an echo of a text writes as they are, its own and those of its forms of widened(), and the
    signs of SIGNS among them that echoes() reads in two ways: each one, when the text has a SEPARATOR inside it, or a
    character that apart() reads as one."""
    chars = set(head + "".join(form for char in head for form in widened(char)))
    inside = set(SEPARATORS) & set(head.strip(SEPARATORS)) or any(map(apart, head.strip(SEPARATORS)))
    return chars, [sign for sign in SIGNS if sign in chars and inside]


def echoes(secret, nuls, plains=None, encoded=True):
    """A pattern for an echo of a hidden text: its characters as spelled() reads them, and for a text of ENCODED_FROM bytes
    or more, the hex of its UTF-8 bytes and its base64, standard or URL-safe, after 0, 1 or 2 other bytes. Of the base64,
    the pattern holds the characters whose 6 bits all come from the text: from bit 8 * offset, rounded up to a whole
    character, to the last whole character of the text. The characters at the ends, which also hold bits of the bytes
    around the text, and the padding stay. Hex and base64 can have a RUN between two characters too. For a text longer than
    SHOWN characters, the pattern reads its first SHOWN characters, and the rest of the answer with them. nuls goes to
    spelled(). A text with a backslash is read as a JSON echo and as a plain echo. A text with a SEPARATOR inside it, or a
    character that apart() reads as one, is read with each sign of SIGNS that it holds as it is, and again with that sign
    never as it is. A sign in a form of widened() counts as a sign of the text. A SEPARATOR at an end of the text is not
    inside it. Each of these choices makes a pattern of its own, so a text with a backslash, a +, a % and an & gets 16. The
    patterns that read a sign as never as it is come first. So in no pattern can a backslash, +, % or & of an echo be both
    a character of the text as it is and the start of a form of a separator. A text with no separator inside it has no run
    to read, so it needs no such choice. With the rules of spelled() too, no character in a run of an echo can be read in
    two ways. So the time of a match that fails grows with the length of the run, and does not double with each character
    of it. A text with a backslash is also read by read_both(), in hide(). plains, when given, are the readings of the
    echo, False for a JSON echo and True for a plain one, and encoded False leaves out hex and base64, for a text of
    escaped_texts() (#684)."""
    head = secret[:SHOWN]
    chars, split = split_signs(head)
    plains = plains or ((False, True) if "\\" in chars else (False,))
    # The patterns that read a sign as never as it is come first. A pattern that reads it as it is can match a part of
    # an encoded echo, with a run read as none, and the first pattern that matches wins.
    families = [dict(zip(split, choice)) for choice in itertools.product((True, False), repeat=len(split))]
    forms = [spelled(head, nuls, plain, signs) for plain in plains for signs in families]
    data = head.encode("utf-8", "surrogatepass")
    if encoded and len(data) >= ENCODED_FROM:
        forms.append(RUN.join(data.hex()))
        for offset in (0, 1, 2):
            core = base64.b64encode(bytes(offset) + data).decode()[(8 * offset + 5) // 6:8 * (offset + len(data)) // 6]
            forms.append(RUN.join(BASE64.get(char, char) for char in core))
    rest = "(?s:.*)" if len(secret) > SHOWN else ""
    return "(?:" + "|".join(forms) + ")" + rest


def run_starts(char, after, nuls):
    """For read_both(): a pattern that finds each place inside a run of GAP at which a form of the character in a JSON
    echo can start, and maybe some more, or None when there is no such place (#570). read_both() reads the forms of the
    character at each place that it finds. Inside a run, each place that GAP_STRETCH reads from is a SEPARATOR or the
    backslash of an escape \\n, \\r or \\t. No other part of a run starts at such a place, and only two kinds of form of
    a character do:
    - A form of widened() that starts with a SEPARATOR, as U+0A41 is an LF and an A in UTF-16-BE, and U+4120 is a space
      and an A in UTF-16-LE. The pattern reads the form to its first character that is not a SEPARATOR. The SEPARATORS
      before that character, with the NULs between them, are all in the run. So the pattern reads one character past
      the run at most.
    - The form \\ of a backslash, as the backslash of an escape, when a form of the next character of the text (after) can
      start with the letter of the escape. After the last character, after is None, and each escape counts.
    The pattern is a lookahead, so that two such places that overlap are both found."""
    if char == "\\":
        letters = "nrt" if after is None else "".join(letter for letter in "nrt" if any(
            re.fullmatch(re.escape(form[0]), letter, re.IGNORECASE) for form in (after, *widened(after))))
        return f"(?=\\\\\\x00*[{letters}])" if letters else None
    parts = []
    for wide in widened(char):
        if wide[0] in SEPARATORS:
            cut = next((at for at, one in enumerate(wide) if one not in SEPARATORS), len(wide))
            parts.append(nuls.join(map(re.escape, wide[:cut + 1])))
    return "(?=" + "|".join(parts) + ")" if parts else None


def both_steps(secret, nuls):
    """The steps of read_both() for a text with a backslash, or None for a text without one. This is the reading of hide()
    before #403: each backslash of an echo as it is or as a half of \\\\, a JSON escape in each run, and each sign of
    SIGNS as it is, as json.dumps and repr write it. It reads the forms of spellings() with both, and the runs of
    spelled() for a JSON echo. A step is one character of the text that apart() does not read as a separator: the
    patterns of what the run before it can hold, the patterns of its forms, and the pattern of run_starts(), or None.
    Each list has its patterns one by one, for each end of a match, and joined, to find soon that none matches."""
    head = secret[:SHOWN]
    inner = head.strip(SEPARATORS)
    if "\\" not in inner:
        return None
    signs = dict.fromkeys(split_signs(head)[1], False)
    kept = {}

    def patterns(sources):
        sources = sources or ["(?!)"]
        for source in sources:
            kept.setdefault(source, re.compile(source, re.IGNORECASE))
        return re.compile("|".join(sources), re.IGNORECASE), [kept[source] for source in sources]
    steps, before, ones = [], None, []
    for blank, chars in itertools.groupby(inner, apart):
        chars = "".join(chars)
        last_blank = blank
        if blank:
            # The run between two groups holds a GAP or a form of a separator of the group, or none.
            before = GAP.split("|") + [form for char in sorted(set(chars))
                                       for form in spellings(char, nuls, GAP, signs=signs, both=True, listed=True)]
            continue
        for char in chars:
            ones.append(char)
            steps.append([patterns(before) if before is not None else None,
                          patterns(spellings(char, nuls, signs=signs, both=True, listed=True))])
            before = GAP.split("|")
    for step, (char, after) in zip(steps, itertools.zip_longest(ones, ones[1:])):
        starts = run_starts(char, after, nuls)
        step.append(starts and kept.setdefault(starts, re.compile(starts, re.IGNORECASE)))
    # A group of characters that apart() reads as separators at the end of the text is a run after the last step.
    tail = patterns(before) if last_blank else None
    return steps, tail, len(secret) > SHOWN


class Runs:
    """The runs of GAP of one answer, for read_both(). A run is what GAP_STRETCH reads from its first place, which
    finditer finds from the start of the answer. Runs searches the answer only as far as read_both() asks, and keeps
    each run that it finds, so it reads each character once. It also keeps the places of run_starts() in each run."""

    def __init__(self, text):
        self.text, self.found, self.searched = text, GAP_STRETCH.finditer(text), 0
        self.starts, self.ends, self.places = [], [], {}

    def run(self, place):
        """The start and the end of the run that GAP_STRETCH reads from place, or None when it reads none there. A place
        of a run where ESCAPE_REST does not match is a SEPARATOR or a backslash, and GAP_STRETCH reads from it to the end
        of the run. A place where it matches, as inside an escape, is read from itself: a NUL gives a run of NULs up to
        the letter, and the letter gives None."""
        while self.searched <= place:
            found = next(self.found, None)
            self.searched = found.end() if found else len(self.text) + 1
            if found:
                self.starts.append(found.start())
                self.ends.append(found.end())
        at = bisect.bisect_right(self.starts, place) - 1
        if at < 0 or self.ends[at] <= place:
            return None
        if not ESCAPE_REST.match(self.text, place):
            return self.starts[at], self.ends[at]
        found = GAP_STRETCH.match(self.text, place)
        return found and (place, found.end())

    def next_place(self, starts, start, end, place):
        """The first place after place at which starts, a pattern of run_starts(), matches in the run from start to end,
        or end. The places of each pattern in each run are found once, with one character after the run in view."""
        places = self.places.get((starts, start))
        if places is None:
            places = self.places[starts, start] = [found.start() for found in starts.finditer(self.text, start, end + 1)]
        at = bisect.bisect_right(places, place)
        return places[at] if at < len(places) else end


def read_both(reading, text, at, seen, runs):
    """The end of the match of the reading of both_steps() that starts at at in the text, or -1. seen keeps, for a step and
    a place of the text, the end of the longest match of the steps from there on, or -1, for each call on the same text.
    So no step is read twice at one place, and a match that fails takes time that grows with the length of the text
    times the number of steps, and does not double with each backslash. A run of GAP is one place, with the places of
    run_starts() inside it: runs, the Runs of the text, reads it in one step, so its length adds no other places. A text
    longer than SHOWN characters takes the rest of the answer with its match, as in echoes()."""
    steps, tail, longer = reading
    todo, found_ways = [(0, at)], {}
    while todo:
        step, place = todo[-1]
        if (step, place) in seen:
            todo.pop()
            continue
        if (step, place) not in found_ways:
            # The run before the character keeps the step. A form of the character goes to the next step. After the last
            # step, the match can end here, or go on in a run at the end of the text.
            run, forms, starts = steps[step] if step < len(steps) else (tail, None, None)
            ways = []
            stretch = runs.run(place) if run else None
            if stretch:
                # A run of GAP, read in one step to the next place at which the character can start, or to its end
                # (field-1's review of PR 409 at 1382e39, and #570). Inside a run, no other part of a run starts. Each
                # other place inside leads only to the next such place.
                ways.append((step, runs.next_place(starts, *stretch, place) if starts else stretch[1]))
            elif run and run[0].match(text, place):
                ways += [(step, found.end()) for found in (one.match(text, place) for one in run[1]) if found]
            if forms and forms[0].match(text, place):
                ways += [(step + 1, found.end()) for found in (one.match(text, place) for one in forms[1]) if found]
            found_ways[step, place] = [way for way in ways if way[1] > place]
        ways = found_ways[step, place]
        waiting = [way for way in ways if way not in seen]
        if waiting:
            todo.extend(waiting)
            continue
        ends = [seen[way] for way in ways] + ([place] if step == len(steps) else [])
        end = max(ends, default=-1)
        seen[step, place] = len(text) if longer and end >= 0 else end
        todo.pop()
    return seen[0, at]


# The finder of a text split by a run of format characters or written as escapes: the functions of
# engines/morning-check/mc_common.py from format_characters to split_token_regex, as they are there (#620). push.py
# uses the standard library only, so the case split-same-as-mc-common of tests/flow_support.py checks that both give the
# same patterns. test_morning_check_flow_split_token.py runs it.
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
    of a run and of a character written twice would need its own look-behind distance in inside_a_unit. hidden_token of mc_common.py finds
    it by searching the text again with one level undone, and this engine does not. A match is the span from the first
    character to the last, so the text around it stays, and the span is hidden as it was written. The search runs with
    re.IGNORECASE. Mirrors split_token_regex() of mc_common.py."""
    run = "(?:" + format_run_unit() + ")*"
    chains = [run.join("(?:" + "|".join(ways(c, i == 0)) + ")" for i, c in enumerate(token)) for ways in (unicode_ways, percent_ways)]
    return re.escape(token) + "|" + "|".join(chains)


# Two backslashes in a row, also with NULs between them as in UTF-16 or UTF-32. Each echo of an escaped text that
# escaped_texts() reads holds them.
TWO_BACKSLASHES = re.compile(r"\\\x00*\\")


def escaped_texts(secret, text):
    """The other texts that hide() takes out for the hidden text secret in the answer text, each with the readings of
    echoes() that it gets, False for a JSON echo (#684). They are for an answer with TWO_BACKSLASHES. Then they are
    secret as json.dumps escapes it, in a JSON echo, so that a JSON string inside a JSON answer is read. They are also
    that text escaped once more, in a JSON echo, for JSON three times. A repr echo of a JSON string is read by these
    too. Once is with and without ensure_ascii, and the rest is without it, since spelled() reads each character
    outside ASCII as it is or as \\uXXXX. When the answer holds the text \\u0000 in any letter case, there is also secret
    with a NUL between each two characters, in a JSON echo. A run of spelled() between two of them reads the \\u0000
    that json.dumps writes for each NUL of an echo in UTF-16 or UTF-32. These texts get no hex, no base64 and no
    read_both(): those read the hidden text itself."""
    texts = {}
    if TWO_BACKSLASHES.search(text):
        for once in sorted({json.dumps(secret, ensure_ascii=ascii_only)[1:-1] for ascii_only in (True, False)} - {secret}):
            texts[once] = (False,)
            texts.setdefault(json.dumps(once, ensure_ascii=False)[1:-1], (False,))
    if "\\u0000" in text.lower():
        texts.setdefault("\x00".join(secret), (False,))
    texts.pop(secret, None)
    return texts


def split_fits(secret):
    """True when hide() also reads the hidden text secret with split_token_regex (#620): a text of KEY_SHAPE, the rule of a
    key or a token, whose first SHOWN characters hold no written form of a format character, such as the text \\u200b or
    %E2%80%8B, in any letter case. In a text that holds such a form, a run of the finder between two characters and the
    characters of the text can read the same text, so a match that fails takes time that grows about 15 times with each
    2 more such forms. The check reads the u of \\u and \\U in either letter case, as the finder reads the text, so the
    text \\U200B counts too. The same rule is split_fits of scripts/lite_call.py. Here the text also has
    at most SPLIT_MAX characters, because hide() compiles the pattern for each answer."""
    if len(secret) > SPLIT_MAX:
        return False
    return (bool(KEY_SHAPE.fullmatch(secret))
            and re.search(format_run_unit().replace("(?-i:", "(?:"), secret[:SHOWN], re.IGNORECASE) is None)


def split_pattern(secrets, text):
    """The pattern of split_token_regex for each hidden text of secrets that split_fits, the longest first, or None (#620).
    split_fits takes no text longer than SPLIT_MAX characters, so each text is read whole. It is None too for an answer with no backslash, no percent sign and no format character: there the
    finder can match only a text as it is, which echoes() reads already, so the pattern is not built."""
    fits = [secret for secret in secrets if split_fits(secret)]
    if not fits or "\\" not in text and "%" not in text and not re.search(format_run_units()[1][0], text):
        return None
    return compiled("|".join("(?:" + split_token_regex(secret) + ")" for secret in fits), re.IGNORECASE)


def compiled(*args):
    """re.compile(*args) with the cycle collector of Python off while it runs. The parse of a long pattern makes many
    objects, and each pass of the collector reads all of them again. For the cut echo of JSON three times of
    family_problems in the tests, a value and its two texts of escaped_texts() took about 0.5 s to compile with the
    collector on, and 0.3 s with it off. That is the pattern of the first hide() of a process."""
    on = gc.isenabled()
    gc.disable()
    try:
        return re.compile(*args)
    finally:
        if on:
            gc.enable()


class ApiError(Exception):
    pass


class FollowNoRedirect(urllib.request.HTTPRedirectHandler):
    """Follows no redirect. urllib's own handler keeps the Authorization header, so it sends the token to the new address,
    which can be another host or port. With no new request, urllib raises the answer as an HTTPError."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def new_opener():
    """An opener that follows no redirect, with one TLS context of its own for all its https calls. Given no context,
    urllib's HTTPSHandler builds one as the opener is built, from Python 3.12. On 3.10 and 3.11 it builds none, and then
    HTTPSConnection builds one for each connection. Each context loads the CA certificates, so with a context of its own
    the opener loads them once on each Python. This raises an OSError, such as an ssl.SSLError, when the certificates
    cannot be loaded."""
    context = ssl.create_default_context()
    # The two settings that http.client adds to each context that it builds: ALPN for HTTP/1.1, and the post-handshake
    # authentication of TLS 1.3.
    context.set_alpn_protocols(["http/1.1"])
    if context.post_handshake_auth is not None:
        context.post_handshake_auth = True
    # The empty ProxyHandler keeps the Windmill token and the secret values off any proxy of the environment or the system
    # (#485). Every address goes direct, with no check of the host, because the lab runs on one computer.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), FollowNoRedirect, urllib.request.HTTPSHandler(context=context))


# The name of a class as type itself reads it, so that a metaclass with a __name__ of its own gives no other text.
CLASS_NAME = type.__dict__["__name__"]
# The kinds that a line can name (#504). Each is the name of a class of error in builtins, ssl, urllib.error,
# http.client or socket, as type reads it. The set is built from these modules at import. It holds 92 names under Python
# 3.10. Python 3.11 adds ExceptionGroup and BaseExceptionGroup. Python 3.13 adds PythonFinalizationError and
# _IncompleteInputError. The class of an error built by hand can have any name, also the name of a token. A name that is
# not in the set gives "an error", so such a name is not printed.
KINDS = frozenset(CLASS_NAME.__get__(value) for module in (builtins, ssl, urllib.error, http.client, socket)
                  for value in vars(module).values() if isinstance(value, type) and issubclass(value, BaseException))
# The reasons of an ssl.SSLError that the line of no answer names (#437). _ssl sets the reason from its own table of the
# names of OpenSSL, or sets None. These are the names that a push meets on Linux under Python 3.10 to 3.13. First the
# reason of each alert that a server can send, by its number: 10, 20 to 22, 30, 40, 42 to 51, 60, 70, 71, 80, 86, 90,
# 100, 109 to 116 and 120. Then a certificate that fails the check, an address that does not answer in TLS, a connection
# that the server closes, a record that is too long, and a CA file that is not a certificate. A reason that is not in the
# list is not printed: the line then names the kind only.
SSL_REASONS = frozenset((
    "SSLV3_ALERT_UNEXPECTED_MESSAGE", "SSLV3_ALERT_BAD_RECORD_MAC", "TLSV1_ALERT_DECRYPTION_FAILED",
    "TLSV1_ALERT_RECORD_OVERFLOW", "SSLV3_ALERT_DECOMPRESSION_FAILURE", "SSLV3_ALERT_HANDSHAKE_FAILURE",
    "SSLV3_ALERT_BAD_CERTIFICATE", "SSLV3_ALERT_UNSUPPORTED_CERTIFICATE", "SSLV3_ALERT_CERTIFICATE_REVOKED",
    "SSLV3_ALERT_CERTIFICATE_EXPIRED", "SSLV3_ALERT_CERTIFICATE_UNKNOWN", "SSLV3_ALERT_ILLEGAL_PARAMETER",
    "TLSV1_ALERT_UNKNOWN_CA", "TLSV1_ALERT_ACCESS_DENIED", "TLSV1_ALERT_DECODE_ERROR", "TLSV1_ALERT_DECRYPT_ERROR",
    "TLSV1_ALERT_EXPORT_RESTRICTION", "TLSV1_ALERT_PROTOCOL_VERSION", "TLSV1_ALERT_INSUFFICIENT_SECURITY",
    "TLSV1_ALERT_INTERNAL_ERROR", "TLSV1_ALERT_INAPPROPRIATE_FALLBACK", "TLSV1_ALERT_USER_CANCELLED",
    "TLSV1_ALERT_NO_RENEGOTIATION", "TLSV13_ALERT_MISSING_EXTENSION", "TLSV1_UNSUPPORTED_EXTENSION",
    "TLSV1_CERTIFICATE_UNOBTAINABLE", "TLSV1_UNRECOGNIZED_NAME", "TLSV1_BAD_CERTIFICATE_STATUS_RESPONSE",
    "TLSV1_BAD_CERTIFICATE_HASH_VALUE", "TLSV1_ALERT_UNKNOWN_PSK_IDENTITY", "TLSV13_ALERT_CERTIFICATE_REQUIRED",
    "TLSV1_ALERT_NO_APPLICATION_PROTOCOL",
    "CERTIFICATE_VERIFY_FAILED", "WRONG_VERSION_NUMBER", "UNEXPECTED_EOF_WHILE_READING", "PACKET_LENGTH_TOO_LONG",
    "RECORD_LAYER_FAILURE", "NO_CERTIFICATE_OR_CRL_FOUND"))


def plain(text):
    """The characters of text as a str of the class str itself, or None when text is not a str. It calls no method of a
    subclass of str, so the text that a check reads is the text that a line prints."""
    return str.__str__(text) if issubclass(type(text), str) else None


def kind(failed):
    """The name of the class of an error, such as ConnectionRefusedError, when it is a name in KINDS. Else "an error". It
    calls no method of the error, of its class or of a subclass of str."""
    name = plain(CLASS_NAME.__get__(type(failed)))
    return name if name in KINDS else "an error"


def no_answer(failed):
    """What the line of no answer says of an error: its kind(), and for an ssl.SSLError its reason too, such as
    CERTIFICATE_VERIFY_FAILED, when the reason is in SSL_REASONS. Of a URLError, it reads the error that the URLError
    holds. It shows no other text of the error, so that no error text can put the token on the screen (#437). An
    ssl.SSLError of a CA store that cannot be loaded can have no reason, so its line names the kind only."""
    reason = None
    try:
        if issubclass(type(failed), urllib.error.URLError) and issubclass(type(failed.reason), BaseException):
            failed = failed.reason
        if issubclass(type(failed), ssl.SSLError):
            reason = plain(getattr(failed, "reason", None))
    except BaseException:
        # Only an error built by hand has a reason that raises as it is read. It can raise a SystemExit, a
        # KeyboardInterrupt or another BaseException, with the token in its text. The line then names its kind only.
        # A Ctrl-C that comes as the reason is read also ends here (#504), and the push still stops, with the line of
        # no answer.
        reason = None
    if reason in SSL_REASONS:
        return f"{kind(failed)} ({reason})"
    return kind(failed)


def no_answer_line(method, path, failed):
    """The one line of no answer: the call and what no_answer() says of the error. It holds no URL, token or value."""
    return f"{method} {path} got no answer from the instance: {no_answer(failed)}"


class Api:
    # The opener of all the calls of this process. send() builds it at the first call, as urlopen builds its own.
    opener = None

    def __init__(self, url, workspace, token):
        self.base = url.rstrip("/") + "/api"
        self.workspace = workspace
        self.token = token
        # The texts that a refused answer must not show: the token, and the value of a variable once it is read.
        self.hidden = [token]

    def hide(self, text):
        """The first SHOWN characters of the text, with each echo of a hidden text replaced by HIDDEN. An echo is in the
        forms of echoes(), with a letter or a hex digit in upper or lower case. That takes in the forms of json.dumps, of a
        JSON encoder that writes \\/ for a slash or \\u003c for <, of urllib.parse.quote and quote_plus, of html.escape,
        of bytes.hex and of each encoder of the base64 module. Each hidden text is also read in the forms of
        escaped_texts() (#684). Where neither echoes() nor read_both() matches, a token or a value of the rule of a key is
        also read in the forms of split_token_regex, split by a run of format characters or written as escapes (#620)."""
        secrets = sorted({secret for secret in self.hidden if secret}, key=len, reverse=True)
        if not secrets:
            return text[:SHOWN]
        split = split_pattern(secrets, text)
        # The hidden texts get every reading of echoes(), and the escaped texts the readings that escaped_texts() names.
        readers = {secret: (None, True) for secret in secrets}
        for secret in secrets:
            for form, plains in escaped_texts(secret, text).items():
                readers.setdefault(form, (plains, False))
        # NULS can match only a NUL. So for an answer with no NUL, the forms have nothing between their characters: the
        # pattern then matches the same texts and compiles in about half the time.
        nuls = NULS if "\x00" in text else ""
        # One pass, the longest text first, so that a text inside a longer one leaves no part of the longer one.
        pattern = compiled("|".join(echoes(form, nuls, *readers[form]) for form in sorted(readers, key=len, reverse=True)),
                           re.IGNORECASE)
        # Where the pattern matches nothing, each text with a backslash is read as hide() read it before #403 too.
        readings = [(reading, {}) for reading in (both_steps(secret, nuls) for secret in secrets) if reading]
        runs = Runs(text)
        shown, at = "", 0
        # A match is tried at each place in turn, as re.sub does, until SHOWN characters are shown. So an echo that starts
        # in them is taken out whole, and no match is tried in the rest of a long answer.
        while len(shown) < SHOWN and at < len(text):
            found = pattern.match(text, at)
            end = found.end() if found else max((read_both(reading, text, at, seen, runs) for reading, seen in readings),
                                                 default=-1)
            if end <= at and split is not None:
                found = split.match(text, at)
                end = found.end() if found else end
            if end > at:
                shown, at = shown + HIDDEN, end
            else:
                shown, at = shown + text[at], at + 1
        return shown[:SHOWN]

    def call(self, method, path, body=None):
        try:
            return self.send(method, path, body)
        except (http.client.HTTPException, ValueError) as failed:
            # An answer that is not HTTP (BadStatusLine), or an address that cannot be used: no scheme (ValueError), or a user
            # and a password with no port (InvalidURL). The text of these errors can hold the address with its user and
            # password, so the line names the kind of error only.
            raise ApiError(f"{method} {path} failed: WINDMILL_URL is not an address that this script can use, or the answer "
                           f"is not HTTP ({kind(failed)})") from None

    def send(self, method, path, body):
        if urllib.parse.urlsplit(self.base).scheme not in ("http", "https"):
            # Before urllib reads the address: with no scheme, its error names the first part, which can be the user.
            raise ValueError("the scheme of WINDMILL_URL is not http or https")
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.base + path, data=data, method=method, headers={
            "Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
        # The HTTPError of a refusal. Its body is read after the except blocks below (#536).
        refused = None
        # One opener for all the calls. With ProxyHandler({}) urllib reads no proxy address and no bypass list, so every
        # call goes direct. Each new opener also loads the CA certificates: about 14 ms on Linux, and on Windows a read of the certificate stores (#420). The
        # build is in the try, so a failed load gives the one line of no answer, and Api.opener stays unset for the next
        # call (#437).
        try:
            if Api.opener is None:
                Api.opener = new_opener()
            with Api.opener.open(request, timeout=60) as answer:
                text = answer.read().decode("utf-8")
        except urllib.error.HTTPError as error:
            refused = error
        except (urllib.error.URLError, OSError) as failed:
            # No answer: a refused connection, an unknown host, a timeout, or CA certificates that cannot be loaded. One
            # line, without the URL, the token or a value.
            raise ApiError(no_answer_line(method, path, failed)) from None
        if refused is not None:
            if 300 <= refused.code < 400:
                refused.close()
                # The new address is not printed: it can hold a user and a password.
                raise ApiError(f"{method} {path} answered {refused.code}, a redirect. push.py follows no redirect, so it sends "
                               "the token only to WINDMILL_URL") from None
            # A server can cut, close or stall after its status line, or send chunks that cannot be read. Then the read
            # of the body fails (#536). The read is outside the except block of the HTTPError, so the HTTPError is not the
            # context of an error of the read. The traceback of a Ctrl-C, a RuntimeError or a MemoryError in the read
            # would print that context, with the reason phrase. An OSError, or an HTTPException such as IncompleteRead,
            # gives the line of no answer. The close ends the connection at once: refused stays in this frame, and the
            # traceback of the HTTPError holds the frame, so only the collector of cycles would free them.
            try:
                refused_body = refused.read()
            except (OSError, http.client.HTTPException) as failed:
                raise ApiError(no_answer_line(method, path, failed)) from None
            finally:
                refused.close()
            # hide() cuts the text after it takes out the token and the value, so that a part of one cannot stay at the cut.
            shown = self.hide(refused_body.decode("utf-8", "replace"))
            raise ApiError(f"{method} {path} answered {refused.code}: {shown}") from None
        try:
            return json.loads(text)
        except ValueError:
            return text
        except RecursionError:
            # A 200 body that nests deeper than the parser's limit (a broken or hostile instance) is no answer that the push
            # can read: stop with one line that holds no part of the body (#123, PR 115).
            raise ApiError(f"{method} {path} answered with a body that nests too deep to read") from None

    def w(self, path):
        return f"/w/{self.workspace}{path}"


def resolve_inline(node, folder):
    """The flow with the text of each "!inline <file>" in its place. The file must be in the folder, with no path (SCRIPTS for a push)."""
    if isinstance(node, dict):
        return {k: resolve_inline(v, folder) for k, v in node.items()}
    if isinstance(node, list):
        return [resolve_inline(v, folder) for v in node]
    if isinstance(node, str) and node.startswith(INLINE):
        name = node[len(INLINE):]
        if Path(name).name != name:
            raise ApiError(f"{INLINE}{name} names a file outside the folder of the flow")
        return (folder / name).read_text(encoding="utf-8")
    return node


def built_flow(workflow_file):
    """(the name of the flow, the flow built by workflow_flow.py) for a workflow file (#148 part 6a). The file must pass
    components/workflow-spec/check_workflow.py first. The name is the file's `workflow` key with each - made _. The scripts
    of the flow are the ones of SCRIPTS (flows() puts them in)."""
    import importlib.util
    import io

    def load_module(name, path):
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    checker = load_module("check_workflow", HERE.parents[1] / "components" / "workflow-spec" / "check_workflow.py")
    out = io.StringIO()
    checker.main(["check_workflow.py", str(workflow_file)], out)
    verdict = json.loads(out.getvalue())
    if verdict.get("continue") is not True:
        raise ApiError("the workflow file is refused by check_workflow.py: " + "; ".join(verdict.get("reasons") or [verdict.get("status", "?")]))
    # The checker reads the file with its decode(), which takes UTF-8 with or without a BOM and UTF-16 (PowerShell 5 writes
    # that with a redirect). A file that it passed is read the same way here, not as plain UTF-8 (#123, PR 226).
    doc = json.loads(checker.decode(Path(workflow_file).read_bytes()))
    try:
        return doc["workflow"].replace("-", "_"), load_module("workflow_flow", HERE / "workflow_flow.py").build(doc)
    except ValueError as problem:
        raise ApiError(f"the workflow file cannot be built: {problem}") from None


def flows(workflow_file=None):
    """[(path, flow)] for each file of WORKFLOWS (#148 part 9), or for workflow_file alone when it is given. Each file is
    checked and built before the list is returned, so a file that is refused stops the push with its reason and nothing sent.
    So does a flow name that is not letters, digits and _ (it goes into the request path as it is, so a space, ?, / or .. must
    never reach a call), and two files that give one flow path (the second would update the first). Both refusals name the
    file or files. A flow is named from its file's `workflow` key. No hand flow is read."""
    files = [Path(workflow_file)] if workflow_file else sorted(WORKFLOWS.glob("*.json"))
    built, seen = [], {}
    for file in files:
        name, flow = built_flow(file)
        if re.fullmatch(r"[A-Za-z0-9_]+", name) is None:
            raise ApiError(f"the workflow file {file.name} gives the flow name {name!r} from its `workflow` key, which is not "
                           "only letters, digits and _ (a - counts as _)")
        if name in seen:
            raise ApiError(f"the workflow files {seen[name]} and {file.name} give one flow path, f/{FOLDER}/{name}")
        seen[name] = file.name
        built.append((f"f/{FOLDER}/{name}", flow))
    return [(path, resolve_inline(flow, SCRIPTS)) for path, flow in built]


def schedules():
    for schedule_file in sorted(TREE.glob("*.schedule.json")):
        name = schedule_file.name[: -len(".schedule.json")]
        yield f"f/{FOLDER}/{name}", json.loads(schedule_file.read_text(encoding="utf-8"))


def schedules_of(paths, out):
    """The schedules whose script_path is one of the flow paths of this push (#147 part 9b). Each other schedule gets one line
    and is not sent: with --workflow, a schedule of another flow would point Windmill at a flow that this push did not make."""
    for path, schedule in schedules():
        if schedule.get("script_path") in paths:
            yield path, schedule
        else:
            out.write(f"schedule {path} not pushed: its flow {schedule.get('script_path')} is not in this push\n")


def ensure_folder(api):
    if api.call("GET", api.w(f"/folders/exists/{FOLDER}")) is not True:
        api.call("POST", api.w("/folders/create"), {"name": FOLDER})


def push(api, dry_run, out, workflow_file=None):
    if dry_run:
        built = flows(workflow_file)
        for path, flow in built:
            out.write(f"flow     {path} ({len(json.dumps(flow))} bytes with its scripts)\n")
        for path, schedule in schedules_of({path for path, _ in built}, out):
            out.write(f"schedule {path} (new: enabled {bool(schedule.get('enabled'))})\n")
        return
    # Every flow is built before the first call to Windmill (#223): a workflow file that the checker or the builder refuses must
    # end the push with its message and no call, not after a folder was looked up or created.
    built = list(flows(workflow_file))
    ensure_folder(api)
    for path, flow in built:
        body = {"path": path, "summary": flow.get("summary", ""), "description": flow.get("description", ""),
                "value": flow["value"], "schema": flow.get("schema")}
        if api.call("GET", api.w(f"/flows/exists/{path}")) is True:
            api.call("POST", api.w(f"/flows/update/{path}"), body)
        else:
            api.call("POST", api.w("/flows/create"), body)
        out.write(f"flow     {path} pushed\n")
    for path, schedule in schedules_of({path for path, _ in built}, out):
        body = {k: v for k, v in schedule.items() if k != "enabled"}
        if api.call("GET", api.w(f"/schedules/exists/{path}")) is True:
            api.call("POST", api.w(f"/schedules/update/{path}"),
                     {k: v for k, v in body.items() if k not in ("script_path", "is_flow")})
            # A schedule that is already there keeps its switch (#49): a student may have switched it on in Windmill, and
            # a push must not turn it off again. The line says what the switch is now. The read only informs: the update is
            # already applied, so an error of the read shows "not read" and the push goes on to the next schedule.
            try:
                current = api.call("GET", api.w(f"/schedules/get/{path}"))
            except ApiError:
                current = None
            state = current.get("enabled") if isinstance(current, dict) else None
            shown = "not read" if not isinstance(state, bool) else str(state)
            out.write(f"schedule {path} pushed (enabled: {shown}, left as it is)\n")
        else:
            api.call("POST", api.w("/schedules/create"), {"path": path, **body, "enabled": False})
            api.call("POST", api.w(f"/schedules/setenabled/{path}"), {"enabled": bool(schedule.get("enabled"))})
            out.write(f"schedule {path} pushed (enabled: {bool(schedule.get('enabled'))})\n")
    time.sleep(3)


def normalised_parts(path):
    """The parts of a path between its slashes, casefolded, NFKC-normalised and stripped, with the empty parts left out.
    Other letter case, an added slash, a space or a newline, and the letters that NFKC makes plain, such as U+017F for s,
    U+212A or U+FF4B for k, give the parts of the plain path."""
    folded = unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", path).casefold())
    return [part.strip() for part in folded.split("/") if part.strip()]


def holds_a_key(path):
    """True for a path whose last part, so normalised, has the skeleton of a key name, as it is or with one EXTENSION left
    out. That takes in each key path in a near form, such as step-runner-key, Iite_mcp_token or lite_mcp_token.json, and a
    key name in another folder, such as u/admin/step_runner_key. A plural or a one-letter typo, such as step_runner_keys or
    step_runner_kay, stays plain: a rule for a plural or a one-letter typo would also refuse lite_mcp_tokens, and a rule
    for a one-letter typo would also refuse site_mcp_token."""
    parts = normalised_parts(path)
    if not parts:
        return False
    last = parts[-1]
    return skeleton(last) in KEY_NAMES or skeleton(EXTENSION.sub("", last)) in KEY_NAMES


def odd_last_part(path):
    """True for a path whose last part, so normalised, holds a backslash, a character outside ASCII, a control character
    or a % escape, or ends in a dot. NFKC and casefold keep some letters that look like plain ones, such as U+0131 for i,
    Cyrillic U+0435 for e and U+1D0B for k, and marks that are not seen, such as U+200B. A backslash or %2F can stand for a
    slash, and a NUL or a dot at the end is easy to miss. So such a part can be a key name in disguise. A lone %, a dot
    inside the part and the other printable ASCII characters are not refused."""
    parts = normalised_parts(path)
    last = parts[-1] if parts else ""
    return (not last.isascii() or "\\" in last or not last.isprintable() or last.endswith(".")
            or ESCAPE.search(last) is not None)


def set_variable(api, path, value_file, secret, out):
    if holds_a_key(path) and not secret:
        raise ApiError(f"{ascii(path)} is the name of a key, or close to one, so push it with --secret. Nothing was written")
    if odd_last_part(path) and not secret:
        raise ApiError(f"{ascii(path)} has a backslash, a character outside ASCII, a control character, a % escape or a dot at "
                       "the end in its last part, so push it with --secret. Nothing was written")
    # For a key or a token, utf-8-sig drops the BOM that Windows PowerShell 5.1 writes at the start of a file in UTF-8.
    # strip keeps U+FEFF. A file that is not UTF-8, such as one in UTF-16 from `>` of Windows PowerShell 5.1, gets one
    # line and no traceback (field-1's review of PR 589).
    try:
        value = Path(value_file).expanduser().read_text(encoding="utf-8-sig" if holds_a_key(path) else "utf-8").strip()
    except UnicodeDecodeError:
        raise ApiError(f"the value file of {ascii(path)} is not text in UTF-8. Nothing was written") from None
    except OSError:
        # A file that is missing, such as ~/.step-runner/key before the runner's first start, or a folder, or a file that this
        # user cannot read, gets one line and no traceback (#671). The line names the file, and no part of its value.
        raise ApiError(f"the value file {ascii(str(value_file))} of {ascii(path)} cannot be read: it is missing, is a folder, "
                       "or this user cannot read it. Nothing was written") from None
    if not value:
        raise ApiError(f"the value file of {path} is empty")
    if holds_a_key(path) and len(value.splitlines()) > 1:
        # A value file with a banner line and then the key would give a variable of two lines (#525). splitlines
        # splits at each line break of Python: LF, CR, CRLF, VT, FF, FS, GS, RS, NEL, U+2028 and U+2029.
        raise ApiError(f"the value file of {ascii(path)} holds a line break inside the value, and a key or a token is one "
                       "line. Nothing was written")
    if holds_a_key(path) and not KEY_SHAPE.fullmatch(value):
        # lite_call refuses such a token on every run, so a tab, a NUL, a zero-width space, "Bearer " in front or more
        # than 1,024 characters is refused here, before anything is written. The message names no part of the value.
        raise ApiError(f"the value of {ascii(path)} is not printable ASCII with no space, on one line, as a key or a token "
                       "must be. Nothing was written")
    api.hidden.append(value)
    ensure_folder(api)
    quoted = urllib.parse.quote(path, safe="/")
    if api.call("GET", api.w(f"/variables/exists/{quoted}")) is True:
        # decrypt_secret=false: the answer says whether the variable is a secret, without its value.
        current = api.call("GET", api.w(f"/variables/get/{quoted}?decrypt_secret=false"))
        stays_plain = isinstance(current, dict) and current.get("is_secret") is False
        if not secret and not stays_plain:
            raise ApiError(f"{path} is a secret in Windmill, or its kind is not known, so push it with --secret. Nothing was written")
        api.call("POST", api.w(f"/variables/update/{quoted}"), {"value": value, "is_secret": secret})
    else:
        api.call("POST", api.w("/variables/create"), {"path": path, "value": value, "is_secret": secret, "description": ""})
    out.write(f"variable {path} set (secret: {secret})\n")


def main(argv=None, out=sys.stdout):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    pp = sub.add_parser("push")
    pp.add_argument("--dry-run", action="store_true")
    pp.add_argument("--workflow", help="a workflow file: push only the flow built from it (default: each file of workflows/)")
    pp.add_argument("--print", action="store_true", dest="print_flow",
                    help="with --workflow: print the built flow as JSON and push nothing")
    pv = sub.add_parser("variable")
    pv.add_argument("path")
    pv.add_argument("--value-file", required=True)
    pv.add_argument("--secret", action="store_true")
    a = p.parse_args(argv)
    try:
        if a.command == "push" and a.print_flow:
            if not a.workflow:
                out.write("--print needs --workflow <file>\n")
                return 2
            out.write(json.dumps(built_flow(a.workflow)[1], indent=1) + "\n")
            return 0
        if a.command == "push" and a.dry_run:
            push(None, True, out, a.workflow)
            return 0
        missing = [n for n in ("WINDMILL_URL", "WINDMILL_WORKSPACE", "WINDMILL_TOKEN") if not os.environ.get(n)]
        if missing:
            out.write("set " + ", ".join(missing) + " first\n")
            return 2
        api = Api(os.environ["WINDMILL_URL"], os.environ["WINDMILL_WORKSPACE"], os.environ["WINDMILL_TOKEN"])
        if a.command == "push":
            push(api, False, out, a.workflow)
        else:
            set_variable(api, a.path, a.value_file, a.secret, out)
    except ApiError as problem:
        out.write(f"{problem}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
