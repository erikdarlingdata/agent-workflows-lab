"""Reads the whole collection log of one collector on one server for a window, page by page, from Lite's MCP server.

    python engines/morning-check/read_collection_log.py < input.json

Lite cuts a get_collection_log answer at about 32 KB, whatever `limit` says, and marks it `truncated`. The newest runs
come first, so the oldest runs of a long window are the ones that are left off. This step asks again with `as_of` set to
the `oldest_returned_collection_time` of the page before, until the window is covered, and merges the pages.

Input (JSON object):
    server        the server name, as Lite knows it
    collector     the collector name (get_collection_log's collector_name)
    window_end    the end of the window, an ISO 8601 time. The first page uses it as as_of.
    window_hours  the length of the window in whole hours

Output: status, continue, collection_log, pages, messages.
    collection_log  what lite_to_gate takes in collection_logs[collector]: an answer of get_collection_log with the
                    runs of the whole window, newest first, and truncated false. Each run keeps only `collector`,
                    `collection_time` and `status`, in that order (a field a Lite row lacks stays missing, it is not
                    made null), the three fields that lite_to_gate and controls read. The other fields of Lite's rows
                    (the duration, the rows collected, the error text) made the body of the build call over the body
                    cap of the runner for five servers (#319). Rows of the `collection_cycle` collector stay, because
                    controls.collector_runs counts them. When the log could not be read whole
                    it is an envelope with status error (or one with Lite's own word, such as not_collected), never a
                    partial list of runs, so the gate says it could not check and never passes a partial log.
    ok            the window is covered. collection_log holds every run of the window.
    empty         Lite answered empty for the window. collection_log is Lite's empty envelope, and lite_to_gate reads it
                  as no runs. continue is false, as it is for every status but ok.
    error         a read failed (a call that ran past the time of the step, which is the limit of STEP_RUNNER_TIMEOUT_SECONDS
                  less 30 seconds when the runner set one, or a page of Lite over claude_cli.MAX_ANSWER_BYTES, which is not
                  read at all), a page made no progress, a page has no truncated flag that is true or false, the last
                  page has no window_truncated flag that is true or false, a page gives an oldest_returned_collection_time
                  that is not the time of its oldest run, or the window was not covered within max_log_pages of config.json.
    Lite's own    any other status word of Lite on the first page (not_collected, precondition, unavailable, error)
    word          is passed on as the status, and collection_log is an envelope of this step with Lite's word (see
                  below). Lite's `invalid` and `refused` are not among the words of this step, so they become `error`,
                  as lite_to_gate.word_of does. A page with any other status word (one Lite does not use) is an
                  `error`, never data, and its message holds that word with the token hidden first (#457).

Lite's address and token come from the runner's config and the runner's token command, the same ones the agent step uses.
The text of a Lite call that failed, and Lite's message on a first page that answered a status word, have that token
hidden as [hidden] in any letter case and each hidden character written as an escape by mc_common.shown, and are cut to
200 characters after the escapes with no part of an escape at the end (#378). Lite's message on a first page is read
with mc_common.message_text, as lite_to_gate reads it, so a message that is not text gives "the message is not text",
never its repr, and a missing one gives an empty text. The LiteCallError of call_lite_tool already has the token hidden
and its escapes written, so its token step runs only outside those escapes. Any other exception, such as an HTTPError
with Lite's reason phrase or a plain RuntimeError, has the token hidden over its whole text before the escapes (#425).

On a first page that answered a status word other than `empty`, collection_log is an envelope of this step: Lite's
status word and Lite's message as the message of the step holds it, with the token hidden, the escapes written and the
cut at 200, and no other field of Lite. With Lite's own envelope, a token in Lite's message went on into the read error,
the gate and build_findings (#457). Lite's `empty` envelope keeps every field, because lite_to_gate reads it as no runs
and reads no message from it. Each string of it, the keys too, has the token hidden by mc_common.hidden_token. Nothing
else in it changes. Each engine stores the output of the step, so the token must not be in it.
"""
import json
import math
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "step-runner" / "agents"))
import mc_common as mc  # noqa: E402
import claude_cli  # noqa: E402


# The fields of a run that the steps after this one read, in the order they are kept (#319).
RUN_FIELDS = ("collector", "collection_time", "status")


def cut_runs(rows):
    """The rows with only the fields of RUN_FIELDS. A field that a row lacks stays missing, it is not made null."""
    return [{k: r[k] for k in RUN_FIELDS if k in r} for r in rows]


def without_token(value, token):
    """The value with the token hidden by mc_common.hidden_token in each string that it holds, the keys of an object too
    (#457). Numbers, booleans and null are kept, and so is every other character. Lite's answer is at most MAX_DEPTH levels
    deep (claude_cli), so the walk can recurse."""
    if isinstance(value, str):
        return mc.hidden_token(value, token)
    if isinstance(value, list):
        return [without_token(v, token) for v in value]
    if isinstance(value, dict):
        return {mc.hidden_token(k, token): without_token(v, token) for k, v in value.items()}
    return value


def first_page_envelope(answer, token):
    """The collection_log of a first page that answered a status word (#457). `empty` keeps Lite's own envelope with every
    field. Each string of it has the token hidden, because each engine stores the output of the step. Any other word gives an envelope of this step with Lite's word and Lite's message, read with message_text, the token
    hidden, the escapes written and the cut at 200, as in the message of the step. Lite's other fields are left out, as
    in _fail."""
    if answer.get("status") == "empty":
        return without_token(answer, token)
    return {"status": answer["status"], "message": mc.shown(mc.message_text(answer), 200, token)}


def _fail(word, message, **extra):
    """A step result that stops. collection_log is an envelope so that lite_to_gate reads it as a read error."""
    envelope = {"status": word, "message": message}
    return {"status": word, "continue": False, "collection_log": envelope, "pages": extra.get("pages", 0),
            "messages": [message]}


def run(doc, config, call=None, get_token=None, lite_config=None):
    """`call(name, arguments)` returns Lite's answer as a dict, or raises. Without it, the runner's Lite client is used,
    with the token of the runner's token command, and that token is hidden in the text of a call that failed and in
    Lite's message on the first page."""
    started = time.monotonic()  # the deadline of the step, when the runner gave a limit, is counted from here
    server, collector = doc.get("server"), doc.get("collector")
    if not all(isinstance(v, str) and v.strip() for v in (server, collector)):
        return {"status": "precondition", "continue": False, "messages": ["server and collector are required"]}
    try:
        start, end, _ = mc.window_of(doc)
    except ValueError as e:
        return {"status": "precondition", "continue": False, "messages": [str(e)]}
    max_pages, limit = config["max_log_pages"], config["log_limit"]

    token = ""
    if call is None:
        lite = lite_config or claude_cli.load_config()
        try:
            token = (get_token or claude_cli.read_token)(lite)
        except RuntimeError as e:
            return _fail("unavailable", str(e))

        try:
            deadline = claude_cli.step_deadline(started)
        except ValueError as e:
            return {"status": "precondition", "continue": False,
                    "messages": [f"{claude_cli.TIMEOUT_ENV} is not a number: {mc.shown(e, 80)}"]}

        def call(name, arguments):
            # Each call gets only the time that is left of the step, so a Lite that is slow ends this step with a read
            # error before the runner kills it and the gate gets no word at all.
            return claude_cli.call_lite_tool(lite["lite_mcp_url"], token, name, arguments, deadline=deadline)

    rows, seen = [], set()
    cursor, page_as_of = end, mc.iso_z(end)
    last = {}
    for page in range(1, max_pages + 1):
        hours = max(1, math.ceil((cursor - start).total_seconds() / 3600))
        arguments = {"server_name": server, "collector_name": collector, "limit": limit, "hours_back": hours,
                     "as_of": page_as_of}
        try:
            answer = call("get_collection_log", arguments)
        except Exception as e:  # a Lite call that failed is a read error, with the token hidden in the message
            if isinstance(e, claude_cli.LiteCallError):
                # The error of call_lite_tool: its text already has the token hidden and the escapes written, so
                # the token is hidden again only outside those escapes, and the step never changes one (#378).
                text = mc.shown(mc.hidden_outside_escapes(e, token))
            else:
                # Any other exception (an HTTPError, a BadStatusLine, a plain RuntimeError from below call_lite_tool)
                # can hold Lite's raw text, where no step wrote an escape, so the token is hidden over the whole text
                # first and then the escapes are written (field-1's second review of PR 404, #425).
                text = mc.shown(e, token=token)
            text = mc.cut_whole_escapes(text, 200)
            return _fail("error", f"page {page} of get_collection_log failed: {e.__class__.__name__}: {text}", pages=page)
        status = answer.get("status")
        if status in mc.NON_DATA:
            if page == 1:
                # Lite's own word for the whole read: empty (no runs), not_collected, precondition and so on. `invalid`
                # and `refused` are Lite's refusals of the request, and are `error` for the step, as in lite_to_gate. The
                # message is read with message_text, as lite_to_gate reads it, so one that is not text is never its repr.
                # collection_log comes from first_page_envelope, so Lite's message never goes on raw (#457).
                word = "error" if status in ("invalid", "refused") else status
                return {"status": word, "continue": False, "collection_log": first_page_envelope(answer, token),
                        "pages": 1, "messages": [] if status == "empty" else
                        [f"get_collection_log answered {status}: {mc.shown(mc.message_text(answer), 200, token)}"]}
            return _fail("error", f"page {page} of get_collection_log answered {status}, after {page - 1} page(s) of runs", pages=page)
        if status is not None:
            # A data page of Lite has no status. A word that Lite does not use must not be read as data.
            if not isinstance(status, str):
                # Its repr writes escapes of its own that the cut does not know, so it gets the fixed text, not
                # quoted as a word, as in classify (#425).
                return _fail("error", f"page {page} of get_collection_log has {mc.STATUS_NOT_TEXT}", pages=page)
            # The word is Lite's text, so the token step comes first, then the escapes and the cut at 40 (#457).
            word = mc.cut_whole_escapes(mc.shown(status, token=token), 40)
            return _fail("error", f"page {page} of get_collection_log has a status that Lite does not use: {word!r}", pages=page)
        page_rows = answer.get("runs")
        if not isinstance(page_rows, list):
            return _fail("error", f"page {page} of get_collection_log has no runs list", pages=page)
        truncated = answer.get("truncated")
        if not isinstance(truncated, bool):
            # Only a flag that is there and is a boolean says whether the page was cut. A cut page that lost its flag
            # would read as a whole log of the newest runs only, and the gate would judge an old gap on a partial list.
            return _fail("error", f"page {page} has no truncated flag, so the log cannot be read whole", pages=page)
        last = answer
        claimed = answer.get("oldest_returned_collection_time")
        if claimed is not None and page_rows:
            try:
                oldest_row = min(mc.parse_time(r["collection_time"]) for r in page_rows)
                claimed_time = mc.parse_time(claimed)
            except (KeyError, ValueError, TypeError):
                pass  # a row with no readable time is refused below, and a cut page with no readable oldest time stops there
            else:
                if claimed_time != oldest_row:
                    # The next page starts at this time. One older than the oldest run of its own page would skip the
                    # runs between, and the gate would read them as a gap.
                    return _fail("error", f"page {page} gives oldest_returned_collection_time {mc.iso_z(claimed_time)} but its oldest "
                                          f"run is at {mc.iso_z(oldest_row)}, so the log cannot be read whole", pages=page)
        for row in page_rows:
            key = json.dumps(row, sort_keys=True)  # the run at a page edge is on both pages
            if key not in seen:
                seen.add(key)
                rows.append(row)
        if not truncated:
            break
        try:
            oldest = mc.parse_time(answer["oldest_returned_collection_time"])
        except (KeyError, ValueError):
            return _fail("error", f"page {page} was cut and gives no oldest_returned_collection_time to continue from", pages=page)
        if not page_rows or oldest >= cursor:
            return _fail("error", f"page {page} made no progress past {mc.iso_z(cursor)}, so the log cannot be read whole", pages=page)
        if oldest <= start:
            break  # the cut page already reaches the start of the window
        cursor, page_as_of = oldest, answer["oldest_returned_collection_time"]
    else:
        return _fail("error", f"the window was not covered in {max_pages} pages (max_log_pages), so the log was not read whole",
                     pages=max_pages)

    try:
        timed = [(mc.parse_time(r["collection_time"]), r) for r in rows]
    except (KeyError, ValueError, TypeError):
        return _fail("error", "a run row of get_collection_log has no readable collection_time", pages=page)
    window_truncated = last.get("window_truncated")
    if not isinstance(window_truncated, bool):
        # The same rule as for truncated: only a flag that is there and is a boolean says whether Lite holds less history
        # than the window. A "true", a null or a missing flag read as false would give the gate a gap and the word not_collected.
        return _fail("error", f"page {page} has no window_truncated flag, so the log cannot be read whole", pages=page)
    inside = sorted((t_r for t_r in timed if t_r[0] >= start), key=lambda t_r: t_r[0], reverse=True)
    # Only the three fields that lite_to_gate.run_rows and controls.collector_runs read. The page-edge dedupe above ran on
    # the whole row, so two runs that differ only in a dropped field are both kept, as before (#319).
    runs = cut_runs(r for _, r in inside)
    # window_truncated says the store holds less history than hours_back asked for. The last page reaches back up to
    # an hour before the window start, so only a store that starts after the window start counts.
    cut = False
    if window_truncated:
        try:
            cut = mc.parse_time(last["effective_start"]) > start
        except (KeyError, ValueError):
            cut = True
    log = {"server": server, "collector_name": collector, "hours_back": doc["window_hours"],
           "effective_start": mc.iso_z(start), "window_truncated": cut, "truncated": False,
           "run_count": len(runs), "order": "collection_time_desc", "runs": runs}
    if runs:
        log["newest_returned_collection_time"] = runs[0]["collection_time"]
        log["oldest_returned_collection_time"] = runs[-1]["collection_time"]
    if cut:
        # Lite's text, which each engine stores with the output, so the token comes out of it as in an empty envelope.
        log["truncation_note"] = without_token(last.get("truncation_note"), token)
    return {"status": "ok", "continue": True, "collection_log": log, "pages": page,
            "messages": [f"read {len(runs)} run(s) in {page} page(s)"] + (["Lite holds less history than the window"] if cut else [])}


if __name__ == "__main__":
    sys.exit(mc.main(run))
