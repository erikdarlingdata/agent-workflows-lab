"""Turns Lite's reads of blocking, deadlocks and Query Store regressions, for each server, into a list of findings.

    python engines/morning-check/build_findings.py < input.json

Input (JSON object):
    servers       a list with one entry for each server:
                    server       the name, as Lite knows it (server_name of list_servers)
                    display_name optional, display_name of list_servers. Lite names the server by it in the control
                                 answers when it has one, so controls.py takes either name. Null or blank is no
                                 name. A display name that is the server name or the display name of another entry
                                 is a precondition, because an answer for one would pass as an answer for the other.
                    gate         the output of the collection-health-gate for this server
                    blocking     the answer of get_blocked_process_reports
                    deadlocks    the answer of get_deadlocks
                    query_store  the answer of get_query_store_regressions
                    collection_logs     {collector: the paged collection log of read_collection_log}, for the window
                    server_config       the answer of get_server_config (the blocked process threshold)
                    query_store_health  the answer of get_query_store_health (the newest snapshot)
                  The last three are the control reads of controls.py. Without them, an empty read cannot count as clean.
                  An entry may hold `log_controls` (the output of lite_to_gate for this server) in place of
                  collection_logs (#276): controls.summary_of reads it, for the same window.
    window_end    required, with window_hours: the window of the reads, which each gate output must have judged
                  (else could_not_check with precondition). Without either, the answer is precondition.
    window_hours  required, whole hours

Output: status, continue, window, findings, nothing_found, could_not_check, not_investigated, max_findings, messages.
    window            {start, end}: the window it checked the gates against, as 2026-12-05T06:00:00Z. Given whenever the
                      window of the input is valid, so that write_report counts a server as healthy only when its gate
                      judged this window. An answer for an input with no valid window has no `window`.
    findings          one for each server and category that has rows, with the data slice of that finding only:
                      {id, kind, server, category, investigate, data, slice_truncated, coverage_complete, coverage_reasons}.
                      `investigate.finding` carries the display_name of the entry, as text or null (blank is null), so that
                      the step runner counts a call made with the display name as a call for the server (#85).
                      coverage_complete is false, with the reasons, when the control shows that Lite did not see the
                      whole window: the finding stays, its rows may be only part of what happened. `investigate` is the body for
                      investigation-step, and `data` is what the number check gets with the tool data of that run.
    nothing_found     {server, category}: the read was empty AND the server passed the gate AND the gate lists the
                      source of that category (category_sources of config.json) with `ok` AND clean-result-control says
                      the control proves that Lite could see the whole window (controls.py).
    could_not_check   {server, category, status, reason}: the read said unavailable, not_collected, precondition or
                      error, or the server did not pass the gate, or the read was empty and no collector of its source
                      ran under the gate (`not_collected`), or the read was empty and the control did not prove coverage
                      (the status word of the check, and `reasons`, its exact list). Never "nothing found".
    not_investigated  the findings that were not chosen, when there are more than max_findings of config.json. Each is listed
                      with its count and slice_truncated, never dropped. chosen_of says which are chosen (#420, #424).
    status            the word of the worst could_not_check entry (precondition, error, unavailable, not_collected),
                      else `ok` with findings, else `empty`. `empty` means every category was checked and held nothing.
    continue          true when there is at least one finding to investigate. It says what was found, not whether the
                      step could do its job: read `status` for that.

Lite's token becomes [hidden], in any letter case, in Lite's text of each read that goes into a reason or into the
findings (#457). That text is Lite's message and a status word that Lite does not use, of the three reads and of the two
control reads, and the messages of a gate that did not pass. mc_common.classify hides the token in a read before the
escapes and the cut. A data page goes whole into findings[].data, and classify runs only the token step on its message,
with no escapes and no cut. A message there that is not text becomes "the message is not text", and a null one stays. The
command line reads the token with the runner's token command, as read_collection_log reads it, for at most
mc_common.TOKEN_SECONDS. A token command that fails never stops the step, but the step then shows none of that text: each
part of it becomes mc_common.NOT_SHOWN. The status words stay, and one more message says that the token could not be read.
"""
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "step-runner" / "agents"))
import mc_common as mc  # noqa: E402
import controls  # noqa: E402
import claude_cli  # noqa: E402
from check_input import step_output  # noqa: E402
import step_records  # noqa: E402

# Order of the categories, and of the findings of one server in the output.
CATEGORIES = (
    # input key, kind of investigation-step, list in Lite's answer, Lite tool, what the rows are
    ("deadlocks", "deadlock", "deadlocks", "get_deadlocks", "deadlocks"),
    ("blocking", "blocking", "reports", "get_blocked_process_reports", "blocked process reports"),
    ("query_store", "cpu_regression", "regressions", "get_query_store_regressions", "Query Store regressions"),
)
# Order of the kinds within one round of chosen_of. A CPU regression is first, because only it can lead to a tested fix.
CHOICE_ORDER = ("cpu_regression", "deadlock", "blocking")


def slug(name, taken):
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "server"
    candidate, n = base, 1
    while candidate in taken:
        n += 1
        candidate = f"{base}-{n}"
    taken.add(candidate)
    return candidate


def gate_messages_of(gate):
    """The messages of a gate as a list of text. A gate with no `messages` has none. A `messages` that is not a list of text (null, a
    string, a number, a bool, an object, a list that holds a non-string) is one line, "the gate's messages could not be read", so a string
    is never cut into letters, and a number or an object never stops the step that reads it (#550). gate_problem and the report of
    write_report read the messages of a gate through this one function."""
    if "messages" not in gate:
        return []
    given = gate["messages"]
    if isinstance(given, list) and all(isinstance(m, str) for m in given):
        return given
    return ["the gate's messages could not be read"]


def gate_problem(gate, window=None, token=""):
    """None when the server passed the gate, else (status word, reason). A pass is the output of the gate itself: status
    ok, continue true, `result` "collection healthy" and a `sources` list, which only the gate writes. The output of
    lite_to_gate has status ok and continue true too, so it is not a pass. With a window (start, end as datetimes), the
    gate must have judged that window. `token` is Lite's token, which is hidden in the messages of the gate that go into
    the reason (#457), and in the two window times that the reason of another window quotes (#12)."""
    if not isinstance(gate, dict):
        return "precondition", "no gate result was given for this server"
    if gate.get("continue") is True and gate.get("status") == "ok":
        if gate.get("result") != "collection healthy" or not isinstance(gate.get("sources"), list):
            return "precondition", ("this is not the output of the collection health gate (it has no result of "
                                    "collection healthy and a sources list), so it does not show that collection ran")
        if window is not None:
            try:
                judged = (mc.parse_time(gate.get("window_start"), require_offset=True),
                          mc.parse_time(gate.get("window_end"), require_offset=True))
            except ValueError:
                return "precondition", "the gate result has no readable window"
            if judged != window:
                # A window time can read as a time and still hold a digits-only token in its fraction, and write_report copies
                # this reason into the json and the Markdown, so the token is hidden in both times (#12). With the token None
                # (it could not be read) a time that reads stays as given, as write_report's hidden_gate_window keeps it.
                start, end = (w if token is None else mc.hidden_token(w, token)
                              for w in (gate.get("window_start"), gate.get("window_end")))
                return "precondition", f"the gate judged the window {start} to {end}, not the window of the reads"
        return None
    status = gate.get("status") if gate.get("status") in mc.WORST_FIRST else "error"
    # The gate copies the read errors of lite_to_gate into its messages, word for word, and they hold Lite's text. So the
    # token step runs on them too, before the cut (#457), and it hides every match, one inside an escape too (#574).
    notes = mc.hidden_token("; ".join(gate_messages_of(gate)[:3]), token)
    # A message of the gate can hold an escape that lite_to_gate wrote, so the cut at 300 leaves it out whole (#405).
    return status, "collection health gate: could not check" + (f" ({mc.cut_whole_escapes(notes, 300)})" if notes else "")


def source_ok(gate, source):
    """True when the gate lists the source with status ok. The gate proves that a collector ran, so only a source it
    checked can turn an empty read into "nothing found"."""
    sources = gate.get("sources")
    return isinstance(sources, list) and any(
        isinstance(s, dict) and s.get("source") == source and s.get("status") == "ok" for s in sources)


def display_name_clash(servers):
    """True when the display name of an entry is a name of another entry: its server name or its display name, compared as
    same_server compares them (controls.name_key). same_server takes either name of an entry, so with such a display name
    a control answer for one of the two servers would pass as the answer for the other. A display name that is the
    entry's own server name is one server, and a null or blank display name is no name."""
    for i, entry in enumerate(servers):
        key = controls.name_key(entry.get("display_name"))
        if key is not None and any(key in controls.entry_names(other) for j, other in enumerate(servers) if j != i):
            return True
    return False


def server_listed_twice(servers):
    """True when two entries have one server name, compared as same_server compares names (controls.name_key). Two names
    that differ only in spaces at the ends or in a case form that casefold joins, such as ß and ss, are one server to
    same_server, so a control answer for one of them would pass as the answer for the other (field-1, finding 1 on #92)."""
    keys = [controls.name_key(s["server"]) for s in servers]
    return len(set(keys)) != len(keys)


def message_name(server):
    """The server name in a message: text for a reader, escaped and cut to NAME_LIMIT (#378), and written by the rule of the report's
    server names (mc_common.name_text, #621), so that two names that differ only in white space or in an escape's text stay two
    texts. write_report writes each message in one code span, and that joins white space, so the name holds no white space but a
    single space between two other characters, and a cut name has no space before its mark (#650). A name that ends in " (cut)"
    has the space of that ending written as an escape, so it never reads as a cut name. could_not_check keeps the name exact."""
    return mc.name_text(server)


def chosen_of(kinds, limit, day):
    """The positions of the findings to investigate, at most `limit` of them. `kinds` is the kind of each finding, in the order of
    the output. Each round takes the next finding of each kind, in CHOICE_ORDER, so one kind cannot use the whole limit
    while another kind has a finding (#420). Within a kind, the first turn moves by one finding for each `day` (a day number)
    and wraps round, so the limit does not leave out the same servers every night (#424)."""
    turns = []
    for rank, kind in enumerate(CHOICE_ORDER):
        positions = [i for i, k in enumerate(kinds) if k == kind]
        turns.extend(((n - day) % len(positions), rank, i) for n, i in enumerate(positions))
    return {i for _, _, i in sorted(turns)[:limit]}


def run(doc, config, token_reader=None):
    """token_reader takes no argument and gives Lite's token, or raises. The command line passes runner_token. Without one,
    no token is hidden, as for a test that calls run."""
    # The records of a for_each become the shape of today first, and today's shape stays as it is (#170).
    doc = step_records.normalize(doc)
    servers = doc.get("servers")
    if not isinstance(servers, list) or not servers or not all(
            isinstance(s, dict) and isinstance(s.get("server"), str) and s["server"].strip() for s in servers):
        return {"status": "precondition", "continue": False,
                "messages": ["servers must be a list of objects that each have a server name"]}
    if server_listed_twice(servers):
        return {"status": "precondition", "continue": False, "messages": ["a server name is listed twice"]}
    if display_name_clash(servers):
        return {"status": "precondition", "continue": False,
                "messages": ["a display name is the server name or the display name of another server"]}
    max_findings = config["max_findings"]
    if isinstance(max_findings, bool) or not isinstance(max_findings, int) or max_findings < 0:
        return {"status": "precondition", "continue": False,
                "messages": ["max_findings of config.json must be a whole number, 0 or more"]}
    # The window is required. A gate output names no window of the reads, and an empty read carries none, so with no
    # window to compare, a gate that judged one hour would turn six hours of empty reads into "nothing found" and no
    # later step could catch it.
    missing = [f"{key} is required" for key in ("window_end", "window_hours") if key not in doc]
    if missing:
        return {"status": "precondition", "continue": False, "messages": missing}
    try:
        given = mc.window_of(doc)[:2]
    except ValueError as e:
        return {"status": "precondition", "continue": False, "messages": [str(e)]}

    token, token_messages = mc.lite_token(token_reader)
    found, nothing, cannot = [], [], []
    taken = set()
    for entry in servers:
        server, gate = entry["server"], step_output(entry.get("gate"))
        problem = gate_problem(gate, given, token)
        if problem:
            for key, kind, *_ in CATEGORIES:
                cannot.append({"server": server, "category": kind, "status": problem[0], "reason": problem[1]})
            continue
        window = (mc.iso_z(given[0]), mc.iso_z(given[1]))
        for key, kind, list_key, tool, label in CATEGORIES:
            if key not in entry:
                cannot.append({"server": server, "category": kind, "status": "precondition",
                               "reason": f"no {tool} answer was given"})
                continue
            # A message of Lite is cut to 300 characters after its escapes, so the reason never ends in a part of one (#378).
            # Lite's token is hidden in it first (#457).
            word, payload = mc.classify(entry[key], list_key, limit=300, token=token)
            if word == "empty":
                source = config["category_sources"][kind]
                if not source_ok(gate, source):
                    cannot.append({"server": server, "category": kind, "status": "not_collected",
                                   "reason": f"{tool} was empty, but the gate has no ok result for the {source} collector, "
                                             "so nothing shows that this server records it"})
                    continue
                # The gate proves that a collector ran, not that Lite could see the window. Only a control that proves it
                # makes an empty read "nothing found".
                judged = controls.judge(kind, tool, word, [], entry[key], given, entry, config, token=token)
                if judged["word"] is None:
                    nothing.append({"server": server, "category": kind})
                else:
                    cannot.append({"server": server, "category": kind, "status": judged["word"],
                                   "reason": ". ".join(judged["reasons"]), "reasons": judged["reasons"]})
            elif word != "data":
                cannot.append({"server": server, "category": kind, "status": word if word in mc.WORST_FIRST else "error",
                               "reason": f"{tool} answered {word}" + (f": {payload}" if payload else "")})
            else:
                rows = payload[list_key]
                cut = payload.get("truncated") is True
                detail = f"Lite returned {len(rows)} {label} for this server in the window"
                detail += (", and the page was cut at its row limit, so there may be more." if cut else ".")
                # The display name goes into the finding as text or null, so that the step runner takes a call made with it as a
                # call for this server (#85). display_name_clash has refused a display name that is another entry's name.
                shown = entry.get("display_name")
                finding = {"finding": {"id": f"{kind}-{slug(server, set())}", "kind": kind, "server": server,
                                       "display_name": shown if isinstance(shown, str) and shown.strip() else None,
                                       "detail": detail}}
                finding["finding"]["window_start"], finding["finding"]["window_end"] = window
                # A real finding is never dropped. When the control shows that Lite did not see the whole window, the
                # finding says so, because the rows may be only part of what happened.
                judged = controls.judge(kind, tool, word, rows, entry[key], given, entry, config, token=token)
                found.append({"kind": kind, "server": server, "investigate": finding, "data": payload,
                              "slice_truncated": cut, "count": len(rows), "coverage_complete": judged["word"] is None,
                              "coverage_reasons": judged["reasons"]})

    ids = set()
    findings, not_investigated = [], []
    # The day is the UTC date of the window end, never the clock, so a rerun of a night makes the same choice (#424).
    chosen = chosen_of([f["kind"] for f in found], max_findings, given[1].toordinal())
    for i, f in enumerate(found):
        fid = f["investigate"]["finding"]["id"]
        n = 1
        while fid in ids:  # two servers whose names differ only in punctuation
            n += 1
            fid = f"{f['investigate']['finding']['id']}-{n}"
        ids.add(fid)
        f["investigate"]["finding"]["id"] = fid
        item = {"id": fid, "kind": f["kind"], "server": f["server"], "category": f["kind"],
                "investigate": f["investigate"], "data": f["data"], "slice_truncated": f["slice_truncated"],
                "coverage_complete": f["coverage_complete"], "coverage_reasons": f["coverage_reasons"]}
        if i in chosen:
            findings.append(item)
        else:
            not_investigated.append({"id": fid, "kind": f["kind"], "server": f["server"], "category": f["kind"],
                                     "count": f["count"], "slice_truncated": f["slice_truncated"],
                                     "coverage_complete": f["coverage_complete"], "coverage_reasons": f["coverage_reasons"],
                                     "reason": f"over the limit of {max_findings} findings"})

    status = mc.worst([c["status"] for c in cannot]) or ("ok" if findings else "empty")
    messages = [f"{message_name(c['server'])} {c['category']}: could not check. {c['reason']}" for c in cannot]
    if not_investigated:
        messages.append(f"{len(not_investigated)} finding(s) were not investigated: over the limit of {max_findings}")
    messages.extend(token_messages)
    return {"status": status, "continue": bool(findings),
            "window": {"start": mc.iso_z(given[0]), "end": mc.iso_z(given[1])}, "findings": findings, "nothing_found": nothing,
            "could_not_check": cannot, "not_investigated": not_investigated, "max_findings": max_findings,
            "messages": messages}


def runner_token():
    """Lite's token, from the token command of the runner config, read by the runner's own reader as read_collection_log
    reads it, for at most mc_common.TOKEN_SECONDS (#457). A config file that STEP_RUNNER_CONFIG names and that is not there
    raises ConfigFileMissing, which mc_common.lite_token would show as "another error" (it names built-in classes only), so it
    is raised again as a RuntimeError with its own line (#687). That line holds the path and no token. The step still goes on."""
    try:
        config = claude_cli.load_config()
    except claude_cli.ConfigFileMissing as e:
        raise RuntimeError(str(e)) from None
    return claude_cli.read_token(config, timeout=mc.TOKEN_SECONDS)


if __name__ == "__main__":
    sys.exit(mc.main(lambda doc, config: run(doc, config, token_reader=runner_token)))
