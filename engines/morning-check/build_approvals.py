"""Turns a proposed CPU fix into approval requests, in two steps around the `query-variants` agent step.

    python engines/morning-check/build_approvals.py prepare < input.json
    python engines/morning-check/build_approvals.py build < input.json

`prepare` (runner name morning-check-variants-input) decides which findings get a request at all and builds the
input of `query-variants` for each one. `build` (morning-check-build-approvals) takes the same input as `prepare` plus
the checked variants, runs `prepare` itself in the same process, and builds one approval request for each finding from
its own result with `approval_gate.py request`. It writes the approval file that `sign_approval.py` reads. It takes no
output of `prepare`: the source and the original text come only from the findings, never from anything that an agent or
a step in between could have changed.

prepare input:   build            the output of build_findings
                 investigations   [{finding_id, investigation, check_input, number_check}], as write_report takes them
                 run_key          the window key of the run, as 2026-12-05T06Z (never the ledger key)
                 (no report_dir: the report folder is the report_dir of config.json, and an input that holds the key is refused)
prepare output:  status           the worst word of the checks that could not run (an investigation or number check with no known
                                  status word counts as error), else ok with inputs or reused requests, empty with none, error
                                  when a finding has no text id or an investigation names no finding of the night, precondition
                                  when the settings file is a relative path or cannot be read or the record of the
                                  night is there and cannot be read as {"requests": [...]}
                 continue         true when there is at least one input for the query-variants agent. A night with only reused requests is `ok`
                                  with `continue` false, and `build` still reuses them
                 reused           [{finding_id, request_id}]: a finding whose request an earlier run of this night already
                                  made and kept in the record (see below), with the same source, copy and original text, and
                                  a stored request that passes the checks of `stored_problem`. It gets no input, so the agent
                                  writes nothing new for it, and `build` makes the request for the stored action again, with
                                  the new resume_url and now, so the request ID stays the same
                 variants_inputs  one input of query-variants for each finding that may get a request. A parameterized query holds
                                  its body as original_sql and the text of its parameter list as `parameters` (#347)
                 sources          {finding_id: {server, database, query_id, parameters?}}: what `build` needs of the
                                  finding that is not in the input of the agent
                 no_request       {finding_id, reason}: a finding that gets no request, with one reason. A stored request that is
                                  refused ends its reason with how to get a fresh one (move both files out)
                 messages

build input:     build, investigations, run_key   as in prepare
                 variants_checks  {finding_id: the output of the query-variants check}
                 resume_url       the link of the wait that the approver's answer comes back to
                 (no report_dir: the report folder is the report_dir of config.json, as write_report reads it.
                                  A relative folder is under the engine folder, engines/morning-check. An input that holds the
                                  key is a precondition, so the approval file is always where the report looks)
                 now              optional, a time with an offset: the one clock of every request (default: now)
build output:    status           ok with requests, empty with none, precondition for a bad input or a record of the night
                                  that cannot be read as {"requests": [...]} (the record is left as it is)
                 continue         true when there is a request
                 requests         [{finding_id, request, shows, reused}]: the request of approval_gate and the text it shows
                 approval_file    the path of <run_key>.approval.json, when requests were built. Every request of the night is also
                                  kept in <run_key>.approval-requests.json, which a run only adds to: `prepare` and `build` reuse a
                                  request from it, so its ID stays the same after a run in which the finding got no request. A run that builds none
                                  moves an earlier file of the same run key to <run_key>.approval.replaced.json and says
                                  so in `messages`, so the signer cannot sign a request that this run did not make
                 wait_until       with approval_file only: the end of the engine's wait, 60 seconds after the latest expires_at of the
                                  requests, UTC with Z. It is after every request's limit, so a wait that ran out reaches the decide step
                                  with every request expired
                 no_request       the entries of prepare, then {finding_id, reason, status, reasons} of build
                 messages

The copy (server, database, copy_of) and the owner of the approver's key come from the local settings file of the fix
test, never from config.json.

Python 3.10 or later, standard library only.
"""
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mc_common as mc  # noqa: E402
from check_input import step_output  # noqa: E402
import step_records  # noqa: E402

import write_report as wr  # noqa: E402

sys.path.insert(0, str(mc.HERE.parents[1] / "components" / "approval-gate"))
import approval_gate  # noqa: E402
import sign_approval  # noqa: E402
from approval_decide import LONE_SURROGATE, SETTINGS_FILE_HAS_NUL, SETTINGS_FILE_HAS_SURROGATE, request_id_is_derived  # noqa: E402

sys.path.insert(0, str(mc.HERE.parents[1] / "components" / "query-variants"))
import check_variants  # noqa: E402

ACTION_KIND = "compare_query_variants"
WINDOW_KEY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}Z")
SETTINGS_KEYS = ("server", "database", "copy_of", "approver_key_owner")
FIX_WORDS = ("what", "why", "how_to_test")
PARAMETER = re.compile(r"\s*(@[A-Za-z_#@$][\w#@$]*)(?:\s|$)")
# What `unlisted_variables` reads: a variable (or an `@@` name, which it skips), the end of a `--` comment, the edge of a `/* */` comment.
VARIABLE = re.compile(r"@[\w#@$]*")
LINE_END = re.compile(r"[\r\n]")
COMMENT_EDGE = re.compile(r"/\*|\*/")


SETTINGS_RELATIVE = "config.json fix_test.settings_file must be an absolute path, or start with ~"
NO_SETTINGS_FILE = "config.json has no fix_test.settings_file"  # the words of approval_decide.config_problems (#132 item 9)


def settings_path_text(config):
    # Stripped, as approval_decide.settings_path reads it: the wiring hands the same config text to both steps, so a path with a
    # space at an end must be the same file for both (issue 127). None when the config holds no text there (a missing key, null, a
    # number or a list), which `.strip()` would raise on.
    fix_test = config.get("fix_test")
    named = fix_test.get("settings_file") if isinstance(fix_test, dict) else None
    return named.strip() if isinstance(named, str) else None


def expand(text):
    if text == "~":
        return Path.home()
    if text.startswith(("~/", "~\\")):
        return Path.home() / text[2:]
    return Path(text)


def read_settings(config):
    """(settings, None) or (None, reason). The reason names the settings file as the config writes it."""
    text = settings_path_text(config)
    if text is None:
        return None, NO_SETTINGS_FILE
    if "\x00" in text:
        # Before the open, as approval_decide does: the open's ValueError would read as "missing or cannot be read" and the message would carry the NUL (#164, field-2 finding 4).
        return None, SETTINGS_FILE_HAS_NUL
    if LONE_SURROGATE.search(text):
        # Before the open, as approval_decide does: the open's ValueError would read as "cannot be read" and the message would
        # carry the character (#159 item 2). Also before the relative check, so a relative path that holds one gets this reason in both commands (#158).
        return None, SETTINGS_FILE_HAS_SURROGATE
    if not expand(text).is_absolute():
        # approval_decide refuses it with these words: a relative path is read against the working folder of whoever started the
        # runner, so `build` would make requests that `approval_decide` judges against another file or none (issue 60, item 5).
        return None, SETTINGS_RELATIVE
    try:
        doc = json.loads(expand(text).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None, f"the fix test settings file {text} is missing or cannot be read"
    if not isinstance(doc, dict):
        return None, f"the fix test settings file {text} is missing or cannot be read"
    # A value with spaces at the ends, or a `/` in the server or the database, makes the target `server/database` read two ways.
    bad = [k for k in SETTINGS_KEYS if not isinstance(doc.get(k), str) or not doc[k].strip() or doc[k] != doc[k].strip()
           or (k in ("server", "database") and "/" in doc[k])]
    if bad:
        return None, f"the fix test settings file {text} has no usable " + ", ".join(bad)
    if doc["database"].casefold() == doc["copy_of"].casefold():
        # The copy would be the source, and the fix test would run the variants on it.
        return None, f"the fix test settings file {text} names the source database as the copy"
    return {k: doc[k] for k in SETTINGS_KEYS}, None


def split_parameters(sql):
    """None for a query with no parameter list. Else (the parameter names in order, the text of the list, the body, the list as written). Query Store
    keeps the list in front of the text, as `(@p1 int,@p2 decimal(10,2))SELECT ...`: the list text is what stands between the
    brackets (`@p1 int,@p2 decimal(10,2)`) and the body is everything after the closing bracket. Raises ValueError when the
    list cannot be split exactly (#347). The text of the list has its ends trimmed, and the list as written does not: a backslash
    at the end of the list with a line break after it is still a pair that the build reads (#470)."""
    text = sql.lstrip()
    if not re.match(r"\(\s*@", text):
        return None
    depth, end = 0, None
    for i, ch in enumerate(text):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                end = i
                break
    if end is None:
        raise ValueError("the parameter list is not closed")
    inner = text[1:end]
    if "'" in inner:
        # The scan above does not read quoted text, so a bracket inside a quote (a default value) would end the list in the wrong place.
        raise ValueError("the parameter list holds a quote")
    if "--" in inner or "/*" in inner:
        # Nor does it read a comment, so a bracket in one would end the list in the wrong place: `(@p int /* ) */, @q int)` splits
        # as the list `@p int /*` (#347, field-1).
        raise ValueError("the parameter list holds a comment")
    body = text[end + 1:]
    if not body.strip():
        raise ValueError("the query has a parameter list and no body")
    names = []
    for part in list_parts(inner):
        m = PARAMETER.match(part)
        if not m:
            raise ValueError("a parameter has no name")
        names.append(m.group(1))
    return names, inner.strip(), body, inner


def list_parts(inner):
    """The text of each parameter of a list, split at the commas that are not inside brackets (`decimal(10,2)`)."""
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(inner):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(inner[start:i])
            start = i + 1
    parts.append(inner[start:])
    return parts


# The types of SQL Server that a parameter list may name, in lower case. A parameter whose type is any other name (an alias type such
# as `dbo.dt_alias`, a table type) is refused: the plan cache keeps the alias name in the statement text, and the value of an alias
# of datetime keeps its space, so under another language it reads as another day (#347, field-1).
SYSTEM_TYPES = frozenset((
    "bigint", "binary", "bit", "char", "date", "datetime", "datetime2", "datetimeoffset", "decimal", "float", "geography", "geometry",
    "hierarchyid", "image", "int", "money", "nchar", "ntext", "numeric", "nvarchar", "real", "rowversion", "smalldatetime", "smallint",
    "smallmoney", "sql_variant", "sysname", "text", "time", "timestamp", "tinyint", "uniqueidentifier", "varbinary", "varchar", "xml",
    "json", "vector"))
# The types whose value the wrapper writes in the T form: `datetime` and `smalldatetime`. `datetime2` is not one of them.
DATE_TYPES = frozenset(("datetime", "smalldatetime"))
# The first token after a parameter's name: a name with or without brackets and with an optional `sys.` in front. A name that has a
# dot after it (`int.x`, `[dbo].[int]`) is not read, and a name that goes on (`datetime2`) is read whole (#347).
TYPE_NAME = re.compile(r"(?:(?:\[sys\]|sys)\s*\.\s*)?(?:\[([^\]]*)\]|([A-Za-z_][\w#@$]*))(?![\w#@$]|\s*\.)", re.IGNORECASE)


def declared_types(inner):
    """[(the name of each parameter of a list in lower case, its declared type in lower case or None)], in the order of the list. The
    type is None when the text after the name does not start with a name of SQL Server's types (`SYSTEM_TYPES`), with or without
    brackets or a `sys.` in front: an alias, a table type, a name with another schema, a quoted name or no type at all."""
    types = []
    for part in list_parts(inner):
        m = PARAMETER.match(part)
        if not m:
            continue
        t = TYPE_NAME.match(part[m.end(1):].lstrip())
        name = None if t is None else (t.group(1) if t.group(1) is not None else t.group(2)).lower()
        types.append((m.group(1).casefold(), name if name in SYSTEM_TYPES else None))
    return types


def datetime_names(inner):
    """The names (in lower case) of the parameters of a list that are declared datetime or smalldatetime."""
    return {name for name, kind in declared_types(inner) if kind in DATE_TYPES}


def unlisted_variables(body, names):
    """The `@name` variables that the body names and the list `names` does not, each once, in the order that they stand (a name
    is compared without regard to letter case). Quoted text (`'...'`, `N'...'`, `[...]` and `"..."`, each with its closing
    character doubled), a `--` comment to the line end, a `/* */` comment (T-SQL nests them) and `@@` names are not read. Raises
    ValueError when the body ends inside a quote, a bracket or a comment (#347)."""
    listed, found, seen, i = {n.casefold() for n in names}, [], set(), 0
    while i < len(body):
        ch = body[i]
        if ch in "'\"[":
            close = "]" if ch == "[" else ch
            i += 1
            while True:
                j = body.find(close, i)
                if j < 0:
                    raise ValueError("a quote or a bracket is not closed")
                if body[j + 1:j + 2] == close:
                    i = j + 2
                else:
                    i = j + 1
                    break
        elif body.startswith("--", i):
            m = LINE_END.search(body, i)
            i = m.start() if m else len(body)
        elif body.startswith("/*", i):
            depth, i = 1, i + 2
            while depth:
                m = COMMENT_EDGE.search(body, i)
                if not m:
                    raise ValueError("a comment is not closed")
                depth += 1 if m.group() == "/*" else -1
                i = m.end()
        elif ch == "@":
            token = VARIABLE.match(body, i).group()
            i += len(token)
            if len(token) > 1 and not token.startswith("@@") and token.casefold() not in listed and token.casefold() not in seen:
                found.append(token)
                seen.add(token.casefold())
        else:
            i += 1
    return found


def quoted(text):
    """The text of an N'...' literal of T-SQL: each quote doubled."""
    return text.replace("'", "''")


# A compiled value is the text of the plan's `ParameterCompiledValue`, a T-SQL literal as SQL Server writes it. The wrapper writes it into
# the text that the fix test runs, so a value is one of these forms, matched whole, and anything else is refused (#347). `[0-9]` and
# not `\d`, which reads digits of other scripts. A number and money stand in one pair of brackets, which the wrapper takes off.
NUMBER_VALUE = re.compile(r"\((-?[0-9]+(?:\.[0-9]+)?(?:e[+-][0-9]+)?)\)")
MONEY_VALUE = re.compile(r"\((\$-?[0-9]+(?:\.[0-9]+)?)\)")
STRING_VALUE = re.compile(r"N?'(?:[^']|'')*'")
GUID_VALUE = re.compile(r"\{guid'[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}'\}")
BINARY_VALUE = re.compile(r"0x[0-9A-Fa-f]*")
NULL_VALUE = "NULL"
# The form that a datetime or smalldatetime value has in the plan (a string, no N, a space between the date and the time). The wrapper
# writes it with a `T` in place of the space, which reads the same under every language and date format (#347, field-1).
DATETIME_VALUE = re.compile(r"'[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,3})?'")
# The plan keeps the first 256 UTF-16 units of a string and the first 127 bytes (254 hex digits) of a binary value in `ParameterCompiledValue`,
# and then closes the quote: a longer value reads as a whole literal of another value (#347, field-2).
STRING_KEPT = 256
BINARY_DIGITS_KEPT = 254
LOCAL_VARIABLE = " (a local variable of a procedure has no compiled value)"
# The wrapper writes the body, the parameter list and each compiled value inside an N'...' or '...' constant of the batch that the fix
# test runs, and SQL Server joins a backslash directly before a line break with the next line there: both go, or the backslash alone
# for a lone CR. The fix test would then run a text that is not the query that regressed, and no rule of the variants check reads the
# original, the list or a value for the pair (#470, field-2 review of PR 510). A finding that holds the pair in one of the three gets no
# request, with a reason that names which.
BACKSLASH_IN_WRAPPED = ("the {what} holds a backslash directly before a line break, which SQL Server joins with the next line inside "
                        "the constant that wraps it in the batch of the fix test, so the batch would run another text")


def sql_value(value, datetime=False):
    """The text that the wrapper writes for one compiled value, or None when the value is not text in one of the forms above. The
    text is the value as it is, except that the one pair of brackets round a number or money is taken off: `@p = (42)` is a syntax
    error of SQL Server, and `@p = 42` runs. A number with no brackets is a sql_variant, which has no base type, so it is refused.
    The value of a parameter declared datetime or smalldatetime (`datetime` true) is `NULL` or DATETIME_VALUE only, written with a
    `T` for the space. Every other type's value, a string included, is written as it is."""
    if not isinstance(value, str):
        return None
    if datetime:
        if DATETIME_VALUE.fullmatch(value):
            return value.replace(" ", "T", 1)
        return value if value == NULL_VALUE else None
    for form in (NUMBER_VALUE, MONEY_VALUE):
        m = form.fullmatch(value)
        if m:
            return m.group(1)
    if STRING_VALUE.fullmatch(value) or GUID_VALUE.fullmatch(value) or BINARY_VALUE.fullmatch(value) or value == NULL_VALUE:
        return value
    return None


def may_be_cut(value):
    """True when a string or binary value is as long as the plan keeps or longer, so the plan may have cut it. `value` is a text
    that `sql_value` accepted. The length of a string is counted in UTF-16 units, as SQL Server keeps it (a character past U+FFFF is
    two), after each doubled quote is one quote. `surrogatepass` is for a lone surrogate that JSON can hold (#347)."""
    if STRING_VALUE.fullmatch(value):
        return len(value[value.index("'") + 1:-1].replace("''", "'").encode("utf-16-le", "surrogatepass")) // 2 >= STRING_KEPT
    return bool(BINARY_VALUE.fullmatch(value)) and len(value) - 2 >= BINARY_DIGITS_KEPT


def value_text(value, datetime=False):
    text = sql_value(value, datetime)
    if text is None:
        raise AssertionError("a compiled value that rule 8 refuses reached the wrapper")
    return text


def wrapper_ends(item, source):
    """(the text before the body, the text after it) of the one batch that runs a parameterized query in the fix test:
    `EXECUTE sys.sp_executesql N'<body>', N'<parameter list>', @p1 = <value 1>, @p2 = <value 2>;`. A call of sp_executesql keeps
    the plan behaviour of a parameterized call, which a `DECLARE` of local variables would not (the optimizer does not sniff a
    local variable). The parameters stand in the order of the query's list, as `source` holds them. The value of a datetime or
    smalldatetime parameter, as the list declares it, is written in the T form (#347). The batch has no `SET DATEFORMAT`: it would
    also change the date literals in the body, so the variants would run with other constants than the query that regressed."""
    dates = datetime_names(item["parameters"])
    values = ", ".join(f"{p['name']} = {value_text(p['value'], p['name'].casefold() in dates)}" for p in source["parameters"])
    return "EXECUTE sys.sp_executesql N'", f"', N'{quoted(item['parameters'])}', {values};"


def variant_text(item, source, text):
    """The text of one variant (the original included) in the action: the text itself for a query with no parameter list, else
    the text as the body of the batch of `wrapper_ends`."""
    if "parameters" not in item:
        return text
    head, tail = wrapper_ends(item, source)
    return head + quoted(text) + tail


def body_of(text, item, source):
    """The body that `variant_text` wrapped, or None when `text` is not exactly such a batch for this night's list and values."""
    head, tail = wrapper_ends(item, source)
    if len(text) < len(head) + len(tail) or not text.startswith(head) or not text.endswith(tail):
        return None
    middle = text[len(head):len(text) - len(tail)]
    if "'" in middle.replace("''", ""):
        return None
    return middle.replace("''", "'")


def word_of(out):
    """The status word that says a check could not run, from a step output, else None. A word the contract does not have, or no
    word, is `error`, as write_report.history_of reads it: a step that gave no status must not read as a quiet night (issue 101)."""
    if not isinstance(out, dict):
        return None
    status = out.get("status")
    if isinstance(status, str) and status in mc.WORST_FIRST:
        return status
    return None if isinstance(status, str) and status in ("ok", "empty") else "error"


def no_request_for(finding, investigations, settings, words):
    """(None, input, source) when the finding gets an input, else (reason, None, None). One reason, the first rule broken.
    `words` collects the status of a number check that could not run, for the status of the step."""
    fid = finding.get("id")
    # Both words are counted before the kind and server rules, for every finding: one investigation and two give the same word
    # for the same night, whatever the finding is (#86).
    entry = investigations.get(fid)
    inv = step_output(entry.get("investigation")) if isinstance(entry, dict) else None
    if word_of(inv):
        # As for the number check: an investigation that could not run is not a quiet night (#57).
        words.append(word_of(inv))
    check = step_output(entry.get("number_check")) if isinstance(entry, dict) else None
    if word_of(check):
        # Counted whatever the write-up is, as investigation_words does for two investigations (#67).
        words.append(word_of(check))
    if finding.get("kind") != "cpu_regression":
        return "the finding is not a CPU regression, so its fix stays as words", None, None
    server = finding.get("server")
    if not isinstance(server, str) or not server.strip():
        return "the finding names no server", None, None
    result = inv.get("result") if isinstance(inv, dict) and inv.get("continue") is True else None
    if not isinstance(result, dict):
        return "the investigation gave no write-up", None, None
    if inv.get("status") != "ok":
        # unavailable with continue true is a write-up that is partly checked. A person must not approve a fix on it unseen.
        return f"the investigation was only partly checked: status {inv.get('status')}", None, None
    fix = result.get("proposed_fix")
    if not isinstance(fix, dict) or not all(isinstance(fix.get(w), str) and fix[w].strip() for w in FIX_WORDS):
        return "the investigation proposed no fix with what, why and how_to_test", None, None
    if inv.get("tool_data_truncated") is not False:
        return "the data of the investigation was cut, so its numbers are not verified", None, None
    if not isinstance(check, dict) or check.get("status") != "ok" or check.get("continue") is not True:
        word = check.get("status") if isinstance(check, dict) else None
        return ("the number check did not run" if check is None else
                f"the number check did not pass: status {word}, continue {json.dumps((check or {}).get('continue'))}"), None, None
    if check.get("unsupported") not in (None, []):
        # As write_report.verdict reads it: a pass needs an empty unsupported list, whatever else the check says. A value
        # that is no list ("yes", true, a number, an object) is not an empty list, so it does not pass either.
        return "the number check found numbers that are not in the data", None, None
    data = finding.get("data")
    rows = data.get("regressions") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        return "the finding's data holds no regression row", None, None
    # Only a row whose `regression_reason` names `cost` is a candidate: the fix test compares the CPU and time of query variants,
    # and a row with no cost comparison (errors or timeouts only) has nothing to test a CPU fix against. Lite joins the reasons with
    # commas, so a row can be `cost,errors`. The investigation does not name the query that its fix is for, so only a page with
    # one cost row says which it is (#340).
    candidates = [r for r in rows if isinstance(r, dict) and isinstance(r.get("regression_reason"), str)
                  and "cost" in [part.strip() for part in r["regression_reason"].split(",")]]
    if len(candidates) > 1:
        # Two cost rows are known whether the page was cut or not: a cut cannot take a row away.
        return f"the page holds {len(candidates)} cost regressions and the fix does not name one, so the query to test is not known", None, None
    if finding.get("slice_truncated") is not False:
        # Only `false` says the page is whole: a missing or odd flag is not known to be whole, as with the other cut flags. A cost
        # row could be in the part that was cut, so no cost row here is not known to be none either.
        return "the page was cut or not known to be whole, so the query to test is not known", None, None
    if not candidates:
        if not any(isinstance(r, dict) and "regression_reason" in r for r in rows):
            # A Lite that writes no regression_reason lists only CPU regressions, so "no cost regression" would not be
            # true of its page: the rows do not say why they are listed (#340).
            return "the regression rows do not say why they are listed (no regression_reason), so no fix can be tested", None, None
        return "the page holds no cost regression, so no fix can be tested", None, None
    row = candidates[0]
    sql = row.get("query_text")
    if not isinstance(sql, str) or not sql.strip():
        return "the data holds no query text", None, None
    query_id = row.get("query_id")
    if isinstance(query_id, bool) or not isinstance(query_id, int):
        return "the data holds no query_id", None, None
    if row.get("query_text_truncated") is not False:
        return "the query text in the data is a preview, not the whole text", None, None
    if row.get("database_name") != settings["copy_of"]:
        return "the query is not in the database that the copy was made from", None, None
    source = {"server": server, "database": row["database_name"], "query_id": query_id}
    try:
        split = split_parameters(sql)
    except ValueError:
        return "the parameter list of the query cannot be read", None, None
    names = split[0] if split else None
    if names is not None:
        for what, part in (("original text", split[2]), ("parameter list", split[3])):
            if check_variants.BACKSLASH_BREAK.search(part):
                return BACKSLASH_IN_WRAPPED.format(what=what), None, None
        if len({n.casefold() for n in names}) != len(names):
            # On a case-sensitive collation a list can hold @a and @A, and one value would be written for both (#347, field-2).
            return "the parameter list has two names that differ only in letter case", None, None
        try:
            unlisted = unlisted_variables(split[2], names)
        except ValueError:
            return "the query text cannot be read for its variables", None, None
        if unlisted:
            # Query Store leaves a table-valued parameter and a table variable out of the list, so the batch would fail with
            # "Must declare the table variable" and the approver would sign a test that cannot run (#347, field-2).
            return ("the query reads a variable that is not in its parameter list, such as a table variable or a table-valued "
                    "parameter: " + ", ".join(unlisted)), None, None
        foreign = [n for n, (_, kind) in zip(names, declared_types(split[1])) if kind is None]
        if foreign:
            # The text of the plan cache can keep the name of an alias type (`dbo.dt_alias`), and the value of an alias of datetime
            # keeps its space and reads as another day under another language. Only SQL Server's own types are read (#347, field-1).
            return "the parameter list names a type that is not a system type: " + ", ".join(foreign), None, None
        raw = row.get("compiled_parameters")
        if not isinstance(raw, dict):
            return "the data holds no compiled values for the query's parameters", None, None
        given = {k.casefold(): v for k, v in raw.items()}
        if len(given) != len(raw):
            return "the compiled values in the data have two names that differ only in letter case", None, None
        # A name of the text's list with no value may be a local variable of a procedure: the text's list holds those, and the
        # plan's ParameterList, where the values come from, does not (#347).
        missing = [n for n in names if n.casefold() not in given]
        if missing:
            return "the query has parameters with no compiled value in the data: " + ", ".join(missing) + LOCAL_VARIABLE, None, None
        not_text = [n for n in names if not isinstance(given[n.casefold()], str)]
        if not_text:
            return "a compiled value in the data is not text: " + ", ".join(not_text), None, None
        joined = [n for n in names if check_variants.BACKSLASH_BREAK.search(given[n.casefold()])]
        if joined:
            return BACKSLASH_IN_WRAPPED.format(what="compiled value of " + ", ".join(joined)), None, None
        dates = datetime_names(split[1])
        bad = [n for n in names if n.casefold() not in dates and sql_value(given[n.casefold()]) is None]
        if bad:
            return "the compiled values in the data are not in a form that the wrapper writes: " + ", ".join(bad), None, None
        bad_dates = [n for n in names if n.casefold() in dates and sql_value(given[n.casefold()], True) is None]
        if bad_dates:
            return "the compiled value of a datetime parameter is not in the form the plan writes: " + ", ".join(bad_dates), None, None
        cut = [n for n in names if may_be_cut(given[n.casefold()])]
        if cut:
            return ("the compiled value of a parameter may be cut short by the plan (256 UTF-16 units of a string or 127 bytes of a "
                    "binary are kept): " + ", ".join(cut)), None, None
        source["parameters"] = [{"name": n, "value": given[n.casefold()]} for n in names]
    # The original runs first, as variant 1, in the session of the variants, and its text is in the copied database, so the rules that a
    # variant is refused for whatever the original holds apply to it too. The same function lists them, so the two cannot drift.
    # Last, so that a rule of this function that names the wrapper (the parameter list, the unlisted variables) keeps its own reason.
    held = check_variants.original_problems(sql, split[1], split[2]) if split else check_variants.original_problems(sql)
    if held:
        return "the original query text meets a rule that the variants check always applies: " + " | ".join(held), None, None
    variants_input = {"finding_id": fid, "database": row["database_name"], "original_sql": sql,
                      "proposed_fix": {w: fix[w] for w in FIX_WORDS}}
    if split:
        # The agent gets the body and the list apart, and writes variants of the body. The values are never given to it: the
        # wrapper of `make_action` supplies them (#347).
        variants_input["original_sql"], variants_input["parameters"] = split[2], split[1]
    return None, variants_input, source


def window_key_problem(doc):
    key = doc.get("run_key")
    if not isinstance(key, str) or not WINDOW_KEY.fullmatch(key):
        return "run_key must be the window key of the run, as 2026-12-05T06Z"
    return None


REPORT_DIR_IN_INPUT = ("report_dir is not an input: the report folder is the report_dir of config.json for this step and write_report, so give the step no "
                       "report_dir")


def input_problem(doc):
    """The one reason that `prepare` and `build` refuse an input before they read anything, else None. A report_dir in the input
    would send this step to a folder that write_report does not read, so the approval file would be one that the
    report does not show (issues 60 and 101)."""
    return window_key_problem(doc) or (REPORT_DIR_IN_INPUT if "report_dir" in doc else None)


def precondition(message, **more):
    return {"status": "precondition", "continue": False, "messages": [message], **more}


def requests_path(path):
    """The record of the requests of the night, beside the approval file: <run_key>.approval-requests.json. A run only adds to it,
    so the request ID of a finding stays the same after a run in which the finding got no request (#57)."""
    return path.with_name(path.name.replace(".approval.json", ".approval-requests.json"))


def fresh_hint(run_key):
    """The end of each reason that refuses a stored request: how a person gets a fresh one."""
    return (f". To get a fresh request, move both {run_key}.approval.json and {run_key}.approval-requests.json out of the "
            "report folder")


MAX_RECORD_DEPTH = 100  # the step writes a record 7 levels deep: the record, requests, the entry, action, payload, variants, a variant


def nesting_depth(value):
    """The number of levels of lists and objects in `value`: a scalar is 0 and a list or object with no list or object in it
    is 1. A loop, not recursion, so a record that json.loads read cannot make it run out of stack."""
    deepest = 0
    pending = [(value, 0)]
    while pending:
        item, depth = pending.pop()
        if isinstance(item, dict):
            children = item.values()
        elif isinstance(item, list):
            children = item
        else:
            deepest = max(deepest, depth)
            continue
        depth += 1
        deepest = max(deepest, depth)
        pending.extend((child, depth) for child in children)
    return deepest


def read_stored(path, run_key):
    """({finding_id: the stored request}, the list of entries as read, None) of the record of this run key that an earlier run
    wrote, or (None, None, the message of a precondition). A record that is not there is ({}, [], None). A record that is there
    and cannot be read as {"requests": [...]} holds the IDs of the night, and a step that cannot read it must not go on and write
    a new one over it (#67). An entry that is not a request of this step is not a stored request, and it stays in the list as
    read, so a write that adds requests does not drop it."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
        entries = doc["requests"]
        if not isinstance(entries, list):
            raise TypeError("requests is not a list")
        # The write gives every entry back: an entry that json.loads reads and the write cannot (a lone surrogate, nesting too
        # deep for json.dumps) makes the record one that cannot be read, a precondition and not a crash in write_atomic (#67).
        # How deep json.dumps can go depends on the Python version and on how deep the call stack already is, so a record
        # nested deeper than MAX_RECORD_DEPTH is refused first, with a loop, and `prepare` and `build` agree at every depth (#86).
        if nesting_depth(doc) > MAX_RECORD_DEPTH:
            raise ValueError("the record is nested too deep")
        json.dumps({"run_key": run_key, "requests": entries}, indent=2, ensure_ascii=False).encode("utf-8")
    except FileNotFoundError:
        return {}, [], None
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        # RecursionError: a record of nested brackets, which json.loads does not read (a precondition, not a crash, #67).
        return None, None, (f"the record {path} of the requests of this night is there and cannot be read as {{\"requests\": [...]}}, "
                            f"so it was left as it is and no request is made{fresh_hint(run_key)}")
    stored = {}
    for entry in entries:
        try:
            fid = entry["action"]["payload"]["finding_id"]
        except (KeyError, TypeError):
            continue
        if isinstance(fid, str) and isinstance(entry.get("request_id"), str) and fid not in stored:
            stored[fid] = entry
    return stored, entries, None


def stored_matches(entry, fid, source, sql, settings):
    """True when the stored action is the action of this run for the finding: the source, the copy, the target and the
    original text, all from the findings and the settings of this run. `sql` is the original as the action holds it: the wrapped
    batch for a parameterized query, so a request from before the wrapper (the plain text) does not match. The variants of the
    agent are not compared: they are what the earlier run asked the approver about."""
    try:
        action = entry["action"]
        payload = action["payload"]
        return (action["kind"] == ACTION_KIND and action["target"] == f"{settings['server']}/{settings['database']}"
                and payload["source"] == {"server": source["server"], "database": source["database"], "query_id": source["query_id"]}
                and payload["copy"] == {"server": settings["server"], "database": settings["database"]}
                and payload["variants"][0] == {"variant_id": 1, "variant_name": "original", "variant_sql": sql}
                and payload.get("parameters") == source.get("parameters"))
    except (KeyError, TypeError, IndexError):
        return False


def stored_problem(item, entry, source, settings, config, run_key):
    """None, or the entry of no_request for a stored request that this run must not make again. The stored variants (all but the
    first) go through the variants check again (its name rules too), and the action is made again from them with make_action. The
    request is reused only when that action equals the stored one, and the stored payload_hash and request_id are the ones that
    approval-gate derives from that action and the run key. The file on disk may have been edited since this step wrote it
    (a GO line, the name Original, `runs` set to 99, a key that this step never writes), or written by hand, or copied from
    another night, and what the approver reads must pass the same rules as a variant that the agent just wrote. A person who can
    write to the report folder can still write a record that passes: the hash and the ID are derived from the action, not secret
    (#67). The reason of each entry is without the hint of fresh_hint, which `derive` adds."""
    reason = "a stored variant does not pass the variants check again"
    try:
        stored = entry["action"]["payload"]["variants"][1:]
        # The action holds no `why`, and the check wants one: any text does, since only the name and the SQL are read here.
        variants = [{"variant_name": v["variant_name"], "variant_sql": v["variant_sql"], "why": "stored"} for v in stored]
    except (KeyError, TypeError):
        return {"finding_id": item["finding_id"], "reason": reason, "status": "precondition",
                "reasons": ["the stored variants are not objects with variant_name and variant_sql"]}
    if not all(is_text(v["variant_name"]) and is_text(v["variant_sql"]) for v in variants):
        return {"finding_id": item["finding_id"], "reason": reason, "status": "precondition",
                "reasons": ["the stored variants are not objects with variant_name and variant_sql as text"]}
    if "parameters" in item:
        # The stored text is the wrapped batch. The variants check reads the body, and `make_action` wraps it again below.
        bodies = [body_of(v["variant_sql"], item, source) for v in variants]
        if None in bodies:
            return {"finding_id": item["finding_id"], "reason": reason, "status": "precondition",
                    "reasons": ["a stored variant is not the batch that wraps a body with this query's parameter list and compiled values"]}
        variants = [{**v, "variant_sql": b} for v, b in zip(variants, bodies)]
    again = check_variants.evaluate(item, {"status": "ok", "result": {"variants": variants}})
    if again["status"] != "ok" or again["continue"] is not True or len(again["variants"]) != len(variants):
        return {"finding_id": item["finding_id"], "reason": reason, "status": again["status"], "reasons": check_reasons(again)}
    again_action = make_action(item["finding_id"], item, source, variants, settings, config)
    if again_action != entry["action"]:
        stored_runs = entry["action"]["payload"].get("runs")
        # The stored value is printed only when it is a whole number: the file is edited by hand, and a long text is no reason.
        if (isinstance(stored_runs, int) and not isinstance(stored_runs, bool)
                and {**again_action, "payload": {**again_action["payload"], "runs": stored_runs}} == entry["action"]):
            # Only `runs` differs: the setting of the fix test changed since the request was made, or the file was edited.
            return {"finding_id": item["finding_id"],
                    "reason": f"the stored request has runs {json.dumps(stored_runs)} and fix_test.runs is now "
                              f"{json.dumps(config['fix_test']['runs'])}, so it is not the action that this run makes"}
        return {"finding_id": item["finding_id"],
                "reason": "the stored request is not the action that this run makes from its variants"}
    # `==` reads True as 1 and 2.0 as 2, so the action above can equal an edited one. The hash of the stored action does not.
    # The ID is checked as approval_decide checks a request: a record of another night, or one written by hand, has another.
    # The hash is also of the action that this run makes, in the exact form that the hash reads: a stored `true`, 7.0 or 3.0
    # that a careful writer hashed again is refused, as the variant text is.
    if (entry.get("payload_hash") != approval_gate.payload_hash(entry["action"])
            or entry["payload_hash"] != approval_gate.payload_hash(again_action)
            or not request_id_is_derived({"request_id": entry["request_id"], "run_key": run_key, "payload_hash": entry["payload_hash"]})):
        return {"finding_id": item["finding_id"],
                "reason": "the stored request ID and payload_hash are not the ones of its action and this run key"}
    return None


def investigation_words(invs, fid):
    """The status words, of the investigations and number checks for one finding, that say a check could not run."""
    found = []
    for e in invs:
        if not (isinstance(e, dict) and e.get("finding_id") == fid):
            continue
        for part in ("investigation", "number_check"):
            word = word_of(step_output(e.get(part)))
            if word:
                found.append(word)
    return found


def malformed_input(findings, invs):
    """One message for each finding with no text id and each investigation that names no finding of this night. Both are
    input that the wiring made wrong. Left out of the count, an investigation that could not run for such a finding would read as
    a quiet night, and a finding with no id would be listed and skipped (issue 96)."""
    messages = [f"finding {n} has no text id" for n, f in enumerate(findings, 1) if not (isinstance(f, dict) and isinstance(f.get("id"), str))]
    ids = {f["id"] for f in findings if isinstance(f, dict) and isinstance(f.get("id"), str)}
    for n, e in enumerate(invs, 1):
        if not isinstance(e, dict):
            messages.append(f"investigation {n} is not an object")
        elif not isinstance(e.get("finding_id"), str):
            messages.append(f"investigation {n} has no text finding_id")
        elif e["finding_id"] not in ids:
            messages.append(f"investigation {n} names finding_id {json.dumps(e['finding_id'][:60])}, which is not the id of a finding")
    return messages


def derive(doc, config, path=None):
    """(the result, None) or (None, the precondition output). The one place that decides which findings get an input and
    what their source is: `prepare` answers with it and `build` builds from it. The result holds inputs, sources, skipped,
    settings, words (the status words of the checks that could not run), record (the stored requests of the night) and reused
    ({finding_id: {item, entry}}, the findings whose request an earlier run of this night already made and kept in the record,
    with the same source, copy and original text, and a stored request that passes `stored_problem`)."""
    problem = input_problem(doc)
    if problem:
        return None, precondition(problem)
    build, invs = step_output(doc.get("build")), doc.get("investigations")
    findings = build.get("findings") if isinstance(build, dict) else None
    if not isinstance(findings, list) or not isinstance(invs, list):
        return None, precondition("build (with findings) and investigations (a list) are required")
    # The key of another night passes the shape of a key, so it must also be the key of the window of the findings.
    try:
        derived_key = wr.key_of_window(build["window"]["end"], config)
    except (KeyError, TypeError, ValueError):
        return None, precondition("the findings hold no valid window, so run_key cannot be checked against it")
    if derived_key != doc["run_key"]:
        return None, precondition(f"run_key {doc['run_key']} is not the key of the window of the findings ({derived_key})")
    malformed = malformed_input(findings, invs)
    if malformed:
        return None, {"status": "error", "continue": False, "messages": malformed, "variants_inputs": [], "sources": {},
                      "no_request": [], "reused": []}
    settings, reason = read_settings(config)
    if reason:
        return None, precondition(reason, variants_inputs=[], sources={}, no_request=[], reused=[])
    record_path = requests_path(path if path is not None else approval_path(doc, config, None))
    stored, entries, record_problem = read_stored(record_path, doc["run_key"])
    if record_problem:
        return None, precondition(record_problem, variants_inputs=[], sources={}, no_request=[], reused=[])
    by_id = {e["finding_id"]: e for e in invs if isinstance(e, dict) and isinstance(e.get("finding_id"), str)}
    inv_uses = {}
    for e in invs:
        if isinstance(e, dict) and isinstance(e.get("finding_id"), str):
            inv_uses[e["finding_id"]] = inv_uses.get(e["finding_id"], 0) + 1
    inputs, sources, words, reused = [], {}, [], {}
    skipped = []
    uses = {}
    for finding in findings:
        uses[finding["id"]] = uses.get(finding["id"], 0) + 1
    for finding in findings:  # every one has a text id: malformed_input refused the others
        fid = finding["id"]
        if uses[fid] > 1:
            # The text of one row would meet the query_id of another under one id.
            reason, variants_input, source = "the id of the finding is used by more than one finding", None, None
            # The words of its investigation count as for one finding: a night where it could not run is not a quiet night (#67).
            words.extend(investigation_words(invs, fid))
        elif inv_uses.get(fid, 0) > 1:
            # The last of two investigations would be used, so the order of the list would decide whether a request is made.
            reason, variants_input, source = "more than one investigation is for this finding, so which one is its write-up is not known", None, None
            # Their words count as one investigation's would: two that could not run are not a quiet night (#67).
            words.extend(investigation_words(invs, fid))
        else:
            reason, variants_input, source = no_request_for(finding, by_id, settings, words)
        if reason:
            skipped.append({"finding_id": fid, "reason": reason})
        elif fid in stored and not stored_matches(stored[fid], fid, source, variant_text(variants_input, source, variants_input["original_sql"]), settings):
            skipped.append({"finding_id": fid, "reason": "the record of this night holds a request for this finding with another "
                                                         "source, copy or original text" + fresh_hint(doc["run_key"])})
        elif fid in stored:
            # A rerun asks the agent for nothing and the approver for the same request, so its ID stays the same. The same
            # checks run here and in `build`, so `prepare` never says reused where `build` makes no request (#67).
            refused = stored_problem(variants_input, stored[fid], source, settings, config, doc["run_key"])
            if refused:
                skipped.append({**refused, "reason": refused["reason"] + fresh_hint(doc["run_key"])})
                continue
            reused[fid] = {"item": variants_input, "entry": stored[fid]}
            sources[fid] = source
        else:
            inputs.append(variants_input)
            sources[fid] = source
    return {"inputs": inputs, "sources": sources, "skipped": skipped, "settings": settings, "words": words, "reused": reused,
            "record": stored, "entries": entries}, None


def prepare(doc, config):
    # The records of a for_each become the shape of today first, and today's shape stays as it is (#170).
    doc = step_records.normalize(doc)
    d, err = derive(doc, config)
    if err:
        return err
    # As build_findings does: the worst word of the checks that could not run, else ok or empty. A night where each
    # check failed is not a quiet night.
    # `continue` says whether the next step, the query-variants agent, runs, so the wiring branches on it alone: a night where every
    # request is only reused has no input for the agent. `build` still runs on that branch and reuses the stored request (#60).
    has_request = bool(d["inputs"] or d["reused"])
    go = bool(d["inputs"])
    reused = [{"finding_id": fid, "request_id": r["entry"]["request_id"]} for fid, r in d["reused"].items()]
    return {"status": mc.worst(d["words"]) or ("ok" if has_request else "empty"), "continue": go, "variants_inputs": d["inputs"],
            "sources": {k: v for k, v in d["sources"].items() if k not in d["reused"]}, "reused": reused,
            "no_request": d["skipped"], "messages": [message_of(s) for s in d["skipped"]]}


def write_atomic(path, text):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def check_reasons(check):
    lines = [str(x)[:300] for key in ("reasons", "messages") for x in (check.get(key) if isinstance(check.get(key), list) else [])]
    return lines or ["no reason was given"]


def message_of(entry):
    who = entry["finding_id"] if isinstance(entry.get("finding_id"), str) else "a finding with no id"
    return f"{who}: no request. {entry['reason']}"


def is_text(value):
    return isinstance(value, str) and bool(value.strip())


def approval_path(doc, config, report_dir):
    # The folder is the report_dir of config.json, as write_report.report_paths reads it, and never one from
    # the input: `report_dir` is only for a caller that is code (write_report.sign_command_of). A relative folder is under the
    # engine folder, as write_report.report_paths does it, and config.json ships "reports".
    folder = Path(report_dir or config.get("report_dir", "reports"))
    if not folder.is_absolute():
        folder = mc.HERE / folder
    return folder / f"{doc['run_key']}.approval.json"


def make_action(fid, item, source, passed, settings, config):
    variants = [{"variant_id": 1, "variant_name": "original", "variant_sql": variant_text(item, source, item["original_sql"])}]
    variants += [{"variant_id": n, "variant_name": v["variant_name"], "variant_sql": variant_text(item, source, v["variant_sql"])}
                 for n, v in enumerate(passed, 2)]
    payload = {"finding_id": fid,
               "source": {"server": source["server"], "database": source["database"], "query_id": source["query_id"]},
               "copy": {"server": settings["server"], "database": settings["database"]},
               "runs": config["fix_test"]["runs"], "result_columns": None, "variants": variants}
    if "parameters" in source:
        payload["parameters"] = source["parameters"]
    return {"kind": ACTION_KIND, "target": f"{settings['server']}/{settings['database']}", "payload": payload}


def make_requests(doc, config, path):
    """The output of `build`, and the approval file when there is a request."""
    # Here and not in `build`: `build` must know the approval path first, so that a refused input moves an earlier file aside (issue 127).
    problem = input_problem(doc)
    if problem:
        return precondition(problem)
    checks = doc.get("variants_checks")
    if not isinstance(checks, dict):
        return precondition("variants_checks (an object) is required")
    resume_url = doc.get("resume_url")
    if not isinstance(resume_url, str) or not resume_url.strip():
        return precondition("resume_url is required")
    try:
        now = mc.parse_time(doc["now"], require_offset=True) if doc.get("now") else datetime.now(timezone.utc)
    except ValueError as e:
        return precondition(str(e))
    derived, err = derive(doc, config, path)
    if err:
        return {"status": err["status"], "continue": False, "messages": err["messages"]}
    settings, words, carried = derived["settings"], derived["words"], derived["skipped"]
    approval = config["approval"]
    ready, skipped = [], []
    for fid, r in derived["reused"].items():
        ready.append((fid, r["entry"]["action"], True))
    for item in derived["inputs"]:
        fid, source = item["finding_id"], derived["sources"][item["finding_id"]]
        check = step_output(checks.get(fid))
        if check is None:
            skipped.append({"finding_id": fid, "reason": "no query-variants check output was given for this finding"})
            continue
        passed = check.get("variants")
        checked = word_of(check)
        if checked:
            # A check that could not run is not a quiet night, whatever its answer looks like: a refusal of the runner, a missing
            # or unknown status word, as for the investigation and the number check (issue 127).
            words.append(checked)
        if check.get("status") != "ok" or check.get("continue") is not True or not isinstance(passed, list) or not passed:
            skipped.append({"finding_id": fid, "reason": "the variants check did not pass", "status": check.get("status"),
                            "reasons": check_reasons(check)})
            continue
        for n, v in enumerate(passed, 1):
            if not isinstance(v, dict) or not is_text(v.get("variant_name")) or not is_text(v.get("variant_sql")):
                return {"status": "precondition", "continue": False, "requests": [], "no_request": carried + skipped,
                        "messages": [f"{fid}: variant {n} of the variants check is not an object with variant_name and "
                                     "variant_sql as text"]}
        # The check output is not trusted: each passed variant must pass the check again against this night's original.
        again = check_variants.evaluate(item, {"status": "ok", "result": {"variants": passed}})
        if again["status"] != "ok" or again["continue"] is not True or len(again["variants"]) != len(passed):
            skipped.append({"finding_id": fid, "reason": "a passed variant does not pass the variants check again",
                            "status": again["status"], "reasons": check_reasons(again)})
            continue
        if source["database"] != settings["copy_of"]:
            skipped.append({"finding_id": fid, "reason": "the query is not in the database that the copy was made from"})
            continue
        ready.append((fid, make_action(fid, item, source, passed, settings, config), False))
    requests, approval_requests = [], []
    for fid, action, again in ready:
        made = approval_gate.request({"action": action, "run_key": doc["run_key"], "resume_url": resume_url,
                                      "approvers": [settings["approver_key_owner"]],
                                      "expires_in_minutes": approval["expires_in_minutes"], "now": mc.iso_z(now)})
        if made.get("status") != "ok":
            skipped.append({"finding_id": fid, "reason": "approval-gate refused the request", "status": made.get("status"),
                            "reasons": [str(r)[:300] for r in made.get("reasons", [])]})
            continue
        req = made["request"]
        if again and req["request_id"] != derived["reused"][fid]["entry"]["request_id"]:
            # `prepare` gave the stored ID for this finding, so a request with another ID would be asked of the fix test twice.
            skipped.append({"finding_id": fid, "reason": "the stored request ID is not the ID of its action" + fresh_hint(doc["run_key"])})
            continue
        requests.append({"finding_id": fid, "request": req, "shows": made["shows"], "reused": again})
        approval_requests.append({"request_id": req["request_id"], "payload_hash": req["payload_hash"], "action": req["action"],
                                  "shows": made["shows"]})
    out = {"status": mc.worst(words) or ("ok" if requests else "empty"), "continue": bool(requests), "requests": requests,
           "no_request": carried + skipped, "messages": [message_of(s) for s in skipped]}
    if not requests:
        return out
    approval_file = {"run_key": doc["run_key"], "resume_url": resume_url, "expires_at": requests[0]["request"]["expires_at"],
                     "requests": approval_requests}
    problems, _ = sign_approval.file_problems(approval_file)
    if problems:
        # The approver's signer would refuse this file, so none is written: a file that cannot be signed is no request.
        return {"status": "precondition", "continue": False, "requests": [], "no_request": out["no_request"],
                "messages": ["the approval file would be refused by the signer: " + ". ".join(problems)]}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # The record first: a request that was made keeps its ID in a later run, whatever happens to the approval file.
        record = derived["record"]
        kept = list(derived["entries"]) + [r for r in approval_requests if r["action"]["payload"]["finding_id"] not in record]
        write_atomic(requests_path(path), json.dumps({"run_key": doc["run_key"], "requests": kept}, indent=2, ensure_ascii=False) + "\n")
        write_atomic(path, json.dumps(approval_file, indent=2, ensure_ascii=False) + "\n")
    except OSError as e:
        return {"status": "error", "continue": False, "requests": [], "no_request": out["no_request"],
                "messages": [f"the approval file or its record could not be written: {e.__class__.__name__}"]}
    out["approval_file"] = str(path)
    # The end of the engine's wait (#285): every request of a run is made with one `now`, so they share one expires_at, and the latest
    # is taken so that no request outlives the wait. The 60 seconds keep a wait that ran out after every request's limit.
    out["wait_until"] = mc.iso_z(max(mc.parse_time(r["request"]["expires_at"]) for r in requests) + timedelta(seconds=60))
    return out


def build(doc, config, report_dir=None):
    # The records of a for_each become the shape of today first, and today's shape stays as it is (#170).
    doc = step_records.normalize(doc)
    # Only the run key is needed to find the approval path. A report_dir in the input is refused by make_requests, after the path
    # is known, so the earlier approval file of the night is moved aside as for every other bad input (issue 127).
    problem = window_key_problem(doc)
    if problem:
        return precondition(problem)
    path = approval_path(doc, config, report_dir)
    out = make_requests(doc, config, path)
    if "approval_file" in out or not path.exists():
        return out
    # This run wrote no approval file, and one of an earlier run of the same night is there. Its resume_url and requests
    # are not this run's, so the signer must not find it under its name.
    # Never over an earlier aside file: it may be the only record of a request ID that a person answered. The first is
    # .replaced.json, then .replaced.2.json, .replaced.3.json and so on, the first name that is free.
    aside, n = path.with_name(f"{doc['run_key']}.approval.replaced.json"), 1
    while aside.exists():
        n += 1
        aside = path.with_name(f"{doc['run_key']}.approval.replaced.{n}.json")
    try:
        os.replace(path, aside)
    except OSError as e:
        out["messages"] = out["messages"] + [f"the earlier approval file {path} could not be moved aside ({e.__class__.__name__}): "
                                             "do not sign it, because this run made no request"]
    else:
        out["messages"] = out["messages"] + [f"the earlier approval file {path} was moved aside to {aside}: "
                                             "do not sign it, because this run made no request"]
    return out


COMMANDS = {"prepare": prepare, "build": build}


def main(argv=None):
    argv = sys.argv if argv is None else argv
    if len(argv) < 2 or argv[1] not in COMMANDS:
        sys.stdout.write(json.dumps({"status": "precondition", "continue": False,
                                     "messages": ["the first argument must be prepare or build"]}) + "\n")
        return 1
    # strict: NaN and Infinity are not JSON, and a compiled value must be a number that the approver can read.
    return mc.main(COMMANDS[argv[1]], [argv[0]] + argv[2:], strict=True)


if __name__ == "__main__":
    sys.exit(main())
