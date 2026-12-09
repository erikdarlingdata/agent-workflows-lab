"""Test of mc_common.main: what a step that crashes, or that gets bad input, answers on the command line. And of
mc_common.shown and classify: the hidden characters of a Lite status message are written as escapes (#378).

    python engines/morning-check/tests/test_mc_common.py
"""
import base64
import io
import json
import random
import re
import subprocess
import sys
import tempfile
import time
import types
import unicodedata
import unittest
import unittest.mock
import urllib.parse
import warnings
from pathlib import Path

import casebase as cb

sys.path.insert(0, str(cb.MC))
import mc_common  # noqa: E402


def run_main_text(run, text, mc=mc_common):
    """Runs main of mc (mc_common, or a planted copy) with the input in a file. Returns (exit code, the text on stdout)."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "input.json"
        path.write_text(text, encoding="utf-8")
        saved = sys.stdout
        sys.stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        try:
            code = mc.main(run, ["step.py", str(path)])
            sys.stdout.flush()
            written = sys.stdout.buffer.getvalue().decode("utf-8")
        finally:
            sys.stdout = saved
    return code, written


def run_main(run, text):
    """Runs mc_common.main with the input in a file. Returns (exit code, output document)."""
    code, written = run_main_text(run, text)
    return code, json.loads(written)


def passes(doc, config):
    return {"status": "ok", "continue": True, "messages": []}


def crashes(exc):
    def run(doc, config):
        raise exc
    return run


# JSON nested 100,000 deep, which json.loads refuses with RecursionError (#412). Python 3.12 parses about 10,000 levels.
# An engine's MCP client gives such a text when the text of Lite's block is a JSON string that holds it.
DEEP = 100000
DEEP_LIST = "[" * DEEP + "]" * DEEP
DEEP_OBJECT = '{"a": ' * DEEP + "1" + "}" * DEEP
# Each case: (its name, the answer that classify gets). Each one is an answer that cannot be read.
TOO_DEEP_CASES = [
    ("a text of a list nested 100,000 deep", DEEP_LIST),
    ("a text of an object nested 100,000 deep", DEEP_OBJECT),
    ("a text block of a list nested 100,000 deep", [{"type": "text", "text": DEEP_LIST}]),
    ("the content of a result with isError false", {"content": [{"type": "text", "text": DEEP_LIST}], "isError": False}),
    ("the content of a result with isError true", {"content": [{"type": "text", "text": DEEP_OBJECT}], "isError": True}),
]
CATCH = '    except (ValueError, TypeError, RecursionError):\n        return "error", "the answer is not JSON"\n'
# Each plant: (what it takes out, the old text of mc_common.py, the new text, the case that must find it).
CLASSIFY_PLANTS = [
    ("RecursionError not caught in classify", CATCH, CATCH.replace(", RecursionError", ""), "a text of a list nested 100,000 deep"),
]


def planted_classify(old, new):
    """classify of a copy of mc_common.py with one change made."""
    path = cb.MC / "mc_common.py"
    source = path.read_text(encoding="utf-8")
    assert source.count(old) == 1, old
    namespace = {"__name__": "planted_mc_common", "__file__": str(path)}
    exec(compile(source.replace(old, new), str(path), "exec"), namespace)
    return namespace["classify"]


def too_deep_problems(classify):
    """What goes wrong in classify for each case of TOO_DEEP_CASES. Each must read as an answer that is not JSON."""
    problems = []
    for name, value in TOO_DEEP_CASES:
        try:
            got = classify(value)
        except Exception as failed:
            problems.append(f"{name}: classify raised {type(failed).__name__}")
            continue
        if got != ("error", "the answer is not JSON"):
            problems.append(f"{name}: classify gives {ascii(got)[:200]}")
    return problems


class Classify(unittest.TestCase):
    def test_an_answer_nested_too_deep_for_json_loads_is_not_json(self):
        # #412: classify raised RecursionError, so the step that called it stopped on such an answer.
        self.assertEqual(too_deep_problems(mc_common.classify), [])

    def test_each_plant_fails_the_case_that_it_names(self):
        for description, old, new, case in CLASSIFY_PLANTS:
            with self.subTest(plant=description):
                problems = too_deep_problems(planted_classify(old, new))
                self.assertTrue(any(problem.startswith(case + ":") for problem in problems), problems)


# #481: only the status words that Lite documents are read as what they say. Each case: (its name, the answer, the list key, what
# classify gives). An answer that says it did not finish, with no rows and no message, must not read as nothing found.
UNKNOWN_STATUS_CASES = [
    ("an unknown word with no message and an empty list", {"status": "partial", "reports": []}, "reports",
     ("error", "unknown status 'partial'")),
    ("an unknown word with no message and rows", {"status": "partial", "reports": [{"row": 1}]}, "reports",
     ("error", "unknown status 'partial'")),
    ("an unknown word with a message and an empty list", {"status": "partial", "message": "cut", "reports": []}, "reports",
     ("error", "unknown status 'partial'")),
    ("an unknown word with no list key", {"status": "partial"}, None, ("error", "unknown status 'partial'")),
    ("a status that is not text", {"status": 7, "reports": []}, "reports",
     ("error", "the answer has a status that is not text")),
    # #425: a list or an object gives the same fixed text, and nothing of its repr.
    ("a status that is a list", {"status": ["a\x1bb\n"] * 9, "reports": []}, "reports",
     ("error", "the answer has a status that is not text")),
    ("a status that is an object", {"status": {"k": "a\x1bb"}}, None,
     ("error", "the answer has a status that is not text")),
    # Only the exact word `ok` is Lite's. A capital letter or a space around it is another word, so an empty list under it is not
    # nothing found (#523 round 1).
    ("OK with an empty list is an unknown word", {"status": "OK", "reports": []}, "reports", ("error", "unknown status 'OK'")),
    ("Ok with an empty list is an unknown word", {"status": "Ok", "reports": []}, "reports", ("error", "unknown status 'Ok'")),
    ("ok with a space before it and an empty list is an unknown word", {"status": " ok", "reports": []}, "reports",
     ("error", "unknown status ' ok'")),
    ("ok with an empty list is an empty page", {"status": "ok", "reports": []}, "reports", ("empty", "")),
    ("ok with rows is data", {"status": "ok", "reports": [{"row": 1}]}, "reports", ("data", {"status": "ok", "reports": [{"row": 1}]})),
    ("no status with an empty list is an empty page", {"reports": []}, "reports", ("empty", "")),
]
STATUS_GUARD = '        if status != "ok" or list_key is None:\n'
STATUS_PLANTS = [
    ("an unknown word with no message is read as a page", STATUS_GUARD, '        if list_key is None:\n',
     ["an unknown word with no message and an empty list", "an unknown word with no message and rows"]),
    ("ok is read in any letter case and with spaces around it", STATUS_GUARD,
     '        if str(status).strip().lower() != "ok" or list_key is None:\n',
     ["OK with an empty list is an unknown word", "Ok with an empty list is an unknown word",
      "ok with a space before it and an empty list is an unknown word"]),
    ("the fixed text of a status that is not text is quoted as a word",
     '            if not isinstance(status, str):\n                # The fixed text',
     '            if False:\n                #',
     ["a status that is not text", "a status that is a list", "a status that is an object"]),
]


def status_problems(classify):
    """What goes wrong in classify for each case of UNKNOWN_STATUS_CASES, as lines starting with the name of the case."""
    problems = []
    for name, value, list_key, want in UNKNOWN_STATUS_CASES:
        got = classify(value, list_key)
        if got != want:
            problems.append(f"{name}: classify gives {ascii(got)[:200]}")
    return problems


class ClassifyStatusWord(unittest.TestCase):
    def test_an_unknown_status_word_is_error_with_the_word_named_whatever_the_list(self):
        self.assertEqual(status_problems(mc_common.classify), [])

    def test_each_plant_fails_the_cases_that_it_names(self):
        for description, old, new, names in STATUS_PLANTS:
            with self.subTest(plant=description):
                problems = status_problems(planted_classify(old, new))
                for name in names:
                    self.assertTrue(any(problem.startswith(name + ":") for problem in problems), (name, problems))


# #550: a page whose status and list disagree, and `ok` or no status with a message. Each case: (its name, the answer, the list key,
# what classify gives). An empty status with rows, and a message with no rows, are never nothing found. `ok` with a message is `ok`.
PAGE_SHAPE_CASES = [
    ("an empty status with rows is could not check", {"status": "empty", "reports": [{"row": 1}, {"row": 2}]}, "reports",
     ("error", "the status says empty but the answer holds 2 reports rows, so the status and the list disagree")),
    ("an empty status with a message and rows is could not check", {"status": "empty", "message": "none", "reports": [{"row": 1}]},
     "reports", ("error", "the status says empty but the answer holds 1 reports rows, so the status and the list disagree")),
    ("an empty status with no list stays nothing found", {"status": "empty", "message": "nothing here"}, "reports",
     ("empty", "nothing here")),
    ("an empty status with an empty list stays nothing found", {"status": "empty", "reports": []}, "reports", ("empty", "")),
    ("an empty status with null under the list key stays nothing found", {"status": "empty", "reports": None}, "reports", ("empty", "")),
    ("an empty status with an object under the list key is could not check", {"status": "empty", "reports": {"a": 1}}, "reports",
     ("error", "the status says empty but the answer holds a reports that is not a list, so the status and the list disagree")),
    ("an empty status with text under the list key is could not check", {"status": "empty", "reports": "rows as text"}, "reports",
     ("error", "the status says empty but the answer holds a reports that is not a list, so the status and the list disagree")),
    ("ok with a message and rows is data", {"status": "ok", "message": "cut", "reports": [{"row": 1}]}, "reports",
     ("data", {"status": "ok", "message": "cut", "reports": [{"row": 1}]})),
    ("ok with a message and an empty list keeps the message and is could not check", {"status": "ok", "message": "cut", "reports": []},
     "reports", ("error", "the answer has a message and no reports rows, so it is not nothing found: cut")),
    ("no status with a message and an empty list is could not check", {"message": "cut", "reports": []}, "reports",
     ("error", "the answer has a message and no reports rows, so it is not nothing found: cut")),
    ("no status with a message and rows is data", {"message": "cut", "reports": [{"row": 1}]}, "reports",
     ("data", {"message": "cut", "reports": [{"row": 1}]})),
    ("a hidden character of the message is written as an escape", {"status": "ok", "message": "a\u202eb", "reports": []}, "reports",
     ("error", "the answer has a message and no reports rows, so it is not nothing found: a\\u202eb")),
    # A null message and an empty one are no message, so the page is nothing found as before (field-2's Low 1 on PR 579).
    ("ok with a null message and an empty list is nothing found", {"status": "ok", "message": None, "reports": []}, "reports", ("empty", "")),
    ("ok with an empty message and an empty list is nothing found", {"status": "ok", "message": "", "reports": []}, "reports", ("empty", "")),
    ("no status with a null message and an empty list is nothing found", {"message": None, "reports": []}, "reports", ("empty", "")),
    ("no status with an empty message and an empty list is nothing found", {"message": "", "reports": []}, "reports", ("empty", "")),
]
EMPTY_GUARD = '            if status == "empty" and list_key is not None and doc.get(list_key) is not None and doc[list_key] != []:\n'
PAGE_SHAPE_PLANTS = [
    ("an empty status with rows reads as nothing found", EMPTY_GUARD, "            if False:\n",
     ["an empty status with rows is could not check", "an empty status with a message and rows is could not check",
      "an empty status with an object under the list key is could not check",
      "an empty status with text under the list key is could not check"]),
    # field-1's Low on PR 579: the guard that fires only on a non-empty list, which leaves an object or text under the key as nothing found.
    ("the empty guard fires only on a non-empty list", EMPTY_GUARD,
     '            if status == "empty" and list_key is not None and isinstance(doc.get(list_key), list) and doc[list_key]:\n',
     ["an empty status with an object under the list key is could not check",
      "an empty status with text under the list key is could not check"]),
    ("ok with a message is an unknown word again", STATUS_GUARD, '        if status != "ok" or "message" in doc or list_key is None:\n',
     ["ok with a message and rows is data", "ok with a message and an empty list keeps the message and is could not check"]),
    ("a message with no rows reads as nothing found", "            if message_text(doc):\n", "            if False:\n",
     ["ok with a message and an empty list keeps the message and is could not check",
      "no status with a message and an empty list is could not check",
      "a hidden character of the message is written as an escape"]),
    # field-2's Low 1 on PR 579: a message key that is there counts as a message, even when its value is null or empty.
    ("a message key with a null or empty value counts as a message", "            if message_text(doc):\n", '            if "message" in doc:\n',
     ["ok with a null message and an empty list is nothing found", "ok with an empty message and an empty list is nothing found",
      "no status with a null message and an empty list is nothing found",
      "no status with an empty message and an empty list is nothing found"]),
]


def page_shape_problems(classify):
    problems = []
    for name, value, list_key, want in PAGE_SHAPE_CASES:
        got = classify(value, list_key)
        if got != want:
            problems.append(f"{name}: classify gives {ascii(got)[:200]}")
    return problems


class ClassifyPageShape(unittest.TestCase):
    def test_a_status_and_a_list_that_disagree_and_a_message_are_read_as_what_they_are(self):
        self.assertEqual(page_shape_problems(mc_common.classify), [])

    def test_each_plant_fails_the_cases_that_it_names(self):
        for description, old, new, names in PAGE_SHAPE_PLANTS:
            with self.subTest(plant=description):
                problems = page_shape_problems(planted_classify(old, new))
                for name in names:
                    self.assertTrue(any(problem.startswith(name + ":") for problem in problems), (name, problems))


# field-2's Low 2 on PR 579: the message in the reason of a page with a message and no rows is cut at `limit` characters after its escapes,
# and the cut leaves out whole an escape that it would split, as the message of a status word is cut. Each case: (its name, the message,
# the limit, the message as the reason holds it).
PAGE_SHAPE_LIMIT_CASES = [
    ("a message longer than the limit is cut at the limit", "z" * 400, 300, "z" * 300),
    ("a message shorter than the limit is kept whole", "z" * 20, 300, "z" * 20),
    ("an escape across the cut is left out whole", "a" * 298 + "‮" + "b", 300, "a" * 298),
    ("an escape that fits the cut is kept", "a" * 294 + "‮" + "b", 300, "a" * 294 + "\\u202e"),
]
PAGE_SHAPE_LIMIT_LEAD = "the answer has a message and no reports rows, so it is not nothing found: "
LIMIT_LINE = "                message = message if limit is None else cut_whole_escapes(message, limit)\n"
PAGE_SHAPE_LIMIT_PLANTS = [
    ("the message in the new reason is not cut", LIMIT_LINE, "                message = message\n",
     ["a message longer than the limit is cut at the limit", "an escape across the cut is left out whole",
      "an escape that fits the cut is kept"]),
    ("the message in the new reason is cut where an escape may be split", LIMIT_LINE, "                message = message[:limit]\n",
     ["an escape across the cut is left out whole"]),
]


def page_shape_limit_problems(classify):
    problems = []
    for name, message, limit, kept in PAGE_SHAPE_LIMIT_CASES:
        got = classify({"status": "ok", "message": message, "reports": []}, "reports", limit)
        want = ("error", PAGE_SHAPE_LIMIT_LEAD + kept)
        if got != want:
            problems.append(f"{name}: classify gives {ascii(got)[:200]}")
    return problems


class ClassifyPageShapeLimit(unittest.TestCase):
    def test_the_message_of_a_page_with_no_rows_is_cut_at_the_limit_with_no_part_of_an_escape_at_the_end(self):
        self.assertEqual(page_shape_limit_problems(mc_common.classify), [])

    def test_each_plant_fails_the_cases_that_it_names(self):
        for description, old, new, names in PAGE_SHAPE_LIMIT_PLANTS:
            with self.subTest(plant=description):
                problems = page_shape_limit_problems(planted_classify(old, new))
                for name in names:
                    self.assertTrue(any(problem.startswith(name + ":") for problem in problems), (name, problems))


class Main(unittest.TestCase):
    def test_a_step_that_passes_exits_0(self):
        code, out = run_main(passes, "{}")
        self.assertEqual((code, out["continue"]), (0, True))

    def test_a_step_that_crashes_stops_with_status_error_and_exit_1(self):
        code, out = run_main(crashes(RuntimeError("boom")), "{}")
        self.assertEqual((code, out["status"], out["continue"]), (1, "error", False))
        self.assertIn("RuntimeError", out["messages"][0])

    def test_a_value_error_inside_a_step_is_an_error_and_never_invalid_json(self):
        # A defect in a step raises ValueError as easily as anything else. It is not bad input.
        code, out = run_main(crashes(ValueError("a defect in the step")), "{}")
        self.assertEqual((code, out["status"], out["continue"]), (1, "error", False))
        self.assertNotIn("not valid JSON", out["messages"][0])

    def test_input_that_is_not_json_is_a_precondition(self):
        code, out = run_main(passes, "{not json")
        self.assertEqual((code, out["status"], out["continue"]), (1, "precondition", False))

    def test_input_that_is_not_an_object_is_a_precondition_and_the_step_does_not_run(self):
        code, out = run_main(crashes(RuntimeError("must not run")), "[1]")
        self.assertEqual((code, out["status"]), (1, "precondition"))

    def test_an_input_file_that_is_missing_is_an_error(self):
        saved = sys.stdout
        sys.stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        try:
            code = mc_common.main(passes, ["step.py", str(cb.MC / "no-such-input.json")])
            sys.stdout.flush()
            out = json.loads(sys.stdout.buffer.getvalue().decode("utf-8"))
        finally:
            sys.stdout = saved
        self.assertEqual((code, out["status"], out["continue"]), (1, "error", False))


# The hidden characters of #378, with the category each must have and the escape it must become. The category is asserted
# too, so a case cannot pass on a character whose category changed in another Unicode version.
HIDDEN_CASES = (
    ("line feed", "\n", "Cc", "\\u000a"),
    ("carriage return", "\r", "Cc", "\\u000d"),
    ("NUL", "\x00", "Cc", "\\u0000"),
    ("ESC", "\x1b", "Cc", "\\u001b"),
    ("DEL", "\x7f", "Cc", "\\u007f"),
    ("next line U+0085", "\x85", "Cc", "\\u0085"),
    ("right-to-left override U+202E", "\u202e", "Cf", "\\u202e"),
    ("line separator U+2028", "\u2028", "Zl", "\\u2028"),
    ("paragraph separator U+2029", "\u2029", "Zp", "\\u2029"),
    ("zero width space U+200B", "\u200b", "Cf", "\\u200b"),
    ("byte order mark U+FEFF", "\ufeff", "Cf", "\\ufeff"),
    ("lone surrogate U+D800", "\ud800", "Cs", "\\ud800"),
    ("private use U+E000", "\ue000", "Co", "\\ue000"),
    ("unassigned U+0378", "\u0378", "Cn", "\\u0378"),
    ("U+FFFF, the last of 4 digits", "\uffff", "Cn", "\\uffff"),
    ("astral tag U+E0001", "\U000e0001", "Cf", "\\U000e0001"),
)
# A partial escape at the end of a text: a backslash, or a backslash and u or U with fewer hex digits than an escape has.
PARTIAL_AT_END = re.compile(r"\\(?:u[0-9a-f]{0,3}|U[0-9a-f]{0,7})?\Z")


class Shown(unittest.TestCase):
    """mc_common.shown: the escapes of Windmill's lite_call.py, for the message of a status envelope (#378)."""

    def test_each_hidden_character_is_written_as_its_escape(self):
        for name, c, category, escape in HIDDEN_CASES:
            with self.subTest(name):
                self.assertEqual(unicodedata.category(c), category)
                self.assertEqual(mc_common.shown(f"a{c}b"), f"a{escape}b")

    def test_plain_text_and_letters_outside_ascii_are_kept(self):
        for text in ("test reason for unavailable", "Lite: no rows (0), 5% of 2026-12-07T06:00:00Z; ok!",
                     "caf\u00e9 \u0436\u0443\u0440\u043d\u0430\u043b", "a space, \u00a0 a no-break space and \U0001f600"):
            with self.subTest(text=text):
                self.assertEqual(mc_common.shown(text), text)

    def test_a_backslash_and_u_that_the_text_holds_are_text(self):
        self.assertEqual(mc_common.shown("typed \\u202e and \\U000e0001"), "typed \\u202e and \\U000e0001")

    def test_the_result_encodes_as_utf_8(self):
        every = "".join(c for _, c, _, _ in HIDDEN_CASES)
        for text in [c for _, c, _, _ in HIDDEN_CASES] + [every, "caf\u00e9" + every + "\u0436"]:
            with self.subTest(text=ascii(text)):
                mc_common.shown(text).encode("utf-8")
        self.assertEqual(mc_common.shown(every), "".join(e for _, _, _, e in HIDDEN_CASES))

    def test_with_no_limit_nothing_is_cut(self):
        text = "x" * 1000 + "\u202e" + "y" * 1000
        self.assertEqual(mc_common.shown(text), "x" * 1000 + "\\u202e" + "y" * 1000)


class ShownCut(unittest.TestCase):
    """mc_common.shown with a limit: at most `limit` characters counted after the escapes, as PR 371 cuts for LangGraph. An
    escape that would pass the limit is left out whole, and so is the text after it."""

    def test_an_escape_that_fits_exactly_is_kept(self):
        self.assertEqual(mc_common.shown("a" * 194 + "\u202e" + "tail", 200), "a" * 194 + "\\u202e")
        self.assertEqual(mc_common.shown("a" * 190 + "\U000e0001" + "tail", 200), "a" * 190 + "\\U000e0001")

    def test_an_escape_at_the_cut_is_left_out_whole(self):
        for n in (195, 198, 199):
            with self.subTest(letters=n):
                self.assertEqual(mc_common.shown("a" * n + "\u202e", 200), "a" * n)
        for n in (191, 195, 199):
            with self.subTest(letters=n, astral=True):
                self.assertEqual(mc_common.shown("a" * n + "\U000e0001", 200), "a" * n)

    def test_the_text_after_an_escape_that_is_left_out_is_not_kept(self):
        self.assertEqual(mc_common.shown("a" * 198 + "\u202e" + "bc", 200), "a" * 198)

    def test_the_limit_counts_the_characters_after_the_escapes(self):
        self.assertEqual(mc_common.shown("\n" * 50, 200), "\\u000a" * 33)
        self.assertEqual(mc_common.shown("abc", 3), "abc")
        self.assertEqual(mc_common.shown("abcd", 3), "abc")

    def test_a_typed_backslash_and_u_at_the_cut_are_cut_as_text(self):
        # As PR 371: a backslash and u that Lite wrote are letters, cut like letters, not dropped as an escape would be.
        self.assertEqual(mc_common.shown("a" * 198 + "\\u202e", 200), "a" * 198 + "\\u")

    def test_no_cut_ends_in_a_partial_escape(self):
        for _, c, _, escape in HIDDEN_CASES:
            for n in range(185, 201):
                with self.subTest(escape=escape, letters=n):
                    out = mc_common.shown("a" * n + c + "b" * 20, 200)
                    self.assertLessEqual(len(out), 200)
                    self.assertIsNone(PARTIAL_AT_END.search(out), out[-12:])
                    whole = "a" * n + escape + "b" * 20
                    self.assertEqual(out, whole[:200] if n + len(escape) <= 200 else "a" * n)
                    out.encode("utf-8")


class ClassifyMessage(unittest.TestCase):
    """classify writes the hidden characters of the message of a status envelope as escapes, for every status word, and
    keeps the message whole (it has no length cut)."""

    def test_every_status_word_gets_the_escapes(self):
        for word in mc_common.NON_DATA:
            with self.subTest(word=word):
                got = mc_common.classify({"status": word, "message": "one\ntwo\r\u202eevil\u2028\ud800\ue000\U000e0001 end"})
                self.assertEqual(got, (word, "one\\u000atwo\\u000d\\u202eevil\\u2028\\ud800\\ue000\\U000e0001 end"))
                got[1].encode("utf-8")

    def test_a_message_in_the_text_block_of_an_mcp_answer_gets_the_escapes(self):
        block = [{"type": "text", "text": json.dumps({"status": "unavailable", "message": "a\u2029b\x1bc"})}]
        self.assertEqual(mc_common.classify(block, "reports"), ("unavailable", "a\\u2029b\\u001bc"))
        self.assertEqual(mc_common.classify({"content": block}), ("unavailable", "a\\u2029b\\u001bc"))

    def test_a_plain_message_is_the_same_as_before(self):
        for message in ("test reason for unavailable", "Query Store is OFF for database x (READ_ONLY); 0 rows",
                        "caf\u00e9 \u0436"):
            with self.subTest(message=message):
                self.assertEqual(mc_common.classify({"status": "precondition", "message": message}),
                                 ("precondition", message))

    def test_no_message_is_an_empty_text(self):
        self.assertEqual(mc_common.classify({"status": "empty"}), ("empty", ""))
        self.assertEqual(mc_common.classify({"status": "error", "message": None}), ("error", ""))
        self.assertEqual(mc_common.classify({"status": "error", "message": ""}), ("error", ""))

    def test_a_message_that_is_not_text_gives_a_fixed_text_and_no_repr(self):
        # The rule of message_text, which both envelopes of lite_to_gate use (field-1's second review of PR 404). Before,
        # classify wrote such a message through str(), so a dict gave its repr, with a token it held and its own \n.
        token = "f1Tok.en+Q7x9"
        for message in ({"token": token, "detail": "a\nb"}, [token.upper(), "\u202e"], 5, 0, 2.5, True, False):
            for limit in (None, 300):
                with self.subTest(message=message, limit=limit):
                    got = mc_common.classify({"status": "error", "message": message}, limit=limit)
                    self.assertEqual(got, ("error", "the message is not text"))
                    self.assertNotIn(token.lower(), got[1].lower())
                    self.assertNotIn(str(message), got[1])

    def test_the_message_is_not_cut(self):
        message = "x" * 1000 + "\u202e" + "y" * 1000
        self.assertEqual(mc_common.classify({"status": "error", "message": message}),
                         ("error", "x" * 1000 + "\\u202e" + "y" * 1000))


class ShownToken(unittest.TestCase):
    """mc_common.shown with a token: the token becomes [hidden] in any letter case, before the cut, then the escapes."""
    TOKEN = "f1Tok.en+Q7x9"

    def test_the_token_is_hidden_in_its_own_case_in_upper_case_and_in_title_case(self):
        for form in (self.TOKEN, self.TOKEN.upper(), self.TOKEN.title()):
            with self.subTest(token=form):
                self.assertEqual(mc_common.shown(f"a {form}\nb", token=self.TOKEN), "a [hidden]\\u000ab")

    def test_a_token_that_the_cut_would_split_is_hidden_whole(self):
        self.assertEqual(mc_common.shown("x" * 195 + self.TOKEN + " tail", 200, self.TOKEN), "x" * 195 + "[hidd")

    def test_a_token_that_holds_regular_expression_characters_is_matched_as_text(self):
        self.assertEqual(mc_common.shown("f1TokXen+Q7x9 f1Tok.ennQ7x9", token=self.TOKEN), "f1TokXen+Q7x9 f1Tok.ennQ7x9")

    def test_an_empty_token_hides_nothing(self):
        self.assertEqual(mc_common.shown("store busy", 200, ""), "store busy")


class TokenWithHiddenCharacters(unittest.TestCase):
    """#474: a token with a line break, a carriage return, a tab or another control character is found in the text that
    quoted it (an exception writes the line break as the two characters \\n), in a text that wrapped it across lines and
    in the text of an earlier escape. `module` is mc_common, or a planted copy of it."""
    module = mc_common
    SHAPES = {"a line feed": "abc\ndef", "a carriage return": "abc\rdef", "a tab": "abc\tdef",
              "a carriage return and a line feed": "abc\r\ndef", "a vertical tab": "abc\x0bdef",
              "an escape character": "abc\x1bdef", "a space": "abc def", "two line breaks": "ab\ncd\nef",
              "a zero width space": "abc\u200bdef", "a tag character above U+FFFF": "abc\U000e0001def"}

    def test_the_token_that_an_exception_quoted_with_escapes_is_hidden(self):
        # http.client writes a header value that it refuses with the repr of its bytes, where the line break is \n.
        for shape, token in self.SHAPES.items():
            with self.subTest(shape=shape):
                quoted = f"Invalid header value {('Bearer ' + token).encode()!r}"
                self.assertEqual(self.module.shown(quoted, token=token), "Invalid header value b'Bearer [hidden]'")

    def test_the_token_that_the_text_holds_with_its_own_characters_is_hidden(self):
        for shape, token in self.SHAPES.items():
            with self.subTest(shape=shape):
                self.assertEqual(self.module.shown(f"bad {token} given", token=token), "bad [hidden] given")

    def test_the_token_that_the_message_wrapped_across_lines_is_hidden(self):
        for text, token in (("bad abc\n   def given", "abc\ndef"), ("bad abc\r\n\r\n  def given", "abc\ndef"),
                            ("bad abc\t\tdef given", "abc\ndef"), ("bad ABC\ndef given", "abc\ndef"),
                            # A space of the token is white space too, so a message may wrap it at a line break.
                            ("bad abc\ndef given", "abc def"), ("bad abc  \n def given", "abc def")):
            with self.subTest(text=text, token=token):
                self.assertEqual(self.module.shown(text, token=token), "bad [hidden] given")

    def test_the_token_in_another_letter_case_is_hidden_outside_the_escapes(self):
        # The second step looks for a token with a line break in the escapes too, in any letter case, as the first step does.
        self.assertEqual(self.module.hidden_outside_escapes("x ABC\\ndef y \\u202e", "abc\ndef"), "x [hidden] y \\u202e")
        self.assertEqual(self.module.hidden_outside_escapes("x ABC\n DEF y", "abc\ndef"), "x [hidden] y")

    def test_the_token_whose_line_break_an_earlier_step_wrote_as_an_escape_is_hidden_outside_the_other_escapes(self):
        for shape, token in self.SHAPES.items():
            with self.subTest(shape=shape):
                escaped = self.module.shown(token)
                self.assertEqual(self.module.hidden_outside_escapes(f"x {escaped} y \\u202e", token), "x [hidden] y \\u202e")

    def test_text_that_only_looks_like_the_token_is_kept(self):
        # The line break of the token needs at least one white space or escape in the text, and every plain part must match.
        for text in ("bad abcdef given", "bad abcxdef given", "bad abc\\qdef given", "bad abc\u200bdef given"):
            with self.subTest(text=text):
                self.assertEqual(self.module.shown(text, token="abc\ndef"), text.replace("\u200b", "\\u200b"))

    LEADING = (("a line feed", "\nabc"), ("a space", " abc"), ("a zero width space", "\u200babc"),
               ("a line separator", "\u2028abc"), ("three characters", "\n\u200b abc"))

    def test_the_leading_run_of_a_token_is_not_looked_for_in_the_text(self):
        # The plain part of the token is found with nothing before it, so a pattern that kept the leading run (and
        # needed white space or an escape before the plain part) hides less. A small text, so a planted copy fails at once.
        for label, token in self.LEADING:
            with self.subTest(token=label):
                self.assertEqual(self.module.shown("x abc y", token=token), "x [hidden] y")
                self.assertEqual(self.module.hidden_outside_escapes("x abc y", token), "x [hidden] y")

    def test_without_leading_run_takes_off_white_space_and_hidden_characters_and_keeps_a_token_that_is_only_such(self):
        for token, kept in (("\n\u200b\u2028 abc", "abc"), ("\u200babc", "abc"), (" \nabc", "abc"), ("abc ", "abc "),
                            ("a\nb", "a\nb"), ("abc", "abc"),
                            # Nothing would be left to search for, so the token is kept whole.
                            ("  ", "  "), ("\u200b", "\u200b"), (" \u2028\n", " \u2028\n")):
            with self.subTest(token=token):
                self.assertEqual(self.module.without_leading_run(token), kept)

    def test_a_token_of_only_white_space_hides_each_run_of_white_space_and_no_other_text(self):
        self.assertEqual(self.module.shown("x  y z", token="  "), "x[hidden]y[hidden]z")
        self.assertEqual(self.module.hidden_outside_escapes("x  y z", "  "), "x[hidden]y[hidden]z")

    def test_a_search_for_a_token_that_starts_with_white_space_is_linear_and_still_hides_a_real_occurrence(self):
        # A pattern that started with the token's leading run began a match at every space of a long run of spaces and read
        # to its end each time, so 40000 spaces took seconds. The leading run is left out of the pattern.
        spaces = " " * 100_000
        for label, token in self.LEADING:
            with self.subTest(token=label):
                # The text keeps the token's leading run: shown() writes a hidden character of it as an escape.
                for step, leading in ((lambda text: self.module.shown(text, token=token), mc_common.shown(token[:-3])),
                                      (lambda text: self.module.hidden_outside_escapes(text, token), token[:-3])):
                    started = time.perf_counter()
                    got = step(spaces)
                    self.assertEqual(got, spaces)
                    self.assertLess(time.perf_counter() - started, 1)
                    self.assertEqual(step(spaces + "x" + token + " y"), spaces + "x" + leading + "[hidden] y")

    # The shapes of #552: the plain part before the line break stands at the end of an escape of the text, so a match
    # started at each of the escapes of a repeated text and read the rest of it each time. (token, text unit)
    LONG_SHAPES = (("n\nZ", "\\n"), ("1\nZ", "\\x01"), ("1\nZ", "\\u0001"), ("1\nZ", "\\U00000001"))

    def seconds_of_a_failed_search(self, token, unit, size, limit):
        """The seconds that shown() and hidden_outside_escapes() of self.module take together for `size` characters of
        `unit` that hold no token, in a child that is stopped after `limit` seconds. A search that takes the square of the
        text takes minutes at 100000 characters, so it never runs to its end in the test (#552)."""
        code = ("import importlib.util, json, sys, time\n"
                "spec = importlib.util.spec_from_file_location('m', sys.argv[1])\n"
                "m = importlib.util.module_from_spec(spec)\n"
                "spec.loader.exec_module(m)\n"
                "token, unit, size = json.loads(sys.argv[2]), json.loads(sys.argv[3]), int(sys.argv[4])\n"
                "text = unit * (size // len(unit))\n"
                "started = time.perf_counter()\n"
                "assert m.shown(text, token=token) == m.shown(text) and m.hidden_outside_escapes(text, token) == text\n"
                "print(time.perf_counter() - started)\n")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = str(Path(self.module.__file__))
            if hasattr(self.module, "planted_source"):
                path = str(Path(tmp) / "planted_mc_common.py")
                Path(path).write_text(self.module.planted_source, encoding="utf-8")
            try:
                r = subprocess.run([sys.executable, "-I", "-c", code, path, json.dumps(token), json.dumps(unit), str(size)],
                                   capture_output=True, timeout=limit)
            except subprocess.TimeoutExpired:
                return None
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace")[-300:])
        return float(r.stdout)

    def test_a_search_that_finds_nothing_takes_time_in_step_with_the_text_for_each_shape(self):
        for token, unit in self.LONG_SHAPES:
            with self.subTest(token=ascii(token), unit=unit):
                seconds = self.seconds_of_a_failed_search(token, unit, 100_000, 5)
                self.assertIsNotNone(seconds, "the search took over 5 seconds")
                self.assertLess(seconds, 5)

    OLD_TOKEN_REGEX = r'''
def old_token_regex(token):
    # token_regex of mc_common.py at 8ab1904, before #552 (PR 513 is its merge), with the module's own helpers.
    pieces, run = [], None
    token = module.without_leading_run(token)
    for c in token:
        if c.isspace() or unicodedata.category(c) in module.HIDDEN_CATEGORIES:
            if run is None:
                run = []
                pieces.append(run)
            if not c.isspace():
                run.append(re.escape(c))
        else:
            run = None
            pieces.append(re.escape(c))
    return "".join("(?:\\s|" + module.TOKEN_ESCAPES + "".join("|" + c for c in p) + ")+" if isinstance(p, list) else p
                   for p in pieces)
'''

    def old_and_new_hide_the_same(self, token, text):
        scope = {"module": self.module, "re": re, "unicodedata": unicodedata}
        exec(self.OLD_TOKEN_REGEX, scope)
        old = re.sub(scope["old_token_regex"](token), "[hidden]", text, flags=re.IGNORECASE)
        new = re.sub(self.module.token_regex(token), "[hidden]", text, flags=re.IGNORECASE)
        self.assertEqual(new, old, f"token {ascii(token)} in text {ascii(text)}")
        # The two hide calls of this file read the pattern through the name token_regex, so the old pattern is put in for
        # the new one and each call answers twice (lite_text of claude_cli.py is checked in test_claude_cli.py).
        calls = (lambda: self.module.shown(text, token=token), lambda: self.module.hidden_outside_escapes(text, token))
        with unittest.mock.patch.object(self.module, "token_regex", scope["old_token_regex"]):
            was = [call() for call in calls]
        self.assertEqual([call() for call in calls], was, f"token {ascii(token)} in text {ascii(text)}")

    def test_the_search_hides_what_it_hid_before_for_every_input_of_the_cases_above(self):
        for shape, token in self.SHAPES.items():
            for text in (f"Invalid header value {('Bearer ' + token).encode()!r}", f"bad {token} given", f"x {self.module.shown(token)} y",
                         f"bad {token.replace(chr(10), chr(10) + '  ')} given", token.upper(), "abc"):
                self.old_and_new_hide_the_same(token, text)

    def test_the_search_hides_what_it_hid_before_for_generated_tokens_and_texts(self):
        # A fixed seed, so a failure reruns. Each token is a plain part, a run of white space or hidden characters, and a
        # plain part, up to twice. Each text is escapes, white space and plain characters, with the token written
        # plainly, as its repr or with its escapes somewhere in it. The old pattern must finish, so a text is short.
        rnd = random.Random(552)
        leads = ["n", "1", "b", "0", "a", "01", "x01", "1b", "Z", "r", "u0001", "e"]
        lasts = ["Z", "0", "1", "a1", "b", "n", "r", "e0", "q"]
        runs = ["\n", "\r\n", "\t", " ", "\x0b", "\x1b", "​", "\x01", "\n\n"]
        units = ["\\n", "\\r", "\\t", "\\x0a", "\\x1b", "\\x01", "\\u000a", "\\u0001", "\\U0001f600", "\\U000e0001",
                 "\\U00000001", "\\u00000001", "\\", " ", "\n", "\x01", "0", "1", "n", "Z", "a", "b", "e", "r", "x", "u", "U"]
        for _ in range(3000):
            token = rnd.choice(leads)
            for _ in range(rnd.randint(1, 2)):
                token += rnd.choice(runs)
                if rnd.random() < 0.7:
                    token += rnd.choice(lasts)
            if rnd.random() < 0.5:
                token = rnd.choice(runs) + token
            text = "".join(rnd.choice(units) for _ in range(rnd.randint(1, 12)))
            if rnd.random() < 0.5:
                at = rnd.randint(0, len(text))
                text = text[:at] + rnd.choice([token, repr(token)[1:-1], self.module.shown(token)]) + text[at:]
            self.old_and_new_hide_the_same(token, text)

    # (token, text). The first four tokens end with the start of their first plain part (the r of r<LF>r), so the match
    # that starts one escape after the end of a match must stay: the start one escape earlier is inside the match
    # before it and is passed over. Random inputs seldom make that shape, so each is written out. The next eight hold the
    # u of an escape in capital case (the first 6 characters of a \U escape of 10 are an escape of 6 too). The rest are
    # field-1's review of PR 578: a match before can end inside the window of the look-behind when the plain part at the
    # end of the token holds a backslash (n<LF>n\), when that plain part is a later piece of the first one (the 1 of 01 in
    # 01<LF>1, after the escape \x10 that ends in the 0), and for a token that ends in a run (01<LF>), which stops after
    # the 0 of \x10, and the same token over the escape of 10 (1<LF>, where the run stops after the first 6 characters).
    RULE_INPUTS = (("r\nr", "\\r\\nr\\r\\nr"), ("n\nn", "\\n\\nn\\n\\nn"), ("1\n1", "\\x01\\n1\\x01\\n1"),
                   ("1\nZ1", "\\x01\\nZ1\\x01\\nZ1"),
                   ("1\nZ", "1\\U0001\\nZ"), ("1\nZ", "1\\U0001f600\\nZ"), ("1\nZ", "\\U0001\\U0001\\nZ"),
                   ("1\nZ", "1\\U00000001\\nZ"), ("1\n0", "1\\U00000001\\n0"), ("u0001\nZ", "u0001\\u0001\\nZ"),
                   ("u0001\nZ", "U0001\\U0001\\nZ"), ("1\nZ", "1\\U0001\\U0001\\nZ"),
                   ("n\nn\\", "n\\nn\\n\\nn\\"), ("01\n1", "01\\x101\\x01\\n1"), ("ab\nb", "ab\\x0ab\\xab\\nb"),
                   ("ab12\n2", "ab12\\u0ab12\\uab12\\n2"), ("01\n", "01\\x101\\x01\\n"),
                   ("r\tr\\", "r\\tr\\" * 2), ("n\U000e0001n\\", "n\\U000e0001n\\" * 2),
                   ("U00000001\nU00000001\\", "U00000001\\nU00000001\\" * 2), ("n\n\\Z", "n\\n\\Zn\\n\\Z"),
                   ("1\n", "1\\U00000001\\n"))

    def test_the_search_hides_what_it_hid_before_for_the_shapes_of_each_rule_of_the_look_behinds(self):
        for token, text in self.RULE_INPUTS:
            with self.subTest(token=ascii(token), text=text):
                self.old_and_new_hide_the_same(token, text)

    @staticmethod
    def token_and_text_from_its_pieces(rnd):
        """A token of 1 to 3 plain parts and a text built from the pieces of that token and the spellings of its white
        space and hidden characters, so that the matches of the text meet each other inside an escape (PR 578)."""
        leads = ["n", "r", "t", "1", "0", "a", "b", "01", "ab", "x01", "1b", "u0001", "ab12", "U00000001", "0a", "e", "Z"]
        runs = ["\n", "\t", "\r\n", "\x01", "\x0b", "\x1b", "​", "\U000e0001", " ", "\n\n", "\x7f", " "]
        lasts = ["", "Z", "n", "n\\", "1", "0", "b", "01", "\\", "\\Z", "x", "u", "ab", "a1", "1b", "2", "r\\", "Q", "12", "\\n"]
        lead, last, middle = rnd.choice(leads), rnd.choice(lasts), rnd.choice(["", "", "q", "n", "1"])
        token = lead + rnd.choice(runs) + (middle + rnd.choice(runs) if middle else "") + last
        hidden = [c for c in dict.fromkeys(token) if c.isspace() or unicodedata.category(c) in mc_common.HIDDEN_CATEGORIES]

        def spellings(c):
            o = ord(c)
            return ([c, "\\U%08x" % o, "\\U%08X" % o] + (["\\u%04x" % o] if o <= 0xFFFF else []) +
                    (["\\x%02x" % o, "\\x%02X" % o] if o < 256 else []) + ({"\n": ["\\n"], "\r": ["\\r"], "\t": ["\\t"]}.get(c, [])))

        spelled = "".join(rnd.choice(spellings(c)) if c in hidden else c for c in token)
        pieces = [lead, lead[1:], lead[:1], last, last[1:], last[:1], middle, "\\", "\\x", "\\u", "\\U", "\\u0", "\\U0000",
                  "0", "1", "a", "n", spelled, spelled] + [s for c in hidden for s in spellings(c)]
        pieces = [p for p in pieces if p]
        unit = rnd.choice(pieces)
        text = "".join(rnd.choice(pieces) if rnd.random() < 0.5 else unit for _ in range(rnd.randint(2, 7)))
        return token, text

    def test_the_search_hides_what_it_hid_before_for_texts_built_from_the_pieces_of_the_token(self):
        # A fixed seed, so a failure reruns. Field-1 compared 254,474 inputs of this kind against main in review.
        rnd = random.Random(578)
        for _ in range(8000):
            self.old_and_new_hide_the_same(*self.token_and_text_from_its_pieces(rnd))


# Each plant: (what it takes out, the old text of mc_common.py, the new text, the case that must find it).
TOKEN_PLANTS = [
    ("shown looks for the literal token", '        text = re.sub(token_regex(token), "[hidden]", text, flags=re.IGNORECASE)',
     '        text = re.sub(re.escape(token), "[hidden]", text, flags=re.IGNORECASE)',
     "test_the_token_that_an_exception_quoted_with_escapes_is_hidden"),
    ("the escape of a line feed is not looked for", 'r"\\\\[nrt]|\\\\x', 'r"\\\\x',
     "test_the_token_that_an_exception_quoted_with_escapes_is_hidden"),
    ("the escape of a control character is not looked for", r'|\\x[0-9a-f]{2}|\\u[0-9a-f]{4}|', "|",
     "test_the_token_that_an_exception_quoted_with_escapes_is_hidden"),
    ("a control character of the token is not looked for as itself", "                run.append(re.escape(c))",
     "                pass", "test_the_token_that_the_text_holds_with_its_own_characters_is_hidden"),
    ("white space of the text does not stand for white space of the token", '"(?:\\\\s|" + TOKEN_ESCAPES',
     '"(?:" + TOKEN_ESCAPES', "test_the_token_that_the_message_wrapped_across_lines_is_hidden"),
    ("a run of the token's line breaks is matched by one character", '")+" if isinstance(p, list) else p',
     '")" if isinstance(p, list) else p', "test_the_token_that_the_message_wrapped_across_lines_is_hidden"),
    ("the second token step skips the escapes for a token with hidden characters", "    if has_hidden_characters(token):",
     "    if False:",
     "test_the_token_whose_line_break_an_earlier_step_wrote_as_an_escape_is_hidden_outside_the_other_escapes"),
    ("the leading run of the token is in the pattern", "    token = without_leading_run(token)\n", "",
     "test_the_leading_run_of_a_token_is_not_looked_for_in_the_text"),
    ("only white space is taken off the start of the token", "(token[start].isspace() or unicodedata.category(token[start]) in HIDDEN_CATEGORIES)",
     "token[start].isspace()", "test_the_leading_run_of_a_token_is_not_looked_for_in_the_text"),
    ("only the first character of the leading run is taken off", "        start += 1\n", "        start += 1\n        break\n",
     "test_the_leading_run_of_a_token_is_not_looked_for_in_the_text"),
    ("a token of only white space and hidden characters is taken off whole", "    return token[start:] or token\n",
     "    return token[start:]\n",
     "test_without_leading_run_takes_off_white_space_and_hidden_characters_and_keeps_a_token_that_is_only_such"),
    ("a token of only white space is taken off whole", "    return token[start:] or token\n", "    return token[start:]\n",
     "test_a_token_of_only_white_space_hides_each_run_of_white_space_and_no_other_text"),
    ("the escape of a character above U+FFFF is not looked for", r'|\\u[0-9a-f]{4}|\\U[0-9a-f]{8}"', r'|\\u[0-9a-f]{4}"',
     "test_the_token_whose_line_break_an_earlier_step_wrote_as_an_escape_is_hidden_outside_the_other_escapes"),
    ("the escape of a character up to U+FFFF is not looked for", r'|\\x[0-9a-f]{2}|\\u[0-9a-f]{4}|\\U', r'|\\x[0-9a-f]{2}|\\U',
     "test_the_token_whose_line_break_an_earlier_step_wrote_as_an_escape_is_hidden_outside_the_other_escapes"),
    ("a space of the token is a plain character",
     '        if c.isspace() or unicodedata.category(c) in HIDDEN_CATEGORIES:\n            lead_open, last = False, ""\n',
     '        if (c.isspace() and c != " ") or unicodedata.category(c) in HIDDEN_CATEGORIES:\n            lead_open, last = False, ""\n',
     "test_the_token_that_the_message_wrapped_across_lines_is_hidden"),
    ("the second token step looks at letter case", '        return re.sub(token_regex(token), "[hidden]", text, flags=re.IGNORECASE)',
     '        return re.sub(token_regex(token), "[hidden]", text)',
     "test_the_token_in_another_letter_case_is_hidden_outside_the_escapes"),
    ("a token that is only similar is hidden too", '"(?:\\\\s|" + TOKEN_ESCAPES + "".join("|" + c for c in p) + ")+"',
     '"(?:\\\\s|" + TOKEN_ESCAPES + "".join("|" + c for c in p) + ")*"', "test_text_that_only_looks_like_the_token_is_kept"),
    ("a start right after the plain part and one escape is not left out", "    guard = dominated_starts(lead, last) if lead and not lead_open else \"\"",
     "    guard = \"\"", "test_a_search_that_finds_nothing_takes_time_in_step_with_the_text_for_each_shape"),
    ("the look-behind stays when only the first plain part, not the whole window, can hold the end of a match before it (the old border test)",
     "            if any(re.fullmatch(w, last[-1], re.IGNORECASE) for w in window):",
     "            if any(re.fullmatch(re.escape(lead[:k]), last[len(last) - k:], re.IGNORECASE) for k in range(1, min(len(last), len(lead)) + 1)):",
     "test_the_search_hides_what_it_hid_before_for_the_shapes_of_each_rule_of_the_look_behinds"),
    ("a token whose end can stand inside the window of the look-behind gets the look-behind too",
     "            if any(re.fullmatch(w, last[-1], re.IGNORECASE) for w in window):",
     "            if False and any(re.fullmatch(w, last[-1], re.IGNORECASE) for w in window):",
     "test_the_search_hides_what_it_hid_before_for_the_shapes_of_each_rule_of_the_look_behinds"),
    ("a token that ends in a run, which can stop inside the window, gets the look-behind too",
     "        elif any(fits_end(t, lead[:j]) for t in TOKEN_ESCAPE_TAILS for j in range(1, m)):",
     "        elif False and any(fits_end(t, lead[:j]) for t in TOKEN_ESCAPE_TAILS for j in range(1, m)):",
     "test_the_search_hides_what_it_hid_before_for_the_shapes_of_each_rule_of_the_look_behinds"),
    ("the escape of 10 is looked for after a token that ends in a run", "(not last or re.fullmatch(",
     "(False and re.fullmatch(", "test_the_search_hides_what_it_hid_before_for_the_shapes_of_each_rule_of_the_look_behinds"),
]


class PlantedTokenDefects(unittest.TestCase):
    """Each plant changes one rule of mc_common.py, and the case that it names must fail on the changed copy."""

    def test_each_plant_fails_the_case_that_it_names(self):
        for description, old, new, case in TOKEN_PLANTS:
            with self.subTest(plant=description):
                planted = type("PlantedTokenCase", (TokenWithHiddenCharacters,), {"module": planted_mc_common(old, new)})
                result = unittest.TestResult()
                planted(case).run(result)
                self.assertEqual(result.testsRun, 1)
                self.assertTrue(result.failures or result.errors, f"the plant '{description}' passed {case}")


class TokenSplitByAnEscape(unittest.TestCase):
    """#620: the token is hidden when a run of format characters (Unicode category Cf) stands between two of its characters,
    raw or as an escape that shown or JSON writes, and when its characters are written as \\u00XX or as %XX. Each shape
    goes through shown, hidden_token and hidden_outside_escapes. `module` is mc_common, or a planted copy of it. The
    token is a test value."""
    module = mc_common
    TOKEN = "f1Tok.en+Q7x9"
    only = ""  # a planted copy runs only the time cases that start with this

    @classmethod
    def shapes(cls):
        t = cls.TOKEN
        escaped = [f"\\u{ord(c):04x}" for c in t]
        return {
            "a raw zero width space in the middle": t[:5] + "\u200b" + t[5:],
            "a raw zero width space between every two characters": "\u200b".join(t),
            "raw U+200D, U+FEFF and U+2060 in a run": "\u200d\ufeff\u2060".join(t),
            "a literal \\u200b in the middle": t[:5] + "\\u200b" + t[5:],
            "a literal \\u200b between every two characters": "\\u200b".join(t),
            "a literal \\u200B in capital letters": "\\u200B".join(t),
            "the escapes of U+2060 and U+FEFF in a run": "\\u2060\\ufeff".join(t),
            "the escape of U+E0001 that shown writes": "\\U000e0001".join(t),
            "the escape of U+E0001 in capital letters": "\\U000E0001".join(t),
            "the surrogates that JSON writes for U+E0001": "\\udb40\\udc01".join(t),
            "a raw character and each escape in one run": "\u200b\\u200b\\udb40\\udc01\\U000e0001".join(t),
            "every character as \\u00XX": "".join(escaped),
            "every character as \\u00XX in capital letters": "".join(f"\\u{ord(c):04X}" for c in t),
            "some characters as \\u00XX": t[:3] + escaped[3] + t[4:7] + escaped[7] + t[8:],
            "\\u00XX with the escape of a format character between": "\\u200b".join(escaped),
            "URL-escaped as urllib.parse.quote writes it": urllib.parse.quote(t, safe=""),
            "every character as %XX": "".join(f"%{ord(c):02X}" for c in t),
            "every character as %xx in lower case": "".join(f"%{ord(c):02x}" for c in t),
            "%XX with a raw zero width space between": "\u200b".join(f"%{ord(c):02x}" for c in t),
            # The reviews of PR 634: the token split by a format character and then URL-escaped, which is what
            # urllib.parse.quote gives, and an escape of 8 digits for a character below U+10000.
            "split by a zero width space and URL-escaped as urllib.parse.quote writes it":
                urllib.parse.quote(t[:5] + "\u200b" + t[5:], safe=""),
            "%XX bytes of a zero width space between every two characters": "%E2%80%8B".join(t),
            "%XX bytes of U+E0001 and of U+00AD in a run": "%F3%A0%80%81%C2%AD".join(t),
            "the escape \\U0000200b of a format character below U+10000 in the middle": t[:5] + "\\U0000200b" + t[5:],
            "the escape \\U0000200B in capital letters between every two characters": "\\U0000200B".join(t),
            "every character as \\U000000XX": "".join(f"\\U{ord(c):08x}" for c in t),
            "\\U000000XX with the escape of a format character between": "\\U0000feff".join(f"\\U{ord(c):08x}" for c in t),
            "a character as the escape of its other letter case": t[:2] + "\\u0074" + t[3] + "\\u004b" + t[5:],
            "a character as the %XX of its other letter case": t[:2] + "%74" + t[3] + "%4B" + t[5:],
            "a character as the escape \\U00000074 of its other letter case": t[:2] + "\\U00000074" + t[3:],
        }

    def steps(self):
        return {"shown": lambda text, token: self.module.shown(text, token=token),
                "hidden_token": self.module.hidden_token, "hidden_outside_escapes": self.module.hidden_outside_escapes}

    def test_a_token_split_by_format_characters_or_written_as_escapes_is_hidden_by_each_step(self):
        for shape, echo in self.shapes().items():
            for name, step in self.steps().items():
                with self.subTest(shape=shape, step=name):
                    self.assertEqual(step(f"bad {echo} given", self.TOKEN), "bad [hidden] given")

    def test_text_that_only_looks_like_the_token_is_kept(self):
        # An escape of a character that is not a format character, a character left out, a broken escape and a %XX of
        # another character stand where the token has its next character, so none is the token.
        # Only \u (4 hex digits) and \U (8) are escapes, each with its own letter case of the u: a \u of 8 digits and a \U of
        # 4 are not (review of PR 634). The first text is what shown writes for U+000E followed by the digits 0001.
        for text in ("f1Tok\\u0041.en+Q7x9", "f1To\u200b.en+Q7x9", "f1Tok\\u200.en+Q7x9", "f1Tok%41.en+Q7x9",
                     "f1Tok\\u000e0001.en+Q7x9", "f1Tok\\u0000200b.en+Q7x9", "f1Tok\\U200b.en+Q7x9", "f1Tok\\U0001.en+Q7x9",
                     "\\U00661Tok.en+Q7x9"):
            for name, step in self.steps().items():
                with self.subTest(text=text, step=name):
                    self.assertEqual(step(text, self.TOKEN), self.module.shown(text) if name == "shown" else text)

    def test_the_text_next_to_the_token_is_never_hidden_or_changed(self):
        # A run of format characters before the token or after it is not a part of it, whatever the form of the token or of
        # the run (review of PR 634). Only the token becomes [hidden].
        t = self.TOKEN
        echoes = {"split by a raw zero width space": t[:5] + "\u200b" + t[5:], "every character as \\u00XX":
                  "".join(f"\\u{ord(c):04x}" for c in t), "every character as %XX": "".join(f"%{ord(c):02x}" for c in t),
                  "the plain token": t}
        for next_to in ("\u200b", "\u200b\ufeff", "\\u200b", "\\U000e0001", "\\U0000200b", "\\udb40\\udc01", "%E2%80%8B"):
            for shape, echo in echoes.items():
                for name, step in self.steps().items():
                    with self.subTest(next_to=ascii(next_to), shape=shape, step=name):
                        expected = f"bad {next_to}[hidden]{next_to} given"
                        self.assertEqual(step(f"bad {next_to}{echo}{next_to} given", t),
                                         self.module.shown(expected) if name == "shown" else expected)

    def test_a_token_that_starts_at_the_last_hex_digit_of_an_escape_of_the_text_is_hidden_as_before(self):
        # The token cd starts at the c that ends \u0b1c. The plain token is found as it was before #620, whatever the escape
        # that it starts in. hidden_outside_escapes never changes an escape, so it keeps the text.
        text = "a \\u0b1cd b"
        self.assertEqual(self.module.shown(text, token="cd"), "a \\u0b1[hidden] b")
        self.assertEqual(self.module.hidden_token(text, "cd"), "a \\u0b1[hidden] b")
        self.assertEqual(self.module.hidden_outside_escapes(text, "cd"), text)
        # U+0B1C is not a format character, so the guard against a start inside the escape of one does not reach it. The same
        # for the b that ends the escape of U+200B and the 1 that ends \U000e0001, which are escapes of format characters (round 2 of PR 634).
        for text, token, hidden in (("a \\u200bd b", "bd", "a \\u200[hidden] b"), ("a \\U000e0001x b", "1x", "a \\U000e000[hidden] b")):
            with self.subTest(text=text):
                self.assertEqual(self.module.shown(text, token=token), hidden)
                self.assertEqual(self.module.hidden_token(text, token), hidden)
                self.assertEqual(self.module.hidden_outside_escapes(text, token), text)

    def test_a_token_that_cannot_start_inside_an_escape_is_hidden_after_a_part_of_one(self):
        # The token Zz-_~! after %A, \u0b1 or \U000e000 and a raw zero width space: the Z cannot be part of an escape, so the
        # text is no escape and the token stands whole for a reader (round 2 of PR 634, field-2).
        zwsp = "\N{ZERO WIDTH SPACE}"
        for before, hidden in (("%A", "%A"), ("\\u0b1", "\\u0b1"), ("\\U000e000", "\\U000e000")):
            for name, step in self.steps().items():
                with self.subTest(before=before, step=name):
                    self.assertEqual(step(f"bad {before}Z{zwsp}z-_~! given", "Zz-_~!"), f"bad {hidden}[hidden] given")

    def test_a_split_token_whose_first_characters_stand_inside_a_format_character_escape_stays_as_written(self):
        # The README lists these as not found: \u20, 0b3, a raw zero width space and f9a2c7d read as the escape of U+200B, 3, the space and
        # f9a2c7d, so the token 0b3f9a2c7d is not in them. Each step leaves the text as it was (round 2 of PR 634).
        zwsp = "\N{ZERO WIDTH SPACE}"
        for token, echo in (("0b3f9a2c7d", "\\u20" + "0b3" + zwsp + "f9a2c7d"), ("01a2b3c4d5", "\\U000e00" + "01a2" + zwsp + "b3c4d5"),
                            ("8b3f9a2c7d", "%E2%80%" + "8b3f9" + zwsp + "a2c7d"), ("u200b3f9a2c", "\\" + "u200b3f" + zwsp + "9a2c"),
                            ("%80%8b3f9a", "%E2" + "%80%8b3f" + zwsp + "9a"), ("udc01b3f9a", "\\udb40\\" + "udc01b3" + zwsp + "f9a")):
            for name, step in self.steps().items():
                with self.subTest(token=token, step=name):
                    text = f"bad {echo} given"
                    self.assertEqual(step(text, token), self.module.shown(text) if name == "shown" else text)

    def test_the_format_characters_that_differ_by_python_version_are_hidden_when_this_python_has_them_as_format_characters(self):
        # U+0890 and U+0891 are format characters from Unicode 14 (Python 3.11), U+13439 to U+1343F from Unicode 15 (Python
        # 3.12). On an older Python they are unassigned (category Cn). The set is read from unicodedata, so a token split by
        # one is hidden when this Python says Cf, and when it says Cn the split is not looked for and the text stays as
        # written (shown writes the character as an escape, as it does for any unassigned character). Round 2 of PR 634.
        t = self.TOKEN
        for cp in (0x0890, 0x0891) + tuple(range(0x13439, 0x13440)):
            c = chr(cp)
            escape = f"\\u{cp:04x}" if cp <= 0xFFFF else f"\\U{cp:08x}"
            for form, echo in (("raw", t[:5] + c + t[5:]), ("escape", t[:5] + escape + t[5:])):
                for name, step in self.steps().items():
                    with self.subTest(code_point=f"U+{cp:04X}", category=unicodedata.category(c), form=form, step=name):
                        text = f"bad {echo} given"
                        if unicodedata.category(c) == "Cf":
                            self.assertEqual(step(text, t), "bad [hidden] given")
                        else:
                            self.assertEqual(step(text, t), self.module.shown(text) if name == "shown" else text)

    def not_found(self):
        """The forms of the token that the READMEs list as not found. Each leaves the token readable to a person, and each
        stays as the text wrote it."""
        t = self.TOKEN
        return {
            "split by U+034F (category Mn)": t[:5] + "\u034f" + t[5:],
            "split by U+FE0F (a variation selector, category Mn)": t[:5] + "\ufe0f" + t[5:],
            "split by U+3164 (category Lo)": t[:5] + "\u3164" + t[5:],
            "split by U+00A0 (a space, category Zs)": t[:5] + "\u00a0" + t[5:],
            "split by U+2800 (category So)": t[:5] + "\u2800" + t[5:],
            "split by U+0000 (category Cc)": t[:5] + "\x00" + t[5:],
            "split by U+E000 (category Co)": t[:5] + "\ue000" + t[5:],
            "split by U+0378 (category Cn)": t[:5] + "\u0378" + t[5:],
            "split by the escape of U+034F": t[:5] + "\\u034f" + t[5:],
            "split by the escape of U+0000": t[:5] + "\\u0000" + t[5:],
            "split by the escape of U+E000": t[:5] + "\\ue000" + t[5:],
            "split by \\xad, as repr writes U+00AD": t[:5] + "\\xad" + t[5:],
            "a character as \\x54": t[:2] + "\\x54" + t[3:],
            "a character as an HTML entity": t[:4] + "&#107;" + t[5:],
            "a character as a hexadecimal HTML entity": t[:4] + "&#x6b;" + t[5:],
            "a character as a full-width letter": "\uff46" + t[1:],
            "one character as \\u and the next as %XX": "\\u0066%31" + t[2:],
            "a part of the token": t[:-1],
            "the bytes of the token in hex": t.encode("utf-8").hex(),
            "the token in base64": base64.b64encode(t.encode("utf-8")).decode("ascii"),
        }

    def test_each_form_that_the_readme_lists_as_not_found_stays_as_written(self):
        for shape, echo in self.not_found().items():
            for name, step in self.steps().items():
                with self.subTest(shape=shape, step=name):
                    text = f"bad {echo} given"
                    self.assertEqual(step(text, self.TOKEN), self.module.shown(text) if name == "shown" else text)

    def test_the_forms_applied_twice_are_found_by_hidden_token_alone(self):
        # #648, #634: %-encoding applied twice and an escape that JSON wrote twice. hidden_token searches the text once more with
        # %25 and two backslashes read as one character, so only it finds them, and shown and hidden_outside_escapes leave them
        # as written (the README lists them under what those two do not find).
        t = self.TOKEN
        twice = {"every character as %25XX": "".join(f"%25{ord(c):02X}" for c in t),
                 "every character as %25xx in lower case": "".join(f"%25{ord(c):02x}" for c in t),
                 "every character as \\\\u00XX": "".join(f"\\\\u{ord(c):04x}" for c in t),
                 "split by an escape that JSON wrote twice": t[:5] + "\\\\u200b" + t[5:],
                 "\\\\u00XX with the escape \\\\u200b between": "\\\\u200b".join(f"\\\\u{ord(c):04x}" for c in t),
                 "%25XX with %25E2%2580%258B between": "%25E2%2580%258B".join(f"%25{ord(c):02x}" for c in t),
                 "URL-escaped twice": urllib.parse.quote(urllib.parse.quote(t, safe=""), safe="")}
        for shape, echo in twice.items():
            for name, step in self.steps().items():
                with self.subTest(shape=shape, step=name):
                    text = f"bad {echo} given"
                    want = "bad [hidden] given" if name == "hidden_token" else self.module.shown(text) if name == "shown" else text
                    self.assertEqual(step(text, t), want)

    SLASH_TOKEN = "f1Tok/en+Q7x9"

    @classmethod
    def slash_shapes(cls):
        """#698: the token with a slash, split by format characters and with the slash written as a backslash and a slash,
        as a JSON encoder that escapes the slash (PHP's json_encode) writes it. SLASH_TOKEN is a test value."""
        t, zw, slash = cls.SLASH_TOKEN, "\u200b", "\\/"
        return {
            "the slash as \\/ and no run": t[:5] + slash + t[6:],
            "a raw zero width space, then the slash as \\/": t[:5] + zw + slash + t[6:],
            "the slash as \\/, then a raw zero width space": t[:5] + slash + zw + t[6:],
            "the escape \\u200b, then the slash as \\/ (what json_encode writes)": t[:5] + "\\u200b" + slash + t[6:],
            "a raw zero width space between every two characters and the slash as \\/": zw.join(slash if c == "/" else c for c in t),
            "the surrogates of JSON, then the slash as \\/": t[:5] + "\\udb40\\udc01" + slash + t[6:],
            "the escape \\U000e0001 on both sides of the slash as \\/": t[:5] + "\\U000e0001" + slash + "\\U000e0001" + t[6:],
            "%E2%80%8B, then the slash as \\/": t[:5] + "%E2%80%8B" + slash + t[6:],
            "a run of every form on both sides of the slash as \\/": t[:5] + "\u200b\\u2060%E2%80%8B" + slash + "\\ufeff" + t[6:],
            "every character as \\u00XX and the slash as \\/": "".join(slash if c == "/" else f"\\u{ord(c):04x}" for c in t),
            "every character as %XX and the slash as \\/": "".join(slash if c == "/" else f"%{ord(c):02x}" for c in t),
            "%XX with %E2%80%8B between and the slash as \\/": "%E2%80%8B".join(slash if c == "/" else f"%{ord(c):02x}" for c in t),
            # Review of PR 714, round 1: the two shapes that only the family of Unicode escapes reads with the slash as \/.
            "every character as \\u00XX with \\u200b between and the slash as \\/":
                "\\u200b".join(slash if c == "/" else f"\\u{ord(c):04x}" for c in t),
            "every character as \\U000000XX and the slash as \\/": "".join(slash if c == "/" else f"\\U{ord(c):08x}" for c in t),
        }

    def test_a_split_token_with_its_slash_written_as_backslash_slash_is_hidden_by_each_step(self):
        for shape, echo in self.slash_shapes().items():
            for name, step in self.steps().items():
                with self.subTest(shape=shape, step=name):
                    self.assertEqual(step(f"bad {echo} given", self.SLASH_TOKEN), "bad [hidden] given")

    # A token that starts with a slash and one that holds two. A copy that reads \/ only at the first slash of a token, or only
    # between two of its characters, passes the token f1Tok/en+Q7x9 (review of PR 714, round 1).
    SLASH_TOKENS = ("/en+Q7x9Tok", "f1/Tok/en")

    def test_a_token_that_starts_with_a_slash_or_holds_two_is_hidden_with_each_slash_as_backslash_slash(self):
        slash, zw = "\\/", "\u200b"
        for token in self.SLASH_TOKENS:
            echoes = {"each slash as \\/ and no run": token.replace("/", slash),
                      "each slash as \\/ and a raw zero width space between every two characters":
                          zw.join(slash if c == "/" else c for c in token),
                      "each slash as \\/ and \\u200b between every two characters":
                          "\\u200b".join(slash if c == "/" else c for c in token),
                      "every character as %XX and each slash as \\/": "".join(slash if c == "/" else f"%{ord(c):02x}" for c in token)}
            for shape, echo in echoes.items():
                for name, step in self.steps().items():
                    with self.subTest(token=token, shape=shape, step=name):
                        self.assertEqual(step(f"bad {echo} given", token), "bad [hidden] given")

    def test_text_that_only_looks_like_a_slash_written_as_backslash_slash_is_kept(self):
        # Two copies of \/, a backslash with no slash after it, a character between the backslash and the slash or in front of
        # a plain slash, four backslashes before a slash (two after one level is undone), and \\/ written twice (two
        # slashes after one level is undone) are not the token.
        for text in ("f1Tok\\/\\/en+Q7x9", "f1Tok\\en+Q7x9", "f1Tok/\\en+Q7x9", "f1Tok:/en+Q7x9", "f1Tok\\\\\\\\/en+Q7x9",
                     "f1Tok\\\\/\\\\/en+Q7x9"):
            for name, step in self.steps().items():
                with self.subTest(text=text, step=name):
                    self.assertEqual(step(text, self.SLASH_TOKEN), self.module.shown(text) if name == "shown" else text)

    def test_a_split_token_with_its_slash_written_twice_is_found_by_hidden_token_alone(self):
        # #698: the twice forms of a split token with a slash. hidden_token searches the text once more with one level undone, so
        # the slash written \\/ (a second pass of an encoder that leaves the slash alone), \\\/ (a second pass of one that
        # escapes it, as PHP's json_encode does) and %252F (%-encoding twice) comes out as \/ and %2F, and the split forms read it.
        # shown and hidden_outside_escapes do not look for them, as for the other twice forms.
        t, zw, twice, php_twice = self.SLASH_TOKEN, "\u200b", "\\\\/", "\\\\\\/"
        echoes = {"the slash as \\\\/ and no run": t[:5] + twice + t[6:],
                  "an escape that JSON wrote twice, then the slash as \\\\/": t[:5] + "\\\\u200b" + twice + t[6:],
                  "the slash as \\\\\\/ (two passes of an encoder that escapes it) and no run": t[:5] + php_twice + t[6:],
                  "an escape and the slash after two passes of an encoder that escapes the slash":
                      t[:5] + "\\\\u200b" + php_twice + t[6:],
                  "every character as \\\\u00XX and the slash as \\\\\\/":
                      "".join(php_twice if c == "/" else f"\\\\u{ord(c):04x}" for c in t),
                  "every character as \\\\u00XX and the slash as \\\\/": "".join(twice if c == "/" else f"\\\\u{ord(c):04x}" for c in t),
                  "%25XX with %25E2%2580%258B between, the slash as %252F": "%25E2%2580%258B".join(f"%25{ord(c):02x}" for c in t),
                  "split by a zero width space and URL-escaped twice": urllib.parse.quote(urllib.parse.quote(t[:5] + zw + t[5:], safe=""), safe="")}
        for shape, echo in echoes.items():
            for name, step in self.steps().items():
                with self.subTest(shape=shape, step=name):
                    text = f"bad {echo} given"
                    want = "bad [hidden] given" if name == "hidden_token" else self.module.shown(text) if name == "shown" else text
                    self.assertEqual(step(text, t), want)

    def test_a_one_character_token_written_as_an_escape_is_hidden_and_a_character_inside_an_escape_stays_only_for_hidden_outside_escapes(self):
        # The escape \u0031 is the token itself, so both steps hide it. The 1 at the end of \U000e0001 is part of an escape of
        # another character. hidden_token hides it too, because Lite's raw text can hold a literal escape whose digits are the
        # token (#574), and hidden_outside_escapes leaves it, because it never changes an escape that a step wrote.
        text = "a \\u0031 b \\U000e0001 c1"
        self.assertEqual(self.module.hidden_token(text, "1"), "a [hidden] b \\U000e000[hidden] c[hidden]")
        self.assertEqual(self.module.hidden_outside_escapes(text, "1"), "a [hidden] b \\U000e0001 c[hidden]")

    def test_a_token_with_a_percent_sign_a_backslash_or_a_character_above_U_FFFF_is_hidden_in_each_form(self):
        for token, echoes in (("ab%25cd", ("ab%25cd", "ab%2525cd", "\\u0061b\\u0025\\u200b25cd")),
                              ("a\\b", ("a\\b", "a\u200b\\b", "%61\\%62")),
                              ("a\U0001f600b", ("a\U0001f600b", "a\\U0001f600b", "a\\ud83d\\ude00b", "a%F0%9F%98%80b",
                                                "a\u200b\\ud83d\\ude00\\u200bb"))):
            for echo in echoes:
                for name, step in self.steps().items():
                    with self.subTest(token=token, echo=echo, step=name):
                        self.assertEqual(step(f"bad {echo} given", token), "bad [hidden] given")

    def seconds_of_a_failed_search(self, token, unit, size, limit, end=""):
        """The seconds that the three steps take together for `size` characters of `unit` repeated, in a child that is stopped
        after `limit` seconds. No copy of `unit` is the token. At the end, the token split by a raw zero width space is
        hidden, so a pattern that finds nothing does not pass. With `end`, the text ends with it, and only
        hidden_outside_escapes is timed: the other two steps hide the match that ends in `end`, inside the last escape, and
        hidden_outside_escapes skips that match and searches again from the next character (review of PR 634, round 2)."""
        code = ("import importlib.util, json, sys, time\n"
                "spec = importlib.util.spec_from_file_location('m', sys.argv[1])\n"
                "m = importlib.util.module_from_spec(spec)\n"
                "spec.loader.exec_module(m)\n"
                "token, unit, end = json.loads(sys.stdin.read())\n"
                "size = int(sys.argv[2])\n"
                "text = unit * max(1, size // len(unit)) + end\n"
                "tail = '\\u200b'.join(token)\n"
                "plain = m.shown(text)\n"
                "started = time.perf_counter()\n"
                "if end:\n"
                "    assert m.hidden_outside_escapes(text, token) == text\n"
                "else:\n"
                "    assert m.shown(text, token=token) == plain\n"
                "    assert m.hidden_token(text, token) == text and m.hidden_outside_escapes(text, token) == text\n"
                "seconds = time.perf_counter() - started\n"
                "head = unit * max(1, 20000 // len(unit))\n"
                "assert m.shown(head + tail, token=token) == m.shown(head) + '[hidden]'\n"
                "assert m.hidden_token(head + tail, token) == head + '[hidden]'\n"
                "assert m.hidden_outside_escapes(head + tail, token) == head + '[hidden]'\n"
                "print(seconds)\n")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = str(Path(self.module.__file__))
            if hasattr(self.module, "planted_source"):
                path = str(Path(tmp) / "planted_mc_common.py")
                Path(path).write_text(self.module.planted_source, encoding="utf-8")
            try:
                # The unit goes in on stdin: a text of 400,000 characters is too long for one argument.
                r = subprocess.run([sys.executable, "-I", "-c", code, path, str(size)],
                                   input=json.dumps([token, unit, end]).encode("utf-8"), capture_output=True, timeout=limit)
            except subprocess.TimeoutExpired:
                return None
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace")[-300:])
        return float(r.stdout)

    def time_cases(self):
        """(what the text is, the token, the unit that the text repeats, the characters of the text). No unit holds the token.
        A run of escapes each ending in the first character of the token, the near miss of the token repeated, plain text,
        and the same on 400,000 characters, which is the size of the tool_data that the runner scrubs (review of PR 643)."""
        t, miss = self.TOKEN, self.TOKEN[:-1]
        return [
            ("each copy of a token prefix followed by 400 raw zero width spaces", t, miss + "\u200b" * 400, 200_000),
            ("each copy of a token prefix followed by 60 escapes", t, miss + "\\u200b" * 60, 200_000),
            ("each copy of a token prefix followed by a mixed run", t,
             miss + "\u200b\\u200b\u2060\\ufeff\\udb40\\udc01\\U000e0001" * 25, 200_000),
            ("a run of \\ufeff escapes and a token that starts with f", t, "\\ufeff" * 33_333, 200_000),
            ("a run of \\u200b escapes and a token that starts with b", "b1Tok.en+Q7x9", "\\u200b" * 33_333, 200_000),
            ("a run of \\U000e0001 escapes and a token that starts with 1", "1Tok.en+Q7x9", "\\U000e0001" * 20_000, 200_000),
            ("a run of \\U0000200b escapes and a token that starts with b", "b1Tok.en+Q7x9", "\\U0000200b" * 20_000, 200_000),
            ("a run of surrogate pairs and a token that starts with 1", "1Tok.en+Q7x9", "\\udb40\\udc01" * 16_666, 200_000),
            ("a run of %E2%80%8B and a token that starts with b", "b1Tok.en+Q7x9", "%E2%80%8B" * 22_222, 200_000),
            ("a run of escapes after a character that is not an escape", t, "x" + "\\ufeff" * 33_333, 200_000),
            ("the near miss of the token repeated", t, miss, 200_000),
            ("plain text", t, "lorem ipsum dolor sit amet. ", 200_000),
            ("400,000 characters of \\ufeff escapes", t, "\\ufeff" * 66_666, 400_000),
            ("400,000 characters of the near miss repeated", t, miss, 400_000),
            # Round 2 of PR 634: a token whose first characters end an escape of the run, so that a match can start at an
            # earlier hex digit of the escape, and a token that starts inside the form of a format character at a u, a
            # percent sign or a backslash. Each grew 4.0 times for each doubling before the guard of inside_a_unit.
            ("a run of \\u200b escapes and a token that starts with 0b", "0b3f9a2c7d", "\\u200b" * 33_333, 200_000),
            ("a run of \\ufeff escapes and a token that starts with ff", "ff3a9c2d7b", "\\ufeff" * 33_333, 200_000),
            ("a run of \\ufeff escapes and a token that starts with eff", "eff3a9c2d7", "\\ufeff" * 33_333, 200_000),
            ("a run of \\U0000200b escapes and a token that starts with 0b", "0b3f9a2c7d", "\\U0000200b" * 20_000, 200_000),
            ("a run of \\U000e0001 escapes and a token that starts with 01", "01a2b3c4d5", "\\U000e0001" * 20_000, 200_000),
            ("a run of %E2%80%8B and a token that starts with 8b", "8b3f9a2c7d", "%E2%80%8B" * 22_222, 200_000),
            ("a run of %EF%BB%BF and a token that starts with bf", "bf3a9c2d7e", "%EF%BB%BF" * 22_222, 200_000),
            ("a run of \\u200b escapes and a token that starts with 200b", "200b3f9a2c", "\\u200b" * 33_333, 200_000),
            ("a run of \\U000e0001 escapes, a Q and the token 01Q", "01Q", "\\U000e0001" * 20_000, 200_000, "Q"),
            ("a run of \\u200b escapes and a token that starts with u200b", "u200b3f9a2c", "\\u200b" * 33_333, 200_000),
            ("a run of \\U000e0001 escapes and a token that starts with U000e0001", "U000e0001Q1x", "\\U000e0001" * 20_000, 200_000),
            ("a run of \\u200b escapes and a token that starts with a backslash and u200b", "\\u200bQ1x", "\\u200b" * 33_333, 200_000),
            ("a run of %E2%80%8B and a token that starts with %80%8B", "%80%8BQ1x", "%E2%80%8B" * 22_222, 200_000),
            ("a run of surrogate pairs and a token that starts with a backslash and udc01", "\\udc01Q1x",
             "\\udb40\\udc01" * 16_666, 200_000),
            # #685: the 01 of \udc01 and the 81 of %F3%A0%80%81 stand 10 characters into the 12 of a form, and only the
            # look-behind of distance 10 guards them.
            ("a run of surrogate pairs and a token that starts with 01", "01a2b3c4d5", "\\udb40\\udc01" * 16_666, 200_000),
            ("a run of %F3%A0%80%81 and a token that starts with 81", "81a2b3c4d5", "%F3%A0%80%81" * 16_666, 200_000),
            # #698: the slash written as \/ . The near miss of the slash token with \/ in it, alone and before a run, a run of
            # \/ and a token that starts with a slash, and a long run of backslashes before a token that starts with a slash,
            # where a way of the slash that reads more than one backslash would start a match at each of them.
            ("the near miss of a token with its slash as \\/ repeated", self.SLASH_TOKEN,
             self.SLASH_TOKEN[:-1].replace("/", "\\/"), 200_000),
            ("each copy of a near miss with its slash as \\/ followed by 60 escapes", self.SLASH_TOKEN,
             self.SLASH_TOKEN[:-1].replace("/", "\\/") + "\\u200b" * 60, 200_000),
            ("a run of \\/ and a token that starts with a slash", "/en+Q7x9Tok", "\\/", 200_000),
            # One run of 200,000 backslashes and a q. The unit is the whole text, so a way that reads the slash after any number
            # of backslashes (\\+/) reads each run to its end from each backslash, and takes the square of the text (review of
            # PR 714, round 1: runs of 20,000 took the square of the run only, 1.4 s, under the bar).
            ("a run of backslashes and a token that starts with a slash", "/en+Q7x9Tok", "\\" * 200_000 + "q", 200_000),
        ]

    def test_a_search_that_finds_nothing_takes_time_in_step_with_the_text(self):
        # A pattern that tries each way of splitting a run again at every end of it, or starts a match at the last hex digit
        # of each escape of a run, takes the square of the run or more, and one that repeats a repeat takes longer than the
        # child is let run. The bar is 2 seconds for the three steps together.
        for what, token, unit, size, *end in self.time_cases():
            if not what.startswith(self.only):
                continue
            with self.subTest(what=what):
                seconds = self.seconds_of_a_failed_search(token, unit, size, 10, *end)
                self.assertIsNotNone(seconds, "the search took over 10 seconds")
                print(f"time case, {what}: {seconds:.3f} s for {size} characters", file=sys.stderr)
                self.assertLess(seconds, 2)


# Each plant: (what it takes out, the old text of mc_common.py, the new text, the case that must find it). A case written
# `name:what` runs only the time cases whose text starts with `what`, so a plant that makes the search slow stops at the
# first case that it slows.
SPLIT_SHAPES = "test_a_token_split_by_format_characters_or_written_as_escapes_is_hidden_by_each_step"
SPLIT_TIME = "test_a_search_that_finds_nothing_takes_time_in_step_with_the_text"
SPLIT_LOOK_ALIKE = "test_text_that_only_looks_like_the_token_is_kept"
SPLIT_NEXT_TO = "test_the_text_next_to_the_token_is_never_hidden_or_changed"
SPLIT_ONE_CHARACTER = "test_a_one_character_token_written_as_an_escape_is_hidden_and_a_character_inside_an_escape_stays_only_for_hidden_outside_escapes"
SPLIT_LAST_DIGIT = "test_a_token_that_starts_at_the_last_hex_digit_of_an_escape_of_the_text_is_hidden_as_before"
SPLIT_SLASH = "test_a_split_token_with_its_slash_written_as_backslash_slash_is_hidden_by_each_step"
SPLIT_SLASH_KEPT = "test_text_that_only_looks_like_a_slash_written_as_backslash_slash_is_kept"
SPLIT_SLASH_TWICE = "test_a_split_token_with_its_slash_written_twice_is_found_by_hidden_token_alone"
SPLIT_PLANTS = [
    ("no run of format characters is looked for between two characters", '    run = "(?:" + format_run_unit() + ")*"\n',
     '    run = ""\n', SPLIT_SHAPES),
    ("a raw format character is not part of a run", '    units = {1: ["[" + "".join(re.escape(chr(c)) for c in chars) + "]"],\n',
     '    units = {1: ["(?!)"],\n', SPLIT_SHAPES),
    ("the escape of a format character up to U+FFFF is not part of a run",
     '             6: [ESCAPE_U + hex_alternatives([f"{c:04x}" for c in chars if c <= 0xFFFF])],\n', '             6: ["(?!)"],\n', SPLIT_SHAPES),
    ("the escape of 8 digits of a format character is not part of a run",
     '             10: [ESCAPE_BIG_U + hex_alternatives([f"{c:08x}" for c in chars])]}\n', '             10: ["(?!)"]}\n', SPLIT_SHAPES),
    ("the surrogates of JSON for a format character above U+FFFF are not part of a run",
     '        units[12] = [ESCAPE_U + f"{high:04x}" + ESCAPE_U + hex_alternatives(lows) for high, lows in sorted(pairs.items())]\n',
     "        units[12] = []\n", SPLIT_SHAPES),
    ("the %XX bytes of a format character are not part of a run",
     '        units.setdefault(3 * size, []).append(hex_alternatives(codes))\n', "        pass\n", SPLIT_SHAPES),
    ("any escape of up to U+FFFF stands for a format character",
     '             6: [ESCAPE_U + hex_alternatives([f"{c:04x}" for c in chars if c <= 0xFFFF])],\n',
     '             6: [ESCAPE_U + "[0-9a-f]{4}"],\n', SPLIT_LOOK_ALIKE),
    ("a character is not looked for as \\u00XX and \\U000000XX",
     '                ways += [rf"{ESCAPE_U}{ord(x):04x}", rf"{ESCAPE_BIG_U}{ord(x):08x}"]\n', "                pass\n", SPLIT_SHAPES),
    ("a character is not looked for as \\U000000XX",
     '                ways += [rf"{ESCAPE_U}{ord(x):04x}", rf"{ESCAPE_BIG_U}{ord(x):08x}"]\n',
     '                ways += [rf"{ESCAPE_U}{ord(x):04x}"]\n', SPLIT_SHAPES),
    ("a character is not looked for as %XX", "for ways in (unicode_ways, percent_ways)]", "for ways in (unicode_ways,)]", SPLIT_SHAPES),
    ("a character is not looked for as the escape of its other letter case",
     "    return [x for x in dict.fromkeys((c, c.lower(), c.upper())) if len(x) == 1]\n", "    return [c]\n", SPLIT_SHAPES),
    ("the u of an escape of 4 digits is read in either letter case", 'ESCAPE_U = r"(?-i:\\\\u)"\n', 'ESCAPE_U = r"\\\\u"\n',
     SPLIT_LOOK_ALIKE),
    ("the U of an escape of 8 digits is read in either letter case", 'ESCAPE_BIG_U = r"(?-i:\\\\U)"\n', 'ESCAPE_BIG_U = r"\\\\U"\n',
     SPLIT_LOOK_ALIKE),
    ("a run may stand after the last character of the token", '    return re.escape(token) + "|" + "|".join(chains)\n',
     '    return re.escape(token) + "|" + "|".join(chain + run for chain in chains)\n', SPLIT_NEXT_TO),
    ("a run may stand before the first character of the token", '    return re.escape(token) + "|" + "|".join(chains)\n',
     '    return re.escape(token) + "|" + "|".join(run + chain for chain in chains)\n', SPLIT_NEXT_TO),
    ("the plain token is looked for only where a split token may start", '    return re.escape(token) + "|" + "|".join(chains)\n',
     '    return "|".join(chains)\n', SPLIT_LAST_DIGIT),
    ("the run is a repeat of a repeat", '    run = "(?:" + format_run_unit() + ")*"\n',
     '    run = "(?:(?:" + format_run_unit() + ")+)*"\n', SPLIT_TIME + ":each copy of a token prefix followed by 400"),
    ("a match may start inside the escape of a format character (the look-behinds are left out)",
     'for k in range(1, max(units)))\n', 'for k in ())\n',
     SPLIT_TIME + ":a run of \\u200b escapes and a token that starts with 0b"),
    ("a match may start at any place inside a form but the first one that is guarded",
     'for k in range(1, max(units)))\n', 'for k in range(1, 2))\n',
     SPLIT_TIME + ":a run of \\u200b escapes and a token that starts with 0b"),
    ("a match may start 10 characters into a form (the look-behind of distance 10 is left out)",
     'for k in range(1, max(units)))\n', 'for k in range(1, max(units)) if k != 10)\n',
     SPLIT_TIME + ":a run of surrogate pairs and a token that starts with 01"),
    ("a match may start 10 characters into a form of %XX bytes (the look-behind of distance 10 is left out)",
     'for k in range(1, max(units)))\n', 'for k in range(1, max(units)) if k != 10)\n',
     SPLIT_TIME + ":a run of %F3%A0%80%81 and a token that starts with 81"),
    ("the look-aheads of the guard do not read the escapes of 4 digits",
     'if size > n for way in units[size])\n', 'if size > n for way in units[size] if not way.startswith("(?-i:"))\n',
     SPLIT_TIME + ":a run of \\u200b escapes and a token that starts with 0b"),
    ("the look-aheads of the guard do not read the escapes of 8 digits",
     'if size > n for way in units[size])\n', 'if size > n and size != 10 for way in units[size])\n',
     SPLIT_TIME + ":a run of \\U000e0001 escapes and a token that starts with 01"),
    ("the look-aheads of the guard do not read the %XX bytes",
     'if size > n for way in units[size])\n', 'if size > n for way in units[size] if way.startswith("(?-i:"))\n',
     SPLIT_TIME + ":a run of %E2%80%8B and a token that starts with 8b"),
    ("a match may start at a place where hidden_outside_escapes skips it and searches again",
     'for k in range(1, max(units)))\n', 'for k in ())\n',
     SPLIT_TIME + ":a run of \\U000e0001 escapes, a Q and the token 01Q"),
    ("only a first character that is a hex digit is guarded", "if first and c in INSIDE_A_UNIT else way",
     'if first and c in "0123456789abcdefABCDEF" else way',
     SPLIT_TIME + ":a run of \\u200b escapes and a token that starts with u200b"),
    ("a match may start at the first character of a form", '    return "(?!" + longer_than(1) + ")" + "".join(',
     '    return "".join(', SPLIT_TIME + ":a run of \\u200b escapes and a token that starts with a backslash"),
    ("the plain token is guarded as well", '    return re.escape(token) + "|" + "|".join(chains)\n',
     '    return "(?=" + re.escape(token[0]) + ")" + inside_a_unit() + re.escape(token) + "|" + "|".join(chains)\n', SPLIT_LAST_DIGIT),
    ("hidden_outside_escapes hides a match that starts inside an escape",
     "        if inside_an_escape(escapes, starts, m.start()):", "        if False:", SPLIT_ONE_CHARACTER),
    # #698: the slash written as \/ .
    ("a slash is not looked for as \\/ in the family of escapes of Unicode",
     '    ways = [plain_way(c, first)] + ([JSON_SLASH] if c == "/" else [])\n', "    ways = [plain_way(c, first)]\n", SPLIT_SLASH),
    ("a slash is not looked for as \\/ in the family of %XX",
     '    return ways if c == "%" else [plain_way(c, first)] + ([JSON_SLASH] if c == "/" else []) + ways\n',
     '    return ways if c == "%" else [plain_way(c, first)] + ways\n', SPLIT_SLASH),
    ("any character before a slash reads as the backslash of \\/", 'JSON_SLASH = r"\\\\/"\n', 'JSON_SLASH = r".?/"\n', SPLIT_SLASH_KEPT),
    ("the slash is read after any number of backslashes", 'JSON_SLASH = r"\\\\/"\n', 'JSON_SLASH = r"\\\\+/"\n',
     SPLIT_TIME + ":a run of backslashes and a token that starts with a slash"),
    ("hidden_token does not search the text with one level undone for a slash",
     "        return hidden_with_one_level_undone(text, pattern)\n",
     '        return re.sub(pattern, "[hidden]", text, flags=re.IGNORECASE)\n', SPLIT_SLASH_TWICE),
    # Review of PR 714, round 1: two passes of an encoder that escapes the slash write it as \\\/ , which the one-level undo reads
    # as \/ (two backslashes to one, then a backslash and a slash to a slash, then the slash way of the finder).
    ("a backslash and a slash are not read as a slash in the text with one level undone",
     'UNDO_ONE_LEVEL = re.compile(r"%25|\\\\\\\\|\\\\/")\n', 'UNDO_ONE_LEVEL = re.compile(r"%25|\\\\\\\\")\n', SPLIT_SLASH_TWICE),
]


class PlantedTokenSplitDefects(unittest.TestCase):
    """Each plant changes one rule of mc_common.py, and the case that it names must fail on the changed copy."""

    def test_each_plant_fails_the_case_that_it_names(self):
        for description, old, new, case in SPLIT_PLANTS:
            with self.subTest(plant=description):
                case, _, only = case.partition(":")
                planted = type("PlantedTokenSplitCase", (TokenSplitByAnEscape,),
                               {"module": planted_mc_common(old, new), "only": only})
                result = unittest.TestResult()
                planted(case).run(result)
                self.assertEqual(result.testsRun, 1)
                self.assertTrue(result.failures or result.errors, f"the plant '{description}' passed {case}")


class CutWholeEscapes(unittest.TestCase):
    """mc_common.cut_whole_escapes: a second cut of a text whose escapes shown() already wrote leaves an escape that the cut
    would split out whole (#378). Text with no escape at the cut is cut as text[:limit]."""

    def test_a_text_no_longer_than_the_limit_is_kept_and_a_plain_text_is_cut_at_the_limit(self):
        self.assertEqual(mc_common.cut_whole_escapes("abc", 3), "abc")
        self.assertEqual(mc_common.cut_whole_escapes("abcd", 3), "abc")
        self.assertEqual(mc_common.cut_whole_escapes("", 3), "")

    def test_an_escape_that_ends_at_the_limit_is_kept(self):
        self.assertEqual(mc_common.cut_whole_escapes("a" * 194 + "\\u202e" + "tail", 200), "a" * 194 + "\\u202e")
        self.assertEqual(mc_common.cut_whole_escapes("a" * 190 + "\\U000e0001tail", 200), "a" * 190 + "\\U000e0001")

    def test_an_escape_across_the_limit_is_left_out_whole(self):
        for _, c, _, escape in HIDDEN_CASES:
            for n in range(186, 200):
                text = mc_common.shown("a" * n + c + "b" * 20)
                with self.subTest(escape=escape, letters=n):
                    out = mc_common.cut_whole_escapes(text, 200)
                    self.assertIsNone(PARTIAL_AT_END.search(out), out[-12:])
                    self.assertEqual(out, text[:200] if n + len(escape) <= 200 else "a" * n)

    def test_a_second_cut_of_a_text_that_shown_cut_gives_the_same_as_one_cut(self):
        text = "x" * 150 + "\n" * 20 + "y" * 50
        self.assertEqual(mc_common.cut_whole_escapes(mc_common.shown(text), 200), mc_common.shown(text, 200))


class ClassifyLimit(unittest.TestCase):
    """classify with a limit cuts the message after the escapes, with no part of an escape at the end (#378)."""

    def test_an_escape_across_the_limit_is_left_out_whole(self):
        got = mc_common.classify({"status": "unavailable", "message": "a" * 298 + "\u202e" + "b"}, limit=300)
        self.assertEqual(got, ("unavailable", "a" * 298))

    def test_an_escape_that_fits_is_kept_and_a_plain_message_is_cut_as_before(self):
        self.assertEqual(mc_common.classify({"status": "error", "message": "a" * 294 + "\u202e" + "b"}, limit=300),
                         ("error", "a" * 294 + "\\u202e"))
        self.assertEqual(mc_common.classify({"status": "error", "message": "z" * 400}, limit=300), ("error", "z" * 300))

    def test_an_escape_that_an_engine_already_wrote_across_the_limit_is_left_out_whole(self):
        # #405: Windmill's isError path gives classify a text that already holds escapes. The limit of shown would cut that
        # escape as text, so classify cuts with cut_whole_escapes.
        for before, shown in ((297, ""), (294, "\\u202e")):
            with self.subTest(before=before):
                got = mc_common.classify({"status": "error", "message": "a" * before + "\\u202e" + "b" * 20}, limit=300)
                self.assertEqual(got, ("error", "a" * before + shown))


# #421: a step can read an answer that its output cannot hold, when json.loads goes deeper than json.dumps with an
# indent. Python 3.10, 3.11 and 3.12 write with an indent in Python, which stops near 1,000 levels with RecursionError.
# Python 3.13 writes it in C, which stops near 10,000 levels on Linux, where its json.loads stops too. So each case
# takes its depth from DEPTHS on the Python that runs it, and it is skipped when there is none. The writer makes the
# text of each level above the one where it stops, and the memory for it grows with the square of the depth (about
# 300 MB at 10,000 levels on Python 3.13), so DEPTHS ends at 12,000. TOKEN stands for a token in the answer: the stop
# never prints it.
DEPTHS = (2000, 5000, 12000)
WRITES = 900
TOKEN = "token-421-never-printed"


def nested(depth):
    """An object nested depth levels deep, with TOKEN at the bottom."""
    value = TOKEN
    for _ in range(depth):
        value = {"k": value}
    return value


def nested_text(depth):
    """The JSON of nested(depth), made as text, so that no writer of this Python has to go that deep."""
    return '{"k": ' * depth + json.dumps(TOKEN) + "}" * depth


def reads(text):
    """True when json.loads of this Python reads the text. Python 3.10 and 3.11 stop near 1,000 levels, and 3.12 and
    3.13 near 10,000 on Linux and near 3,000 on Windows."""
    try:
        json.loads(text)
    except RecursionError:
        return False
    return True


def writes(depth):
    """True when json.dumps of this Python writes nested(depth) with an indent, as output_text does. The probe gives
    indent 0, which takes the same path through the writer as indent 2 but adds no spaces. So its text grows with the
    depth and not with the square of the depth."""
    try:
        json.dumps(nested(depth), indent=0, ensure_ascii=False)
    except RecursionError:
        return False
    return True


def too_deep_to_write():
    """The first depth of DEPTHS that json.dumps of this Python cannot write, or None."""
    return next((depth for depth in DEPTHS if not writes(depth)), None)


def read_and_not_written():
    """The first depth of DEPTHS that json.loads of this Python reads and json.dumps cannot write, or None. Only at
    such a depth can a step read an answer and then fail to write it (#421)."""
    return next((depth for depth in DEPTHS if reads(nested_text(depth)) and not writes(depth)), None)


def depths_named(depths=DEPTHS):
    """The depths for the reason of a skip: "500", "500 and 2,000", or "2,000, 5,000 and 12,000"."""
    named = [f"{depth:,}" for depth in depths]
    return named[0] if len(named) == 1 else ", ".join(named[:-1]) + " and " + named[-1]


def returns(out):
    def run(doc, config):
        return out
    return run


def stop_problems(code, written, errors="", message=None, token=TOKEN):
    """What is wrong with what a step printed for an output nested too deep to write. It must be one JSON object with status
    error, continue false and one message that says the output could not be written and names RecursionError, with exit
    code 1, and no part of the output (TOKEN) may be printed on stdout or on stderr (errors). With `message`, the one
    message must be that text, and `token` stands for the part of the output, which is not printed in any letter case."""
    problems = []
    if code != 1:
        problems.append(f"exit code {code!r}, not 1")
    if token.lower() in written.lower():
        problems.append("the token in the output is printed on stdout")
    if token.lower() in errors.lower():
        problems.append("the token in the output is printed on stderr")
    try:
        out = json.loads(written)
    except (ValueError, RecursionError) as failed:
        return problems + [f"stdout is not one JSON object: {type(failed).__name__}"]
    if not isinstance(out, dict):
        return problems + ["stdout is not a JSON object"]
    if sorted(out) != ["continue", "messages", "status"] or out["status"] != "error" or out["continue"] is not False:
        problems.append(f"status {ascii(out.get('status'))[:40]}, continue {ascii(out.get('continue'))[:40]}, "
                        f"keys {ascii(sorted(out))[:200]}")
    messages = out.get("messages")
    if message is not None:
        if messages != [message]:
            problems.append(f"messages {ascii(messages)[:300]}")
    elif not (isinstance(messages, list) and len(messages) == 1 and isinstance(messages[0], str)
              and "could not be written" in messages[0] and "RecursionError" in messages[0]):
        problems.append(f"messages {ascii(messages)[:300]}")
    return problems


def deep_output_problems(mc, depth):
    """What goes wrong when main of mc (mc_common, or a planted copy) gets an output nested depth deep from its step."""
    out = {"status": "ok", "continue": True, "messages": [], "token": TOKEN, "rows": [{"detail": nested(depth)}]}
    try:
        code, written = run_main_text(returns(out), "{}", mc)
    except Exception as failed:
        return [f"main raised {type(failed).__name__}"]
    return stop_problems(code, written)


def build_findings_with_a_deep_deadlock(depth):
    """Runs build_findings.py on the command line, as the step runner does, with the input of the case
    one-finding-per-server-per-category-with-its-own-slice and a deadlocks row that holds an object nested depth deep.
    Returns (exit code, stdout, stderr)."""
    case = cb.load(cb.MC / "cases" / "build_findings" / "one-finding-per-server-per-category-with-its-own-slice.json")
    doc = case["input"]
    doc["servers"][1]["deadlocks"]["deadlocks"][0]["detail"] = "@@deep@@"
    text = json.dumps(doc).replace('"@@deep@@"', nested_text(depth))
    r = subprocess.run([sys.executable, str(cb.MC / "build_findings.py")], input=text.encode("utf-8"), capture_output=True,
                       cwd=str(cb.MC.parents[1]))
    return r.returncode, r.stdout.decode("utf-8"), r.stderr.decode("utf-8", "replace")


def planted_mc_common(old, new):
    """A copy of mc_common.py with one change made, as a module."""
    path = cb.MC / "mc_common.py"
    source = path.read_text(encoding="utf-8")
    assert source.count(old) == 1, old
    module = types.ModuleType("planted_mc_common")
    module.__file__ = str(path)
    module.planted_source = source.replace(old, new)
    exec(compile(module.planted_source, str(path), "exec"), module.__dict__)
    return module


STOP = "        out, text = unwritable_output(e)\n"
GUARD = ("    try:\n        text = output_text(out)\n"
         "    except Exception as e:  # such as RecursionError for a value nested deeper than json.dumps goes\n" + STOP)
# Each plant: (what it takes out, the old text of mc_common.py, the new text). Each must fail the case of deep_output_problems.
MAIN_PLANTS = [
    ("the output is written outside the guard, as before #421", GUARD, "    text = output_text(out)\n"),
    ("the stop keeps the continue of the output, so the exit code is 0", STOP, "        text = unwritable_output(e)[1]\n"),
    ("the stop writes the output again, with no indent", STOP, '        text = json.dumps(out) + "\\n"\n'),
]

# #439: outputs that json.dumps refuses, and outputs that are not an object. TOKEN_439 stands for a part of the output. It
# is made at run time, so no line of this file that a traceback shows holds it.
TOKEN_439 = "token-439-" + "never-printed"
OK = {"status": "ok", "continue": True, "messages": []}
NOT_WRITTEN = "the step failed: its output could not be written as JSON: "
NOT_AN_OBJECT = "the step failed: its output is not a JSON object: "


class TokenNan(float):
    """NaN with the token as its repr, so that the text of the ValueError of json.dumps holds the token."""
    def __repr__(self):
        return TOKEN_439


def made_class(base=()):
    """A class made from data, as no step does: its name holds a line break, the token and U+202E."""
    return type("x\n" + TOKEN_439 + "\u202e", base, {})


class ClaimsAClass:
    """An object whose __class__ names a class made from data."""
    @property
    def __class__(self):
        return made_class()


class ClassRaises:
    """An object whose __class__ raises, with the token in the text of the error."""
    @property
    def __class__(self):
        raise RuntimeError(TOKEN_439)


class ItemsRaise(dict):
    """A dict whose items, which json.dumps reads for a subclass of dict, raise an error of a class made from data."""
    def items(self):
        raise made_class((Exception,))(TOKEN_439)


class NotAnException(BaseException):
    """An error that is not an Exception, so a try that catches Exception lets it through (#486)."""


def name_raises(raised):
    """An error class whose metaclass has a __name__ that raises an error of the class `raised`, with the token in its
    text. No step makes such a class (#486)."""
    class NameRaises(type):
        @property
        def __name__(cls):
            raise raised(TOKEN_439)
    return NameRaises("NameRaisesError", (Exception,), {})


def write_raises(error):
    """An output whose write raises an error of the class `error`, from the items of a subclass of dict."""
    class ItemsRaiseThis(dict):
        def items(self):
            raise error(TOKEN_439)
    return dict(OK, rows=ItemsRaiseThis(a=1))


def circular(doc):
    out = dict(OK, token=TOKEN_439)
    out["rows"] = [out]
    return out


# Each case: (its name, the input, the output of the step for the input, the one message of the stop, the text that
# neither stdout nor stderr may hold in any letter case).
STOP_CASES = [
    ("an object whose class name is the token, so the text of the TypeError holds the token", "{}",
     lambda doc: dict(OK, rows=[type(TOKEN_439, (), {})()]), NOT_WRITTEN + "TypeError", TOKEN_439),
    ("NaN", "{}", lambda doc: dict(OK, rows=[float("nan")]), NOT_WRITTEN + "ValueError", "nan"),
    ("Infinity", "{}", lambda doc: dict(OK, rows=[float("inf")]), NOT_WRITTEN + "ValueError", "inf"),
    ("-Infinity", "{}", lambda doc: dict(OK, rows=[float("-inf")]), NOT_WRITTEN + "ValueError", "inf"),
    ("a NaN whose repr is the token", "{}", lambda doc: dict(OK, rows=[TokenNan("nan")]), NOT_WRITTEN + "ValueError",
     TOKEN_439),
    ("1e999 in the input, which json.loads reads as infinity", '{"limit": 1e999}', lambda doc: dict(OK, limit=doc["limit"]),
     NOT_WRITTEN + "ValueError", "inf"),
    ("a circular value", "{}", circular, NOT_WRITTEN + "ValueError", TOKEN_439),
    ("a key that is not text", "{}", lambda doc: dict(OK, token=TOKEN_439, rows={("key", 1): "a tuple"}),
     NOT_WRITTEN + "TypeError", TOKEN_439),
    ("a list", "{}", lambda doc: [dict(OK, token=TOKEN_439)], NOT_AN_OBJECT + "list", TOKEN_439),
    ("None", "{}", lambda doc: None, NOT_AN_OBJECT + "NoneType", TOKEN_439),
    ("an object of a class made from data, whose name holds a line break and the token", "{}",
     lambda doc: made_class()(), NOT_AN_OBJECT + "another type", TOKEN_439),
    ("an object whose __class__ names a class made from data", "{}", lambda doc: ClaimsAClass(),
     NOT_AN_OBJECT + "another type", TOKEN_439),
    ("an object whose __class__ raises", "{}", lambda doc: ClassRaises(), NOT_AN_OBJECT + "another type", TOKEN_439),
    ("an output whose write raises an error of a class made from data", "{}",
     lambda doc: dict(OK, rows=ItemsRaise(a=1)), NOT_WRITTEN + "another error", TOKEN_439),
    ("an output whose write raises an error of a class whose __name__ raises", "{}",
     lambda doc: write_raises(name_raises(RuntimeError)), NOT_WRITTEN + "another error", TOKEN_439),
    ("an output whose write raises an error of a class whose __name__ raises an error that is not an Exception", "{}",
     lambda doc: write_raises(name_raises(NotAnException)), NOT_WRITTEN + "another error", TOKEN_439),
]


def run_main_streams(run, text, mc=mc_common):
    """run_main_text with stderr caught too. Returns (exit code, stdout, stderr)."""
    saved = sys.stderr
    sys.stderr = io.StringIO()
    try:
        code, written = run_main_text(run, text, mc)
        errors = sys.stderr.getvalue()
    finally:
        sys.stderr = saved
    return code, written, errors


def stop_case_problems(name, mc=mc_common):
    """What goes wrong when main of mc (mc_common, or a planted copy) runs the case of STOP_CASES with this name.
    Nothing may be written on stderr (#486)."""
    _, text, step, message, token = next(case for case in STOP_CASES if case[0] == name)
    try:
        code, written, errors = run_main_streams(lambda doc, config: step(doc), text, mc)
    except (Exception, NotAnException) as failed:  # a plant can let a NotAnException out of main
        return [f"main raised {type(failed).__name__}"]
    problems = stop_problems(code, written, errors, message, token)
    if errors:
        problems.append(f"stderr holds {len(errors)} characters")
    return problems


OBJECT_CHECK = ("    if not is_object:  # a defect in the step, such as a list or None: the stop, and never the "
                "value (#439)\n")
ERROR_MATCH = '    return kind.__name__ if any(kind is cls for cls in BUILTIN_ERRORS) else "another error"'
# The line of error_kind that PR 459 made, which reads the name of every class (#486).
NAME_OF_EVERY_CLASS = '    return kind.__name__ if getattr(builtins, kind.__name__, None) is kind else "another error"'
NAME_RAISES = "an output whose write raises an error of a class whose __name__ raises"
# Each plant: (what it takes out, the old text of mc_common.py, the new text, the cases of STOP_CASES that must find it).
STOP_PLANTS = [
    ("the stop holds the text of the error", '{error_kind(problem)}"]}', '{error_kind(problem)}: {problem}"]}',
     ["an object whose class name is the token, so the text of the TypeError holds the token", "NaN",
      "a NaN whose repr is the token"]),
    ("no check that the output is an object", OBJECT_CHECK, "    if False:\n", ["a list", "None"]),
    ("NaN and Infinity are written", "indent=2, ensure_ascii=False, allow_nan=False)", "indent=2, ensure_ascii=False)",
     ["NaN", "Infinity", "-Infinity", "a NaN whose repr is the token",
      "1e999 in the input, which json.loads reads as infinity"]),
    ("the guard catches RecursionError only", "    except Exception as e:  # such as RecursionError",
     "    except RecursionError as e:  # such as RecursionError", ["a circular value", "a key that is not text"]),
    ("the stop names the class of any output", '    return next((word for cls, word in OUTPUT_KINDS if kind is cls), '
     '"another type")', "    return value.__class__.__name__",
     ["an object of a class made from data, whose name holds a line break and the token",
      "an object whose __class__ names a class made from data"]),
    ("the stop names the class of any error", ERROR_MATCH, "    return kind.__name__",
     ["an output whose write raises an error of a class made from data"]),
    ("the name of every class is read with no try, as PR 459 with its try taken out", ERROR_MATCH, NAME_OF_EVERY_CLASS,
     [NAME_RAISES, NAME_RAISES + " an error that is not an Exception"]),
    ("the name of every class is read in a try that catches Exception, as PR 459 made it", ERROR_MATCH,
     "    try:\n    " + NAME_OF_EVERY_CLASS + '\n    except Exception:\n        return "another error"',
     [NAME_RAISES + " an error that is not an Exception"]),
    ("the object check is outside a try", "        is_object = isinstance(out, dict)\n    except Exception:\n"
     "        is_object = False\n", "        is_object = isinstance(out, dict)\n    finally:\n        pass\n",
     ["an object whose __class__ raises"]),
]


class OutputTooDeepToWrite(unittest.TestCase):
    def too_deep_to_write(self):
        """The depth for the cases of a step function. The case is skipped when this Python writes each depth of
        DEPTHS."""
        depth = too_deep_to_write()
        if depth is None:
            self.skipTest(f"json.dumps of this Python writes an object nested {depths_named()} deep with an "
                          f"indent, and DEPTHS goes no deeper, so this Python has no depth for this case")
        return depth

    def test_an_output_nested_too_deep_to_write_is_a_stop_with_status_error(self):
        # #421: the write was after the try of main, so the step ended with a traceback and no JSON.
        self.assertEqual(deep_output_problems(mc_common, self.too_deep_to_write()), [])

    def test_an_output_nested_900_deep_is_written_as_it_is(self):
        out = {"status": "ok", "continue": True, "messages": [], "rows": [{"detail": nested(WRITES)}]}
        code, written = run_main_text(returns(out), "{}")
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(written) == out, "the output is not written as it is")

    def test_each_plant_fails_the_case(self):
        depth = self.too_deep_to_write()
        for description, old, new in MAIN_PLANTS:
            with self.subTest(plant=description):
                self.assertNotEqual(deep_output_problems(planted_mc_common(old, new), depth), [])

    def test_a_circular_value_is_a_stop_with_status_error(self):
        # #439: a guard narrowed to RecursionError passed the cases above, and gave a traceback and no JSON for these two.
        self.assertEqual(stop_case_problems("a circular value"), [])

    def test_a_key_that_is_not_text_is_a_stop_with_status_error(self):
        self.assertEqual(stop_case_problems("a key that is not text"), [])

    def test_depths_named_names_a_single_depth_on_its_own(self):
        # #439: one depth gave "nested  and 500 deep".
        for depths, named in (((500,), "500"), ((500, 2000), "500 and 2,000"),
                              ((2000, 5000, 12000), "2,000, 5,000 and 12,000")):
            with self.subTest(depths=depths):
                self.assertEqual(depths_named(depths), named)

    def test_build_findings_with_a_deadlocks_row_nested_too_deep_to_write_stops_with_status_error(self):
        # The defect of #421 needs an answer that json.loads reads and json.dumps cannot write. Python 3.12 reads such
        # answers from about 1,000 levels to 10,000 on Linux. On 3.10 and 3.11 json.loads stops within a level or two
        # of json.dumps, and on 3.13 where json.dumps stops, so DEPTHS finds no such depth there.
        depth = read_and_not_written()
        if depth is None:
            self.skipTest(f"this Python reads no answer nested {depths_named()} deep that it then cannot write, so the "
                          f"defect of #421 cannot happen on this Python at those depths")
        code, written, errors = build_findings_with_a_deep_deadlock(depth)
        self.assertEqual(stop_problems(code, written, errors), [])
        self.assertNotIn("Traceback", errors)

    def test_build_findings_with_a_deadlocks_row_nested_900_deep_writes_the_row(self):
        code, written, errors = build_findings_with_a_deep_deadlock(WRITES)
        self.assertEqual(code, 0, errors[-500:])
        by_id = {f["id"]: f for f in json.loads(written)["findings"]}
        self.assertTrue(by_id["deadlock-test-server-2"]["data"]["deadlocks"][0]["detail"] == nested(WRITES),
                        "the deadlocks row is not written as it is")


class OutputThatJsonCannotHold(unittest.TestCase):
    """#439: an output that is not an object, or that holds NaN or Infinity, is the stop, which names only the class of the
    error."""

    def test_the_stop_names_the_class_of_the_error_and_never_its_text(self):
        self.assertEqual(stop_case_problems(
            "an object whose class name is the token, so the text of the TypeError holds the token"), [])

    def test_nan_and_infinity_in_an_output_are_a_stop_with_status_error(self):
        # They were written as they are, which a strict JSON reader refuses.
        for name in ("NaN", "Infinity", "-Infinity", "a NaN whose repr is the token",
                     "1e999 in the input, which json.loads reads as infinity"):
            with self.subTest(case=name):
                self.assertEqual(stop_case_problems(name), [])

    def test_a_step_that_returns_a_list_or_none_is_a_stop_with_status_error(self):
        # main wrote the value, and then out.get raised AttributeError, with a traceback.
        for name in ("a list", "None"):
            with self.subTest(case=name):
                self.assertEqual(stop_case_problems(name), [])

    def test_the_stop_names_a_fixed_kind_and_never_a_class_that_a_value_brings(self):
        # The stop named out.__class__.__name__ and the class of any error whole, so a class made from data put its
        # name, a line break and a token included, on stdout, and an object whose __class__ raised made main raise.
        for name in ("an object of a class made from data, whose name holds a line break and the token",
                     "an object whose __class__ names a class made from data", "an object whose __class__ raises",
                     "an output whose write raises an error of a class made from data"):
            with self.subTest(case=name):
                self.assertEqual(stop_case_problems(name), [])

    def test_an_error_of_a_class_whose_name_raises_is_another_error_and_main_never_raises(self):
        # #486: error_kind read the name of every class in a try that caught Exception, and no case pinned the try.
        # With no try, main raised. A __name__ that raised an error that is not an Exception went through the try too.
        for name in (NAME_RAISES, NAME_RAISES + " an error that is not an Exception"):
            with self.subTest(case=name):
                self.assertEqual(stop_case_problems(name), [])

    def test_each_plant_fails_the_cases_that_it_names(self):
        for description, old, new, cases in STOP_PLANTS:
            planted = planted_mc_common(old, new)
            for name in cases:
                with self.subTest(plant=description, case=name):
                    self.assertNotEqual(stop_case_problems(name, planted), [])


HIDE_LINE = "    return re.sub(pattern, \"[hidden]\", text, flags=re.IGNORECASE)\n"


class HiddenToken(unittest.TestCase):
    """#457, part 2: hidden_token hides the token in a text that comes raw from Lite or holds escapes that a step wrote.
    Every match is hidden, a match inside an escape too (#574). Each case:
    (its name, the text, the token, what hidden_token gives)."""
    HEX = "0123456789abcdef0123456789abcdef"
    TWICE = cb.TOKEN
    CASES = [
        ("a text with no escape", "a f1Tok.en+Q7x9 b F1TOK.EN+Q7X9 c", "f1Tok.en+Q7x9", "a [hidden] b [hidden] c"),
        ("the token 1 inside the escape of U+E0001", "a1b \\U000e0001 c1", "1", "a[hidden]b \\U000e000[hidden] c[hidden]"),
        ("a hex token right after a literal \\u", "bad \\u" + HEX + " end", HEX, "bad \\u[hidden] end"),
        ("a hex token right after a literal \\U", "bad \\U" + HEX + " end", HEX, "bad \\U[hidden] end"),
        ("matches next to each other inside an escape", "\\U01010101" + "01", "0101", "\\U[hidden][hidden]01"),
        # #574: a short hex token inside a raw escape of Lite's text, in each form, in any letter case.
        ("a token of 4 hex letters inside a raw \\u escape", "bad \\uabcd end", "abcd", "bad \\u[hidden] end"),
        ("a token of 2 hex letters at the end of a raw \\u escape", "bad \\u00cd end", "CD", "bad \\u00[hidden] end"),
        ("a token of 1 hex letter inside a raw \\u escape", "\\u00fe", "F", "\\u00[hidden]e"),
        ("a token of 6 hex letters inside a raw \\U escape", "bad \\U00fedcba end", "FEDCBA", "bad \\U00[hidden] end"),
        ("a token of 5 hex letters at the start of a raw \\U escape", "\\Uabcde000 end", "abcde", "\\U[hidden]000 end"),
        ("a token of 2 hex letters inside a raw \\x escape", "bad \\xef end", "ef", "bad \\x[hidden] end"),
        # field-2's review of PR 633: a token inside \\n, \\r or \\t, a token of 7 to 9 letters wholly inside a \\U escape,
        # and a token that starts at the u or U of an escape.
        ("a token of 1 letter inside a raw \\n", "bad \\n end", "n", "bad \\[hidden] e[hidden]d"),
        ("a token of 1 letter inside a raw \\r", "bad \\r end", "r", "bad \\[hidden] end"),
        ("a token of 1 letter inside a raw \\t", "bad \\t end", "T", "bad \\[hidden] end"),
        ("a token of 7 hex letters inside a raw \\U escape", "bad \\U00facade end", "0facade", "bad \\U0[hidden] end"),
        ("a token of 8 hex letters that fills a raw \\U escape", "bad \\U00facade end", "00FACADE",
         "bad \\U[hidden] end"),
        ("a token of 9 letters from the U of a raw \\U escape", "bad \\U00facade end", "U00FACADE", "bad \\[hidden] end"),
        ("a token from the u of a raw \\u escape", "bad \\uabcd end", "uabcd", "bad \\[hidden] end"),
        ("a long token next to an escape", "\\u202ef1Tok.en+Q7x9\\U000e0001", "f1Tok.en+Q7x9",
         "\\u202e[hidden]\\U000e0001"),
        ("a token with characters of a regular expression", "a f1TokXen+Q7x9 and f1Tok.en+Q7x9", "f1Tok.en+Q7x9",
         "a f1TokXen+Q7x9 and [hidden]"),
        ("an empty token", "a \\u202e b", "", "a \\u202e b"),
        ("a value that is not text", 12345, "234", "1[hidden]5"),
        # #648, #634: the forms applied twice. hidden_token reads %25 as % and two backslashes as one in a second search, and
        # hides the span in the text as written.
        ("each character as %25XX", "bad " + "".join(f"%25{ord(c):02X}" for c in TWICE) + " given", TWICE, "bad [hidden] given"),
        ("each character as %25xx in lower case", "bad " + "".join(f"%25{ord(c):02x}" for c in TWICE) + " given", TWICE,
         "bad [hidden] given"),
        ("each character as two backslashes and u00XX", "bad " + "".join(f"\\\\u{ord(c):04x}" for c in TWICE) + " given", TWICE,
         "bad [hidden] given"),
        ("a token split by two backslashes and u200b", "bad " + TWICE[:5] + "\\\\u200b" + TWICE[5:] + " given", TWICE,
         "bad [hidden] given"),
        ("a token URL-escaped twice", "bad " + urllib.parse.quote(urllib.parse.quote(TWICE, safe=""), safe="") + " given", TWICE,
         "bad [hidden] given"),
        ("the text around a form applied twice keeps its own %25 and its own two backslashes",
         "a%25b \\\\c " + "".join(f"%25{ord(c):02x}" for c in TWICE) + " d%25 \\\\ e", TWICE, "a%25b \\\\c [hidden] d%25 \\\\ e"),
        ("the token as written and as %25XX in one text", TWICE + " and " + "".join(f"%25{ord(c):02x}" for c in TWICE), TWICE,
         "[hidden] and [hidden]"),
        ("a text with %25 and two backslashes and no token", "50%25 and a\\\\b \\\\u0066", TWICE, "50%25 and a\\\\b \\\\u0066"),
        ("a token that ends in a percent sign, as %25 of the text", "x ab%2525 y", "ab%", "x [hidden]25 y"),
        ("a token that could not be read", "a f1Tok.en+Q7x9 b", None, mc_common.NOT_SHOWN),
        ("an empty text and a token that could not be read", "", None, ""),
    ]

    def problems(self, hidden_token):
        found = []
        for name, text, token, want in self.CASES:
            got = hidden_token(text, token)
            if got != want:
                found.append(f"{name}: hidden_token gives {got!r}")
        return found

    def test_each_case(self):
        self.assertEqual(self.problems(mc_common.hidden_token), [])

    def test_with_no_escape_it_is_the_token_step_of_shown(self):
        for text in ("plain", "f1Tok.en+Q7x9f1tok.en+q7x9", "x" * 300 + "F1TOK.EN+Q7X9", "a\nf1Tok.en+Q7x9\u202e"):
            with self.subTest(text=text[:20]):
                self.assertEqual(mc_common.shown(mc_common.hidden_token(text, "f1Tok.en+Q7x9")),
                                 mc_common.shown(text, token="f1Tok.en+Q7x9"))

    PLANTS = [
        ("a match wholly inside an escape is kept (#574)", HIDE_LINE,
         "    return re.sub(pattern, lambda m: m.group() if any(e.start() <= m.start() and m.end() <= e.end() "
         "for e in ESCAPE.finditer(text)) else \"[hidden]\", text, flags=re.IGNORECASE)\n",
         "a token of 4 hex letters inside a raw \\u escape"),
        ("a match inside a raw \\U escape is kept", HIDE_LINE,
         "    return re.sub(pattern, lambda m: m.group() if any(e.start() <= m.start() and m.end() <= e.end() "
         "for e in re.finditer(r\"\\\\U[0-9a-f]{8}\", text)) else \"[hidden]\", text, flags=re.IGNORECASE)\n",
         "a token of 6 hex letters inside a raw \\U escape"),
        ("a match that starts inside an escape is kept", HIDE_LINE,
         "    return re.sub(pattern, lambda m: m.group() if any(e.start() <= m.start() < e.end() "
         "for e in ESCAPE.finditer(text)) else \"[hidden]\", text, flags=re.IGNORECASE)\n",
         "a hex token right after a literal \\u"),
        ("a match inside \\n, \\r or \\t is kept", HIDE_LINE,
         "    return re.sub(pattern, lambda m: m.group() if any(e.start() <= m.start() and m.end() <= e.end() "
         "for e in re.finditer(r\"\\\\[nrt]\", text)) else \"[hidden]\", text, flags=re.IGNORECASE)\n",
         "a token of 1 letter inside a raw \\n"),
        ("a match inside an escape is kept for a token of 7 or more characters", HIDE_LINE,
         "    return re.sub(pattern, lambda m: m.group() if len(token) >= 7 and any(e.start() <= m.start() and "
         "m.end() <= e.end() for e in ESCAPE.finditer(text)) else \"[hidden]\", text, flags=re.IGNORECASE)\n",
         "a token of 7 hex letters inside a raw \\U escape"),
        ("a match that starts at the u or U of an escape is kept", HIDE_LINE,
         "    return re.sub(pattern, lambda m: m.group() if any(m.start() == e.start() + 1 "
         "for e in ESCAPE.finditer(text)) else \"[hidden]\", text, flags=re.IGNORECASE)\n",
         "a token from the u of a raw \\u escape"),
        ("the search keeps the letter case", HIDE_LINE,
         "    return re.sub(pattern, \"[hidden]\", text)\n", "a text with no escape"),
        ("the token is read as a regular expression", HIDE_LINE,
         "    return re.sub(token, \"[hidden]\", text, flags=re.IGNORECASE)\n",
         "a token with characters of a regular expression"),
        # #648: the search of the text with one level undone.
        ("the second search is left out", "        return hidden_with_one_level_undone(text, pattern)\n",
         "        return re.sub(pattern, \"[hidden]\", text, flags=re.IGNORECASE)\n", "each character as %25XX"),
        ("a %25 is not read as a percent sign", "UNDO_ONE_LEVEL = re.compile(r\"%25|", "UNDO_ONE_LEVEL = re.compile(r\"%25x|",
         "each character as %25XX"),
        ("two backslashes are not read as one", "UNDO_ONE_LEVEL = re.compile(r\"%25|\\\\\\\\|\\\\/\")",
         "UNDO_ONE_LEVEL = re.compile(r\"%25|\\\\/\")", "each character as two backslashes and u00XX"),
        ("the start of a span is not moved back to the text as written",
         "        start = first + (before[i] if i < len(places) else delta)\n", "        start = first\n",
         "the text around a form applied twice keeps its own %25 and its own two backslashes"),
        ("the end of a span is not moved back to the text as written",
         "        at = last + (before[j] if j < len(places) else delta)\n", "        at = last\n",
         "the text around a form applied twice keeps its own %25 and its own two backslashes"),
        ("a last character that was one substitution takes one character",
         "        end = at + (widths[j] if j < len(places) and places[j] == last else 1)\n", "        end = at + 1\n",
         "a token that ends in a percent sign, as %25 of the text"),
        ("spans that overlap are two matches", "        if merged and start < merged[-1][1]:\n", "        if False:\n",
         "the token as written and as %25XX in one text"),
        ("a token that could not be read shows the text", "return NOT_SHOWN if text else text", "return text",
         "a token that could not be read"),
        ("a token that could not be read fills an empty text", "return NOT_SHOWN if text else text", "return NOT_SHOWN",
         "an empty text and a token that could not be read"),
    ]

    def test_each_planted_defect_fails_the_case_that_it_names(self):
        for description, old, new, name in self.PLANTS:
            with self.subTest(defect=description):
                problems = self.problems(cb.planted("mc_common.py", old, new).hidden_token)
                self.assertTrue(any(problem.startswith(name + ":") for problem in problems), problems)


class ShortTokenInsideARawEscape(unittest.TestCase):
    """#574: a short token of hex letters inside a literal escape of Lite's raw text (\\uXXXX, \\UXXXXXXXX, \\xXX) is
    hidden in the message of a read and in an unknown status word of classify, and a cut after the token step still
    leaves an escape out whole. Each case: (its name, the text, the token, what the text becomes)."""
    CASES = [
        ("4 letters in \\u", "busy \\uabcd now", "abcd", "busy \\u[hidden] now"),
        ("2 letters in \\u in upper case", "busy \\u00ef now", "EF", "busy \\u00[hidden] now"),
        ("6 letters in \\U", "busy \\U00facade now", "facade", "busy \\U00[hidden] now"),
        ("1 letter in \\x", "busy \\x0d now", "d", "busy \\x0[hidden] now"),
        ("a token not inside an escape", "busy abcd now \\u202e", "abcd", "busy [hidden] now \\u202e"),
        ("1 letter in \\t", "busy \\t now", "t", "busy \\[hidden] now"),
        ("8 letters in \\U", "busy \\U00facade now", "00facade", "busy \\U[hidden] now"),
        ("9 letters from the U of \\U", "busy \\U00facade now", "U00FACADE", "busy \\[hidden] now"),
        ("a long token", "busy f1Tok.en+Q7x9 \\U000e0001 now", "f1Tok.en+Q7x9", "busy [hidden] \\U000e0001 now"),
    ]

    def problems(self, module):
        found = []
        for name, text, token, want in self.CASES:
            got = module.classify({"status": "unavailable", "message": text}, "rows", limit=300, token=token)
            if got != ("unavailable", want):
                found.append(f"{name}: the message gives {got!r}")
            got = module.classify({"status": text, "message": "m"}, "rows", limit=300, token=token)
            if got != ("error", f"unknown status {want!r}"):
                found.append(f"{name}: the status word gives {got!r}")
        return found

    def test_each_case(self):
        self.assertEqual(self.problems(mc_common), [])

    def test_the_cut_after_the_token_step_leaves_an_escape_out_whole(self):
        text = "x" * 290 + "\\uabcd" + chr(0x202e) + "tail"
        self.assertEqual(mc_common.classify({"status": "unavailable", "message": text}, "rows", limit=300, token="abcd"),
                         ("unavailable", "x" * 290 + "\\u[hidden]"))
        self.assertEqual(mc_common.classify({"status": "unavailable", "message": text}, "rows", limit=302, token="abcd"),
                         ("unavailable", "x" * 290 + "\\u[hidden]"))

    def test_an_escape_that_the_token_step_broke_is_plain_text_to_the_cut(self):
        """The token 1 breaks \\U000e0001 into \\U000e000[hidden], which ESCAPE does not match, so the cut at 300 can
        split it (the owner's review of PR 633)."""
        text = "x" * 292 + "\\U000e0001 tail"
        self.assertEqual(mc_common.classify({"status": "unavailable", "message": text}, "rows", limit=300, token="1"),
                         ("unavailable", "x" * 292 + "\\U000e00"))

    def test_the_raw_escape_skip_fails_a_case(self):
        planted = cb.planted("mc_common.py", HIDE_LINE,
                             "    return re.sub(pattern, lambda m: m.group() if any(e.start() <= m.start() and "
                             "m.end() <= e.end() for e in ESCAPE.finditer(text)) else \"[hidden]\", text, "
                             "flags=re.IGNORECASE)\n")
        problems = self.problems(planted)
        for name in ("4 letters in \\u", "2 letters in \\u in upper case", "6 letters in \\U"):
            with self.subTest(case=name):
                self.assertIn(f"{name}: the message gives", " ".join(problems))
                self.assertIn(f"{name}: the status word gives", " ".join(problems))


class LiteToken(unittest.TestCase):
    """#457, part 2: lite_token gives the token of the runner's token reader. A reader that fails gives the token None and
    one message that says so. So the step that asked goes on, and shows none of Lite's text (the ruling on PR 553: fail
    closed). Each planted defect fails a check."""
    NOTE = "Lite's token could not be read, so Lite's text is not shown: "

    @staticmethod
    def fails(error):
        def read():
            raise error
        return read

    def problems(self, lite_token):
        found = []
        cases = [
            ("no reader", None, ("", [])),
            ("a reader that gives the token", lambda: "f1Tok.en+Q7x9", ("f1Tok.en+Q7x9", [])),
            ("a token command that fails", self.fails(RuntimeError("the Lite token command gave no token (exit code 1)")),
             (None, [self.NOTE + "the Lite token command gave no token (exit code 1)"])),
            ("another error, whose text can hold anything", self.fails(ValueError("f1Tok.en+Q7x9 in a config file")),
             (None, [self.NOTE + "ValueError"])),
        ]
        for name, read, want in cases:
            try:
                got = lite_token(read)
            except Exception as e:
                found.append(f"{name}: lite_token raised {type(e).__name__}")
                continue
            if got != want:
                found.append(f"{name}: lite_token gives {got!r}")
        return found

    def test_each_case(self):
        self.assertEqual(self.problems(mc_common.lite_token), [])

    PLANTS = [
        ("a read that fails stops the step", "    except Exception as e:\n        reason", "    except ZeroDivisionError as e:\n        reason"),
        ("the message is dropped", 'return None, [f"Lite\'s token could not be read', 'return None, [] and [f"Lite\'s token could not be read'),
        ("a read that fails gives the empty token, which hides nothing", 'return None, [f"Lite\'s token could not be read',
         'return "", [f"Lite\'s token could not be read'),
        ("the text of any error is written", "reason = str(e) if type(e) is RuntimeError else error_kind(e)", "reason = str(e)"),
    ]

    def test_each_planted_defect_fails_a_check(self):
        for description, old, new in self.PLANTS:
            with self.subTest(defect=description):
                self.assertNotEqual(self.problems(cb.planted("mc_common.py", old, new).lite_token), [])


class ClassifyToken(unittest.TestCase):
    """#457, part 2: classify hides the token in Lite's message and in a status word that Lite does not use. With no token,
    every answer gives what it gave before."""
    TOKEN = "f1Tok.en+Q7x9"

    def test_the_token_is_hidden_in_the_message_and_in_an_unknown_status(self):
        self.assertEqual(mc_common.classify({"status": "unavailable", "message": f"busy {self.TOKEN.upper()} x"},
                                            "reports", 300, token=self.TOKEN), ("unavailable", "busy [hidden] x"))
        self.assertEqual(mc_common.classify({"status": self.TOKEN, "message": "m"}, "reports", token=self.TOKEN),
                         ("error", "unknown status '[hidden]'"))
        self.assertEqual(mc_common.classify({"status": "a\n" + self.TOKEN}, token=self.TOKEN),
                         ("error", "unknown status 'a\\\\u000a[hidden]'"))

    def test_with_no_token_the_answers_give_what_they_gave_before(self):
        self.assertEqual(mc_common.classify({"status": "partial"}), ("error", "unknown status 'partial'"))
        self.assertEqual(mc_common.classify({"status": 7, "message": "m"}, "reports"),
                         ("error", "the answer has a status that is not text"))
        self.assertEqual(mc_common.classify({"status": "error", "message": f"a {self.TOKEN}"}),
                         ("error", f"a {self.TOKEN}"))

    def test_a_token_that_could_not_be_read_shows_none_of_lites_text_and_keeps_the_word(self):
        # The ruling on PR 553: fail closed. The text is 40 characters, so the cut of a status at 40 keeps it whole.
        hidden = mc_common.NOT_SHOWN
        self.assertLessEqual(len(hidden), 40)
        self.assertEqual(mc_common.classify({"status": "unavailable", "message": f"busy {self.TOKEN} x"}, "reports", 300,
                                            token=None), ("unavailable", hidden))
        self.assertEqual(mc_common.classify({"status": "unavailable"}, "reports", 300, token=None), ("unavailable", ""))
        self.assertEqual(mc_common.classify({"status": self.TOKEN}, "reports", token=None),
                         ("error", f"unknown status {hidden!r}"))
        self.assertEqual(mc_common.classify({"reports": [{"a": self.TOKEN}]}, "reports", token=None)[0], "data")


class StatusText(unittest.TestCase):
    """#457: status_text writes a status of Lite into a message. A word of Lite stays as it is. A status that is not
    text gives STATUS_NOT_TEXT, with any token (#425). Any other text is Lite's text: the token step first, then the
    escapes and the cut at 40. With the token None, it is NOT_SHOWN."""
    TOKEN = "f1Tok.en+Q7x9"
    CASES = [
        ("a word of Lite with a token", "unavailable", TOKEN, "unavailable"),
        ("a word of Lite with no token read", "not_collected", None, "not_collected"),
        ("ok with no token read", "ok", None, "ok"),
        ("the token as the status", TOKEN.upper(), TOKEN, "[hidden]"),
        ("the token across the cut of 40", "s" * 30 + TOKEN, TOKEN, "s" * 30 + "[hidden]"),
        ("a line feed and a bidi override", "odd\nword\u202e", "", "odd\\u000aword\\u202e"),
        ("an unknown word with no token read", "partial", None, mc_common.NOT_SHOWN),
        # #425: a status that is not text gives the fixed text, never its repr, whose cut at 40 could end inside \x1b.
        ("a status that is a number", 7, "", mc_common.STATUS_NOT_TEXT),
        ("a status that is a number with a decimal point", 2.5, TOKEN, mc_common.STATUS_NOT_TEXT),
        ("a status that is a boolean", True, TOKEN, mc_common.STATUS_NOT_TEXT),
        ("a status that is null", None, TOKEN, mc_common.STATUS_NOT_TEXT),
        ("a status that is a list", ["a\x1bb\n"] * 9, TOKEN, mc_common.STATUS_NOT_TEXT),
        ("a status that is a list whose repr is cut in a backslash", ["s" * 37 + "\\"], "", mc_common.STATUS_NOT_TEXT),
        ("a status that is a list that holds the token", [TOKEN, "\x1b"], TOKEN, mc_common.STATUS_NOT_TEXT),
        ("a status that is an object", {"k": "a\x1bb", TOKEN: 1}, TOKEN, mc_common.STATUS_NOT_TEXT),
        ("a status that is a list with no token read", ["partial"], None, mc_common.STATUS_NOT_TEXT),
    ]

    def problems(self, status_text):
        return [f"{name}: status_text gives {got!r}" for name, status, token, want in self.CASES
                for got in [status_text(status, token)] if got != want]

    def test_each_case(self):
        self.assertEqual(self.problems(mc_common.status_text), [])

    PLANTS = [
        ("a word of Lite is hidden too", '    if status in NON_DATA or status == "ok":', "    if False:"),
        ("the repr comes back for a status that is not text",
         "    if not isinstance(status, str):\n        return STATUS_NOT_TEXT\n", ""),
        ("the token step is dropped", "return cut_whole_escapes(shown(hidden_token(status, token)), 40)",
         "return cut_whole_escapes(shown(status), 40)"),
        ("the cut comes before the token step", "return cut_whole_escapes(shown(hidden_token(status, token)), 40)",
         "return hidden_token(cut_whole_escapes(shown(status), 40), token)"),
    ]

    def test_each_planted_defect_fails_a_check(self):
        for description, old, new in self.PLANTS:
            with self.subTest(defect=description):
                self.assertNotEqual(self.problems(cb.planted("mc_common.py", old, new).status_text), [])


class SourceCompilesWithWarningsAsErrors(unittest.TestCase):
    """mc_common.py compiles with every warning made an error, so none of its plain strings holds an invalid escape (#645)."""

    SOURCE = (cb.MC / "mc_common.py").read_text(encoding="utf-8")

    @staticmethod
    def problems(source):
        """The warnings that compiling source gives with each warning made an error, as a list of messages. An invalid
        escape in a plain string, such as a backslash before a backtick, is a SyntaxWarning on Python 3.12 and later and a
        DeprecationWarning on 3.10 and 3.11; under the error filter compile() raises it as a SyntaxError (#645)."""
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            try:
                compile(source, str(cb.MC / "mc_common.py"), "exec")
            except (SyntaxError, Warning) as e:
                return [f"{type(e).__name__}: {e}"]
        return []

    def test_mc_common_compiles_with_warnings_as_errors(self):
        self.assertEqual(self.problems(self.SOURCE), [])

    @staticmethod
    def doc_problems(doc):
        """What the docstring of dominated_starts shows in place of its backslashes, as a list of messages: it holds the
        text \\x10 and the backslash of `n\\` as written and no U+0010 character (#645)."""
        checks = [("(the 0 of \\x10 in" in doc, "the text \\x10 is not there"),
                  ("\x10" not in doc, "a U+0010 character is there"),
                  ("plain part `n\\`" in doc, "the backslash of `n\\` is not there")]
        return [message for ok, message in checks if not ok]

    def test_the_docstring_of_dominated_starts_shows_its_backslashes_as_written(self):
        self.assertEqual(self.doc_problems(mc_common.dominated_starts.__doc__), [])

    # The docstring of dominated_starts from its r prefix to the second `n\`, and the same text as a plain string whose
    # `n\` is written as `n\\`: it compiles clean with every warning made an error, but its \x10 and \n are control
    # characters.
    DOC_START = (
        '    r"""A pattern (negative look-behinds, no characters) that fails at a place where a match of the token would start with\n'
        '    its plain part `lead` taken from the end of an escape, right after the same plain part and that one escape: the n of\n'
        '    \\n in n\\n, the 1 of \\x01 in 1\\x01. The match that starts one escape earlier reads the same run to the same end\n'
        '    and has the same next character, so when this one fails that one failed already, and when that one succeeded the\n'
        '    search is past this place. Without it a text of \\n or \\x01 repeated, with no match, starts a match at every escape\n'
        '    and each reads to the end of the text, so the search takes the square of its length (#552).\n'
        '\n'
        '    That holds only when the search tried the earlier start. It did not when a match before it ended after that start and\n'
        "    up to this place, so that the earlier start is inside the match before it, and then this start must stay (field-1's\n"
        '    review of PR 578). The look-behind spans the earlier start, the escape and the characters of the escape before this\n'
        '    start (the `window`), so a match before it can end inside the window only in these ways, and a look-behind that\n'
        '    one of them can reach is left out, which makes the search for that token the one it was before #552:\n'
        '    - `last` is the plain part at the end of the token and is not empty. The match ends with it, so its final character\n'
        '      stands inside the window. Left out when that character can be any character of the window, as the plain part `n\\`\n'
        '      ends in the backslash of `n\\`'
    )
    DOC_PLAIN = DOC_START.replace('    r"""', '    """', 1).replace("`n\\`", "`n\\\\`")
    PLANTS = [
        ("the docstring of dominated_starts is a plain string again", '    r"""A pattern (negative look-behinds', '    """A pattern (negative look-behinds'),
        ("the docstring of dominated_starts is a plain string that compiles clean", DOC_START, DOC_PLAIN),
    ]

    def test_each_planted_defect_fails_a_check(self):
        for description, old, new in self.PLANTS:
            with self.subTest(defect=description), warnings.catch_warnings():
                warnings.simplefilter("ignore")
                self.assertEqual(self.SOURCE.count(old), 1)
                doc = cb.planted("mc_common.py", old, new).dominated_starts.__doc__
                self.assertNotEqual(self.problems(self.SOURCE.replace(old, new)) + self.doc_problems(doc), [])


if __name__ == "__main__":
    unittest.main()
