"""The morning check as a LangGraph graph.

Each node calls the step runner (engines/step-runner) over HTTP, with the step names and the bodies of the n8n wiring
(engines/n8n/workflows/morning-check.json), in the same order. The graph holds no logic of its own: it passes the answer
of one step to the next, branches on the `continue` of a step, loops over the items a step listed, and stops the run
where the n8n wiring has a stop step. Every decision is in a step of the runner.

Run it from the root of the repository:

    python engines/langgraph/morning_check.py run --checkpoints <file> --thread <id> --lite-url <Lite's MCP address>
    python engines/langgraph/morning_check.py resume --checkpoints <file> --thread <id> --approval <file>
    python engines/langgraph/morning_check.py resume --checkpoints <file> --thread <id> --listen
"""

import argparse
import contextvars
import datetime
import errno
import functools
import http.client
import http.server
import io
import json
import os
import re
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, TypedDict

from langgraph.checkpoint.base import get_checkpoint_id
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

ROOT = Path(__file__).resolve().parents[2]
# The base of the link that names a wait (see resume_link). The request and the token are bound to the link. The
# approver's answer comes back through `resume --approval`, or through `resume --listen`, which takes the signer's POST
# on 127.0.0.1 at the link's port and path until the wait ends. The port is above 1023, so an account that is not root
# can listen on it.
RESUME_BASE = "http://127.0.0.1:5170/langgraph/morning-check/resume"
# The largest body `resume --listen` reads. A signed answer is a few kilobytes.
LISTEN_BODY_MAX = 65536
# The longest Authorization header the listener passes on, a quarter of the body cap: a longer one is refused (431) before
# the graph sees it.
LISTEN_AUTH_MAX = 16384
# How many answers of one wait may be refused by approval-check-resume (403). Each one resumes the graph and writes
# checkpoints, so past this number the listener answers 429 and runs nothing until the wait ends.
LISTEN_REFUSED_MAX = 10
# How long the listener reads one request, its head and its body, as one deadline for the whole request, not a
# timeout of each read; the deadline ends at wait_until at the latest (see AnswerHandler).
LISTEN_REQUEST_SECONDS = 10.0
# What the listener still reads and drops of a request it refused before its body, at most, and for how long (see
# AnswerHandler.refuse).
LISTEN_DRAIN_MAX = 1 << 20
LISTEN_DRAIN_SECONDS = 2.0
# True only in the context of the call with no token that `listen` makes at wait_until: wait_for_approval then takes
# the end of the wait from the listener's read of the wall clock and does not read it again, so a step back of the
# clock between the two reads cannot send the night back to the wait (#544, #559). It is a value of that one call, not
# of the process: another listener in the same process (its own thread, so its own context) reads False. It is not in
# the call's config, so no checkpoint holds it. Nothing an answer holds sets it, so no POST and no approval file can
# end a wait early.
LISTENER_WAKE = contextvars.ContextVar("listener_wake", default=False)
# The word of a body refused for its size: the `refused` of the step runner's 413 (GW29 of #243), and the `outcome` of the
# answer that interpreter.py's measured gives for a body it does not send (GW2 of #212).
TOO_LARGE = "body_too_large"


def no_check(answer):
    """True for an answer of approval-check-resume that is no check that ran (GW28 of #212, GW29 of #243): the runner's 413,
    which carries `refused`, and measured's answer, which has the outcome and no output. Any other answer with no output (a
    401, a 429, a 504, a dropped call) is a check of its call, and decide gets null for it."""
    return isinstance(answer, dict) and (answer.get("refused") == TOO_LARGE
                                         or (answer.get("outcome") == TOO_LARGE and not isinstance(answer.get("output"), dict)))


class StepStopped(Exception):
    """A step answered a stop where the n8n wiring has a stop step. The run fails, and its checkpoint stays."""


class CheckpointRefused(Exception):
    """The checkpoint file or its folder is open to other accounts, or cannot be made private. main prints it as one `stopped`
    line, before SQLite opens the file."""


# The two report write calls are tried 3 times, 2 seconds apart, as n8n's retryOnFail, maxTries 3, waitBetweenTries 2000
# on "Write report" and "Write fix results". Only the write call is tried again, and only when it dropped: an answer,
# even a refusal, is never retried, and the ledger calls of the node are made once.
WRITE_TRIES, WRITE_WAIT_SECONDS = 3, 2.0


class RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Follows no redirect (301, 302, 303, 307, 308): the redirect comes back as an HTTPError with its own code, and
    nothing is sent to the address it names. urllib keeps a request's headers on a redirect, so a followed one would
    carry the runner key or the Lite token to that address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# The opener of the runner and Lite calls: urlopen's default handlers with RefuseRedirects in the place of the redirect
# handler, and an empty ProxyHandler so that the key and the token go to the address given and never to a proxy from the
# environment or the system. Every address goes direct, with no check of the host, because the lab runs on one computer
# (#485).
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), RefuseRedirects())

# The text of mc_common.STATUS_NOT_TEXT. This engine does not import mc_common: the runner's steps are the only
# morning-check code it calls.
STATUS_NOT_TEXT = "a status that is not text"

JSON_KINDS = {list: "array", str: "string", int: "number", float: "number", bool: "boolean", type(None): "null"}


def not_an_object(what, answer):
    """The text of an answer that is JSON but not an object: it names the kind and never repeats the answer."""
    return f"{what} is a JSON {JSON_KINDS.get(type(answer), 'value')}, not an object"


# The Unicode categories that one_line writes as escapes, the set of Windmill's lite_call.py: controls (Cc), format
# characters such as U+202E, which turns the text after it around (Cf), surrogates (Cs), private use (Co), unassigned
# (Cn), and the line and paragraph separators (Zl, Zp). Some characters of other categories also show as nothing, such
# as U+3164 (Lo), U+FE0F (Mn) and U+2800 (So), and they stay as they are.
HIDDEN_CATEGORIES = ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp")


# The finder of a token split by a run of format characters or written as escapes: the functions of
# engines/morning-check/mc_common.py from format_characters to split_token_regex, as they are there (#620). This engine
# does not import mc_common, so test_token_shape.py checks that both give the same pattern.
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
    of a run and of a character written twice would need its own look-behind distance in inside_a_unit, and this copy has
    no search of the text with one level undone as hidden_token of mc_common.py has. A match is the span from the first character to the
    last, so the text around it stays, and the span is hidden as it was written. The search runs with re.IGNORECASE. Mirrors split_token_regex() of mc_common.py."""
    run = "(?:" + format_run_unit() + ")*"
    chains = [run.join("(?:" + "|".join(ways(c, i == 0)) + ")" for i, c in enumerate(token)) for ways in (unicode_ways, percent_ways)]
    return re.escape(token) + "|" + "|".join(chains)


def json_forms(c):
    """The ways in which a JSON string can write the character c of the token, as Windmill's lite_call.py has them: as it
    is, but \\" for a quote and \\\\ for a backslash, also \\/ for a slash, and \\uXXXX of c in either letter case."""
    forms = {f"\\u{ord(x):04x}" for x in (c.lower(), c.upper())}
    forms.add({'"': '\\"', "\\": "\\\\"}.get(c, c))
    if c == "/":
        forms.add("\\/")
    return forms


def percent_forms(c):
    """The ways in which %-encoding can write the character c of the token: %XX of its UTF-8 bytes, and c as it is when c
    is not a percent sign (an encoder leaves the characters it takes as safe as they are)."""
    return {"".join(f"%{b:02x}" for b in c.encode("utf-8"))} | ({c} if c != "%" else set())


def json_twice_forms(c):
    """The ways in which JSON inside a JSON string writes the character c of the token: each of json_forms written again
    as JSON writes it, so \\\\/ for a slash and \\\\uXXXX of c in either letter case."""
    return {json.dumps(f)[1:-1] for f in json_forms(c)}


def percent_twice_forms(c):
    """The ways in which %-encoding applied twice writes the character c of the token: each of percent_forms with its
    percent signs encoded again, so %25XX of its UTF-8 bytes, and c as it is when c is not a percent sign."""
    return {f.replace("%", "%25") for f in percent_forms(c)}


def token_pattern(token):
    """The pattern that finds the token in a text that Lite wrote (#525, #620). First split_token_regex, the finder of
    mc_common.py: the token as it is, and the token with a run of format characters (Unicode category Cf: raw, as \\uXXXX,
    \\UXXXXXXXX, a pair of JSON surrogates or %XX bytes) between any two of its characters and each character as it is,
    as \\uXXXX or \\UXXXXXXXX or as %XX, in the letter cases of the character. Then the forms of this engine that
    split_token_regex does not have: JSON (json_forms, with \\/ for a slash and \\" and \\\\), JSON inside a JSON
    string (json_twice_forms), %-encoding (percent_forms) and %-encoding applied twice (percent_twice_forms), each with
    no run between the characters. The search runs with re.IGNORECASE. In each form no way to write one character is the
    start of another way of the same character, so at most one way fits at each place, and no split match starts inside
    the written form of a format character, so a search that fails takes time in step with the text; the forms applied
    twice are patterns of their own for that, since %25, the way of a percent sign, is the start of %2525. repr writes a
    token of LITE_TOKEN_SHAPE as it is. Not found: a text that mixes the families (a JSON escape and a %XX in one echo,
    or an escape applied once and one applied twice), a run of format characters inside a form of this engine only, an
    escape applied three times or more, a part of the token (an echo cut short), a split token whose first characters
    stand inside the written form of a format character, and any other encoding (base64 writes each character by the
    bytes around it, so no pattern of the token's own characters finds it)."""
    forms = ["".join("(?:" + "|".join(map(re.escape, sorted(spell(c)))) + ")" for c in token)
             for spell in (json_forms, percent_forms, json_twice_forms, percent_twice_forms)]
    return "|".join([split_token_regex(token)] + forms)


def one_line(text, limit, token=""):
    """The text on one line of at most `limit` characters, counted after the escapes, so text that Lite or the runner
    gives cannot break a line, turn the text around, hide a part of it or show Lite's token. First the token, when it is
    not empty, becomes [hidden] in any letter case (before the cut, so a token that the cut would split is still found
    whole), then the text is cut to its first `limit` characters, then each character of HIDDEN_CATEGORIES is written as
    a visible escape (\\u202e, or \\U000e0001 past U+FFFF). An escape that would pass the limit is left out whole, so the
    text never ends in a part of one; a backslash that the text itself holds is text and is kept as it is.
    The token is looked for in the text as it comes, before any escape, in each form of token_pattern."""
    text = str(text)
    if token:
        text = re.sub(token_pattern(token), "[hidden]", text, flags=re.IGNORECASE)
    kept, size = [], 0
    for c in text[:limit]:
        piece = ((f"\\u{ord(c):04x}" if ord(c) < 0x10000 else f"\\U{ord(c):08x}")
                 if unicodedata.category(c) in HIDDEN_CATEGORIES else c)
        if size + len(piece) > limit:
            break
        kept.append(piece)
        size += len(piece)
    return "".join(kept)


# What step_stop_line gives for a stop that names no cause at all.
NO_STOP_LINE = "the step stopped and gave no line that says why"


def step_stop_line(answer):
    """The line that says why a step stopped, from the runner's answer (#702): the step's own line first, then the
    runner's. A step that stops writes its line in the messages of its output (mc_common.main), so a stop such as a
    config file that is not there (claude_cli.ConfigFileMissing) names its path there, with no runner `error`. A step
    that wrote no JSON object leaves its line on stderr, which the runner gives back as stderr_tail: its last line that is
    not blank. Then the runner's `error`, and with none of the three a fixed text, never None."""
    if not isinstance(answer, dict):
        return NO_STOP_LINE
    output = answer.get("output")
    said = output.get("messages") if isinstance(output, dict) else None
    lines = [m for m in said if isinstance(m, str) and m.strip()] if isinstance(said, list) else []
    if lines:
        return "; ".join(lines)
    tail = answer.get("stderr_tail")
    lines = [line for line in tail.splitlines() if line.strip()] if isinstance(tail, str) else []
    if lines:
        return lines[-1]
    error = answer.get("error")
    if isinstance(error, str) and error.strip():
        return error
    return NO_STOP_LINE


# The escapes that one_line writes, as mc_common.ESCAPE finds them.
ESCAPE = re.compile(r"\\u[0-9a-f]{4}|\\U[0-9a-f]{8}")


def cut_whole_escapes(text, limit):
    """The first `limit` characters of a text whose escapes one_line already wrote, or fewer: an escape that the cut would
    split is left out whole, so a second cut never ends in a part of one (a port of mc_common.cut_whole_escapes, #378)."""
    text = str(text)
    for m in ESCAPE.finditer(text, 0, limit + 10):
        if m.start() < limit < m.end():
            return text[:m.start()]
    return text[:limit]


class State(TypedDict, total=False):
    request: dict
    window: dict
    settings: dict
    start: dict
    servers: list
    build: dict
    investigations: list
    variants_checks: dict
    approvals: dict
    history: dict
    report: dict
    finish: dict
    answer: dict
    resume_check: dict
    call_check: dict
    decide: dict
    fix_tests: list
    fixes: dict
    reopen: bool
    ran_out: bool


class KeyFileUnread(Exception):
    """The runner's key file was not read. The line names the error's type only: the error's own text holds the path
    with the home folder put in (under sudo, root's) or bytes of the file. It names --key-file as given only when the
    value holds /, \\ or ~, as a path does: a key pasted where the path belongs is not shown."""

    def __init__(self, key_file, error):
        given = key_file if any(c in key_file for c in "/\\~") else "(not shown: it holds no /, \\ or ~)"
        super().__init__(f"Not run: the key file of --key-file {given} was not read ({type(error).__name__}); give "
                         f"--key-file the full path of the runner's key file (~ is the home folder of the account that "
                         f"runs this, which is root's under sudo)")


class Runner:
    """POSTs a body to /steps/<name> of the step runner and returns its answer, refusals included, as n8n's
    "Never Error" does. Each wait is the step's timeout_seconds plus 30 seconds. A call that drops before the runner
    answers (refused, cut, or timed out) is an `error` answer too, as n8n's "On Error: continue" makes it one, so the
    wiring takes the way of a failed step; `tries` tries a dropped call again, WRITE_WAIT_SECONDS apart."""

    def __init__(self, url, key_file, steps_file):
        self.url = url.rstrip("/")
        # Path.expanduser raises RuntimeError for a ~name whose account does not exist.
        try:
            self.key = Path(key_file).expanduser().read_text(encoding="utf-8-sig").strip()
        except (OSError, RuntimeError, UnicodeError) as e:
            raise KeyFileUnread(key_file, e) from None
        # The key goes in a header: http.client raises on the first step for a character it cannot send (a BOM left
        # in, a line break inside), with the key in the error's text. A key that is not printable ASCII with no space
        # (or is empty) is refused here, before any step, as a key file that was not read.
        if not self.key or any(not "!" <= c <= "~" for c in self.key):
            raise KeyFileUnread(key_file, ValueError())
        steps = json.loads(Path(steps_file).read_text(encoding="utf-8"))["steps"]
        self.waits = {s["name"]: s.get("timeout_seconds", 30) + 30 for s in steps}

    def __call__(self, name, body, tries=1):
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(f"{self.url}/steps/{name}", data=data, method="POST",
                                     headers={"Content-Type": "application/json", "X-Step-Runner-Key": self.key})
        for attempt in range(1, tries + 1):
            try:
                with OPENER.open(req, timeout=self.waits.get(name, 60)) as resp:
                    answer = json.loads(resp.read().decode("utf-8"))
                if isinstance(answer, dict):
                    return answer
                return {"status": "error", "continue": False, "error": not_an_object("the runner's answer", answer)}
            except urllib.error.HTTPError as e:
                if 300 <= e.code < 400:
                    return {"status": "error", "continue": False,
                            "error": f"runner answered {e.code}, a redirect, which is not followed"}
                try:
                    answer = json.loads(e.read().decode("utf-8"))
                    if isinstance(answer, dict):
                        return answer
                    return {"status": "error", "continue": False,
                            "error": not_an_object(f"runner answered {e.code}, and its body", answer)}
                except (ValueError, RecursionError):
                    return {"status": "error", "continue": False, "error": f"runner answered {e.code}"}
                except (OSError, http.client.HTTPException) as cut:
                    # The runner's 413 refuses a body over its max_body_bytes before reading it, and on Windows the
                    # reset of the unread body can cut the answer's own body: the status alone then names the cause, and
                    # the answer carries the 413's `refused` (GW29 of #243), which the cut body did not bring.
                    why = f" (a body of {len(data)} bytes is over its max_body_bytes)" if e.code == 413 else ""
                    return {"status": "error", "continue": False, **({"refused": TOO_LARGE} if e.code == 413 else {}),
                            "error": f"runner answered {e.code}{why}, its body could not be read: {type(cut).__name__}"}
            except (OSError, http.client.HTTPException) as e:
                dropped = f"{name}: no answer from the runner after {attempt} tries: {type(e).__name__}"
            except (ValueError, RecursionError) as e:
                return {"status": "error", "continue": False, "error": f"the runner's answer is not JSON: {type(e).__name__}"}
            if attempt < tries:
                time.sleep(WRITE_WAIT_SECONDS)
        return {"status": "error", "continue": False, "error": dropped}


class LiteReplay:
    """Lite's MCP answers read from a file: {"<tool>": answer} or {"<tool>": {"<server>": answer}}.
    The file holds no as_of, so the engine cannot tell an old recording from the night's own (the replay server of
    engines/lite-replay refuses a call that asks for another window, wrong_window). Three checks catch what the file can
    show, each an `error` answer of that call: an answer that names its `hours_back` must name the one the call asked
    for; a call for one server whose tool has a map of servers and no entry for that server is an error, never the whole
    map (a map is a dict with none of OWN_ANSWER_KEYS and a key that is a server of the file's own list_servers, by its
    server name or display name; a file with no list_servers rows has the kinds of the values decide, and a dict with
    no listed key still is one when the kinds say so and one of its objects has a non-null `server` that is not the
    call's, #86); and a tool's one answer is given to every call of that tool, so an answer that names a `server` text other than the
    call's is an error too, not the rows of one server filed under another (#58). The name is compared as the
    morning check compares server names (controls.name_key: no spaces at the ends, case folded), and the call's server
    has two names: its server name and its display name from the file's own list_servers, because Lite writes `server`
    of get_server_config and get_query_store_health from the display name when the server has one. An answer of
    get_collector_schedules names its server in `server_name`, which is read when the answer has no `server`. A null
    `server`, a fleet answer, a status answer with no `server` or `server_name` and a call with no server go on."""

    # The keys of an answer that is one server's own, or the fleet's: a dict with one of them is not a map of servers.
    OWN_ANSWER_KEYS = ("status", "server", "server_name", "servers", "hours_back")

    def __init__(self, path):
        self.answers = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(self.answers, dict):
            # One `stopped` line from the CLI, not an AttributeError at the first call (#86).
            raise ValueError("the replay file is not a JSON object")
        # server_name -> display_name from the file's own list_servers; none when it has no list_servers or its `servers`
        # is not a list (the server name is then the only name).
        self.display = {}
        listed = self.answers.get("list_servers")
        servers = listed.get("servers") if isinstance(listed, dict) else None
        for row in servers if isinstance(servers, list) else ():
            if isinstance(row, dict) and isinstance(row.get("server_name"), str):
                self.display[row["server_name"]] = row.get("display_name")
        # The names of the listed servers as name_key reads them, for is_map.
        self.listed = {self.name_key(n) for pair in self.display.items() for n in pair} - {None}

    @staticmethod
    def name_key(name):
        """controls.name_key of engines/morning-check: the name with no spaces at the ends and case folded, None for a
        name that is not text or is blank (copied, not imported: this engine imports no code of that one)."""
        return name.strip().casefold() if isinstance(name, str) and name.strip() else None

    def is_map(self, a):
        """A dict with none of OWN_ANSWER_KEYS and a key that is a server of the file's own list_servers, the server
        name or the display name compared with name_key (#86): the keys say it, not the kinds of the values, so a map
        with a tie, a minority of objects, lists or a text for values is a map, and a one-server answer such as
        {"summary": {...}, "totals": {...}} or {"data": {...}} is not. A file with no list_servers rows has no server
        to match, and there the kinds decide: the values are all objects or null, or the objects outnumber all the other
        values together, null not counted (a recorded result can be a text or a list beside the objects)."""
        if not a or any(k in a for k in self.OWN_ANSWER_KEYS):
            return False
        if self.listed:
            return any(self.name_key(k) in self.listed for k in a)
        objects = sum(isinstance(v, dict) for v in a.values())
        others = sum(not (isinstance(v, dict) or v is None) for v in a.values())
        return others == 0 or objects > others

    def holds_other(self, a, server):
        """The second test of a map, for a file with list_servers rows: a dict that the key rule reads as no map (no key
        is a listed server) but the kinds rule reads as a map, and one of whose objects has a `server` (its `server_name`,
        when it has no `server`) that is not null and not the call's, is a map of servers that lacks the call's server, not
        the call's own answer (#86). That value counts whatever it is: another server's name, a blank text, a number or a
        list (name_key reads none of those as the call's name). Main refused such a dict, and the whole dict would put the
        rows of the other servers under this one. An object with no such key, or with the call's name, or null, does not
        count, so {"data": {"rows": []}} stays an answer of one server."""
        if not self.listed or any(k in a for k in self.OWN_ANSWER_KEYS):
            return False
        objects = sum(isinstance(v, dict) for v in a.values())
        others = sum(not (isinstance(v, dict) or v is None) for v in a.values())
        if not (others == 0 or objects > others):
            return False
        own = {self.name_key(server), self.name_key(self.display.get(server))} - {None}
        for v in a.values():
            if isinstance(v, dict):
                named = v.get("server") if "server" in v else v.get("server_name")
                if named is not None and self.name_key(named) not in own:
                    return True
        return False

    def __call__(self, tool, args):
        a = self.answers.get(tool, {"status": "error", "message": f"no replay answer for {tool}"})
        server = args.get("server_name")
        if isinstance(a, dict) and server in a:
            a = a[server]
        elif isinstance(a, dict) and isinstance(server, str) and (self.is_map(a) or self.holds_other(a, server)):
            return {"status": "error", "message": f"no replay answer for {tool} for server {server}"}
        named = None
        if isinstance(a, dict):
            named = a.get("server") if "server" in a else a.get("server_name")
        if isinstance(server, str) and named is not None:
            own = {self.name_key(server), self.name_key(self.display.get(server))} - {None}
            if self.name_key(named) not in own:
                return {"status": "error", "message": f"the replay answer of {tool} is for server {named!r}, not the "
                                                      f"{server!r} that the call asked for"}
        asked = args.get("hours_back")
        if isinstance(a, dict) and "hours_back" in a and asked is not None and a["hours_back"] != asked:
            return {"status": "error", "message": f"the replay answer of {tool} holds a window of hours_back "
                                                  f"{a['hours_back']}, not the {asked} that the call asked for"}
        return a


# What the Lite token may be: printable ASCII with no space, quote, apostrophe or backslash, on one line. It is the same
# class as TOKEN_SHAPE of engines/step-runner/agents/claude_cli.py, and tests/test_token_shape.py requires the two
# rules to be the same. The HTTP client refuses a header with a bare line break, but sends
# a folded line, a tab or a leading space as they are, and a Lite that echoes such a header in another form (escaped,
# white space closed up) gives back a text where one_line does not find the token. repr and JSON write a quote, an
# apostrophe and a backslash as escapes, so a token with none of them is written by repr as it is. The token is checked
# as it is read, with no strip: a space around it is refused, not cut. An empty token is not checked: with no
# LITE_MCP_TOKEN set, the calls carry "Bearer " with nothing after it.
# The rule takes 1,024 characters at most (#547): a longer token is refused with LITE_TOKEN_REFUSED before any
# request, and fullmatch gives up at the character past the cap, so a token of any length is refused fast. TOKEN_SHAPE
# of claude_cli has the same cap.
LITE_TOKEN_SHAPE = re.compile(r"[\x21\x23-\x26\x28-\x5b\x5d-\x7e]{1,1024}")
LITE_TOKEN_REFUSED = ("Not run: LITE_MCP_TOKEN is not printable ASCII with no space, quote, apostrophe or backslash on "
                      "one line")


def lite_token_refused(token):
    """LITE_TOKEN_REFUSED for a token that is not empty and not of LITE_TOKEN_SHAPE (fullmatch, so also for one
    over 1,024 characters), else None. The line
    holds no part of the token."""
    return LITE_TOKEN_REFUSED if token and not LITE_TOKEN_SHAPE.fullmatch(token) else None


WALK_DEPTH, WALK_SIZE = 32, 10000
TEXT_TOO_BIG = "[a text nested more than 32 levels deep or holding more than 10000 values: not shown]"


def token_walked(value, token):
    """The str of a text of Lite's that is not a string (an object, a list, a number, None), with Lite's token hidden in
    each string of it first (#525). str writes each string inside with repr, which doubles the backslash of a JSON
    escape, so token_pattern would not find the token in the str. Each string, the keys of an object too, gets [hidden]
    for each form of token_pattern in any letter case; bytes are read as Latin-1 and hidden the same way; objects, lists
    and tuples are built again of their walked items; an integer, a float, True, False and None stay as they are (one_line
    looks for the token in the str again); any other value becomes [not shown]. Two keys that hide to one text keep one
    key, with the later value. The top value is level 0 and each item or key is one level below its container: a value
    past level WALK_DEPTH, or more than WALK_SIZE values in all (keys counted), gives TEXT_TOO_BIG, which holds no part
    of the text. The depth bound keeps the recursion far below the recursion limit of Python, and a RecursionError in
    the walk gives TEXT_TOO_BIG too."""
    pattern = re.compile(token_pattern(token), re.IGNORECASE) if token else None
    seen = 0

    def walk(node, depth):
        nonlocal seen
        seen += 1
        if seen > WALK_SIZE or depth > WALK_DEPTH:
            raise OverflowError
        if isinstance(node, (bytes, bytearray)):
            node = bytes(node).decode("latin-1")
        if isinstance(node, str):
            return pattern.sub("[hidden]", node) if pattern else node
        if isinstance(node, dict):
            return {walk(k, depth + 1): walk(v, depth + 1) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(item, depth + 1) for item in node]
        if isinstance(node, tuple):
            return tuple(walk(item, depth + 1) for item in node)
        return node if node is None or isinstance(node, (bool, int, float)) else "[not shown]"

    try:
        return str(walk(value, 0))
    except (OverflowError, RecursionError):
        return TEXT_TOO_BIG


# The most bytes of one Lite answer the engine reads. The largest page of the recorded nights in engines/lite-replay is
# under 200 KB, so 8 MiB is far above a page that Lite gives.
LITE_ANSWER_MAX_BYTES = 8 * 1024 * 1024


class LiteMCP:
    """Lite's tools over MCP: one JSON-RPC tools/call POST to the Streamable HTTP address with a bearer token, read as a JSON
    answer or as the first data line of an event stream. It gives back the tool's text parsed as JSON, which is what the
    replay file gives and what the morning-check steps read, and a failed call as {"status": "error", "message": ...}, as a
    replay file without the answer."""

    def __init__(self, url, token):
        self.url, self.token = url, token

    def __call__(self, tool, args):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": tool, "arguments": args}}).encode("utf-8")
        headers = {"Authorization": "Bearer " + self.token, "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        try:
            with OPENER.open(urllib.request.Request(self.url, body, headers), timeout=60) as resp:
                # One byte past the cap is read, so an answer over it is told from one that ends at it. The engine is a
                # long-running process and no step kill reaches this read, so the answer's size is bounded here.
                # In blocks of 64 KiB: one read(n) of a chunked answer makes a bytes object for each chunk before it joins
                # them, so a Lite that sends 2 byte chunks costs far more memory than the cap.
                blocks, got = [], 0
                while got <= LITE_ANSWER_MAX_BYTES:
                    block = resp.read(min(65536, LITE_ANSWER_MAX_BYTES + 1 - got))
                    if not block:
                        break
                    blocks.append(block)
                    got += len(block)
                raw = b"".join(blocks)
            if len(raw) > LITE_ANSWER_MAX_BYTES:
                return {"status": "error", "message": f"Lite's answer to {tool} is over {LITE_ANSWER_MAX_BYTES} bytes"}
            # read() with no size raises IncompleteRead for a body shorter than its Content-Length, and read(size) does
            # not: the bytes still owed are left in `length`, so the same error is raised here.
            if getattr(resp, "length", None):
                raise http.client.IncompleteRead(raw, resp.length)
            text = raw.decode("utf-8")
        except urllib.error.HTTPError as e:
            return {"status": "error", "message": f"Lite answered {e.code} to {tool}"}
        except (OSError, ValueError, http.client.HTTPException) as e:
            return {"status": "error", "message": f"Lite did not answer {tool}: {type(e).__name__}"}
        data = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
        try:
            doc = json.loads(data[0] if data else text)
        except (ValueError, RecursionError):
            return {"status": "error", "message": f"Lite's answer to {tool} is not JSON"}
        if not isinstance(doc, dict):
            return {"status": "error", "message": not_an_object(f"Lite's answer to {tool}", doc)}
        result = doc.get("result")
        if not isinstance(result, dict):
            # Of a JSON-RPC error object only its code, when it is an integer that fits in 32 bits, and at most 200
            # characters of its message, counted after the escapes, with Lite's token hidden first, on one line, are kept.
            err = doc.get("error") if isinstance(doc.get("error"), dict) else {}
            code, said = err.get("code"), err.get("message")
            parts = ([f"code {code}"] if isinstance(code, int) and not isinstance(code, bool) and -2**31 <= code < 2**31
                     else [])
            parts += [one_line(said, 200, self.token)] if isinstance(said, str) else []
            detail = f": {', '.join(parts)}" if parts else ""
            return {"status": "error", "message": f"Lite refused the call of {tool}{detail}"}
        content = result.get("content")
        if not isinstance(content, list):
            return {"status": "error", "message": f"the content in the result of {tool} is not a list"}
        texts = [b.get("text") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        if result.get("isError") is True or not texts or not isinstance(texts[0], str):
            first = texts[0] if texts else f"{tool} gave no text"
            shown = first if isinstance(first, str) else token_walked(first, self.token)
            return {"status": "error", "message": one_line(shown, 300, self.token)}
        try:
            return json.loads(texts[0])
        except (ValueError, RecursionError):
            return {"status": "error", "message": f"the text of {tool} is not JSON"}


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def out(answer):
    """The step's own JSON, as n8n's `$json.output ?? $json`."""
    return answer.get("output") if isinstance(answer.get("output"), dict) else answer


def without(answer, key):
    """The answer with one key dropped from its output, as the Set steps "Record, checked" and "Record, not checked"."""
    if isinstance(answer.get("output"), dict):
        return {**answer, "output": {k: v for k, v in answer["output"].items() if k != key}}
    return answer


def resume_link(base, thread_id):
    """The link that names the wait of a thread: the base, then the thread id as the last path part. The approval file
    and the approver's token carry it (build_approvals refuses a link that is not http or https), and the fixes write
    compares it with the approval file as text, so `run` and `resume` must be given the same base. A link that urlsplit
    does not give back as it is (a tab, CR or LF, which urlsplit drops; an empty ? or #, which geturl drops; a host
    urlsplit refuses) is refused, so the link the listener and link_refused read is the text the fixes write
    compares."""
    if not isinstance(base, str) or not base.startswith(("http://", "https://")):
        raise ValueError("--resume-url must be an http or https link")
    link = f"{base.rstrip('/')}/{thread_id}"
    try:
        same = urllib.parse.urlsplit(link).geturl() == link
    except ValueError:
        same = False
    if not same:
        raise ValueError("--resume-url must give a link that reads the same once split: no tab, CR or LF (a base read "
                         "from a file with Windows line ends keeps its CR), no empty ? or #, and a host urlsplit takes")
    return link


def night_link(interrupts):
    """The night's link: the resume_url of the first request in the wait's interrupt that has one, else the interrupt's
    own resume_url, else None. build_approvals puts its link in each request, the approval file and the approver's token
    (`aud`), so the signer posts there and the fixes write compares it. The interrupt's own link is the one of the
    process that ran wait_for_approval, which differs when a run that stopped between the two (the report write) is
    picked up with another base."""
    waits = [i for i in interrupts if isinstance(i, dict)]
    for i in waits:
        for r in i.get("requests") if isinstance(i.get("requests"), list) else []:
            link = r.get("request").get("resume_url") if isinstance(r, dict) and isinstance(r.get("request"), dict) else None
            if isinstance(link, str) and link:
                return link
    return next((i["resume_url"] for i in waits if isinstance(i.get("resume_url"), str) and i["resume_url"]), None)


def link_refused(link, interrupts, thread_id, command="resume"):
    """Why a resume (or a pick-up past the wait, `command` run) with the link of --resume-url (split) would not reach the
    night's wait or its fixes write, or None: the signer posts to the night's link and the fixes write refuses any
    other, so the link must be that one. The line shows the night's base (its link without the thread), the value to
    give --resume-url. The links are compared as text, as the fixes write compares them."""
    night = night_link(interrupts)
    if night is None or night == link.geturl():
        return None
    base = night[:-len(thread_id) - 1] if night.endswith(f"/{thread_id}") else night.rsplit("/", 1)[0]
    return (f"--resume-url gives the link {link.geturl()}, but the night's requests carry {night}: give {command} the "
            f"base that run had, --resume-url {base}")


def listen_refused(link, port, interrupts, thread_id):
    """Why `resume --listen` does not bind for the wait's link (split, with its port), or None: the link must be the
    night's (link_refused), and its port one the signer can post to."""
    stop = link_refused(link, interrupts, thread_id)
    if stop:
        return stop
    if port == 0:
        return "cannot listen on 127.0.0.1:0, the port of --resume-url: the signer cannot post to port 0"
    return None


def bind_refused(link, port, error):
    """The one line of a listener bind that failed, naming the setting and the port. On Linux only root may listen on a
    port under 1024, so a PermissionError there names root."""
    why = type(error).__name__
    if isinstance(error, PermissionError) and port < 1024:
        why += (": on Linux only root may listen on a port under 1024, so run this resume --listen as root there, with "
                "--key-file as a full path (under sudo, ~ is root's home folder), and give the next night's run and "
                "resume a --resume-url with a port of 1024 or more")
    given = "" if link.port is not None else " (80: the link gives no port)"
    return f"cannot listen on 127.0.0.1:{port}, the port of --resume-url{given}: {why}"


def parse_end(wait_until):
    """The end of the wait as an aware time, or None when build_approvals gave none that can be read."""
    try:
        end = datetime.datetime.fromisoformat(wait_until.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return end if end.tzinfo is not None else None


def wait_ran_out(wait_until):
    """True at or after the end of the wait. A wait with no end that can be read never runs out."""
    end = parse_end(wait_until)
    return end is not None and datetime.datetime.now(datetime.timezone.utc) >= end


def verified(check):
    """Only an answer that approval-check-resume verified ends the wait with a token."""
    return check.get("continue") is True and out(check).get("resume") is True


def answer_authorization(answer):
    """The Authorization value that decide gets for an answer, read as approval-check-resume reads the answer's one token
    (answer_token of components/approval-gate/approval_gate.py): the header when the answer has one, since with a header
    a token in the body must be that same token or the answer is refused; with no header, `Bearer ` and the token in the
    body, as Windmill builds it. So decide reads the token that check-resume verified, and only that one. The value
    reaches decide only when check-resume verified the answer; for any other answer it is never read."""
    header = answer.get("authorization")
    if header is not None:
        return header
    body = answer.get("body")
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except (ValueError, RecursionError):
            return None
    token = body.get("token") if isinstance(body, dict) else None
    return "Bearer " + token if isinstance(token, str) else None


# The status words of a step's output: STATUS_WORDS of engines/step-runner/step_runner.py.
STATUS_WORDS = ("ok", "empty", "unavailable", "not_collected", "precondition", "error")


def goes_on(answer):
    """True when the step ran clean and its own output says continue true: exit code 0, an output object with a status
    word, and continue the boolean true. Every branch on a step's answer reads `output.continue` through it, as n8n's
    Ifs and Windmill's branches do: "Any finding?", "Number check possible?", "Any variants input?", "Any approval?",
    "Any approved?", and the stops that end the run, "Window set?", "Run started?", "Report written?", "Run finished?"
    and "Fixes written?". Two branches do not: a server's gate is read from its output alone, as n8n's "Gate passed?",
    and the end of the wait reads the top level of approval-check-resume and its `output.resume` (`verified`), where n8n
    has no If, because its Wait checks the JWT itself. So a step that answers error with continue true goes on at every
    branch, as in n8n: a night where one server's gate answers error and another server has findings is status error
    with continue true, which the runner answers with continue false at the top, because an error never continues. The
    exit code and the status word are the runner's own checks (top_level of step_runner.py), which a read of
    `output.continue` alone loses. The runner gives a null output when the output says continue true and the exit code
    is not 0 or the status is not a status word (#320), so such a step does not go on; the checks here stop an answer
    that keeps that output as well. A crash, a timeout and a dropped call (no output and no exit code 0), an output that
    is not an object, and a continue that is not the boolean true (`"true"` or `1`) do not go on either."""
    o = answer.get("output")
    return (answer.get("exit_code") == 0 and isinstance(o, dict) and o.get("status") in STATUS_WORDS
            and o.get("continue") is True)


# Rights on a Windows folder that a file made in it inherits and that let an account read the file, rewrite it (the
# checkpoint holds the pending approval state) or give itself either: read data (0x1), write data (0x2), append data
# (0x4), change the rights (0x40000), take ownership (0x80000), and generic all, write and read. Linux narrows any group
# or other bit, write included. The rights words that icacls /save writes in place of a number, as SDDL names them, are
# those of engines/sql-agent/run_alarm.py (SDDL_RIGHTS).
WINDOWS_REFUSED_BITS = 0x1 | 0x2 | 0x4 | 0x40000 | 0x80000 | 0x80000000 | 0x40000000 | 0x10000000
# What an entry that applies to the folder itself (and not to the files made in it) can give that still lets an account read
# the checkpoint's files: add file (0x2), the change of rights, ownership, generic write and generic all.
FOLDER_REFUSED_BITS = 0x2 | 0x40000 | 0x80000 | 0x40000000 | 0x10000000
SDDL_RIGHTS = {
    "GA": 0x10000000, "GR": 0x80000000, "GW": 0x40000000, "GX": 0x20000000,
    "FA": 0x1F01FF, "FR": 0x120089, "FW": 0x120116, "FX": 0x1200A0,
    "SD": 0x10000, "RC": 0x20000, "WD": 0x40000, "WO": 0x80000,
    # The names of the directory service rights, which SDDL also writes for the bits of a file or a folder (0x1 to 0x100): LC is
    # 0x4, add subdirectory, which icacls writes for the standard `Users:(CI)(AD)` entry of a drive root (without it a folder
    # that inherits only that entry was refused as a right it does not know, #58). And the key rights.
    "CC": 0x1, "DC": 0x2, "LC": 0x4, "SW": 0x8, "RP": 0x10, "WP": 0x20, "DT": 0x40, "LO": 0x80, "CR": 0x100,
    "KA": 0xF003F, "KR": 0x20019, "KW": 0x20006, "KX": 0x20019,
}
# System, Administrators, Creator Owner (an entry that gives rights to the account that makes a file in the folder, which is
# the current user) and Owner Rights, by name and by SID, and the built-in Administrator account (LA: RID 500 of the machine,
# which icacls /save writes by that alias and not by its SID, and which is always a member of Administrators, so it already
# owns the machine). A hosted CI runner runs as that account, and the rights of the folders under its profile name it, so
# without it its own folder was refused as open to other accounts (#38). The current user is trusted by its own SID. No other
# alias is trusted: Guest (LG) and every other account are other readers.
READERS_TRUSTED = ("SY", "BA", "CO", "OW", "LA", "S-1-5-18", "S-1-5-32-544", "S-1-3-0", "S-1-3-4")
ACE_TEXT = re.compile(r"\(([^()]*)\)")
ACL_LIMIT_SECONDS = 30


def system_tool(name):
    """The full path of a program of Windows, as `system_tool` of engines/sql-agent/run_alarm.py: a bare name is found
    through the working folder and the search path, and an account that can write a folder on either can put a program of
    its own there."""
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", name)


def windows_user_sid():
    """The SID of the account that runs this process (whoami /user), or None when whoami does not say."""
    try:
        done = subprocess.run([system_tool("whoami.exe"), "/user", "/fo", "csv", "/nh"], capture_output=True, text=True,
                              timeout=ACL_LIMIT_SECONDS)
    except (OSError, subprocess.SubprocessError):
        return None
    fields = done.stdout.strip().strip('"').split('","')
    return fields[-1] if done.returncode == 0 and len(fields) == 2 and fields[-1].startswith("S-1-") else None


# The owners of a folder or a file that are trusted, as SDDL writes an owner: System, Administrators and the built-in
# Administrator account (LA), by alias and by SID, and the current user by its own SID. The owner can change the rights of
# what it owns (and so give itself, or any account, a read entry that files made in a folder inherit), so any other owner is
# refused. Creator Owner and Owner Rights are no owners (they are names of an entry), so an owner written so is refused too.
OWNERS_TRUSTED = ("SY", "BA", "LA", "S-1-5-18", "S-1-5-32-544")


def windows_owner(path):
    """The owner of path as SDDL writes it (a two letter name such as BA, or a SID), or None when Windows does not say, as
    `windows_owner` of engines/sql-agent/run_alarm.py (#488). icacls /save writes the DACL and not the owner, so the owner is
    read here, by SID and so in no language."""
    try:
        import ctypes
        from ctypes import wintypes
        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        owner_information = 1
        advapi.GetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                            ctypes.POINTER(wintypes.DWORD)]
        advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
            ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        needed = wintypes.DWORD(0)
        advapi.GetFileSecurityW(path, owner_information, None, 0, ctypes.byref(needed))
        if needed.value == 0:
            return None
        descriptor = ctypes.create_string_buffer(needed.value)
        if not advapi.GetFileSecurityW(path, owner_information, descriptor, needed, ctypes.byref(needed)):
            return None
        text = ctypes.c_void_p()
        if not advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(descriptor, 1, owner_information,
                                                                           ctypes.byref(text), None):
            return None
        try:
            value = ctypes.wstring_at(text.value)
        finally:
            kernel.LocalFree(text)
    except (AttributeError, OSError, ValueError):
        return None
    found = re.match(r"^O:(S-[0-9-]+|[A-Z]{2})$", value)
    return found.group(1) if found else None


def owner_reason(owner, user_sid):
    """Why the owner of a folder or file is refused, or None when it is the user's SID or one of OWNERS_TRUSTED. The match is
    exact: a SID in lower case, a SID with another digit and an alias in lower case are other owners. None (the owner could
    not be read) and an empty owner are refused."""
    if not owner:
        return "its owner could not be read"
    if owner == user_sid or owner in OWNERS_TRUSTED:
        return None
    return f"{owner} owns it"


def readers_in_sddl(sddl, user_sid, of_file=False):
    """The trustees of the DACL in sddl (as icacls /save writes it) that a file made in the folder inherits a right to read,
    to write or to change the rights of (WINDOWS_REFUSED_BITS) from, and that are not the user_sid account or one of
    READERS_TRUSTED (System, Administrators, the built-in Administrator account), in the order they are listed. An allow
    entry that files inherit (OI) counts, and one that is inherit-only still does. An entry that applies to the folder
    itself counts when it gives add file (0x2), the change of rights, ownership, or generic write or all
    (FOLDER_REFUSED_BITS): that account can add an entry that files inherit, or make the -wal file first as its own; read
    and list rights on the folder itself do not count. A deny entry is ignored, so a deny that hides a grant still
    refuses: the safe side. An object allow entry (OA) counts. A null DACL gives every account the file.
    With of_file the DACL is a file's own, and every allow entry counts, whatever its flags.
    Raises ValueError for a form it does not read."""
    if "D:" not in sddl:
        raise ValueError("no DACL")
    if "NO_ACCESS_CONTROL" in sddl:
        return ["Everyone"]
    found = []
    for body in ACE_TEXT.findall(sddl):
        parts = body.split(";")
        if len(parts) != 6:
            raise ValueError(f"an entry with {len(parts)} parts")
        kind, flags, rights, _, _, trustee = parts
        flag_list = [flags[i:i + 2] for i in range(0, len(flags), 2)]
        if kind not in ("A", "OA"):
            continue
        if of_file or "OI" in flag_list:
            refused = WINDOWS_REFUSED_BITS
        elif "IO" not in flag_list:
            refused = FOLDER_REFUSED_BITS
        else:
            continue
        if kind == "OA":
            mask = WINDOWS_REFUSED_BITS
        elif rights.lower().startswith("0x"):
            mask = int(rights, 16)
        else:
            mask = 0
            for i in range(0, len(rights), 2):
                if rights[i:i + 2] not in SDDL_RIGHTS:
                    raise ValueError(f"the right {rights[i:i + 2]} is not known")
                mask |= SDDL_RIGHTS[rights[i:i + 2]]
        if mask & refused and trustee not in READERS_TRUSTED and trustee != user_sid:
            found.append(trustee)
    return found


def windows_folder_reason(folder, of_file=False):
    """Why an account other than the current user, System and Administrators can read a file made in folder, or why that
    could not be told, or None. The owner is read too (windows_owner) and refused unless it is the user, System, Administrators
    or the built-in Administrator account (OWNERS_TRUSTED). With of_file the path is the checkpoint file itself, and the
    rights read are the file's own (readers_in_sddl counts every allow entry of a file). SQLite makes the -wal, -shm and -journal files of the checkpoint file with the rights the
    folder gives (they do not copy the file's own), so the folder decides who reads the night's answers and the approver's
    token while the engine runs. icacls /save writes SIDs, so the answer does not depend on the language of Windows."""
    user_sid = windows_user_sid()
    if user_sid is None:
        return "the current user could not be read: whoami gave no SID"
    with tempfile.TemporaryDirectory(prefix="checkpoint-acl-") as work:
        saved = os.path.join(work, "acl.txt")
        try:
            done = subprocess.run([system_tool("icacls.exe"), str(folder), "/save", saved], capture_output=True,
                                  timeout=ACL_LIMIT_SECONDS)
            if done.returncode != 0:
                return f"its rights could not be read: icacls exit code {done.returncode}"
            data = Path(saved).read_bytes()
            # icacls /save writes UTF-16-LE with no byte order mark. It is told from the bytes as a whole (a mark, or a zero
            # byte anywhere in an even length: the DACL line is ASCII, so each of its characters has a zero high byte), not
            # from the second byte: a leaf name that starts at U+0100 or above (Cyrillic, CJK, emoji) has no zero there (#58).
            # Split at "\n" only: str.splitlines also breaks at U+0085, U+2028 and U+2029, which a Windows name may hold.
            # The mark branch changes only the name line, which is skipped by position: no icacls output tells it apart.
            if data[:2] == b"\xff\xfe":
                text = data.decode("utf-16")
            # The even-length test changes only an odd length with a zero byte, which icacls does not write: no output tells it apart.
            elif len(data) % 2 == 0 and b"\x00" in data:
                text = data.decode("utf-16-le")
            else:
                text = data.decode("utf-8-sig")
            lines = text.split("\n")
        except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as e:
            return f"its rights could not be read: {type(e).__name__}"
    # icacls /save writes the name of the object (its leaf name, and an empty line for a drive root), then its DACL. The name
    # line is skipped by position, so a name line that starts with "D:" is never read as the DACL. Real icacls output does
    # not write such a name for a folder on drive D, so this is a guard and not the second cause of #38.
    sddl = lines[1].strip() if len(lines) > 1 and lines[1].startswith("D:") else None
    if sddl is None:
        return "its rights could not be read: icacls wrote no DACL"
    try:
        readers = readers_in_sddl(sddl, user_sid, of_file)
    except ValueError as e:
        return f"its rights could not be read: {e}"
    if of_file:
        if readers:
            return f"{', '.join(readers)} can still read or change it"
    elif readers:
        return f"{', '.join(readers)} can read or change what is made in it"
    # The owner can change the rights of what it owns, so an owner other than the user, System and Administrators is a
    # reader of the files made in the folder (it can add an entry that they inherit) and of the file (#58).
    return owner_reason(windows_owner(str(folder)), user_sid)


# #107: the lock of the folder of the checkpoint file (checkpoint_lock). On Windows it is a byte-range lock on this file in the
# folder. A file that is left there means nothing: the lock dies with its process, and the file holds no data.
CHECKPOINT_LOCK_NAME = ".checkpoint-folder.lock"
# How long a command waits for another command's lock, and how often it asks again. The lock is held for the open of the
# checkpoint file only (the checks, the copy of a night's file, one read), a second or two, so a wait of this length means
# the other process is stuck, and the wait ends with a `stopped` line and never goes on forever.
CHECKPOINT_LOCK_WAIT_SECONDS = 30.0
CHECKPOINT_LOCK_POLL_SECONDS = 0.05
try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:  # Linux and macOS
    msvcrt = None


@contextmanager
def checkpoint_lock(folder):
    """Holds the lock of the folder of the checkpoint file for the length of the with block (#107, fix x3 of the review of
    #97). Two commands on one folder take turns, so another command's move of the night (new_night_file) cannot come
    between this command's connect and its first read.
    Linux and macOS: an flock on the folder itself (a descriptor opened on it), so no file is made. Windows: msvcrt.locking
    on the first byte of CHECKPOINT_LOCK_NAME in the folder (made if it is missing, with the rights the folder gives, and
    the folder was checked first). Either lock dies with its process, so a lock file left by a process that was killed is
    harmless. The lock is asked for without waiting, again every CHECKPOINT_LOCK_POLL_SECONDS, until
    CHECKPOINT_LOCK_WAIT_SECONDS have passed, and then the command stops: CheckpointRefused. A lock that cannot be made or
    taken for another reason is refused too (the line shows the error's type name), as a command that goes on without the
    lock would leave the gap open without saying so."""
    on_windows = fcntl is None
    where = os.path.join(folder, CHECKPOINT_LOCK_NAME) if on_windows else folder
    fd = None
    try:
        try:
            if on_windows:
                fd = os.open(where, os.O_RDWR | os.O_CREAT, 0o600)
            else:
                # Low 3 of the review of #107: only a directory, and not through a link or a FIFO. A FIFO at the name
                # blocks a plain open for ever, and a link swapped in after the folder checks would take the lock on its
                # target. With these flags either one is refused at once (the line below). A flag a platform lacks is left out.
                flags = os.O_RDONLY
                for flag in ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK"):
                    flags |= getattr(os, flag, 0)
                fd = os.open(where, flags)
        except OSError as e:
            raise CheckpointRefused(f"Checkpoint file not opened: its folder {folder} could not be locked: "
                                    f"{type(e).__name__}") from None
        deadline = time.monotonic() + CHECKPOINT_LOCK_WAIT_SECONDS
        while True:
            try:
                if on_windows:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as e:
                # flock says BlockingIOError when another descriptor holds the lock. msvcrt.locking says EACCES (or
                # EDEADLOCK) when another handle holds the byte.
                if not (isinstance(e, BlockingIOError) or e.errno in (errno.EACCES, errno.EDEADLOCK)):
                    raise CheckpointRefused(f"Checkpoint file not opened: its folder {folder} could not be locked: "
                                            f"{type(e).__name__}") from None
                if time.monotonic() >= deadline:
                    raise CheckpointRefused(
                        f"Checkpoint file not opened: another command has held the lock on its folder {folder} for "
                        f"{CHECKPOINT_LOCK_WAIT_SECONDS:g} seconds. It is most likely a `run` or `resume` that is stuck while "
                        "it opens its own checkpoint file (a process that was stopped, or a call to icacls that does not "
                        "return). Stop it, then run the command again") from None
                time.sleep(CHECKPOINT_LOCK_POLL_SECONDS)
        try:
            yield
        finally:
            if on_windows:
                # Closing the handle releases the byte as well, but Windows may take its time over that, so it is released now.
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
    finally:
        if fd is not None:
            os.close(fd)


def checkpoint_file(path, command):
    """The SQLite connection to the checkpoint file. `run` makes the file when it is missing; `resume` and `state` open
    only a file that is there (mode=rw), so a typo in --checkpoints makes no new empty file and runs nothing.

    The file holds the night's Lite answers and, after the approval, the approver's raw token. What is checked, before
    SQLite connects (CheckpointRefused is main's one `stopped` line):
    - Linux and macOS, `run` and `resume`: the folder (posix_folder_reason), refused when its group or others can write, or
      when an account other than this user or root owns it. `state` writes nothing and is not checked.
    - Linux and macOS, every command: a file that is there and owned by another account is refused. No command narrows a
      file in place: one owned by this account that gives its group or others any right is read as readable (the sign
      below) and left as it is, as a handle that another account opened while it was readable stays on it. SQLite gives
      the journal and wal files the mode of the database file, so a file made by this engine is private and so are they.
    - Windows, `run` and `resume` (the commands that write): the folder, and the file when it is there. SQLite makes the
      -wal, -shm and -journal files with the rights of the folder, so a folder that gives read, write or the change of rights to an account other than
      this user, System and Administrators is refused. A file that is there keeps the rights it had where it was made (a
      file moved from an open folder into a private one still has them): when its own rights are private it is limited to
      this user by SID, as a file `run` makes is (private_file), and refused when that fails. When they are readable (the
      sign below) it is not limited in place. `state` writes nothing and is not checked.
    - `run` on a file that is there, after the checks above: the night gets a new file, moved over the old name
      (new_night_file), so an account that opened the old file earlier does not see the token that is written later.
    - `resume` (and `resume --listen`) on a file that other accounts can read (#87): the same new file, before any token is
      written, as an older engine's file can have a handle that another account opened earlier. A `run` of such a file moves
      it the same way, and both print one warning line. The owner is refused first and on its own (Linux and macOS in
      narrow_existing_file, Windows through owner_reason), and the old file is then neither narrowed nor limited by any
      command: a move that new_night_file refuses (a side file is still there, which the account that holds the old file
      open can bring about) is one `stopped` line, with no token written and the old file as it was, still readable, so
      the next run or resume tries the move again and never writes in place. Linux and macOS read the sign from the mode
      bits, Windows from the file's own rights (windows_folder_reason of the file, before any change); rights that cannot
      be read count as readable. A file that was private already (every file made by this engine) is resumed in place.
      `state` on Linux and macOS never moves the file and prints one line when it reads as readable.
    - Every command, after the connect: one read, and the file at the name is compared (device and inode) with the one seen
      before the connect. A move by another process between the two is one `stopped` line, as that connection would be on a
      file with no name.
    - `run` and `resume`, from after the folder checks to the return (#107): the lock of the folder (checkpoint_lock), so
      that another command's move cannot fall between this connect and its first read, the one gap the compare above
      cannot see (the -shm name is made by the first read). Linux and macOS: an flock on the folder. Windows: a byte-range
      lock (msvcrt.locking) on a file in the folder (CHECKPOINT_LOCK_NAME). The wait ends at a deadline with one `stopped`
      line. `state` writes nothing and does not take it.
    Anything that is not a regular file (a folder given by a slip) is left to SQLite, which fails with its own line."""
    mode = "rwc" if command == "run" else "rw"
    target = Path(path).expanduser().resolve()
    folder_refused(target, command)
    # #107: from here to the return, a command that writes holds the lock of the folder (checkpoint_lock), so that the move
    # of another command (new_night_file) cannot fall between this one's connect and its first read. `state` writes nothing,
    # so it loses nothing to a move and does not take the lock: its read of a file that was moved is still stopped by the
    # compare below. It also takes no lock because on Windows the lock is a file made in the folder, and the folder of a
    # `state` is not checked, so `state` would make a file in a folder that may be open to other accounts. A folder that is
    # not there is left to SQLite, as before.
    if command == "state" or not target.parent.is_dir():
        return open_checkpoint(target, command, mode)
    with checkpoint_lock(target.parent):
        return open_checkpoint(target, command, mode)


def folder_refused(target, command):
    """The checks of the folder of the checkpoint file, before anything is locked or made in it (the Windows lock is a file
    made in the folder, so the folder is checked first). CheckpointRefused when it is open to other accounts."""
    if os.name == "nt":
        if command != "state" and target.parent.is_dir():
            reason = windows_folder_reason(target.parent)
            if reason:
                raise CheckpointRefused(f"Checkpoint file not opened: its folder {target.parent} is open to other accounts "
                                        f"({reason}). Give --checkpoints a file in a folder under your own profile")
    else:
        if command != "state" and target.parent.is_dir():
            reason = posix_folder_reason(target.parent)
            if reason:
                # The 0700 hint only for a folder that this user owns (#103, N2 of the review of #97): the mode of a folder
                # that another account owns (/tmp, or a 0775 folder of someone else) is not the user's to change, so the
                # hint there would name a step that cannot be done, and the mode reason is checked before the owner.
                try:
                    mine = os.stat(target.parent).st_uid == os.geteuid()
                except OSError:
                    mine = False
                fix = ", or set the folder to 0700" if reason.startswith("its mode") and mine else ""
                raise CheckpointRefused(f"Checkpoint file not opened: its folder {target.parent} is open to other accounts "
                                        f"({reason}). Give --checkpoints a file in a folder under your own profile{fix}")


def open_checkpoint(target, command, mode):
    """The rest of checkpoint_file once the folder is checked (and locked, for a command that writes): the checks of the
    file, the new file of a night, the connect, the first read and the compare."""
    readable = False
    if os.name == "nt":
        if command != "state" and target.is_file():
            # #87: what other accounts can read is read before anything changes the file's rights. A reason of any kind
            # counts, the one for rights that could not be read too: the safe side is a new file. A readable file of a
            # `run` or a `resume` is not limited here: the night moves to a new file instead (below), and a file that is
            # limited before a refused move (an early handle makes the replace fail) would look private to the next
            # resume, which would write the token in place. Only the owner is checked first, as limit_to_user checks it, so
            # the content of another account's file is not copied forward.
            readable = windows_folder_reason(target, of_file=True) is not None
            if readable:
                sid = windows_user_sid()
                why = owner_reason(windows_owner(str(target)), sid) if sid else "the current user could not be read"
                if why:
                    raise CheckpointRefused(f"Checkpoint file not opened: {target} is there and {why}")
            elif not limit_to_user(target):
                raise CheckpointRefused(f"Checkpoint file not opened: {target} is there and could not be limited to the current "
                                        "user")
    else:
        # No command narrows a readable file in place (keep_wide, #87): the move below is its fix for `run` and `resume`,
        # and a narrowing first (by `state`, or by a `run` whose move is then refused) would make the next resume see a
        # private file and write the token in place, where a handle that another account opened earlier reads it.
        readable = narrow_existing_file(target, keep_wide=True)
    made = command == "run" and not target.is_file()
    if made:
        private_file(target)
    elif command != "state" and target.is_file() and (command == "run" or readable):
        new_night_file(target)
        if readable:
            sys.stderr.write(f"warning: {target} was readable by other accounts, this night is now in a new file that only "
                             "this account can read\n")
    elif readable:
        # `state` (Linux and macOS, the only system that reads the sign for it): it changes nothing, and says so.
        sys.stderr.write(f"warning: {target} is readable by other accounts, the next run or resume gives this night a new "
                         "file that only this account can read\n")
    uri = f"{target.as_uri()}?mode={mode}"
    try:
        named = os.stat(target)
    except OSError:
        named = None
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    if named is not None and stat.S_ISREG(named.st_mode):
        # M1 of the review of #87: SQLite makes the -shm name on the first read, and a move by another process checks for
        # that name, so a connection that has read nothing yet does not stop it. Read now, and compare the file at the
        # name with the one seen before the connect: when they differ, a move came between, and this connection is on a
        # file with no name (its writes would go into the -wal of the new file). A file that is not a database is left to
        # the first real use, as before.
        try:
            conn.execute("SELECT name FROM sqlite_master").fetchall()
        except sqlite3.Error:
            pass
        try:
            now = os.stat(target)
        except OSError:
            now = None
        if now is None or (now.st_dev, now.st_ino) != (named.st_dev, named.st_ino):
            conn.close()
            raise CheckpointRefused(f"Checkpoint file not opened: {target} was replaced by another process while it was being "
                                    "opened. Run the command again")
        if made:
            # M1 of the review of #107: a file that this `run` made is in rollback mode and has no -shm name until the saver
            # turns on WAL, after the lock is let go, so a second `run` of the same path would find no side file and move
            # the night over the name. WAL mode and one read here, after the compare and under the lock, give the file its
            # -wal and -shm names before the lock is let go, and the second `run` is refused by new_night_file as for any
            # file that is open in another process. A failure is left to the saver, as above.
            try:
                conn.execute("PRAGMA journal_mode=WAL").fetchall()
                conn.execute("SELECT name FROM sqlite_master").fetchall()
            except sqlite3.Error:
                pass
    return conn


def posix_folder_reason(folder):
    """Why a folder cannot hold the checkpoint file on Linux and macOS, or None. SQLite makes the -wal, -shm and -journal
    files by name, with the mode of the database file, so an account that can write the folder can make one of those names
    first, as its own file, and read the night's pages and the approver's token from it. A folder that its group or others
    can write (a sticky bit does not stop a new name) is refused, and so is one that an account other than this user or root
    owns, as that account can change its mode. The mirror of windows_folder_reason. A folder that cannot be read is left to
    SQLite. The cost: a folder at 0775 is refused even when only this user is in its group."""
    try:
        info = os.stat(folder)
    except OSError:
        return None
    if info.st_mode & 0o022:
        return f"its mode is {oct(info.st_mode & 0o7777)}, and its group or others can write"
    if info.st_uid not in (os.geteuid(), 0):
        return "another account owns it"
    return None


def narrow_existing_file(path, keep_wide=False):
    """A checkpoint file that is there keeps the rights it was made with, so a file made earlier under a wide umask stays
    readable by its group or others. One owned by this account is set to 0600 with one warning on stderr, and one owned by
    another account is refused: its owner can read it and change its rights. A file that is not there is left to SQLite,
    and so is a path that is not a regular file (a folder given by a slip such as `--checkpoints ~`): its mode is not the
    engine's to change, and SQLite fails on it with its own line.
    True when the file was readable by other accounts, False otherwise. With keep_wide a readable file is left as it is (no
    chmod, no warning, the owner refused as always): a `run` or `resume` of it moves the night to a new file instead (#87, in
    checkpoint_file), as a handle that another account opened while the file was readable stays on the old file, and a
    narrowing before a refused move would make the next resume see a private file and write the token in place."""
    try:
        info = os.stat(path)
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    if info.st_uid != os.geteuid():
        raise CheckpointRefused(f"Checkpoint file not opened: {path} is owned by another account")
    if info.st_mode & 0o077:
        if keep_wide:
            return True
        try:
            os.chmod(path, 0o600)
        except OSError as e:
            raise CheckpointRefused(f"Checkpoint file not opened: {path} is readable by other accounts and its mode "
                                    f"could not be set to 0600: {type(e).__name__}") from None
        sys.stderr.write(f"warning: {path} was readable by other accounts (mode {oct(info.st_mode & 0o777)}), "
                         "its mode is now 0600\n")
        return True
    return False


def private_file(path):
    """Makes the checkpoint file when it is missing, readable by this user only, as the runner makes its key file
    (load_or_create_key of step_runner.py). The file holds the night's Lite answers and the approver's raw token, and
    SQLite would make it with the default mode of the umask. O_EXCL leaves a file that is there as it is: checkpoint_file
    has checked it. On Linux and macOS SQLite gives its journal and wal files the mode of the database file, so they are
    private too. On Windows the file is limited to this user by its SID, and the journal and wal files take the rights of
    the folder, which checkpoint_file has checked. A file that cannot be made is the same error as SQLite's own, so main
    prints the line it printed before. A file that cannot be limited is deleted and refused: the run does not go on.
    Returns os.fstat of the descriptor it made (taken before the close), or None when the file was already there, so that
    new_night_file can tell later that the file at the name is still the one made here."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return None
    except OSError:
        raise sqlite3.OperationalError("unable to open database file") from None
    made = os.fstat(fd)
    os.close(fd)
    if os.name == "nt" and not limit_to_user(path):
        try:
            os.unlink(path)
        except OSError:
            pass
        raise CheckpointRefused(f"Checkpoint file not made: {path} could not be limited to the current user")
    return made


class NewFileChanged(OSError):
    """The file at the new file's name is not the one new_night_file made (its type name is what the `stopped` line shows)."""


class SideFileStays(OSError):
    """The old file's -wal or -shm name is still there after the copy (args[0] is that name). Unlike the other failures of
    new_night_file, its `stopped` line names the side file and the step: a bare type name would leave out which file it is
    and what to do about it."""

    HINT = ("Another process has the old file open (usually a `resume --listen` of another night): stop that process and "
            "run again, and do not delete the side file while it runs. When no process has the file open, a -shm can be "
            "deleted, but a -wal is never deleted, because it can hold the last rows of a stopped night. A file that this "
            "account cannot write (mode 0400, for example) keeps its -wal: give this account write on it (chmod u+w, not "
            "chmod 0600) so the next run folds it in")


def new_night_file(path):
    """`run` on a checkpoint file that is there: the night gets a new file, moved over the old name (#58). Rights are checked
    when a handle opens, so an account that held a read entry on the old file can open it before the run and keep the
    handle, and the narrowing or the limit of the old file does not stop it reading the approver's token that is written
    later. The new file is made in the same folder by private_file (so by this user, with the checks of a file `run` makes),
    the checkpoint is copied into it with SQLite's own backup (a copy of the bytes would leave out what a stopped night's
    -wal file holds), the run is refused while the old -wal or -shm name is still there after the copy (another process has
    the old file open and would be left on a file with no name), and the new file is moved over the old name, so an early
    handle stays on the old file. checkpoint_file has checked the folder, and
    the old file has been narrowed (POSIX) or limited to the user (Windows) first when it was private already, which also
    refuses a file that another account owns, as the content of such a file is not copied forward. A readable file is the
    exception (#87): its owner is checked on its own and the old file is left as it is, for `run` and `resume` alike, so
    that a refusal here leaves it readable and the next run or resume moves it again.
    Any failure (the copy, a side file that is still there, the move: on Windows another open handle makes the replace fail) is CheckpointRefused,
    with the new file gone, before any token is written, and the run never goes on with the old file. The `stopped` line
    of those failures shows the error's type name, except for a side file that stays (SideFileStays), whose line names the
    file and the step.
    Linux and macOS, in a folder that another account can write: SQLite opens the new file by name for the whole copy, and
    that account could put a file of its own at the name meanwhile, which the move would install as the checkpoint. So the
    file at the name is compared (device, inode, owner) with the one private_file made, just before the move, and refused
    when it differs (the old file stays and no token is written), and after the move the file at the checkpoint name goes
    through narrow_existing_file again, which refuses one that another account owns, before the token is written. Windows
    skips both: checkpoint_file refuses a folder that other accounts can write there (windows_folder_reason), and the file
    is limited to the user by SID before the copy."""
    new = path.with_name(f"{path.name}.{os.urandom(6).hex()}.new")
    made = private_file(new)
    try:
        source = sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True)
        try:
            target = sqlite3.connect(f"{new.as_uri()}?mode=rw", uri=True)
            try:
                source.backup(target)
            finally:
                target.close()
        finally:
            source.close()
        # SQLite deletes the -wal and -shm files when the last connection to the old file closes, so a name that is still
        # there means another process has the old file open. Moving a new file over the name would leave that process on a
        # file that has no name, and its later writes (an approval, say) would be lost: the run is refused, and the files are
        # not deleted. A stopped night's -wal (no connection open) is gone once the copy's connection has closed.
        for side in ("-wal", "-shm"):
            if os.path.lexists(f"{path}{side}"):
                raise SideFileStays(f"{path}{side}")
        if os.name != "nt":
            now = os.lstat(new)
            # An inode number can be reused after an unlink and re-create, so the owner is what tells that file apart.
            if made is None or (now.st_dev, now.st_ino) != (made.st_dev, made.st_ino) or now.st_uid != os.geteuid():
                raise NewFileChanged("the new file is not the one that was made")
        os.replace(new, path)
    except (OSError, sqlite3.Error) as e:
        for leftover in (new, Path(f"{new}-wal"), Path(f"{new}-shm")):
            try:
                leftover.unlink(missing_ok=True)
            except OSError:
                pass
        # One `stopped` line. A side file that stays names the file and the step (SideFileStays.HINT), every other failure
        # (the copy, the move, NewFileChanged) shows its type name only.
        why = f"{e.args[0]} is still there. {SideFileStays.HINT}" if isinstance(e, SideFileStays) else type(e).__name__
        raise CheckpointRefused(f"Checkpoint file not opened: {path} could not be replaced by a new file for this night: "
                                f"{why}") from None
    if os.name != "nt":
        narrow_existing_file(path)


def limit_to_user(path):
    """Leaves a file on Windows readable by the current user only, by SID (a bare user name can be a local account of that
    name, or the machine account when the task runs as SYSTEM), and System, Administrators and Owner Rights as in
    READERS_TRUSTED. `/inheritance:r /grant:r` alone drops the inherited entries and keeps the file's own entries for other
    accounts, so the file's rights are first reset (every entry becomes inherited, from a folder that checkpoint_file has
    checked), then limited, and then read back: the file is refused when any other account still holds an allow entry that
    gives it a read, a write or the change of rights (Creator Owner and Owner Rights are trusted, as in READERS_TRUSTED), or
    when its owner is not the user, System, Administrators or the built-in Administrator account (OWNERS_TRUSTED).
    True when all of it held, False when whoami gave no SID, icacls is not there or failed in any step, or another account
    still has a right (an account that cannot change the file's rights gets a False too)."""
    sid = windows_user_sid()
    if not sid:
        return False
    icacls = system_tool("icacls.exe")
    try:
        for args in (["/reset"], ["/inheritance:r", "/grant:r", f"*{sid}:(F)"]):
            if subprocess.run([icacls, str(path), *args], capture_output=True, timeout=ACL_LIMIT_SECONDS).returncode != 0:
                return False
    except (OSError, subprocess.SubprocessError):
        return False
    return windows_folder_reason(path, of_file=True) is None


def int64(text):
    """An integer of a JSON file, refused (ValueError) past 64 bits: SQLite cannot store a larger one, so the checkpoint
    write would raise a TypeError with a traceback, after the approval had been taken for good. The serializer check of
    json_object_file refuses what the checkpoint cannot write; this keeps the bound round 1 set on the integer itself."""
    value = int(text)
    if not -2**63 <= value < 2**63:
        raise ValueError("an integer past 64 bits")
    return value


def json_object_file(path, flag):
    """(the JSON object in the file, None), or (None, the `stopped` text) for a file that is not read or does not hold an
    object. The text names the flag and the error's type only, never the file's text or path: the approval file holds the
    approver's token. A null, a list or a bare value is refused here, since Command(resume=None) raises inside LangGraph
    and a request that is not an object fails in the first node. RecursionError is JSON nested past the recursion limit.
    At most LISTEN_BODY_MAX bytes are read, the cap the listener puts on the same token, and a larger file is refused. A
    byte order mark is read through (Windows PowerShell 5.1 writes one).

    The object is serialized once here with the serializer of the checkpointer, set three levels down as it is in a
    checkpoint (the checkpoint, its channel values, the channel), and an object that serializer cannot write is refused
    with one line. Without this the checkpoint write raises a traceback after the approval has been taken for good, for
    an object nested about 250 levels, and so for any shape the serializer refuses."""
    try:
        with open(path, "rb") as f:
            raw = f.read(LISTEN_BODY_MAX + 1)
        if len(raw) > LISTEN_BODY_MAX:
            return None, f"{flag} is over {LISTEN_BODY_MAX} bytes"
        doc = json.loads(raw.decode("utf-8-sig"), parse_int=int64)
    except (OSError, ValueError, RecursionError) as e:
        return None, f"{flag} not read: {type(e).__name__}"
    if not isinstance(doc, dict):
        return None, f"{flag} is not a JSON object"
    try:
        SqliteSaver.serde.dumps_typed({"checkpoint": {"channel_values": {"value": doc}}})
    except Exception as e:  # the serializers raise their own types (TypeError, a msgpack error, RecursionError)
        return None, f"{flag} cannot be saved in the checkpoint: {type(e).__name__}"
    return doc, None


def approval_nodes(step, resume_url, after="approvals", check="approval-check-resume",
                   decide_step="morning-check-approval-decide"):
    """The approval wait (wait_for_approval, resume_checked and decide), for build_graph and for interpreter.py: `after` is
    the state key of the step whose output holds the requests and wait_until, `check` and `decide_step` the step names."""
    def wait_for_approval(s):
        # LangGraph checks nothing on a resume, so the answer goes to the approval gate's check-resume before any other
        # step: only a token signed by the approver's key, for the requests of this wait, ends the wait (the n8n Wait
        # checks its JWT itself). Any other answer goes back to a new wait, and no other step runs, until the wait ends.
        # The end is build_approvals' wait_until, read from the state on every wait, so a refused answer never moves it.
        # An answer at or after the end with no verified token goes to decide with no token, as the n8n Wait at its
        # limit: every request is then expired, and the fixes record is written.
        requests = s[after]["output"].get("requests")
        wait_until = s[after]["output"].get("wait_until")
        answer = interrupt({"requests": requests, "resume_url": resume_url, "wait_until": wait_until})
        answer = answer if isinstance(answer, dict) else {}
        c = step(check, {"authorization": answer.get("authorization"), "body": answer.get("body"),
                                           "requests": requests})
        new = {"answer": {"authorization": answer_authorization(answer)}, "resume_check": c,
               "ran_out": not verified(c) and (LISTENER_WAKE.get() or wait_ran_out(wait_until))}
        # An answer with neither a header nor a body is no call that came in: the listener sends it at wait_until. Only
        # the check of a call that came in is kept for decide, so the wake's own check never reads as a refused answer.
        # A check refused for its size is no check that ran (no_check: the runner's 413, or interpreter.py's measured for
        # --max-body-bytes), so it is not kept either, and decide gets the check before it (GW28 of #212, GW29 of #243).
        if (answer.get("authorization") is not None or answer.get("body") is not None) and not no_check(c):
            new["call_check"] = c
        return new

    def resume_checked(s):
        return "decide" if verified(s["resume_check"]) or s.get("ran_out") is True else "wait_for_approval"

    def decide(s):
        # The claims are the ones check-resume verified, not the ones the answer says it has. A wait that ran out with no
        # verified token passes null for both, so nothing the answer holds reaches decide. resume_check is the output of
        # the last check that ran for a call that came in, or null when no call came in or that check has no output (a
        # dropped call), as n8n's `$('Check resume').last().json.output ?? null`. A call refused for its size is no check
        # that ran and leaves the one before it (GW28 of #212): the listener answers 413 and `resume --approval` refuses
        # a body over LISTEN_BODY_MAX before the check, and wait_for_approval keeps no check that the runner refused with
        # its 413 or that interpreter.py's measured did not send (no_check). The same check, not the same calls: every
        # POST the listener takes, and every approval file with a header or a body, is a call that came in, where n8n's
        # Wait refuses a call with no valid token before "Check resume" runs.
        ok = verified(s["resume_check"])
        d = step(decide_step, {"requests": s[after]["output"].get("requests"),
                                                   "jwt_payload": out(s["resume_check"]).get("jwt_payload") if ok else None,
                                                   "authorization": s["answer"].get("authorization") if ok else None,
                                                   # The engine's own end of the wait (ran_out, from wait_until or the listener's wake),
                                                   # never a field of the answer, so no call can end a request early (#576).
                                                   "wait_ran_out": s.get("ran_out") is True and not ok,
                                                   "resume_check": (s.get("call_check") or {}).get("output")})
        return {"decide": d}

    return wait_for_approval, resume_checked, decide


def build_graph(step, lite, thread_id, resume_base=None):
    resume_url = resume_link(resume_base or RESUME_BASE, thread_id)

    def run_window(s):
        r = s.get("request", {})
        # A field the request leaves out is left out of the body too, as the n8n webhook does: the step reads a missing
        # window_hours as the config's and a missing window_end as the latest window, and refuses a null window_hours.
        w = step("morning-check-run-window", {**{k: r[k] for k in ("window_hours", "window_end", "rerun") if k in r},
                                              "trigger": r.get("trigger", "webhook"), "execution_id": thread_id,
                                              "engine": "langgraph"})
        if not goes_on(w):
            raise StepStopped(f"Run window failed: {json.dumps(w)[:500]}")
        o = w["output"]
        settings = {"window_hours": o.get("window_hours"), "window_end": o.get("window_end"), "run_key": o.get("run_key"),
                    "run_at": now_utc(), "collectors": o.get("expected_collectors"),
                    "ledger_run_key": o.get("ledger_run_key")}
        return {"window": w, "settings": settings}

    def start_run(s):
        o = s["window"]["output"]
        a = step("morning-check-run-ledger", {"call": "start_run", "run_key": s["settings"]["ledger_run_key"],
                                              "scheduled_for": o.get("scheduled_for"), "started_by": o.get("started_by")})
        if not goes_on(a):
            raise StepStopped(f"Ledger start failed: {json.dumps(a)[:500]}")
        return {"start": a}

    def read_servers(s):
        st = s["settings"]
        listed = lite("list_servers", {})
        # Lite answers {"servers": [...]}; n8n splits content[0].text.servers and goes on only when it is a list with a row.
        rows = listed.get("servers") if isinstance(listed, dict) else None
        if not isinstance(rows, list) or not rows:
            word = listed.get("status") if isinstance(listed, dict) else None
            token = getattr(lite, "token", "")
            if word is None or word == "":
                msg = "Lite listed no servers"
            elif not isinstance(word, str):
                # A list, an object or a number would go through its repr, whose escapes the cut does not know: the fixed
                # text of the morning-check steps (mc_common.STATUS_NOT_TEXT), unquoted (#619).
                msg = f"list_servers has {STATUS_NOT_TEXT}"
            else:
                # Lite's own text: the token step, the escapes and the cut, at 40 for the word and 200 for the message. A
                # message that is not text gives the fixed text of mc_common.message_text, and a missing one gives "".
                said = listed.get("message")
                said = said if isinstance(said, str) else ("" if said is None else "the message is not text")
                # one_line at 300 keeps every text of LiteMCP whole (it cuts at 200 and 300 itself), then the cut at 40 and
                # 200 leaves out an escape it would split, as mc_common.status_text does (#619).
                word_text = cut_whole_escapes(one_line(word, 300, token), 40)
                said_text = cut_whole_escapes(one_line(said, 300, token), 200)
                msg = f"list_servers answered {word_text}: {said_text}"
            # The stand-in server of n8n and Windmill, so build-findings reads the gate and keeps Lite's message.
            return {"servers": [{"server": "(server list)", "gate": {"status": "error", "continue": False,
                                                                     "messages": [msg]}}]}
        records = []
        for row in rows:
            if not isinstance(row, dict):
                # A row that is not an object names no server: its record has none, so build-findings refuses the list.
                records.append({"server": None, "gate": {"status": "error", "continue": False,
                                                         "messages": ["list_servers gave a row that is not an object"]}})
                continue
            server, display = row.get("server_name"), row.get("display_name")
            entry = {"server": server, "display_name": display, "window_end": st["window_end"],
                     "window_hours": st["window_hours"], "as_of": now_utc(), "collectors": [], "collection_logs": {},
                     "schedules": {}}
            for collector in st["collectors"] or []:
                # The schedules first, then the log, as n8n's "Read schedules" and "Read collection log".
                schedule = lite("get_collector_schedules", {"server_name": server, "collector_name": collector})
                log = step("morning-check-read-collection-log", {"server": server, "collector": collector,
                                                                 "window_end": st["window_end"],
                                                                 "window_hours": st["window_hours"]})
                entry["collectors"].append(collector)
                entry["collection_logs"][collector] = (log.get("output") or {}).get("collection_log") or {
                    "status": "error", "message": "the log read gave no answer: " + one_line(step_stop_line(log), 200,
                                                                   getattr(lite, "token", ""))}
                entry["schedules"][collector] = schedule
            mapped = step("morning-check-lite-to-gate", entry)
            gate = out(step("collection-health-gate", (mapped.get("output") or {}).get("gate_input") or {}))
            if gate.get("continue") is not True:
                records.append({"server": server, "display_name": display, "gate": gate})
                continue
            window = {"server_name": server, "hours_back": st["window_hours"], "as_of": st["window_end"]}
            records.append({"server": server, "display_name": display, "gate": gate,
                            "blocking": lite("get_blocked_process_reports", window),
                            "deadlocks": lite("get_deadlocks", window),
                            "query_store": lite("get_query_store_regressions", {**window, "full_text": True}),
                            "collection_logs": entry["collection_logs"],
                            "server_config": lite("get_server_config", {"server_name": server}),
                            "query_store_health": lite("get_query_store_health", {"server_name": server})})
        return {"servers": records}

    def build_findings(s):
        st = s["settings"]
        b = step("morning-check-build-findings", {"servers": s["servers"], "window_end": st["window_end"],
                                                  "window_hours": st["window_hours"]})
        return {"build": b, "investigations": []}

    def findings(s):
        # goes_on: the step's own continue, with the runner's exit-code and status-word checks.
        return (s["build"]["output"].get("findings") or []) if goes_on(s["build"]) else []

    def after_findings(s):
        return "investigate" if len(s["investigations"]) < len(findings(s)) else "variants"

    def investigate(s):
        f = findings(s)[len(s["investigations"])]
        inv = step("investigation-step", f.get("investigate"))
        chk = step("morning-check-check-input", {"finding": f, "investigation": inv})
        # goes_on, as n8n's "Number check possible?" reads output.continue.
        num = step("number-check", chk["output"]["number_check_input"]) if goes_on(chk) else None
        record = {"finding_id": f.get("id"), "investigation": without(inv, "tool_data"),
                  "check_input": without(chk, "number_check_input"), "number_check": num}
        return {"investigations": s["investigations"] + [record]}

    def variants(s):
        st = s["settings"]
        v = step("morning-check-variants-input", {"build": s["build"], "investigations": s["investigations"],
                                                  "run_key": st["run_key"]})
        checks = {}
        # goes_on, as findings(): a night where one investigation answered error and another finding has an input is
        # `status` error with continue true, and query-variants runs for that input, as in n8n and Windmill.
        if goes_on(v):
            for item in v["output"].get("variants_inputs") or []:
                q = step("query-variants", item)
                checks[item.get("finding_id")] = out(step("query-variants-check", {"input": item, "output": out(q)}))
        return {"variants_checks": checks}

    def build_approvals(s):
        st = s["settings"]
        a = step("morning-check-build-approvals", {"build": s["build"], "investigations": s["investigations"],
                                                   "run_key": st["run_key"], "variants_checks": s["variants_checks"],
                                                   "resume_url": resume_url, "now": now_utc()})
        return {"approvals": a}

    def finding_history(s):
        h = step("morning-check-finding-history", {"window_end": s["settings"]["window_end"],
                                                   "servers": [{"server": r["server"], "gate": r["gate"]} for r in s["servers"]],
                                                   "build": s["build"], "investigations": s["investigations"]})
        return {"history": h}

    def write_report(s):
        st = s["settings"]
        if s.get("reopen"):
            # A pick-up at the report write. The failed write finished the ledger run as failed, and the ledger refuses a
            # step of a run that ended, so start_run opens it again first (decision restarted, or resumed when it never
            # ended).
            o = s["window"]["output"]
            a = step("morning-check-run-ledger", {"call": "start_run", "run_key": st["ledger_run_key"],
                                                  "scheduled_for": o.get("scheduled_for"), "started_by": o.get("started_by")})
            if not goes_on(a):
                raise StepStopped(f"Ledger restart failed: {json.dumps(a)[:500]}")
        w = step("morning-check-write-report-with-ledger", {
            "window_end": st["window_end"], "window_hours": st["window_hours"], "run_key": st["run_key"],
            "run_at": st["run_at"], "servers": [{"server": r["server"], "gate": r["gate"]} for r in s["servers"]],
            "build": s["build"], "investigations": s["investigations"], "history": s["history"],
            "approvals": s["approvals"], "ledger_run_key": st["ledger_run_key"],
            "rerun": s["window"]["output"].get("rerun")}, tries=WRITE_TRIES)
        if not goes_on(w):
            step("morning-check-run-ledger", {"call": "finish_run", "run_key": st["ledger_run_key"], "run_status": "failed"})
            raise StepStopped(f"Report not written: {json.dumps(w)[:500]}")
        return {"report": w, "reopen": False}

    def finish_run(s):
        # The run ends succeeded only when the report write's own output says findings_complete the boolean true, and
        # incomplete otherwise (false, a missing field, null, "true", 1, no output), as n8n's "Finish run" reads
        # `output?.findings_complete === true` (#418). A write that did not go on ended the run failed in write_report,
        # before this node, as n8n's "Report written?" goes to "Finish run, failed" first.
        r = s.get("report")
        o = r.get("output") if isinstance(r, dict) else None
        complete = isinstance(o, dict) and o.get("findings_complete") is True
        f = step("morning-check-run-ledger", {"call": "finish_run", "run_key": s["settings"]["ledger_run_key"],
                                              "run_status": "succeeded" if complete else "incomplete"})
        if not goes_on(f):
            raise StepStopped(f"Run not finished: {json.dumps(f)[:500]}")
        return {"finish": f}

    def any_approval(s):
        return "wait_for_approval" if goes_on(s["approvals"]) else END

    wait_for_approval, resume_checked, decide = approval_nodes(step, resume_url)

    def fix_tests(s):
        tests = []
        # goes_on, as n8n's "Any approved?" reads output.continue.
        if goes_on(s["decide"]):
            for entry in s["decide"]["output"].get("approved") or []:
                tests.append({"request_id": entry.get("request_id"), "fix_test": step("fix-test", entry)})
        return {"fix_tests": tests}

    def write_fix_results(s):
        st = s["settings"]
        w = step("morning-check-write-report", {"mode": "fixes", "window_end": st["window_end"],
                                                "window_hours": st["window_hours"], "run_key": st["run_key"],
                                                "run_at": st["run_at"], "resume_url": resume_url,
                                                "decide": s["decide"], "fix_tests": s["fix_tests"]}, tries=WRITE_TRIES)
        if not goes_on(w):
            raise StepStopped(f"Fixes not written: {json.dumps(w)[:500]}")
        return {"fixes": w}

    g = StateGraph(State)
    for name, fn in [("run_window", run_window), ("start_run", start_run), ("read_servers", read_servers),
                     ("build_findings", build_findings), ("investigate", investigate), ("variants", variants),
                     ("build_approvals", build_approvals), ("finding_history", finding_history),
                     ("write_report", write_report), ("finish_run", finish_run),
                     ("wait_for_approval", wait_for_approval), ("decide", decide), ("fix_tests", fix_tests),
                     ("write_fix_results", write_fix_results)]:
        g.add_node(name, fn)
    g.add_edge(START, "run_window")
    g.add_edge("run_window", "start_run")
    g.add_edge("start_run", "read_servers")
    g.add_edge("read_servers", "build_findings")
    g.add_conditional_edges("build_findings", after_findings, ["investigate", "variants"])
    g.add_conditional_edges("investigate", after_findings, ["investigate", "variants"])
    g.add_edge("variants", "build_approvals")
    g.add_edge("build_approvals", "finding_history")
    g.add_edge("finding_history", "write_report")
    g.add_edge("write_report", "finish_run")
    g.add_conditional_edges("finish_run", any_approval, ["wait_for_approval", END])
    g.add_conditional_edges("wait_for_approval", resume_checked, ["decide", "wait_for_approval"])
    g.add_edge("decide", "fix_tests")
    g.add_edge("fix_tests", "write_fix_results")
    g.add_edge("write_fix_results", END)
    return g


class DeadlineReader(io.RawIOBase):
    """The read side of the listener's socket. Each read waits only for what is left of `deadline`, a time.monotonic()
    value that the handler sets, and a read at or past it raises TimeoutError. So a sender that sends one byte at a
    time is cut at the deadline, not one timeout after its last byte."""

    def __init__(self, sock, deadline):
        self.sock, self.deadline = sock, deadline

    def readable(self):
        return True

    def readinto(self, b):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("the listener's deadline for this request passed")
        self.sock.settimeout(left)
        return self.sock.recv_into(b)


class AnswerHandler(http.server.BaseHTTPRequestHandler):
    """One answer of the approver: a POST to the exact path of the wait's link, with one Content-Length of at most
    LISTEN_BODY_MAX, at most one Authorization header, no Origin header and one Host header of `AnswerServer.hosts`
    (otherwise 403 and 400, as the step runner answers, each with one `listener` line on stderr that names the Origin
    header or the listener's own Host values). The header and the body go to the wait as they came, and only
    approval-check-resume, in the graph, decides whether they end it. Nothing of a request is printed or logged: the
    header and the body carry the token. Any other method is answered 501 by the base class, and nothing resumes.

    The head and the body of a request are read under one deadline, set when the listener takes the connection:
    LISTEN_REQUEST_SECONDS later, or the server's `until` (wait_until) when that comes first. Both are time.monotonic()
    values, so a step of the wall clock does not move them. A sender that has not sent its whole request by then is
    closed with no reply (the base class ends the request on the TimeoutError), and the listener takes the next one."""

    def log_message(self, format, *args):
        pass

    def setup(self):
        super().setup()
        self.rfile.close()
        self.reader = DeadlineReader(self.connection, self.deadline(LISTEN_REQUEST_SECONDS))
        self.rfile = io.BufferedReader(self.reader)

    def deadline(self, seconds):
        """`seconds` from now, as a time.monotonic() value, and never past the server's `until`."""
        end = time.monotonic() + seconds
        return end if self.server.until is None else min(end, self.server.until)

    def reply(self, code):
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def refuse(self, code):
        """A refusal sent before the request's body is read. Windows answers a socket closed with unread data with a
        reset, which can reach the sender before the reply. So the reply goes first, the write side is shut, and what
        the sender still sends is read and dropped until it closes: at most LISTEN_DRAIN_MAX bytes within
        LISTEN_DRAIN_SECONDS, and never past the server's `until` (wait_until). Past any of them the socket is closed as
        it is. So a refused request holds the one listener for its head (up to LISTEN_REQUEST_SECONDS, see the class)
        and then for up to LISTEN_DRAIN_SECONDS more, and neither goes past wait_until."""
        self.reply(code)
        self.close_connection = True
        self.reader.deadline = self.deadline(LISTEN_DRAIN_SECONDS)
        left = LISTEN_DRAIN_MAX
        try:
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_WR)
            while left > 0:
                chunk = self.rfile.read1(min(left, 65536))
                if not chunk:
                    return
                left -= len(chunk)
        except OSError:
            return

    def do_POST(self):
        if self.path != self.server.answer_path:
            return self.refuse(404)
        lengths = self.headers.get_all("Content-Length") or []
        if self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,9}", lengths[0]):
            return self.refuse(411)
        if int(lengths[0]) > LISTEN_BODY_MAX:
            return self.refuse(413)
        if len(self.headers.get_all("Authorization") or []) > 1:
            return self.refuse(400)
        if len(self.headers.get("Authorization") or "") > LISTEN_AUTH_MAX:
            return self.refuse(431)
        # The step runner's two checks, before the body is read and before approval-check-resume runs or a checkpoint is
        # written: a browser sends Origin on every cross-origin POST, and the signer and curl send none; the Host check
        # stops a DNS rebinding page, which reaches 127.0.0.1 under its own name. A request with no Host or two is refused.
        # Each refusal prints one line, which names only the listener's own Host values, so the operator sees why.
        if self.headers.get("Origin") is not None:
            print(json.dumps({"listener": "a request with an Origin header was refused (403): a web page cannot answer"}),
                  file=sys.stderr)
            return self.refuse(403)
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1 or hosts[0].lower() not in self.server.hosts():
            print(json.dumps({"listener": "a request was refused (400): it needs one Host header of "
                              + ", ".join(sorted(self.server.hosts()))}), file=sys.stderr)
            return self.refuse(400)
        body = self.rfile.read(int(lengths[0]))
        if len(body) != int(lengths[0]):
            return self.reply(400)
        self.server.answered(self, {"authorization": self.headers.get("Authorization"),
                                    "body": body.decode("utf-8", errors="replace")})


class AnswerServer(http.server.HTTPServer):
    """The listener of `resume --listen`: 127.0.0.1 only, one request at a time."""

    def __init__(self, port, path, resume):
        # until: wait_until as a time.monotonic() value, which `listen` sets before each request; None is no end.
        self.answer_path, self.resume, self.result, self.until = path, resume, None, None
        self.refused = 0  # the answers of this wait that approval-check-resume refused
        super().__init__(("127.0.0.1", port), AnswerHandler)

    # link_host: the host of the wait's link, which `listen` sets. handler: the request whose status is not sent yet.
    link_host, handler = "127.0.0.1", None

    def hosts(self):
        """The Host headers the listener takes: the step runner's names (ALLOWED_HOST_NAMES of
        engines/step-runner/step_runner.py) and the link's own host, each with the port it listens on, and also without
        it when the port is 80, since an HTTP client leaves the default port out of Host (the signer's urllib does)."""
        port = self.server_address[1]
        names = {"127.0.0.1", "localhost", "host.docker.internal", self.link_host.lower()}
        return {f"{name}:{port}" for name in names} | (names if port == 80 else set())

    @staticmethod
    def status(ended, ok):
        # 200: a verified answer ended the wait. 410: the wait ran out with no verified token (every request expired).
        # 403: refused, and the wait goes on.
        return 200 if ok else 410 if ended else 403

    def verdict(self, code):
        """Sends `code` to the approver of the request under way, once: a later call sends nothing. An approver that
        closed its socket gets nothing, the night goes on, and the listener prints one line."""
        handler, self.handler = self.handler, None
        if handler is None:
            return
        try:
            handler.reply(code)
        except OSError as e:
            print(json.dumps({"listener": f"the status was not sent: {type(e).__name__}"}), file=sys.stderr)

    def answered(self, handler, answer):
        # The status goes when approval-check-resume has its verdict: `resume` sends it through `verdict` before decide,
        # the fix tests and the fixes write run, and a resume that sends none gets it here, at its end. 500: the run
        # stopped before the verdict. A stop after the verdict ends the listener with the same `stopped` line and exit 1
        # as before the verdict, and sends no second status.
        self.handler = handler
        if self.refused >= LISTEN_REFUSED_MAX:
            # Every refused answer resumed the graph and wrote checkpoints; past the cap none does, valid or not.
            if self.refused == LISTEN_REFUSED_MAX:
                self.refused += 1
                print(json.dumps({"listener": f"{LISTEN_REFUSED_MAX} answers were refused: the listener answers 429 "
                                  "and runs nothing until the wait ends"}), file=sys.stderr)
            return self.verdict(429)
        try:
            st, ended, ok = self.resume(answer)
        except StepStopped as e:
            self.result = ({"stopped": str(e)}, 1)
            return self.verdict(500)
        except Exception as e:  # a traceback could carry the answer
            self.result = ({"stopped": f"the resume failed: {type(e).__name__}"}, 1)
            return self.verdict(500)
        if ended:
            self.result = (st, 0)
        elif not ok:
            self.refused += 1
        self.verdict(self.status(ended, ok))

    def handle_error(self, request, client_address):
        print(json.dumps({"listener": f"a request failed: {sys.exc_info()[0].__name__}"}), file=sys.stderr)


def listen(graph, config, base, thread_id, invoke):
    """resume --listen: take the approver's POST at the wait's link on 127.0.0.1 until the wait's end, and make the call
    with no token at the end, as the n8n Wait at its limit. A refused answer keeps the listener and the same end. The
    call at the end is the listener's decision that the wait ran out (LISTENER_WAKE), so it always goes to decide."""
    def state():
        snap = graph.get_state(config)
        return {"next": list(snap.next), "interrupts": [i.value for i in snap.interrupts]}, snap

    st, snap = state()
    if st["next"] != ["wait_for_approval"]:
        return {"stopped": "the thread does not wait for approval, so there is nothing to listen for"}, 1
    end = parse_end(((snap.values.get("approvals") or {}).get("output") or {}).get("wait_until"))
    if end is None:
        return {"stopped": "the wait has no wait_until, so a listener would never end"}, 1
    link = urllib.parse.urlsplit(resume_link(base, thread_id))
    try:
        port = 80 if link.port is None else link.port
    except ValueError:
        return {"stopped": "the port of --resume-url cannot be read"}, 1
    if link.scheme != "http":
        return {"stopped": "--listen serves plain HTTP, so --resume-url must be an http link"}, 1
    stop = listen_refused(link, port, st["interrupts"], thread_id)
    if stop:
        return {"stopped": stop}, 1

    def resume(answer):
        # The run pauses after wait_for_approval, whose checkpoint holds the verdict of approval-check-resume, and the
        # approver gets the status then. decide, the fix tests and the fixes write run after it, as does the next wait.
        invoke(Command(resume=answer), interrupt_after=["wait_for_approval"])
        st_, snap_ = state()
        ended, ok = st_["next"] != ["wait_for_approval"], verified(snap_.values.get("resume_check") or {})
        server.verdict(server.status(ended, ok))
        invoke(None)
        return state()[0], ended, ok

    try:
        server = AnswerServer(port, link.path or "/", resume)
    except OSError as e:
        return {"stopped": bind_refused(link, port, e)}, 1
    print(json.dumps({"listening": f"http://127.0.0.1:{port}{link.path or '/'}",
                      "wait_until": end.strftime("%Y-%m-%dT%H:%M:%SZ")}), flush=True)
    try:
        server.link_host = link.hostname or server.link_host
        while server.result is None:
            # The wall clock decides when the wait ends, since wait_until is a wall time: it is read here, before each
            # request. Within a request the end is held as time.monotonic(), so a step of the wall clock does not move
            # the deadlines of AnswerHandler; after a step back, the next pass of this loop listens on to wait_until.
            left = (end - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
            if left <= 0:
                break
            server.timeout = left
            server.until = time.monotonic() + left
            server.handle_request()
    finally:
        server.server_close()
    if server.result is not None:
        return server.result
    wake = LISTENER_WAKE.set(True)
    try:
        invoke(Command(resume={"authorization": None, "body": None}))
    except StepStopped as e:
        return {"stopped": str(e)}, 1
    finally:
        LISTENER_WAKE.reset(wake)
    return state()[0], 0


class WrittenLastSaver(SqliteSaver):
    """SqliteSaver whose latest checkpoint of a thread is the one written last, not the one with the highest id.

    LangGraph makes each checkpoint id from the clock, and SqliteSaver reads the highest id as the latest. One process
    keeps its own ids rising, but the next process of a thread (a resume, a listener, a pick-up) starts from the clock
    alone: after the clock steps back, its checkpoints get lower ids than the ones before them, and the highest id is an
    older checkpoint, one whose wait has already ended. The row written last is the one with the highest rowid in the
    file, so the read holds across processes and restarts and reads files written before this class; the ids keep
    LangGraph's format, and a read of a named checkpoint is SqliteSaver's own. `list`, and so `get_state_history`, still
    orders by id: after a step back its first entry is an older checkpoint, not the latest read here; the engine does not
    read the history.
    """

    def get_tuple(self, config):
        if get_checkpoint_id(config):
            return super().get_tuple(config)
        thread, ns = str(config["configurable"]["thread_id"]), config["configurable"].get("checkpoint_ns", "")
        with self.cursor(transaction=False) as cur:
            cur.execute("SELECT checkpoint_id FROM checkpoints WHERE thread_id = ? AND checkpoint_ns = ? "
                        "ORDER BY rowid DESC LIMIT 1", (thread, ns))
            row = cur.fetchone()
        # The config of the answer is the one SqliteSaver gives a read of the latest: the row's keys only.
        return None if row is None else super().get_tuple(
            {"configurable": {"thread_id": thread, "checkpoint_ns": ns, "checkpoint_id": row[0]}})


# The variables that turn LangSmith tracing on. tracing_is_enabled of langsmith/utils.py reads TRACING_V2, then TRACING,
# each under the LANGSMITH_ and the LANGCHAIN_ prefix (get_env_var); the callback manager of langchain_core
# (_configure in langchain_core/callbacks/manager.py) refuses a run that has LANGCHAIN_TRACING or LANGCHAIN_HANDLER set
# while tracing is off, so those two are removed, not set to false.
TRACING_VARIABLES = ("LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING_V2", "LANGSMITH_TRACING", "LANGCHAIN_TRACING",
                     "LANGCHAIN_HANDLER")


def tracing_off():
    """Turns LangSmith tracing off in this process, whatever the shell set, and answers True when the packages' own
    functions say it is off. The state holds the night's reads, the findings and the approver's raw token, so no run of
    the engine uploads it: the tracing variables are removed from the environment, the cache of langsmith's reads of the
    environment is cleared, and langsmith's global switch, which it reads before the environment, is set off."""
    for name in TRACING_VARIABLES:
        os.environ.pop(name, None)
    from langchain_core.tracers.context import _tracing_v2_is_enabled
    from langsmith import run_trees, utils as langsmith_utils
    if hasattr(langsmith_utils.get_env_var, "cache_clear"):
        langsmith_utils.get_env_var.cache_clear()
    run_trees.configure(enabled=False)
    return langsmith_utils.tracing_is_enabled() is False and _tracing_v2_is_enabled() is False


# At import, so a graph that a test builds in its own process is not traced either; main turns it off again.
tracing_off()


def hand_pick_up(graph, config, a):
    """The hand graph's pick-up of a thread that stopped: the link check of a run past the wait, and the ledger reopen of a
    run that stopped at the report write. Returns the stop line, or None."""
    snap = graph.get_state(config)
    # A run past the wait ends with the fixes write, which refuses a link that is not the approval file's, the one the
    # night's requests carry: the link is checked before any step runs.
    if set(snap.next) & {"decide", "fix_tests", "write_fix_results"}:
        stop = link_refused(urllib.parse.urlsplit(resume_link(a.resume_url, a.thread)),
                            [((snap.values or {}).get("approvals") or {}).get("output")], a.thread, "run")
        if stop:
            return f"Not picked up: {stop}"
    # A run that stopped at the report write has its ledger run finished as failed, so write_report is told to open it
    # again before it writes.
    if tuple(graph.get_state(config).next) == ("write_report",):
        graph.update_state(config, {"reopen": True})
    return None


def hand_ended(graph, config):
    """The hand graph's last line after a run that raised no stop: the next nodes and the interrupts. Returns the exit code."""
    snap = graph.get_state(config)
    print(json.dumps({"next": list(snap.next), "interrupts": [i.value for i in snap.interrupts]}))
    return 0


def inside_repo(path):
    """Whether `path` resolves, after symlinks and `..`, to a place inside the repository (#267)."""
    try:
        Path(path).expanduser().resolve().relative_to(ROOT)
        return True
    except ValueError:
        return False


# The stopped line of a --checkpoints path inside the repository: morning_check.py, interpreter.py and change_review.py print it (#267, #271).
IN_REPO_STOP = ("Not run: the checkpoint file holds the claim answer of an on-call night and the approver's token of a "
                "morning-check night, so it lives outside the repository")


def main(argv=None, build=None, pick_up=None, ended=None):
    """The command line. `build`, `pick_up` and `ended` are the hand graph's build_graph, hand_pick_up and hand_ended when
    not given (interpreter.py gives its own)."""
    build, pick_up, ended = build or build_graph, pick_up or hand_pick_up, ended or hand_ended
    if not tracing_off():
        print(json.dumps({"stopped": "Not run: LangSmith tracing is still on after the engine turned it off"}))
        return 1
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("command", choices=["run", "resume", "state"])
    p.add_argument("--checkpoints", required=True, help="the SQLite file that holds the checkpoints")
    p.add_argument("--thread", required=True, help="the id of the run; a rerun with the same id picks up where it stopped")
    p.add_argument("--runner", default="http://127.0.0.1:5199")
    p.add_argument("--key-file", default="~/.step-runner/key")
    p.add_argument("--steps", default=str(ROOT / "engines" / "step-runner" / "steps.json"))
    p.add_argument("--lite-replay", help="Lite's answers from a file, in place of --lite-url")
    p.add_argument("--lite-url", help="Lite's MCP address (Streamable HTTP), such as the recorded Lite of engines/lite-replay; "
                                      "the bearer token is the environment variable LITE_MCP_TOKEN")
    p.add_argument("--request", help="a JSON file with window_hours, window_end, trigger and rerun (run only)")
    p.add_argument("--approval", help="a JSON file with the authorization header of the approver's answer (resume only); "
                                      "the claims are the ones check-resume verifies")
    p.add_argument("--resume-url", default=RESUME_BASE,
                   help="the http or https base of the link that names the wait; give run and resume the same one")
    p.add_argument("--listen", action="store_true",
                   help="resume only: take the approver's POST on 127.0.0.1 at the port and path of the wait's link until "
                        "its wait_until, then end the wait as expired (an http --resume-url)")
    a = p.parse_args(argv)
    if a.listen and (a.command != "resume" or a.approval):
        p.error("--listen goes with resume and without --approval")
    try:
        resume_link(a.resume_url, a.thread)
    except ValueError as e:
        p.error(str(e))
    config = {"configurable": {"thread_id": a.thread}}
    if a.lite_url and a.lite_replay:
        p.error("give --lite-url or --lite-replay, not both")
    # With neither, `lite` is None and the first read of the servers fails after the run window and the ledger start ran,
    # which leaves a started ledger run. `state` runs no node, so it needs no Lite.
    if a.command != "state" and not (a.lite_url or a.lite_replay):
        p.error("give --lite-url or --lite-replay")
    # #267 (R10 of #126): the file holds the claim answer of an on-call night and the approver's raw token of a morning-check
    # night, so a path inside the repository, where a commit could pick it up, is refused before anything is made. This is
    # the one check for morning_check.py and for interpreter.py (its main hands the command line to this main).
    if inside_repo(a.checkpoints):
        print(json.dumps({"stopped": IN_REPO_STOP}))
        return 1
    # Every command (run, resume, resume --listen, state) checks the token here, before any request and before the
    # checkpoint file is opened.
    refused = lite_token_refused(os.environ.get("LITE_MCP_TOKEN", "")) if a.lite_url else None
    if refused:
        print(json.dumps({"stopped": refused}))
        return 1
    try:
        lite = (LiteMCP(a.lite_url, os.environ.get("LITE_MCP_TOKEN", "")) if a.lite_url
                else LiteReplay(a.lite_replay) if a.lite_replay else None)
    except (OSError, ValueError, RecursionError) as e:
        # A replay file that is not there or not JSON: one line, as --request and --approval, and no file text.
        print(json.dumps({"stopped": f"--lite-replay not read: {type(e).__name__}"}))
        return 1
    try:
        conn = checkpoint_file(a.checkpoints, a.command)
    except CheckpointRefused as e:
        print(json.dumps({"stopped": str(e)}))
        return 1
    except sqlite3.Error as e:
        print(json.dumps({"stopped": f"Checkpoint file not opened: {type(e).__name__}: {e}"}))
        return 1
    with closing(conn):
        saver = WrittenLastSaver(conn)
        try:
            runner = Runner(a.runner, a.key_file, a.steps) if a.command != "state" else None
        except KeyFileUnread as e:
            print(json.dumps({"stopped": str(e)}))
            return 1
        graph = build(runner, lite, a.thread, a.resume_url).compile(checkpointer=saver)
        if a.command == "state":
            snap = graph.get_state(config)
            print(json.dumps({"next": list(snap.next), "interrupts": [i.value for i in snap.interrupts]}))
            return 0
        if a.listen:
            result, code = listen(graph, config, a.resume_url, a.thread, lambda arg, **kw: graph.invoke(arg, config, durability="sync", **kw))
            print(json.dumps(result))
            return code
        if a.command == "resume":
            # Only a thread that waits for approval is resumed. A thread that never ran (a typo in --thread), one that
            # finished and one that stopped at another node run no step: `run` picks up a run that stopped.
            snap = graph.get_state(config)
            waits_at = list(snap.next)
            if waits_at != ["wait_for_approval"]:
                print(json.dumps({"stopped": f"Not resumed: the thread does not wait for approval (next: "
                                             f"{json.dumps(waits_at)}); `run` picks up a run that stopped"}))
                return 1
            # The fixes write refuses an approval file whose link is not the run's, after the fix tests: the link is
            # checked before any step runs.
            stop = link_refused(urllib.parse.urlsplit(resume_link(a.resume_url, a.thread)),
                                [i.value for i in snap.interrupts], a.thread)
            if stop:
                print(json.dumps({"stopped": f"Not resumed: {stop}"}))
                return 1
            # No file sends an empty answer, which LangGraph 1.2.25 reads as an empty resume map: the run keeps waiting
            # and no node runs. Command(resume=None) fails inside LangGraph 1.2.25 with UnboundLocalError.
            answer, bad = json_object_file(a.approval, "--approval") if a.approval else ({}, None)
            if bad:
                print(json.dumps({"stopped": bad}))
                return 1
            arg = Command(resume=answer)
        elif graph.get_state(config).next:
            # A pick-up from the checkpoint.
            stop = pick_up(graph, config, a)
            if stop:
                print(json.dumps({"stopped": stop}))
                return 1
            arg = None
        elif graph.get_state(config).created_at is not None:
            # A thread that finished keeps its night and its resume link: a new night needs a new --thread.
            print(json.dumps({"stopped": "Not run: the thread finished; a new run needs a new --thread"}))
            return 1
        else:
            request, bad = json_object_file(a.request, "--request") if a.request else ({}, None)
            if bad:
                print(json.dumps({"stopped": bad}))
                return 1
            arg = {"request": request}
        try:
            # Each checkpoint is on disk before the next node starts, so a file that cannot be written stops the run at
            # the node whose checkpoint is the last one saved.
            graph.invoke(arg, config, durability="sync")
        except StepStopped as e:
            print(json.dumps({"stopped": str(e)}))
            return 1
        return ended(graph, config)


def main_or_stopped(argv=None, **graph):
    """main, with an error of the SQLite file (locked, read-only, not a database) as a `stopped` line and exit 1."""
    try:
        return main(argv, **graph)
    except sqlite3.Error as e:
        print(json.dumps({"stopped": f"Checkpoint file error: {type(e).__name__}: {e}"}))
        return 1


if __name__ == "__main__":
    sys.exit(main_or_stopped())
