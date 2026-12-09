"""Tests for check.py. Run: python components/number-check/test_check.py

Two kinds of test:

1. Every case in cases/ gives the result that the case expects, and the command
   line stops the work on bad input and on a crash of the check.
2. Planted defects, one at a time. Each one is a rule that is easy to get wrong in
   a check like this one. The test fails if a planted defect passes every case,
   because cases that pass a broken check prove nothing.
"""
import codecs
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, ROUND_UP
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import check  # noqa: E402

CASES_DIR = os.path.join(HERE, "cases")
CHECK = os.path.join(HERE, "check.py")

# The fewest cases the folder holds. A wrong path or a lost file would make the
# case test run nothing and pass, so the count is checked too.
MIN_CASES = 196

PLANTED_DEFECTS = 145


def load_cases():
    cases = []
    for name in sorted(os.listdir(CASES_DIR)):
        if name.endswith(".json"):
            with open(os.path.join(CASES_DIR, name), encoding="utf-8") as handle:
                cases.append((name, json.load(handle)))
    return cases


CASES = load_cases()


def case_text(case):
    """The text that the check reads for a case: the raw text, or the input as JSON."""
    if "input_text" in case:
        return case["input_text"]
    return json.dumps(case["input"])


def run_text(text):
    """Run the check on text in this process, the way the command line does."""
    # A text stream over bytes, as the command line has, so that the encode of the output runs (#322).
    stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    try:
        code = check.main(["check.py"], io.StringIO(text), stdout)
    except UnicodeEncodeError as error:
        return None, {"status": f"raised UnicodeEncodeError: {error}"}
    return code, json.loads(stdout.buffer.getvalue().decode("utf-8"))


def case_problems(code, output, expect):
    """One line for each way that an output differs from what its case expects."""
    problems = []
    for field in ("status", "continue", "checked"):
        if output.get(field) != expect[field]:
            problems.append(f"{field} is {output.get(field)!r}, expected {expect[field]!r}")
    numbers = [entry["number"] for entry in output.get("unsupported", [])]
    if numbers != expect["unsupported"]:
        problems.append(f"unsupported is {numbers!r}, expected {expect['unsupported']!r}")
    if output.get("continue") is True and output.get("status") not in ("ok", "empty"):
        problems.append("continue is true with a status other than ok or empty")
    if output.get("continue") is True and output.get("unsupported"):
        problems.append("continue is true with an unsupported number")
    if code != (0 if output.get("continue") is True else 1):
        problems.append(f"exit code is {code} with continue {output.get('continue')!r}")
    if "message_count" in expect and len(output.get("messages", [])) != expect["message_count"]:
        problems.append(
            f"{len(output.get('messages', []))} message(s), expected {expect['message_count']}: "
            f"{output.get('messages')!r}"
        )
    if "messages" in expect and output.get("messages") != expect["messages"]:
        problems.append(f"messages are {output.get('messages')!r}, expected {expect['messages']!r}")
    if "notes" in expect:
        notes = [entry.get("note") for entry in output.get("unsupported", [])]
        if notes != expect["notes"]:
            problems.append(f"notes are {notes!r}, expected {expect['notes']!r}")
    if "contexts" in expect:
        contexts = [entry["context"] for entry in output.get("unsupported", [])]
        if contexts != expect["contexts"]:
            problems.append(f"contexts are {contexts!r}, expected {expect['contexts']!r}")
    return problems


def crash_problems():
    """A crash inside the check must stop the work: status error, continue false, exit code 1."""
    healthy = json.dumps({"data": {"a": 1}, "report": "1"})
    stdout = io.StringIO()
    with mock.patch.object(check, "find_tokens", side_effect=RuntimeError("planted crash")):
        code = check.main(["check.py"], io.StringIO(healthy), stdout)
    output = json.loads(stdout.getvalue())
    problems = []
    if code != 1:
        problems.append(f"exit code is {code}, expected 1")
    if output.get("status") != "error":
        problems.append(f"status is {output.get('status')!r}, expected 'error'")
    if output.get("continue") is not False:
        problems.append(f"continue is {output.get('continue')!r}, expected False")
    return problems


def bom_problems():
    """A UTF-8 input with a byte order mark, which PowerShell 5 writes with -Encoding UTF8, is read."""
    raw = codecs.BOM_UTF8 + json.dumps({"data": {"n": 4}, "report": "4 sessions"}).encode("utf-8")
    stdin = io.TextIOWrapper(io.BytesIO(raw), encoding="latin-1")
    stdout = io.StringIO()
    code = check.main(["check.py"], stdin, stdout)
    output = json.loads(stdout.getvalue())
    if (code, output.get("status")) != (0, "ok"):
        return [f"exit code {code} and status {output.get('status')!r}, expected 0 and 'ok'"]
    return []


CRASH_RULE = "a crash inside the check"
BOM_RULE = "a UTF-8 file with a byte order mark"
RULES = (CRASH_RULE, BOM_RULE)


def all_problems():
    """Run every case and the crash rule in this process. Return (check, problem) pairs."""
    found = []
    for name, case in CASES:
        code, output = run_text(case_text(case))
        found.extend((name, problem) for problem in case_problems(code, output, case["expect"]))
    found.extend((CRASH_RULE, problem) for problem in crash_problems())
    found.extend((BOM_RULE, problem) for problem in bom_problems())
    return found


# Planted defects. Each replaces one rule in check.py.

REAL_ROUNDED = check.rounded
REAL_ROUNDS_TO = check.rounds_to
REAL_ADD_TEXT = check.Support.add_text
PATTERN = check.TOKEN_PATTERN.pattern
LOOK_BEHIND = r"(?<![\w.])(?P<sign>"


def pattern_without(part, instead=""):
    """TOKEN_PATTERN with one part of its text replaced. The part must be there, or the defect is not planted."""
    assert part in PATTERN, part
    return re.compile(PATTERN.replace(part, instead))


# A number may start inside a word, and nothing after it makes an identifier.
NUMBER_INSIDE_IDENTIFIER = re.compile(
    PATTERN.replace(LOOK_BEHIND, r"(?P<sign>").replace(r"(?P<glue>\w*)", r"(?P<glue>)")
)
# A hyphen after a digit is a minus sign: only a letter, an underscore or a dot may come before a number.
HYPHEN_IS_MINUS = pattern_without(LOOK_BEHIND, r"(?<![A-Za-z_.])(?P<sign>")
NO_DOTTED = pattern_without(r"(?P<dotted>(?<![\w.])[0-9]+(?:\.[0-9]+){2,})", r"(?P<dotted>(?!))")
NO_SLASH = pattern_without(
    r"(?P<slash>(?<![\w./-])[0-9]{1,2}/[0-9]{1,2}(?:/[0-9]{2,4})?(?![0-9/]))", r"(?P<slash>(?!))"
)
PERCENT_SIGN_ONLY = pattern_without(check.TOKEN_PATTERN.pattern[check.TOKEN_PATTERN.pattern.index("(?P<percent>"):check.TOKEN_PATTERN.pattern.index("(?P<glue>")], r"(?P<percent>%)?")


NO_EN_DASH = pattern_without(r"|(?<![^\s])–", "")
COMMA_BEFORE_ANY_DIGITS = pattern_without(r"(?:,[0-9]{3})+(?![0-9])", r"(?:,[0-9]+)+")
NO_SEPARATOR_LOOK_AHEAD = pattern_without(r"(?:,[0-9]{3})+(?![0-9])", r"(?:,[0-9]{3})+")
NO_TIME_AFTER_T = pattern_without(r"|(?<=[0-9]T)", "")
NO_MONTH_DATE = pattern_without(
    r"(?P<monthdate>(?<![\w.])(?:" + check.MONTH_FIRST + r"|" + check.DAY_FIRST + r")(?!\w))",
    r"(?P<monthdate>(?!))",
)
NO_MONTH_FIRST = pattern_without(check.MONTH_FIRST, r"(?!)")
NO_DAY_FIRST = pattern_without(check.DAY_FIRST, r"(?!)")
NO_CLOCK = pattern_without(
    r"(?P<clock>(?<![\w.:])[0-9]{1,2}[ \t]?(?i:am|pm)(?!\w))", r"(?P<clock>(?!))"
)
# A colon after a time is read as the start of more digits, so a time before a colon is read as numbers.
TIME_REFUSES_ANY_COLON = pattern_without(r"(?![0-9]|[:.][0-9]))", r"(?![0-9:]))")
# The same slip in the date: a colon straight after a date is read as a part of it.
DATE_REFUSES_A_COLON = pattern_without(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?![0-9]))", r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?![0-9:]))"
)
# A colon and a digit after a time no longer stop it, so 04:05:7 reads 04:05 as a time.
TIME_TAKES_A_COLON_AND_A_DIGIT = pattern_without(r"(?![0-9]|[:.][0-9]))", r"(?![0-9]))")
# The fraction is cut off when a colon follows it, so a wrong fraction before a colon is not found.
FRACTION_CUT_BEFORE_A_COLON = pattern_without(
    r"(?::[0-9]{2})?(?:\.[0-9]+)?(?!", r"(?::[0-9]{2})?(?:\.[0-9]+(?![0-9]|:))?(?!"
)
# A fraction follows only the seconds, so 1:23.4 in the data gives the numbers 1 and 23.4.
FRACTION_ONLY_AFTER_SECONDS = pattern_without(
    r"(?::[0-9]{2})?(?:\.[0-9]+)?(?!", r"(?::[0-9]{2}(?:\.[0-9]+)?)?(?!"
)
# A colon is punctuation only when a space or a tab follows it, so a colon at the end of a line is not.
TIME_NEEDS_A_SPACE_AFTER_A_COLON = pattern_without(r"(?![0-9]|[:.][0-9]))", r"(?![0-9]|:(?![ \t])))")
# A dot and a digit after a time do not refuse it, so 10:15:30.5:7 is read as the time 10:15:30 and the fraction is never checked.
TIME_TAKES_A_DOT_AND_A_DIGIT = pattern_without(r"(?![0-9]|[:.][0-9]))", r"(?![0-9]|:[0-9]))")
NO_EXPONENT = pattern_without(r"(?P<exp>[eE][+-]?[0-9]+(?!\w))?", r"(?P<exp>(?!))?")
NO_NUMBER_WORDS = pattern_without(
    r"(?P<words>(?<![\w.])" + check.NUMBER_WORD + r"(?!\w))", r"(?P<words>(?!))"
)
REAL_PARSE_NUMBER = check.parse_number
REAL_COLLECT = check.collect_data
REAL_ENTRIES = check.unsupported_entries


def unicode_minus_is_positive(sign, digits):
    return REAL_PARSE_NUMBER("" if sign == "−" else sign, digits)


def plus_is_minus(sign, digits):
    return REAL_PARSE_NUMBER("-" if sign == "+" else sign, digits)


def data_string_loses_the_sign(self, text):
    self.texts.append(text)
    if len(text) <= check.LONG_STRING:
        for token in check.find_tokens(text):
            if token.kind == "number":
                self.numbers.add(abs(token.value))


def data_string_percent_adds_the_fraction(self, text):
    REAL_ADD_TEXT(self, text)
    for token in check.find_tokens(text):
        if token.kind == "number" and token.percent:
            self.numbers.add(token.value / 100)


def collect_with_keys(data, support):
    REAL_COLLECT(data, support)
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, value in item.items():
                support.add_text(key)
                stack.append(value)
        elif isinstance(item, list):
            stack.extend(item)


def collect_with_booleans(data, support):
    REAL_COLLECT(data, support)
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, bool):
            support.numbers.add(check.Decimal(int(item)))
        elif isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)


def text_found_after_a_colon(token, texts):
    pattern = re.compile(r"(?<![0-9./-])" + re.escape(token.text) + r"(?![0-9/])")
    return any(pattern.search(text) for text in texts)


def text_found_before_a_longer_one(token, texts):
    pattern = re.compile(r"(?<![0-9:./-])" + re.escape(token.text))
    return any(pattern.search(text) for text in texts)


def allow_numbers_only(support, allow_texts):
    for entry in allow_texts:
        for token in check.find_tokens(entry):
            if token.kind == "number":
                support.numbers.add(token.value)


def real_fill(text):
    """The fill of a hit in `blank_ignored`: an underscore for each letter, digit and underscore that is not a default
    ignorable character, and a space for each other character."""
    return "".join("_" if (c.isalnum() or c == "_") and not check.is_default_ignorable(c) else " " for c in text)


def blanking_without(rule):
    """A copy of `blank_ignored` that lacks one of its rules: `letter` (a name with no letter is blanked), `digit` (a name
    with no digit is blanked), `edges` (a hit inside a word is blanked) or `longest_first` (the shortest name goes first)."""
    def blank(report, ignore_texts):
        texts = set(ignore_texts)
        for text in sorted(texts, key=len, reverse=(rule != "longest_first")):
            if rule != "letter" and not any(c.isalpha() for c in text):
                continue
            if rule != "digit" and not any(c.isdigit() for c in text):
                continue
            start = report.find(text)
            while start != -1:
                end = start + len(text)
                inside = (start > 0 and report[start - 1].isalnum()) or (end < len(report) and report[end].isalnum())
                if rule == "edges" or not inside:
                    report = report[:start] + real_fill(text) + report[end:]
                    start = report.find(text, end)
                else:
                    start = report.find(text, start + 1)
        return report
    return blank


def blanking_filled_with(fill):
    """`blank_ignored` with the same hits and another fill for a hit, `fill(text)`, which has the length of the name."""
    def blank(report, ignore_texts):
        for text in sorted(set(ignore_texts), key=lambda name: (-len(name), name)):
            if not (any(c.isalpha() for c in text) and any(c.isdigit() for c in text)):
                continue
            start = report.find(text)
            if start == -1:
                continue
            tokens = check.find_tokens(report)
            while start != -1:
                end = start + len(text)
                if not check.touches_a_word(report, start, end, tokens):
                    report = report[:start] + fill(text) + report[end:]
                    start = report.find(text, end)
                else:
                    start = report.find(text, start + 1)
        return report
    return blank


# `blank_ignored` as it was before #56: each hit blanked with spaces, so the text before the next number reads as if
# the name were not there.
blanking_with_spaces = blanking_filled_with(lambda text: " " * len(text))
# `blank_ignored` in the first fix of #56: an underscore for every character of the name, punctuation too, so the
# punctuation at the edge of a name is lost from the text beside it.
blanking_every_character = blanking_filled_with(lambda text: "_" * len(text))
# `blank_ignored` of the first fix of #56 with the right fill: each name is looked for in the report after the longer
# names are blanked, so a name can match inside the blank of another.
blanking_in_the_current_report = blanking_filled_with(real_fill)
# `blank_ignored` of round 2 of #56: the punctuation of a name stays as written, so a `~` at the end of a name makes
# the next number approximate and a `.` takes the sign off the number after it.
blanking_keeping_the_punctuation = blanking_filled_with(
    lambda text: "".join("_" if c.isalnum() or c == "_" else c for c in text))
# The same fill with a default ignorable letter (U+3164) as an underscore: the reader takes it as a word break.
blanking_a_default_ignorable_as_a_word_character = blanking_filled_with(
    lambda text: "".join("_" if c.isalnum() or c == "_" else " " for c in text))


def word_edge_is_a_letter_or_digit_only(report, start, end, tokens):
    """The word edge of round 2: only a letter or a digit beside the hit is part of the word, so a dot or a comma inside a
    number counts as an edge."""
    return (start > 0 and report[start - 1].isalnum()) or (end < len(report) and report[end].isalnum())


def word_edge_takes_any_dot_or_comma(report, start, end, tokens):
    """A dot or a comma beside the hit is always part of the word, even a full stop at the end of a sentence."""
    return (start > 0 and (report[start - 1].isalnum() or report[start - 1] in ".,")) or (
        end < len(report) and (report[end].isalnum() or report[end] in ".,"))


def word_edge_with_the_joiner_list(report, start, end, tokens):
    """The word edge of round 3 of PR 23 (#48): a dot or a comma with a digit beyond it joins the hit to a number, and
    nothing else does, so a number that starts with a dot or holds another joiner loses its head or its tail."""
    if start > 0 and (report[start - 1].isalnum() or (
            report[start - 1] in ".," and start > 1 and report[start - 2].isdigit())):
        return True
    return end < len(report) and (report[end].isalnum() or (
        report[end] in ".," and end + 1 < len(report) and report[end + 1].isdigit()))


def word_edge_without_a_token_edge(edge):
    """`touches_a_word` with one half of its token test off: a token that crosses the `start` or the `end` of the hit is
    not seen."""
    def touches(report, start, end, tokens):
        if (start > 0 and report[start - 1].isalnum()) or (end < len(report) and report[end].isalnum()):
            return True
        for token in tokens:
            if edge != "start" and token.start < start < token.end:
                return True
            if edge != "end" and token.start < end < token.end:
                return True
        return False
    return touches


def word_edge_without_the_dot_or_comma_test(report, start, end, tokens):
    """`touches_a_word` with no test of a dot or a comma beside the hit: only a letter, a digit or a token across an edge
    joins the hit to a word, so a name cuts a number that the reader splits at a decimal comma (`5k` in `1,5k`)."""
    if (start > 0 and report[start - 1].isalnum()) or (end < len(report) and report[end].isalnum()):
        return True
    return any(token.start < start < token.end or token.start < end < token.end for token in tokens)


def word_edge_without_the_end_token_test(report, start, end, tokens):
    """`touches_a_word` with the end half of its token test off: a token that crosses the end of the hit is not seen, so
    only a dot or a comma with a digit after it keeps a name off the head of a number (`a 2` in `a 2/5 split`)."""
    if word_edge_with_the_joiner_list(report, start, end, tokens):
        return True
    return any(token.start < start < token.end for token in tokens)


def decode_without_a_byte_order_mark(data):
    if isinstance(data, str):
        return data
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16")
    return data.decode("utf-8")


def rounds_to_exactly(data_value, token):
    return data_value == token.value


def rounds_both_ways(data_value, token):
    return REAL_ROUNDED(data_value, token.precision) == token.value or REAL_ROUNDED(token.value, 0) == data_value


def ignores_sign(data_value, token):
    return REAL_ROUNDED(abs(data_value), token.precision) == abs(token.value)


def no_fraction(data_value, token):
    return REAL_ROUNDED(data_value, token.precision) == token.value


def fraction_without_a_sign(data_value, token):
    return (
        REAL_ROUNDED(data_value, token.precision) == token.value
        or REAL_ROUNDED(data_value * 100, token.precision) == token.value
    )


def percent_both_ways(data_value, token):
    return REAL_ROUNDS_TO(data_value, token) or (
        token.percent and REAL_ROUNDED(data_value / 100, token.precision) == token.value
    )


def keep_text_only(self, text):
    self.texts.append(text)


def percent_scales_every_number(data_value, token):
    return REAL_ROUNDED(data_value, token.precision) == token.value or (
        token.percent and REAL_ROUNDED(data_value * 100, token.precision) == token.value
    )


def top_level_only(data, support):
    if isinstance(data, dict):
        for value in data.values():
            if isinstance(value, str):
                support.add_text(value)
            elif isinstance(value, check.Decimal):
                support.numbers.add(value)


def text_anywhere(token, texts):
    return any(token.text in text for text in texts)


def fail_open(status, messages):
    return {"status": "ok", "continue": True, "checked": 0, "unsupported": [], "messages": messages}


def unsupported_is_fine(status, unsupported, numbers_required):
    return status in ("ok", "empty") and not (status == "empty" and numbers_required)


def numbers_required_is_ignored(status, unsupported, numbers_required):
    return status in ("ok", "empty") and not unsupported


def numbers_required_stops_every_report(status, unsupported, numbers_required):
    return status in ("ok", "empty") and not unsupported and not numbers_required


def no_numbers_is_ok(checked, unsupported):
    return "ok"


def unsupported_is_unavailable(checked, unsupported):
    return "unavailable" if unsupported else ("ok" if checked else "empty")


def unsupported_is_precondition(checked, unsupported):
    return "precondition" if unsupported else ("ok" if checked else "empty")


def context_with_newlines(text, token):
    return text[max(0, token.start - check.CONTEXT_SIDE):token.end + check.CONTEXT_SIDE]


REAL_FOREIGN_RUNS = check.foreign_runs
REAL_IS_SUPPORTED = check.is_supported


def runs_not_after_a_letter(text):
    return [(start, end) for start, end in REAL_FOREIGN_RUNS(text) if not (start > 0 and text[start - 1].isalpha())]


def runs_without_ascii_digits(text):
    """Each number character outside ASCII on its own, with no ASCII digit beside it."""
    return [(index, index + 1) for index, char in enumerate(text) if check.is_foreign_number(char)]


def tokens_keep_ascii_inside_a_run(text):
    runs = [check.Token("unreadable", check.named(text[s:e]), s, e, note=check.NOTE_DIGITS)
            for s, e in check.foreign_runs(text)]
    return sorted(runs + check.ascii_tokens(text), key=lambda token: token.start)


def run_found_as_text(token, support):
    if token.note == check.NOTE_DIGITS and any(token.text in check.named(text) for text in support.texts):
        return True
    return REAL_IS_SUPPORTED(token, support)


def runs_of_the_first_paragraph(text):
    return REAL_FOREIGN_RUNS(text.split("\n\n")[0])


def refused_only_between_two_digits(run):
    """A hidden character is refused only with an ASCII digit on both sides, never at the start or end of a number."""
    if any(check.is_foreign_number(char) for char in run):
        return True
    digit = ("0" <= run[:1] <= "9") and ("0" <= run[-1:] <= "9")
    return digit and any(check.is_hidden(char) for char in run)


def refused_away_from_digits(run):
    """Any hidden character is refused, even one that touches no digit."""
    return any(check.is_foreign_number(char) or check.is_hidden(char) for char in run)


REAL_IS_HIDDEN = check.is_hidden


def is_noncharacter(char):
    code = ord(char)
    return 0xFDD0 <= code <= 0xFDEF or (code & 0xFFFE) == 0xFFFE


def hidden_noncharacters_only(char):
    """An unassigned code point is hidden only when it is a noncharacter."""
    return REAL_IS_HIDDEN(char) and not (
        unicodedata.category(char) == "Cn" and not is_noncharacter(char) and not check.is_default_ignorable(char)
    )


def hidden_below_plane_16(char):
    """An unassigned code point is hidden only below U+100000."""
    return REAL_IS_HIDDEN(char) and not (
        unicodedata.category(char) == "Cn" and ord(char) >= 0x100000 and not check.is_default_ignorable(char)
    )


REAL_IS_RUN_CHAR = check.is_run_char


def separator_is_a_run_char(char):
    """A space other than U+0020 joins a run anywhere, not only between two ASCII digits."""
    return REAL_IS_RUN_CHAR(char) or check.is_separator_space(char)


def separator_note_for_every_space(run):
    """The note before #346: a line or paragraph separator gets the note for any other separator space."""
    if any(check.is_foreign_number(char) or check.is_hidden(char) for char in run):
        return check.NOTE_DIGITS
    return check.NOTE_SEPARATOR


def line_break_note_for_every_space(run):
    """A space other than U+0020 gets the line break note, not only U+2028 and U+2029."""
    if any(check.is_foreign_number(char) or check.is_hidden(char) for char in run):
        return check.NOTE_DIGITS
    return check.NOTE_LINE_BREAK


REAL_SEPARATOR_END = check.separator_end


def line_separator_is_a_run_char(char):
    """U+2028 and U+2029 join a run anywhere, not only between two ASCII digits."""
    return REAL_IS_RUN_CHAR(char) or char in check.LINE_SEPARATORS


def line_separator_beside_one_digit(text, index):
    """U+2028 and U+2029 join a run when an ASCII digit is on either side, not on both."""
    joined = REAL_SEPARATOR_END(text, index)
    if joined != index:
        return joined
    end = index
    while end < len(text) and check.is_separator_space(text[end]):
        end += 1
    if end == index or index == 0 or end == len(text):
        return index
    if not any(char in check.LINE_SEPARATORS for char in text[index:end]):
        return index
    if "0" <= text[index - 1] <= "9" or "0" <= text[end] <= "9":
        return end
    return index


def line_separator_not_joined_before_a_comma_or_dot(text, index):
    joined = REAL_SEPARATOR_END(text, index)
    if joined != index and text[joined] in ",.":
        return index
    return joined


def line_separator_not_joined_after_a_sign(text, index):
    joined = REAL_SEPARATOR_END(text, index)
    if joined != index and text[index - 1] in check.SIGNS:
        return index
    return joined


def line_separator_not_joined_after_a_comma_or_dot(text, index):
    """#355: U+2028 and U+2029 are joined before a comma or a dot but not after one."""
    joined = REAL_SEPARATOR_END(text, index)
    if joined != index and text[index - 1] in ",.":
        return index
    return joined


def line_separator_joined_before_a_comma_with_no_digit_after(text, index):
    """#355: U+2028 and U+2029 before a comma or a dot join with no digit after the comma or the dot."""
    joined = REAL_SEPARATOR_END(text, index)
    if joined != index:
        return joined
    end = index
    while end < len(text) and check.is_separator_space(text[end]):
        end += 1
    if end == index or index == 0 or end == len(text):
        return index
    if any(char in check.LINE_SEPARATORS for char in text[index:end]) and "0" <= text[index - 1] <= "9" and text[end] in ",.":
        return end
    return index


def any_space_joined_beside_a_comma_or_a_sign(text, index):
    """#355: the U+2028 and U+2029 test is dropped, so any separator space joins beside a comma, a dot or a sign."""
    joined = REAL_SEPARATOR_END(text, index)
    if joined != index:
        return joined
    end = index
    while end < len(text) and check.is_separator_space(text[end]):
        end += 1
    if end == index or index == 0 or end == len(text):
        return index
    before, after = text[index - 1], text[end]
    if "0" <= after <= "9" and before in check.SIGNS:
        return end
    if "0" <= before <= "9" and after in ",." and end + 1 < len(text) and "0" <= text[end + 1] <= "9":
        return end
    if before in ",." and index >= 2 and "0" <= text[index - 2] <= "9" and "0" <= after <= "9":
        return end
    return index


def digits_note_after_the_line_break_note(run):
    """#355: the line break note is checked before the digits note."""
    if any(char in check.LINE_BREAKS for char in run):
        return check.NOTE_LINE_BREAK
    if any(check.is_foreign_number(char) or check.is_hidden(char) for char in run):
        return check.NOTE_DIGITS
    return check.NOTE_SEPARATOR


def line_break_note_for_the_separators_only(run):
    """The note before #355: U+0085, VT and FF are hidden controls and get the digits note."""
    if any(check.is_foreign_number(char) or check.is_hidden(char) for char in run):
        return check.NOTE_DIGITS
    if any(char in check.LINE_SEPARATORS for char in run):
        return check.NOTE_LINE_BREAK
    return check.NOTE_SEPARATOR


def line_separator_gap(text, index):
    """The end of the spaces at index when one is U+2028 or U+2029, else index (the gap the earlier rules join)."""
    end = index
    while end < len(text) and check.is_separator_space(text[end]):
        end += 1
    if end == index or index == 0 or end == len(text):
        return index
    if not any(char in check.LINE_SEPARATORS for char in text[index:end]):
        return index
    return end


def comma_gap_joins_with_no_digit_after(text, index):
    """#355: a comma or a dot that has a digit before it joins a line separator with no digit after the space."""
    joined = REAL_SEPARATOR_END(text, index)
    if joined != index:
        return joined
    end = line_separator_gap(text, index)
    if end != index and text[index - 1] in ",." and index >= 2 and "0" <= text[index - 2] <= "9":
        return end
    return index


def sign_then_dot_not_joined(text, index):
    """#355: the sign test takes a digit and not a dot and a digit."""
    joined = REAL_SEPARATOR_END(text, index)
    if joined != index and text[index - 1] in check.SIGNS and text[joined] == ".":
        return index
    return joined


def hidden_character_not_in_a_gap(text, index):
    """#355: a gap holds separator spaces only, so a hidden character next to a line separator is its own gap."""
    joined = REAL_SEPARATOR_END(text, index)
    if joined != index and any(check.is_hidden(char) for char in text[index:joined]):
        return index
    return joined


def dot_with_no_digit_before_not_joined(text, index):
    """#355: a dot joins a line separator and a digit only when a digit is before the dot."""
    joined = REAL_SEPARATOR_END(text, index)
    if joined != index and text[index - 1] == "." and not (index >= 2 and "0" <= text[index - 2] <= "9"):
        return index
    return joined


def dot_after_a_letter_joins(text, index):
    """#355: a dot after a letter joins a line separator and a digit, as the end of a sentence."""
    joined = REAL_SEPARATOR_END(text, index)
    if joined != index:
        return joined
    end = line_separator_gap(text, index)
    if end != index and text[index - 1] == "." and "0" <= text[end] <= "9":
        return end
    return index


def digit_before_gap_with_no_look_back(text, index):
    """#355: the join after a comma or a dot reads the character before the comma or the dot, not past a gap."""
    return check.is_digit(text, index)


def dot_after_a_character_joins(text, index, character):
    """#355: a dot after this character joins a line separator and a digit, as it does after a digit or at the start."""
    joined = REAL_SEPARATOR_END(text, index)
    if joined != index:
        return joined
    end = line_separator_gap(text, index)
    if end != index and index >= 2 and text[index - 1] == "." and text[index - 2] == character and "0" <= text[end] <= "9":
        return end
    return index


def dot_after_an_underscore_joins(text, index):
    return dot_after_a_character_joins(text, index, "_")


def dot_after_a_dot_joins(text, index):
    return dot_after_a_character_joins(text, index, ".")


def dot_rule_with_no_start_of_text_guard(text, index):
    """#355: the dot rule reads text[index - 2] with no index >= 2 test, so a dot at the start reads the last character."""
    joined = REAL_SEPARATOR_END(text, index)
    if joined != index and index == 1 and text[0] == "." and (text[-1].isalnum() or text[-1] in "_."):
        return index
    return joined


def is_digit_with_no_lower_bound(text, index):
    """#355: is_digit with no 0 <= index test, so index -1 reads the last character of the text."""
    return index < len(text) and "0" <= text[index] <= "9"


def line_break_note_over_another_hidden_character(run):
    """#355: the line break note wins over a hidden character that is not a line break character."""
    if any(check.is_foreign_number(char) for char in run):
        return check.NOTE_DIGITS
    if any(char in check.LINE_BREAKS for char in run):
        return check.NOTE_LINE_BREAK
    if any(check.is_hidden(char) for char in run):
        return check.NOTE_DIGITS
    return check.NOTE_SEPARATOR


def context_with_line_separators_as_spaces(text, token):
    window = text[max(0, token.start - check.CONTEXT_SIDE):token.end + check.CONTEXT_SIDE]
    for char in check.LINE_SEPARATORS:
        window = window.replace(char, " ")
    return " ".join(check.named(window).split())


def c1_control_only(char):
    return ord(char) > 127 and unicodedata.category(char) == "Cc" and char not in check.VISIBLE_CONTROLS


def ascii_control_only(char):
    return ord(char) <= 127 and unicodedata.category(char) == "Cc" and char not in check.VISIBLE_CONTROLS


def context_split_before_naming(text, token):
    start = max(0, token.start - check.CONTEXT_SIDE)
    return check.named(" ".join(text[start:token.end + check.CONTEXT_SIDE].split()))


def context_as_written(text, token):
    return " ".join(text[max(0, token.start - check.CONTEXT_SIDE):token.end + check.CONTEXT_SIDE].split())


DEFECTS = [
    ("a number inside an identifier counts", "TOKEN_PATTERN", NUMBER_INSIDE_IDENTIFIER),
    ("a hyphen after a digit is a minus sign", "TOKEN_PATTERN", HYPHEN_IS_MINUS),
    ("a number with letters straight after it is skipped", "is_identifier_glue", lambda glue: bool(glue)),
    ("a dotted version is read as numbers", "TOKEN_PATTERN", NO_DOTTED),
    ("a report number must equal a data number exactly", "rounds_to", rounds_to_exactly),
    ("rounding goes both ways", "rounds_to", rounds_both_ways),
    ("a data number is cut off and not rounded", "rounded", lambda value, precision: value.quantize(
        check.Decimal(1).scaleb(-precision), rounding=ROUND_DOWN, context=check.CONTEXT)),
    ("a tie rounds to the even number", "rounded", lambda value, precision: value.quantize(
        check.Decimal(1).scaleb(-precision), rounding=ROUND_HALF_EVEN, context=check.CONTEXT)),
    ("the sign is ignored", "rounds_to", ignores_sign),
    ("a percentage never matches a fraction", "rounds_to", no_fraction),
    ("a number without a percent sign matches a fraction", "rounds_to", fraction_without_a_sign),
    ("a percentage also matches the data divided by 100", "rounds_to", percent_both_ways),
    ("numbers inside data strings are not read", "add_text_method", keep_text_only),
    ("only the top level of the data is read", "collect_data", top_level_only),
    ("dates and times are not checked", "text_found", lambda token, texts: True),
    ("a date or time matches inside a longer one", "text_found", text_anywhere),
    ("an unsupported number lets the work continue", "continues", unsupported_is_fine),
    ("numbers_required is ignored", "continues", numbers_required_is_ignored),
    ("numbers_required stops a report that has numbers", "continues", numbers_required_stops_every_report),
    ("a report with no numbers is ok", "status_for", no_numbers_is_ok),
    ("an unsupported number is called a precondition", "status_for", unsupported_is_precondition),
    ("an unsupported number is called unavailable", "status_for", unsupported_is_unavailable),
    ("a blank report passes", "report_problem", lambda doc: None),
    ("an unknown field is accepted", "unknown_fields", lambda doc: []),
    ("the allow list is ignored", "add_allowed", lambda support, allow_texts: None),
    ("NaN in the data is accepted", "refuse_constant", lambda name: 0),
    ("a check that cannot answer lets the work continue", "failure_document", fail_open),
    ("the context is 5 characters on each side", "CONTEXT_SIDE", 5),
    ("the context keeps line breaks", "context_of", context_with_newlines),
    ("a magnitude after a number is dropped", "magnitude", lambda glue, text, end: (0, end)),
    ("a percentage matches any data number scaled by 100", "is_fraction", lambda value: True),
    ("the length of a list is not a supported number", "add_list_length_method", lambda self, items: None),
    ("a slashed date is read as two numbers", "TOKEN_PATTERN", NO_SLASH),
    ("a long string in the data is read", "LONG_STRING", 10 ** 9),
    ("a rounded whole number needs no about", "is_approximate", lambda before: True),
    ("about never allows a rounded whole number", "is_approximate", lambda before: False),
    ("a percent after a space or as a word is not read", "TOKEN_PATTERN", PERCENT_SIGN_ONLY),
    ("a product year is read as a number", "is_product_year", lambda before, digits: False),
    ("an ordinal is read as a number", "is_ordinal", lambda glue: False),
    ("the minus sign U+2212 is positive", "parse_number", unicode_minus_is_positive),
    ("an en dash after a space is positive", "TOKEN_PATTERN", NO_EN_DASH),
    ("a plus sign is a minus sign", "parse_number", plus_is_minus),
    ("a sign in a data string is dropped", "add_text_method", data_string_loses_the_sign),
    ("a percent in a data string also adds the fraction", "add_text_method", data_string_percent_adds_the_fraction),
    ("object keys are read", "collect_data", collect_with_keys),
    ("true and false are 1 and 0", "collect_data", collect_with_booleans),
    ("a comma before any digits is a separator", "TOKEN_PATTERN", COMMA_BEFORE_ANY_DIGITS),
    ("the digit after the last separator group is not checked", "TOKEN_PATTERN", NO_SEPARATOR_LOOK_AHEAD),
    ("a time matches the tail of a longer one after a colon", "text_found", text_found_after_a_colon),
    ("a version matches the start of a longer one", "text_found", text_found_before_a_longer_one),
    ("the allow list gives numbers only", "add_allowed", allow_numbers_only),
    ("the ignore list is not read", "blank_ignored", lambda report, ignore_texts: report),
    ("a name with no letter is blanked too", "blank_ignored", blanking_without("letter")),
    # Round 2 of PR 23.
    ("a name with no digit is blanked too", "blank_ignored", blanking_without("digit")),
    ("a name is blanked inside a word", "blank_ignored", blanking_without("edges")),
    ("the shortest name is blanked first", "blank_ignored", blanking_without("longest_first")),
    # Round 3 of PR 23.
    ("a dot or a comma inside a number is the edge of a word", "touches_a_word", word_edge_is_a_letter_or_digit_only),
    ("a full stop after a name is part of the word", "touches_a_word", word_edge_takes_any_dot_or_comma),
    # #48.
    ("only a dot or a comma joins a hit to a number", "touches_a_word", word_edge_with_the_joiner_list),
    ("a token across the start of a hit is not seen", "touches_a_word", word_edge_without_a_token_edge("start")),
    ("a token across the end of a hit is not seen", "touches_a_word", word_edge_without_a_token_edge("end")),
    ("a dot or a comma with a digit beyond it is an edge", "touches_a_word", word_edge_without_the_dot_or_comma_test),
    ("only a dot or a comma sees a number across the end of a hit", "touches_a_word", word_edge_without_the_end_token_test),
    ("an ignored name is blanked with spaces", "blank_ignored", blanking_with_spaces),
    ("the punctuation of an ignored name is blanked too", "blank_ignored", blanking_every_character),
    ("a name is found inside the blank of an earlier name", "blank_ignored", blanking_in_the_current_report),
    ("the punctuation of an ignored name stays as written", "blank_ignored", blanking_keeping_the_punctuation),
    ("a default ignorable character of a name is an underscore", "blank_ignored",
     blanking_a_default_ignorable_as_a_word_character),
    ("the unsupported list stops at ten", "unsupported_entries", lambda report, missing: REAL_ENTRIES(report, missing[:10])),
    ("a UTF-8 file with a byte order mark is refused", "decode", decode_without_a_byte_order_mark),
    ("a time after T in a time stamp is read as numbers", "TOKEN_PATTERN", NO_TIME_AFTER_T),
    ("a data number below one half rounds up", "rounded", lambda value, precision: value.quantize(
        check.Decimal(1).scaleb(-precision), rounding=ROUND_UP, context=check.CONTEXT)),
    ("a list marker is read as a number", "LIST_MARKER", re.compile(r"(?!)")),
    ("a month-name date is read as numbers", "TOKEN_PATTERN", NO_MONTH_DATE),
    ("a month then a day is not read as a date", "TOKEN_PATTERN", NO_MONTH_FIRST),
    ("a day then a month is not read as a date", "TOKEN_PATTERN", NO_DAY_FIRST),
    ("a clock time is read as a number", "TOKEN_PATTERN", NO_CLOCK),
    ("scientific notation is skipped", "TOKEN_PATTERN", NO_EXPONENT),
    ("a number word is skipped", "TOKEN_PATTERN", NO_NUMBER_WORDS),
    ("a number word inside a magnitude is listed again", "overlaps", lambda start, consumed_to: False),
    ("a time before a colon is read as numbers", "TOKEN_PATTERN", TIME_REFUSES_ANY_COLON),
    ("a date before a colon is read as numbers", "TOKEN_PATTERN", DATE_REFUSES_A_COLON),
    ("a time takes a colon and a digit after it", "TOKEN_PATTERN", TIME_TAKES_A_COLON_AND_A_DIGIT),
    ("a fraction is cut before a colon", "TOKEN_PATTERN", FRACTION_CUT_BEFORE_A_COLON),
    ("a time needs a space after a colon", "TOKEN_PATTERN", TIME_NEEDS_A_SPACE_AFTER_A_COLON),
    ("a time with a fraction before a colon and a digit is cut back", "TOKEN_PATTERN", TIME_TAKES_A_DOT_AND_A_DIGIT),
    ("a fraction follows only the seconds", "TOKEN_PATTERN", FRACTION_ONLY_AFTER_SECONDS),
    ("a decimal digit outside ASCII is read as nothing", "NUMBER_CATEGORIES", frozenset(("Nl", "No"))),
    ("only full-width digits are refused", "is_foreign_number", lambda char: 0xFF10 <= ord(char) <= 0xFF19),
    ("a number character after a letter is skipped", "foreign_runs", runs_not_after_a_letter),
    ("a letter number is read as nothing", "NUMBER_CATEGORIES", frozenset(("Nd", "No"))),
    ("an other number is read as nothing", "NUMBER_CATEGORIES", frozenset(("Nd", "Nl"))),
    ("the ASCII digits beside a run are left out of it", "foreign_runs", runs_without_ascii_digits),
    ("an ASCII number or time inside a run is still read", "find_tokens", tokens_keep_ascii_inside_a_run),
    ("every character outside ASCII is refused", "is_foreign_number", lambda char: ord(char) > 127),
    ("a run that the data holds as text is supported", "is_supported", run_found_as_text),
    ("the context holds the character as written", "context_of", context_as_written),
    ("only the Basic Multilingual Plane is scanned", "is_foreign_number",
     lambda char: 127 < ord(char) < 0x10000 and unicodedata.category(char) in check.NUMBER_CATEGORIES),
    ("only the first paragraph is scanned", "foreign_runs", runs_of_the_first_paragraph),
    ("a format character inside a number is read as nothing", "HIDDEN_CATEGORIES", frozenset(("Mn", "Me", "Co", "Cn", "Cs"))),
    ("a nonspacing mark inside a number is read as nothing", "HIDDEN_CATEGORIES", frozenset(("Cf", "Me", "Co", "Cn", "Cs"))),
    ("an enclosing mark after a number is read as nothing", "HIDDEN_CATEGORIES", frozenset(("Cf", "Mn", "Co", "Cn", "Cs"))),
    ("a hidden character is refused only between two digits", "is_refused_run", refused_only_between_two_digits),
    ("a hidden character away from digits is refused", "is_refused_run", refused_away_from_digits),
    ("a default ignorable letter or unassigned character is read as nothing", "DEFAULT_IGNORABLE", ()),
    ("a Hangul filler is a letter of a word", "word_view", lambda text: text),
    ("a space other than U+0020 between digits is read as a space", "is_separator_space", lambda char: False),
    ("a line or paragraph separator between digits is read as a space", "SEPARATOR_EXTRA", frozenset(("\u2800",))),
    ("a space other than U+0020 is refused away from digits", "is_run_char", separator_is_a_run_char),
    ("a line or paragraph separator is refused away from digits", "is_run_char", line_separator_is_a_run_char),
    ("a line or paragraph separator is refused beside one digit", "separator_end", line_separator_beside_one_digit),
    ("the context writes a line or paragraph separator as a space", "context_of", context_with_line_separators_as_spaces),
    ("a line or paragraph separator is not refused before a comma or a dot", "separator_end", line_separator_not_joined_before_a_comma_or_dot),
    ("a line or paragraph separator is not refused after a sign", "separator_end", line_separator_not_joined_after_a_sign),
    ("a line or paragraph separator is not refused after a comma or a dot", "separator_end", line_separator_not_joined_after_a_comma_or_dot),
    ("a line or paragraph separator before a comma joins with no digit after the comma", "separator_end", line_separator_joined_before_a_comma_with_no_digit_after),
    ("a no-break space joins beside a comma, a dot or a sign", "separator_end", any_space_joined_beside_a_comma_or_a_sign),
    ("the line break note is checked before the digits note", "run_note", digits_note_after_the_line_break_note),
    ("the signs for a line or paragraph separator are the hyphen and the plus sign only", "SIGNS", "-+"),
    ("a line or paragraph separator after a comma joins with no digit after the space", "separator_end", comma_gap_joins_with_no_digit_after),
    ("a sign then a line or paragraph separator then a dot is not refused", "separator_end", sign_then_dot_not_joined),
    ("a hidden character next to a line separator is not in the gap", "separator_end", hidden_character_not_in_a_gap),
    ("a line or paragraph separator after a dot with no digit before it is not refused", "separator_end", dot_with_no_digit_before_not_joined),
    ("a line or paragraph separator after a dot that follows a letter is refused", "separator_end", dot_after_a_letter_joins),
    ("the after-comma-or-dot join with no look back past a gap", "digit_before_gap", digit_before_gap_with_no_look_back),
    ("a line or paragraph separator after a dot that follows an underscore is refused", "separator_end", dot_after_an_underscore_joins),
    ("a line or paragraph separator after a dot that follows a dot is refused", "separator_end", dot_after_a_dot_joins),
    ("the dot rule has no test for the start of the text", "separator_end", dot_rule_with_no_start_of_text_guard),
    ("is_digit has no lower bound", "is_digit", is_digit_with_no_lower_bound),
    ("the line break note wins over a hidden character that is not a line break", "run_note", line_break_note_over_another_hidden_character),
    ("a plus sign is not a sign for a line or paragraph separator", "SIGNS", "-"),
    ("only U+2028 and U+2029 get the line break note", "run_note", line_break_note_for_the_separators_only),
    ("a line or paragraph separator gets the note for any separator space", "run_note", separator_note_for_every_space),
    ("every separator space gets the line break note", "run_note", line_break_note_for_every_space),
    ("an ASCII control character is read as nothing", "is_control", c1_control_only),
    ("a C1 control character is read as nothing", "is_control", ascii_control_only),
    ("a text in ASCII is not scanned for hidden characters", "needs_scan", lambda text: not text.isascii()),
    ("tab, LF and CR are hidden characters", "VISIBLE_CONTROLS", frozenset()),
    ("the context joins white space before it names characters", "context_of", context_split_before_naming),
    ("a private-use character inside a number is read as nothing", "HIDDEN_CATEGORIES", frozenset(("Cf", "Mn", "Me", "Cn", "Cs"))),
    ("an unassigned code point inside a number is read as nothing", "HIDDEN_CATEGORIES", frozenset(("Cf", "Mn", "Me", "Co", "Cs"))),
    ("a lone surrogate inside a number is read as nothing", "HIDDEN_CATEGORIES", frozenset(("Cf", "Mn", "Me", "Co", "Cn"))),
    ("only the noncharacters of the unassigned code points are hidden", "is_hidden", hidden_noncharacters_only),
    ("an unassigned code point is hidden only below U+100000", "is_hidden", hidden_below_plane_16),
    ("a lone surrogate in the output stops the check with no document", "utf8_bytes", lambda text: text.encode("utf-8")),
]


# The case that each planted defect must fail. A defect that only fails some other case, or
# that crashes the check, is not caught for its own reason.
CAUGHT_BY = {
    "a number inside an identifier counts": "identifiers-do-not-count",
    "a hyphen after a digit is a minus sign": "range-is-not-negative",
    "a number with letters straight after it is skipped": "unit-written-with-the-number",
    "a dotted version is read as numbers": "dotted-version-matches-as-text",
    "a report number must equal a data number exactly": "rounding-allowed",
    "rounding goes both ways": "rounding-refused-more-precise",
    "a data number is cut off and not rounded": "rounding-refused-truncation",
    "a tie rounds to the even number": "rounding-half-up",
    "the sign is ignored": "sign-lost",
    "a percentage never matches a fraction": "percentage-fraction",
    "a number without a percent sign matches a fraction": "percentage-fraction-needs-the-sign",
    "a percentage also matches the data divided by 100": "percentage-not-reverse",
    "numbers inside data strings are not read": "numbers-in-data-strings",
    "only the top level of the data is read": "numbers-in-data-strings",
    "dates and times are not checked": "dates-and-times-match-as-text",
    "a date or time matches inside a longer one": "time-must-match-as-written",
    "an unsupported number lets the work continue": "invented-number",
    "a report with no numbers is ok": "empty-report",
    "an unsupported number is called a precondition": "invented-number",
    "a blank report passes": "blank-report",
    "an unknown field is accepted": "bad-input-unknown-field",
    "the allow list is ignored": "allow-supplies-a-number",
    "NaN in the data is accepted": "bad-input-nan",
    "a check that cannot answer lets the work continue": CRASH_RULE,
    "the context is 5 characters on each side": "context-around-the-number",
    "the context keeps line breaks": "context-around-the-number",
    "a magnitude after a number is dropped": "magnitude-is-not-dropped",
    "a percentage matches any data number scaled by 100": "percentage-needs-a-fraction",
    "the length of a list is not a supported number": "list-length-supports-a-count",
    "a slashed date is read as two numbers": "slashed-date-is-not-two-numbers",
    "a long string in the data is read": "long-string-is-not-read",
    "a rounded whole number needs no about": "rounded-whole-number-needs-about",
    "about never allows a rounded whole number": "rounded-whole-number-after-about",
    "a percent after a space or as a word is not read": "percent-word-and-space",
    "a product year is read as a number": "product-year-is-skipped",
    "an ordinal is read as a number": "ordinals-are-skipped",
    "numbers_required is ignored": "numbers-required-stops-empty",
    "numbers_required stops a report that has numbers": "numbers-required-continues-with-numbers",
    "an unsupported number is called unavailable": "invented-number",
    "the minus sign U+2212 is positive": "unicode-minus",
    "an en dash after a space is positive": "en-dash-after-a-space-is-a-minus",
    "a plus sign is a minus sign": "plus-is-not-minus",
    "a sign in a data string is dropped": "sign-in-data-string",
    "a percent in a data string also adds the fraction": "percent-in-data-string-not-scaled",
    "object keys are read": "keys-are-not-read",
    "true and false are 1 and 0": "booleans-are-not-numbers",
    "a comma before any digits is a separator": "separator-needs-three-digits",
    "the digit after the last separator group is not checked": "separator-needs-three-digits",
    "a time matches the tail of a longer one after a colon": "text-found-needs-a-clean-start",
    "a version matches the start of a longer one": "version-must-match-whole",
    "the allow list gives numbers only": "allow-supplies-a-date",
    "the ignore list is not read": "ignore-blanks-a-name-with-digits",
    "a name with no letter is blanked too": "ignore-does-not-blank-a-name-with-no-letter",
    "a name with no digit is blanked too": "ignore-name-million-leaves-a-magnitude-word",
    "a name is blanked inside a word": "ignore-name-does-not-hide-the-end-of-a-word",
    "the shortest name is blanked first": "ignore-a-name-that-holds-another-is-blanked-whole",
    "a dot or a comma inside a number is the edge of a word": "ignore-name-does-not-cut-a-decimal-before-a-magnitude",
    "a full stop after a name is part of the word": "ignore-name-before-a-full-stop-is-blanked",
    "only a dot or a comma joins a hit to a number": "ignore-name-does-not-cut-a-number-that-starts-with-a-dot",
    "a token across the start of a hit is not seen": "ignore-name-does-not-cut-a-number-that-starts-with-a-dot",
    "a token across the end of a hit is not seen": "ignore-name-that-ends-inside-a-number-is-not-blanked",
    "a dot or a comma with a digit beyond it is an edge": "ignore-name-does-not-cut-a-number-with-a-decimal-comma",
    "only a dot or a comma sees a number across the end of a hit": "ignore-name-does-not-cut-the-head-of-a-slashed-pair",
    "an ignored name is blanked with spaces": "ignore-name-before-a-rounded-number-does-not-make-it-approximate",
    "the punctuation of an ignored name is blanked too": "ignore-name-with-a-punctuation-edge-keeps-the-hyphen-before-a-number",
    "a name is found inside the blank of an earlier name": "ignore-name-does-not-match-inside-the-blank-of-another-name",
    "the punctuation of an ignored name stays as written": "ignore-name-ending-in-a-tilde-does-not-make-a-number-approximate",
    "a default ignorable character of a name is an underscore": "ignore-name-ending-in-a-hangul-filler-keeps-the-minus-before-a-number",
    "the unsupported list stops at ten": "many-unsupported",
    "a UTF-8 file with a byte order mark is refused": BOM_RULE,
    "a time after T in a time stamp is read as numbers": "timestamp-in-report",
    "a data number below one half rounds up": "rounding-below-half",
    "a list marker is read as a number": "list-marker-is-not-a-number",
    "a month-name date is read as numbers": "month-day-is-text",
    "a month then a day is not read as a date": "month-day-is-text",
    "a day then a month is not read as a date": "day-month-year-is-text",
    "a clock time is read as a number": "clock-time-is-text",
    "scientific notation is skipped": "scientific-notation",
    "a number word is skipped": "number-words",
    "a number word inside a magnitude is listed again": "number-words",
    "a time before a colon is read as numbers": "time-before-a-colon-is-a-time",
    "a date before a colon is read as numbers": "date-and-number-before-each-punctuation-mark",
    "a time takes a colon and a digit after it": "time-before-a-colon-and-a-digit-is-numbers",
    "a fraction is cut before a colon": "time-with-a-fraction-before-a-colon-is-read-whole",
    "a fraction follows only the seconds": "time-of-minutes-with-a-fraction-is-one-time",
    "a time needs a space after a colon": "time-before-a-colon-at-the-end-of-a-line",
    "a time with a fraction before a colon and a digit is cut back": "time-with-a-fraction-before-a-colon-and-a-digit-is-numbers",
    "a decimal digit outside ASCII is read as nothing": "non-ascii-full-width-digits-are-refused",
    "only full-width digits are refused": "non-ascii-arabic-indic-digits-are-refused",
    "a number character after a letter is skipped": "non-ascii-superscript-after-a-word-is-refused",
    "a letter number is read as nothing": "non-ascii-roman-numeral-is-refused",
    "an other number is read as nothing": "non-ascii-circled-digit-is-refused",
    "the ASCII digits beside a run are left out of it": "non-ascii-digit-and-the-ascii-digits-touching-it-are-one-refused-run",
    "an ASCII number or time inside a run is still read": "non-ascii-digit-and-the-ascii-digits-touching-it-are-one-refused-run",
    "every character outside ASCII is refused": "non-ascii-letters-are-not-numbers",
    "a run that the data holds as text is supported": "non-ascii-digits-are-refused-even-when-the-data-holds-the-same-text",
    "the context holds the character as written": "non-ascii-full-width-digits-are-refused",
    "only the Basic Multilingual Plane is scanned": "non-ascii-digit-outside-the-basic-plane-is-refused",
    "only the first paragraph is scanned": "non-ascii-digit-in-the-second-paragraph-is-refused",
    "a format character inside a number is read as nothing": "hidden-format-character-outside-the-ignorable-list-is-refused",
    "a nonspacing mark inside a number is read as nothing": "hidden-combining-accent-on-a-digit-is-refused",
    "an enclosing mark after a number is read as nothing": "hidden-mark-at-the-end-of-a-number-is-refused",
    "a hidden character is refused only between two digits": "hidden-mark-at-the-end-of-a-number-is-refused",
    "a hidden character away from digits is refused": "hidden-characters-away-from-digits-are-not-refused",
    "a default ignorable letter or unassigned character is read as nothing": "hidden-hangul-filler-u3164-beside-digits-is-refused",
    "a Hangul filler is a letter of a word": "hidden-hangul-filler-before-a-sign-or-a-dot-is-not-a-letter",
    "a space other than U+0020 between digits is read as a space": "separator-narrow-no-break-space-between-digits-is-refused",
    "a line or paragraph separator between digits is read as a space": "separator-line-and-paragraph-separators-between-digits-are-refused",
    "a space other than U+0020 is refused away from digits": "separator-spaces-away-from-digits-are-not-refused",
    "a line or paragraph separator is refused away from digits": "separator-spaces-away-from-digits-are-not-refused",
    "a line or paragraph separator is refused beside one digit": "separator-spaces-away-from-digits-are-not-refused",
    "the context writes a line or paragraph separator as a space": "separator-line-and-paragraph-separators-between-digits-are-refused",
    "a line or paragraph separator is not refused before a comma or a dot": "separator-line-and-paragraph-separators-beside-a-comma-a-dot-or-a-sign-are-refused",
    "a line or paragraph separator is not refused after a sign": "separator-line-and-paragraph-separators-beside-a-comma-a-dot-or-a-sign-are-refused",
    "a line or paragraph separator is not refused after a comma or a dot": "separator-line-and-paragraph-separators-after-a-comma-or-a-dot-are-refused",
    "a line or paragraph separator before a comma joins with no digit after the comma": "separator-line-separator-before-a-comma-with-no-digit-after-it-is-not-refused",
    "a no-break space joins beside a comma, a dot or a sign": "separator-no-break-space-after-a-sign-is-not-refused",
    "the line break note is checked before the digits note": "separator-line-separator-and-a-full-width-digit-get-the-digits-note",
    "the signs for a line or paragraph separator are the hyphen and the plus sign only": "separator-line-separator-after-a-minus-and-an-en-dash-is-refused",
    "a line or paragraph separator after a comma joins with no digit after the space": "separator-line-separator-after-a-comma-needs-a-digit-after-it",
    "a sign then a line or paragraph separator then a dot is not refused": "separator-line-and-paragraph-separators-after-a-comma-or-a-dot-are-refused",
    "a hidden character next to a line separator is not in the gap": "separator-two-invisible-characters-in-a-row-are-refused",
    "a line or paragraph separator after a dot with no digit before it is not refused": "separator-line-separator-after-a-dot-with-no-digit-before-it-is-refused",
    "a line or paragraph separator after a dot that follows a letter is refused": "separator-line-separator-after-the-end-of-a-sentence-is-not-refused",
    "the after-comma-or-dot join with no look back past a gap": "separator-line-separators-on-both-sides-of-a-comma-are-refused",
    "a line or paragraph separator after a dot that follows an underscore is refused": "separator-line-separator-after-a-comma-at-the-start-or-a-dot-after-an-underscore-or-a-dot-is-not-refused",
    "a line or paragraph separator after a dot that follows a dot is refused": "separator-line-separator-after-a-comma-at-the-start-or-a-dot-after-an-underscore-or-a-dot-is-not-refused",
    "the dot rule has no test for the start of the text": "separator-line-separator-after-a-dot-at-the-start-of-the-text-is-refused",
    "is_digit has no lower bound": "separator-line-separator-after-a-comma-at-the-start-or-a-dot-after-an-underscore-or-a-dot-is-not-refused",
    "the line break note wins over a hidden character that is not a line break": "separator-line-break-note-gives-way-to-another-hidden-character",
    "a plus sign is not a sign for a line or paragraph separator": "separator-line-separator-after-a-plus-sign-is-refused",
    "only U+2028 and U+2029 get the line break note": "hidden-line-break-controls-between-digits-get-the-line-break-note",
    "a line or paragraph separator gets the note for any separator space": "separator-line-and-paragraph-separators-between-digits-are-refused",
    "every separator space gets the line break note": "separator-no-break-space-between-digits-is-refused",
    "an ASCII control character is read as nothing": "hidden-control-characters-in-ascii-beside-digits-are-refused",
    "a C1 control character is read as nothing": "hidden-c1-control-characters-beside-digits-are-refused",
    "a text in ASCII is not scanned for hidden characters": "hidden-control-characters-in-ascii-beside-digits-are-refused",
    "tab, LF and CR are hidden characters": "tab-line-feed-and-carriage-return-between-digits-are-not-hidden",
    "the context joins white space before it names characters": "hidden-c1-control-characters-beside-digits-are-refused",
    "a private-use character inside a number is read as nothing": "hidden-private-use-characters-beside-digits-are-refused",
    "an unassigned code point inside a number is read as nothing": "hidden-unassigned-code-points-beside-digits-are-refused",
    "only the noncharacters of the unassigned code points are hidden": "hidden-unassigned-code-points-beside-digits-are-refused",
    "an unassigned code point is hidden only below U+100000": "hidden-unassigned-code-points-beside-digits-are-refused",
    "a lone surrogate inside a number is read as nothing": "hidden-lone-surrogates-beside-digits-are-refused",
    "a lone surrogate in the output stops the check with no document": "lone-surrogate-in-an-unknown-field-name-gives-the-failure-document",
}


def plant(target, replacement):
    """A patch that puts one defect into check.py."""
    if target.endswith("_method"):
        return mock.patch.object(check.Support, target[: -len("_method")], replacement)
    return mock.patch.object(check, target, replacement)


class CaseTests(unittest.TestCase):
    def test_the_cases_folder_holds_every_case(self):
        self.assertGreaterEqual(len(CASES), MIN_CASES, [name for name, _ in CASES])

    def test_every_case_names_what_it_proves(self):
        for name, case in CASES:
            with self.subTest(case=name):
                self.assertTrue(case["description"].strip())

    def test_every_case_gives_its_expected_result(self):
        ran = 0
        for name, case in CASES:
            with self.subTest(case=name):
                code, output = run_text(case_text(case))
                self.assertEqual(case_problems(code, output, case["expect"]), [])
                ran += 1
        self.assertGreaterEqual(ran, MIN_CASES)

    def test_a_crash_inside_the_check_stops_the_work(self):
        self.assertEqual(crash_problems(), [])

    def test_an_unsupported_number_is_ok_with_continue_false_and_the_message_says_where_to_look(self):
        # The status says the check could look. continue and unsupported say what it found.
        code, output = run_text(case_text(dict(CASES)["invented-number.json"]))
        self.assertEqual((code, output["status"], output["continue"]), (1, "ok", False))
        self.assertIn("The check ran and the report failed it. Read the report.", output["messages"][0])

    def test_every_status_word_the_check_returns_has_a_case(self):
        seen = {case["expect"]["status"] for _, case in CASES}
        self.assertEqual(seen, {"ok", "empty", "precondition"})


class PlantedDefectTests(unittest.TestCase):
    def test_the_number_of_planted_defects(self):
        self.assertEqual(len(DEFECTS), PLANTED_DEFECTS)

    def test_no_file_of_the_component_holds_a_raw_line_or_paragraph_separator(self):
        # #346: a raw U+2028, U+2029 or U+0085 shows as nothing in a diff, so a case writes it as a JSON escape.
        paths = [os.path.join(CASES_DIR, name) for name in sorted(os.listdir(CASES_DIR))]
        paths += [os.path.join(HERE, name) for name in ("check.py", "test_check.py", "README.md")]
        for path in paths:
            with open(path, encoding="utf-8") as handle:
                raw = sorted({f"U+{ord(char):04X}" for char in handle.read() if char in "\u2028\u2029\x85"})
            with self.subTest(path=os.path.basename(path)):
                self.assertEqual(raw, [])

    def test_the_cases_find_nothing_without_a_defect(self):
        # The control for the next test: cases that always find a problem would catch every defect.
        self.assertEqual(all_problems(), [])

    def test_each_planted_defect_fails_a_case(self):
        for description, target, replacement in DEFECTS:
            with self.subTest(defect=description):
                with plant(target, replacement):
                    found = all_problems()
                self.assertTrue(found, f"the planted defect '{description}' passed every case")
                crashed = [name for name, problem in found if problem.startswith("status is 'error'")]
                self.assertEqual(crashed, [], f"the planted defect '{description}' crashed the check")
                caught_by = CAUGHT_BY[description]
                if caught_by not in RULES:
                    caught_by += ".json"
                self.assertIn(caught_by, {name for name, _ in found})

    def test_every_planted_defect_names_the_case_that_catches_it(self):
        self.assertEqual(sorted(CAUGHT_BY), sorted(description for description, *_ in DEFECTS))


class CommandLineTests(unittest.TestCase):
    def run_check(self, *args, stdin=b""):
        result = subprocess.run([sys.executable, CHECK, *args], input=stdin, capture_output=True)
        return result.returncode, json.loads(result.stdout.decode("utf-8"))

    def case_bytes(self, name):
        case = dict(CASES)[name + ".json"]
        return case_text(case).encode("utf-8")

    def test_a_clean_report_exits_0(self):
        code, output = self.run_check(stdin=self.case_bytes("clean-report"))
        self.assertEqual((code, output["continue"], output["status"]), (0, True, "ok"))

    def test_an_empty_report_exits_0(self):
        code, output = self.run_check(stdin=self.case_bytes("empty-report"))
        self.assertEqual((code, output["continue"], output["status"]), (0, True, "empty"))

    def test_an_empty_report_with_numbers_required_exits_1(self):
        code, output = self.run_check(stdin=self.case_bytes("numbers-required-stops-empty"))
        self.assertEqual((code, output["continue"], output["status"]), (1, False, "empty"))

    def test_an_unsupported_number_exits_1(self):
        code, output = self.run_check(stdin=self.case_bytes("invented-number"))
        self.assertEqual((code, output["continue"], output["unsupported"][0]["number"]), (1, False, "17"))

    def test_text_that_is_not_json_stops_with_json_output(self):
        code, output = self.run_check(stdin=b"this is not json")
        self.assertEqual((code, output["continue"], output["status"]), (1, False, "precondition"))

    def test_a_missing_input_file_stops(self):
        with tempfile.TemporaryDirectory() as folder:
            code, output = self.run_check(os.path.join(folder, "missing.json"))
        self.assertEqual((code, output["continue"], output["status"]), (1, False, "precondition"))

    def test_two_arguments_stop(self):
        code, output = self.run_check("a.json", "b.json")
        self.assertEqual((code, output["status"]), (1, "precondition"))

    def test_a_utf16_file_from_powershell_is_read(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "input.json")
            with open(path, "w", encoding="utf-16", newline="\r\n") as handle:
                handle.write(json.dumps({"data": {"n": 4}, "report": "4 sessions"}, indent=2))
            code, output = self.run_check(path)
        self.assertEqual((code, output["status"]), (0, "ok"))

    def test_a_utf8_file_with_a_byte_order_mark_is_read(self):
        # PowerShell 5 writes this form with -Encoding UTF8.
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "input.json")
            with open(path, "w", encoding="utf-8-sig", newline="\r\n") as handle:
                handle.write(json.dumps({"data": {"n": 4}, "report": "4 sessions"}, indent=2))
            code, output = self.run_check(path)
        self.assertEqual((code, output["status"]), (0, "ok"))

    def test_text_that_is_not_ascii_is_read_and_written_as_utf8(self):
        text = json.dumps({"data": {"n": 4}, "report": "café saw 5 sessions"}, ensure_ascii=False)
        result = subprocess.run([sys.executable, CHECK], input=text.encode("utf-8"), capture_output=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("café saw 5 sessions", result.stdout.decode("utf-8"))

    def test_a_code_page_without_the_characters_of_the_report_does_not_stop_the_output(self):
        # On Windows a pipe is read and written in the ANSI code page unless the check uses bytes.
        # cp1252 has no arrow, so printing one as text raises before any JSON is written.
        text = json.dumps({"data": {"n": 4}, "report": "Waits rose 900 µs → 4 ms."}, ensure_ascii=False)
        env = dict(os.environ, PYTHONIOENCODING="cp1252")
        env.pop("PYTHONUTF8", None)
        result = subprocess.run(
            [sys.executable, CHECK], input=text.encode("utf-8"), capture_output=True, env=env
        )
        output = json.loads(result.stdout.decode("utf-8"))
        self.assertEqual((result.returncode, output["status"], output["continue"]), (1, "ok", False))
        self.assertEqual([entry["number"] for entry in output["unsupported"]], ["900"])
        self.assertIn("900 µs → 4 ms", output["unsupported"][0]["context"])



if __name__ == "__main__":
    unittest.main()
