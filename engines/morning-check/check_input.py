"""Builds the input of components/number-check for one finding, from the finding and its investigation.

    python engines/morning-check/check_input.py < input.json

Input (JSON object):
    finding        one entry of build_findings `findings`: {id, kind, server, investigate, data, ...}
    investigation  the output of the investigation step (the answer of the step runner, or its `output`)

The number check must look for the numbers of the write-up in what Lite returned, never in what the agent quoted, so
`data` holds the data slice of the finding and the results of the Lite tool calls of the agent run for the server of
the finding (the `server_name` of the call is the server name or the display name of the finding, #85). The inputs of those calls are left out: a `hours_back` of 24 that the agent
chose is not a measurement, and Lite repeats it at the top of its answer, so a top-level key of a result with the name and
the value of an input of the same call is left out too (#477). The text that the monitored server collected (query text,
application, host and login names, messages) is left out of the data as well, because a person who can run one query on the
server controls it and a number in it is not a measurement (#478). `report` is the summary, one line for each evidence item and the `why` of the proposed fix, which
restates the evidence. The `what` and `how_to_test` of the fix are left out, because their numbers (a fill factor, a
MAXDOP) are advice, not measurements. The `part` of each `could_not_check` entry is left out too: it names what the agent did not
read, and the report says its numbers were not checked (#494 item 7).

Output: status, continue, number_check_input, messages.
    ok            number_check_input is ready: {data, report, allow, numbers_required}, and `ignore` when a name was left
                  out of the data (the names that the number check blanks out of the write-up, never as support).
                  numbers_required is always true, so a write-up with no number in it stops at the number check.
                  messages has one line for each tool call that was left out of the data because it gave an error
                  result, its input has no server_name or names another server (not the server name or the display
                  name of the finding), or it read another window than the
                  night (as_of is not the end of the window, hours_back is not its hours, or either is missing, on a
                  tool that takes them), or the window of the finding does not read as two times with a zone.
    unavailable   the tool data of the run was cut (tool_data_truncated), so a check against it cannot be trusted.
                  continue is false, and the report must say the numbers were not verified.
    the word of the investigation (precondition, error, unavailable or not_collected)
                  the investigation gave no write-up, so there is nothing to check. continue is false.
    precondition  the input is not valid: a field is missing or has the wrong type, finding.server is not a non-blank
                  string (the calls are matched to the finding by its server name or its display name), or the field of an evidence item
                  is not a string.
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mc_common as mc  # noqa: E402
import controls  # noqa: E402


# A list position inside a field name, as in `buckets[8].wait_ms`. Only `[` digits `]` counts, so a field such as `top10`
# or `p95_ms` keeps its digits. Each position leaves `[]` in its place and not nothing, so the text on each side keeps the
# neighbour it had: `reports[1]1400` must not become `reports1400`, which hides the 1400, and `x 1[0]00` must not become
# the number 100 (#263). The digits are 0 to 9 only: `\d` also takes digits outside ASCII (U+0668, U+FF19), so `a[` U+0668 `]`
# would become `a[]` and its digit would never reach the number check, which is where such a digit is judged (#270, #271).
# A position is only where a list is indexed, so a name character is directly before the run of positions and `.`, `[` or the end of the
# field is directly after it. Without that, the field `[99999]`, `wait[1400]ms` and `a[[8]]` were taken out whole, and the
# number check, which reads this line, never saw their number (#291). The number is `0` or digits that do not start with 0, so `a[08]` is text
# and not a position. The end is `\Z` and not `$`, which would also match before a trailing newline.
# The name character is before the whole run of positions and not before each one. A `]` before a position also stood for a
# bracket that was kept as text, so `[2][99999]`, `x [2][99999]`, `a[02][99999]` and `[2][99999].wait_ms` lost their 99999 (#299).
LIST_POSITION_RUN = re.compile(r"(?<=[A-Za-z0-9_])(?:\[(?:0|[1-9][0-9]*)\])+(?=[.\[]|\Z)")


def evidence_line(item):
    """The report line of one evidence item: `<tool> <field>: <value>`.

    A list position in `field` becomes `[]`, because it says where in a list the value sat and is not a claim about the data
    (#249: a model wrote `buckets[8]`, and the number check read 8 as a number of the report, which the data does not hold).
    `[]` stays in its place so that the text on each side is not joined (#263).
    `tool` and `value` are not touched, so a number in them is still checked in full. `field` is a string: run refuses an
    item whose field is not one, because the text of a list such as `[99999]` was a list position before #291 and would hide its number (#271).
    """
    field = LIST_POSITION_RUN.sub(lambda run: "[]" * run.group(0).count("["), item["field"])
    return f"{item.get('tool')} {field}: {item.get('value')}"


# The key of a collected text: a name that holds what a person or a program on the monitored server wrote, as opposed to
# what Lite measured. That text is outside the lab's control, so a number in it must not support a number of the write-up
# (#478). Only the end of the key counts (`query_text`, `blocked_query_text`, `blocking_statement`), so that a key such as
# `query_text_truncated` or `plan_id` is not read as text, and a word needs `_` or the start of the key before it, so that
# `context` and `ghost` are not read as `text` and `host`. The match is in lower case and ignores spaces at the ends. Each
# word may take a plural `s` (`messages`, `errors`), except `hint`: the `hints` of an empty envelope is an object that
# holds a date Lite measured. `detail` is the key of a status envelope beside `error` and `message`. `transaction_name`
# and `input_buffer` are texts that one session controls. `name` takes every key that ends in `_name` (`object_name`,
# `database_name`, `server_name`): anyone who can create an object on a monitored server chooses its name, so digits in
# it must not support a number of the write-up. A write-up that quotes a name with digits then stops at the number
# check, which is the safe side. `database` (and `databases`) is a name too: Lite writes the name of a database in
# `findings[].remediation.targets[].database`, with no `_name` after it. `queries` and `batches` are not listed, because the `query_text`
# inside each of their rows is. A name that is not here is not read as text, and neither is a camelCase or a hyphen key,
# because Lite answers in snake_case. That is the limit that the number check README lists.
COLLECTED_TEXT_KEY = re.compile(
    r"(?:^|_)(?:(?:text|sql|statement|batch|command|query|xml|plan|message|note|error|detail|reason|description"
    r"|application|app|program|host|hostname|login|user|username|name|database|transaction_name|input_buffer"
    r"|path|mount_point|host_object|tag|tag_filter|slowest|databases_left_out|filter_applied|note_summary)s?|hint)(?:_name)?\Z"
)
# Round 1 of PR 375 and the sweep of every string key of the tools of `components/investigation-step/tools.json` and
# `engines/lite-replay/tools.json` (#name-keys). Each key below holds a name or a text that a person or a program of the monitored
# server, or the operator of Lite, chose, and no `name` ends it:
#   `slowest` (`get_collection_health`, `McpHealthTools.cs` line 552): the slowest item of a collector that fans out, a database or an item name.
#   `tag` (`get_top_queries_by_cpu` line 194, `get_top_procedures_by_cpu` line 409 of `McpQueryTools.cs`): the query tag the operator wrote.
#   `tag_filter` (`McpQueryTools.cs` line 491, `get_top_procedures_by_cpu`): the tag of the call, as the caller gave it.
#   `databases_left_out` (`get_top_queries_by_cpu`, `get_top_procedures_by_cpu`, `get_query_store_regressions`): a list of the names of databases.
#   `filter_applied` (`get_top_queries_by_cpu` line 248): a sentence that holds `query tag '<tag>'` beside Lite's own words.
#   `compiled_parameters` (`get_query_store_regressions` line 989) is left off on purpose: the write-up of a regression must be able to cite
#   the compiled value, the fix request takes its values from the data and never from the write-up, and the approver sees them (#2).
#   `note_summary` (`get_collection_health` line 539): the text of `last_note`, which is on this list, as one sentence.
# The table of every key checked is in the body of the pull request that added these.
# `host_object` is the name of the procedure or function that hosts a statement: `get_top_queries_by_cpu` writes it on each row
# (`Lite/Mcp/McpQueryTools.cs` line 224) and `get_query_trend` writes it beside `host_object_note` (same file, line 2744). The name
# is chosen by whoever creates the procedure, and no other key of the tools of Lite ends in `_object` (the `hand_object` of
# `McpQueryTagTools.cs` lines 748 and 1337 is a value, never a key). `host_object_note` was already text (`note`).
# `path` and `mount_point` are names Lite writes under keys that end in no `name` (round 2 of PR 363): `longest_pending_requests_file_path`
# is a path (McpHealthParserTools.cs) and `volume_mount_point` a mount point (McpServerInfoTools.cs). `host` and `app` were already
# collected text, and `blocked_client_app`, `blocking_client_app` (McpBlockingTools.cs) and `host` (McpServerRegistryTools.cs) are names too.
# `server` is a name as well (McpHealthTools.cs and about 70 other tools write the display name of a server under it) and is NOT
# listed: it is the key of the server of every finding, which each expectation of this folder and of the parity files reads as data.

# The resource of a lock that `sp_getapplock` takes, as `wait_resource` shows it: `APPLICATION: 5:0:[name]:(8e14701f)`.
# The name is what the caller of `sp_getapplock` chose, and any user of a database can call it, so the name is left out
# of every string that holds the resource. SQL Server makes the hash from the name, so a caller who tries names can make a
# hash of digits only (#557), and `wait_resource` is cut at 256 UTF-16 units, so a long name loses its closing bracket and
# the last `]` that is left may be one that the caller put in the name (#573). Nothing from the first `[` after
# `APPLICATION:` to the end of the string is kept, whatever the length of the text: the name and the hash are the caller's
# or carry no number that a report needs, and a real `wait_resource` has nothing after its hash. So no `]`, no cut length
# and no text before or after the lock can bring a number of the name back. The text before the `[` (`APPLICATION: 5:0:`)
# stays. It is made with `find` and not with one pattern: `[^\[]*` and then `.*` from every `APPLICATION:` of a long string
# cost the square of its length, and a string of 120 KB of `application:` held the step for seconds (field-2, Low 2 on PR 501).
# A KEY lock, `KEY: 5:72057594038779904 (8194443284a0)`, holds a hash of 12 hexadecimal digits that SQL Server makes from the
# key of the row, which a caller can choose, and a report never needs it. Every such hash is cut to `()`, whatever mix of
# digits and letters it holds, because its leading digits read as a number (`(47114711abcd)`) as 12 digits do (#573).
# The text before the hash is at most 40 characters other than parentheses, so the match costs 40 steps for each `KEY:`
# of a long string.
APPLICATION_LOCK = re.compile(r"APPLICATION:", re.IGNORECASE)
KEY_LOCK_HASH = re.compile(r"(KEY:[^()]{0,40})\([0-9a-f]{12}\)", re.IGNORECASE)


def is_collected_text_key(name):
    return isinstance(name, str) and COLLECTED_TEXT_KEY.search(name.strip().lower()) is not None


def _kept_string(text):
    return _without_key_lock_hash(_without_application_lock_name(text))


def _without_application_lock_name(text):
    lock = APPLICATION_LOCK.search(text)
    if lock is None:
        return text
    opened = text.find("[", lock.end())
    if opened < 0:
        return text
    return text[:opened] + "[]"


def _without_key_lock_hash(text):
    """`text` with `()` in place of every 12 hexadecimal digit hash of a KEY lock (#573)."""
    return KEY_LOCK_HASH.sub(lambda hit: hit.group(1) + "()", text)


# The key of a name, which is the end of a key that is a collected text (`database_name`, `object_names`, `login_name`,
# `database`, `databases`).
NAME_KEY = re.compile(
    r"(?:names?|databases?|(?:^|_)(?:hosts?|host_objects?|apps?|paths?|mount_points?|tags?|tag_filters?|slowest|databases_left_out))\Z"
)
# The longest dropped name that is handed to the number check. A name of SQL Server is at most 128 characters.
MAX_NAME_LENGTH = 256


def _is_name_key(name):
    return isinstance(name, str) and NAME_KEY.search(name.strip().lower()) is not None


def _without_text(value, in_text, names=None):
    """A copy of `value` that holds no collected text. A string under a collected text key goes, however deep: the value
    of such a key can be a string, a list or an object, and `in_text` says that the walk is inside one, where every
    string goes, and so does a name, which `names` (a list) takes when it is not None, so that the number check can leave the
    same text out of the write-up. A string of a list that goes leaves a null in its place, so that the count of the list
    stays (a list of five names is five databases, and a number that counts them is supported). A number or a flag stays.
    The name of an application lock is cut out of every string that is kept. The walk uses a stack of its own, so that a
    Python of any version gives the same answer at any depth (#121)."""
    if not isinstance(value, (dict, list)):
        return _kept_string(value) if isinstance(value, str) and not in_text else value
    root = {} if isinstance(value, dict) else []
    stack = [(value, root, in_text, False)]
    while stack:
        source, target, inside, named = stack.pop()
        pairs = source.items() if isinstance(source, dict) else ((None, v) for v in source)
        for key, item in pairs:
            deeper = inside or (isinstance(source, dict) and is_collected_text_key(key))
            under_name = named or (isinstance(source, dict) and _is_name_key(key))
            if isinstance(item, (dict, list)):
                child = {} if isinstance(item, dict) else []
                stack.append((item, child, deeper, under_name))
            elif isinstance(item, str):
                if deeper:
                    if names is not None and under_name and item.strip() and len(item) <= MAX_NAME_LENGTH:
                        names.append(item)
                    if isinstance(source, list):
                        target.append(None)
                    continue
                child = _kept_string(item)
            else:
                child = item
            if isinstance(source, dict):
                target[key] = child
            else:
                target.append(child)
    return root


def is_text_answer(result):
    """True when the answer of a call is not a JSON object: plain text, a JSON string, a list or a number. The step runner
    hands over a parsed answer, so `[37]` arrives as a list and `37` as a number, and neither backs a number (the
    investigation step calls any answer that is not an object one that could not be checked)."""
    return not isinstance(result, dict)


def without_strings(value):
    """The value with every string taken out, at any depth: the strings of a list, and the strings of an object at any
    level. A number or a flag stays. A string of a list leaves a null, so the list keeps its length. A bare string has no list
    or object to be taken out of, and comes back as it is."""
    return _without_text(value, True)


def without_collected_text(value, names=None):
    """The value with every string under a collected text key taken out, at any depth. The value of such a key can be a
    string, a list or an object (`{"query": {"body": "..."}}`), and each string in it goes, however deep. A number or a
    flag under such a name stays: it is not text, and text is a string. A string of a list leaves a null, so the list keeps
    its length. `names`, when it is a list, takes every string that goes from under a key that ends in `name` or `names`."""
    return _without_text(value, False, names)


def _whole_number(value):
    """The int that an integer or the text of one stands for, or None. A flag is not one."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


# A number and a unit of letters after it, with no space or one: `37h`, `37 h`, `1.5 hours`. A word after it, a letter
# before it or a second space is not a unit.
NUMBER_WITH_UNIT = re.compile(r"([+-]?[0-9]*\.?[0-9]+(?:[eE][+-]?[0-9]+)?|[+-]?[0-9]+\.)[ ]?[A-Za-z]+\Z")


def _plain_number(text):
    """The int or the float that the text stands for, or None. Integer text is read as an int, so it stays exact."""
    whole = _whole_number(text)
    if whole is not None:
        return whole
    try:
        return float(text.strip())
    except ValueError:
        return None


def _read_number(value):
    """The number that a value stands for, or None: an int or a float is itself, a flag is none, and a string is the number
    that it reads as, with or without a unit of letters after it (#557)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    if not isinstance(value, str):
        return None
    plain = _plain_number(value)
    if plain is not None:
        return plain
    unit = NUMBER_WITH_UNIT.match(value.strip())
    if unit is None:
        return None
    return _plain_number(unit.group(1))


def same_input_value(left, right):
    """True when two JSON values are the same value. A flag is not a number here, so `true` is not the 1 of an input.
    A number and a string that reads as that number are the same value too, in either order: a Lite that reads `"37"`
    for an integer input answers 37. Two integers, or integers and the text of integers, are compared as integers, so
    the comparison is exact above 2**53, where a float cannot tell 9007199254740993 from 9007199254740992 (field-1,
    fix first 2 of round 2 on PR 501). Any other pair reads text as a float, so `5` and `5.0` are one value.
    Two strings that both read as numbers are compared as numbers (`"37"` and `"37.0"`), and a number followed by a unit
    of letters (`37h`, `37 h`) is the same value as the bare number (#557). An echo backs no number, so a match that is
    too wide only leaves more numbers unsupported, which is the safe side."""
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    whole_left, whole_right = _whole_number(left), _whole_number(right)
    if whole_left is not None and whole_right is not None:
        return whole_left == whole_right
    if isinstance(left, str) or isinstance(right, str):
        read_left, read_right = _read_number(left), _read_number(right)
        if read_left is not None and read_right is not None:
            return read_left == read_right
    return left == right


def without_echoed_inputs(result, given):
    """The result of a call without the top-level keys that repeat an input of the call, by name and by value (#477).
    Lite answers a read with the window it was asked for, so a `hours_back` that the agent chose comes back as a number
    of the answer. Only the top level of the result is read, and only a key with the same name and the same value."""
    if not isinstance(result, dict) or not isinstance(given, dict):
        return result
    return {k: v for k, v in result.items() if not (k in given and same_input_value(given[k], v))}


# The tools of the investigation step that take neither `as_of` nor `hours_back` (engines/lite-replay/tools.json mirrors the
# input schemas of Lite). Every other tool of the step reads a window, so a call of it is kept as data only for the window of the
# night. A tool that is not named here and takes no window is left out of the data with a message, which fails closed: the
# message says which call, and adding the name here is the fix. get_object_locking reads the latest daily snapshot and Lite
# refuses a call that sends a window to it, so its call is data with no window (#323).
TOOLS_WITHOUT_WINDOW = frozenset({"list_servers", "get_collection_health", "get_object_locking"})
# A time of a call that has no seconds (`2026-01-15T06:00Z`) gets `:00`, so it is compared as the time it stands for.
MINUTE_TIME = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d)(?=Z|[+-]\d\d:\d\d|\Z)")


UNREADABLE_WINDOW = "unreadable"


def night_window(finding):
    """(window_end as an aware UTC time, hours of the window), from the finding that the investigation was given
    (`investigate.finding`). None when the finding has no window at all (neither window_start nor window_end), so there is
    none to compare a call with. UNREADABLE_WINDOW when either key is there and the two do not read as times with a zone: the
    investigation step reads some shapes that this check does not (`2026-01-15 00:00:00Z`, a lower-case t), so skipping the
    comparison would keep every call as data, and a call is left out instead (PR 59 review)."""
    investigate = finding.get("investigate")
    return window_of(investigate.get("finding") if isinstance(investigate, dict) else None)


def window_of(inner):
    """night_window for the finding that the investigation was given itself (the `investigate.finding` of night_window, which
    is also the `finding` input of the investigation step): the same answer, so the step runner and this check read one window."""
    if not isinstance(inner, dict) or not ("window_start" in inner or "window_end" in inner):
        return None
    try:
        start = mc.parse_time(inner.get("window_start"), require_offset=True)
        end = mc.parse_time(inner.get("window_end"), require_offset=True)
    except ValueError:
        return UNREADABLE_WINDOW
    seconds = (end - start).total_seconds()
    return end, (int(seconds // 3600) if seconds % 3600 == 0 else seconds / 3600)


def hours_of(value):
    """The whole number of hours that a hours_back stands for, or None: an int, an integral float (`6.0`), or a string of
    ASCII digits with spaces around it (`"6"`, `"06"`). A flag is not one, and neither is a form with a unit (`"6h"`),
    a sign, a fraction or an exponent (`"+6"`, `"6.0"`, `"6e0"`): Lite may read those as another window, and a match that is
    too wide keeps a call as data (PR 59 review)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
        try:
            return int(value.strip())
        except ValueError:
            # Python refuses to convert a string of more than 4300 digits (4300 by default). Such a string reads as unreadable
            # like the other forms above, even zeros and then the hours of the window, which is the safe side: the call is left
            # out instead of the whole step failing (PR 77 review).
            return None
    return None


def window_mismatch(given, window):
    """The reason that the call with this input did not read the window of the night, or None when it did. as_of is compared
    as the time it stands for (`Z` and `+00:00`, a fraction of a second and no seconds are the same time, and a time with no
    zone is another window), hours_back as a whole number of hours (`12` and `"12"`). A missing argument is another window:
    Lite reads a missing as_of as now, and a missing hours_back as its own default."""
    end, hours = window
    given = given if isinstance(given, dict) else {}
    reasons = []
    as_of = given.get("as_of")
    if "as_of" not in given:
        reasons.append("its input has no as_of, the end of the window")
    else:
        try:
            same = isinstance(as_of, str) and mc.parse_time(MINUTE_TIME.sub(r"\1:00", as_of.strip(), count=1),
                                                            require_offset=True) == end
        except ValueError:
            same = False
        if not same:
            reasons.append("its as_of is not the end of the window")
    if "hours_back" not in given:
        reasons.append("its input has no hours_back, the hours of the window")
    elif hours_of(given["hours_back"]) != hours:
        reasons.append("its hours_back is not the hours of the window")
    return "; ".join(reasons) or None


def call_window_problem(tool, given, window):
    """Why a call of this tool with this input is no read of the window of the night, or None when it is one (or when the
    tool takes no window, or there is no window to compare with). `window` is what night_window or window_of answered. This is
    the one rule of the number data of this check and of the step runner, which counts a call that fails it as a call that did
    not work, so a read of other hours never stands in for a read of the window of the finding."""
    if window is None or tool in TOOLS_WITHOUT_WINDOW:
        return None
    # A window of the finding that does not read leaves every call of a tool that takes one out.
    if window == UNREADABLE_WINDOW:
        return "the window of the finding does not read as two times with a zone"
    return window_mismatch(given, window)


def step_output(value):
    """The output of a step from what the step runner answered: its `output`, or the body of one of its refusals."""
    if isinstance(value, dict) and "exit_code" in value:
        out = value.get("output")
        if isinstance(out, dict):
            return out
        return {"status": "error", "continue": False,
                "messages": [str(value.get("error") or value.get("stderr_tail") or "the step gave no JSON")[:300]]}
    if isinstance(value, dict) and "messages" not in value and isinstance(value.get("error"), str):
        # A refusal of the runner (400, 403, 404, 413, 429) has `error` and no messages. Keep the text, so the report
        # says why the step did not run.
        return {**value, "messages": [value["error"][:300]]}
    return value if isinstance(value, dict) else None


def run(doc, config):
    finding, inv = doc.get("finding"), step_output(doc.get("investigation"))
    if not isinstance(finding, dict) or "data" not in finding or not isinstance(inv, dict):
        return {"status": "precondition", "continue": False,
                "messages": ["finding (with data) and investigation must be objects"]}
    if not isinstance(finding.get("server"), str) or not finding["server"].strip():
        # The calls of the run are matched to the finding by server_name. With no name on the finding, a call with no
        # server_name would read as the same "" and be kept as data, so its numbers would count as supported.
        return {"status": "precondition", "continue": False,
                "messages": ["finding.server must be a non-blank string, because the tool calls are matched to the finding by server_name"]}
    result = inv.get("result")
    if inv.get("continue") is not True or not isinstance(result, dict):
        # The investigation's own word says what happened to it. precondition here is for an input of this step that
        # is missing or mistyped, so a failed investigation must not send the workflow down that path.
        word = inv.get("status") if inv.get("status") in mc.WORST_FIRST else "precondition"
        return {"status": word, "continue": False,
                "messages": ["the investigation gave no write-up, so there is nothing to check: "
                             f"status {inv.get('status')}"]}
    if inv.get("tool_data_truncated") is not False or not isinstance(inv.get("tool_data"), list):
        # True means cut. Anything else means the runner did not say, which is no proof that the data is whole.
        return {"status": "unavailable", "continue": False,
                "messages": ["the tool data of the investigation was cut or its size is unknown, "
                             "so the number check cannot be trusted for this finding"]}
    # The report holds the summary, one line for each evidence item and the `why` of the proposed fix, as the number
    # check expects. `why` restates the evidence ("the blocking lasted 9,999 seconds"), so its numbers must be found in
    # Lite's data. `what` and `how_to_test` stay out: their numbers (a fill factor, a MAXDOP) are advice, not measurements,
    # and would stop a correct write-up.
    fix = result.get("proposed_fix")
    lines = [result.get("summary")]
    for n, item in enumerate(result.get("evidence") if isinstance(result.get("evidence"), list) else [], 1):
        if isinstance(item, dict):
            if not isinstance(item.get("field"), str):
                # The schema of the investigation step refuses this first. A list, a number, null or an object is not
                # made into text here: `[99999]` as text was a list position before #291, and its number would never be checked.
                return {"status": "precondition", "continue": False,
                        "messages": [f"evidence item {n} of the write-up has a field that is not a string"]}
            lines.append(evidence_line(item))
    lines.append(fix.get("why") if isinstance(fix, dict) else None)
    report = "\n\n".join(p for p in lines if isinstance(p, str) and p.strip())
    if not report:
        return {"status": "precondition", "continue": False, "messages": ["the write-up has no text"]}
    # Only the calls for this finding's server are data. A deadlock count that the agent read for another server
    # must not support a number in this write-up. A call with no server_name is left out, which fails closed, and each
    # call that is left out for its server gets a message, so that a stop of the number check is explained.
    # Names are compared by controls.name_key, as same_server compares them (field-1, finding 4 on #92).
    # A call is for this server when its server_name is the server name or the display name of the finding: Lite takes either
    # in server_name, and list_servers answers with both, so the agent can call a tool for `lab-a` as `Lab A` (#85). The step
    # runner counts such a call for the server too (_server_keys in agents/claude_cli.py). build_findings refuses a display name
    # that is the name of another entry (display_name_clash), so the second key is never another server's. A display name that
    # is not text or is blank gives no key (controls.name_key), so a finding without one is matched by its server name alone.
    # build_findings puts the display name in `investigate.finding`, with the id and the window, and not on the entry itself.
    inner = finding.get("investigate", {}).get("finding", {}) if isinstance(finding.get("investigate"), dict) else {}
    shown = inner.get("display_name") if isinstance(inner, dict) else None
    servers = {controls.name_key(finding["server"]), controls.name_key(shown)} - {None}
    window = night_window(finding)
    results, messages, names = [], [], []
    for t in inv["tool_data"]:
        if not isinstance(t, dict):
            continue
        tool = str(t.get("tool"))[:80]
        if t.get("is_error"):
            # An error result is no data. It gets a message too, so the report shows the failed call and not a clean list.
            messages.append(f"the call to {tool} was left out of the data: it gave an error result")
            continue
        given = t.get("input")
        named = controls.name_key(given.get("server_name")) if isinstance(given, dict) else None
        mine = named is not None and named in servers
        if mine and is_text_answer(t.get("result")):
            # Text, a list or a number: the investigation step calls an answer that is not an object one that could not
            # be checked, so the write-up has no claim to support from it.
            messages.append(f"the call to {tool} was left out of the data: its answer is not a JSON object")
            continue
        # A call for another window (or with no window given) says nothing of this night: a peak of days earlier could
        # back a number about last night. The investigation step's prompt tells the agent to pass the window of the input.
        wrong = call_window_problem(tool, given, window) if mine else None
        if wrong:
            messages.append(f"the call to {tool} was left out of the data: {wrong}")
            continue
        if mine:
            results.append(without_collected_text(without_echoed_inputs(t.get("result"), given), names))
            continue
        reason = "its input has no server_name" if named is None else "its input names a different server_name"
        messages.append(f"the call to {tool} was left out of the data: {reason}")
    allow = [str(inner[k]) for k in ("window_start", "window_end") if inner.get(k)]
    finding_data = without_collected_text(finding["data"], names)
    # The names that were left out of the data. The number check blanks them out of the write-up when it reads numbers, so
    # a write-up that quotes a database with digits in its name is not stopped on them, and a name is never support.
    ignore = list(dict.fromkeys(names))
    return {"status": "ok", "continue": True, "messages": messages,
            "number_check_input": {"data": {"finding_data": finding_data, "tool_results": results},
                                   "report": report, "allow": allow, **({"ignore": ignore} if ignore else {}),
                                   # Every finding has counts, so a write-up that cites no number did not say what it
                                   # saw. Without this the number check answers empty with continue true.
                                   "numbers_required": True}}


if __name__ == "__main__":
    sys.exit(mc.main(run))
