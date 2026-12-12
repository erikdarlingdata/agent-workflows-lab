"""One call of a Lite tool over MCP (JSON-RPC over HTTP), as the n8n MCP Client steps make it.

It gives back the MCP result as Lite gave it, with each text block of its content list parsed when it holds JSON, which is
what an MCP client step hands over and what the morning-check steps read. In a result with isError true, the text of each
text block is then cleaned as the message of a JSON-RPC error is, with no cut (see cleaned). Content that is not a list is
left as Lite gave it, and nothing in it is parsed. A call that failed gives {"error": {"message": ...}}, like an n8n step
with "On Error: continue". With is_error_fails true, a result that LangGraph's LiteMCP reads as a failed call is a failed
call too: {"error": {"message": ...}, "result_failed": True}, with the text that LangGraph's LiteMCP writes for it, as
the step list_servers.py then reads and cuts it (#653). Those are a result with isError true, content that is not a list, no text block, and a first text that is not a
string or not JSON (see failed_text). Only "List servers" sets it. With it, the token is hidden on every path of the
result: in the message of a refusal and in each string of a result read as data too, with the token step of failed_text
(#696). It uses no proxy and follows no redirect, so the token
goes to lite_url only (#485). A token that is not printable ASCII with no space, on one line, is refused before any
request (#525). So is a token of more than 1,024 characters (#547). An answer of more than LITE_ANSWER_MAX_BYTES is a
failed call, with none of its text (#34). timeout_seconds limits each read of the socket and the whole call: an answer that
is not whole by then is a failed call. It decides nothing about the morning check.

The script is inline in the flow and uses the standard library only, as every script of the flow does, so it cannot
import the hide step of engines/morning-check/mc_common.py: the workers have no copy of the repository, and a workspace
script needs uv on the workers.
"""
import functools
import http.client
import json
import re
import socket
import threading
import time
import unicodedata
import urllib.error
import urllib.request

# The Unicode categories that are written as escapes: controls (Cc), format characters such as U+202E, which turns the
# text after it around (Cf), surrogates (Cs), private use (Co), unassigned (Cn), and the line and paragraph separators
# (Zl, Zp). Some characters of other categories also show as nothing, such as U+3164 (Lo), U+FE0F (Mn) and U+2800 (So),
# and they stay as they are (field-1's review of PR 366).
HIDDEN = {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"}
# What the Lite token may be (#525): printable ASCII with no space, on one line. It is checked as it is, with no strip,
# so a space or a line break at either end is refused. read_token in engines/step-runner/agents/claude_cli.py strips
# the token first. read_token also checks the shape rule TOKEN_SHAPE, which refuses a quote, an apostrophe and a
# backslash, and takes 1,024 characters at most, as this rule does. This rule takes the three, because without_token
# finds the forms in which JSON and repr write them. Lite gets a folded line, a tab or a NUL in the header as it is,
# and the search for the token can miss the form in which Lite writes such a character back. The rule takes 1 to 1,024 characters (#547). token_pattern has a group for each
# character of the token, so the build of the pattern grows with the token, and with a token of 1 MB it did not end in
# 30 s. A longer token gets TOKEN_REFUSED too.
TOKEN_SHAPE = re.compile(r"[\x21-\x7e]{1,1024}")
TOKEN_REFUSED = "the Lite token is not printable ASCII with no space, on one line"
# The most bytes of one Lite answer that the step reads, and the most bytes of one read (#34). These are
# LITE_ANSWER_MAX_BYTES and the block of LangGraph's LiteMCP. The largest page of the recorded nights in
# `engines/lite-replay` is under 200 KB, so 8 MiB is far above a page that Lite gives.
LITE_ANSWER_MAX_BYTES = 8 * 1024 * 1024
READ_BLOCK_BYTES = 64 * 1024


class FollowNoRedirect(urllib.request.HTTPRedirectHandler):
    """Follows no redirect. urllib's own handler follows a 302 or a 303 as a GET with the same headers, so it would send the
    token to the new address, which can be another host. With no new request, urllib raises the answer as an HTTPError."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class CallClock:
    """The time of the whole call (C3-2 and M1 of PR 377). A timer for the whole time sets `expired` and shuts down the socket of
    the connection, so any read that is blocked on it ends, in any phase: the status line and each header, which a server can send
    a byte at a time (http.client takes a line of 64 KiB and 100 headers, each byte under the time of a read), as well as the body.
    A shutdown from the timer's thread works on Windows, where signal.setitimer does not exist. A socket that is opened after the
    time is up is shut down at once. The connect itself is not cut: it ends at the time of one connect."""

    def __init__(self, seconds):
        self.expired = False
        self._sock = None
        self._lock = threading.Lock()
        self._timer = threading.Timer(seconds, self._fire)
        self._timer.daemon = True

    def start(self):
        self._timer.start()

    def stop(self):
        self._timer.cancel()

    def _fire(self):
        with self._lock:
            self.expired = True
            sock = self._sock
        self._cut(sock)

    def watch(self, sock):
        with self._lock:
            self._sock = sock
            late = self.expired
        if late:
            self._cut(sock)

    @staticmethod
    def _cut(sock):
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # the other side has closed it already


class WatchedMixin:
    """A connection that hands its socket to the clock of the call, once it is connected (and after the TLS wrap, for https)."""

    def __init__(self, *args, clock, **kwargs):
        super().__init__(*args, **kwargs)
        self.clock = clock

    def connect(self):
        super().connect()
        self.clock.watch(self.sock)


class WatchedHTTPConnection(WatchedMixin, http.client.HTTPConnection):
    pass


class WatchedHTTPSConnection(WatchedMixin, http.client.HTTPSConnection):
    pass


class WatchedHTTPHandler(urllib.request.HTTPHandler):
    handler_order = 400  # urllib's own handlers are 500, and the first handler that opens the request wins

    def __init__(self, clock):
        super().__init__()
        self.clock = clock

    def http_open(self, req):
        return self.do_open(functools.partial(WatchedHTTPConnection, clock=self.clock), req)


class WatchedHTTPSHandler(urllib.request.HTTPSHandler):
    handler_order = 400

    def __init__(self, clock):
        super().__init__()
        self.clock = clock

    def https_open(self, req):
        return self.do_open(functools.partial(WatchedHTTPSConnection, clock=self.clock), req, context=self._context)


def shown(text):
    """The text with each character of a HIDDEN category written as \\uXXXX, or as \\U00XXXXXX above U+FFFF."""
    return "".join((f"\\u{ord(c):04x}" if ord(c) <= 0xFFFF else f"\\U{ord(c):08x}") if unicodedata.category(c) in HIDDEN else c
                   for c in text)


# The finder of a token split by a run of format characters or written as escapes: the functions of
# engines/morning-check/mc_common.py from format_characters to split_token_regex, as they are there (#620). The
# script cannot import mc_common, so the case split-same-as-mc-common of tests/flow_support.py checks that both give the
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


def json_forms(c):
    """The ways in which a JSON string can write the character c of the token: as it is, but \\" for a quote and \\\\ for a
    backslash, also \\/ for a slash, and \\uXXXX of c in either letter case."""
    forms = {f"\\u{ord(x):04x}" for x in (c.lower(), c.upper())}
    forms.add({'"': '\\"', "\\": "\\\\"}.get(c, c))
    if c == "/":
        forms.add("\\/")
    return forms


def repr_forms(c):
    """The ways in which Python's repr can write the character c of the token in a string: \\\\ for a backslash, an
    apostrophe as it is or as \\' (repr writes \\' when the string holds both kinds of quote), and any other c as it is."""
    return {"\\": {"\\\\"}, "'": {"'", "\\'"}}.get(c, {c})


def split_fits(token):
    """True when the token is of TOKEN_SHAPE and holds no written form of a format character, such as the text \\u200b,
    \\U000e0001 or %E2%80%8B, in any letter case (#620). This rule is Windmill's own. In a token that holds such a form,
    a run of split_token_regex between two characters and the characters of the token can read the same text, so a
    search that fails takes time that grows about 15 times with each 2 more such forms: 12 of them took 15 s of CPU time
    on a text of 146 characters. Such a token is found in the forms of this engine and as it is, as before #620. The
    check reads the u of \\u and \\U in either letter case, with the locks of ESCAPE_U and ESCAPE_BIG_U taken off. The
    finder reads each character of the token in either letter case, so a token that holds the text \\U200B reads the
    text \\u200b, and 12 such forms took 16 s too (erik-session's review of PR 18)."""
    return bool(TOKEN_SHAPE.fullmatch(token)) and re.search(format_run_unit().replace("(?-i:", "(?:"), token, re.IGNORECASE) is None


def tail_pattern(token):
    """The last alternative of the patterns of the token: split_token_regex when split_fits, which holds the token as it
    is, else the token as it is (#620)."""
    return split_token_regex(token) if split_fits(token) else re.escape(token)


def token_pattern(token):
    """The pattern that finds the token in a text that Lite wrote: in the forms of JSON and of repr, then in the forms of
    split_token_regex, the finder of mc_common.py, which holds the token as it is (#525, #620). The token is printable
    ASCII with no space (TOKEN_SHAPE). So the token is also found with a run of format characters (Unicode category Cf:
    raw, as \\uXXXX, \\UXXXXXXXX, a pair of JSON surrogates or %XX bytes) between any two of its characters, and with
    each character as \\uXXXX, \\UXXXXXXXX or %XX, in the letter cases of the character. A slash is also found as \\/,
    as PR 714 writes the finder (#698). The forms of this engine come first, the reverse of LangGraph's order: a JSON or
    repr echo of a token that ends in a backslash writes it as \\\\, and the split finder, which reads one backslash,
    would end its match before the second one and leave it shown. Each
    form is one pattern. In it, no way to write one character is the start of another way, so at most one way fits at
    each place, and a search that fails takes linear time. A text that mixes the forms, such as a JSON \\" and a
    backslash as it is, is not found, nor is a run of format characters beside a \\" or a \\\\ of JSON or of repr."""
    forms = ["".join("(?:" + "|".join(map(re.escape, sorted(spell(c)))) + ")" for c in token)
             for spell in (json_forms, repr_forms)]
    return "|".join(forms + [tail_pattern(token)])


@functools.lru_cache(maxsize=8, typed=True)
def token_regex(token):
    """token_pattern of the token, compiled in any letter case. It is built once for each token, not for each string that
    walked visits. With a build for each string, an isError text that is a list of 40,000 short strings took seconds of
    CPU time. typed keeps a subclass of str apart from a str with the same text."""
    return re.compile(token_pattern(token), re.IGNORECASE)


def without_token(text, token):
    """The text with the token replaced by [hidden] in any letter case, in each form of token_pattern. An empty token
    hides nothing."""
    return token_regex(token).sub("[hidden]", text) if token else text


# The text of a block whose inner object json.dumps cannot write back, so that no step parses an inner level that was not
# cleaned. Python 3.12 writes back any object that json.loads gave. Python 3.10 counts both against one recursion limit.
TOO_DEEP = "the text of the error is JSON nested too deep to write back"


def cleaned(text, token):
    """The text of a text block of an isError result, which can hold the token and hidden characters, as the message of a
    JSON-RPC error can (#378). lite_call has parsed the text once. A text that is still a string is parsed once more, as
    mc_common.unwrap parses it. When that gives an object, the only thing unwrap reads there, the object is walked and
    written back with json.dumps, ensure_ascii False. So the two levels that unwrap and classify read are cleaned, and a
    JSON escape of the token or of a hidden character is found at either level. No step reads a third level. Any other
    string, and an object or a list, is walked as it is. Nothing is cut, so the result keeps the shape that later steps
    read."""
    if not isinstance(text, str):
        return walked(text, token)
    try:
        inner = json.loads(text)
    except (ValueError, RecursionError):
        inner = None
    if not isinstance(inner, dict):
        return shown(without_token(text, token))
    try:
        return json.dumps(walked(inner, token), ensure_ascii=False)
    except RecursionError:
        return TOO_DEEP


def walked(value, token):
    """The value with each string in it, the keys of an object too, through the token step and then the escapes of shown.
    Two keys that clean to one text keep one key, with the value of the later one in Lite's order, at the place of the
    first, as json.loads keeps a key that is written twice. The walk keeps a list of what is left, with no recursion,
    because json.loads can give an object nested deeper than the recursion limit of Python."""
    if isinstance(value, str):
        return shown(without_token(value, token))
    todo = [value]
    while todo:
        node = todo.pop()
        if isinstance(node, list):
            for i, item in enumerate(node):
                if isinstance(item, str):
                    node[i] = shown(without_token(item, token))
                elif isinstance(item, (list, dict)):
                    todo.append(item)
        elif isinstance(node, dict):
            items = list(node.items())
            node.clear()
            for key, item in items:
                if isinstance(item, str):
                    item = shown(without_token(item, token))
                elif isinstance(item, (list, dict)):
                    todo.append(item)
                node[shown(without_token(key, token))] = item
    return value


def refusal_text(err, token="", wide=False):
    """Only the code and the message of a JSON-RPC error, each when it is of its own type (field-1's merge review of PR 349).
    The code is kept when it is an integer whose absolute value is below 2**63. The message gets the token replaced by
    [hidden] in any letter case, then is cut to its first 200 characters, and then shows each HIDDEN character as an escape.
    With wide, the token step is the one of hidden_as_langgraph, which also finds the token %-encoded and written twice
    (#696). Only the step that sets is_error_fails asks for it."""
    if not isinstance(err, dict):
        return "the error is not an object"
    code, message = err.get("code"), err.get("message")
    parts = [str(code)] if isinstance(code, int) and not isinstance(code, bool) and abs(code) < 2 ** 63 else []
    if isinstance(message, str):
        # Before the cut, so that a token that the cut would split is still found whole.
        parts.append(shown((hidden_as_langgraph if wide else without_token)(message, token)[:200]))
    return " ".join(parts) or "the error has no code or message"


# The bounds and the texts of LangGraph's read of an isError result, from engines/langgraph/morning_check.py (#653).
WALK_DEPTH, WALK_SIZE = 32, 10000
TEXT_TOO_BIG = "[a text nested more than 32 levels deep or holding more than 10000 values: not shown]"
# An escape that shown writes, and a backslash-u that Lite wrote itself, as cut_whole_escapes finds them.
ESCAPE = re.compile(r"\\u[0-9a-f]{4}|\\U[0-9a-f]{8}")


def percent_forms(c):
    """percent_forms of LangGraph: %XX of the UTF-8 bytes of the character c of the token, and c as it is when c is not a
    percent sign."""
    return {"".join(f"%{b:02x}" for b in c.encode("utf-8"))} | ({c} if c != "%" else set())


def json_twice_forms(c):
    """json_twice_forms of LangGraph: each way of json_forms written again as JSON writes it."""
    return {json.dumps(f)[1:-1] for f in json_forms(c)}


def percent_twice_forms(c):
    """percent_twice_forms of LangGraph: each way of percent_forms with its percent signs encoded again."""
    return {f.replace("%", "%25") for f in percent_forms(c)}


@functools.lru_cache(maxsize=8, typed=True)
def wide_token_regex(token):
    """The token in the forms of token_pattern of LangGraph: its own forms, in its order, then in the form of repr, then
    in the forms of split_token_regex, which holds the token as it is, in any letter case (#653, #620). The split finder
    comes last for the reason that token_pattern gives. Each form is one pattern, as in token_pattern. repr writes a
    token that LangGraph takes as it is, so for such a token this finds what LangGraph finds. The other Lite calls keep
    token_regex."""
    forms = ["".join("(?:" + "|".join(map(re.escape, sorted(spell(c)))) + ")" for c in token)
             for spell in (json_forms, percent_forms, json_twice_forms, percent_twice_forms, repr_forms)]
    return re.compile("|".join(forms + [tail_pattern(token)]), re.IGNORECASE)


def hidden_as_langgraph(text, token):
    """The text with the token replaced by [hidden], in each form of wide_token_regex. An empty token hides nothing."""
    return wide_token_regex(token).sub("[hidden]", text) if token else text


def token_hidden(value, token):
    """The value of a result that the step reads as data, with the token hidden by hidden_as_langgraph in each string of
    it, the keys of an object too, and nothing else changed (#696). Two keys that hide to one text keep one key, with
    the value of the later one. The walk keeps a list of what is left, with no recursion, as walked does."""
    if isinstance(value, str):
        return hidden_as_langgraph(value, token)
    todo = [value] if isinstance(value, (list, dict)) else []
    while todo:
        node = todo.pop()
        pairs = list(node.items()) if isinstance(node, dict) else list(enumerate(node))
        if isinstance(node, dict):
            node.clear()
        for place, item in pairs:
            if isinstance(item, str):
                item = hidden_as_langgraph(item, token)
            elif isinstance(item, (list, dict)):
                todo.append(item)
            node[hidden_as_langgraph(place, token) if isinstance(node, dict) else place] = item
    return value


def one_line(text, limit, token):
    """one_line of LangGraph: the text with the token hidden, then cut to `limit` characters counted after the escapes of
    shown. An escape that would pass the limit is left out whole."""
    kept, size = [], 0
    for c in hidden_as_langgraph(str(text), token)[:limit]:
        piece = shown(c)
        if size + len(piece) > limit:
            break
        kept.append(piece)
        size += len(piece)
    return "".join(kept)


def cut_whole_escapes(text, limit):
    """cut_whole_escapes of engines/morning-check/mc_common.py (the one LangGraph uses): the first `limit` characters of the text, or fewer, so that an escape that the cut
    would split is left out whole."""
    for m in ESCAPE.finditer(text, 0, limit + 10):
        if m.start() < limit < m.end():
            return text[:m.start()]
    return text[:limit]


def repr_text(value, token):
    """token_walked of LangGraph, for a block whose text is not a string: the str of the value with the token hidden in each
    string of it first, keys too. Two keys that hide to one text keep one key, with the later value. A value past level
    WALK_DEPTH, or more than WALK_SIZE values in all, gives TEXT_TOO_BIG. A number, a boolean and None stay as they are,
    and json.loads gives no other type."""
    seen = 0

    def walk(node, depth):
        nonlocal seen
        seen += 1
        if seen > WALK_SIZE or depth > WALK_DEPTH:
            raise OverflowError
        if isinstance(node, str):
            return hidden_as_langgraph(node, token)
        if isinstance(node, dict):
            return {walk(k, depth + 1): walk(v, depth + 1) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(item, depth + 1) for item in node]
        return node

    try:
        return str(walk(value, 0))
    except (OverflowError, RecursionError):
        return TEXT_TOO_BIG


def failed_text(result, tool, token):
    """None when LangGraph's LiteMCP reads the result as data. Else the text that LangGraph's LiteMCP writes, with the cut that
    list_servers.py makes, after "list_servers answered error: " (#653). The tests are those of LiteMCP, in its order. Content that is not a list gives
    a fixed text. Then isError true, no text block, or a first text that is not a string gives the first text, or
    repr_text of it, and one_line at 300. With no text block, that text is a fixed text. Then a first text that is not
    JSON gives a fixed text. The text then goes through one_line at 300 once more, and cut_whole_escapes at 200, as
    list_servers.py cuts what LiteMCP gave."""
    content = result.get("content")
    if not isinstance(content, list):
        said = f"the content in the result of {tool} is not a list"
    else:
        texts = [b.get("text") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        if result.get("isError") is True or not texts or not isinstance(texts[0], str):
            first = texts[0] if texts else f"{tool} gave no text"
            said = one_line(first if isinstance(first, str) else repr_text(first, token), 300, token)
        else:
            try:
                json.loads(texts[0])
            except (ValueError, RecursionError):
                said = f"the text of {tool} is not JSON"
            else:
                return None
    return cut_whole_escapes(one_line(said, 300, token), 200)


def main(tool: str, arguments: str, lite_url: str, lite_token: str, timeout_seconds: int = 60,
         is_error_fails: bool = False, answer_only: bool = False):
    """With answer_only true (every tool entry of a flow built from a workflow file, GW36 of #148) the call gives what LangGraph's
    LiteMCP gives: the first text block of the result, parsed (any JSON value), and for a failed call {"status": "error", "message":
    ...}. A call fails there as is_error_fails reads it (isError true, content that is not a list, no text block, a first text that is
    not a string or not JSON), and a failed call of any other kind (no answer, a refusal, a redirect, an answer over the limit) fails
    the same way, with the message that the call gave."""
    # The arguments come as one JSON text (workflow_flow.data), so that no collected string is an argument the worker could read as a
    # reference to a variable (a value that is not text, such as a dict, is used as it is: the tests call the step so).
    if isinstance(arguments, str):
        arguments = json.loads(arguments)
    result = call(tool, arguments, lite_url, lite_token, timeout_seconds, True if answer_only is True else is_error_fails)
    if answer_only is not True:
        return result
    if isinstance(result, dict) and isinstance(result.get("error"), dict) and set(result) <= {"error", "result_failed"}:
        return {"status": "error", "message": result["error"].get("message")}
    content = result.get("content") if isinstance(result, dict) else None
    texts = [b.get("text") for b in content or [] if isinstance(b, dict) and b.get("type") == "text"]
    return texts[0]


def call(tool: str, arguments: dict, lite_url: str, lite_token: str, timeout_seconds: int = 60,
         is_error_fails: bool = False):
    # Before the request, so that no header with such a token goes out. A subclass of str is refused too, because its own
    # methods could give the token step another text than the one in the header.
    if type(lite_token) is not str or not TOKEN_SHAPE.fullmatch(lite_token):
        return {"error": {"message": TOKEN_REFUSED}}
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": arguments}}).encode("utf-8")
    headers = {"Authorization": "Bearer " + lite_token, "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}
    # timeout_seconds is also the time of the whole call, from here to the last byte of the answer: it is the limit of each
    # socket read, which a server that sends a byte now and then never reaches, so the call would have no end. The clock
    # ends a read that is blocked in any phase (the status line, a header, the body) by shutting its socket down.
    deadline = time.monotonic() + timeout_seconds
    clock = CallClock(timeout_seconds)
    out_of_time = {"error": {"message": f"Lite did not finish its answer to {tool} within {timeout_seconds} seconds"}}
    clock.start()
    try:
        # The empty ProxyHandler keeps the token off any proxy that the environment of the job names (#485).
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), FollowNoRedirect)
        # Their handler_order puts them before the default http and https handlers, which then are never reached.
        opener.add_handler(WatchedHTTPHandler(clock))
        opener.add_handler(WatchedHTTPSHandler(clock))
        with opener.open(urllib.request.Request(lite_url, body, headers), timeout=timeout_seconds) as answer:
            # One byte past the cap is read, so an answer over it is told from one that ends at it (#34). The worker is a
            # long-lived process, so the size of the answer is bounded here. The reads are of 64 KiB at most. A single read
            # of a chunked answer makes a bytes object for each chunk before it joins them. read1 makes at most one read of
            # the socket, where read(n) goes on until it has n bytes, so the deadline is checked after every read that
            # the socket gives and not once for 64 KiB.
            blocks, got = [], 0
            while got <= LITE_ANSWER_MAX_BYTES:
                block = answer.read1(min(READ_BLOCK_BYTES, LITE_ANSWER_MAX_BYTES + 1 - got))
                if not block:
                    # A shut-down socket reads as the end of an answer that has no Content-Length.
                    if clock.expired:
                        return out_of_time
                    break
                blocks.append(block)
                got += len(block)
                if clock.expired or time.monotonic() >= deadline:
                    return out_of_time
            if got > LITE_ANSWER_MAX_BYTES:
                return {"error": {"message": f"Lite's answer to {tool} is over {LITE_ANSWER_MAX_BYTES} bytes"}}
            raw = b"".join(blocks)
            # A read with no size raises IncompleteRead for a body shorter than its Content-Length. A read of n bytes does
            # not. The bytes still owed are left in `length`, so the same error is raised here.
            if getattr(answer, "length", None):
                raise http.client.IncompleteRead(raw, answer.length)
            text = raw.decode("utf-8")
    except urllib.error.HTTPError as refused:
        refused.close()
        if 300 <= refused.code < 400:
            # The new address is not given: it can hold a user and a password.
            return {"error": {"message": f"Lite answered {refused.code}, a redirect, and the step follows no redirect"}}
        return {"error": {"message": f"Lite answered {refused.code}"}}
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as problem:
        # What http.client makes of an answer that the clock cut (a bad status line, an incomplete read) is not the cause.
        if clock.expired:
            return out_of_time
        return {"error": {"message": f"Lite did not answer: {problem.__class__.__name__}"}}
    finally:
        clock.stop()
    data =[line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
    try:
        doc = json.loads(data[0] if data else text)
    except (ValueError, RecursionError):
        return {"error": {"message": "Lite's answer is not JSON"}}
    # No other text of the answer goes into the message (field-1's second review of PR 330).
    if not isinstance(doc, dict):
        return {"error": {"message": "Lite's answer is JSON but not an object"}}
    if "error" in doc:
        return {"error": {"message": f"Lite refused the call of {tool}: "
                                     f"{refusal_text(doc['error'], lite_token, is_error_fails is True)}"}}
    result = doc.get("result")
    if not isinstance(result, dict):
        return {"error": {"message": f"the answer of {tool} has no result"}}
    # A step that sets is_error_fails reads a result as a failed call where LangGraph's LiteMCP does, isError true among
    # them (#653). Before the parse, so the text is the one that Lite wrote.
    if is_error_fails is True:
        failed = failed_text(result, tool, lite_token)
        if failed is not None:
            return {"error": {"message": failed}, "result_failed": True}
    # Only a list is content. A number, true, a string or an object is left as it is, as when there is no content.
    content = result.get("content")
    for block in content if isinstance(content, list) else []:
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            try:
                block["text"] = json.loads(block["text"])
            except (ValueError, RecursionError):
                pass
        # After the parse. LangGraph's LiteMCP hides the token on this path too (PR 371), and isError is read as it reads it.
        if result.get("isError") is True and isinstance(block, dict) and block.get("type") == "text" and "text" in block:
            block["text"] = cleaned(block["text"], lite_token)
    # A step that sets is_error_fails hands on no token on any path: its result is a step result that anyone who can open
    # the run can read (#696).
    if is_error_fails is True:
        return token_hidden(result, lite_token)
    return result
