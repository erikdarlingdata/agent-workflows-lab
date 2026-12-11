"""A recorded Lite: an MCP server that answers the tool calls of the morning check from one authored night.

    python engines/lite-replay/lite_replay.py [--port 5161] [--night lab-night-1]

It is for an engine that cannot reach Lite. It speaks the part of MCP Streamable HTTP that the two clients of the lab use
(the Claude CLI, and the client in engines/step-runner/agents/claude_cli.py), over POST with JSON-RPC and plain JSON
answers: initialize, notifications/initialized (202, no body), ping, tools/list and tools/call. GET and DELETE answer 405.
A request with no `Authorization: Bearer <token>` header answers 401, as Lite does. Any token is accepted, because the
data is test data.

A night is a folder, nights/<night>/, with one file for each tool: <tool>.json. A file maps a key to the text result of
the tool. The key is `<server_name>/<collector_name>` for a call that names a collector, else `<server_name>`, else `_`
for a tool with no server argument. A value that is text is the result as it is, and any other value is written as JSON.
A call with no recording answers a tool result with `isError` true that names the tool and the server, never an empty
result. A tool that tools/list does not hold answers JSON-RPC error -32602.

The night holds one window, in nights/<night>/night.json: `as_of`, `hours_back` and the `query_id` that the night is about (no
tool takes it: Lite's duration trends sum across every query, #204). A call to a tool whose input schema has as_of or hours_back
must send the recorded value, or it gets
the same kind of error result, whose text names the window of the night (#227). `as_of` is compared as an instant, so
`2026-01-15T06:00:00Z`, `2026-01-15T06:00:00+00:00` and `2026-01-15T01:00:00-05:00` are one value. Without this a read for
another window would get the answer of this night, and a wiring that reads the wrong window would report "nothing found"
for a night that it did not read.

night.json also holds `captured_at`, the time inside the window when the night's state was read, and the answer of
get_server_config gives it back as its `captured_at`. The morning check takes the read time of the blocked process
threshold from there. A live Lite gives `captured_at` too, but it is the time Lite last connected to the server, not a
time of the night (#603). An answer with no `captured_at` is read at the clock of the check (#471). A recorded get_server_config answer
that holds its own captured_at keeps it. A night whose captured_at is missing, not a time with an offset in the form that
the morning check reads (mc_common.parse_time: 2026-01-15T05:30:00Z, a fraction and an offset such as -05:00 allowed), or
outside the window is refused at start.

An incident night (#132) is a night folder that also holds `investigation.json`. It adds the three investigation tools of
tools-investigation.json to tools/list (list_investigation_requests, claim_investigation_request and
submit_investigation_report), and those three keep state: the claim answers `claimed` the first time and `already_claimed`
after, and the submit answers `reported` the first time and `already_reported` after and writes the arguments it got to the
file of --submit-file. The state is held by the Replay (one per process), or in the file of --state-file when one is given,
so a test chooses whether two runs share it: one replay at a time, a second replay or process takes the file only after the
first has stopped. A night with no `investigation.json` has none of this: its tools/list and its
answers are what they were before.

The arguments of a call are read as Lite reads them (#197). A tool lists `server_name` as optional where Lite's is optional: a call
with no name takes the one enabled server of the night, and a night with several or none answers Lite's `invalid` (a tool that only
filters by the name, get_collector_schedules, takes no default). A call that leaves out a required argument gets the answer of
Lite's argument filter with `isError` true, and get_query_store_duration_trend and get_query_duration_trend refuse a key that
they do not list, as that filter does, in Lite's words (a near miss, the letter-case note, #204). get_wait_trend checks `hours_back` against Lite's 1 to 168 before the width, and reads a `bucket_minutes` of digits in text.

get_wait_trend is Lite's on every night (#185): `wait_type` is required and `bucket_minutes` is optional, the recordings are keyed
`<server>/<wait type>`, a call with a `bucket_minutes` that Lite refuses answers `invalid`, and a wait
type that the night does not hold, on a server that it does, answers `empty`. A night holds one width of bucket, the one Lite
chooses for its window (WAIT_TREND_AUTO_POINTS), so a call that names another width is told which one the night holds.

A change night (#174) is a night folder that also holds `change.json`: {server, setting, change_time}. It adds no tool: the four
change reads are in tools.json like every other read, and the marker replaces nothing in tools/list or in the wait type key. It
makes the replay refuse the night at start unless its recordings agree with each other (CHANGE_RULES). A night with no
`change.json` has none of this.

`log_windows` (off by default, #147 part 9a) answers a get_collection_log call for a window inside the night's window: the
recorded runs with a collection_time from as_of - hours_back to as_of, both edges in, as Lite reads its log, newest first and
cut at `limit` (Lite's default 200) with `truncated` true when more runs were in the window. A window with no run gets Lite's
`empty` envelope. Only a recording that is a page of runs is cut this way. A window that is not inside the night, and every
other tool, keep the window error above. Only the reference driver of the change review file turns it on.

The server binds to 127.0.0.1 only, and answers 400 to a request whose Host header is not 127.0.0.1 or localhost, as Lite
does, so an engine that works here also works against Lite. Python 3.10 or later, standard library only.
"""
import argparse
import ipaddress
import json
import os
import re
import sys
import tempfile
import threading
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
NIGHTS = HERE / "nights"
DEFAULT_PORT = 5161
DEFAULT_NIGHT = "lab-night-1"
MAX_BODY = 1_000_000
PROTOCOL_VERSION = "2025-03-26"
NO_SERVER = "(no server_name)"
NIGHT_FILE = "night.json"
INVESTIGATION_FILE = "investigation.json"
INVESTIGATION_TOOLS_FILE = "tools-investigation.json"
LIST_TOOL, CLAIM_TOOL, SUBMIT_TOOL = "list_investigation_requests", "claim_investigation_request", "submit_investigation_report"
INVESTIGATION_TOOLS = (LIST_TOOL, CLAIM_TOOL, SUBMIT_TOOL)
CHANGE_FILE = "change.json"
WAIT_TREND_TOOL = "get_wait_trend"
SERVER_PROPERTIES_TOOL = "get_server_properties"
# A tool whose tools.json lists a server_name that is not required takes no name as Lite does (#188, #197): the one enabled
# server of the night is the default. These tools take a server_name that only narrows the answer (Lite's
# McpCollectorScheduleTools.GetCollectorSchedules reads no name as every scope), so a call with no name is not resolved here.
SERVER_FILTER_TOOLS = ("get_collector_schedules",)
# The tools whose tools.json lists every parameter Lite's tool takes, so that Lite's McpUnknownArgumentGuard.Refuse can be
# mirrored for them: a key that is not one of the listed parameters is refused (#197). The other tools list fewer
# parameters than Lite's (limit, database_name and others), so a refusal there would turn away an argument Lite accepts.
# get_object_locking is here since its tools.json lists server_name, limit and database_name as Lite's tool does, and Lite reads no
# window for it, so a call that sends hours_back or as_of gets Lite's refusal (#323).
UNKNOWN_ARGUMENT_TOOLS = ("get_query_store_duration_trend", "get_query_duration_trend", "get_object_locking")
# The two trends of every query on a server (#197, #204): Lite sums across every query, so they take no query_id, and the night
# holds each one over every database and at one width, the hour (the points of the recording are one for each hour).
ALL_QUERY_TREND_TOOLS = ("get_query_store_duration_trend", "get_query_duration_trend")
ALL_QUERY_TREND_BUCKET = 60
MAX_TOP = 1000  # Lite's McpHelpers.MaxTop, the ceiling of ValidateTop for a limit
MAX_HOURS_BACK = 168  # Lite's McpHelpers.MaxHoursBack, the ceiling of get_wait_trend's window
INT_TEXT = re.compile(r"[+-]?[0-9]+", re.ASCII)
INT_MIN, INT_MAX = -2**31, 2**31 - 1
# The integer parameters that Lite declares as int? (a null is read as the default): every bucket_minutes, and these. The rest of
# the integer parameters are int, which refuses a null (McpToolParameterTypes records the type of each parameter). Only a
# parameter that tools.json lists is judged: get_collection_health's hours_back is int? in Lite but is not listed here, since
# the replay has no fleet form for it, so it has no entry (#123).
NULLABLE_INTEGERS = (("get_collection_log", "limit"), ("claim_investigation_request", "brief_format"))
# Lite's TrendBuckets (PerformanceMonitor.Common/Mcp) for get_wait_trend: a width of 1 to 1440 minutes, at most 1500 points
# when the caller names it, and when the caller leaves it out the narrowest width of the ladder that gives 200 points or fewer.
BUCKET_LADDER = (1, 2, 5, 10, 15, 30, 60, 120, 180, 240, 360, 720, 1440)
MAX_BUCKET_MINUTES = 1440
WAIT_TREND_MAX_POINTS = 1500
WAIT_TREND_AUTO_POINTS = 200
NIGHT_NAME = re.compile(r"[A-Za-z0-9_.-]+")
ALLOWED_HOSTS = ("127.0.0.1", "localhost")


def load_tools(path=None):
    """The tool definitions of tools/list: a list of {name, description, inputSchema}."""
    return json.loads(Path(path or HERE / "tools.json").read_text(encoding="utf-8"))["tools"]


def points_for(window_minutes, bucket_minutes):
    """Lite's TrendBuckets.PointsFor for one series: the buckets of the window, with the edge bucket."""
    return (window_minutes + bucket_minutes - 1) // bucket_minutes + 1


def auto_bucket_minutes(hours_back):
    """The width Lite chooses for get_wait_trend when the call names none (TrendBuckets.AutoMinutes)."""
    return next((w for w in BUCKET_LADDER if points_for(hours_back * 60, w) <= WAIT_TREND_AUTO_POINTS), MAX_BUCKET_MINUTES)


def bucket_refusal(hours_back, width):
    """The `invalid` answer of Lite's TrendBuckets.Resolve for a bucket_minutes that it refuses, else None: a width that is
    not a whole number from 1 to 1440, or one that gives more than the 1500 points that get_wait_trend serves (#185)."""
    if isinstance(width, bool) or not isinstance(width, int) or not 1 <= width <= MAX_BUCKET_MINUTES:
        return refusal("bucket_minutes", f"Invalid bucket_minutes value '{str(width)[:80]}'. Must be between 1 and "
                                         f"{MAX_BUCKET_MINUTES} (one day), or omitted to size the points to the window.")
    window = hours_back * 60
    points = points_for(window, width)
    if points <= WAIT_TREND_MAX_POINTS:
        return None
    fits = next(w for w in range(width, MAX_BUCKET_MINUTES + 1) if points_for(window, w) <= WAIT_TREND_MAX_POINTS)
    hours = "1 hour" if hours_back == 1 else f"{hours_back:,} hours"
    return refusal("bucket_minutes", f"bucket_minutes {width} over {hours} is up to {points} points, over this read's "
                                     f"{WAIT_TREND_MAX_POINTS}-point cap. Use bucket_minutes {fits} or wider, or narrow hours_back "
                                     "(as_of moves the window) for finer points.")


def hours_back_refusal(hours):
    """The `invalid` answer of Lite's McpHelpers.ValidateHoursBack for an hours_back outside 1 to 168, else None. get_wait_trend
    asks it before the bucket width (McpWaitTools.GetWaitTrend, ValidateWindow with the 168-hour ceiling), so a window that no
    width can fit is refused as a window (#197). Only a whole number is judged here: another value is not this check's."""
    if isinstance(hours, bool) or not isinstance(hours, int):
        return None
    if hours <= 0:
        return refusal("hours_back", f"Invalid hours_back value '{hours}'. Must be a positive integer (1-{MAX_HOURS_BACK}).")
    if hours > MAX_HOURS_BACK:
        return refusal("hours_back", f"hours_back value '{hours}' exceeds maximum of {MAX_HOURS_BACK} hours (7 days). "
                                     "Use a smaller value.")
    return None


def int_from_text(value):
    """A whole number given as digits in text, as the binder of Lite's MCP server reads it: `"5"` is 5, with an optional sign
    and leading zeros, no blanks, and within an int. Any other value comes back as it was (#197)."""
    if isinstance(value, str) and INT_TEXT.fullmatch(value):
        # The zeros in front are cut before the length is counted, as .NET's int parse reads them, so "0000000000000000000005"
        # is 5. The length bound keeps int() off a text of thousands of digits, which Python refuses with a ValueError (#123).
        digits = value.lstrip("+-").lstrip("0")
        if len(digits) <= 10:
            number = int(digits or "0") * (-1 if value.startswith("-") else 1)
            if -2**31 <= number < 2**31:
                return number
    return value


def binder_int(value):
    """The int that Lite's binder reads from an argument sent for an `int` parameter, or None when it cannot read one: a JSON
    integer within an int, or digits in text (`"5"`). A number with a fraction or an exponent (0.5, 60.0), a boolean, a list and
    a number past int range are not read (#123)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if INT_MIN <= value <= INT_MAX else None
    number = int_from_text(value)
    return number if isinstance(value, str) and isinstance(number, int) else None


def out_of_range_word(value):
    """"too large" or "too small" for a whole number outside an int (a JSON integer, or text of an optional sign and digits),
    else None: McpArgumentValueCheck.OutOfRange. A value that is not a whole number is not out of range, it has no decimal point
    to give (#123)."""
    text = str(value) if isinstance(value, int) and not isinstance(value, bool) else value if isinstance(value, str) else None
    if text is None:
        return None
    negative = text.startswith("-")
    digits = text[1:] if negative or text.startswith("+") else text
    if not digits or not re.fullmatch(r"[0-9]+", digits, re.ASCII):
        return None
    digits = digits.lstrip("0")
    if len(digits) > 20:
        return "too small" if negative else "too large"
    whole = int(digits or "0") * (-1 if negative else 1)
    return "too large" if whole > INT_MAX else "too small" if whole < INT_MIN else None


def whole_number_of(parameter):
    """"a whole number of hours" for hours_back, from the unit word in the name of the parameter, or "a whole number" when the
    name has none (McpUnknownArgumentGuard.WholeNumberOf)."""
    unit = next((s for s in parameter.split("_") if s.lower() in ("hours", "days", "minutes", "seconds")), None)
    return "a whole number" if unit is None else f"a whole number of {unit.lower()}"


def shorten(raw):
    """The value as sent, cut at 40 UTF-16 units with Lite's suffix (McpHelpers.Truncate), so a long text cannot flood the answer."""
    if utf16_len(raw) <= 40:
        return raw
    return raw.encode("utf-16-le", "surrogatepass")[:80].decode("utf-16-le", "ignore") + "... (truncated)"


def value_problem(tool, key, value, kind, nullable):
    """The sentence of Lite's McpArgumentValueCheck.Problem for an argument its parameter cannot read, else None. `kind` is the
    type that tools.json gives the parameter: an integer is an int, a string is text, a boolean is a bool. A null is read by text
    and by a nullable parameter, and is refused for the others (#123)."""
    prefix = f"Argument '{key}' for tool '{tool}' takes "
    takes = {"integer": whole_number_of(key), "boolean": "true or false", "string": "text"}.get(kind)
    if takes is None:
        return None
    if value is None:
        return None if kind == "string" or nullable else f"{prefix}{takes}, and cannot be null, and the call sent null."
    sent = shorten(json.dumps(value, ensure_ascii=False))
    if kind == "string":
        return None if isinstance(value, str) else f"{prefix}{takes}, and the call sent {sent}."
    if kind == "boolean":
        return None if isinstance(value, bool) else f"{prefix}{takes}, and the call sent {sent}."
    if binder_int(value) is not None:
        return None
    if (direction := out_of_range_word(value)) is not None:
        return f"{prefix}{takes}, and the call sent {sent}, which is {direction}."
    return f"{prefix}{takes} with no decimal point, such as 1, and the call sent {sent}."


def dotnet_blank(text):
    """True when a text is empty or only white space as .NET's string.IsNullOrWhiteSpace reads it: the Zs, Zl and Zp characters
    and U+0009 to U+000D and U+0085. Python's str.strip also strips U+001C to U+001F, which .NET does not (#204)."""
    return all(c in "\t\n\v\f\r\x85" or unicodedata.category(c) in ("Zs", "Zl", "Zp") for c in text)


def within_one_edit(left, right):
    """Lite's McpUnknownArgumentGuard.WithinOneEdit: two names that differ by at most one insertion, deletion, substitution or
    adjacent transposition, with letter case ignored (#204)."""
    low = str.lower
    if abs(len(left) - len(right)) > 1:
        return False
    if len(left) == len(right):
        differing = [i for i in range(len(left)) if low(left[i]) != low(right[i])]
        if len(differing) <= 1:
            return True
        first = differing[0]
        # Two differences are within one edit only as an adjacent transposition (hours_bcak); more are not.
        return (len(differing) == 2 and first + 1 < len(left) and low(left[first]) == low(right[first + 1])
                and low(left[first + 1]) == low(right[first]))
    shorter, longer = (left, right) if len(left) < len(right) else (right, left)
    short_at = long_at = 0
    skipped = False
    while short_at < len(shorter) and long_at < len(longer):
        if low(shorter[short_at]) == low(longer[long_at]):
            short_at += 1
            long_at += 1
            continue
        if skipped:
            return False
        skipped = True
        long_at += 1
    return True


def same_ignoring_case(left, right):
    """.NET's StringComparison.OrdinalIgnoreCase, which Lite's guard uses to say two names differ by letter case only: each
    character is compared in its upper-case form. WithinOneEdit lowers (within_one_edit), so the two are not the same rule:
    the Kelvin sign (U+212A) lowers to k and is its own upper case, so a key that ends in it is one edit from hours_back and
    is not the same letters (#123)."""
    return len(left) == len(right) and ordinal_upper(left) == ordinal_upper(right)


def ordinal_upper(text):
    """The key .NET's OrdinalIgnoreCase compares each character by (ToUpperInvariant), as the review of PR 335 measured it: the
    dotless i (U+0131) and the long s (U+017F) stay as they are, where Python's upper() gives I and S. Else the upper case when it
    is one character, else the title case when it is one character (the Greek letters with an iota subscript, whose upper() is
    two characters), else the character. Zero differences from the .NET table (#123)."""
    def key(ch):
        if ch in (chr(0x131), chr(0x17F)):  # U+0131 and U+017F
            return ch
        for form in (ch.upper(), ch.title()):
            if len(form) == 1:
                return form
        return ch
    return "".join(key(ch) for ch in text)


def nearest_parameter(key, accepted):
    """Lite's McpUnknownArgumentGuard.NearestMatch: the accepted parameter that a rejected key most likely meant, or None. A
    key that differs from a parameter by letter case only names it outright. Else, in ordinal order, the first parameter that
    starts with the key (a key of 3 or more letters: hours for hours_back) or is within one edit of it (#204)."""
    same_letters = next((name for name in accepted if same_ignoring_case(name, key)), None)
    if same_letters is not None:
        return same_letters
    for candidate in sorted(accepted):
        if len(key) >= 3 and candidate.lower().startswith(key.lower()):
            return candidate
        if within_one_edit(key, candidate):
            return candidate
    return None


def load_investigation_tools():
    """The three investigation tools that an incident night adds to tools/list (tools-investigation.json)."""
    return load_tools(HERE / INVESTIGATION_TOOLS_FILE)


def check_night_name(night):
    """Raises ValueError unless `night` is a plain folder name under nights/: letters, digits, `_`, `.` and `-`, and not
    `.` or `..`. `--night ../..` would otherwise name a folder that is not a night (#227)."""
    if not isinstance(night, str) or night in (".", "..") or not NIGHT_NAME.fullmatch(night):
        raise ValueError(f"the night {str(night)[:80]!r} is not a plain name of a folder under nights/ "
                         "(letters, digits, _, . and -), and a path is not a name")


def load_night(night, nights_dir=None, tools=None):
    """{tool: {key: recorded result}} for a night folder. Raises ValueError for a night name that is not a plain name, a
    folder that is not there or holds no recording, a file that is not a JSON object, or a file named for a tool that
    tools/list does not hold."""
    check_night_name(night)
    folder = Path(nights_dir or NIGHTS) / night
    if not folder.is_dir():
        raise ValueError(f"there is no night folder {folder}")
    names = {t["name"] for t in (tools if tools is not None else load_tools())}
    recorded = {}
    for path in sorted(folder.glob("*.json")):
        if path.name in (NIGHT_FILE, INVESTIGATION_FILE, CHANGE_FILE):
            continue  # the window of the night (load_window), the facts of an incident night (load_investigation) and of a change night (load_change)
        if path.stem not in names:
            raise ValueError(f"{path.name} is a recording for {path.stem}, which tools/list does not hold")
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as e:
            raise ValueError(f"{path.name} is not JSON: {e}") from None
        if not isinstance(doc, dict):
            raise ValueError(f"{path.name} must be a JSON object that maps a server name to a result")
        recorded[path.stem] = doc
    if not recorded:
        # A folder with no recording would start, say "30 tools" and answer every call with no recording.
        raise ValueError(f"the night folder {folder} holds no recording")
    return recorded


def parse_instant(value):
    """The instant of an ISO 8601 text with an offset, as an aware datetime, or None for anything else. Python 3.10's
    fromisoformat does not take a trailing Z, so it is read as +00:00. A time with no offset is not an instant."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value)
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


# The pattern of mc_common.parse_time in engines/morning-check, which reads `captured_at` in the morning check, with the
# offset required. fromisoformat takes more forms from Python 3.11 on, so a check with it starts on texts that the morning
# check reads as an error, and its answer depends on the Python.
READ_TIME = re.compile(r"(\d{4}-\d\d-\d\dT(?:[01]\d|2[0-3]):\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)")


def parse_read_time(value):
    """The instant of a `captured_at` text as an aware UTC datetime, or None for anything else. It reads what
    mc_common.parse_time(text, require_offset=True) reads, the same way: the text is stripped, the fraction is cut to 6
    digits, hour 24 is refused, and a time with no UTC value is refused. So the replay starts only on a read time that the
    morning check reads, with one answer on every Python. The offset is required because night.json is authored, and a time
    with no offset is UTC on one machine and local time on another."""
    if not isinstance(value, str):
        return None
    m = READ_TIME.fullmatch(value.strip())
    if not m:
        return None
    base, fraction, offset = m.groups()
    fraction = "." + fraction[:6].ljust(6, "0") if fraction else ""
    try:
        return datetime.fromisoformat(base + fraction + ("+00:00" if offset == "Z" else offset)).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def load_window(night, nights_dir=None):
    """The window of a night, from nights/<night>/night.json: {as_of (an aware datetime), as_of_text, hours_back,
    query_id, captured_at_text}. Raises ValueError when the file is missing or holds anything but a time with an offset
    and two whole numbers, or a captured_at (the time the state was read) that is not a time with an offset inside the
    window. The replay refuses such a night at start, as it refuses a bad as_of."""
    check_night_name(night)
    path = Path(nights_dir or NIGHTS) / night / NIGHT_FILE
    if not path.is_file():
        raise ValueError(f"night {night} has no {NIGHT_FILE}, which holds its as_of, hours_back, query_id and captured_at")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        raise ValueError(f"{NIGHT_FILE} is not JSON: {e}") from None
    if not isinstance(doc, dict):
        raise ValueError(f"{NIGHT_FILE} must be a JSON object")
    as_of = parse_instant(doc.get("as_of"))
    if as_of is None:
        raise ValueError(f"{NIGHT_FILE} needs an as_of that is an ISO 8601 time with an offset")
    for key in ("hours_back", "query_id"):
        if isinstance(doc.get(key), bool) or not isinstance(doc.get(key), int):
            raise ValueError(f"{NIGHT_FILE} needs a {key} that is a whole number")
    return {"as_of": as_of, "as_of_text": doc["as_of"], "hours_back": doc["hours_back"], "query_id": doc["query_id"],
            "captured_at_text": read_time_of(doc, as_of)}


def read_time_of(doc, as_of):
    """`captured_at` of night.json, the time the night's state was read, which get_server_config gives back. It must be a
    time with an offset inside the window of the night, the start and as_of included: the morning check refuses a state
    read before the window, and one read after it is the case of a rerun on a later day (#471), not a recorded night. It is
    read by parse_read_time, as the morning check reads it."""
    captured_at = parse_read_time(doc.get("captured_at"))
    if captured_at is None:
        raise ValueError(f"{NIGHT_FILE} needs a captured_at that is an ISO 8601 time with an offset: the time the night's "
                         "state was read, which get_server_config gives back")
    if not as_of - timedelta(hours=doc["hours_back"]) <= captured_at <= as_of:
        raise ValueError(f"{NIGHT_FILE} needs a captured_at inside the window of the night (the {doc['hours_back']} hours "
                         f"to as_of {doc['as_of']}): a state read outside it does not stand for the night")
    return doc["captured_at"]


def host_ok(header):
    """True for a Host header of 127.0.0.1 or localhost, with or without a port of ASCII digits. Lite answers 400 to any
    other Host. A digit outside ASCII (an Arabic-Indic or a full-width digit) is not a port: `str.isdigit` alone takes it."""
    name, colon, port = (header or "").strip().lower().partition(":")
    return name in ALLOWED_HOSTS and (not colon or (port.isascii() and port.isdigit()))


def rpc_error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


# The investigation tools of an incident night (#132). The words are Lite's (Mcp/McpInvestigationTools.cs and
# PerformanceMonitor.Common/Investigations/InvestigationToolCore.cs): the states and families of the list filters, the
# verdicts and evidence bases of a report, the agent id rule, and the sentences of the answers that the flow reads.
STATES = ("open", "claimed", "reported", "closed", "expired")
FAMILIES = ("blocking", "query_performance", "resources", "availability", "jobs", "self_monitor", "other")
VERDICTS = ("real", "false_positive", "needs_person")
BASES = ("verified", "inferred")
AGENT_ID = re.compile(r"[A-Za-z0-9._:-]{1,64}")
RESERVED_AGENT_IDS = ("invalid", "unclaimed", "legacy-token")  # InvestigationToolCore.ReservedAgentIds, compared ignoring case
AGENT_ID_RULE = "agent_id must be 1-64 characters of letters, digits, '.', '_', ':' or '-'."
BRIEF_FORMAT = REPORT_FORMAT = 1
MAX_LIMIT, DEFAULT_LIMIT = 100, 20
MAX_SUMMARY, MAX_NOTE = 4000, 2000
# The size caps of a report, from PerformanceMonitor.Common/Investigations/InvestigationToolCore.cs lines 47 to 63. A length is a
# count of UTF-16 code units, as .NET's string.Length counts it, never of code points.
MAX_ROOT_CAUSE, MAX_EVIDENCE_ITEMS, MAX_EVIDENCE_VALUE, MAX_EVIDENCE_BYTES = 8000, 50, 1000, 32768


def utf16_len(text):
    """The length of a text in UTF-16 code units: an astral character is two, as in Lite. A lone surrogate is one."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def status_text(status, message, hints=None):
    """The answer of Lite's McpHelpers.Status: {status, message} and, when there are hints, {hints}."""
    doc = {"status": status, "message": message}
    if hints is not None:
        doc["hints"] = hints
    return json.dumps(doc)


def refusal(parameter, sentence):
    """Lite's McpHelpers.Refusal: status `invalid` with the name of the parameter in hints."""
    return status_text("invalid", sentence, {"parameter": parameter})


def as_doc(value):
    """A recorded value as a parsed document: a text is parsed, anything else is returned as it is."""
    return json.loads(value) if isinstance(value, str) else value


GUID_DIGITS = r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
# The forms of .NET's Guid.TryParse that are one id: 32 digits, the 8-4-4-4-12 groups, the groups in braces or in parentheses, and
# the X form, {0x...,0x...,0x...,{0x...,...}} (GUID_X, #123). The white space that char.IsWhiteSpace names is trimmed around
# the text (dotnet_strip), the no-break space and the line separators among it. Python's uuid.UUID reads more (a `urn:uuid:`
# prefix, a hyphen anywhere) and not the parentheses, so it is not the rule of Lite's id (#123).
GUID_TEXT = re.compile(rf"(?:[0-9A-Fa-f]{{32}}|{GUID_DIGITS}|\{{{GUID_DIGITS}\}}|\({GUID_DIGITS}\))", re.ASCII)
# Guid.TryParse drops every white space character from the X form before it reads it, so the pattern has no spaces and
# guid_of removes them (#123). A field of five digits (0x1d9cb) and a group of the hyphen form that starts with 0x or a + are
# read by Lite, and the replay refuses them (the safe direction).
GUID_HEX = r"0[xX]\+?([0-9A-Fa-f]+)"  # a field of the X form: any count of digits, and a value that its width holds
GUID_X = re.compile(r"\{" + ",".join([GUID_HEX] * 3) + r",\{" + ",".join([GUID_HEX] * 8) + r"\}\}", re.ASCII)
GUID_X_WIDTHS = (0xFFFFFFFF, 0xFFFF, 0xFFFF) + (0xFF,) * 8


def guid_of(value):
    """The uuid.UUID of a text in one of the forms that Guid.TryParse reads, or None for anything else."""
    if not isinstance(value, str):
        return None
    text = dotnet_strip(value)
    if GUID_TEXT.fullmatch(text):
        return uuid.UUID(re.sub(r"[{}()-]", "", text))
    if (m := GUID_X.fullmatch("".join(c for c in text if not dotnet_blank(c)))) and all(
            int(g, 16) <= top for g, top in zip(m.groups(), GUID_X_WIDTHS)):
        a, b, c, *rest = (int(g, 16) for g in m.groups())
        return uuid.UUID(fields=(a, b, c, rest[0], rest[1], int.from_bytes(bytes(rest[2:]), "big")))
    return None


def load_investigation(night, nights_dir, recorded):
    """The facts of an incident night, or None for a night with no investigation.json: {request_id, reported_at, list,
    claim, reported}, where list, claim and reported are the parsed `_` recordings of the three tools. Raises ValueError for
    a file that is not an object with a request_id and a reported_at (a time with an offset), for a night that lacks one of
    the three recordings, and for recordings that do not agree on the request: the list must hold it open, the claimed answer
    must name it with a claim_id, a lease_until and a claim_count, and the reported answer must say `reported`. The replay
    refuses such a night at start, as it refuses a bad night.json."""
    path = Path(nights_dir or NIGHTS) / night / INVESTIGATION_FILE
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        raise ValueError(f"{INVESTIGATION_FILE} is not JSON: {e}") from None
    if not isinstance(doc, dict):
        raise ValueError(f"{INVESTIGATION_FILE} must be a JSON object")
    request_id = doc.get("request_id")
    if guid_of(request_id) is None:
        raise ValueError(f"{INVESTIGATION_FILE} needs a request_id that is a UUID")
    if parse_instant(doc.get("reported_at")) is None:
        raise ValueError(f"{INVESTIGATION_FILE} needs a reported_at that is an ISO 8601 time with an offset: the time the "
                         "list gives as reported_at once the report is in")
    docs = {}
    for tool in INVESTIGATION_TOOLS:
        if "_" not in recorded.get(tool, {}):
            raise ValueError(f"an incident night needs a recording of {tool} under the key `_`")
        docs[tool] = as_doc(recorded[tool]["_"])
        if not isinstance(docs[tool], dict):
            raise ValueError(f"the recording of {tool} must be a JSON object")
    rows = docs[LIST_TOOL].get("requests")
    mine = [r for r in rows if isinstance(r, dict) and guid_of(r.get("request_id")) == guid_of(request_id)] \
        if isinstance(rows, list) else []
    if len(mine) != 1 or mine[0].get("state") != "open":
        raise ValueError(f"the recording of {LIST_TOOL} must hold the request {request_id} once, with the state open")
    claim = docs[CLAIM_TOOL]
    if (claim.get("status") != "claimed" or guid_of(claim.get("request_id")) != guid_of(request_id)
            or guid_of(claim.get("claim_id")) is None or not isinstance(claim.get("lease_until"), str)
            or isinstance(claim.get("claim_count"), bool) or not isinstance(claim.get("claim_count"), int)):
        raise ValueError(f"the recording of {CLAIM_TOOL} must be a `claimed` answer for the request {request_id}, with a "
                         "claim_id, a lease_until and a claim_count")
    if docs[SUBMIT_TOOL].get("status") != "reported":
        raise ValueError(f"the recording of {SUBMIT_TOOL} must be a `reported` answer")
    return {"request_id": request_id, "reported_at": doc["reported_at"], "list": docs[LIST_TOOL], "claim": claim,
            "reported": docs[SUBMIT_TOOL]}


CHANGE_REQUIRED = ("list_servers", "get_server_config_changes", "get_database_config_changes", "get_trace_flag_changes",
                   "get_memory_trend", "get_wait_stats", "get_wait_trend", "get_query_store_duration_trend",
                   "get_collection_log", "get_collector_schedules")
MAX_CAPTURE_GAP = timedelta(hours=2)  # the gate of the change review (#147 section 1): a longer gap cannot place a change


def utc_of(value):
    """The instant of a time in an answer as an aware UTC datetime, or None. Lite writes its times in UTC, with no suffix
    in a trend and with `Z` here, so a time with no offset is read as UTC, as mc_common.parse_time reads it."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    return parse_read_time(text if re.search(r"(Z|[+-]\d\d:\d\d)$", text) else text + "Z")


def load_change(night, nights_dir, recorded, window):
    """The facts of a change night, or None for a night with no change.json (#174). The marker holds `server`, `setting`
    (the configuration that changed) and `change_time`. Returns {server, setting, change_time, start, end, docs} where docs is
    {tool: {key: parsed recording}}. `server_start` is the optional time the SQL Server instance started (a time, or absent or
    null for a night that records none): get_server_properties gives it as `sqlserver_start_time`. Raises ValueError for a marker that is not that, and for a night that lacks one of the
    reads of CHANGE_REQUIRED. The rules that say whether the recordings agree with each other are CHANGE_RULES, run by the
    Replay."""
    path = Path(nights_dir or NIGHTS) / night / CHANGE_FILE
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        raise ValueError(f"{CHANGE_FILE} is not JSON: {e}") from None
    if not isinstance(doc, dict):
        raise ValueError(f"{CHANGE_FILE} must be a JSON object")
    for key in ("server", "setting"):
        if not isinstance(doc.get(key), str) or not doc[key].strip():
            raise ValueError(f"{CHANGE_FILE} needs a {key} that is text")
    # The marker is authored, as night.json is, so its time carries an offset (parse_read_time): utc_of would read a time with
    # none as UTC, which is right for the times of Lite's answers and not for a file that a person writes (#123).
    change_time = parse_read_time(doc.get("change_time"))
    if change_time is None:
        raise ValueError(f"{CHANGE_FILE} needs a change_time that is an ISO 8601 time with an offset")
    server_start = None
    if doc.get("server_start") is not None:
        server_start = utc_of(doc["server_start"])
        if server_start is None:
            raise ValueError(f"{CHANGE_FILE} needs a server_start that is an ISO 8601 time, or none")
        if server_start > window["as_of"]:
            raise ValueError(f"{CHANGE_FILE} needs a server_start that is not after the end of the night's window")
    docs = {}
    for tool in CHANGE_REQUIRED:
        if tool not in recorded:
            raise ValueError(f"a change night needs a recording of {tool}")
        docs[tool] = {key: as_doc(value) for key, value in recorded[tool].items()}
    return {"server": doc["server"], "setting": doc["setting"], "change_time": change_time, "server_start": server_start,
            "start": window["as_of"] - timedelta(hours=window["hours_back"]), "end": window["as_of"], "docs": docs}


def _first_row(f, tool, key=None):
    """The recording of `tool` for the server of the night (or for `key`), or {} when it is not an object."""
    doc = f["docs"][tool].get(key or f["server"])
    return doc if isinstance(doc, dict) else {}


def rule_one_server(f):
    """The night holds one server, the one of change.json: list_servers names it alone, and no recording is keyed by another."""
    listed = [s.get("server_name") for s in _first_row(f, "list_servers", "_").get("servers", []) if isinstance(s, dict)]
    if listed != [f["server"]]:
        return f"list_servers must list the one server {f['server']} of {CHANGE_FILE}, and lists {listed}"
    others = sorted({k.split("/")[0] for table in f["docs"].values() for k in table if k != "_"} - {f["server"]})
    if others:
        return f"a recording is keyed by {others}, and the night holds one server, {f['server']}"
    return None


def rule_one_change(f):
    """get_server_config_changes holds exactly one change, the setting and the time of change.json, a value in use that did
    change, a previous capture before it by at most two hours, and the change inside the run window."""
    changes = _first_row(f, "get_server_config_changes").get("changes")
    if not isinstance(changes, list) or len(changes) != 1 or not isinstance(changes[0], dict):
        return f"get_server_config_changes must hold exactly one change for {f['server']}"
    row = changes[0]
    when, before = utc_of(row.get("change_time")), utc_of(row.get("previous_capture_time"))
    if row.get("configuration_name") != f["setting"] or when != f["change_time"]:
        return (f"the change of get_server_config_changes ({row.get('configuration_name')} at {row.get('change_time')}) is not "
                f"the one of {CHANGE_FILE} ({f['setting']} at {f['change_time'].isoformat()})")
    if row.get("old_value_in_use") == row.get("new_value_in_use"):
        return "the change does not change value_in_use, so the review would skip it"
    if before is None or not timedelta(0) < when - before <= MAX_CAPTURE_GAP:
        return "previous_capture_time must be before change_time by at most two hours, or the change cannot be placed"
    if not f["start"] <= when <= f["end"]:
        return "change_time is outside the run window of night.json"
    return None


def rule_capture_times(f):
    """The server_config log has a run at change_time and at previous_capture_time and none between them, and the schedule of
    the collector is the length of that gap."""
    row = (_first_row(f, "get_server_config_changes").get("changes") or [{}])[0]
    before, when = utc_of(row.get("previous_capture_time")), utc_of(row.get("change_time"))
    log = _first_row(f, "get_collection_log", f"{f['server']}/server_config")
    times = {utc_of(r.get("collection_time")) for r in log.get("runs", []) if isinstance(r, dict)}
    if before not in times or when not in times:
        return "the server_config collection log must hold a run at previous_capture_time and one at change_time"
    if any(before < t < when for t in times):
        return "the server_config collection log holds a run between previous_capture_time and change_time"
    schedule = _first_row(f, "get_collector_schedules", f"{f['server']}/server_config").get("code_default", {})
    if schedule.get("frequency_minutes") != (when - before).total_seconds() / 60:
        return "the server_config schedule is not the length of the gap between previous_capture_time and change_time"
    return None


def _trends(f):
    """{wait type: trend doc} for the get_wait_trend recordings, by the wait type of the key."""
    prefix = f["server"] + "/"
    return {k[len(prefix):]: v for k, v in f["docs"]["get_wait_trend"].items() if k.startswith(prefix) and isinstance(v, dict)}


def rule_wait_types(f):
    """The wait types of get_wait_stats and the wait types that have a get_wait_trend recording are the same, and the
    wait_type inside each trend is the one of its key."""
    rows = _first_row(f, "get_wait_stats").get("waits")
    stats = {r.get("wait_type") for r in rows if isinstance(r, dict)} if isinstance(rows, list) else set()
    trends = _trends(f)
    if not stats or stats != set(trends):
        return f"get_wait_stats holds {sorted(stats)} and get_wait_trend holds {sorted(trends)}: they must be the same wait types"
    for wait_type, trend in trends.items():
        if "/" in wait_type:
            # lookup and wait_trend turn away a `/` in a name, so a trend under such a wait type starts and is never answered (#123)
            return f"the get_wait_trend recording of {wait_type} is for a wait type with a slash, which no call can reach"
        if trend.get("wait_type") != wait_type:
            return f"the get_wait_trend recording of {wait_type} says it is for {trend.get('wait_type')}"
    return None


def rule_wait_totals(f):
    """A wait type's trend sums to its total in get_wait_stats: rate times bucket length over every point."""
    totals = {r.get("wait_type"): r.get("total_wait_time_ms") for r in _first_row(f, "get_wait_stats").get("waits", [])
              if isinstance(r, dict)}
    for wait_type, trend in _trends(f).items():
        minutes, points = trend.get("bucket_minutes"), trend.get("trend")
        if not isinstance(minutes, int) or not isinstance(points, list):
            return f"the get_wait_trend recording of {wait_type} needs a bucket_minutes and a trend"
        # A point with no rate is a null, which Lite writes for a point it could not rate (components/change-samples/README.md):
        # it adds nothing. Any other rate that is not a number of at least 0 is no rate Lite writes, and `or 0` let a negative
        # one cancel a positive one, and a text one raise a TypeError at start (#123).
        rates = [p.get("wait_time_ms_per_second") for p in points if isinstance(p, dict)]
        if any(r is not None and (isinstance(r, bool) or not isinstance(r, (int, float)) or not r >= 0) for r in rates):
            return f"the get_wait_trend recording of {wait_type} needs a rate that is null or a number of at least 0 at every point"
        total = sum(r or 0 for r in rates) * minutes * 60
        if not isinstance(totals.get(wait_type), (int, float)) or abs(total - totals[wait_type]) > 1:
            return f"the trend of {wait_type} sums to {total} ms and get_wait_stats says {totals.get(wait_type)}"
    return None


def rule_points_in_window(f):
    """Every point of the three series is inside the run window with its whole span, and the points follow each other at the
    span (bucket_minutes for a wait, the first gap for Query Store), so the series has no hole and no overlap."""
    series = {f"get_wait_trend {w}": (t.get("trend"), t.get("bucket_minutes")) for w, t in _trends(f).items()}
    series["get_query_store_duration_trend"] = (_first_row(f, "get_query_store_duration_trend").get("trend"), None)
    for name, (points, minutes) in series.items():
        times = [utc_of(p.get("time")) for p in points if isinstance(p, dict)] if isinstance(points, list) else []
        if len(times) < 2 or None in times or len(times) != len(points):
            return f"{name} needs at least two points with a time"
        span = timedelta(minutes=minutes) if isinstance(minutes, int) and minutes > 0 else times[1] - times[0]
        if span <= timedelta(0) or any(b - a != span for a, b in zip(times, times[1:])):
            return f"the points of {name} are not one span apart, in order"
        if times[0] < f["start"] or times[-1] + span > f["end"]:
            return f"the points of {name} are not all inside the run window of night.json"
    return None


CHANGE_RULES = (rule_one_server, rule_one_change, rule_capture_times, rule_wait_types, rule_wait_totals, rule_points_in_window)


class InvestigationState:
    """What an incident night has done so far: the claim, and the report. In memory (one per Replay, so one per process) or,
    when `path` is given, in that JSON file, read at every call, so a test shares the state between two replays by giving
    both the file, and resets it by deleting the file. One replay at a time: the file has no lock, so a second replay or
    process takes it only after the first has stopped. A write is atomic (a temp file in the same folder, then os.replace), so
    a read beside a write sees the old file or the new one, never a half-written one."""

    def __init__(self, path=None, night=None):
        self.path = Path(path) if path is not None else None
        self.night = night  # the file names the night that wrote it, and a file of another night is refused (#123)
        self._memory = {"claim": None, "report": None}

    def read(self):
        if self.path is None:
            return json.loads(json.dumps(self._memory))
        if not self.path.is_file():
            return {"claim": None, "report": None}
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
        except ValueError as e:
            raise ValueError(f"the state file {self.path.name} is not JSON: {e}") from None
        except RecursionError:  # a file of brackets nested past the recursion limit is refused like any other bad file
            raise ValueError(f"the state file {self.path.name} is not JSON: nested too deep") from None
        if isinstance(doc, dict) and self.night is not None and "night" in doc and doc["night"] != self.night:
            raise ValueError(f"the state file {self.path.name} holds the state of night {str(doc['night'])[:80]}, not of night "
                             f"{self.night}. Give this night a state file of its own.")
        claim, report = (doc.get("claim"), doc.get("report")) if isinstance(doc, dict) else (0, 0)
        if (claim is not None and not (isinstance(claim, dict) and isinstance(claim.get("agent_id"), str)
                                       and isinstance(claim.get("claim_id"), str))) or \
                (report is not None and not (isinstance(report, dict) and isinstance(report.get("claim_id"), str))):
            raise ValueError(f"the state file {self.path.name} must hold {{\"claim\": null or {{agent_id, claim_id}}, "
                             "\"report\": null or {claim_id}}")
        return {"claim": claim, "report": report}

    def write(self, state):
        if self.path is None:
            self._memory = json.loads(json.dumps(state))
        else:
            fd, temp = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name + ".", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(json.dumps({**state, "night": self.night} if self.night is not None else state))
                os.replace(temp, self.path)
            except BaseException:
                try:
                    os.unlink(temp)
                except OSError:
                    pass
                raise


class NumberText(str):
    """A JSON number kept as the text it was written with, so the width it prints at can be counted."""


def _no_literal(name):
    raise ValueError(f"'{name}' is not a JSON value")


def parse_evidence(text, numbers_as_text=False):
    """Lite's JsonNode.Parse of evidence: the NaN, Infinity and -Infinity literals that Python's parser takes are refused, as
    System.Text.Json refuses them, and a text nested past the recursion limit is refused too, both as ValueError."""
    extra = {"parse_int": NumberText, "parse_float": NumberText} if numbers_as_text else {}
    try:
        return json.loads(text, parse_constant=_no_literal, **extra)
    except RecursionError:
        raise ValueError("nested too deep") from None


def quoted_bytes(text):
    """The bytes of a JSON string as PostgreSQL prints it, as Lite counts them (InvestigationToolCore.QuotedBytes, which
    serializes with System.Text.Json's relaxed encoder): a quote, a backslash and the five short escapes take two bytes, any
    other control character, format character, line or paragraph separator, space but U+0020, private use or unassigned
    character takes six, a character past U+FFFF takes two six-byte escapes, and any other takes its UTF-8 bytes. The
    categories are Python's, which can differ from .NET's for a character that one of them has and the other lacks."""
    total = 2
    for ch in text:
        point = ord(ch)
        if ch in '"\\\b\t\n\f\r':
            total += 2
        elif point > 0xFFFF:
            total += 12
        elif point < 0x80 and point >= 0x20 and point != 0x7F:
            total += 1
        elif point >= 0x80 and unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp", "Zs"):
            total += len(ch.encode("utf-8"))
        else:
            total += 6
    return total


def number_width(number):
    """The width PostgreSQL prints a JSON number at, as Lite counts it (InvestigationToolCore.PgNumberChars): the sign, the
    integer digits the exponent moves, and the scale max(0, fraction digits - exponent). A huge exponent saturates."""
    body = number.strip()
    sign = 1 if body.startswith("-") else 0
    body = body.lstrip("-")
    exponent = 0
    e = next((i for i, ch in enumerate(body) if ch in "eE"), -1)
    if e >= 0:
        try:
            exponent = int(body[e + 1:])
        except ValueError:  # an exponent of thousands of digits, which Lite's long.TryParse refuses
            return 2 ** 31 - 1
        if abs(exponent) > 1_000_000:
            return 2 ** 31 - 1
        body = body[:e]
    dot = body.find(".")
    int_digits = dot if dot >= 0 else len(body)
    if int_digits == 1 and body[0] == "0":
        int_digits = 0
    frac_digits = len(body) - dot - 1 if dot >= 0 else 0
    scale = max(0, frac_digits - exponent)
    return sign + max(1, int_digits + exponent) + (1 + scale if scale > 0 else 0)


def evidence_sizes(items):
    """(longest string value in UTF-16 units, bytes as PostgreSQL prints it) of a parsed evidence array. Object keys are not
    values for the first. Walked without recursion, so a depth that the parser took cannot fail here."""
    longest, total, stack = 0, 0, [items]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            total += 2 + 2 * max(len(node) - 1, 0) + sum(quoted_bytes(k) + 2 for k in node)
            stack.extend(node.values())
        elif isinstance(node, list):
            total += 2 + 2 * max(len(node) - 1, 0)
            stack.extend(node)
        elif isinstance(node, NumberText):
            total += number_width(node)
        elif isinstance(node, str):
            longest = max(longest, utf16_len(node))
            total += quoted_bytes(node)
        else:
            total += 5 if node is False else 4
    return longest, total


def cap_problems(arguments):
    """Lite's InvestigationToolCore.CapProblems for root_cause and evidence, as (field, cap, sentence) in its order: root_cause
    over its cap, then evidence over its item cap, a string value over its cap, and its byte cap. Evidence that is not a JSON
    array is left to the invalid check. Last, queries_run over its caps (queries_run_caps), as Lite appends them."""
    problems = []
    root_cause = arguments.get("root_cause")
    root_cause = root_cause.strip() if isinstance(root_cause, str) else ""
    if utf16_len(root_cause) > MAX_ROOT_CAUSE:
        problems.append(("root_cause", MAX_ROOT_CAUSE, f"root_cause: {utf16_len(root_cause)} characters, over {MAX_ROOT_CAUSE}."))
    evidence = arguments.get("evidence")
    items = None
    if isinstance(evidence, str) and evidence.strip():
        try:
            items = parse_evidence(evidence, numbers_as_text=True)
        except ValueError:
            items = None
    if isinstance(items, list):
        if len(items) > MAX_EVIDENCE_ITEMS:
            problems.append(("evidence", MAX_EVIDENCE_ITEMS, f"evidence: {len(items)} items, over {MAX_EVIDENCE_ITEMS}."))
        longest, size = evidence_sizes(items)
        if longest > MAX_EVIDENCE_VALUE:
            problems.append(("evidence", MAX_EVIDENCE_VALUE,
                             f"evidence: a string value of {longest} characters, over {MAX_EVIDENCE_VALUE}."))
        if size > MAX_EVIDENCE_BYTES:
            problems.append(("evidence", MAX_EVIDENCE_BYTES, f"evidence: {size} bytes as stored, over {MAX_EVIDENCE_BYTES}."))
    problems += [("queries_run", cap, sentence) for cap, sentence in queries_run_caps(arguments.get("queries_run"))]
    return problems


def evidence_problem(evidence):
    """Lite's ValidateEvidence with the basis required: None for a JSON array of at least one {tool, arguments,
    key_numbers, basis}, else the sentence that says what is wrong."""
    shape = "{tool, arguments, key_numbers, basis}"
    if not isinstance(evidence, str) or not evidence.strip():
        return f"missing; give a JSON array of at least one {shape}."
    try:
        items = parse_evidence(evidence)
    except ValueError as e:
        return f"is not JSON: {e}"
    if not isinstance(items, list) or not items:
        return f"must be a JSON array of at least one {shape}."
    missing = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            missing.append(f"item {i} is not an object")
            continue
        # Lite asks for a JsonValue whose ToString is not blank, so a number or a boolean is a tool name (#123); only text can be blank
        tool = item.get("tool")
        if tool is None or isinstance(tool, (list, dict)) or (isinstance(tool, str) and dotnet_blank(tool)):
            missing.append(f"item {i} has no tool")
        if item.get("arguments") is None:
            missing.append(f"item {i} has no arguments")
        if item.get("key_numbers") is None:
            missing.append(f"item {i} has no key_numbers")
        if item.get("basis") is None:
            missing.append(f"item {i} has no basis (give {' or '.join(BASES)})")
        elif item["basis"] not in BASES:
            missing.append(f"item {i} basis '{item['basis']}' is not {' or '.join(BASES)}")
    return "; ".join(missing) + "." if missing else None


MAX_LINKS, MAX_URL_CHARS, MAX_KEY_CHARS = 10, 1000, 200
LINK_KINDS = ("jira", "pull_request", "bug_report", "commit", "release")
LINK_KINDS_TEXT = "jira, pull_request, bug_report, commit or release"
URL_RULE = ("A link url must be an absolute https URL with no user name or password; http, file and UNC "
            "(\\\\server\\share or //server/share) links are refused.")
MAX_QUERIES_RUN, MAX_QUERY_CHARS = 20, 2000
MAX_FOLLOW_UP_DAYS = 30
# The forms of follow_up_at that the replay reads: a year, month and day (one or two digits, white space allowed before the minus of the day, the day optional but not before a Z or a minus, #123), then a time of
# day after a T, a t or white space (and white space around the colons), then Z, z or an offset of hours and minutes (+01:00, +0100, +01, +5:30). White space
# of any kind is read as a space (dotnet_blank), and null characters at the end are ignored, as DateTimeOffset.TryParse does.
# Lite's parser reads more (month names, slashes, dots in the date, a time with no date, GMT, AM
# and PM), which the replay refuses as not a time (#123).
FOLLOW_UP_TIME = re.compile(r"(\d{4})-(\d{1,2})(?: *-(\d{1,2})(?:(?: *[Tt] *| +)(\d\d) *: *(\d\d)(?: *: *(\d\d)(?:[.,](\d+))?)?)?)? *"
                            r"(?:([Zz])|([+-])(?:(\d\d)(\d\d)|(\d{1,2})(?::(\d{1,2}))?))?\x00*", re.ASCII)
TICKS_PER_SECOND = 10_000_000  # DateTime keeps 100 ns ticks, seven digits of a fraction
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
MAX_OFFSET_MINUTES = 14 * 60  # DateTimeOffset refuses an offset past 14 hours, and minutes past 59


def dotnet_strip(text):
    """string.Trim(): the characters that dotnet_blank reads as white space are cut at both ends (Python's strip cuts more)."""
    start, end = 0, len(text)
    while start < end and dotnet_blank(text[start]):
        start += 1
    while end > start and dotnet_blank(text[end - 1]):
        end -= 1
    return text[start:end]


MAX_JSON_DEPTH = 64  # System.Text.Json's default depth for JsonNode.Parse


def json_stop(text):
    """The index of the first token outside strings that System.Text.Json refuses and Python's parser reads: a NaN, Infinity or
    -Infinity literal (the index of the letters, as Lite reports it), or the bracket that opens level 65. None for no such token."""
    depth, i, n = 0, 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
        elif c in "[{":
            depth += 1
            if depth > MAX_JSON_DEPTH:
                return i
        elif c in "]}":
            depth -= 1
        elif text.startswith("NaN", i) or text.startswith("Infinity", i):
            return i
        elif text.startswith("-Infinity", i):
            return i + 1
        i += 1
    return None


def json_array_problem(text, shape):
    """(items, sentence) for a text that holds a JSON array, as links and queries_run read it (JsonNode.Parse, then an array
    test): items is a list and the sentence None, or items is None and the sentence says why not. Lite's `not valid JSON (line L,
    byte B).` takes its position from System.Text.Json, which the replay takes from Python's parser, so the words match and
    the position can differ. A NaN or Infinity literal and a nesting past 64 levels, which Python reads, are refused at the
    token where System.Text.Json stops, as Lite words them (#123)."""
    stop = json_stop(text)
    try:
        root, at = parse_evidence(text), stop
    except json.JSONDecodeError as e:
        root, at = None, e.pos if stop is None or e.pos < stop else stop
    except ValueError:
        root, at = None, stop
    if at is not None:
        line_start = text.rfind("\n", 0, at) + 1
        return None, f"not valid JSON (line {text.count(chr(10), 0, at) + 1}, byte {len(text[line_start:at].encode('utf-8', 'surrogatepass')) + 1})."
    if root is None:
        return None, "not valid JSON."
    if not isinstance(root, list):
        return None, f"must be a JSON array of {shape}."
    return root, None


# A host of labels with one dot between them (and one at the end). Every character past ASCII counts as a letter except U+FFFE,
# which Lite refuses (the range skips it and keeps U+FFFF), and the three full stops that Lite reads as dots (U+3002, U+FF0E,
# U+FF61) are made dots before the match (#123).
HOST_TEXT = re.compile(r"[A-Za-z0-9_\-\u0080-\ufffd\uffff-\U0010FFFF]+(?:\.[A-Za-z0-9_\-\u0080-\ufffd\uffff-\U0010FFFF]+)*\.?")
HOST_FULL_STOPS = re.compile(r"[\u3002\uff0e\uff61]")


def ipv6_text(text):
    """True for the text of an IPv6 address, with or without a zone after a percent sign."""
    try:
        ipaddress.IPv6Address(text)
    except ValueError:
        return False
    return True


def url_problem(url):
    """Lite's InvestigationReportLinks.UrlProblem: None for an absolute https URL with a host and no user info. Lite's last
    check is Uri.TryCreate, which the replay reads as a host that is not empty, a port that is digits up to 65535 and only one
    of them, a host of labels of letters (any character past ASCII counts as one), digits, hyphens and underscores with one dot
    between them (and one at the end), and a bracketed host that closes and holds an IPv6 address, which Lite lets anything but a
    port follow. Lite refuses a host of more than 256 UTF-16 units when one of its labels is over 63 (a trailing dot counts, a
    port does not), and the replay does too. It takes a host of 256 with a U+3002 in it, which Lite refuses (#123)."""
    if not isinstance(url, str) or dotnet_blank(url):
        return "missing."
    if utf16_len(url) > MAX_URL_CHARS:
        return f"{utf16_len(url)} characters, over {MAX_URL_CHARS}."
    if any(dotnet_blank(c) or unicodedata.category(c) == "Cc" for c in url):
        return "contains whitespace or a control character."
    if url.startswith("//") or "\\" in url:
        return "a UNC path (\\\\server\\share or //server/share) is refused."
    if url[:5].lower() == "file:":
        return "a file URL is refused."
    if url[:5].lower() == "http:":
        return "http is refused; use https."
    if url[:8].lower() != "https://":
        return "not an https URL."
    rest = url[8:]
    authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
    if "@" in authority:
        return "user info (a name or password before @) is refused."
    if authority.startswith("["):  # a bracketed host must close and hold an IPv6 address, then at most a port
        inside, closed, after = authority[1:].partition("]")
        host, port = inside, after[1:] if after.startswith(":") else ""  # Uri.TryCreate takes `[::1]x` and `[::1]]` as the host
        if not closed or not ipv6_text(inside):
            return "not an absolute https URL with a host."
    else:
        host, _, port = authority.partition(":")
        dotted = HOST_FULL_STOPS.sub(".", host)
        if ":" in port or not HOST_TEXT.fullmatch(dotted):  # at most one port, and dotted labels
            return "not an absolute https URL with a host."
        if utf16_len(dotted) > 256 and any(utf16_len(label) > 63 for label in dotted.split(".")):  # Lite's host length rule (#123)
            return "not an absolute https URL with a host."
    if not host or (port and not (port.isascii() and port.isdigit() and int(port) <= 65535)):
        return "not an absolute https URL with a host."
    return None


def links_problem(text):
    """Lite's InvestigationReportLinks.Validate: None, or the sentence for `links`. Blank, `[]` and `null` are no links."""
    if not isinstance(text, str) or dotnet_blank(text) or dotnet_strip(text) in ("[]", "null"):
        return None
    items, why = json_array_problem(text, "{kind, url, key}")
    if why is not None:
        return why
    if len(items) > MAX_LINKS:
        return f"{len(items)} links, over {MAX_LINKS}."
    problems = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            problems.append(f"item {i} is not an object.")
            continue
        kind, url = item.get("kind"), item.get("url")
        key = dotnet_strip(item["key"]) if isinstance(item.get("key"), str) else None
        if not isinstance(kind, str) or kind not in LINK_KINDS:
            problems.append(f"item {i} kind '{kind if isinstance(kind, str) else ''}' is not {LINK_KINDS_TEXT}.")
        if (why := url_problem(url)) is not None:
            problems.append(f"item {i} url: {why} {URL_RULE}")
        if key is not None and utf16_len(key) > MAX_KEY_CHARS:
            problems.append(f"item {i} key: {utf16_len(key)} characters, over {MAX_KEY_CHARS}.")
    return " ".join(problems) if problems else None


def links_recorded(text):
    """The number of distinct urls of a links value that links_problem passed, which is what Lite's ReportedAnswer gives as
    links_recorded: each link once per url (ordinal), the first kept. 0 for no links."""
    if not isinstance(text, str) or dotnet_blank(text) or dotnet_strip(text) in ("[]", "null"):
        return 0
    items, _ = json_array_problem(text, "{kind, url, key}")
    return len({item["url"] for item in items}) if items else 0


def queries_run_items(text):
    """(items, sentence) of InvestigationReportFields.Validate: items is the list of statements, [] for no queries_run (blank,
    `[]` or `null`), and the sentence says why a value is not a JSON array of strings."""
    if not isinstance(text, str) or dotnet_blank(text) or dotnet_strip(text) in ("[]", "null"):
        return [], None
    items, why = json_array_problem(text, "statement strings")
    if why is not None:
        return None, why
    for i, item in enumerate(items):
        if not isinstance(item, str):
            return None, f"item {i} is not a string."
    return items, None


def queries_run_caps(text):
    """InvestigationReportFields.CapProblems as (cap, sentence): over 20 statements, then each statement over 2,000 characters,
    and nothing for a value that is not a valid array (the invalid check says so)."""
    items, why = queries_run_items(text)
    if why is not None:
        return []
    found = []
    if len(items) > MAX_QUERIES_RUN:
        found.append((MAX_QUERIES_RUN, f"queries_run: {len(items)} items, over {MAX_QUERIES_RUN}."))
    found += [(MAX_QUERY_CHARS, f"queries_run: item {i} is {utf16_len(item)} characters, over {MAX_QUERY_CHARS}.")
              for i, item in enumerate(items) if utf16_len(item) > MAX_QUERY_CHARS]
    return found


def follow_up_problem(text, now):
    """Lite's InvestigationReportFields.ValidateFollowUp: None for a blank text or an ISO 8601 time after `now` and at most 30
    days ahead (a time with no offset is UTC), else the sentence. `now` is an aware UTC datetime. The time is kept in 100 ns ticks
    as .NET keeps it: a fraction of more than seven digits is rounded at the eighth, and an offset past 14 hours or with more than
    59 minutes is not a time (#123)."""
    if not isinstance(text, str) or dotnet_blank(text):
        return None
    not_a_time = "not a time; give an ISO 8601 time such as 2026-11-01T09:00:00Z."
    m = FOLLOW_UP_TIME.fullmatch("".join(" " if dotnet_blank(c) else c for c in dotnet_strip(text)))
    if m is None:
        return not_a_time
    year, month, day, hour, minute, second, fraction, zulu, sign, hhmm_hours, hhmm_minutes, hours, minutes = m.groups()
    if day is None and (zulu or sign == "-"):  # .NET reads no zone after a month alone, and a minus there is the day (#123)
        return not_a_time
    offset_minutes = (int(hhmm_hours or hours or 0) * 60 + int(hhmm_minutes or minutes or 0)) if sign else 0
    if sign and (int(hhmm_minutes or minutes or 0) > 59 or offset_minutes > MAX_OFFSET_MINUTES):
        return not_a_time
    try:
        moment = datetime(int(year), int(month), int(day or 1), int(hour or 0), int(minute or 0), int(second or 0), tzinfo=timezone.utc)
        moment -= (1 if sign == "+" else -1) * timedelta(minutes=offset_minutes) if sign else timedelta(0)
    except (ValueError, OverflowError):
        return not_a_time
    digits = fraction or ""
    ticks = int(digits[:7].ljust(7, "0")) + (1 if len(digits) > 7 and digits[7] >= "5" else 0)
    moment_ticks = (moment - EPOCH) // timedelta(seconds=1) * TICKS_PER_SECOND + ticks
    now_ticks = (now - EPOCH) // timedelta(microseconds=1) * 10
    if moment_ticks <= now_ticks:
        return "must be after now."
    if moment_ticks > now_ticks + MAX_FOLLOW_UP_DAYS * 86400 * TICKS_PER_SECOND:
        return f"is more than {MAX_FOLLOW_UP_DAYS} days ahead."
    return None


def family_of_id(text):
    """(guid, sentence) of InvestigationReportFields.ValidateFamilyOf: (None, None) for a blank text, the id of a text that
    Guid.TryParse reads, else (None, the sentence)."""
    if not isinstance(text, str) or dotnet_blank(text):
        return None, None
    guid = guid_of(text)
    if guid is None:
        return None, "not a request id. Give the full request_id, a UUID, not a short form such as its first 8 characters."
    return guid, None


def report_problems(arguments, now=None):
    """Lite's ValidateReport for the fields that the lab models, then links, family_of, queries_run and follow_up_at as SubmitAsync
    adds them, as (field, sentence) in that order: an empty list is a valid report. Lengths are UTF-16 units, as in Lite.
    `now` (an aware UTC datetime, the clock of the call) is what follow_up_at is judged against. The caps on root_cause,
    evidence and queries_run are checked apart, by cap_problems, as Lite checks them apart and before this, and the lookup of
    family_of, which needs the requests of the store, is Replay.submit's."""
    problems = []
    text = lambda key: arguments.get(key) if isinstance(arguments.get(key), str) else None  # noqa: E731
    if guid_of(arguments.get("request_id")) is None:
        problems.append(("request_id", "missing or not a request id."))
    if guid_of(arguments.get("claim_id")) is None:
        problems.append(("claim_id", "missing or not a claim id."))
    verdict = text("verdict")
    if verdict is None or not verdict.strip():
        problems.append(("verdict", "missing; give real, false_positive or needs_person."))
    elif verdict not in VERDICTS:
        problems.append(("verdict", f"'{verdict}' is not real, false_positive or needs_person."))
    if text("root_cause") is None or not text("root_cause").strip():
        problems.append(("root_cause", "missing; say what caused the alert, or that you could not tell."))
    summary = text("summary")
    if summary is None or not summary.strip():
        problems.append(("summary", "missing."))
    elif utf16_len(summary.strip()) > MAX_SUMMARY:
        problems.append(("summary", f"{utf16_len(summary.strip())} characters, over {MAX_SUMMARY}."))
    note = text("proposed_note")
    if note is not None and note.strip() and utf16_len(note.strip()) > MAX_NOTE:
        problems.append(("proposed_note", f"{utf16_len(note.strip())} characters, over {MAX_NOTE}."))
    if (why := evidence_problem(arguments.get("evidence"))) is not None:
        problems.append(("evidence", why))
    proposals = text("action_proposals")
    if proposals is not None and proposals.strip() and proposals.strip() not in ("[]", "null"):
        problems.append(("action_proposals", "refused at Level 1; an investigation proposes no action. Omit it."))
    fmt = arguments.get("report_format")
    if isinstance(fmt, bool) or not isinstance(fmt, int):
        problems.append(("report_format", "missing or not a whole number; give 1."))
    # SubmitAsync adds these four after ValidateReport, in this order (#123)
    if (why := links_problem(arguments.get("links"))) is not None:
        problems.append(("links", why))
    if (why := family_of_id(arguments.get("family_of"))[1]) is not None:
        problems.append(("family_of", why))
    if (why := queries_run_items(arguments.get("queries_run"))[1]) is not None:
        problems.append(("queries_run", why))
    if (why := follow_up_problem(arguments.get("follow_up_at"), now or datetime.now(timezone.utc))) is not None:
        problems.append(("follow_up_at", why))
    return problems


class Replay:
    """The answers of one night. `handle` takes one parsed JSON-RPC request and returns the response dict, or None for a
    notification. `state_file` and `submit_file` are for an incident night only (see the top of the file): the file that holds
    the claim and the report between two replays, and the file that gets the arguments of the first accepted submit."""

    def __init__(self, night, nights_dir=None, tools=None, state_file=None, submit_file=None, log_windows=False, clock=None):
        self.night = night
        # The time that follow_up_at is judged against, as Lite judges it against the time of the call, never the as_of of
        # the night: a follow-up is asked for ahead of the day it is asked on (#123). A test passes its own clock.
        self.clock = clock if clock is not None else lambda: datetime.now(timezone.utc)
        self.log_windows = log_windows is True
        self.tools = list(tools if tools is not None else load_tools())
        check_night_name(night)  # before the name makes a path
        if (Path(nights_dir or NIGHTS) / night / INVESTIGATION_FILE).is_file():
            have = {t["name"] for t in self.tools}
            self.tools += [t for t in load_investigation_tools() if t["name"] not in have]
        elif state_file is not None or submit_file is not None:
            raise ValueError(f"night {night} has no {INVESTIGATION_FILE}, so a state file or a submit file means nothing for it")
        self.recorded = load_night(night, nights_dir, self.tools)
        self.window = load_window(night, nights_dir)
        self.investigation = load_investigation(night, nights_dir, self.recorded)
        self.change = load_change(night, nights_dir, self.recorded, self.window)
        for rule in self.change_rules if self.change is not None else ():
            try:
                problem = rule(self.change)
            except (TypeError, OverflowError) as e:
                # A recording that holds a null or a text where a rule reads a list, a time or a number, or a width of 10**20
                # minutes, is refused at start like any other recording that disagrees, never a traceback (#123).
                problem = f"{rule.__name__} cannot read the recordings ({type(e).__name__}: {str(e)[:80]})"
            if problem is not None:
                raise ValueError(f"night {night} does not agree with itself: {problem}")
        self.state = InvestigationState(state_file, night)
        self.submit_file = Path(submit_file) if submit_file is not None else None
        self._lock = threading.Lock()
        if self.investigation is not None:
            self.state.read()  # a state file that is not valid is refused at start

    change_rules = CHANGE_RULES

    def wait_trend(self, server, wait_type):
        """(text, server) for get_wait_trend on any night (#185): a recording is keyed `<server>/<wait type>`, so one night
        answers a call for each wait type. A wait type that the night does not hold, on a server that it does, answers an
        `empty` envelope, as Lite does for a wait with no samples in the window. A server it does not hold has no recording."""
        table = self.recorded.get(WAIT_TREND_TOOL, {})
        if not isinstance(server, str) or not isinstance(wait_type, str) or "/" in server or "/" in wait_type:
            return None, server
        value = table.get(f"{server}/{wait_type}")
        if value is not None:
            return (value if isinstance(value, str) else json.dumps(value)), server
        if any(k.startswith(server + "/") for k in table):
            # Lite's TrendPayloads.WaitTrendMiss for a wait type the collector stores: the words, and the wait types that
            # do have data, heaviest total first as GetDistinctWaitTypesAsync orders them (#188).
            collected = [k[len(server) + 1:] for k in table if k.startswith(server + "/")]
            stats = as_doc(self.recorded.get("get_wait_stats", {}).get(server) or {})
            rows = stats.get("waits", []) if isinstance(stats, dict) else []
            totals = {r.get("wait_type"): r.get("total_wait_time_ms", r.get("wait_time_ms")) or 0 for r in rows if isinstance(r, dict)}
            collected.sort(key=lambda w: (-totals.get(w, 0), w))
            hours = self.window["hours_back"]
            start = (self.window["as_of"] - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")
            message = (f"No trend data for wait type '{wait_type[:80]}' in the last {hours}h. The collector stores this wait type, "
                       "so there was no waiting on it in this window (or the name is misspelled: hints.collected_wait_types "
                       f"lists the {len(collected)} that do have data).")
            return json.dumps({"status": "empty", "message": message,
                               "hints": {"collected_wait_types": collected, "effective_start": start, "window_truncated": False,
                                         "truncation_note": None}}), server
        return None, server

    def server_properties(self, server):
        """(text, server) for get_server_properties on a change night: the properties of the night's server, made from the
        marker and the window of the night. `sqlserver_start_time` is the `server_start` of change.json as a UTC time with Z,
        next to `captured_at` (a time of the night, as in get_server_config), and null when the marker has none (#191). A server
        the night does not hold has no recording."""
        if server != self.change["server"]:
            return None, server
        start = self.change["server_start"]
        return json.dumps({"server_name": server, "captured_at": self.window["captured_at_text"],
                           "sqlserver_start_time": None if start is None else start.strftime("%Y-%m-%dT%H:%M:%SZ")}), server

    @staticmethod
    def no_server_named(arguments):
        """True when a call names no server: none, null or only blanks, as ServerResolver reads it. Another value is a name."""
        value = arguments.get("server_name")
        return value is None or (isinstance(value, str) and not value.strip())

    def server_rows(self, only_enabled=True):
        """The rows of the night's list_servers recording that Lite's ServerResolver picks from (#188): the enabled servers, which
        every read tool resolves over (ServerManager.GetEnabledServers), or with only_enabled False every server the recording
        lists, which get_collector_schedules resolves over (GetAllServers). None when the night holds no list_servers recording,
        so a night without one keeps answering a named server from its other recordings alone (#123)."""
        doc = self.recorded.get("list_servers", {}).get("_")
        doc = as_doc(doc) if doc is not None else None
        rows = doc.get("servers") if isinstance(doc, dict) else None
        if not isinstance(rows, list):
            return None if doc is None else []
        return [s for s in rows if isinstance(s, dict) and isinstance(s.get("server_name"), str)
                and (s.get("enabled", True) or not only_enabled)]

    def enabled_servers(self, only_enabled=True):
        """The names of the enabled servers of the night, from its list_servers recording: what Lite's ServerResolver picks from
        when a call names no server (#188). With only_enabled False, every server the recording lists."""
        return [s["server_name"] for s in self.server_rows(only_enabled) or []]

    @staticmethod
    def available_servers(rows):
        """Lite's ServerResolver.ListAvailableServers: one line for each server, `display (name)` when it has a display name that
        is not its name, else the name, or the words for none. A server's read-only tag is not in the recording."""
        if not rows:
            return "No servers are configured."
        return "\n".join(r["server_name"] if not r.get("display_name") or r["display_name"] == r["server_name"]
                         else f"{r['display_name']} ({r['server_name']})" for r in rows)

    @staticmethod
    def resolve_name(rows, value):
        """(server, refusal text) for a name sent to a tool, as ServerResolver.ResolveIn answers it over `rows`: the name is
        trimmed, and the server_name that equals it exactly picks that server (case first, then case ignored) when it is the one.
        Else every server whose name or display name equals it with the case ignored, else every server one of which contains it
        (OrdinalIgnoreCase). One server is the answer, none is Lite's miss with its list, and several are Lite's ambiguity
        refusal (McpHelpers.ServerMissOpening, then ListAvailableServers or ListCandidates). The recording holds one registration
        for each host, so its storage name is its server_name and its kind is `plain`."""
        name = dotnet_strip(value)
        upper = ordinal_upper
        seen, distinct = set(), []
        for row in rows:
            if row["server_name"] not in seen:
                seen.add(row["server_name"])
                distinct.append(row)
        for same in (lambda r: r["server_name"] == name, lambda r: same_ignoring_case(r["server_name"], name)):
            if len(by_storage := [r for r in distinct if same(r)]) == 1:
                return by_storage[0]["server_name"], None
        shown = lambda r: r.get("display_name") if isinstance(r.get("display_name"), str) else ""  # noqa: E731
        found, how = [r for r in distinct if same_ignoring_case(r["server_name"], name) or same_ignoring_case(shown(r), name)], "exact"
        if not found:
            found, how = [r for r in distinct if upper(name) in upper(r["server_name"]) or upper(name) in upper(shown(r))], "partial"
        if len(found) == 1:
            return found[0]["server_name"], None
        if not found:
            opening = f"Could not resolve server. No monitored server matches '{name}'."
            return None, refusal("server_name", f"{opening} Available servers:\n{Replay.available_servers(rows)}")
        listed = "\n".join(f"{r['server_name']} [plain]" if not shown(r) or shown(r) == r["server_name"]
                           else f"{r['server_name']} [plain] ({shown(r)})" for r in found)
        return None, refusal("server_name", f"'{name}' matches {len(found)} monitored servers"
                             + (" (several registrations share that name)" if how == "exact" else " (as part of their names)")
                             + f". Pass one server's full name from this list:\n{listed}")

    def tool(self, name):
        return next(t for t in self.tools if t["name"] == name)

    def pick_server(self, name, arguments):
        """(server, refusal text) for a call, the one place that reads server_name (#188, #197). A tool that takes a server_name
        which is not required answers a call with no name as Lite's ServerResolver.ResolveIn does: the night's one enabled
        server when it holds one, else Lite's `invalid` refusal, which says that a name is needed when the night holds several
        servers and that none is configured when it holds none. A name that a tool takes is resolved over the night's list_servers
        recording as Lite resolves it, exact then partial (resolve_name): the server it picks is the server_name of the
        recording, and one that picks none or several is Lite's `invalid` refusal, for every tool that lists server_name
        (get_collector_schedules resolves over every server the recording lists, the others over the enabled ones). A night
        with no list_servers recording, a tool that has no server_name, and a call with no name for a tool that only filters by
        it, are returned as they were sent, a text or None."""
        schema = self.tool(name).get("inputSchema", {})
        value = arguments.get("server_name")
        listed = "server_name" in schema.get("properties", {})
        takes_name = listed and "server_name" not in schema.get("required", [])
        if listed and isinstance(value, str) and not self.no_server_named(arguments):
            rows = self.server_rows(only_enabled=name not in SERVER_FILTER_TOOLS)
            return (value, None) if rows is None else self.resolve_name(rows, value)
        if not (takes_name and name not in SERVER_FILTER_TOOLS and self.no_server_named(arguments)):
            return (value if isinstance(value, str) else None), None
        servers = self.server_rows()
        if servers is not None and len(servers) == 1:
            return servers[0]["server_name"], None  # Lite's one-server default
        # Lite's McpHelpers.ServerMissOpening, then ServerResolver.ListAvailableServers.
        opening = "Could not resolve server."
        if servers and len(servers) > 1:
            opening += f" server_name is required because {len(servers)} servers are monitored."
        return None, refusal("server_name", f"{opening} Available servers:\n{self.available_servers(servers)}")

    def bucket_width(self, arguments):
        """bucket_minutes as Lite reads it: a whole number given as digits in text is that number (#197)."""
        return int_from_text(arguments.get("bucket_minutes"))

    def value_refusal(self, name, arguments):
        """The text of Lite's refusal for an argument whose parameter cannot read its value, or None (McpUnknownArgumentGuard's
        value check, which asks the binder). Every answer of Lite with isError true comes from the guard, so a value that the
        binder cannot read (0.5 or 60.0 for an integer, a number for text, a null for an int) is refused here with isError true
        before any tool reads it, and a value it reads is passed on. Only a key that tools.json lists is judged (#123)."""
        listed = self.tool(name).get("inputSchema", {}).get("properties", {})
        problems = []
        for key in sorted(k for k in arguments if k in listed):
            nullable = key == "bucket_minutes" or (name, key) in NULLABLE_INTEGERS
            if (sentence := value_problem(name, key, arguments[key], listed[key].get("type"), nullable)) is not None:
                problems.append((key, sentence))
        if not problems:
            return None
        return refusal(problems[0][0], " ".join(s for _, s in problems) + f" Accepted parameters: {', '.join(sorted(listed))}. "
                       "The call was refused before it ran, because the tool cannot read "
                       + ("this value." if len(problems) == 1 else "these values."))

    def bound(self, name, arguments):
        """The arguments as Lite's binder hands them to the tool: a number given as digits in text for an integer parameter is
        that number, so `"12"` for hours_back is the 12 hours of the night and no other window. A value that value_refusal
        passed is read here, and one that it refused never gets here (#123)."""
        listed = self.tool(name).get("inputSchema", {}).get("properties", {})
        read = lambda k, v: binder_int(v) if listed.get(k, {}).get("type") == "integer" and isinstance(v, str) else None  # noqa: E731
        return {k: v if read(k, v) is None else read(k, v) for k, v in arguments.items()}

    def guard_refusal(self, name, arguments):
        """The text of Lite's argument guard (McpUnknownArgumentGuard), or None: it answers with isError true before the tool
        runs. A key that the tool does not list is refused for the tools in UNKNOWN_ARGUMENT_TOOLS (Refuse), then a value that
        its parameter cannot read (value_refusal), then a required argument that the call leaves out (RefuseMissingRequired,
        which counts a key sent as null as present) (#197)."""
        schema = self.tool(name).get("inputSchema", {})
        listed = schema.get("properties", {})
        accepted = ", ".join(sorted(listed))  # ordinal order, as Lite lists them
        if name in UNKNOWN_ARGUMENT_TOOLS and (unknown := sorted(k for k in arguments if k not in listed)):
            # The words of McpUnknownArgumentGuard.Envelope (#204): the near miss of each key, a note when a key differs from a
            # parameter by letter case only, then the accepted parameters (or that there are none) and why the call was refused.
            named = ", ".join(f"'{k}'" for k in unknown)
            sentence = f"Unknown argument{'' if len(unknown) == 1 else 's'} {named} for tool '{name}'."
            near = [f"'{k}' -> '{match}'" for k in unknown if (match := nearest_parameter(k, listed)) is not None]
            if near:
                sentence += f" Did you mean {', '.join(near)}?"
            if any(same_ignoring_case(p, k) for k in unknown for p in listed):
                sentence += " Argument names must match exactly, including letter case."
            sentence += f" Accepted parameters: {accepted}." if listed else " This tool accepts no parameters."
            sentence += (" The call was refused rather than run without it, because an argument this tool does not "
                         "declare would have been dropped and the answer would have been to a different question.")
            return refusal(unknown[0], sentence)
        if (text := self.value_refusal(name, arguments)) is not None:
            return text
        if missing := sorted(k for k in schema.get("required", []) if k not in arguments):
            named = ", ".join(f"'{k}'" for k in missing)
            sentence = (f"Missing required argument{'' if len(missing) == 1 else 's'} {named} for tool '{name}'. "
                        f"Accepted parameters: {accepted}. The call was refused before it ran, because the tool cannot run without "
                        f"{'it' if len(missing) == 1 else 'them'}.")
            return refusal(missing[0], sentence)
        return None

    def lookup(self, name, arguments):
        """(text, server) of the recording for this call, or (None, server) when there is none."""
        server, _ = self.pick_server(name, arguments)
        if self.change is not None and name == SERVER_PROPERTIES_TOOL:
            return self.server_properties(server)
        if name == WAIT_TREND_TOOL:
            return self.wait_trend(server, arguments.get("wait_type"))
        collector = arguments.get("collector_name")
        table = self.recorded.get(name, {})
        # The keys are built from these two texts, with a `/` between them. A `/` in either would let the key of a
        # collector answer for a server alone (a server_name of `lab-a/deadlocks`), so it has no recording (#227).
        if (server is not None and "/" in server) or (isinstance(collector, str) and "/" in collector):
            return None, server
        keys = []
        if server is not None and isinstance(collector, str):
            keys.append(f"{server}/{collector}")
        keys.append(server if server is not None else "_")
        for key in keys:
            if key in table:
                value = table[key]
                return (value if isinstance(value, str) else json.dumps(value)), server
        return None, server

    def wrong_window(self, name, arguments):
        """The text that says what the night holds, for a call that sends another window, a database or a width than the ones
        recorded, else None. Only a tool whose input schema has the argument is checked, and an argument that is missing
        is another window: Lite reads a missing as_of as now, which is not this night (#227). No tool takes a query_id any more:
        Lite's trends sum across every query, so the night's query_id is a fact of the recordings and no argument (#204)."""
        properties = next(t for t in self.tools if t["name"] == name).get("inputSchema", {}).get("properties", {})
        window, parts = self.window, []
        hours = arguments.get("hours_back")
        as_of_wrong = "as_of" in properties and parse_instant(arguments.get("as_of")) != window["as_of"]
        hours_wrong = "hours_back" in properties and (isinstance(hours, bool) or hours != window["hours_back"])
        if as_of_wrong or hours_wrong:
            parts.append(f"the night holds one window, as_of {window['as_of_text']} with hours_back {window['hours_back']}, "
                         "so ask again with that window")
        database = arguments.get("database_name")
        if name in ALL_QUERY_TREND_TOOLS and database is not None and not dotnet_blank(str(database)):
            # Lite limits the series to one database, and the night holds the series over every database only (#197, #204).
            parts.append("the night holds the trend over every database, so ask again with no database_name")
        width = self.bucket_width(arguments)
        auto = auto_bucket_minutes(window["hours_back"])
        if name == WAIT_TREND_TOOL and width is not None and width != auto:
            parts.append(f"the night holds {name} at bucket_minutes {auto} only, so ask again with that width or with none")
        elif name == "get_query_duration_trend" and (auto if width is None else width) != ALL_QUERY_TREND_BUCKET:
            # The night holds the hour only. A call with no width gets the width that Lite sizes to the window (TrendBuckets.AutoMinutes,
            # the same budget as get_wait_trend), so it is the hour only for a window where that is 60 (#204).
            held = ALL_QUERY_TREND_BUCKET
            if auto == held:
                parts.append(f"the night holds {name} at bucket_minutes {held} only, so ask again with that width or with none")
            elif width is None:
                parts.append(f"the night holds {name} at bucket_minutes {held} only, and Lite sizes a call with none to {auto} "
                             f"minutes for this window, so ask again with bucket_minutes {held}")
            else:
                parts.append(f"the night holds {name} at bucket_minutes {held} only, so ask again with that width")
        return ". ".join(parts) or None

    def refused(self, name, arguments):
        """The `invalid` text that Lite answers for a get_wait_trend call it refuses before it reads anything, else None: no
        wait_type, or a bucket_minutes it does not allow (#185). It comes before the recording and the window, as in Lite."""
        if name == WAIT_TREND_TOOL:
            wait_type = arguments.get("wait_type")
            if wait_type is None:
                return refusal("wait_type", "wait_type is required: the exact wait type name, e.g. CXPACKET, PAGEIOLATCH_SH.")
            if not isinstance(wait_type, str):
                return refusal("wait_type", "wait_type must be text.")
        _, text = self.pick_server(name, arguments)
        if text is not None:
            return text
        limit = arguments.get("limit")
        # A bool never gets here: the argument guard refuses it as a value its parameter cannot read, and `bound` hands on ints only.
        if name == "get_object_locking" and isinstance(limit, int):
            # Lite asks McpHelpers.ValidateTop after it resolves the server and before it reads (#323): 1 to MaxTop, every int
            # outside it is refused, on a night with no list_servers recording too. A server the night does not list never gets
            # here: pick_server has already answered Lite's miss, so its call gets no limit refusal, as Lite's order (resolve,
            # then validate) puts the server first (#123).
            if limit <= 0:
                return refusal("limit", f"Invalid limit value '{limit}'. Must be a positive integer (1-{MAX_TOP}).")
            if limit > MAX_TOP:
                return refusal("limit", f"limit value '{limit}' exceeds maximum of {MAX_TOP}. Use a smaller value.")
        if name == "get_query_duration_trend":
            # This tool asks ValidateWindow with the same 168-hour ceiling first (McpQueryTools), then the width (#123).
            if (text := hours_back_refusal(arguments.get("hours_back"))) is not None:
                return text
            # The width of the duration trend is resolved by the same TrendBuckets as get_wait_trend's (#204), so a width that is
            # not a whole number from 1 to 1440 is `invalid` here too: 60.0 was read as 60 and answered (#123). Only the
            # window of the night is used for the point cap, as this tool's hours_back is checked by wrong_window.
            width = self.bucket_width(arguments)
            return None if width is None else bucket_refusal(self.window["hours_back"], width)
        if name != WAIT_TREND_TOOL:
            return None
        hours = arguments.get("hours_back")
        if (text := hours_back_refusal(hours)) is not None:
            return text  # before the width, as Lite asks ValidateWindow first (#197)
        width = self.bucket_width(arguments)
        if width is None:
            return None
        return bucket_refusal(self.window["hours_back"] if isinstance(hours, bool) or not isinstance(hours, int) else hours, width)

    def call(self, request_id, params):
        name = params.get("name")
        if not isinstance(name, str) or name not in {t["name"] for t in self.tools}:
            return rpc_error(request_id, -32602, f"unknown tool: {str(name)[:80]}")
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            return rpc_error(request_id, -32602, f"the arguments of {name} must be an object")
        if self.investigation is not None and name in INVESTIGATION_TOOLS:
            if (text := self.value_refusal(name, arguments)) is not None:  # the same guard, before the tool (#123)
                return {"jsonrpc": "2.0", "id": request_id, "result": {"content": [{"type": "text", "text": text}], "isError": True}}
            return {"jsonrpc": "2.0", "id": request_id, "result": self.investigate(name, self.bound(name, arguments))}
        if (text := self.guard_refusal(name, arguments)) is not None:
            return {"jsonrpc": "2.0", "id": request_id, "result": {"content": [{"type": "text", "text": text}], "isError": True}}
        arguments = self.bound(name, arguments)
        if (text := self.refused(name, arguments)) is not None:
            return {"jsonrpc": "2.0", "id": request_id, "result": {"content": [{"type": "text", "text": text}], "isError": False}}
        text, server = self.lookup(name, arguments)
        inside = self.log_in_window(name, text, arguments) if self.log_windows and text is not None else None
        if text is None:
            text = f"no recording of {name} for server {server if server is not None else NO_SERVER} in night {self.night}"
            result = {"content": [{"type": "text", "text": text}], "isError": True}
        elif inside is not None:
            result = {"content": [{"type": "text", "text": inside}], "isError": False}
        elif (why := self.wrong_window(name, arguments)) is not None:
            text = f"no recording of {name} for server {server if server is not None else NO_SERVER} in night {self.night}: {why}"
            result = {"content": [{"type": "text", "text": text}], "isError": True}
        else:
            result = {"content": [{"type": "text", "text": self.with_read_time(name, self.object_locking_page(name, text, arguments, self.answer_name(server)))}],
                      "isError": False}
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def answer_name(self, server):
        """The name Lite's answers give a server, ServerResolver.AnswerNameOf: its display name when exactly one enabled server
        carries that name (trimmed, case ignored), else its storage name. A night with no list_servers recording, or a server it
        does not list, has no display name to give, so the name is the storage name (#123)."""
        rows = self.server_rows() or []
        row = next((r for r in rows if r["server_name"] == server), None)
        display = row.get("display_name") if row is not None else None
        if not isinstance(display, str) or dotnet_blank(display):
            return server
        holders = [r for r in rows if isinstance(r.get("display_name"), str)
                   and same_ignoring_case(dotnet_strip(r["display_name"]), dotnet_strip(display))]
        return display if len(holders) == 1 else server

    @staticmethod
    def object_locking_page(name, text, arguments, server=None):
        """The recorded get_object_locking answer as Lite filters it (#323): `database_name` keeps the rows of that database (a
        blank is no filter), and a filter that leaves no row answers Lite's `empty` status. `limit` is accepted and not applied: the
        nights hold one object row for a server, so a cap of 1 or more keeps every row (a limit Lite's ValidateTop refuses is
        refused before this, in `refused`). Any other tool, and an answer that holds no `objects` list, is given as recorded."""
        if name != "get_object_locking":
            return text
        try:
            doc = json.loads(text)
        except ValueError:
            return text
        rows = doc.get("objects") if isinstance(doc, dict) else None
        if not isinstance(rows, list):
            return text
        database = arguments.get("database_name")
        if isinstance(database, str) and not dotnet_blank(database):
            rows = [r for r in rows if isinstance(r, dict) and r.get("database_name") == database]
            if not rows:
                # Lite's words when the filter leaves no row and the server holds rows in other databases (the recorded answer holds
                # rows, so the server does): the status word, no `hints` (Lite sends none when it has no optimized-locking note),
                # and the pointer to get_database_sizes (#123).
                return json.dumps({"status": "empty", "message": f"No lock/latch contention in database '{database}' on {server} at the "
                                   "latest snapshot, though other databases on the server have some. Check the database name against "
                                   "get_database_sizes : the filter matches exactly, and an excluded or renamed database looks "
                                   "identical to one with no contention."})
        return text if rows == doc["objects"] else json.dumps({**doc, "objects": rows})

    def log_in_window(self, name, text, arguments):
        """The text of get_collection_log for a window inside the night's window, when log_windows is on, else None (#147 part 9a).
        The window is as_of - hours_back to as_of, and it must lie inside the night's window and differ from it: the night's own
        window gets the recording as it is. The recording must be a page of runs whose times all read. The runs from the start
        to as_of, both edges in (Lite's collection_time >= start AND <= as_of), are kept newest first and cut at `limit` (Lite's
        default is 200), and `truncated` says that more runs were in the window. effective_start is the start of the window, or
        the recorded one when the night's store starts later. A window with no run gets Lite's empty envelope."""
        if name != "get_collection_log":
            return None
        hours, limit, end = arguments.get("hours_back"), arguments.get("limit", 200), parse_instant(arguments.get("as_of"))
        if isinstance(hours, bool) or not isinstance(hours, int) or hours < 1 or end is None:
            return None
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            return None
        start, night_start = end - timedelta(hours=hours), self.window["as_of"] - timedelta(hours=self.window["hours_back"])
        if not night_start <= start < end <= self.window["as_of"] or (end, hours) == (self.window["as_of"], self.window["hours_back"]):
            return None
        try:
            doc = json.loads(text)
        except ValueError:
            return None
        if not isinstance(doc, dict) or doc.get("status") is not None or not isinstance(doc.get("runs"), list):
            return None
        timed = []
        for run in doc["runs"]:
            value = run.get("collection_time") if isinstance(run, dict) else None
            # Lite's "o" text has 7 fraction digits and no offset: parse_read_time cuts the fraction, as 3.10's fromisoformat needs
            moment = (parse_read_time(value) or parse_read_time(value + "Z")) if isinstance(value, str) else None
            if moment is None:
                return None
            timed.append((moment, run))
        recorded_start = parse_read_time(doc.get("effective_start"))
        if recorded_start is None:
            return None
        runs = [r for t, r in sorted(timed, key=lambda t_r: t_r[0], reverse=True) if start <= t <= end]
        if not runs:
            return json.dumps({"status": "empty", "message": f"No collector runs recorded for {doc.get('server')} in the last {hours} "
                               "hour(s). This server HAS collected before, so this window is genuinely quiet rather than broken "
                               "\u2014 widen hours_back to find the most recent runs."})
        cut = doc.get("window_truncated") is True and recorded_start > start
        page = {**{k: v for k, v in doc.items() if k != "truncation_note"}, "runs": runs[:limit], "run_count": len(runs[:limit]),
                "truncated": len(runs) > limit, "window_truncated": cut,
                "effective_start": doc["effective_start"] if cut else start.strftime("%Y-%m-%dT%H:%M:%S.0000000Z"),
                "newest_returned_collection_time": runs[0]["collection_time"],
                "oldest_returned_collection_time": runs[:limit][-1]["collection_time"]}
        if cut and "truncation_note" in doc:
            page["truncation_note"] = doc["truncation_note"]
        return json.dumps(page)

    def investigate(self, name, arguments):
        """The tool result of one call to an investigation tool of an incident night. The state is read, changed and written
        under one lock, so two calls at once on one Replay cannot both win a claim (the lock is not shared with another Replay
        or process: see InvestigationState). A state file or a submit file that cannot be read or
        written gives an error result that names it, never a dropped connection."""
        handler = {LIST_TOOL: self.list_requests, CLAIM_TOOL: self.claim, SUBMIT_TOOL: self.submit}[name]
        try:
            with self._lock:
                text = handler(arguments, self.state.read())
            return {"content": [{"type": "text", "text": text}], "isError": False}
        except (OSError, ValueError) as e:
            text = f"{name} could not read or write the state of night {self.night}: {e}"
            return {"content": [{"type": "text", "text": text}], "isError": True}

    def overlay(self, row, state):
        """The row of the recorded list with what the state says since: claimed after a claim, reported after a report."""
        facts = self.investigation
        if guid_of(row.get("request_id")) != guid_of(facts["request_id"]):
            return row
        row = dict(row)
        if state["claim"] is not None:
            row.update(state="claimed", claimed_by=state["claim"]["agent_id"], lease_until=facts["claim"]["lease_until"],
                       claim_count=facts["claim"]["claim_count"])
        if state["report"] is not None:
            row.update(state="reported", reported_at=facts["reported_at"])
        return row

    def list_requests(self, arguments, state):
        """list_investigation_requests: the recorded requests with their state and the filters of Lite (state, family,
        server_name, limit), newest first as recorded. The state is what the claim and the submit made of it. It is not a
        function of the clock: a lease does not lapse and a request does not expire in the replay."""
        wanted, family, server = arguments.get("state"), arguments.get("family"), arguments.get("server_name")
        limit = arguments.get("limit", DEFAULT_LIMIT)
        if wanted is not None and wanted not in STATES:
            return refusal("state", f"Invalid state value '{str(wanted)[:80]}'. Must be one of: {', '.join(STATES)}.")
        if family is not None and family not in FAMILIES:
            return refusal("family", f"Invalid family value '{str(family)[:80]}'. Must be one of: {', '.join(FAMILIES)}.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
            return refusal("limit", f"Invalid limit value '{str(limit)[:80]}'. Must be an integer from 1 to {MAX_LIMIT}.")
        rows = [self.overlay(r, state) for r in self.investigation["list"]["requests"]]
        if isinstance(server, str) and not server.strip():
            server = None  # a blank name is no name, as in Lite
        if server is not None:
            if not isinstance(server, str):
                return refusal("server_name", "server_name must be text.")
            names = lambda r: {r.get("server_name"), r.get("instance_name"), r.get("display_name")}  # noqa: E731
            exact = [r for r in rows if server in names(r)]
            partial = [r for r in rows if any(isinstance(n, str) and server.lower() in n.lower() for n in names(r))]
            rows = exact or partial
            if not rows:
                return refusal("server_name", f"Could not resolve server. No monitored server matches '{str(server)[:80]}'.")
        rows = [r for r in rows if (wanted is None or r.get("state") == wanted) and (family is None or r.get("family") == family)]
        truncated = len(rows) > limit
        rows = rows[:limit]
        return json.dumps({"status": "ok" if rows else "empty",
                           "message": None if rows else "No investigation request matches these filters.",
                           "requests_returned": len(rows), "truncated": truncated, "requests": rows})

    def claim(self, arguments, state):
        """claim_investigation_request: the recorded `claimed` answer the first time, `already_claimed` after, and `not_open`
        once the request is reported. A renewal
        (a claim_id in the call) is not modeled: Lite has no tool that releases a claim and the flow never renews one."""
        facts = self.investigation
        request_id, agent_id, brief_format = arguments.get("request_id"), arguments.get("agent_id"), arguments.get("brief_format")
        if guid_of(request_id) is None:
            return status_text("not_found", f"request_id '{str(request_id)[:80]}' is not a request id.")
        if isinstance(agent_id, str) and any(same_ignoring_case(agent_id, word) for word in RESERVED_AGENT_IDS):
            # Lite's InvestigationToolCore.IsReservedAgentId (#8611), asked before the agent_id rule: the journal writes its own
            # refusals under these names, so a claim under one would read as a refusal's rows (#123).
            return status_text("agent_id_is_named_token", f"agent_id {agent_id} is a reserved name the journal uses when no agent "
                                                          "made a call. Use a different agent_id on this token.")
        if not isinstance(agent_id, str) or not AGENT_ID.fullmatch(agent_id):
            return refusal("agent_id", AGENT_ID_RULE)
        if brief_format is not None and (isinstance(brief_format, bool) or brief_format != BRIEF_FORMAT):
            return status_text("unsupported_format", f"brief_format {str(brief_format)[:20]} is not supported. Lite composes "
                                                     f"brief_format {BRIEF_FORMAT}.")
        if guid_of(request_id) != guid_of(facts["request_id"]):
            return status_text("not_found", "No investigation request has that id.")
        if state["report"] is not None:  # Lite's store answers a reported request with not_open, before already_claimed
            return status_text("not_open", "The request is not open to a claim: reported.")
        if state["claim"] is not None:
            return status_text("already_claimed", "Another claim holds a live lease on this request.")
        self.state.write({**state, "claim": {"agent_id": agent_id, "claim_id": facts["claim"]["claim_id"]}})
        return json.dumps(facts["claim"])

    def submit(self, arguments, state):
        """submit_investigation_report: the recorded `reported` answer the first time, and the arguments of that call written
        to the submit file. After it `already_reported`, and the file is not touched. A report over a size cap (cap_problems)
        is `refused`, one that does not pass the checks of report_problems is `invalid`, a claim_id that does not hold the
        request is `lease_lost`, and none of them changes the state. Lite's order: unsupported_format, refused, invalid, then
        the request (not_found, already_reported, lease_lost), so an existing report is answered before the claim."""
        facts = self.investigation
        problems = report_problems(arguments, self.clock())
        fmt = arguments.get("report_format")
        if isinstance(fmt, int) and not isinstance(fmt, bool) and fmt != REPORT_FORMAT:
            return status_text("unsupported_format", f"report_format {fmt} is not supported. Lite accepts report_format "
                                                     f"{REPORT_FORMAT}. The brief you claimed is brief_format {BRIEF_FORMAT}.")
        if oversize := cap_problems(arguments):  # after unsupported_format and before invalid, as in Lite's SubmitAsync
            return status_text("refused", "The report was not stored: it is over a size cap. "
                               + " ".join(sentence for _, _, sentence in oversize),
                               {"parameter": oversize[0][0], "cap": oversize[0][1]})
        family, _ = family_of_id(arguments.get("family_of"))
        known = {guid_of(r.get("request_id")) for r in self.investigation["list"]["requests"] if isinstance(r, dict)}
        if family is not None and family not in known | {guid_of(facts["request_id"])}:
            # Lite's RequestExistsAsync, asked after the caps and added to the problems last. The requests of the store are the
            # ones the night's list recorded, since the replay holds no other (#123).
            problems.append(("family_of", f"no investigation request has id {family}; give the request_id of an earlier request "
                                          "on this store."))
        if problems:
            return refusal(problems[0][0], "The report was not stored. Fix every field listed: "
                           + " ".join(f"{field}: {sentence}" for field, sentence in problems))
        request_id = guid_of(arguments["request_id"])
        if request_id != guid_of(facts["request_id"]):
            return status_text("not_found", f"No investigation request has id {request_id}.")
        if state["report"] is not None:
            return status_text("already_reported", "The request already holds a report.")
        claim = state["claim"]
        if claim is None or guid_of(arguments["claim_id"]) != guid_of(claim["claim_id"]):
            return status_text("lease_lost", "This claim_id no longer holds the request: a newer claim superseded it, or it "
                                             "never held one. The report was not stored.")
        if self.submit_file is not None:
            self.submit_file.write_text(json.dumps(arguments, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        self.state.write({**state, "report": {"claim_id": claim["claim_id"]}})
        note = arguments.get("proposed_note")
        answer = {**facts["reported"], "proposed_note": "pending" if isinstance(note, str) and note.strip() else None}
        if recorded := links_recorded(arguments.get("links")):  # Lite's ReportedAnswer adds the count only when a link was kept
            answer["links_recorded"] = recorded
        return json.dumps(answer)

    def with_read_time(self, name, text):
        """The answer of get_server_config with `captured_at` of night.json, the time the night's state was read. A live
        Lite gives `captured_at` as the time it last connected, not a time of the night (#603), and an answer with none is
        read at the clock of the morning check, so a replay run on a later day would read the state as read after the
        window (#471). An answer that holds its own `captured_at` is given as recorded: that is the
        time its state was read, and the morning check judges it, so a recorded read after the window reads as late, never as
        one inside it. Any other answer, and one that is not a JSON object or holds a `status` that is not null, is given as
        it is: the morning check reads a null `status` as data (controls.read_doc), so such an answer gets the read time."""
        if name != "get_server_config":
            return text
        try:
            doc = json.loads(text)
        except ValueError:
            return text
        if not isinstance(doc, dict) or doc.get("status") is not None or "captured_at" in doc:
            return text
        return json.dumps({**doc, "captured_at": self.window["captured_at_text"]})

    def handle(self, request):
        if isinstance(request, dict) and isinstance(request.get("id"), (list, dict)):
            # The answer echoes the id, and on Python 3.10 and 3.11 an id that nests just under the recursion limit parses and then
            # cannot be written back, which dropped the connection. Only a list or an object is refused: any other id, true, false
            # and the non-finite numbers the parser reads included, is echoed as it came, except an integer that the parser refuses
            # for its length (more than 4300 digits by default), which gets 400 and -32700 like any body that is not JSON.
            return rpc_error(None, -32600, "the id must not be a list or an object")
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str):
            return rpc_error(request.get("id") if isinstance(request, dict) else None, -32600, "not a JSON-RPC 2.0 request")
        method, request_id = request["method"], request.get("id")
        params = request.get("params")
        params = params if isinstance(params, dict) else {}
        if "id" not in request:
            return None  # a notification, such as notifications/initialized
        if method == "initialize":
            wanted = params.get("protocolVersion")
            return {"jsonrpc": "2.0", "id": request_id, "result": {
                "protocolVersion": wanted if isinstance(wanted, str) and wanted else PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "lite-replay", "version": "1"}}}
        if method == "ping":
            return {"jsonrpc": "2.0", "id": request_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": self.tools}}
        if method == "tools/call":
            return self.call(request_id, params)
        return rpc_error(request_id, -32601, f"method not found: {method[:80]}")


def has_bearer(header):
    """True for `Bearer <token>` with a token. Which token it is does not matter."""
    parts = (header or "").split(None, 1)
    return len(parts) == 2 and parts[0].lower() == "bearer" and bool(parts[1].strip())


class ReplayHandler(BaseHTTPRequestHandler):
    """One request. `replay` is set by make_server on a subclass."""

    replay = None

    def _send(self, status, body=None, headers=()):
        data = b"" if body is None else json.dumps(body).encode("utf-8")
        self.send_response(status)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _refuse_method(self):
        self._send(405, None, [("Allow", "POST")])

    do_GET = do_DELETE = do_PUT = _refuse_method

    def _read_body(self):
        """(size, body): size is -1 for a Content-Length that is missing, bad or over MAX_BODY, and the body is then empty."""
        try:
            size = int(self.headers.get("Content-Length") or "")
        except ValueError:
            size = -1
        return size, (self.rfile.read(size) if 0 <= size <= MAX_BODY else b"")

    def parse_request(self):
        """Every method goes through here, so a Host that is not 127.0.0.1 or localhost gets 400 whatever the method is
        (#227). Lite does the same, so an engine that reaches this server as another host name fails here as it would there."""
        if not super().parse_request():
            return False
        if host_ok(self.headers.get("Host")):
            return True
        self._read_body()  # read before the refusal, for the reason given in do_POST
        self._send(400, {"error": "the Host header must be 127.0.0.1 or localhost"})
        return False

    def do_POST(self):
        # The body is read before any refusal. A server that answers 401 and closes with the request body unread makes
        # the socket reset on Windows, and the client then sees a connection abort instead of the 401.
        size, body = self._read_body()
        if not has_bearer(self.headers.get("Authorization")):
            self._send(401, {"error": "a bearer token is required"}, [("WWW-Authenticate", "Bearer")])
            return
        if not 0 <= size <= MAX_BODY:
            self._send(400, rpc_error(None, -32600, "the request needs a Content-Length of at most 1000000"))
            return
        try:
            request = json.loads(body.decode("utf-8"))
        except (ValueError, RecursionError):  # a body nested past the recursion limit is refused like any other bad JSON
            self._send(400, rpc_error(None, -32700, "the request is not JSON"))
            return
        response = self.replay.handle(request)
        if response is None:
            self._send(202)
        else:
            self._send(200, response)

    def log_message(self, fmt, *args):
        pass  # the log would hold the paths of calls, and nothing reads it


def make_server(replay, port=0, handler=ReplayHandler):
    """A ThreadingHTTPServer on 127.0.0.1 that answers from `replay`. Port 0 picks a free one."""
    return ThreadingHTTPServer(("127.0.0.1", port), type("Handler", (handler,), {"replay": replay}))


def main(argv=None):
    parser = argparse.ArgumentParser(description="A recorded Lite for the morning check. Test data only.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--night", default=DEFAULT_NIGHT)
    parser.add_argument("--state-file", help="an incident night only: the JSON file that holds the claim and the report, "
                                             "so that two replays share them. Default: in memory, one state for each process")
    parser.add_argument("--submit-file", help="an incident night only: the file that gets the arguments of the first accepted "
                                              "submit_investigation_report. Default: none is written")
    args = parser.parse_args(argv)
    try:
        replay = Replay(args.night, state_file=args.state_file, submit_file=args.submit_file)
        server = make_server(replay, args.port)
    except (ValueError, OSError) as e:
        print(f"lite-replay: {e}", file=sys.stderr)
        return 2
    print(f"lite-replay: night {args.night}, {len(replay.tools)} tools, listening on http://127.0.0.1:{server.server_address[1]}/ "
          "(test data only)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
