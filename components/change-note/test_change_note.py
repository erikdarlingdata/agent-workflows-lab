"""Tests for change_note.py. Run: python components/change-note/test_change_note.py

Four kinds of test:

1. Each case in cases.json holds an input and what the note must say: its first lines, the lines it must hold, the text
   it must not hold, and whether the agent's text was kept. A case with a `base` starts from another case and edits it.
   All of it is made-up lab data.
2. The rules that every note follows, whatever the input: the scope line is the second line and the verdict line the
   third, the verdict line is the verdict of the input, the agent's text is in the note only when the number check passed,
   a proposed fix only with kept text, CPU is named, and the markdown and the data say the same.
3. Planted defects, one at a time. Each one breaks one rule of the step, and the case named beside it must fail under it.
   A planted defect that its case does not catch fails the test.
4. The command line: exit codes, bad JSON, a deep nest, a UTF-16 file and a crash.
"""
import contextlib
import copy
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.dont_write_bytecode = True  # keep __pycache__ out of the component folders

import change_note  # noqa: E402

SCRIPT = os.path.join(HERE, "change_note.py")
CASES_PATH = os.path.join(HERE, "cases.json")

# The number of cases. A wrong path or a lost case would make the case test run nothing and pass, so the count is pinned.
CASE_COUNT = 64

with open(CASES_PATH, encoding="utf-8") as handle:
    RAW = {name: case for name, case in json.load(handle).items() if not name.startswith("_")}


def apply_edit(document, path, value):
    parts = path.split(".")
    node = document
    for part in parts[:-1]:
        node = node[int(part)] if isinstance(node, list) else node[part]
    last = parts[-1]
    key = int(last) if isinstance(node, list) else last
    if value == {"$delete": True}:
        if isinstance(node, list):
            node.pop(key)
        else:
            del node[key]
    else:
        node[key] = value


def resolve(name):
    case = RAW[name]
    if "input" in case:
        return copy.deepcopy(case["input"])
    document = resolve(case["base"])
    for path, value in case["edit"].items():
        apply_edit(document, path, value)
    return document


CASES = {name: {"input": resolve(name), "expect": case["expect"]} for name, case in RAW.items()}


def case_problems(expect, got):
    found = []
    if got.get("status") != expect["status"]:
        found.append(f"status is {got.get('status')!r}, expected {expect['status']!r}")
    text = "\n".join(got.get("reasons", []))
    for phrase in expect.get("reasons_mention", []):
        if phrase not in text:
            found.append(f"the reasons do not say {phrase!r}")
    if got.get("status") != "ok":
        return found
    lines = got["markdown"].split("\n")
    for index, start in expect.get("line_starts", {}).items():
        if not lines[int(index)].startswith(start):
            found.append(f"line {index} is {lines[int(index)]!r}, expected it to start with {start!r}")
    for phrase in expect.get("contains", []):
        if phrase not in got["markdown"]:
            found.append(f"the note does not say {phrase!r}")
    for phrase in expect.get("absent", []):
        if phrase in got["markdown"]:
            found.append(f"the note says {phrase!r}")
    if "kept" in expect and got["note"]["explanation"]["kept"] is not expect["kept"]:
        found.append(f"explanation.kept is {got['note']['explanation']['kept']!r}")
    if "explanation_text" in expect and got["note"]["explanation"]["text"] != expect["explanation_text"]:
        found.append(f"explanation.text is {got['note']['explanation']['text']!r}")
    return found


def rule_problems(name, got):
    """The rules that every note follows, whatever the input."""
    found = []
    if got["status"] != "ok":
        if got.get("continue") is not False or got.get("note") is not None or got.get("markdown") is not None:
            found.append("a step that did not run writes a note")
        return found
    document, note, lines = CASES[name]["input"], got["note"], got["markdown"].split("\n")
    verdict = document["verdict"]
    if lines[1] != change_note.SCOPE:
        found.append("the second line is not the scope line")
    if lines[2] != "Verdict: " + verdict["verdict"] or note["verdict"] != verdict["verdict"]:
        found.append("the verdict line is not the verdict of change-verdict")
    if change_note.CPU_NOT_JUDGED not in lines:
        found.append("CPU is not named as not judged")
    investigation = document.get("investigation")
    result = (investigation or {}).get("result")
    summary = result["summary"] if isinstance(result, dict) and isinstance(result.get("summary"), str) and result["summary"].strip() else None
    # The text is kept only when the investigation's status is ok and the number check passed (#147 part 10c, CR8).
    passed = summary is not None and investigation.get("status") == "ok" and change_note.number_check_passed({"number_check": document.get("number_check")})
    if note["explanation"]["kept"] is not passed:
        found.append("the agent's text is kept, or dropped, against the investigation status and the number check")
    if summary is not None and not passed and summary in got["markdown"]:
        found.append("the text of an agent that was not kept is in the note")
    if note["proposed_fix"] and not passed:
        found.append("a proposed fix is in a note whose agent text was not kept")
    if any("Proposed fix" in line and not line.startswith("Proposed fix (for a person, not run): ") for line in lines):
        found.append("a proposed fix is not marked for a person")
    # The data holds every line of the explanation that the markdown shows, in the same order (#147 part 10c, round 1).
    # This compares by prefix, so it does not catch a text that is only a leading part of the block, or one that lost a leading or a trailing
    # newline. The cases with an explanation_text catch those: the summaries that hold a blank line, a leading newline and a trailing newline.
    # The agent's text, once kept, is in a fenced block, so the lines of the text follow the opening fence.
    start = lines.index("## Explanation") + 1 + (1 if note["explanation"]["kept"] else 0)
    shown_text = note["explanation"]["text"].split("\n")
    if lines[start:start + len(shown_text)] != shown_text:
        found.append("explanation.text is not the lines of the explanation in the markdown")
    if got["note"]["rule"] != verdict["rule"] or note["reasons"] != verdict["reasons"]:
        found.append("the note does not carry the rule and reasons of the verdict")
    return found


def evaluate_case(name):
    try:
        got = change_note.evaluate(copy.deepcopy(CASES[name]["input"]))
    except Exception as problem:
        return None, [f"the step raised {problem.__class__.__name__}"]
    return got, case_problems(CASES[name]["expect"], got) + rule_problems(name, got)


def all_problems():
    found = []
    for name in CASES:
        found.extend((name, problem) for problem in evaluate_case(name)[1])
    return found


# Planted defects. Each replaces one rule of change_note.py, and names the case that must catch it.

REAL = {name: getattr(change_note, name) for name in ("explanation", "metric_line", "gate_lines", "restart_lines", "not_judged_lines", "previous_captures",
                                                      "listed_lines", "number_check_passed", "same_gates", "fmt", "has_summary", "utc_text", "fenced")}


def verdict_from_the_agent(verdict, agent):
    if agent and "no effect" in agent["summary"].lower():
        return "Verdict: no effect"
    return "Verdict: " + verdict["verdict"]


def passes_without_unsupported(agent):
    check = agent.get("number_check")
    return bool(check) and check["status"] in ("ok", "empty") and check["continue"] is True


def passes_without_continue(agent):
    check = agent.get("number_check")
    return bool(check) and check["status"] in ("ok", "empty") and not check.get("unsupported")


def empty_is_not_ok(agent):
    check = agent.get("number_check")
    return bool(check) and check["status"] == "ok" and check["continue"] is True and not check.get("unsupported")


def fix_kept_with_the_text_dropped(agent, verdict):
    text, _ = REAL["explanation"](agent, verdict)
    return text, agent.get("proposed_fix") if agent else None


def metric_without_medians(one):
    return f"- {one['name']}: {one.get('decision')}."


def metric_without_reasons(one):
    return REAL["metric_line"](dict(one, reasons=[]))


def asked_for_text_missing(agent, verdict):
    text, fix = REAL["explanation"](agent, verdict)
    return ([""] if agent is None and not verdict["continue"] else text), fix


def watch_not_listed(verdict):
    return REAL["listed_lines"](dict(verdict, listed=dict(verdict["listed"], watch=[])))


def improvement_not_listed(verdict):
    return REAL["listed_lines"](dict(verdict, listed=dict(verdict["listed"], improvement=[])))


def only_ready_is_gated_off(change):
    return False


def gates_for_any_ready_set(change):
    return change["state"] == "ready"


def restart_lines_for_any_ready_set(change, verdict):
    if change["state"] != "ready":
        return []
    restart = verdict["restart"]
    return [change_note.NO_START] if restart.get("server_start") is None and not restart.get("start_in_window") else []


def code_keeps_controls(text):
    """A code span that does not blank the control and format characters (a NUL, a bidi override)."""
    return _span(" ".join(str(text).split())[:change_note.MAX_CODE] or "(empty)")


def code_not_cut(text):
    """A code span that blanks the control characters and does not cut the text."""
    blanked = "".join(" " if unicodedata.category(c) in ("Cc", "Cf") else c for c in str(text))
    return _span(" ".join(blanked.split()) or "(empty)")


def code_without_padding(text):
    blanked = "".join(" " if unicodedata.category(c) in ("Cc", "Cf") else c for c in str(text))
    return _span(" ".join(blanked.split())[:change_note.MAX_CODE] or "(empty)", pad=False)


def code_padded_at_the_start_only(text):
    """A code span that pads text that starts in a backtick and not text that only ends in one."""
    blanked = "".join(" " if unicodedata.category(c) in ("Cc", "Cf") else c for c in str(text))
    return _span(" ".join(blanked.split())[:change_note.MAX_CODE] or "(empty)", pad_end=False)


def _span(one, pad=True, pad_end=True):
    longest = max((len(run) for run in re.findall(r"`+", one)), default=0)
    fence = "`" * (longest + 1)
    space = " " if pad and (one.startswith("`") or (pad_end and one.endswith("`"))) else ""
    return f"{fence}{space}{one}{space}{fence}"


def flat_fence_for(is_block):
    """A fenced() that gives the one block that `is_block` names a fence of 3 backticks, whatever the text holds, and fences the rest as the step does."""
    def planted(lines):
        return ["```", *lines, "```"] if lines and is_block(lines) else REAL["fenced"](lines)
    return planted


def previous_captures_as_the_rows_hold_them(change):
    return sorted({row["previous_capture_time"] for row in change["rows"] if isinstance(row.get("previous_capture_time"), str)})


def first_row_previous_capture(change):
    return REAL["previous_captures"](dict(change, rows=change["rows"][:1]))


def previous_captures_sorted_as_text(change):
    return sorted(REAL["previous_captures"](change))


def previous_captures_with_no_time_first(change):
    # sorted is stable: a text that is no time moves to the front and the rest keep their order
    return sorted(REAL["previous_captures"](change), key=lambda text: change_note.utc_moment(text) is not None)


def previous_captures_with_no_time_first_beside_two_times(change):
    # the no-time texts move to the front only when two or more real times exist: a case with one real time never sees it
    found = REAL["previous_captures"](change)
    times = [text for text in found if change_note.utc_moment(text) is not None]
    return [text for text in found if text not in times] + times if len(times) >= 2 else found


def blank_summary_without_the_summary_test(investigation, result):
    return isinstance(result, dict) and investigation.get("status") in change_note.STATUS_WORDS and investigation.get("status") != "ok"


def blank_summary_without_the_status_word_test(investigation, result):
    return isinstance(result, dict) and isinstance(result.get("summary"), str) and investigation.get("status") != "ok"


def summary_that_is_not_none_test(investigation, result):
    """The check of PR 312 review: `is not None` in place of `isinstance(..., str)`."""
    return (isinstance(result, dict) and result.get("summary") is not None
            and investigation.get("status") in change_note.STATUS_WORDS and investigation.get("status") != "ok")


def utc_text_with_an_unpadded_year(moment):
    return f"{moment.year}" + REAL["utc_text"](moment)[4:]


def only_the_baseline_gate_compared(given, read):
    def baseline(gates):
        return None if gates is None else (gates["baseline"]["status"], gates["baseline"]["continue"])
    return baseline(given) == baseline(read)


def number_check_without_its_status(agent):
    check = agent.get("number_check")
    return bool(check) and check["continue"] is True and not check.get("unsupported")


def explanation_without_a_leading_newline(agent, verdict):
    text, fix = REAL["explanation"](agent, verdict)
    return [line.lstrip("\n") for line in text], fix


def negative_zero_shown(value):
    return f"{value:,.3f}".rstrip("0").rstrip(".") if abs(value) < 1e15 else REAL["fmt"](value)


def number_to_six_digits(value):
    return "not read" if value is None else f"{value:g}"


def number_rounded_to_whole(value):
    return "not read" if value is None else str(round(value))


DEFECTS = [
    ("the scope line is left out", "scope_line", lambda: "Scope: none.", "regression-note-keeps-the-agent-text"),
    ("the verdict line is taken from the agent's text", "verdict_line", verdict_from_the_agent, "the-verdict-line-ignores-the-agent-text"),
    ("the agent's text is always kept", "number_check_passed", lambda agent: True, "an-invented-number-gives-the-fixed-text"),
    ("the agent's text is kept when the number check did not run", "number_check_passed", lambda agent: not agent.get("number_check") or REAL["number_check_passed"](agent),
     "a-number-check-that-did-not-run-gives-the-fixed-text"),
    ("a number the check lists as missing does not stop the text", "number_check_passed", passes_without_unsupported,
     "a-number-check-that-continues-with-a-number-listed-is-not-kept"),
    ("a number check that did not continue does not stop the text", "number_check_passed", passes_without_continue,
     "a-number-check-that-stopped-with-no-number-listed-is-not-kept"),
    ("a number check with the word empty is not a pass", "number_check_passed", empty_is_not_ok, "a-number-check-that-says-empty-is-kept"),
    ("a proposed fix stays when the text is dropped", "explanation", fix_kept_with_the_text_dropped, "an-invented-number-gives-the-fixed-text"),
    ("a proposed fix is not marked for a person", "fix_lines", lambda fix: ["Proposed fix: " + fix] if fix else [], "regression-note-keeps-the-agent-text"),
    ("CPU is not named", "not_judged_lines", lambda verdict: [f"Not judged: {name}." for name in verdict["listed"]["not_judged"]], "regression-note-keeps-the-agent-text"),
    ("a metric that was not judged is not listed", "not_judged_lines", lambda verdict: [change_note.CPU_NOT_JUDGED], "a-metric-not-judged-is-listed"),
    ("the medians are left out of a metric", "metric_line", metric_without_medians, "a-restart-note-still-lists-the-medians"),
    ("the reasons of the check are left out", "metric_line", metric_without_reasons, "too-few-samples-name-the-count-as-the-check-said-it"),
    ("the gates are not listed", "gate_lines", lambda gates: [], "a-failed-gate-writes-a-could-not-check-note"),
    ("only the gates that passed are listed", "gate_lines", lambda gates: [f"Gate {n}: {g['status']}." for n, g in (gates or {}).items() if g["continue"]],
     "a-failed-gate-writes-a-could-not-check-note"),
    ("the start time line is written for a set not placed", "restart_lines", lambda change, verdict: [change_note.NO_START], "a-set-not-placed-has-no-gates-and-no-start-time-line"),
    ("the start time line is never written", "restart_lines", lambda change, verdict: [], "an-unread-start-time-is-said-in-the-note"),
    ("the previous capture is left out", "previous_captures", lambda change: [], "regression-note-keeps-the-agent-text"),
    ("the watch is not listed", "listed_lines", watch_not_listed, "a-watch-is-listed-beside-could-not-check"),
    ("the improvements are not listed", "listed_lines", improvement_not_listed, "an-improvement-is-listed-in-a-no-effect-note"),
    ("a note with no agent for a verdict that asked for none has no text", "explanation", asked_for_text_missing, "a-failed-gate-writes-a-could-not-check-note"),
    ("a verdict that does not match its rule is read", "verdict_matches", lambda word, rule: True, "a-verdict-that-does-not-match-its-rule-is-refused"),
    ("a verdict that did not run is read", "verdict_ran", lambda value: True, "no-verdict-is-refused"),
    ("an agent is read for a verdict that gave none", "agent_allowed", lambda verdict: True, "an-agent-for-a-verdict-that-gave-none-is-refused"),
    ("a ready set needs no gates", "gates_required", only_ready_is_gated_off, "a-ready-set-without-gates-is-refused"),
    ("a verdict for another server is read", "same_server", lambda given, read: True, "a-verdict-for-another-server-is-refused"),
    ("a verdict for another change is read", "same_key", lambda given, read: True, "a-verdict-for-another-change-is-refused"),
    ("a verdict made at another time is read", "same_instant", lambda given, read: True, "a-verdict-made-at-another-time-is-refused"),
    ("the same time in another form is refused", "same_instant", lambda given, read: given == read, "an-as-of-in-another-form-of-the-same-time-is-read"),
    ("gates that differ from the ones the verdict read are accepted", "same_gates", lambda given, read: True, "gates-that-differ-from-the-verdict-are-refused"),
    ("a verdict without its page is read", "page_shape", lambda page: True, "a-verdict-without-its-page-is-refused"),
    ("a previous capture is shown as the row holds it", "previous_captures", previous_captures_as_the_rows_hold_them,
     "previous-captures-of-two-rows-are-shown-in-the-form-of-t"),
    ("only the previous capture of the first row is shown", "previous_captures", first_row_previous_capture, "previous-captures-of-two-rows-are-shown-in-the-form-of-t"),
    ("a median is shown to 6 digits", "number", number_to_six_digits, "a-median-with-decimals-is-shown-as-the-check-shows-it"),
    ("a median is rounded to a whole number", "number", number_rounded_to_whole, "a-median-with-decimals-is-shown-as-the-check-shows-it"),
    ("the explanation is kept for an investigation that did not finish", "investigation_finished", lambda agent: True,
     "an-investigation-that-could-not-read-a-part-is-not-kept-though-the-number-check-passed"),
    ("the explanation is kept for an investigation that stopped with an error and a summary", "investigation_finished", lambda agent: agent.get("status") in ("ok", "error"),
     "an-investigation-that-stopped-with-an-error-and-a-summary-names-no-part"),
    ("the proposed fix of the write-up is dropped", "fix_of", lambda result, problems: None, "regression-note-keeps-the-agent-text"),
    ("the parts the investigation could not read are not named", "unread_parts", lambda result, tool_data: [],
     "an-investigation-that-could-not-read-a-part-is-not-kept-though-the-number-check-passed"),
    ("a part is named as the model wrote it", "unread_parts",
     lambda result, tool_data: [(item["part"], item["tool_status"]) for item in result.get("could_not_check", [])],
     "an-investigation-that-could-not-read-a-part-is-not-kept-though-the-number-check-passed"),
    ("every unread part is named", "MAX_NAMED", 100, "twelve-unread-parts-name-ten-and-count-the-rest"),
    ("only the baseline gate is compared with the verdict's", "same_gates", only_the_baseline_gate_compared, "a-gate-that-differs-in-current-confirm-is-refused"),
    ("a number check is read for continue and unsupported numbers, not its status", "number_check_passed", number_check_without_its_status,
     "a-number-check-with-status-error-and-continue-true-is-not-kept"),
    ("the previous captures are sorted as text", "previous_captures", previous_captures_sorted_as_text, "previous-captures-in-the-same-second-are-in-time-order"),
    ("the text of the explanation loses a leading newline", "explanation", explanation_without_a_leading_newline, "a-summary-that-starts-with-a-newline-keeps-it-in-the-data"),
    ("a number of -0 is shown as -0", "fmt", negative_zero_shown, "a-negative-zero-median-is-shown-as-0"),
    ("a summary of blank space is kept as an empty explanation", "has_summary", lambda result: isinstance(result, dict) and isinstance(result.get("summary"), str),
     "a-blank-summary-is-no-answer"),
    ("a previous capture that is no time comes first", "previous_captures", previous_captures_with_no_time_first,
     "a-previous-capture-that-is-no-time-comes-after-a-real-time"),
    ("a year below 1000 is written with no leading zeros", "utc_text", utc_text_with_an_unpadded_year,
     "a-previous-capture-in-year-1-comes-first-with-a-four-digit-year"),
    ("a blank summary of an investigation that did not finish is no answer", "blank_summary_of_unfinished", lambda investigation, result: False,
     "a-blank-summary-with-status-error-names-the-error-and-the-unread-parts"),
    ("a previous capture that is no time comes first beside two or more times", "previous_captures", previous_captures_with_no_time_first_beside_two_times,
     "a-previous-capture-in-year-1-comes-first-with-a-four-digit-year"),
    ("a blank summary of an unfinished investigation is read with no summary key", "blank_summary_of_unfinished", blank_summary_without_the_summary_test,
     "a-result-with-no-summary-key-and-status-error-is-no-answer"),
    ("a blank summary of an unfinished investigation is read with a status that is no word", "blank_summary_of_unfinished", blank_summary_without_the_status_word_test,
     "a-blank-summary-with-the-status-bogus-is-no-answer"),
    ("a summary that is no text of an unfinished investigation is read as a blank summary", "blank_summary_of_unfinished", summary_that_is_not_none_test,
     "a-summary-that-is-a-number-with-status-error-is-no-answer"),
    ("the server name is written as it comes", "code", lambda text: str(text), "a-line-feed-in-the-server-name-cannot-move-the-verdict-line"),
    ("a line feed in a code span is kept", "code", lambda text: "`" + str(text) + "`", "a-line-feed-in-the-server-name-cannot-move-the-verdict-line"),
    ("text from the data and the agent is written as it comes", "fenced", lambda lines: list(lines), "text-from-the-data-and-the-agent-is-shown-as-text"),
    ("a fence that is no longer than the backticks inside the text", "fenced", lambda lines: ["```", *lines, "```"], "text-from-the-data-and-the-agent-is-shown-as-text"),
    ("the scope line drifts from the one of change-verdict", "SCOPE", change_note.SCOPE.replace("on a schedule", "daily"), "regression-note-keeps-the-agent-text"),
    ("a control or bidi character stays in the code span of a name", "code", code_keeps_controls,
     "a-nul-and-a-bidi-mark-in-the-server-name-are-blanked-and-a-long-name-is-cut"),
    ("a long name is not cut in its code span", "code", code_not_cut, "a-nul-and-a-bidi-mark-in-the-server-name-are-blanked-and-a-long-name-is-cut"),
    ("a code span of text that starts or ends in a backtick has no space inside its fence", "code", code_without_padding,
     "a-server-name-that-starts-and-ends-in-a-backtick-is-padded-in-its-span"),
    ("a code span of text that only ends in a backtick has no space inside its fence", "code", code_padded_at_the_start_only,
     "a-server-name-that-only-ends-in-a-backtick-is-padded-in-its-span"),
    ("the change block has a fence of 3 backticks, whatever the rows hold", "fenced", flat_fence_for(lambda lines: lines[0].startswith("Key: ")),
     "text-in-the-change-metric-and-not-judged-blocks-is-shown-as-text"),
    ("the metric block has a fence of 3 backticks, whatever the names hold", "fenced", flat_fence_for(lambda lines: lines[0].startswith("- ")),
     "text-in-the-change-metric-and-not-judged-blocks-is-shown-as-text"),
    ("the not-judged block has a fence of 3 backticks, whatever the names hold", "fenced", flat_fence_for(lambda lines: lines[0].startswith("Not judged: ")),
     "text-in-the-change-metric-and-not-judged-blocks-is-shown-as-text"),
    ("a ready set of another source needs gates", "gates_required", gates_for_any_ready_set, "a-ready-set-of-another-source-is-not-judged-and-needs-no-gates"),
    ("the start time line is written for a ready set that is not judged", "restart_lines", restart_lines_for_any_ready_set,
     "a-ready-set-of-another-source-is-not-judged-and-needs-no-gates"),
]


class CaseTests(unittest.TestCase):
    def test_the_case_count_is_pinned(self):
        self.assertEqual(len(CASES), CASE_COUNT)

    def test_each_case_gets_its_result_and_every_note_follows_the_rules(self):
        self.assertEqual(all_problems(), [])


class PlantedDefectTests(unittest.TestCase):
    def test_the_planted_defect_count_is_pinned(self):
        self.assertEqual(len(DEFECTS), 68)

    def test_the_checks_find_nothing_without_a_defect(self):
        # The control for the next test: checks that always find a problem would catch every defect.
        self.assertEqual(all_problems(), [])

    def test_each_planted_defect_fails_the_case_that_names_it(self):
        for description, target, replacement, name in DEFECTS:
            with self.subTest(defect=description):
                self.assertTrue(hasattr(change_note, target), target)
                self.assertIn(name, CASES)
                with mock.patch.object(change_note, target, replacement):
                    problems = evaluate_case(name)[1]
                self.assertTrue(problems, f"the planted defect '{description}' passed its case {name}")


class CommandLineTests(unittest.TestCase):
    def run_step(self, *args, stdin=b""):
        run = subprocess.run([sys.executable, SCRIPT, *args], input=stdin, capture_output=True)
        return run.returncode, json.loads(run.stdout.decode("ascii"))

    def test_a_note_exits_0(self):
        code, out = self.run_step(stdin=json.dumps(CASES["regression-note-keeps-the-agent-text"]["input"]).encode("utf-8"))
        self.assertEqual((code, out["status"], out["continue"]), (0, "ok", True))
        self.assertIn("Verdict: regression", out["markdown"])

    def test_a_bad_input_exits_1_with_precondition(self):
        code, out = self.run_step(stdin=json.dumps(CASES["no-verdict-is-refused"]["input"]).encode("utf-8"))
        self.assertEqual((code, out["status"], out["continue"]), (1, "precondition", False))
        code, out = self.run_step(stdin=b"this is not json")
        self.assertEqual((code, out["status"], out["continue"]), (1, "precondition", False))
        code, out = self.run_step(stdin=b"[]")
        self.assertEqual((code, out["status"]), (1, "precondition"))

    def test_input_nested_too_deeply_exits_1_with_precondition(self):
        code, out = self.run_step(stdin=b"[" * 200000)
        self.assertEqual((code, out["status"], out["continue"]), (1, "precondition", False))
        deep = []
        for _ in range(200):
            deep = [deep]
        code, out = self.run_step(stdin=json.dumps({"set": deep}).encode("utf-8"))
        self.assertEqual((code, out["status"]), (1, "precondition"))
        self.assertIn("nested too deeply", out["reasons"][0])

    def test_a_utf16_file_from_powershell_is_read_and_the_output_is_ascii(self):
        document = copy.deepcopy(CASES["regression-note-keeps-the-agent-text"]["input"])
        document["investigation"]["result"]["summary"] = "Waits rose " + chr(0x3b1) + " after the change."
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "note.json")
            with open(path, "w", encoding="utf-16", newline="\r\n") as handle:
                handle.write(json.dumps(document, indent=2))
            code, out = self.run_step(path)
        self.assertEqual((code, out["status"]), (0, "ok"))
        self.assertIn("Waits rose " + chr(0x3b1) + " after the change.", out["markdown"])

    def test_a_crash_is_an_error_that_stops_the_run(self):
        out = io.StringIO()
        with mock.patch.object(change_note, "evaluate", side_effect=RuntimeError("boom")), \
                mock.patch.object(change_note, "read_input", return_value={}), contextlib.redirect_stdout(out):
            code = change_note.main(["change_note.py"])
        got = json.loads(out.getvalue())
        self.assertEqual((code, got["status"], got["continue"]), (1, "error", False))


if __name__ == "__main__":
    unittest.main()
