"""Test of the Windmill wiring of the morning check: a token split by format characters or written as escapes (#620, #698), in lite_call.py and push.py. One of the files of the flow test (#720), which share flow_support.py.

    python engines/windmill/tests/test_morning_check_flow_split_token.py

The checks, the fake servers and the data are in flow_support.py. Windmill is not started. Standard library only.
"""

import tempfile
import unittest
from pathlib import Path

from flow_support import (
    SPLIT_FILES,
    SPLIT_KINDS,
    load,
    split_problems,
)


# The text of the look-behinds of the split finder in lite_call.py, which the plants of each distance change.
LOOK_BEHINDS = "for k in range(1, max(units)))\n"


# Each plant of the split finder of lite_call.py: (what it changes, [(text of the file, its replacement)], the case that must
# fail on the changed copy, as "case" or "case:what" for the time cases whose text starts with what). The plants of push.py
# are in PUSH_PLANTS of flow_support.py, with the other plants of the checks of push.py.
SPLIT_PLANTS = [
    (f"the look-behind of distance {k} left out", [(LOOK_BEHINDS, f"for k in range(1, max(units)) if k != {k})\n")],
     "split-start-inside-a-form-kept") for k in range(1, 12)
] + [
    ("the Cf strip dropped: no run of format characters between two characters",
     [('    run = "(?:" + format_run_unit() + ")*"\n', '    run = ""\n')], "split-shapes-hidden"),
    ("a raw format character is not part of a run",
     [('    units = {1: ["[" + "".join(re.escape(chr(c)) for c in chars) + "]"],\n', '    units = {1: ["(?!)"],\n')],
     "split-shapes-hidden"),
    ("the escape decode dropped for a format character up to U+FFFF",
     [('             6: [ESCAPE_U + hex_alternatives([f"{c:04x}" for c in chars if c <= 0xFFFF])],\n',
       '             6: ["(?!)"],\n')], "split-shapes-hidden"),
    ("the escape decode dropped for the 8 digits of a format character",
     [('             10: [ESCAPE_BIG_U + hex_alternatives([f"{c:08x}" for c in chars])]}\n', '             10: ["(?!)"]}\n')],
     "split-shapes-hidden"),
    ("the escape decode dropped for the JSON surrogates of a format character",
     [('        units[12] = [ESCAPE_U + f"{high:04x}" + ESCAPE_U + hex_alternatives(lows) for high, lows in sorted(pairs.items())]\n',
       "        units[12] = []\n")], "split-shapes-hidden"),
    ("the escape decode dropped for the %XX bytes of a format character",
     [("        units.setdefault(3 * size, []).append(hex_alternatives(codes))\n", "        pass\n")], "split-shapes-hidden"),
    ("the escape decode dropped for a character of the token (\\u00XX and \\U000000XX)",
     [('                ways += [rf"{ESCAPE_U}{ord(x):04x}", rf"{ESCAPE_BIG_U}{ord(x):08x}"]\n', "                pass\n")],
     "split-shapes-hidden"),
    ("the URL form dropped from the split finder", [("for ways in (unicode_ways, percent_ways)]", "for ways in (unicode_ways,)]")],
     "split-shapes-hidden"),
    ("the escape of the other letter case dropped",
     [("    return [x for x in dict.fromkeys((c, c.lower(), c.upper())) if len(x) == 1]\n", "    return [c]\n")],
     "split-shapes-hidden"),
    # #698: \/ in each family.
    ("\\/ dropped from the family of escapes", [('    ways = [plain_way(c, first)] + ([JSON_SLASH] if c == "/" else [])\n',
                                                 "    ways = [plain_way(c, first)]\n")], "split-shapes-hidden"),
    ("\\/ dropped from the URL family", [('[plain_way(c, first)] + ([JSON_SLASH] if c == "/" else []) + ways',
                                          "[plain_way(c, first)] + ways")], "split-shapes-hidden"),
    # Windmill's own parts: the finder in the step of every Lite call and of List servers, and its place after the forms
    # of this engine.
    ("the split finder left out of every step", [("    return split_token_regex(token) if split_fits(token) else re.escape(token)\n",
                                                  "    return re.escape(token)\n")], "split-shapes-hidden"),
    ("the split finder left out of the step of List servers",
     [('"|".join(forms + [tail_pattern(token)]), re.IGNORECASE)', '"|".join(forms + [re.escape(token)]), re.IGNORECASE)')],
     "split-shapes-hidden"),
    ("the split finder before the forms of this engine, the order of LangGraph",
     [("forms + [tail_pattern(token)]", "[tail_pattern(token)] + forms")], "split-backslash-at-end"),
    ("any escape of 4 digits stands for a format character",
     [('             6: [ESCAPE_U + hex_alternatives([f"{c:04x}" for c in chars if c <= 0xFFFF])],\n',
       '             6: [ESCAPE_U + "[0-9a-f]{4}"],\n')], "split-look-alike-kept"),
    ("the u of an escape of 4 digits read in either letter case", [('ESCAPE_U = r"(?-i:\\\\u)"\n', 'ESCAPE_U = r"\\\\u"\n')],
     "split-look-alike-kept"),
    ("a run may stand after the last character of the token",
     [('    return re.escape(token) + "|" + "|".join(chains)\n',
       '    return re.escape(token) + "|" + "|".join(chain + run for chain in chains)\n')], "split-next-to-kept"),
    ("a run may stand before the first character of the token",
     [('    return re.escape(token) + "|" + "|".join(chains)\n',
       '    return re.escape(token) + "|" + "|".join(run + chain for chain in chains)\n')], "split-next-to-kept"),
    ("the mirror drifts: a percent sign no longer guarded", [('INSIDE_A_UNIT = frozenset("0123456789abcdefABCDEFuU%\\\\")',
                                                             'INSIDE_A_UNIT = frozenset("0123456789abcdefABCDEFuU\\\\")')],
     "split-same-as-mc-common"),
    ("the mirror drifts: c no longer guarded", [('INSIDE_A_UNIT = frozenset("0123456789abcdefABCDEFuU%\\\\")',
                                                'INSIDE_A_UNIT = frozenset("0123456789abdefABCDEFuU%\\\\")')],
     "split-same-as-mc-common"),
    ("the mirror drifts: 9 and E no longer guarded", [('INSIDE_A_UNIT = frozenset("0123456789abcdefABCDEFuU%\\\\")',
                                                       'INSIDE_A_UNIT = frozenset("012345678abcdefABCDFuU%\\\\")')],
     "split-same-as-mc-common"),
    ("the mirror drifts: \\/ also as \\\\/", [('JSON_SLASH = r"\\\\/"', 'JSON_SLASH = r"\\\\\\\\?/"')],
     "split-same-as-mc-common"),
    # The review of PR 714: a slash read as one or more backslashes and a slash.
    ("\\/ read with any count of backslashes", [('JSON_SLASH = r"\\\\/"', 'JSON_SLASH = r"\\\\+/"')],
     "split-time:one run of 200,000 backslashes"),
    ("the run is a repeat of a repeat",
     [('    run = "(?:" + format_run_unit() + ")*"\n', '    run = "(?:(?:" + format_run_unit() + ")+)*"\n')],
     "split-time:each copy of a token prefix followed by 400"),
    ("every look-behind left out", [(LOOK_BEHINDS, "for k in ())\n")],
     "split-time:a run of \\u200b escapes and a token that starts with 0b"),
    # split_fits now keeps the finder off each token whose start a form of the text can be read as, so no time case of
    # this engine needs the look-ahead of distance 0. The mirror of mc_common.py still holds it.
    ("a match may start at the first character of a form",
     [('    return "(?!" + longer_than(1) + ")" + "".join(', '    return "".join(')], "split-same-as-mc-common"),
    ("split_fits taken out, so a token that holds written format characters gets the finder",
     [('    return bool(TOKEN_SHAPE.fullmatch(token)) and re.search(format_run_unit().replace("(?-i:", "(?:"), token, '
       're.IGNORECASE) is None\n', "    return bool(TOKEN_SHAPE.fullmatch(token))\n")], "split-time:a token that holds 12"),
    ("split_fits reads the u of an escape in one letter case, so a token that holds \\U200B gets the finder",
     [('format_run_unit().replace("(?-i:", "(?:"), token', "format_run_unit(), token")],
     "split-time:a token that writes U+200B 12 times"),
]


class SplitToken(unittest.TestCase):
    """#620 part B and the Windmill half of #698: lite_call.py and push.py find a token split by format characters or
    written as escapes, with the finder of mc_common.py as PR 714 writes it."""

    def test_each_split_case_passes_for_lite_call_and_push(self):
        for kind in SPLIT_KINDS:
            with self.subTest(kind=kind):
                path = SPLIT_FILES[kind]
                self.assertEqual(split_problems(load(path, "split_" + kind), kind, path), [])

    def test_each_split_plant_of_lite_call_fails_the_case_it_names(self):
        text = SPLIT_FILES["lite_call"].read_text(encoding="utf-8")
        self.assertTrue(SPLIT_PLANTS)
        for description, changes, case in SPLIT_PLANTS:
            with self.subTest(plant=description), tempfile.TemporaryDirectory() as folder:
                planted_text = text
                for old, new in changes:
                    self.assertIn(old, planted_text)
                    planted_text = planted_text.replace(old, new)
                path = Path(folder) / "lite_call.py"
                path.write_text(planted_text, encoding="utf-8")
                problems = split_problems(load(path, "split_planted_lite_call"), "lite_call", path, case)
                self.assertTrue(any(problem.startswith(case.partition(":")[0] + ":") for problem in problems), problems)


if __name__ == "__main__":
    unittest.main()
