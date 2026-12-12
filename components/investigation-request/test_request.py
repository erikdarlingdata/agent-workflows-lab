"""Tests for request.py. Run: python components/investigation-request/test_request.py

Three kinds of test:

1. Every case in cases/ gives the result that the case expects.
2. Checks of the cut, which build briefs in code because a brief over the limit is too long for a case file: the limit is in
   bytes, the cut is the longest one that fits, the page is the same cut as the detail text, and the default is 8192.
3. Planted defects, one at a time. Each one is a rule that is easy to get wrong in a step like this one. The test fails if a
   planted defect passes every check, because checks that pass a broken step prove nothing.
"""
import copy
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

sys.dont_write_bytecode = True  # keep __pycache__ out of the component folder

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import request  # noqa: E402

CASES_DIR = os.path.join(HERE, "cases")
REQUEST = os.path.join(HERE, "request.py")

# The fewest cases the folder holds. A wrong path or a lost file would make the case test run nothing and pass, so the count
# is checked too.
MIN_CASES = 68

PLANTED_DEFECTS = 56

LIMIT = 8192  # the default of the contract, written here so that a change of the default fails a check


def load_cases():
    cases = []
    for name in sorted(os.listdir(CASES_DIR)):
        if name.endswith(".json"):
            with open(os.path.join(CASES_DIR, name), encoding="utf-8") as handle:
                cases.append((name, json.load(handle)))
    return cases


CASES = load_cases()


def case_text(case):
    """The text that the step reads for a case: the raw text, or the input as JSON."""
    if "input_text" in case:
        return case["input_text"]
    return json.dumps(case["input"])


def compact(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def case_problems(case, output):
    """One line for each way that an output differs from what its case expects."""
    step, expect = case["step"], case["expect"]
    problems = []
    if output.get("status") != expect["status"]:
        problems.append(f"status is {output.get('status')!r}, expected {expect['status']!r}: {output.get('reasons')!r}")
    if output.get("status") not in ("ok", "empty", "unavailable", "not_collected", "precondition", "error"):
        problems.append(f"status {output.get('status')!r} is not one of the runner's six words")
    # R1 of #126: continue is true only for ok, and every stop has an outcome.
    if output.get("continue") is not (output.get("status") == "ok"):
        problems.append(f"continue is {output.get('continue')!r} with status {output.get('status')!r}")
    if (output.get("outcome") is None) != (output.get("status") == "ok"):
        problems.append(f"outcome is {output.get('outcome')!r} with status {output.get('status')!r}")
    for key in ("outcome", "lite_status"):
        if key in expect and output.get(key) != expect[key]:
            problems.append(f"{key} is {output.get(key)!r}, expected {expect[key]!r}")
    reasons = output.get("reasons")
    if not isinstance(reasons, list) or not reasons or not all(isinstance(line, str) and line for line in reasons):
        problems.append(f"reasons is {reasons!r}, expected a list of lines")
        reasons = []
    for part in expect.get("reasons_contain", []):
        if not any(part in line for line in reasons):
            problems.append(f"no reason holds {part!r}: {reasons!r}")

    if step == "pick":
        picked = output.get("request")
        if output.get("status") == "ok":
            if not isinstance(picked, dict):
                problems.append("status is ok and request is not an object")
        elif picked is not None:
            problems.append(f"request is {picked!r} with status {output.get('status')!r}")
        if "request_id" in expect:
            got = picked.get("request_id") if isinstance(picked, dict) else None
            if got != expect["request_id"]:
                problems.append(f"request_id is {got!r}, expected {expect['request_id']!r}")
        # The picked row is passed through as Lite wrote it, whatever fields it has.
        if "request" in expect and picked != expect["request"]:
            problems.append(f"request is {picked!r}, expected {expect['request']!r}")
        return problems

    finding, page = output.get("finding"), output.get("page")
    if output.get("status") != "ok":
        if finding is not None or page is not None or output.get("check_finding") is not None:
            problems.append(f"finding, page or check_finding is set with status {output.get('status')!r}")
        if output.get("cut") is not False:
            problems.append(f"cut is {output.get('cut')!r} with no finding")
        return problems
    inner = finding.get("finding") if isinstance(finding, dict) else None
    if not isinstance(inner, dict) or not isinstance(page, dict):
        return problems + ["status is ok and finding or page is not an object"]
    if inner.get("source") != "alert":
        problems.append(f"finding.source is {inner.get('source')!r}, expected 'alert'")
    # GW32: the record that morning-check-check-input takes as `finding`: the server, the page as data, and the input of the
    # investigation as `investigate`. check-input reads `investigate`, so a record without it is a different input.
    # The data is the page, except that no string under the context of an alert is data (a case may say what that context is).
    want_data = page
    if "check_context" in expect:
        want_data = {**page, "alerts": [{**page["alerts"][0], "context": expect["check_context"]}] + page["alerts"][1:]}
    want_record = {"server": inner.get("server"), "data": want_data, "investigate": finding}
    if output.get("check_finding") != want_record:
        problems.append(f"check_finding is {output.get('check_finding')!r}, expected {want_record!r}")
    for key, value in expect.get("finding", {}).items():
        if inner.get(key) != value:
            problems.append(f"finding.{key} is {inner.get(key)!r}, expected {value!r}")
    try:
        if json.loads(inner["detail"]) != page:
            problems.append("the detail text of the finding is not the page")
    except (KeyError, ValueError, TypeError):
        problems.append("the detail text of the finding is not JSON")
    for key in ("window_start", "window_end"):
        if output.get(key) != inner.get(key):
            problems.append(f"{key} of the output is {output.get(key)!r}, the finding has {inner.get(key)!r}")
    if "page_keys" in expect and sorted(page) != expect["page_keys"]:
        problems.append(f"page keys are {sorted(page)!r}, expected {expect['page_keys']!r}")
    if "cut" in expect and output.get("cut") is not expect["cut"]:
        problems.append(f"cut is {output.get('cut')!r}, expected {expect['cut']!r}")
    if "omitted" in expect and output.get("omitted") != expect["omitted"]:
        problems.append(f"omitted is {output.get('omitted')!r}, expected {expect['omitted']!r}")
    everything = json.dumps(output, ensure_ascii=False)
    for text in expect.get("absent_text", []):
        if text in everything:
            problems.append(f"{text!r} is in the output")
    return problems


def run_case(name, case):
    return case_problems(case, request.run(case["step"], case_text(case)))


def cases_problems():
    problems = []
    for name, case in CASES:
        problems += [f"{name}: {line}" for line in run_case(name, case)]
    return problems


# --- Briefs built in code, for the cut ---------------------------------------------------------------------------------

def make_brief(alerts=0, findings=0, hints=0, pad=300, text="x"):
    """A brief with items of a known size. Each item carries its position, so a kept list can be compared with a prefix."""
    return {
        "brief_format": 1,
        "composed_at": "2026-01-15T10:20:30.1234567Z",
        "request": {"id": "f0000000-0000-0000-0000-000000000001", "server": "test-server-1", "family": "blocking",
                    "first_metric": "Blocking Detected", "alert_count": alerts},
        "alerts": [{"n": n, "metric": "Blocking Detected", "detail_text": text * pad} for n in range(alerts)],
        "findings": [{"n": n, "headline": "finding", "story": text * pad} for n in range(findings)],
        "hints": [{"n": n, "hint": text * pad} for n in range(hints)],
        # Dropped whatever the size, so these make a cut that kept them show.
        "earlier_reports": [{"root_cause": text * pad}],
        "notes": [{"text": text * pad}],
        "environment_profile": [{"text": text * pad}],
    }


def claim_of(brief, status="claimed"):
    return {"status": status, "request_id": brief["request"]["id"], "claim_id": "d0000000-0000-0000-0000-000000000001", "brief": brief}


def to_finding_output(brief, limit=None):
    doc = {"claim": claim_of(brief)}
    if limit is not None:
        doc["max_brief_bytes"] = limit
    return request.run("to-finding", json.dumps(doc, ensure_ascii=False))


def size_of_page(page):
    return len(compact(page).encode("utf-8"))


def cut_problems():
    """The limit is in bytes, the cut is the longest one that fits, and the page is the cut that the detail text holds."""
    problems = []

    def check(label, output, brief, limit):
        if output.get("status") != "ok":
            problems.append(f"{label}: status is {output.get('status')!r}: {output.get('reasons')!r}")
            return None
        page = output["page"]
        detail = output["finding"]["finding"]["detail"]
        if json.loads(detail) != page:
            problems.append(f"{label}: the detail text is not the page")
        if len(detail.encode("utf-8")) > limit:
            problems.append(f"{label}: the detail text is {len(detail.encode('utf-8'))} bytes, over {limit}")
        if size_of_page(page) > limit:
            problems.append(f"{label}: the page is {size_of_page(page)} bytes, over {limit}")
        if set(page) - {"request", "alerts", "findings", "hints"}:
            problems.append(f"{label}: the page has {sorted(set(page))!r}")
        if page.get("request") != brief["request"]:
            problems.append(f"{label}: the request of the page is not the request of the brief")
        omitted = {}
        for name in ("alerts", "findings", "hints"):
            kept = page.get(name, [])
            if kept != brief[name][:len(kept)]:
                problems.append(f"{label}: {name} kept are not the first items of the brief")
            if len(brief[name]) != len(kept):
                omitted[name] = len(brief[name]) - len(kept)
        if output.get("omitted") != omitted:
            problems.append(f"{label}: omitted is {output.get('omitted')!r}, expected {omitted!r}")
        if output.get("cut") is not bool(omitted):
            problems.append(f"{label}: cut is {output.get('cut')!r} with omitted {omitted!r}")
        # The order of the cut: hints go first, then findings, and the alerts last.
        if "findings" in omitted and page.get("hints"):
            problems.append(f"{label}: findings were dropped while hints were kept")
        if "alerts" in omitted and (page.get("hints") or page.get("findings")):
            problems.append(f"{label}: alerts were dropped while hints or findings were kept")
        # The longest cut that fits: the item dropped last, put back, goes over the limit.
        for name in ("alerts", "findings", "hints"):
            if name in omitted:
                kept = page.get(name, [])
                bigger = dict(page)
                bigger[name] = brief[name][:len(kept) + 1]
                if size_of_page(bigger) <= limit:
                    problems.append(f"{label}: one more of {name} fits in {limit} bytes, so the cut is too deep")
                break
        return page

    # The default limit, over a brief of about 16 KB. Every list is cut, in the order of the contract.
    brief = make_brief(alerts=30, findings=2, hints=3)
    page = check("default limit", to_finding_output(brief), brief, LIMIT)
    if page is not None and (page.get("hints") or page.get("findings")):
        problems.append("default limit: the hints and findings were not dropped before the alerts")
    if page is not None and not page.get("alerts"):
        problems.append("default limit: no alert is left")

    # A cut inside the hints leaves the findings and the alerts whole.
    brief = make_brief(alerts=2, findings=2, hints=8, pad=500)
    page = check("hints only", to_finding_output(brief, 3000), brief, 3000)
    if page is not None and (len(page.get("findings", [])) != 2 or len(page.get("alerts", [])) != 2 or len(page.get("hints", [])) == 8):
        problems.append("hints only: the cut was not inside the hints")

    # A brief that fits is not cut, and its flag says so.
    brief = make_brief(alerts=2, findings=1, hints=1, pad=100)
    output = to_finding_output(brief)
    check("fits", output, brief, LIMIT)
    if output.get("cut") is not False or output.get("omitted") != {}:
        problems.append(f"fits: cut is {output.get('cut')!r}, omitted is {output.get('omitted')!r}")

    # The edge: a limit equal to the size does not cut, and one byte less does.
    brief = make_brief(alerts=3, pad=50)
    exact = size_of_page({name: brief[name] for name in ("request", "alerts", "findings", "hints")})
    output = to_finding_output(brief, exact)
    if output.get("cut") is not False:
        problems.append(f"a limit of {exact} bytes, the size of the brief, cut it")
    output = to_finding_output(brief, exact - 1)
    check("one byte under", output, brief, exact - 1)
    if output.get("omitted") != {"alerts": 1}:
        problems.append(f"one byte under: omitted is {output.get('omitted')!r}, expected one alert")

    # The limit counts bytes. Each of these characters is two bytes in UTF-8, so a limit of the character count is too low
    # for the bytes and the cut has to happen.
    brief = make_brief(alerts=3, pad=200, text="é")
    full = {name: brief[name] for name in ("request", "alerts", "findings", "hints")}
    characters = len(compact(full))
    if size_of_page(full) <= characters:
        problems.append("the multi-byte fixture is not longer in bytes than in characters")
    output = to_finding_output(brief, characters)
    check("bytes, not characters", output, brief, characters)
    if output.get("cut") is not True:
        problems.append("bytes, not characters: a limit of the character count did not cut a brief longer in bytes")

    # The default is 8192: a brief that is 8200 bytes is cut, and one that is 8192 is not.
    brief = make_brief(alerts=1, pad=1)
    base = size_of_page({name: brief[name] for name in ("request", "alerts", "findings", "hints")})
    brief["alerts"][0]["detail_text"] = "x" * (1 + LIMIT - base)
    output = to_finding_output(brief)
    if output.get("cut") is not False:
        problems.append("a brief of exactly 8192 bytes was cut at the default limit")
    brief["alerts"][0]["detail_text"] += "x"
    output = to_finding_output(brief)
    if output.get("status") != "precondition":
        # One alert of 8193 bytes, with the request, cannot be cut by item: the alert goes, and the request fits.
        if output.get("omitted") != {"alerts": 1}:
            problems.append(f"a brief of 8193 bytes: omitted is {output.get('omitted')!r}, expected one alert")
    else:
        problems.append("a brief of 8193 bytes with a small request gave a precondition")

    # The input is not changed by the step.
    doc = {"claim": claim_of(make_brief(alerts=30, findings=2, hints=3))}
    before = copy.deepcopy(doc)
    request.to_finding(doc)
    if doc != before:
        problems.append("to_finding changed its input")
    return problems


def checked_page_problems():
    """A page whose alerts are not a list reaches checked_page only when the caller gives it one (to_finding refuses a brief with
    such a list), and it comes back as it was: no alert to read, and no error."""
    problems = []
    for page in ({"request": {}}, *({"request": {}, "alerts": alerts} for alerts in (None, "an alert", {"context": ["a 4242"]}, 7))):
        try:
            got = request.checked_page(page)
        except Exception as error:  # a planted defect may raise anything
            problems.append(f"checked_page of {page!r} raised {error!r}")
            continue
        if got != page:
            problems.append(f"checked_page of {page!r} gave {got!r}")
    return problems


def all_problems():
    return cases_problems() + cut_problems() + checked_page_problems()


# --- Planted defects ---------------------------------------------------------------------------------------------------

ORIGINAL_WINDOW_START_TEXT = request.window_start_text
ORIGINAL_WITHOUT_STRINGS = request.without_strings
ORIGINAL = {name: getattr(request, name) for name in ("pick", "to_finding", "parse_time", "cut_brief", "read_families")}


def sorted_by(key, reverse=False):
    return lambda candidates: sorted(candidates, key=key, reverse=reverse)


def pick_with_list_status(replacement):
    def plant(doc):
        answers = doc.get("lists")
        if isinstance(answers, list) and any(isinstance(a, dict) and a.get("status") not in ("ok", "empty") for a in answers):
            return replacement(doc)
        return ORIGINAL["pick"](doc)
    return plant


def pick_reading_rows_whatever_the_status(doc):
    answers = doc.get("lists")
    if isinstance(answers, list):
        doc = dict(doc, lists=[dict(a, status="ok") if isinstance(a, dict) and "requests" in a else a for a in answers])
    return ORIGINAL["pick"](doc)


def pick_forgetting_truncated(doc):
    answers = doc.get("lists")
    if isinstance(answers, list):
        doc = dict(doc, lists=[{k: v for k, v in a.items() if k != "truncated"} if isinstance(a, dict) else a for a in answers])
    return ORIGINAL["pick"](doc)


def pick_reading_only_the_first_list(doc):
    answers = doc.get("lists")
    if isinstance(answers, list):
        doc = dict(doc, lists=answers[:1])
    return ORIGINAL["pick"](doc)


def pick_with_empty_as_precondition(doc):
    output = ORIGINAL["pick"](doc)
    if output["status"] == "empty":
        output["status"] = "precondition"
    return output


def to_finding_with_refusal_as_precondition(doc):
    claim = doc.get("claim")
    if isinstance(claim, dict) and isinstance(claim.get("status"), str) and claim["status"] != "claimed":
        return request.result("precondition", ["refused"], False, "bad_input", **request.empty_fields("to-finding"))
    return ORIGINAL["to_finding"](doc)


def parse_time_without_microseconds(value, where):
    return ORIGINAL["parse_time"](value, where).replace(microsecond=0)


def parse_time_missing_is_year_2000(value, where):
    if value is None:
        return datetime(2000, 1, 1, tzinfo=timezone.utc)
    return ORIGINAL["parse_time"](value, where)


def parse_time_without_offset_is_utc(value, where):
    if isinstance(value, str) and not value.endswith("Z") and "+" not in value[10:] and "-" not in value[10:]:
        value += "Z"
    return ORIGINAL["parse_time"](value, where)


def check_fields_missing_only(doc, required, optional=()):
    if not isinstance(doc, dict):
        raise request.InputProblem("the input must be a JSON object")
    missing = [f"{key} is missing" for key in required if key not in doc]
    if missing:
        raise request.InputProblem("; ".join(missing))


def read_families_empty_ok(value):
    return value if value == [] else ORIGINAL["read_families"](value)


def cut_brief_by_deny_list(brief, limit):
    kept = {key: value for key, value in brief.items() if key not in ("earlier_reports", "notes", "environment_profile")}
    return kept, {}


def cut_brief_never_cuts(brief, limit):
    return {name: brief[name] for name in request.KEPT_SECTIONS if name in brief}, {}


def cut_brief_sending_the_request_alone(brief, limit):
    try:
        return ORIGINAL["cut_brief"](brief, limit)
    except request.InputProblem:
        return {"request": brief["request"]}, {}


def window_start_with_an_unpadded_year(start):
    text = ORIGINAL_WINDOW_START_TEXT(start)
    return str(int(text[:4])) + text[4:]


def to_finding_with(change):
    def plant(doc):
        output = ORIGINAL["to_finding"](doc)
        if output["status"] == "ok":
            change(output, doc["claim"]["brief"])
        return output
    return plant


def uncut(brief):
    return {name: brief[name] for name in request.KEPT_SECTIONS if name in brief}


def to_finding_for_any_status(doc):
    claim = doc.get("claim")
    if isinstance(claim, dict) and "brief" in claim:
        doc = dict(doc, claim=dict(claim, status="claimed"))
    return ORIGINAL["to_finding"](doc)


def to_finding_with_lists_forced(doc):
    claim = doc.get("claim")
    if isinstance(claim, dict) and isinstance(claim.get("brief"), dict) and isinstance(claim["brief"].get("alerts"), dict):
        brief = dict(claim["brief"], alerts=[])
        doc = dict(doc, claim=dict(claim, brief=brief))
    return ORIGINAL["to_finding"](doc)


def to_finding_with_limit_as_text(doc):
    if isinstance(doc.get("max_brief_bytes"), str):
        doc = dict(doc, max_brief_bytes=int(doc["max_brief_bytes"]))
    return ORIGINAL["to_finding"](doc)


def set_value(key, value):
    def change(output, brief):
        output["finding"]["finding"][key] = value
    return change


def set_window_end_to_the_second(output, brief):
    output["finding"]["finding"]["window_end"] = output["window_end"] = output["window_end"].split(".")[0] + "Z"


def page_is_uncut(output, brief):
    output["page"] = uncut(brief)


def detail_is_uncut(output, brief):
    output["finding"]["finding"]["detail"] = compact(uncut(brief))


def cut_flag_is_false(output, brief):
    output["cut"] = False


def without_strings_keeping_a_bare_string(value, labelled=False):
    return value if isinstance(value, str) else ORIGINAL_WITHOUT_STRINGS(value, labelled)


def label_kind_without_strip(key):
    """label_kind as it was before the spaces around a label were cut (round 2 of PR 363)."""
    if not isinstance(key, str):
        return None
    label = key.lower()
    return "figure" if label in request.FIGURE_LABELS else "bar" if label in request.BAR_LABELS else "name" if label in request.NAME_LABELS else None


def checked_page_without_the_guard(page):
    return {**page, "alerts": [{**alert, "context": request.without_strings(alert["context"], True)} if isinstance(alert, dict) and "context" in alert
                               else alert for alert in page.get("alerts")]}


DEFECTS = [
    ("the newest open request is picked", "oldest_first", sorted_by(lambda item: (item[0], item[1]), reverse=True)),
    ("the first row of the list is picked", "oldest_first", lambda candidates: list(candidates)),
    ("the requests are ordered by the text of opened_at", "oldest_first", sorted_by(lambda item: item[2]["opened_at"])),
    ("a tie of opening times goes to the first row of the list", "oldest_first", sorted_by(lambda item: item[0])),
    ("the fraction of a second is ignored", "parse_time", parse_time_without_microseconds),
    ("a time with no UTC offset reads as UTC", "parse_time", parse_time_without_offset_is_utc),
    ("a missing time reads as the start of 2000", "parse_time", parse_time_missing_is_year_2000),
    ("a request of any state is picked", "is_open", lambda row: True),
    ("a request of any family is picked", "in_families", lambda row, families: True),
    ("a list answer that is not ok reads as an empty queue", "pick",
     pick_with_list_status(lambda doc: request.result("empty", ["no request"], False, "no_request", request=None))),
    ("only the first list answer is read", "pick", pick_reading_only_the_first_list),
    ("the rows beside a list status that is not ok are read", "pick", pick_reading_rows_whatever_the_status),
    ("an empty queue stops with precondition", "pick", pick_with_empty_as_precondition),
    ("a family that Lite does not have is accepted", "read_families", lambda value: value),
    ("an empty list of families is accepted", "read_families", read_families_empty_ok),
    ("a truncated list is not mentioned", "pick", pick_forgetting_truncated),
    ("a name check that accepts anything", "is_name", lambda value: True),
    ("NaN is read", "refuse_constant", lambda name: 0),
    ("a field that the step does not read is accepted", "check_fields", check_fields_missing_only),
    ("earlier_reports are kept", "KEPT_SECTIONS", request.KEPT_SECTIONS + ("earlier_reports",)),
    ("notes are kept", "KEPT_SECTIONS", request.KEPT_SECTIONS + ("notes",)),
    ("environment_profile is kept", "KEPT_SECTIONS", request.KEPT_SECTIONS + ("environment_profile",)),
    ("every section but the three is kept", "cut_brief", cut_brief_by_deny_list),
    ("the brief is never cut", "cut_brief", cut_brief_never_cuts),
    ("the cut flag stays false", "to_finding", to_finding_with(cut_flag_is_false)),
    ("the alerts are dropped before the hints", "CUT_ORDER", ("alerts", "findings", "hints")),
    ("the findings are dropped before the hints", "CUT_ORDER", ("findings", "hints", "alerts")),
    ("the limit counts characters", "size_of", lambda value: len(request.compact(value))),
    ("the limit is one byte too high", "size_of", lambda value: len(request.compact(value).encode("utf-8")) + 1),
    ("the limit is one byte too low", "size_of", lambda value: len(request.compact(value).encode("utf-8")) - 1),
    ("the default limit is 8000 bytes", "DEFAULT_MAX_BRIEF_BYTES", 8000),
    ("the default limit is 9000 bytes", "DEFAULT_MAX_BRIEF_BYTES", 9000),
    ("a limit given as text is read", "to_finding", to_finding_with_limit_as_text),
    ("a brief whose request does not fit is sent with the request alone", "cut_brief", cut_brief_sending_the_request_alone),
    ("the kind is always blocking", "finding_kind", lambda request_: "blocking"),
    ("the kind is deadlock for every metric", "finding_kind", lambda request_: "deadlock"),
    ("the window is 24 hours", "WINDOW_HOURS", 24),
    ("a year below 1000 is written with no leading zeros", "window_start_text", window_start_with_an_unpadded_year),
    ("the source of the finding is not alert", "to_finding", to_finding_with(set_value("source", "morning-check"))),
    ("the page is the brief before the cut", "to_finding", to_finding_with(page_is_uncut)),
    ("the detail text is the brief before the cut", "to_finding", to_finding_with(detail_is_uncut)),
    ("an answer that is not claimed gives a finding", "to_finding", to_finding_for_any_status),
    ("a refused claim is a precondition", "to_finding", to_finding_with_refusal_as_precondition),
    ("the window end is cut to the second", "to_finding", to_finding_with(set_window_end_to_the_second)),
    ("a kept section that is not a list is accepted", "to_finding", to_finding_with_lists_forced),
    ("the strings under the context of an alert are data for the number check", "checked_page", lambda page: page),
    ("no figure of the context of an alert is data", "FIGURE_LABELS", frozenset()),
    ("a figure label keeps any string", "FIGURE_VALUE", re.compile(r"(?s).*")),
    ("the single-snapshot bar is null", "BAR_LABELS", frozenset()),
    ("the single-snapshot bar keeps any string", "BAR_VALUE", re.compile(r"(?s).*")),
    # Round 1 of PR 375, Low: two shapes of the value rule that every case let through before.
    ("the single-snapshot bar ends with a dollar sign, which stops before a trailing newline", "BAR_VALUE",
     re.compile(r"[0-9]{1,15}s \([0-9]{1,3}" + chr(0xD7) + r" threshold; below it, [0-9]{1,3} consecutive collections\)$", re.ASCII)),
    ("the single-snapshot bar takes any three characters for the multiplier", "BAR_VALUE",
     re.compile(r"[0-9]{1,15}s \(.{1,3}" + chr(0xD7) + r" threshold; below it, [0-9]{1,3} consecutive collections\)\Z", re.ASCII)),
    ("the name labels of the context of an alert are null and not listed as names", "NAME_LABELS", frozenset()),
    ("a label is read with the spaces around it", "label_kind", label_kind_without_strip),
    ("a context that is a string is kept", "without_strings", without_strings_keeping_a_bare_string),
    ("a page whose alerts are not a list is walked", "checked_page", checked_page_without_the_guard),
]


class CaseTests(unittest.TestCase):
    def test_the_cases_folder_holds_every_case(self):
        self.assertGreaterEqual(len(CASES), MIN_CASES, [name for name, _ in CASES])

    def test_every_case_gives_its_expected_result(self):
        for name, case in CASES:
            with self.subTest(case=name):
                self.assertEqual(run_case(name, case), [])

    def test_every_case_names_a_step_and_an_expectation(self):
        for name, case in CASES:
            with self.subTest(case=name):
                self.assertIn(case["step"], request.STEP_NAMES)
                self.assertIn("status", case["expect"])
                self.assertTrue(case["description"])

    def test_both_steps_have_cases_for_each_status_word(self):
        seen = {(case["step"], case["expect"]["status"]) for _, case in CASES}
        for step in request.STEP_NAMES:
            for status in ("ok", "empty", "precondition"):
                self.assertIn((step, status), seen)

    def test_the_cut_holds(self):
        self.assertEqual(cut_problems(), [])

    def test_a_crash_inside_a_step_gives_status_error(self):
        for step, text in (("pick", '{"list": {"status": "empty"}, "families": ["blocking"]}'), ("to-finding", '{"claim": {}}')):
            with self.subTest(step=step):
                target = "pick" if step == "pick" else "to_finding"
                with mock.patch.object(request, target, side_effect=RuntimeError("planted crash")):
                    output = request.run(step, text)
                self.assertEqual(output["status"], "error")
                self.assertIn("planted crash", output["reasons"][0])


class PlantedDefectTests(unittest.TestCase):
    def test_the_number_of_planted_defects(self):
        self.assertEqual(len(DEFECTS), PLANTED_DEFECTS)

    def test_the_checks_find_nothing_without_a_defect(self):
        # The control for the next test: checks that always find a problem would catch every defect.
        self.assertEqual(all_problems(), [])

    def test_each_planted_defect_fails_a_check(self):
        for description, target, replacement in DEFECTS:
            with self.subTest(defect=description):
                self.assertTrue(hasattr(request, target), target)
                with mock.patch.object(request, target, replacement):
                    found = all_problems()
                self.assertTrue(found, f"the planted defect '{description}' passed every check")


class CommandLineTests(unittest.TestCase):
    def run_step(self, *args, stdin=b""):
        result = subprocess.run([sys.executable, REQUEST, *args], input=stdin, capture_output=True)
        return result.returncode, json.loads(result.stdout.decode("utf-8"))

    def case(self, name):
        return dict(CASES)[name]

    def test_a_pick_exits_0_and_names_the_request(self):
        code, output = self.run_step("pick", stdin=case_text(self.case("pick-oldest-of-three.json")).encode("utf-8"))
        self.assertEqual((code, output["status"]), (0, "ok"))
        self.assertEqual(output["request"]["request_id"], "a1000000-0000-0000-0000-000000000001")

    def test_an_empty_queue_exits_0(self):
        code, output = self.run_step("pick", stdin=case_text(self.case("pick-empty-list.json")).encode("utf-8"))
        self.assertEqual((code, output["status"], output["request"]), (0, "empty", None))

    def test_a_list_that_was_not_read_exits_1(self):
        code, output = self.run_step("pick", stdin=case_text(self.case("pick-error-list-is-not-empty.json")).encode("utf-8"))
        self.assertEqual((code, output["status"], output["outcome"]), (1, "error", "could_not_list"))

    def test_a_claim_gives_a_finding_and_exits_0(self):
        code, output = self.run_step("to-finding", stdin=case_text(self.case("to-finding-blocking.json")).encode("utf-8"))
        self.assertEqual((code, output["status"], output["finding"]["finding"]["kind"]), (0, "ok", "blocking"))

    def test_a_claim_that_is_not_claimed_exits_0_with_no_finding(self):
        code, output = self.run_step("to-finding", stdin=case_text(self.case("claim-already-claimed-gives-no-finding.json")).encode("utf-8"))
        self.assertEqual((code, output["status"], output["finding"]), (0, "empty", None))

    def test_text_that_is_not_json_stops_with_json_output(self):
        for step in request.STEP_NAMES:
            with self.subTest(step=step):
                code, output = self.run_step(step, stdin=b"this is not json")
                self.assertEqual((code, output["status"]), (1, "precondition"))

    def test_a_step_name_that_is_not_known_stops(self):
        code, output = self.run_step("claim", stdin=b"{}")
        self.assertEqual((code, output["status"]), (1, "precondition"))
        code, output = self.run_step(stdin=b"{}")
        self.assertEqual((code, output["status"]), (1, "precondition"))

    def test_a_missing_input_file_stops(self):
        with tempfile.TemporaryDirectory() as folder:
            code, output = self.run_step("pick", os.path.join(folder, "missing.json"))
        self.assertEqual((code, output["status"]), (1, "precondition"))

    def test_a_utf16_file_from_powershell_is_read(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "list.json")
            with open(path, "w", encoding="utf-16", newline="\r\n") as handle:
                handle.write(json.dumps(self.case("pick-oldest-of-three.json")["input"], indent=2))
            code, output = self.run_step("pick", path)
        self.assertEqual((code, output["status"]), (0, "ok"))

    def test_an_input_file_with_a_byte_order_mark_is_read(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "claim.json")
            with open(path, "wb") as handle:
                handle.write(b"\xef\xbb\xbf" + case_text(self.case("to-finding-deadlock.json")).encode("utf-8"))
            code, output = self.run_step("to-finding", path)
        self.assertEqual((code, output["status"], output["finding"]["finding"]["kind"]), (0, "ok", "deadlock"))

if __name__ == "__main__":
    unittest.main()
