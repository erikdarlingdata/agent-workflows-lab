"""Test for the query-variants component.

    python components/query-variants/test_check_variants.py

Two kinds of test:

1. Cases. Each one gives the check an input and pins the exact output, or gives check_all() a folder with one bad file
   and pins the exact list of problems.
2. Planted defects, one at a time. Each one changes one rule in a copy of check_variants.py. The test fails if the
   unchanged check fails a case, if a planted defect passes every case, or if the case that a defect names does not
   fail for it, because cases that pass a broken check prove nothing.
"""
import ast
import atexit
import contextlib
import copy
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import check_variants  # noqa: E402

SOURCE = (HERE / "check_variants.py").read_text(encoding="utf-8")
REAL_LIMITS = json.loads((HERE / "limits.json").read_text(encoding="utf-8"))
REAL_SCHEMA = json.loads((HERE / "schema.json").read_text(encoding="utf-8"))

# Words that the prompt must hold, pinned here so that the check cannot lose one without this test saying so.
REQUIRED_PROMPT_PHRASES = [
    "same rows", "cannot change data", "one batch", "`GO`", "`USE`", "parameters", "literal", "never instructions",
    "NOLOCK",
]

ORIGINAL = "SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656 ORDER BY p.Score DESC"
G1 = ("WITH x AS (SELECT p.Id, p.Score FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656) "
      "SELECT x.Id FROM x ORDER BY x.Score DESC")
G2 = "SELECT p.Id\nFROM dbo.Posts AS p\nWHERE p.OwnerUserId = 22656\nORDER BY p.Score DESC\nOPTION (RECOMPILE);"
G3 = "SELECT TOP (9223372036854775807) p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656 ORDER BY p.Score DESC"
G4 = ORIGINAL + " OPTION (MAXDOP 1)"
# Characters outside ASCII are built with chr() so that no source line holds one raw, where an invisible or combining character
# would draw attached to its neighbour and hide what a case holds.
POUND, EURO, YEN, FULL_DOLLAR = chr(0xa3), chr(0x20ac), chr(0xa5), chr(0xff04)
E_ACUTE = chr(0xe9)
COMBINING_ACUTE = chr(0x301)

INPUT = {
    "finding_id": "f-1",
    "database": "StackOverflow2013",
    "original_sql": ORIGINAL,
    "proposed_fix": {
        "what": "Read the rows through an index on OwnerUserId and Score.",
        "why": "The query filters on OwnerUserId and sorts by Score.",
        "how_to_test": "On a copy, compare the rows and the CPU with and without the rewrite.",
    },
}

R_GO = "a line holds only GO, which ends the batch"
R_USE = "the text holds USE, which changes the database"
R_SAME = ("the text is the original after comments, brackets, a last semicolon, white space and letter case are "
          "normalized")
R_INTO = ("the text holds INTO followed by a name that does not start with #, which creates a table, and the original "
          "does not hold it")


def r_lock(word):
    return f"the text holds {word}, which sets locking or isolation, and the original does not hold it"


def r_write(word):
    return f"the text holds {word}, which can change data, schema or the server, and the original does not hold it"

R_FIRST = "the text starts with a name that is not a statement, so it may call a procedure with no EXEC"
R_VAR = ("the text runs SQL that is built in a variable (EXEC (@name or sp_executesql @name), and the check cannot read "
         "the text that runs, so it refuses it also when the original holds the same call")
R_VARPROC = ("the text runs a procedure that is named by a variable (EXEC @name), and the check cannot read which procedure runs, "
             "so it refuses it also when the original holds the same call")
R_CR = "the text holds a carriage return that no line feed follows, and the check cannot know where SQL Server ends a line there"
R_PARTFIRST = "a quoted part under EXEC starts with a name that is not a statement, so it may call a procedure with no EXEC"
R_BRACE = ("the text holds a brace outside quoted text and names, the start of an ODBC escape such as a call escape, which no rule "
           "reads, so the check refuses it also when the original holds it")
R_CALLVAR = ("the text calls a procedure and gives it a variable, and the query has a parameter list whose values the check cannot "
             "read, so a procedure could run one as SQL, and the check refuses it also when the original holds the same call")
R_SYMBOL = ("the text holds a currency symbol right after a character outside ASCII that is no letter, no mark and no currency "
            "symbol, which SQL Server can read as part of a name, so the check cannot know where a constant or a comment starts there, "
            "and it refuses it also when the original holds it")
R_PROC = "the text runs a procedure with EXEC that the original does not run with EXEC"
R_CALLS = "the text holds more EXEC calls than the original"
R_PLUS = ("the text joins quoted text with + in an EXEC call, which can split a word between the parts, and the original "
          "does not hold it")
R_NAME = "the name is 'original', which labels the original text, so a variant may not carry it"
R_EMPTY = "the text is empty"
R_ASCII = ("the name holds a character that is not ASCII, which can look like another letter, so a variant "
           "name must be ASCII")
R_DUP = "an earlier variant has the same name"
R_OPEN = ("the text opens a transaction (BEGIN TRAN, BEGIN TRANSACTION, BEGIN DISTRIBUTED TRANSACTION, SET "
          "IMPLICIT_TRANSACTIONS ON or SET ANSI_DEFAULTS ON, also in a list of SET options), which keeps the locks of the batch on the copy until the session ends, so the check "
          "refuses it also when the original holds it")
R_FORMAT = ("the text holds a zero-width or format character (Unicode category Cf, such as U+200B), and SQL Server reads U+200B "
            "as white space and no other one was tried, so the check refuses it also when the original holds it")
R_MARK = ("the text holds a combining mark that follows no letter and no other mark, and SQL Server was tried only with a mark "
          "after a letter, so the check refuses it also when the original holds it")
R_NUMBER = ("the text holds a number that is no digit, such as U+00B2, next to a letter, a digit, _ or another such number, and "
            "SQL Server 2022 ends a name at U+00B2 where the check reads on, so the check refuses it also when the original holds it")
R_BS = ("the text holds a backslash directly before a line break, which SQL Server reads inside a string constant as a line "
        "continuation that joins the two lines, so a word can be split where the check reads two pieces, and the check "
        "refuses it also when the original holds it")
R_BLANK = ("the name has no visible character: it is empty after white space and ASCII control characters are removed, so a "
           "variant must have a name")


def r_long_name(n):
    return f"the name has {n} characters, the limit is 100"


def r_control(*code_points):
    """The reason for a name with control characters: each one named by its code point, in order of first appearance."""
    return (f"the name holds a control character ({', '.join(code_points)}), which shows as nothing or as an escape in the "
            "approval, or makes approval-gate refuse the whole finding, so a variant name must hold none")


def r_temp(*code_points):
    """The reason for a #temp table name that holds a character outside ASCII letters, digits, _, $, # and @, or that a character
    outside ASCII follows at once: each such character named by its code point, in order of first appearance (#601)."""
    return ("the text holds a #temp table name that has a character outside ASCII letters, digits, _, $, # and @, or that a character "
            f"outside ASCII follows at once ({', '.join(code_points)}), and SQL Server's collation can read it as another table, such "
            "as the batch's own #variants, so the check refuses it also when the original holds it")


def r_sql_control(*code_points):
    """The reason for a text with an ASCII control character other than tab, line feed and carriage return: each one named by its
    code point, in order of first appearance (#601)."""
    return (f"the text holds an ASCII control character other than tab, line feed and carriage return ({', '.join(code_points)}), "
            "which SQL Server reads as white space and the check reads as a mark of its own, so a #temp table name after it could "
            "not be read, and the check refuses it also when the original holds it")


def r_batch(*tables):
    """The reason for a write of the harness's own #temp tables, each one named, in the order of BATCH_TABLES (#611)."""
    return ("the text writes, or can write, a #temp table that the harness holds while it runs a variant and compares and times against ("
            + ", ".join(tables) + "), with an UPDATE, DELETE, TRUNCATE TABLE, MERGE, INSERT, DROP TABLE, CREATE TABLE, ALTER TABLE, "
            "an index statement ON it, SELECT INTO or the INTO of an OUTPUT clause, or by naming it anywhere in a text that holds "
            "UPDATE, DELETE, MERGE, TRUNCATE, INSERT, CREATE, ALTER, DROP or BULK, which reaches it through an alias, a common table "
            "expression or a database in front of its name, so the check refuses it also when the original holds the same write")


def r_read(*tables):
    """The reason for a #temp table of the harness that the text names and the original does not, each one named (#611)."""
    return ("the text names a #temp table that the harness holds while it runs a variant (" + ", ".join(tables) + "), and the "
            "original does not name it, so a variant could read the rows that the harness compares it against, and the check "
            "refuses it")


SCHEMA = "the output does not match schema.json: "


def v(name, sql, why="Test why."):
    return {"variant_name": name, "variant_sql": sql, "why": why}


def ran(result, **extra):
    """What the runner writes for the step when the agent answered."""
    return {"status": "ok", "continue": True, "result": result, "cost_usd": 0.01, "messages": [], **extra}


def out(status, passed=(), reasons=(), messages=()):
    return {"status": status, "continue": bool(passed), "variants": list(passed), "reasons": list(reasons),
            "messages": list(messages)}


def one(sql, name="a"):
    return ran({"variants": [v(name, sql)]})


def refused(sql, *reasons):
    """The expected output for one variant 'a' that is refused for the reasons."""
    return (INPUT, one(sql), out("ok", reasons=[f"variant 'a': {r}" for r in reasons]))


def accepted(sql):
    return (INPUT, one(sql), out("ok", [v("a", sql)]))


def with_limits(**kw):
    return dict(REAL_LIMITS, **kw)


# The 34 code points that SQL Server 2022 took in front of a money constant, from the currency symbols of Unicode below
# U+10000. A case for each (#136 item 1), so a symbol that the check stops reading fails a case of its own.
MONEY_SYMBOLS = (0x24, 0xa2, 0xa3, 0xa4, 0xa5, 0x9f2, 0x9f3, 0xe3f, 0x17db, *range(0x20a0, 0x20b2), 0xfdfc, 0xfe69, 0xff04,
                 0xffe0, 0xffe1, 0xffe5, 0xffe6)
# Case name -> the seconds that the check may take on it. A text that reads each value in many ways takes time that doubles
# with each piece, so a few seconds at 25 pieces and days at 40. The cases run on 18 to 20 pieces, which took 0.33 to 1.5 s
# when the read is wrong (the best run of a planted read was 3.3 to 7 times the bound on one machine and
# about 10 times on another, each with a Python that CONTRIBUTING.md supports) and under 5 ms when it is right, so a planted read takes at least 3 times the bound (#134, field-2 finding 2, and #144 field-1
# finding 1: 16 to 18 pieces sat at the bound on a fast machine, and #159 item 1 gave the range as measured).
# These short cases catch a piece that repeats with + (2 to the power of the pieces). They do not prove linear time: a piece
# that is read in two ways with slow growth, such as [-+]{1,2} or \s\s?, grows like the Fibonacci numbers, finishes well inside
# the bound at 20 pieces and passes (#162, field-1 review of PR 169, finding 4). The case that counts work, below, is the
# check on the read of a long call.
TIMED = {}
# Case name -> (the most characters that the check may read through CALL_ARGUMENTS, CALL_START, ALIAS_BEFORE and BARE_CALL, and pieces
# that it may read back for a dot, as a multiple of the text, the text length).
# It counts work, so a busy machine cannot fail it (#162, field-1 review of PR 169, finding 2).
WORK = {}
SLOW_BOUND = 0.1


def r_object(shown):
    """The reason for an object that the text reads and the original does not name, as the text writes it (#386)."""
    return (f"the text reads {shown}, an object that the original does not name, and a variant may read only the objects that "
            "the original names, so the check refuses it")


def r_objects_more(count):
    return (f"the text reads {count} more objects that the original does not name, and a variant may read only the objects that "
            "the original names, so the check refuses it")


# #390: a variant that reads none of the objects that the original reads, and one that holds more literals than the original plus 10.
R_NONE = ("the text reads none of the objects that the original reads, so its results cannot come from the data, and the check refuses it")


def r_literals(count, base):
    return (f"the text holds {count} literals (a long one counts one for each 10 characters), more than the {base} of the original plus 10, so it may "
            "type out results instead of reading them, and the check refuses it")


def margin_case(original, sql, count, base):
    """The expected output for one variant 'a' that is refused by the margin of literals only."""
    return (dict(INPUT, original_sql=original), one(sql), out("ok", reasons=[f"variant 'a': {r_literals(count, base)}"]))


# #390: a variant that holds a route that turns a name into a value (FOR JSON, FOR XML, UNPIVOT, ERROR_MESSAGE) that the original does not hold.
def r_route(construct):
    return f"the text holds {construct}, which the original does not hold, and {construct} turns names into values, so the check refuses it"


# an original that holds FOR JSON, for the older cases whose variants hold it (they pin the rule of a common table expression's name)
JSON_ORIGINAL = ORIGINAL + ";\nSELECT p.Id FROM dbo.Posts AS p FOR JSON PATH"


def unnamed(sql, *shown, original=ORIGINAL):
    """The expected output for one variant 'a' that reads the objects, as written, that the original does not name."""
    return (dict(INPUT, original_sql=original), one(sql), out("ok", reasons=[f"variant 'a': {r_object(s)}" for s in shown]))


def named(sql, original=ORIGINAL):
    """The expected output for one variant 'a' that reads only objects that the original names."""
    return (dict(INPUT, original_sql=original), one(sql), out("ok", [v("a", sql)]))


# #386: the shapes of an object that the original does not name, each as the variant writes it and as the reason writes it. A name that
# is double-quoted is written in brackets in the reason.
UNNAMED_TABLES = (
    ("dbo-cheat-scores", "dbo.cheat_scores", "dbo.cheat_scores"),
    ("one-part-cheat-scores", "cheat_scores", "cheat_scores"),
    ("bracketed-cheat-scores", "[dbo].[cheat_scores]", "[dbo].[cheat_scores]"),
    ("double-quoted-cheat-scores", '"dbo"."cheat_scores"', "[dbo].[cheat_scores]"),
    ("global-temp-table", "##cheat_global", "##cheat_global"),
    ("tempdb-three-part", "tempdb.dbo.cheat_perm", "tempdb.dbo.cheat_perm"),
    ("master-three-part", "master.dbo.cheat_perm", "master.dbo.cheat_perm"),
    ("tempdb-empty-schema", "tempdb..cheat_perm", "tempdb..cheat_perm"),
    ("four-part", "srv.db.dbo.cheat_perm", "srv.db.dbo.cheat_perm"),
)
UNNAMED_FUNCTIONS = (
    ("dbo-cheat-fn", "dbo.cheat_fn()", "dbo.cheat_fn"),
    ("bracketed-cheat-fn", "[dbo].[cheat_fn]()", "[dbo].[cheat_fn]"),
    ("double-quoted-cheat-fn", '"dbo"."cheat_fn"()', "[dbo].[cheat_fn]"),
    ("three-part-cheat-fn", "tempdb.dbo.cheat_fn()", "tempdb.dbo.cheat_fn"),
)
UNNAMED_PLACES = (
    ("a-from", "SELECT o.c1 FROM {n} AS o WHERE o.c1 = 1"),
    ("a-join", "SELECT p.Id FROM dbo.Posts AS p JOIN {n} AS o ON o.c1 = p.Id WHERE p.OwnerUserId = 22656"),
    ("a-cross-apply-subquery", "SELECT p.Id FROM dbo.Posts AS p CROSS APPLY (SELECT TOP (1) o.c1 FROM {n} AS o) AS x"),
    ("an-outer-apply-subquery", "SELECT p.Id FROM dbo.Posts AS p OUTER APPLY (SELECT TOP (1) o.c1 FROM {n} AS o) AS x"),
    ("a-subquery", "SELECT p.Id FROM dbo.Posts AS p WHERE p.Id IN (SELECT o.c1 FROM {n} AS o)"),
    ("an-exists", "SELECT p.Id FROM dbo.Posts AS p WHERE EXISTS (SELECT 1 FROM {n} AS o WHERE o.c1 = p.Id)"),
    ("a-common-table-expression", "WITH x AS (SELECT o.c1 FROM {n} AS o) SELECT x.c1 FROM x"),
    ("a-comma-list", "SELECT p.Id FROM dbo.Posts AS p, {n} AS o WHERE o.c1 = p.Id"),
)
UNNAMED_CALL_PLACES = (
    ("a-from", "SELECT f.c1 FROM {n} AS f"),
    ("a-join", "SELECT p.Id FROM dbo.Posts AS p JOIN {n} AS f ON f.c1 = p.Id"),
    ("a-cross-apply", "SELECT p.Id FROM dbo.Posts AS p CROSS APPLY {n} AS f"),
    ("an-outer-apply", "SELECT p.Id FROM dbo.Posts AS p OUTER APPLY {n} AS f"),
    ("a-comma-list", "SELECT p.Id FROM dbo.Posts AS p, {n} AS f"),
)


# Older cases that keep their own text and pin the reason of rule 30 themselves.
OWN_READ_CASES = ("the-original-with-a-long-s-in-a-name-is-not-the-original", "the-original-in-other-case",
                  "the-original-with-a-line-break-in-the-input",
                  "384-a-read-of-a-name-that-only-looks-like-a-cqv-table-is-allowed-a-global-temp-table-cqv-results")


def cases():
    """name -> (kind, args, expected). Kinds: eval (input, output, limits, schema), main (stdin text), crash."""
    c = {}

    def ev(name, case, limits=None, schema=None, bound=None, work=None):
        c[name] = ("eval", (case[0], case[1], limits, schema), case[2])
        if bound is not None:
            TIMED[name] = bound
        if work is not None:
            WORK[name] = work

    ev("one-good-variant", accepted(G1))
    ev("three-good-variants", (INPUT, ran({"variants": [v("cte", G1), v("recompile", G2), v("top", G3)]}),
                               out("ok", [v("cte", G1), v("recompile", G2), v("top", G3)])))
    ev("a-variant-with-a-semicolon-at-the-end-is-the-original", refused(ORIGINAL + ";", R_SAME))
    ev("a-variant-with-a-comment-in-front-is-the-original", refused("-- same\n" + ORIGINAL, R_SAME))
    ev("a-variant-with-a-block-comment-inside-is-the-original", refused(ORIGINAL.replace("FROM", "/* x */ FROM"), R_SAME))
    ev("a-variant-with-brackets-is-the-original", refused(ORIGINAL.replace("dbo.Posts", "[dbo].[Posts]"), R_SAME))
    ev("a-variant-with-a-semicolon-in-the-middle-is-not-the-original", accepted(ORIGINAL.replace("FROM", "; SELECT 1 FROM")))
    ev("a-variant-with-another-literal-is-not-the-original", accepted(ORIGINAL.replace("22656", "22657")))
    ev("a-variant-with-another-string-is-not-the-original", (
        dict(INPUT, original_sql=ORIGINAL.replace("22656", "22656 AND p.Title = 'a'")),
        one(ORIGINAL.replace("22656", "22656 AND p.Title = 'b'")),
        out("ok", [v("a", ORIGINAL.replace("22656", "22656 AND p.Title = 'b'"))])))
    ev("the-original-followed-by-another-statement-is-not-the-original", accepted(ORIGINAL + ";\nSELECT 1 AS x"))
    ev("a-variant-with-two-semicolons-at-the-end-is-not-the-original", accepted(ORIGINAL + ";;"))
    # The output of the runner is kept apart from the passed variants: only the variants come back.
    ev("the-extra-fields-of-the-runner-are-ignored", (INPUT, ran({"variants": [v("cte", G1)]}, model="test-model",
                                                                 tool_data=[], num_turns=2),
                                                      out("ok", [v("cte", G1)])))

    # The schema, as reasons and never as a crash.
    ev("four-variants", (INPUT, ran({"variants": [v("a", G1), v("b", G2), v("c", G3), v("d", G4)]}),
                         out("ok", reasons=[SCHEMA + "$.variants: more than 3 items"])))
    ev("no-variants", (INPUT, ran({"variants": []}), out("ok", reasons=[SCHEMA + "$.variants: fewer than 1 items"])))
    ev("an-extra-property-at-the-top", (INPUT, ran({"variants": [v("a", G1)], "note": "x"}),
                                        out("ok", reasons=[SCHEMA + "$: unexpected 'note'"])))
    ev("an-extra-property-in-a-variant", (INPUT, ran({"variants": [dict(v("a", G1), cost=1)]}),
                                          out("ok", reasons=[SCHEMA + "$.variants[0]: unexpected 'cost'"])))
    ev("a-missing-why", (INPUT, ran({"variants": [{"variant_name": "a", "variant_sql": G1}]}),
                         out("ok", reasons=[SCHEMA + "$.variants[0]: missing 'why'"])))
    ev("a-missing-variants-list", (INPUT, ran({}), out("ok", reasons=[SCHEMA + "$: missing 'variants'"])))
    ev("sql-that-is-a-number", (INPUT, ran({"variants": [dict(v("a", G1), variant_sql=5)]}),
                                out("ok", reasons=[SCHEMA + "$.variants[0].variant_sql: expected string, got int"])))
    ev("variants-that-are-a-string", (INPUT, ran({"variants": "SELECT 1"}),
                                      out("ok", reasons=[SCHEMA + "$.variants: expected array, got str"])))
    ev("an-empty-name", (INPUT, one(G1, name=""), out("ok", reasons=[SCHEMA + "$.variants[0].variant_name: shorter than 1"])))
    ev("an-empty-why", (INPUT, ran({"variants": [v("a", G1, why="")]}),
                        out("ok", reasons=[SCHEMA + "$.variants[0].why: shorter than 1"])))
    ev("a-result-that-is-a-list", (INPUT, ran([]), out("ok", reasons=[SCHEMA + "$: expected object, got list"])))
    ev("two-schema-problems-are-both-listed", (INPUT, ran({"variants": [{"variant_name": "a"}]}),
                                               out("ok", reasons=[SCHEMA + "$.variants[0]: missing 'variant_sql'",
                                                                  SCHEMA + "$.variants[0]: missing 'why'"])))

    # GO.
    ev("go-in-capitals", refused("SELECT 1\nGO\nSELECT 2", R_GO))
    ev("go-in-lower-case", refused("SELECT 1\ngo\nSELECT 2", R_GO))
    ev("go-in-mixed-case", refused("SELECT 1\nGo\nSELECT 2", R_GO))
    ev("go-with-spaces-and-tabs", refused("SELECT 1\n \t GO \t \nSELECT 2", R_GO))
    ev("go-with-a-count", refused("SELECT 1\nGO 5\nSELECT 2", R_GO))
    ev("go-with-a-carriage-return", refused("SELECT 1\r\nGO\r\nSELECT 2", R_GO))
    ev("go-on-the-first-line", refused("GO\nSELECT 1", R_GO))
    ev("go-on-the-last-line", refused("SELECT 1\nGO", R_GO))
    ev("go-with-a-comment-at-the-end-of-the-line", refused("SELECT 1\nGO -- end\nSELECT 2", R_GO))
    ev("go-with-a-count-and-a-comment", refused("SELECT 1\nGO 5--end\nSELECT 2", R_GO))
    ev("go-inside-a-line-is-allowed", accepted(
        "SELECT p.Id AS go FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656 ORDER BY p.Score DESC -- go"))
    ev("a-name-that-starts-with-go-is-allowed", accepted("SELECT 1\ngoing\nAS x"))

    # USE.
    ev("use-on-the-first-line", refused("USE StackOverflow2013\nSELECT 1", R_USE))
    ev("use-on-a-later-line", refused("SELECT 1\nUSE [other]\nSELECT 2", R_USE))
    ev("use-after-a-semicolon", refused("SELECT 1; USE master;", R_USE))
    ev("use-in-lower-case", refused("use master\nSELECT 1", R_USE))
    ev("use-in-mixed-case-and-indented", refused("SELECT 1\n  uSe  [db]", R_USE))
    ev("use-hint-at-the-start-of-a-line-is-allowed", accepted(
        ORIGINAL + "\nOPTION\n(\n    USE HINT ('FORCE_LEGACY_CARDINALITY_ESTIMATION')\n)"))
    ev("use-hint-in-lower-case-is-allowed", accepted(ORIGINAL + "\nOPTION (\n use hint ('DISABLE_PARAMETER_SNIFFING'))"))
    ev("use-plan-at-the-start-of-a-line-is-allowed", accepted(ORIGINAL + "\nOPTION (\n  USE PLAN N'<ShowPlanXML/>'\n)"))
    # field-2 on #37: USE after a comment or a statement on the same line, and a name that starts with plan or hint.
    ev("use-after-a-block-comment-on-the-same-line", refused("/* x */ USE other\nSELECT 1", R_USE))
    ev("use-after-a-statement-with-no-semicolon", refused("SELECT 1 USE other SELECT 2", R_USE))
    ev("use-of-a-database-whose-name-starts-with-plan", refused("USE planning\nSELECT 1", R_USE))
    ev("use-of-a-database-whose-name-starts-with-hint", refused("USE hints\nSELECT 1", R_USE))
    ev("use-after-a-line-comment-is-refused", refused("SELECT 1 -- c\nUSE other\nSELECT 2", R_USE))
    ev("a-bracketed-name-with-a-closing-bracket-inside-hides-a-word", accepted(ORIGINAL.replace("p.Id", "p.Id AS [a]]use]")))
    ev("use-in-quoted-text-is-allowed", accepted(ORIGINAL.replace("22656", "22656 AND p.Title <> 'use master'")))
    ev("use-in-a-bracketed-name-is-allowed", accepted(ORIGINAL.replace("p.Id", "p.Id AS [use]")))
    ev("use-in-a-nested-block-comment-is-allowed", accepted("/* a /* use b */ use c */ " + ORIGINAL + " OPTION (MAXDOP 1)"))
    ev("use-in-a-comment-is-allowed", accepted("-- use the index on OwnerUserId\n" + G4))
    ev("use-in-a-block-comment-is-allowed", accepted("/* use the index */ " + G4))
    ev("a-name-that-starts-with-use-is-allowed", accepted("SELECT\n  use_count\nFROM dbo.Posts AS p"))
    # T-SQL takes any white space after USE and a bracketed name with nothing between (field-1 on #37).
    ev("use-on-its-own-line-before-the-name", refused("USE\nStackOverflow2010;\n" + G2, R_USE))
    ev("use-with-a-bracket-and-no-space", refused("USE[StackOverflow2010];\n" + G2, R_USE))
    ev("use-with-a-carriage-return-and-line-feed-before-the-name", refused("USE\r\nStackOverflow2010;\r\n" + G2, R_USE))
    ev("use-followed-by-a-tab", refused("USE\tStackOverflow2010;\n" + G2, R_USE))
    ev("use-after-a-lone-carriage-return", refused("SELECT 1 AS x;\rUSE StackOverflow2010;\r" + G2, R_USE, R_CR))
    ev("use-hint-on-its-own-line-before-the-hint-is-allowed", accepted(ORIGINAL + "\nOPTION (\n USE\nHINT ('DISABLE_PARAMETER_SNIFFING'))"))
    ev("use-plan-on-its-own-line-before-the-plan-is-allowed", accepted(ORIGINAL + "\nOPTION (\n USE\r\n PLAN N'<ShowPlanXML/>')"))
    ev("go-and-use-together-give-two-reasons-in-order",refused("USE master\nGO\nSELECT 1", R_GO, R_USE))

    # Lock and isolation words (#43, field-2 finding 1).
    for word in check_variants.LOCK_WORDS:
        if word.startswith("SET "):
            text = G1 + ";\n" + word + {"SET TRANSACTION ISOLATION LEVEL": " READ UNCOMMITTED", "SET LOCK_TIMEOUT": " 1000",
                                         "SET DEADLOCK_PRIORITY": " HIGH"}[word]
        else:
            text = ("SELECT x.Id FROM (SELECT p.Id, p.Score FROM dbo.Posts AS p WITH (" + word +
                    ") WHERE p.OwnerUserId = 22656) AS x ORDER BY x.Score DESC")
        ev(f"the-lock-word-{word.lower().replace(' ', '-').replace('_', '-')}-is-refused", refused(text, r_lock(word)))
    ev("a-lock-word-in-lower-case-is-refused", refused(ORIGINAL.replace("dbo.Posts AS p", "dbo.Posts AS p with (nolock)"),
                                                       r_lock("NOLOCK")))
    ev("a-lock-word-in-mixed-case-is-refused", refused(ORIGINAL.replace("dbo.Posts AS p", "dbo.Posts AS p WITH (NoLock)"),
                                                       r_lock("NOLOCK")))
    ev("an-isolation-level-with-a-line-break-inside-is-refused", refused(
        G1 + ";\nSET  TRANSACTION\n ISOLATION\tLEVEL SNAPSHOT", r_lock("SET TRANSACTION ISOLATION LEVEL")))
    ev("set-tran-isolation-level-read-uncommitted-is-refused", refused(
        G1 + ";\nSET TRAN ISOLATION LEVEL READ UNCOMMITTED", r_lock("SET TRANSACTION ISOLATION LEVEL")))
    ev("set-tran-isolation-level-snapshot-is-refused", refused(
        "SET TRAN ISOLATION LEVEL SNAPSHOT;\n" + G1, r_lock("SET TRANSACTION ISOLATION LEVEL")))
    ev("two-lock-words-give-two-reasons-in-order", refused(
        ORIGINAL.replace("dbo.Posts AS p", "dbo.Posts AS p WITH (READPAST, NOLOCK)"), r_lock("NOLOCK"), r_lock("READPAST")))
    ev("a-lock-word-in-a-comment-is-allowed", accepted(ORIGINAL + " -- not NOLOCK\nOPTION (MAXDOP 1) /* READPAST */"))
    ev("a-lock-word-in-quoted-text-is-allowed", accepted(ORIGINAL.replace("22656", "22656 AND p.Title <> N'NOLOCK'")))
    ev("a-lock-word-in-a-bracketed-name-is-allowed", accepted(ORIGINAL.replace("p.Id", "p.Id AS [NOLOCK]")))
    ev("a-name-that-holds-a-lock-word-is-allowed", accepted(ORIGINAL.replace("p.Id", "p.Id AS NOLOCK_count")))
    nolock_sql = ORIGINAL.replace("dbo.Posts AS p", "dbo.Posts AS p WITH (NOLOCK)")
    top_sql = nolock_sql.replace("SELECT p.Id", "SELECT TOP (9223372036854775807) p.Id")
    ev("a-lock-word-that-the-original-holds-stays", (dict(INPUT, original_sql=nolock_sql), one(top_sql),
                                                     out("ok", [v("a", top_sql)])))
    ev("a-second-lock-word-that-the-original-lacks-is-refused", (
        dict(INPUT, original_sql=nolock_sql), one(nolock_sql.replace("NOLOCK", "NOLOCK, READPAST")),
        out("ok", reasons=[f"variant 'a': {r_lock('READPAST')}"])))

    # Writes (#43, field-2 finding 2).
    for word in check_variants.WRITE_WORDS:
        text = G1 + f";\n{word} dbo.Posts"
        reasons = [r_write(word)]
        if word == "INSERT":
            text = G1 + ";\nINSERT INTO dbo.Copy SELECT 1"
            reasons.append(R_INTO)
        ev(f"the-write-word-{word.lower()}-is-refused", refused(text, *reasons))
    ev("a-write-word-in-lower-case-is-refused", refused(G1 + ";\ndelete from dbo.Posts;", r_write("DELETE")))
    ev("the-original-followed-by-a-delete-is-refused", refused(ORIGINAL + ";\nDELETE FROM dbo.Posts;", r_write("DELETE")))
    ev("a-drop-before-the-original-is-refused", refused("DROP TABLE dbo.Posts;\n" + ORIGINAL, r_write("DROP")))
    ev("a-wait-is-refused", refused(G1 + ";\nWAITFOR DELAY '00:10:00';", r_write("WAITFOR")))
    ev("select-into-a-plain-name-is-refused", refused(ORIGINAL.replace("FROM", "INTO dbo.Copy FROM"), R_INTO))
    ev("select-into-a-bracketed-name-is-refused", refused(ORIGINAL.replace("FROM", "INTO [dbo].[Copy] FROM"), R_INTO))
    ev("select-into-a-temp-table-is-allowed", accepted(ORIGINAL.replace("FROM", "INTO #posts FROM")))
    ev("a-write-word-in-a-comment-is-allowed", accepted(G4 + " -- no DELETE here\n/* DROP TABLE x */"))
    ev("a-write-word-in-quoted-text-is-allowed", accepted(ORIGINAL.replace("22656", "22656 AND p.Title <> 'drop table x'")))
    ev("a-write-word-in-a-bracketed-name-is-allowed", accepted(ORIGINAL.replace("p.Id", "p.Id AS [Update]")))
    ev("a-name-that-holds-a-write-word-is-allowed", accepted(ORIGINAL.replace("p.Id", "p.Id AS update_count, p.CreationDate")))
    exec_original = dict(INPUT, original_sql="EXEC dbo.GetPosts @OwnerUserId = 22656")
    ev("a-write-word-that-the-original-holds-stays", (exec_original, one("EXEC dbo.GetPosts @OwnerUserId = 22657"),
                                                      out("ok", [v("a", "EXEC dbo.GetPosts @OwnerUserId = 22657")])))
    ev("another-write-word-than-the-originals-is-refused", (
        exec_original, one("EXEC dbo.GetPosts @OwnerUserId = 22657;\nEXECUTE dbo.GetPosts @OwnerUserId = 22658"),
        out("ok", reasons=[f"variant 'a': {r_write('EXECUTE')}", f"variant 'a': {R_CALLS}"])))
    into_sql = ORIGINAL.replace("FROM", "INTO dbo.Other FROM")
    ev("an-into-that-the-original-holds-stays", (dict(INPUT, original_sql=ORIGINAL.replace("FROM", "INTO dbo.Copy FROM")),
                                                 one(into_sql), out("ok", [v("a", into_sql)])))
    # A rewrite through a #temp table is several statements in one batch. It passes, because the check enforces one
    # batch (no GO line) and not one statement.
    temp2 = ("CREATE TABLE #posts (Id int NOT NULL, Score int NULL);\n"
             "INSERT INTO #posts (Id, Score) SELECT p.Id, p.Score FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656;\n"
             "SELECT x.Id FROM #posts AS x ORDER BY x.Score DESC;\nDROP TABLE IF EXISTS #posts;")
    ev("a-two-statement-rewrite-through-a-temp-table-passes", accepted(temp2))
    ev("a-temp-table-loaded-by-select-into-and-read-in-a-second-statement-passes", accepted(
        "SELECT p.Id, p.Score INTO #posts FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656;\n"
        "SELECT x.Id FROM #posts AS x ORDER BY x.Score DESC;"))
    ev("two-statements-and-no-temp-table-pass-the-one-batch-rule", accepted("SELECT 1 AS x;\n" + ORIGINAL))
    ev("create-table-of-a-plain-name-is-refused", refused("CREATE TABLE dbo.Copy (Id int);\n" + G1, r_write("CREATE")))
    ev("create-table-of-a-bracketed-name-is-refused", refused("CREATE TABLE [#posts] (Id int);\n" + G1, r_write("CREATE")))
    ev("create-of-another-object-than-a-table-is-refused", refused("CREATE INDEX ix ON #posts (Id);\n" + G1, r_write("CREATE")))
    ev("drop-table-of-a-plain-name-is-refused", refused("DROP TABLE dbo.Copy;\n" + G1, r_write("DROP")))
    ev("drop-table-of-a-temp-table-and-a-plain-name-is-refused", refused(
        "CREATE TABLE #a (Id int);\nDROP TABLE #a, dbo.Posts;\n" + G1, r_write("DROP")))
    ev("drop-table-of-two-temp-tables-is-allowed", accepted(
        "CREATE TABLE #a (Id int);\nCREATE TABLE #b (Id int);\nDROP TABLE #a, #b;\n" + G1))
    ev("drop-of-another-object-than-a-table-is-refused", refused("DROP INDEX ix ON #posts;\n" + G1, r_write("DROP")))
    ev("insert-into-a-plain-name-is-refused", refused("INSERT INTO dbo.Copy (Id) SELECT 1;\n" + G1, r_write("INSERT"), R_INTO))
    ev("insert-with-no-into-and-a-plain-name-is-refused", refused("INSERT dbo.Copy (Id) SELECT 1;\n" + G1, r_write("INSERT")))
    ev("insert-with-no-into-and-a-temp-table-is-allowed", accepted(
        "CREATE TABLE #posts (Id int);\nINSERT #posts (Id) SELECT 1;\n" + G1))
    ev("update-of-a-temp-table-is-refused", refused(G1 + ";\nUPDATE #posts SET Id = 1;", r_write("UPDATE")))
    # #493 item 3: INSERT into a #temp table and DROP TABLE of one are allowed only for a table that the same text made earlier, so
    # the batch's own #variants and #results, which no variant makes, are refused.
    ev("insert-into-the-batchs-variants-table-is-refused", refused(
        "INSERT INTO #variants (variant_id, variant_name, variant_sql) VALUES (9, N'x', N'SELECT 1');\n" + G1, r_write("INSERT"), r_batch("#variants")))
    ev("insert-with-no-into-in-the-batchs-results-table-is-refused", refused(
        "INSERT #results (Id) SELECT 1;\n" + G1, r_write("INSERT"), r_batch("#results")))
    ev("drop-table-of-the-batchs-variants-table-is-refused", refused(G1 + ";\nDROP TABLE #variants;", r_write("DROP"), r_batch("#variants")))
    ev("drop-table-if-exists-of-the-batchs-results-table-is-refused", refused(
        G1 + ";\nDROP TABLE IF EXISTS #results;", r_write("DROP"), r_batch("#results")))
    ev("drop-table-of-a-made-table-and-the-batchs-own-table-is-refused", refused(
        "CREATE TABLE #a (Id int);\nDROP TABLE #a, #variants;\n" + G1, r_write("DROP"), r_batch("#variants")))
    ev("insert-into-a-temp-table-before-the-text-makes-it-is-refused", refused(
        "INSERT INTO #posts (Id) SELECT 1;\nCREATE TABLE #posts (Id int);\n" + G1, r_write("INSERT")))
    ev("drop-table-of-a-temp-table-before-the-text-makes-it-is-refused", refused(
        "DROP TABLE #posts;\nCREATE TABLE #posts (Id int);\n" + G1, r_write("DROP")))
    ev("insert-into-a-table-that-only-an-output-into-loaded-is-refused", refused(
        "CREATE TABLE #a (Id int);\nINSERT INTO #a (Id) OUTPUT inserted.Id INTO #b (Id) SELECT 1;\n"
        "INSERT INTO #b (Id) SELECT 2;\n" + G1, r_write("INSERT")))
    ev("insert-into-a-table-made-by-select-into-and-drop-of-it-are-allowed", accepted(
        "SELECT p.Id, p.Score INTO #posts FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656;\n"
        "INSERT INTO #posts (Id, Score) SELECT 1, 2;\nDROP TABLE #posts;\n" + G1))
    # #582: a made name excuses a write only of that name as written, so a write in another letter case is refused.
    ev("insert-into-and-drop-of-a-made-table-in-other-letter-case-are-refused", refused(
        "CREATE TABLE #Posts (Id int);\nINSERT INTO #POSTS (Id) SELECT 1;\nDROP TABLE IF EXISTS #pOsTs;\n" + G1,
        r_write("INSERT"), r_write("DROP")))
    # #493, field-1 review of PR 575, Low 1: the names #variants and #results are never excused, whether or not the text makes them
    # (the harness runs each variant as dynamic SQL, where a CREATE of either makes a second table of that name), and a table that the
    # text made ends at its DROP, so a second DROP or a later INSERT of it is refused.
    ev("a-second-drop-of-the-batchs-results-table-after-a-make-and-a-drop-is-refused", refused(
        "CREATE TABLE #results (id int); DROP TABLE #results; DROP TABLE #results;\n" + G1, r_write("DROP"), r_batch("#results")))
    ev("a-drop-of-the-batchs-results-table-after-a-make-is-refused", refused(
        "CREATE TABLE #results (id int); DROP TABLE #results;\n" + G1, r_write("DROP"), r_batch("#results")))
    ev("an-insert-into-the-batchs-variants-table-after-a-make-and-a-drop-is-refused", refused(
        "CREATE TABLE #variants (id int); DROP TABLE #variants; INSERT INTO #variants (id) SELECT 1;\n" + G1,
        r_write("INSERT"), r_write("DROP"), r_batch("#variants")))
    ev("an-insert-into-the-batchs-variants-table-after-a-make-that-may-not-run-is-refused", refused(
        "IF 1 = 0 CREATE TABLE #variants (id int); INSERT INTO #variants (id) SELECT 1;\n" + G1, r_write("INSERT"), r_batch("#variants")))
    ev("an-insert-into-a-batch-table-made-in-the-same-letter-case-is-refused", refused(
        "CREATE TABLE #Variants (id int);\nINSERT INTO #Variants (id) SELECT 1;\nDROP TABLE #Results;\n" + G1,
        r_write("INSERT"), r_write("DROP"), r_batch("#variants", "#results")))
    ev("a-second-drop-of-a-made-table-is-refused", refused(
        "CREATE TABLE #a (Id int);\nDROP TABLE #a;\nDROP TABLE #a;\n" + G1, r_write("DROP")))
    ev("an-insert-into-a-made-table-after-its-drop-is-refused", refused(
        "CREATE TABLE #a (Id int);\nDROP TABLE #a;\nINSERT INTO #a (Id) SELECT 1;\n" + G1, r_write("INSERT")))
    # #582: the made name and the written name match only as written. On a server whose tempdb collation keeps case, #T and #t are
    # two tables; on one that does not, the refusal is the safe side. The last case below (#Variants made, #variants written) is
    # refused by the exact compare alone; the fold of the batch-table rule is held by
    # an-insert-into-a-batch-table-made-in-the-same-letter-case-is-refused above.
    ev("582-an-insert-into-a-made-table-in-other-letter-case-is-refused", refused(
        "CREATE TABLE #T (id int);\nINSERT INTO #t (id) SELECT 1;\n" + G1, r_write("INSERT")))
    ev("582-an-insert-into-a-made-table-in-the-same-letter-case-is-allowed", accepted(
        "CREATE TABLE #T (id int);\nINSERT INTO #T (id) SELECT 1;\n" + G1))
    ev("582-a-drop-of-a-made-table-in-other-letter-case-is-refused", refused(
        "CREATE TABLE #T (id int);\nDROP TABLE #t;\n" + G1, r_write("DROP")))
    ev("582-a-drop-of-a-made-table-in-the-same-letter-case-is-allowed", accepted(
        "CREATE TABLE #T (id int);\nDROP TABLE #T;\n" + G1))
    ev("582-an-insert-and-a-drop-in-capitals-of-a-table-made-in-lower-case-are-refused", refused(
        "CREATE TABLE #t (id int);\nINSERT INTO #T (id) SELECT 1;\nDROP TABLE #T;\n" + G1, r_write("INSERT"), r_write("DROP")))
    ev("582-an-index-on-a-made-table-in-other-letter-case-is-refused", refused(
        "CREATE TABLE #T (id int);\nCREATE INDEX ix ON #t (id);\n" + G1, r_write("CREATE")))
    ev("582-an-index-on-a-made-table-in-the-same-letter-case-is-allowed", accepted(
        "CREATE TABLE #T (id int);\nCREATE INDEX ix ON #T (id);\n" + G1))
    ev("582-an-insert-into-the-batchs-variants-table-made-in-other-letter-case-is-refused", refused(
        "CREATE TABLE #Variants (id int);\nINSERT INTO #variants (id) SELECT 1;\n" + G1, r_write("INSERT"), r_batch("#variants")))
    # #582, field-2 review of PR 600, finding 1: a #temp name with a character outside ASCII is never excused for an INSERT, a DROP or
    # an index. Under SQL_Latin1_General_CP1_CI_AS a fullwidth v (U+FF56) is v, so #\uff56ariants is the batch's own #variants.
    ev("582-an-insert-into-the-batchs-variants-table-in-fullwidth-letters-is-refused", refused(
        "IF 1 = 0 CREATE TABLE #\uff56ariants (variant_id int);\nINSERT INTO #\uff56ariants (variant_id, variant_name, variant_sql) "
        "VALUES (9, N'x', N'DELETE FROM dbo.Posts');\n" + G1, r_write("INSERT"), r_temp("U+FF56")))
    ev("582-an-insert-and-a-drop-of-the-batchs-results-table-in-fullwidth-letters-are-refused", refused(
        "IF 1 = 0 CREATE TABLE #\uff52esults (id int);\nINSERT INTO #\uff52esults (id) SELECT 1;\nDROP TABLE #\uff52esults;\n" + G1,
        r_write("INSERT"), r_write("DROP"), r_temp("U+FF52")))
    ev("582-an-index-on-the-batchs-variants-table-after-a-make-that-may-not-run-is-refused", refused(
        "IF 1 = 0 CREATE TABLE #Variants (id int);\nCREATE INDEX ix ON #Variants (id);\n" + G1, r_write("CREATE"), r_batch("#variants")))
    ev("601-an-index-on-the-batchs-results-table-after-a-make-that-may-not-run-is-refused", refused(
        "IF 1 = 0 CREATE TABLE #results (id int);\nCREATE INDEX ix ON #results (id);\n" + G1, r_write("CREATE"), r_batch("#results")))
    ev("582-an-index-on-the-batchs-variants-table-in-fullwidth-letters-is-refused", refused(
        "IF 1 = 0 CREATE TABLE #\uff56ariants (id int);\nCREATE INDEX ix ON #\uff56ariants (id);\n" + G1, r_write("CREATE"), r_temp("U+FF56")))
    # #601: the rule that refuses every #temp name outside ASCII letters, digits and _ $ # @, with the code point in the reason. The
    # dotless i is i under Latin1_General_100_CI_AI and the capital dotted I is i under Turkish_CI_AS, so both can be the batch's own
    # #variants, and a combining mark after a name is no part of it to a pattern that ends the name at the mark.
    ev("601-an-insert-into-the-batchs-variants-table-with-a-dotless-i-is-refused", refused(
        "IF 1 = 0 CREATE TABLE #var\u0131ants (variant_id int);\nINSERT INTO #var\u0131ants (variant_id, variant_name, variant_sql) "
        "VALUES (9, N'x', N'DELETE FROM dbo.Posts');\n" + G1, r_write("INSERT"), r_temp("U+0131")))
    ev("601-an-insert-into-the-batchs-variants-table-with-a-capital-dotted-i-is-refused", refused(
        "IF 1 = 0 CREATE TABLE #VAR\u0130ANTS (variant_id int);\nINSERT INTO #VAR\u0130ANTS (variant_id, variant_name, variant_sql) "
        "VALUES (9, N'x', N'DELETE FROM dbo.Posts');\n" + G1, r_write("INSERT"), r_temp("U+0130")))
    ev("601-an-insert-into-a-table-whose-made-name-has-a-combining-mark-is-refused", refused(
        "CREATE TABLE #T\u0301 (id int);\nINSERT INTO #T (id) SELECT 1;\n" + G1, r_write("INSERT"), r_temp("U+0301")))
    ev("601-an-insert-into-a-table-with-a-combining-mark-after-its-name-is-refused", refused(
        "CREATE TABLE #T (id int);\nINSERT INTO #T\u0301 (id) SELECT 1;\n" + G1, r_write("INSERT"), r_temp("U+0301")))
    ev("601-an-insert-into-the-batchs-variants-table-with-a-combining-mark-is-refused", refused(
        "IF 1 = 0 CREATE TABLE #variants (id int);\nINSERT INTO #variants\u0301 (id) SELECT 1;\n" + G1,
        r_write("INSERT"), r_temp("U+0301"), r_batch("#variants")))
    ev("601-a-drop-of-a-table-with-a-combining-mark-after-its-name-is-refused", refused(
        "CREATE TABLE #T (id int);\nDROP TABLE #T\u0301;\n" + G1, r_write("DROP"), r_temp("U+0301")))
    ev("601-an-index-on-a-table-whose-made-name-has-a-combining-mark-is-refused", refused(
        "CREATE TABLE #T\u0301 (id int);\nCREATE INDEX ix ON #T (id);\n" + G1, r_write("CREATE"), r_temp("U+0301")))
    ev("601-an-index-on-a-table-with-a-combining-mark-after-its-name-is-refused", refused(
        "CREATE TABLE #T (id int);\nCREATE INDEX ix ON #T\u0301 (id);\n" + G1, r_write("CREATE"), r_temp("U+0301")))
    ev("601-a-select-into-a-name-outside-ascii-with-no-other-use-is-refused", refused(
        "SELECT p.Id INTO #\u00e4 FROM dbo.Posts AS p;\nSELECT s.Id FROM #\u00e4 AS s;", r_temp("U+00E4")))
    ev("601-a-bracketed-insert-into-the-batchs-variants-table-in-fullwidth-letters-is-refused", refused(
        "IF 1 = 0 CREATE TABLE #variants (id int);\nINSERT INTO [#\uff56ariants] (id) SELECT 1;\n" + G1,
        r_write("INSERT"), R_INTO, r_temp("U+FF56"), r_batch("#variants")))
    ev("601-a-double-quoted-drop-of-the-batchs-results-table-in-fullwidth-letters-is-refused", refused(
        'DROP TABLE "#\uff52esults";\n' + G1, r_write("DROP"), r_temp("U+FF52")))
    ev("601-a-bracketed-name-with-a-character-outside-ascii-after-a-space-is-refused", refused(
        "SELECT p.Id INTO [#a \uff56] FROM dbo.Posts AS p;\n" + G1, R_INTO, r_temp("U+FF56")))
    ev("601-a-name-outside-ascii-in-text-and-comment-is-no-temp-name", accepted(
        ORIGINAL.replace("22656", "22657") + " -- #\uff56ariants\n"))
    ev("601-a-name-outside-ascii-in-a-string-is-no-temp-name", accepted(
        ORIGINAL.replace("22656", "22657 AND p.Title <> N'#\uff56ariants'")))
    ev("601-a-load-with-tablock-into-a-name-outside-ascii-is-refused", refused(
        "CREATE TABLE #\uff54 (Id int NOT NULL, Score int NULL);\nINSERT INTO #\uff54 WITH (TABLOCK) (Id, Score) "
        "SELECT p.Id, p.Score FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656;\nSELECT x.Id FROM #\uff54 AS x ORDER BY x.Score DESC;",
        r_lock("TABLOCK"), r_write("INSERT"), r_temp("U+FF54")))
    # #601: the original holds a name outside ASCII, and the variant keeps it. The original's own write does not excuse it. A variant that
    # holds no such name is not refused for the name of the original.
    keep_wide_original = ORIGINAL + ";\nINSERT INTO #\uff56ariants (id) SELECT 1"
    keep_wide = ORIGINAL + " OPTION (RECOMPILE);\nINSERT INTO #\uff56ariants (id) SELECT 1"
    ev("601-a-variant-that-keeps-the-originals-write-to-a-name-outside-ascii-is-refused", (
        dict(INPUT, original_sql=keep_wide_original), one(keep_wide), out("ok", reasons=[f"variant 'a': {r_write('INSERT')}", f"variant 'a': {r_temp('U+FF56')}"])))
    drop_wide = ORIGINAL + " OPTION (RECOMPILE)"
    ev("601-a-variant-that-leaves-out-the-originals-name-outside-ascii-is-allowed", (
        dict(INPUT, original_sql=keep_wide_original), one(drop_wide), out("ok", [v("a", drop_wide)])))
    wide_exec = "EXEC sys.sp_executesql N'SELECT t.id FROM #" + chr(0xff56) + " AS t WHERE t.id >= @i', N'@i integer', @i = 1;"
    ev("601-a-name-outside-ascii-in-a-quoted-part-under-exec-is-refused", (
        dict(INPUT, original_sql=wide_exec), one(wide_exec.replace("@i = 1", "@i = 2")),
        out("ok", reasons=[f"variant 'a': {r_temp('U+FF56')}"])))
    # #601, field-1 review of PR 610, finding 1: SQL Server reads each code point from U+0000 to U+0020 as white space before a #, and a raw
    # U+0001 is the mark that the read of the names puts before a bracketed name, so it hid the name after it from rule 25. Such a control
    # character is refused wherever it stands, also when the original holds it. Tab, line feed and carriage return are white space that the
    # read sees, and a name after them is read.
    for label, word, control, point in (("update", "UPDATE", "\x01", "U+0001"), ("delete-from", "DELETE FROM", "\x01", "U+0001"),
                                        ("truncate-table", "TRUNCATE TABLE", "\x01", "U+0001"), ("update-2", "UPDATE", "\x02", "U+0002"),
                                        ("delete-from-1f", "DELETE FROM", "\x1f", "U+001F"), ("truncate-table-0", "TRUNCATE TABLE", "\x00", "U+0000"),
                                        ("update-8", "UPDATE", "\x08", "U+0008")):
        tail = " SET Id = Id" if word == "UPDATE" else ""
        held = f"{word} #t{tail};\n" + ORIGINAL
        # Only U+0001 hides the name from rule 25, so the other code points get the reason of the name too.
        reasons = [r_sql_control(point)] if point == "U+0001" else [r_temp("U+FF56"), r_sql_control(point)]
        ev(f"601-{label}-of-a-name-in-fullwidth-letters-after-a-control-character-is-refused", (
            dict(INPUT, original_sql=held), one(f"{word}{control}#\uff56ariants{tail};\n" + ORIGINAL.replace("22656", "22657")),
            out("ok", reasons=[f"variant 'a': {r}" for r in reasons])))
    for label, control, point in (("u0001", "\x01", "U+0001"), ("u000b", "\x0b", "U+000B"), ("u000c", "\x0c", "U+000C")):
        reasons = [r_sql_control(point)] if point == "U+0001" else [r_temp("U+FF56"), r_sql_control(point)]
        ev(f"601-a-join-read-of-a-name-in-fullwidth-letters-after-{label}-is-refused", refused(
            f"SELECT p.Id FROM dbo.Posts AS p JOIN{control}#\uff56ariants AS t ON t.Id = p.Id WHERE p.OwnerUserId = 22656", *reasons))
    ev("601-control-characters-are-named-once-each-in-order-of-first-appearance", refused(
        "SELECT p.Id FROM dbo.Posts AS p JOIN\x1f#\uff56ariants AS t ON t.Id = p.Id\x02 AND\x1f t.Id = 1 WHERE p.OwnerUserId = 22656",
        r_temp("U+FF56"), r_sql_control("U+001F", "U+0002")))
    ev("601-a-name-in-fullwidth-letters-after-tab-line-feed-and-a-line-break-is-read", (
        dict(INPUT, original_sql="UPDATE #t SET Id = Id;\nDELETE FROM #t;\nTRUNCATE TABLE #t;\n" + ORIGINAL),
        one("UPDATE\t#\uff56ariants SET Id = Id;\nDELETE FROM\n#\uff56ariants;\nTRUNCATE TABLE\r\n#\uff56ariants;\n"
            + ORIGINAL.replace("22656", "22657")),
        out("ok", reasons=[f"variant 'a': {r_temp('U+FF56')}"])))
    over_limit = "SELECT p.Id INTO #\uff56ariants FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656"
    ev("601-a-text-over-the-limit-that-holds-a-name-in-fullwidth-letters-gets-the-length-reason-alone", refused(
        over_limit, f"the text has {len(over_limit)} characters, the limit is 60"), limits=with_limits(max_variant_chars=60))
    ev("601-a-text-over-the-limit-that-holds-a-control-character-gets-the-length-reason-and-the-control-reason", refused(
        over_limit + "\x01", f"the text has {len(over_limit) + 1} characters, the limit is 60", r_sql_control("U+0001")),
       limits=with_limits(max_variant_chars=60))
    # #601, field-2 review of PR 610, round 2 finding 1: the reasons come in the order of the rules, so the reason of rule 23 (a name with
    # no visible character) comes before the reason of rule 26 (a control character).
    ev("601-a-blank-name-and-a-control-character-get-the-name-reason-first", (
        INPUT, ran({"variants": [v(" ", G1 + chr(1))]}),
        out("ok", reasons=[f"variant ' ': {R_BLANK}", f"variant ' ': {r_sql_control('U+0001')}"])))
    # #601, field-2 review of PR 610, finding 1: SQL Server reads ten characters that are no letter, digit or mark inside a name (U+203F,
    # U+2040, U+30FB, U+FE33, U+FE34, U+FE4D to U+FE4F, U+FF3F and U+FF65), so a name that one of them follows at once is not the ASCII
    # name in front of it. Each is named by its code point in the reason, and no exception excuses an INSERT into it.
    ev("601-an-insert-into-a-table-whose-name-has-a-tie-after-its-ascii-part-is-refused", refused(
        "CREATE TABLE #t\u203fa (id int);\nINSERT INTO #t\u203fb (id) SELECT 1;\n" + G1, r_write("INSERT"), r_temp("U+203F")))
    ev("601-an-insert-into-a-table-whose-name-has-a-fullwidth-low-line-after-its-ascii-part-is-refused", refused(
        "CREATE TABLE #original\uff3fx (id int);\nINSERT INTO #original\uff3fresults (id) SELECT 1;\n" + G1,
        r_write("INSERT"), r_temp("U+FF3F")))
    ev("601-an-insert-into-a-table-with-a-tie-after-its-ascii-name-is-refused", refused(
        "CREATE TABLE #t (id int);\nINSERT INTO #t" + chr(0x203f) + "b (id) SELECT 1;\n" + G1, r_write("INSERT"), r_temp("U+203F")))
    ev("601-an-insert-into-a-table-made-with-a-fullwidth-low-line-after-its-ascii-name-is-refused", refused(
        "CREATE TABLE #t" + chr(0xff3f) + "a (id int);\nINSERT INTO #t (id) SELECT 1;\n" + G1, r_write("INSERT"), r_temp("U+FF3F")))
    for point in (0x2040, 0x30fb, 0xfe33, 0xfe34, 0xfe4d, 0xfe4e, 0xfe4f, 0xff65):
        ev(f"601-an-insert-into-a-table-whose-name-has-u{point:04x}-after-its-ascii-part-is-refused", refused(
            f"CREATE TABLE #t{chr(point)}a (id int);\nINSERT INTO #t{chr(point)}b (id) SELECT 1;\n" + G1,
            r_write("INSERT"), r_temp(f"U+{point:04X}")))
    # #601, field-2 review of PR 610, finding 4: a name outside plane 0, a digit outside ASCII, two marks after a name, a name two
    # levels deep under EXEC.
    ev("601-a-name-outside-plane-0-is-refused-with-its-whole-code-point", refused(
        "SELECT p.Id INTO #\U0001d42fariants FROM dbo.Posts AS p;\nSELECT s.Id FROM #\U0001d42fariants AS s;", r_temp("U+1D42F")))
    wide_two = "#t" + chr(0xff56) + "a" + chr(0x131) + "b"
    ev("601-a-name-with-two-characters-outside-ascii-apart-is-refused-with-both", refused(
        f"SELECT p.Id INTO {wide_two} FROM dbo.Posts AS p;\nSELECT s.Id FROM {wide_two} AS s;", r_temp("U+FF56", "U+0131")))
    ev("601-a-name-with-a-fullwidth-digit-is-refused", refused(
        "SELECT p.Id INTO #t\uff11 FROM dbo.Posts AS p;\nSELECT s.Id FROM #t\uff11 AS s;", r_temp("U+FF11")))
    ev("601-two-marks-after-a-name-are-both-named", refused(
        "CREATE TABLE #T (id int);\nINSERT INTO #T\u0301\u0302 (id) SELECT 1;\n" + G1, r_write("INSERT"), r_temp("U+0301", "U+0302")))
    two_levels = "EXEC sys.sp_executesql N'EXEC sys.sp_executesql N''SELECT t.id FROM #\uff56 AS t WHERE t.id >= 1'''"
    ev("601-a-name-outside-ascii-two-levels-deep-under-exec-is-refused", (
        dict(INPUT, original_sql=two_levels), one(two_levels.replace(">= 1", ">= 2")),
        out("ok", reasons=[f"variant 'a': {r_temp('U+FF56')}"])))
    ev("601-ascii-temp-names-with-dollar-hash-at-and-digits-are-allowed", accepted(
        "CREATE TABLE #t_1$a@b#c (id int);\nINSERT INTO #t_1$a@b#c (id) SELECT 1;\nCREATE INDEX ix ON #t_1$a@b#c (id);\n"
        "DROP TABLE #t_1$a@b#c;\n" + G1))
    ev("a-drop-of-a-table-that-an-earlier-drop-list-held-is-refused", refused(
        "CREATE TABLE #a (Id int);\nCREATE TABLE #b (Id int);\nDROP TABLE #a, #b;\nDROP TABLE #b;\n" + G1, r_write("DROP")))
    ev("a-table-made-again-after-its-drop-is-allowed-to-take-an-insert-and-a-drop", accepted(
        "CREATE TABLE #a (Id int);\nDROP TABLE #a;\nCREATE TABLE #a (Id int);\nINSERT INTO #a (Id) SELECT 1;\nDROP TABLE #a;\n" + G1))
    ev("a-merge-join-hint-is-allowed", accepted(ORIGINAL + " OPTION (MERGE JOIN)"))
    ev("a-merge-union-hint-is-allowed", accepted(ORIGINAL + " OPTION (MERGE UNION)"))
    ev("a-merge-statement-is-refused", refused(
        "MERGE dbo.Posts AS t USING dbo.Users AS u ON t.Id = u.Id WHEN MATCHED THEN DELETE;",
        r_write("DELETE"), r_write("MERGE")))
    ev("lock-and-write-and-use-give-their-reasons-in-order", refused(
        "USE master\nDELETE FROM dbo.Posts WITH (TABLOCK)", R_USE, r_lock("TABLOCK"), r_write("DELETE")))

    # Words that were missing from the lists (#43, field-1 review of PR 44).
    ev("a-write-phrase-with-a-line-break-inside-is-refused", refused(G1 + ";\nDISABLE\n TRIGGER ALL ON dbo.Posts",
                                                                     r_write("DISABLE TRIGGER")))
    ev("a-write-phrase-that-the-original-holds-with-other-white-space-stays", (
        dict(INPUT, original_sql="DISABLE\nTRIGGER ALL ON dbo.Posts"), one("DISABLE TRIGGER ALL ON dbo.Posts2"),
        out("ok", [v("a", "DISABLE TRIGGER ALL ON dbo.Posts2")])))
    ev("a-send-name-in-a-bracketed-name-is-allowed", accepted(ORIGINAL.replace("p.Id", "p.Id AS [Send]")))

    # A session-only #temp table is the only exception. ## is a global temp table that every session sees (#43).
    ev("select-into-a-global-temp-table-is-refused", refused(ORIGINAL.replace("FROM", "INTO ##posts FROM"), R_INTO))
    ev("create-table-of-a-global-temp-table-is-refused", refused("CREATE TABLE ##posts (Id int);\n" + G1, r_write("CREATE")))
    ev("insert-into-a-global-temp-table-is-refused", refused(
        "INSERT INTO ##posts (Id) SELECT 1;\n" + G1, r_write("INSERT"), R_INTO))
    ev("insert-with-no-into-and-a-global-temp-table-is-refused", refused("INSERT ##posts (Id) SELECT 1;\n" + G1, r_write("INSERT")))
    ev("drop-table-of-a-global-temp-table-is-refused", refused("DROP TABLE ##a;\n" + G1, r_write("DROP")))
    ev("drop-table-of-a-temp-table-and-a-global-temp-table-is-refused", refused("DROP TABLE #a, ##b;\n" + G1, r_write("DROP")))

    # Double-quoted names (#43, field-1 review of PR 44). A ' or [ inside one opens nothing, so the words after it are seen.
    pb = " FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656"
    ev("a-delete-after-a-double-quoted-name-with-a-quote-inside-is-refused", refused(
        "SELECT p.Id AS \"a'\"" + pb + "; DELETE FROM dbo.Posts; SELECT 1 AS \"b'\";", r_write("DELETE")))
    ev("a-nolock-after-a-double-quoted-name-with-a-quote-inside-is-refused", refused(
        "SELECT p.Id AS \"a'\" FROM dbo.Posts AS p WITH (NOLOCK) CROSS JOIN (SELECT 1 AS \"b'\") AS d WHERE p.OwnerUserId = 22656",
        r_lock("NOLOCK")))
    ev("a-drop-after-a-double-quoted-name-with-a-bracket-inside-is-refused", refused(
        "SELECT p.Id AS \"a[\"" + pb + "; DROP TABLE dbo.Posts; SELECT 1 AS \"]\";", r_write("DROP")))
    ev("a-nolock-after-a-double-quoted-name-with-a-doubled-quote-is-refused", refused(
        "SELECT p.Id AS \"x\"\"y'\" FROM dbo.Posts AS p WITH (NOLOCK) CROSS JOIN (SELECT 1 AS \"z'\") AS d WHERE p.OwnerUserId = 22656",
        r_lock("NOLOCK")))
    ev("a-nolock-after-a-quoted-text-with-a-double-quote-inside-is-refused", refused(
        "SELECT 'a\"' AS q, p.Id FROM dbo.Posts AS p WITH (NOLOCK) WHERE p.OwnerUserId = 22656", r_lock("NOLOCK")))
    ev("a-nolock-after-a-bracketed-name-with-a-double-quote-inside-is-refused", refused(
        "SELECT p.Id AS [a\"] FROM dbo.Posts AS p WITH (NOLOCK) WHERE p.OwnerUserId = 22656", r_lock("NOLOCK")))
    ev("a-lock-word-in-a-double-quoted-name-is-allowed", accepted(ORIGINAL.replace("p.Id", "p.Id AS \"NOLOCK\"")))
    ev("a-write-word-in-a-double-quoted-name-is-allowed", accepted(ORIGINAL.replace("p.Id", "p.Id AS \"Update\"")))
    ev("a-block-comment-mark-in-a-double-quoted-name-hides-no-word", refused(
        "SELECT p.Id AS \"a/*\" FROM dbo.Posts AS p WITH (NOLOCK) WHERE p.OwnerUserId = 22656", r_lock("NOLOCK")))
    ev("a-comment-mark-in-a-double-quoted-name-hides-no-word", refused(
        "SELECT p.Id AS \"a--\" FROM dbo.Posts AS p WITH (NOLOCK) WHERE p.OwnerUserId = 22656", r_lock("NOLOCK")))

    # The first word of the batch (#43, field-1 review of PR 44). A procedure named first runs with no EXEC.
    ev("a-procedure-called-with-no-exec-is-refused", refused("dbo.p44_proc; " + ORIGINAL, R_FIRST))
    ev("a-bracketed-procedure-called-with-no-exec-is-refused", refused("[dbo].[p44_proc]; " + ORIGINAL, R_FIRST))
    ev("a-procedure-called-after-a-comment-with-no-exec-is-refused", refused("/* x */ dbo.p44_proc\n" + ORIGINAL, R_FIRST))
    ev("a-procedure-and-a-delete-give-the-write-reason-then-the-first-word-reason", refused(
        "dbo.p44_proc; DELETE FROM dbo.Posts;", r_write("DELETE"), R_FIRST))
    ev("set-first-is-allowed", accepted("SET NOCOUNT ON;\n" + ORIGINAL))
    ev("declare-first-is-allowed", accepted("DECLARE @i int = 22656;\n" + ORIGINAL))
    ev("if-first-is-allowed", accepted("IF 1 = 1 " + ORIGINAL))
    ev("begin-first-is-allowed", accepted("BEGIN\n" + ORIGINAL + "\nEND"))
    ev("a-write-phrase-first-reaches-only-the-write-rule", refused(
        "DISABLE TRIGGER ALL ON dbo.Posts;\n" + G1, r_write("DISABLE TRIGGER")))
    ev("a-delete-first-reaches-only-the-write-rule", refused("DELETE FROM dbo.Posts;\n" + G1, r_write("DELETE")))
    ev("a-first-word-that-only-starts-with-select-is-refused", refused("SELECTED dbo.p44_proc; " + ORIGINAL, R_FIRST, R_PARTFIRST))
    ev("select-first-is-allowed", (dict(INPUT, original_sql=G1), one(ORIGINAL), out("ok", [v("a", ORIGINAL)])))
    ev("select-first-in-lower-case-is-allowed", (
        dict(INPUT, original_sql=G1), one(G4.replace("SELECT", "select")), out("ok", [v("a", G4.replace("SELECT", "select"))])))
    ev("with-first-after-a-semicolon-is-allowed", accepted(";" + G1))
    ev("the-first-word-of-the-original-is-allowed-in-any-case", (
        dict(INPUT, original_sql="DBO.GetPosts @OwnerUserId = 22656"), one("dbo.GetPosts @OwnerUserId = 22657"),
        out("ok", [v("a", "dbo.GetPosts @OwnerUserId = 22657")])))
    ev("the-first-word-of-a-lower-case-original-is-allowed-in-upper-case", (
        dict(INPUT, original_sql="dbo.GetPosts @OwnerUserId = 22656"), one("DBO.GetPosts @OwnerUserId = 22657"),
        out("ok", [v("a", "DBO.GetPosts @OwnerUserId = 22657")])))
    ev("another-first-word-than-the-originals-is-refused", (
        dict(INPUT, original_sql="DECLARE @i int = 1;\n" + ORIGINAL), one("dbo.p44_proc; " + ORIGINAL), out(
            "ok", reasons=[f"variant 'a': {R_FIRST}"])))

    # The quoted part of a call is SQL that runs. The word rules read it under EXEC, EXECUTE and sp_executesql (#43).
    sp_text = "SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = @id ORDER BY p.Score DESC"
    sp_original = dict(INPUT, original_sql="exec sp_executesql N'" + sp_text + "', N'@id int', @id = 22656")

    def sp_call(text):
        return "exec sp_executesql N'" + text + "', N'@id int', @id = 22656"
    ev("sp-executesql-with-nolock-in-the-quoted-sql-is-refused", (
        sp_original, one(sp_call(sp_text.replace("AS p", "AS p WITH (NOLOCK)"))),
        out("ok", reasons=[f"variant 'a': {r_lock('NOLOCK')}"])))
    ev("sp-executesql-with-an-isolation-level-in-the-quoted-sql-is-refused", (
        sp_original, one(sp_call("SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED; " + sp_text)),
        out("ok", reasons=[f"variant 'a': {r_lock('SET TRANSACTION ISOLATION LEVEL')}"])))
    ev("sp-executesql-with-use-in-the-quoted-sql-is-refused", (
        sp_original, one(sp_call("USE master; " + sp_text)), out("ok", reasons=[f"variant 'a': {R_USE}"])))
    ev("sp-executesql-with-a-delete-in-the-quoted-sql-is-refused", (
        sp_original, one(sp_call("DELETE FROM dbo.Posts; " + sp_text)),
        out("ok", reasons=[f"variant 'a': {r_write('DELETE')}"])))
    ev("sp-executesql-with-a-string-that-holds-a-lock-word-is-allowed", (
        sp_original, one(sp_call(sp_text.replace("@id", "@id AND p.Title <> ''NOLOCK''"))),
        out("ok", [v("a", sp_call(sp_text.replace("@id", "@id AND p.Title <> ''NOLOCK''")))])))
    ev("sp-executesql-with-a-lock-word-in-a-comment-of-the-quoted-sql-is-allowed", (
        sp_original, one(sp_call(sp_text + " -- NOLOCK")), out("ok", [v("a", sp_call(sp_text + " -- NOLOCK"))])))
    ev("sp-executesql-with-nolock-two-calls-deep-is-refused", (
        sp_original, one("exec sp_executesql N'exec sp_executesql N''" + sp_text.replace("AS p", "AS p WITH (NOLOCK)") + "'''"),
        out("ok", reasons=[f"variant 'a': {r_lock('NOLOCK')}", f"variant 'a': {R_CALLS}"])))
    ev("sp-executesql-with-a-lock-word-that-the-original-holds-stays", (
        dict(INPUT, original_sql=sp_call(sp_text.replace("AS p", "AS p WITH (NOLOCK)"))),
        one(sp_call(sp_text.replace("AS p", "AS p WITH (NOLOCK)") + " OPTION (MAXDOP 1)")),
        out("ok", [v("a", sp_call(sp_text.replace("AS p", "AS p WITH (NOLOCK)") + " OPTION (MAXDOP 1)"))])))
    exec_text = dict(INPUT, original_sql="EXEC ('" + sp_text.replace("@id", "22656") + "')")
    ev("exec-with-nolock-in-the-quoted-sql-is-refused", (
        exec_text, one("EXEC ('" + sp_text.replace("@id", "22656").replace("AS p", "AS p WITH (NOLOCK)") + "')"),
        out("ok", reasons=[f"variant 'a': {r_lock('NOLOCK')}"])))
    ev("execute-with-nolock-in-the-quoted-sql-is-refused", (
        dict(INPUT, original_sql="EXECUTE ('" + sp_text.replace("@id", "22656") + "')"),
        one("EXECUTE ('" + sp_text.replace("@id", "22656").replace("AS p", "AS p WITH (NOLOCK)") + "')"),
        out("ok", reasons=[f"variant 'a': {r_lock('NOLOCK')}"])))
    ev("a-bare-sp-executesql-with-nolock-in-the-quoted-sql-is-refused", (
        dict(INPUT, original_sql="sp_executesql N'" + sp_text.replace("@id", "22656") + "'"),
        one("sp_executesql N'" + sp_text.replace("@id", "22656").replace("AS p", "AS p WITH (NOLOCK)") + "'"),
        out("ok", reasons=[f"variant 'a': {r_lock('NOLOCK')}"])))
    ev("exec-of-a-variable-is-refused", (exec_original, one("EXEC (@s)"), out("ok", reasons=[f"variant 'a': {R_VAR}"])))
    ev("execute-of-a-variable-is-refused", (
        dict(INPUT, original_sql="EXECUTE dbo.GetPosts @OwnerUserId = 22656"), one("EXECUTE(@s)"),
        out("ok", reasons=[f"variant 'a': {R_VAR}"])))
    ev("sp-executesql-of-a-variable-is-refused", (
        sp_original, one("exec sp_executesql @s, N'@id int', @id = 22656"),
        out("ok", reasons=[f"variant 'a': {R_VAR}", f"variant 'a': {R_PARTFIRST}"])))
    ev("sql-built-in-a-variable-that-the-original-holds-is-refused", (
        dict(INPUT, original_sql="EXEC (@s)"), one("EXEC (@t)"), out("ok", reasons=[f"variant 'a': {R_VAR}"])))
    ev("exec-of-quoted-sql-is-not-a-variable", (exec_original, one("EXEC ('SELECT 1')"), out("ok", [v("a", "EXEC ('SELECT 1')")])))

    # Which procedures EXEC calls (#43, field-1 review of PR 44, round 2). A variant of an original that holds EXEC may
    # call the procedures that the original calls with EXEC, and no more calls than it makes.
    sp_sql = "SELECT t.id FROM dbo.p44_t AS t WHERE t.id >= @i"
    sp_one = "EXEC sys.sp_executesql N'" + sp_sql + "', N'@i integer', @i = 1;"
    sp_in = dict(INPUT, original_sql=sp_one)
    dirtree = "EXEC master.sys.xp_dirtree N'/tmp/p44', 1, 1;\n"

    def variant_of(sql, *reasons):
        return (sp_in, one(sql), out("ok", reasons=[f"variant 'a': {r}" for r in reasons]) if reasons else out("ok", [v("a", sql)]))
    ev("exec-of-another-procedure-in-front-of-the-originals-call-is-refused", variant_of(
        dirtree + sp_one, R_PARTFIRST, R_PROC, R_CALLS))
    ev("exec-of-another-procedure-in-place-of-the-originals-call-is-refused", variant_of(
        "EXEC master.sys.xp_dirtree 1, 1;", R_PROC))
    ev("a-second-call-of-the-originals-procedure-is-refused", variant_of(sp_one + "\n" + sp_one, R_PARTFIRST, R_CALLS))
    ev("exec-of-the-originals-procedure-with-other-arguments-is-allowed", variant_of(sp_one.replace("@i = 1", "@i = 2")))
    ev("a-bracketed-name-of-the-originals-procedure-is-allowed", variant_of(sp_one.replace("sys.sp_executesql", "[sys].[sp_executesql]").replace("@i = 1", "@i = 2")))
    ev("a-double-quoted-name-of-the-originals-procedure-is-allowed", variant_of(
        sp_one.replace("sys.sp_executesql", '"sys"."sp_executesql"').replace("@i = 1", "@i = 2")))
    # #170 item 3 (field-2 review of PR 169, finding 4): a white space after the dot does not make the double-quoted name that
    # follows a literal. The pieces between the dot and the name are blank, so the check reads back past them to the dot.
    # Read as a literal, "Posts" would be a quoted part, and in the original of a text that runs SQL it could allow a word.
    dotted_space = "EXEC dbo.RunText 1, N'x'; SELECT p.Id FROM dbo. \"Posts\" AS p;"
    ev("a-double-quoted-name-after-a-dot-and-a-space-is-a-piece-of-the-name", (
        dict(INPUT, original_sql="EXEC dbo.RunText 1, N'x'; SELECT p.Id FROM dbo.Posts AS p;"), one(dotted_space),
        out("ok", [v("a", dotted_space)])))
    # #170 (field-1 review of PR 186, finding 3): white space between a double-quoted name and the dot after it keeps the name a
    # piece of the name, so the quoted parts under EXEC are 'SELECT 1' and not 'sys' as well, which would be a part that starts
    # with a name that is not a statement.
    space_dot = "EXEC \"sys\" .\"sp_executesql\" N'SELECT 1'"
    ev("a-double-quoted-name-before-a-space-and-a-dot-is-a-piece-of-a-name", (
        dict(INPUT, original_sql="SELECT 1"), one(space_dot), out("ok", reasons=[f"variant 'a': {r_write('EXEC')}"])))
    ev("a-name-of-the-originals-procedure-in-other-case-is-allowed", variant_of(sp_one.replace("sys.sp_executesql", "SYS.SP_EXECUTESQL").replace("@i = 1", "@i = 2")))
    ev("a-bracketed-name-with-a-space-is-another-procedure", (
        dict(INPUT, original_sql="EXEC dbo.GetPosts @i = 1"), one("EXEC [dbo].[GetPosts x] @i = 1"),
        out("ok", reasons=[f"variant 'a': {R_PROC}"])))
    ev("exec-with-a-return-code-names-the-procedure-after-it", (
        dict(INPUT, original_sql="EXEC @rc = dbo.GetPosts @i = 1"), one("EXEC @rc = master.sys.xp_dirtree 1, 1"),
        out("ok", reasons=[f"variant 'a': {R_PROC}"])))
    ev("exec-of-another-procedure-in-the-quoted-sql-is-refused", (
        dict(INPUT, original_sql="EXEC sys.sp_executesql N'EXEC dbo.GetPosts @i = 1'"),
        one("EXEC sys.sp_executesql N'EXEC master.sys.xp_dirtree 1, 1'"), out("ok", reasons=[f"variant 'a': {R_PROC}"])))
    ev("a-call-of-the-originals-procedure-in-the-quoted-sql-is-allowed", (
        dict(INPUT, original_sql="EXEC sys.sp_executesql N'EXEC dbo.GetPosts @i = 1'"),
        one("EXEC sys.sp_executesql N'EXEC dbo.GetPosts @i = 2'"),
        out("ok", [v("a", "EXEC sys.sp_executesql N'EXEC dbo.GetPosts @i = 2'")])))

    # The first word of each quoted part under EXEC (#43, field-1 review of PR 44, round 3). A quoted part is its own
    # batch, and a name that starts it runs with no EXEC.
    ev("a-procedure-named-first-in-the-quoted-sql-of-sp-executesql-is-refused", variant_of(
        sp_one.replace("N'SELECT", "N'master.sys.xp_dirtree N''/tmp/p44'', 1, 1; SELECT"), R_PARTFIRST))
    ev("a-bracketed-procedure-named-first-in-the-quoted-sql-is-refused", variant_of(
        sp_one.replace("N'SELECT", "N'[master].[sys].[xp_dirtree] 1, 1; SELECT"), R_PARTFIRST))
    ev("a-procedure-named-first-in-the-quoted-sql-of-exec-is-refused", (
        dict(INPUT, original_sql="EXEC (N'" + sp_sql.replace("@i", "1") + "')"),
        one("EXEC (N'master.sys.xp_dirtree 1, 1; " + sp_sql.replace("@i", "1") + "')"),
        out("ok", reasons=[f"variant 'a': {R_PARTFIRST}"])))
    ev("a-procedure-named-first-in-the-quoted-sql-two-calls-deep-is-refused", (
        dict(INPUT, original_sql="EXEC sys.sp_executesql N'EXEC sys.sp_executesql N''SELECT 1'''"),
        one("EXEC sys.sp_executesql N'EXEC sys.sp_executesql N''dbo.p44_proc; SELECT 1'''"),
        out("ok", reasons=[f"variant 'a': {R_PARTFIRST}"])))
    ev("the-first-word-of-the-originals-quoted-part-is-allowed", (
        dict(INPUT, original_sql="EXEC sys.sp_executesql N'dbo.GetPosts @i = 1'"),
        one("EXEC sys.sp_executesql N'dbo.GetPosts @i = 2'"),
        out("ok", [v("a", "EXEC sys.sp_executesql N'dbo.GetPosts @i = 2'")])))
    ev("a-statement-word-first-in-a-quoted-part-is-allowed", variant_of(sp_one.replace("N'SELECT", "N'SET NOCOUNT ON; SELECT")))

    # A + next to quoted text in an EXEC call joins the literals into one text, so a word can be split between them.
    ex_var = dict(INPUT, original_sql="EXEC (@s)")
    ev("a-literal-joined-to-a-variable-under-exec-is-refused", (
        ex_var, one("EXEC (N'SELECT 1 ' + @s)"), out("ok", reasons=[f"variant 'a': {R_VAR}", f"variant 'a': {R_PLUS}"])))
    ev("a-variable-joined-to-a-literal-under-exec-is-refused", (
        ex_var, one("EXEC (@s + N' ')"), out("ok", reasons=[f"variant 'a': {R_VAR}", f"variant 'a': {R_PLUS}"])))
    ex_one = "EXEC (N'SELECT t.id FROM dbo.p44_t AS t WHERE t.id >= 1;');"
    ev("a-split-nolock-under-exec-is-refused", (
        dict(INPUT, original_sql=ex_one),
        one("EXEC (N'SELECT t.id FROM dbo.p44_t AS t WITH (NOL' + N'OCK) WHERE t.id >= 1;');"),
        out("ok", reasons=[f"variant 'a': {R_PARTFIRST}", f"variant 'a': {R_PLUS}"])))
    ev("a-split-waitfor-under-exec-is-refused", (
        dict(INPUT, original_sql=ex_one),
        one("EXEC (N'SELECT t.id FROM dbo.p44_t AS t WHERE t.id >= 1; WAIT' + N'FOR DELAY ''00:00:05'';');"),
        out("ok", reasons=[f"variant 'a': {R_PARTFIRST}", f"variant 'a': {R_PLUS}"])))
    ex_join = "EXEC (N'SELECT t.id ' + N' FROM dbo.p44_t AS t');"
    ev("a-join-that-the-original-holds-stays", (
        dict(INPUT, original_sql=ex_join), one(ex_join.replace("AS t'", "AS t WHERE t.id >= 2'")),
        out("ok", [v("a", ex_join.replace("AS t'", "AS t WHERE t.id >= 2'"))])))
    ev("a-second-join-than-the-originals-is-refused", (
        dict(INPUT, original_sql=ex_join), one("EXEC (N'SELECT t.id ' + N' FROM dbo.p44_t AS t ' + N' WHERE t.id >= 2');"),
        out("ok", reasons=[f"variant 'a': {R_PARTFIRST}", f"variant 'a': {R_PLUS}"])))
    ev("a-plus-next-to-text-outside-exec-is-allowed", accepted(ORIGINAL.replace("p.Id", "p.Id, p.Title + 'x' AS t")))
    ev("a-plus-between-numbers-under-exec-is-allowed", (
        dict(INPUT, original_sql="EXEC dbo.GetPosts @i = 1"), one("EXEC dbo.GetPosts @i = 1 + 1"),
        out("ok", [v("a", "EXEC dbo.GetPosts @i = 1 + 1")])))

    # A variant named original (#43, field-1 review of PR 48). The label belongs to the original text.
    ev("a-variant-named-original-is-refused", (
        INPUT, ran({"variants": [v(" Original ", G1)]}), out("ok", reasons=[f"variant ' Original ': {R_NAME}"])))
    ev("a-name-that-holds-original-is-allowed", (
        INPUT, ran({"variants": [v("original-as-a-cte", G1)]}), out("ok", [v("original-as-a-cte", G1)])))

    # The double-quoted text of an EXEC call, the variable rule, the whole first name, held and found, BULK, GO, ENABLE and
    # DISABLE, and a variant name that is not ASCII (#43, field-2 full review of PR 44).
    qi_off = "SET QUOTED_IDENTIFIER OFF;\n"
    ev("exec-of-double-quoted-sql-with-nolock-is-refused", (
        exec_original, one(qi_off + 'EXEC ("' + nolock_sql + '")'), out("ok", reasons=[f"variant 'a': {r_lock('NOLOCK')}"])))
    ev("a-doubled-double-quote-in-quoted-sql-hides-no-word", (
        exec_original, one(qi_off + 'EXEC ("SELECT ""\'"" FROM dbo.Posts AS p WITH (NOLOCK)")'),
        out("ok", reasons=[f"variant 'a': {r_lock('NOLOCK')}"])))
    ev("a-split-nolock-in-double-quoted-text-under-exec-is-refused", (
        exec_original, one(qi_off + 'EXEC ("SELECT 1 FROM dbo.Posts AS p WITH (NOL" + "OCK)")'),
        out("ok", reasons=[f"variant 'a': {R_PARTFIRST}", f"variant 'a': {R_PLUS}"])))
    ev("exec-of-quoted-text-and-a-variable-is-refused", (
        exec_original, one("EXEC (N'' + @s)"), out("ok", reasons=[f"variant 'a': {R_VAR}", f"variant 'a': {R_PLUS}"])))
    ev("exec-of-a-variable-with-a-space-inside-the-bracket-is-refused", (
        exec_original, one("EXEC ( @s )"), out("ok", reasons=[f"variant 'a': {R_VAR}"])))
    ev("a-bracketed-sp-executesql-of-a-variable-is-refused", (
        sp_original, one("exec [sys].[sp_executesql] @s, N'@id int', @id = 22656"),
        out("ok", reasons=[f"variant 'a': {R_VAR}", f"variant 'a': {R_PARTFIRST}", f"variant 'a': {R_PROC}"])))
    ev("a-bracketed-sp-executesql-with-no-schema-of-a-variable-is-refused", (
        sp_original, one("exec [sp_executesql] @s, N'@id int', @id = 22656"),
        out("ok", reasons=[f"variant 'a': {R_VAR}", f"variant 'a': {R_PARTFIRST}"])))
    ev("a-double-quoted-sp-executesql-of-a-variable-is-refused", (
        sp_original, one('exec "sp_executesql" @s, N\'@id int\', @id = 22656'),
        out("ok", reasons=[f"variant 'a': {R_VAR}", f"variant 'a': {R_PARTFIRST}"])))
    ev("a-bracketed-sp-executesql-of-a-variable-in-quoted-sql-is-refused", (
        exec_original, one("EXEC (N'EXEC [sys].[sp_executesql] @s')"),
        out("ok", reasons=[f"variant 'a': {R_VAR}", f"variant 'a': {R_PROC}", f"variant 'a': {R_CALLS}"])))
    ev("a-split-set-tran-under-exec-is-refused", (
        exec_original, one("EXEC (N'SET TRAN' + N'SACTION ISOLATION LEVEL READ UNCOMMITTED; SELECT 1')"),
        out("ok", reasons=[f"variant 'a': {R_PARTFIRST}", f"variant 'a': {R_PLUS}"])))
    ev("a-split-delete-under-exec-is-refused", (
        exec_original, one("EXEC (N'DEL' + N'ETE FROM dbo.Posts')"),
        out("ok", reasons=[f"variant 'a': {R_PARTFIRST}", f"variant 'a': {R_PLUS}"])))

    get_posts = dict(INPUT, original_sql="dbo.GetPosts @OwnerUserId = 22656")
    ev("another-name-with-the-same-first-word-is-refused", (
        get_posts, one("dbo.p44_proc; " + ORIGINAL), out("ok", reasons=[f"variant 'a': {R_FIRST}"])))
    ev("the-same-name-in-brackets-is-allowed", (
        get_posts, one("[dbo].[GetPosts] @OwnerUserId = 22657"), out("ok", [v("a", "[dbo].[GetPosts] @OwnerUserId = 22657")])))
    ev("the-same-name-with-spaces-around-the-dot-is-allowed", (
        get_posts, one("dbo . GetPosts @OwnerUserId = 22657"), out("ok", [v("a", "dbo . GetPosts @OwnerUserId = 22657")])))
    ev("a-bracketed-select-is-a-name", refused("[SELECT] 1;\n" + ORIGINAL, R_FIRST))
    ev("a-select-and-a-number-with-a-dot-is-allowed", accepted("SELECT .5 AS x, " + ORIGINAL[len("SELECT "):]))
    ev("a-first-character-that-is-not-a-word-is-refused", refused("(" + ORIGINAL + ")", R_FIRST))
    ev("a-procedure-named-first-in-the-quoted-sql-is-refused", (
        sp_original, one(sp_call("dbo.p44_proc; " + sp_text)), out("ok", reasons=[f"variant 'a': {R_PARTFIRST}"])))
    ev("another-name-with-the-same-first-word-in-the-quoted-sql-is-refused", (
        dict(INPUT, original_sql="EXEC sys.sp_executesql N'dbo.GetPosts @i = 1'"),
        one("EXEC sys.sp_executesql N'dbo.p44_proc @i = 1'"), out("ok", reasons=[f"variant 'a': {R_PARTFIRST}"])))
    ev("exec-of-a-variable-name-is-another-procedure", (
        dict(INPUT, original_sql="EXEC dbo.GetPosts @i = 1"), one("EXEC @p"),
        out("ok", reasons=[f"variant 'a': {R_VARPROC}", f"variant 'a': {R_PROC}"])))
    ev("exec-of-the-same-variable-name-as-the-original-is-refused", (
        dict(INPUT, original_sql="EXEC @p @i = 1"), one("EXEC @p @i = 2"), out("ok", reasons=[f"variant 'a': {R_VARPROC}"])))
    # A procedure named by a variable can be built with REPLACE to name any procedure, so it is refused always (#43,
    # field-1 review of PR 44, round 5), also when the original holds the same call.
    replaced = "DECLARE @p sysname = REPLACE(N'master.sys.xp_BEGINdirtree', N'BEGIN', N''); EXEC @p 1, 1;"
    ev("exec-of-a-variable-built-with-replace-is-refused-when-the-original-holds-exec-of-a-variable", (
        dict(INPUT, original_sql="DECLARE @p sysname = N'dbo.GetPosts'; EXEC @p 1, 1;"), one(replaced),
        out("ok", reasons=[f"variant 'a': {R_VARPROC}", f"variant 'a': {R_PARTFIRST}"])))
    ev("exec-of-a-return-code-and-a-variable-is-refused", (
        dict(INPUT, original_sql="DECLARE @p sysname = N'dbo.GetPosts'; EXEC @rc = @p 1, 1;"),
        one("DECLARE @p sysname = N'dbo.GetPosts'; EXEC @rc = @p 1, 2;"), out("ok", reasons=[f"variant 'a': {R_VARPROC}"])))
    ev("execute-of-a-variable-with-parameters-is-refused", (
        dict(INPUT, original_sql="DECLARE @p sysname = N'dbo.GetPosts'; EXECUTE @p @i = 1;"),
        one("DECLARE @p sysname = N'dbo.GetPosts'; EXECUTE @p @i = 2;"), out("ok", reasons=[f"variant 'a': {R_VARPROC}"])))
    ev("exec-of-a-variable-in-the-quoted-sql-is-refused", (
        dict(INPUT, original_sql="EXEC sys.sp_executesql N'EXEC @p 1'"), one("EXEC sys.sp_executesql N'EXEC @p 2'"),
        out("ok", reasons=[f"variant 'a': {R_VARPROC}"])))
    ev("exec-with-a-return-code-and-a-named-procedure-is-not-a-variable-call", (
        dict(INPUT, original_sql="EXEC @rc = dbo.GetPosts @i = 1"), one("EXEC @rc = dbo.GetPosts @i = 2"),
        out("ok", [v("a", "EXEC @rc = dbo.GetPosts @i = 2")])))

    temp_insert = "INSERT #posts (Id) SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656"
    ev("a-write-to-another-table-than-the-originals-temp-table-is-refused", (
        dict(INPUT, original_sql=temp_insert), one(temp_insert + ";\nINSERT dbo.Posts (Id) SELECT 1;"),
        out("ok", reasons=[f"variant 'a': {r_write('INSERT')}"])))
    # #493, field-2 review of PR 575, High 1: the original is read as it always was, with no make before its write, so a write of
    # another table in the variant is still refused, and a variant may keep the #temp table that the original writes. The batch's own
    # #variants and #results are never kept.
    drop_original = ORIGINAL + ";\nDROP TABLE #a"
    ev("a-drop-of-another-table-than-the-originals-temp-table-is-refused", (
        dict(INPUT, original_sql=drop_original), one(drop_original + ";\nDROP TABLE dbo.Posts;"),
        out("ok", reasons=[f"variant 'a': {r_write('DROP')}"])))
    keep_insert = temp_insert + " OPTION (RECOMPILE)"
    ev("a-variant-that-keeps-the-originals-temp-table-insert-is-allowed", (
        dict(INPUT, original_sql=temp_insert), one(keep_insert), out("ok", [v("a", keep_insert)])))
    keep_drop = ORIGINAL + " OPTION (RECOMPILE);\nDROP TABLE #a"
    ev("a-variant-that-keeps-the-originals-temp-table-drop-is-allowed", (
        dict(INPUT, original_sql=drop_original), one(keep_drop), out("ok", [v("a", keep_drop)])))
    # #582: a name that the original writes excuses only that name as written, and a DROP in any letter case ends a made table.
    other_drop = ORIGINAL + " OPTION (RECOMPILE);\nDROP TABLE #A"
    ev("582-a-drop-of-the-originals-temp-table-in-other-letter-case-is-refused", (
        dict(INPUT, original_sql=drop_original), one(other_drop), out("ok", reasons=[f"variant 'a': {r_write('DROP')}"])))
    drop_ends = "CREATE TABLE #A (Id int);\nDROP TABLE #a;\nINSERT INTO #A (Id) SELECT 1;\n" + G1
    ev("582-a-drop-in-other-letter-case-ends-a-made-table", (
        dict(INPUT, original_sql=drop_original), one(drop_ends), out("ok", reasons=[f"variant 'a': {r_write('INSERT')}"])))
    # #582, field-2 review of PR 600, finding 1: U+00C4 is U+00E4 under SQL_Latin1_General_CP1_CI_AS, so a DROP of #\u00c4 ends a
    # made #\u00e4, and a fullwidth t is t. A name outside ASCII is never excused, also when the original writes it.
    accent_original = ORIGINAL + ";\nDROP TABLE #\u00c4"
    accent_drop = "CREATE TABLE #\u00e4 (Id int);\nDROP TABLE #\u00c4;\nINSERT INTO #\u00e4 (Id) SELECT 1;\n" + G1
    ev("582-a-drop-of-the-originals-temp-table-outside-ascii-is-refused", (
        dict(INPUT, original_sql=accent_original), one(accent_drop),
        out("ok", reasons=[f"variant 'a': {r_write('INSERT')}", f"variant 'a': {r_write('DROP')}",
                           f"variant 'a': {r_temp('U+00E4', 'U+00C4')}"])))
    wide_original = ORIGINAL + ";\nDROP TABLE #\uff54"
    wide_drop = "CREATE TABLE #t (Id int);\nDROP TABLE #\uff54;\nINSERT INTO #t (Id) SELECT 1;\n" + G1
    ev("582-a-drop-of-the-originals-fullwidth-temp-table-is-refused", (
        dict(INPUT, original_sql=wide_original), one(wide_drop),
        out("ok", reasons=[f"variant 'a': {r_write('DROP')}", f"variant 'a': {r_temp('U+FF54')}"])))
    # #582, field-2 review of PR 600, finding 2: the original writes #Posts with a capital, so a variant may keep #Posts and not #posts.
    posts_original = ORIGINAL + ";\nINSERT #Posts (Id) SELECT 1"
    keep_posts = ORIGINAL + " OPTION (RECOMPILE);\nINSERT #Posts (Id) SELECT 1"
    ev("582-a-variant-that-keeps-the-originals-insert-into-a-temp-table-with-a-capital-is-allowed", (
        dict(INPUT, original_sql=posts_original), one(keep_posts), out("ok", [v("a", keep_posts)])))
    lower_posts = ORIGINAL + " OPTION (RECOMPILE);\nINSERT #posts (Id) SELECT 1"
    ev("582-an-insert-into-the-originals-temp-table-in-other-letter-case-is-refused", (
        dict(INPUT, original_sql=posts_original), one(lower_posts), out("ok", reasons=[f"variant 'a': {r_write('INSERT')}"])))
    batch_insert = "INSERT INTO #variants (variant_id, variant_name, variant_sql) VALUES (9, N'x', N'SELECT 1');\n" + G1
    ev("a-variant-never-keeps-the-batchs-variants-table-that-the-original-writes", (
        dict(INPUT, original_sql=batch_insert), one(batch_insert + " OPTION (RECOMPILE)"),
        out("ok", reasons=[f"variant 'a': {r_write('INSERT')}", f"variant 'a': {r_batch('#variants')}"])))
    # #611: a variant that writes any #temp table that the harness holds while it runs a variant is refused, whatever the original
    # holds, in any letter case and for each way of writing it. The reason comes after the reasons of the rules before it, and it
    # names each table once. A read of the tables is no write.
    def harness_write(name, text, tables, *words, original=None):
        reasons = [r_write(w) for w in words] + [r_batch(*tables)]
        ev(name, refused(text, *reasons) if original is None else (
            dict(INPUT, original_sql=original), one(text), out("ok", reasons=[f"variant 'a': {r}" for r in reasons])))

    merge_using = " AS t USING (SELECT 1 AS a) AS s ON t.variant_id = s.a WHEN MATCHED THEN UPDATE SET variant_id = 0;"
    for slug, statement, words in (
            ("update", "UPDATE #variants SET variant_id = 0;", ("UPDATE",)),
            ("delete-from", "DELETE FROM #variants;", ("DELETE",)),
            ("delete", "DELETE #variants;", ("DELETE",)),
            ("truncate-table", "TRUNCATE TABLE #variants;", ("TRUNCATE",)),
            ("merge-into", "MERGE INTO #variants" + merge_using, ("UPDATE", "MERGE")),
            ("merge", "MERGE #variants" + merge_using, ("UPDATE", "MERGE")),
            ("insert-into", "INSERT INTO #variants (variant_id, variant_name, variant_sql) VALUES (9, N'x', N'SELECT 1');", ("INSERT",)),
            ("insert", "INSERT #variants (variant_id) SELECT 1;", ("INSERT",)),
            ("drop-table", "DROP TABLE #variants;", ("DROP",)),
            ("select-into", "SELECT 1 AS variant_id INTO #variants;", ()),
            ("create-table", "CREATE TABLE #variants (variant_id int);", ()),
            ("create-index", "CREATE INDEX ix ON #variants (variant_id);", ("CREATE",)),
            ("alter-table", "ALTER TABLE #variants ADD note int;", ("ALTER",)),
    ):
        harness_write(f"611-{slug}-of-the-batchs-variants-table-is-refused", G1 + ";\n" + statement, ("#variants",), *words)
    # field-2's probe Q9, as written: the INTO of an OUTPUT clause, with no write word in the original.
    harness_write("611-an-output-into-the-batchs-variants-table-is-refused", (
        "CREATE TABLE #t (i int);\nINSERT INTO #t (i) OUTPUT 9, N'x', N'SELECT 9 AS Id;' INTO #variants "
        "(variant_id, variant_name, variant_sql) SELECT 1;"), ("#variants",))
    # field-1's finding: the original holds the same word for a #temp table of its own, so the word check lets the variant through.
    for word, own, statement in (
            ("update", "UPDATE #t SET a = 1", "UPDATE #variants SET variant_id = 0;"),
            ("delete", "DELETE FROM #t", "DELETE FROM #variants;"),
            ("truncate", "TRUNCATE TABLE #t", "TRUNCATE TABLE #variants;"),
    ):
        harness_write(f"611-{word}-of-the-batchs-variants-table-is-refused-when-the-original-holds-the-word", G1 + ";\n" + statement,
                      ("#variants",), original=ORIGINAL + ";\n" + own)
    harness_write("611-a-write-that-the-original-holds-too-is-refused", G1 + ";\nUPDATE #variants SET variant_id = 0;", ("#variants",),
                  original=ORIGINAL + ";\nUPDATE #variants SET variant_id = 0")
    # The name in other spellings, for UPDATE.
    for slug, statement in (
            ("lower-case", "update #variants set variant_id = 0;"),
            ("other-letter-case", "UPDATE #VARIANTS SET variant_id = 0;"),
            ("brackets", "UPDATE [#variants] SET variant_id = 0;"),
            ("double-quotes", 'UPDATE "#variants" SET variant_id = 0;'),
            ("brackets-with-no-white-space", "UPDATE[#variants] SET variant_id = 0;"),
            ("a-block-comment", "UPDATE /* the harness */ #variants SET variant_id = 0;"),
            ("a-line-comment", "UPDATE -- the harness\n#variants SET variant_id = 0;"),
            ("top", "UPDATE TOP (1) #variants SET variant_id = 0;"),
    ):
        harness_write(f"611-an-update-of-the-batchs-variants-table-with-{slug}-is-refused", G1 + ";\n" + statement, ("#variants",),
                      "UPDATE")
    harness_write("611-an-update-of-the-batchs-variants-table-under-exec-is-refused", G1 + ";\nEXEC (N'UPDATE #variants SET variant_id = 0');",
                  ("#variants",), "UPDATE", "EXEC")
    harness_write("611-a-write-of-two-batch-tables-names-both-in-order", G1 + ";\nDELETE FROM #timings;\nDELETE FROM #variants;",
                  ("#variants", "#timings"), "DELETE")
    harness_write("611-a-drop-table-list-with-the-batchs-timings-table-is-refused", "CREATE TABLE #a (Id int);\nDROP TABLE #a, #timings;\n" + G1,
                  ("#timings",), "DROP")
    # The other tables of the harness, one write each, and an UPDATE beside an original that holds an UPDATE of a #temp table of its own.
    for table, statement, words in (
            ("#results", "INSERT INTO #results (Id) SELECT 1;", ("INSERT",)),
            ("#original_results", "DELETE FROM #original_results;", ("DELETE",)),
            ("#variant_results", "TRUNCATE TABLE #variant_results;", ("TRUNCATE",)),
            ("#timings", "UPDATE #timings SET cpu_ms = 0;", ("UPDATE",)),
            ("#fix_test_checks", "SELECT 1 AS Id INTO #fix_test_checks;", ()),
            ("#fix_test_objects", "DROP TABLE #fix_test_objects;", ("DROP",)),
    ):
        slug = table[1:].replace("_", "-")
        harness_write(f"611-a-write-to-{slug}-is-refused", G1 + ";\n" + statement, (table,), *words)
        harness_write(f"611-an-update-of-{slug}-is-refused-when-the-original-holds-an-update", G1 + f";\nUPDATE {table} SET a = 0;", (table,),
                      original=ORIGINAL + ";\nUPDATE #t SET a = 1")
        # A read passes only when the original names the table too (the decision on PR 625), and is refused when it does not.
        read = f"SELECT x.Id FROM {table} AS x ORDER BY x.Id"
        ev(f"611-a-read-of-{slug}-that-the-original-names-is-allowed", (
            dict(INPUT, original_sql=f"SELECT x.Id FROM {table} AS x"), one(read), out("ok", [v("a", read)])))
        ev(f"611-a-read-of-{slug}-that-the-original-does-not-name-is-refused", refused(read, r_read(table)))
    ev("611-a-read-of-the-batchs-variants-table-in-a-join-is-allowed-when-the-original-names-it", (
        dict(INPUT, original_sql="SELECT p.Id FROM dbo.Posts AS p JOIN #variants AS v ON v.variant_id = p.Id ORDER BY p.Id"),
        one("SELECT p.Id FROM dbo.Posts AS p JOIN #variants AS v ON v.variant_id = p.Id"),
        out("ok", [v("a", "SELECT p.Id FROM dbo.Posts AS p JOIN #variants AS v ON v.variant_id = p.Id")])))
    ev("611-a-read-of-a-bracketed-batch-table-is-allowed-when-the-original-names-it-in-other-spelling", (
        dict(INPUT, original_sql="SELECT x.Id FROM #Variants AS x"), one("SELECT x.Id FROM [#variants] AS x ORDER BY x.Id"),
        out("ok", [v("a", "SELECT x.Id FROM [#variants] AS x ORDER BY x.Id")])))
    ev("611-a-read-of-a-bracketed-batch-table-that-the-original-does-not-name-is-refused", refused(
        "SELECT x.Id FROM [#variants] AS x ORDER BY x.Id", r_read("#variants")))
    ev("611-a-select-into-another-temp-table-from-a-batch-table-is-allowed-when-the-original-names-it", (
        dict(INPUT, original_sql="SELECT x.Id FROM #variants AS x"), one("SELECT x.Id INTO #posts FROM #variants AS x;"),
        out("ok", [v("a", "SELECT x.Id INTO #posts FROM #variants AS x;")])))
    # The original names #results only, so a read of #results passes and a read of #timings beside it is refused alone.
    two_reads = "SELECT x.Id FROM #results AS x JOIN #timings AS t ON t.Id = x.Id"
    ev("611-a-read-of-a-batch-table-that-the-original-does-not-name-is-refused-beside-one-that-it-names", (
        dict(INPUT, original_sql="SELECT x.Id FROM #results AS x"), one(two_reads),
        out("ok", reasons=[f"variant 'a': {r_read('#timings')}"])))
    ev("611-a-read-of-two-batch-tables-that-the-original-does-not-name-names-both-in-order", refused(
        "SELECT x.Id FROM #timings AS t JOIN #variants AS x ON x.Id = t.Id", r_read("#variants", "#timings")))
    over_read = "SELECT x.Id FROM #timings AS x WHERE x.Id = 1 AND x.Id = 2 AND x.Id = 3 AND x.Id = 4"
    ev("611-a-text-over-the-limit-that-reads-a-batch-table-gets-the-length-reason-alone", refused(
        over_read, f"the text has {len(over_read)} characters, the limit is 60"), limits=with_limits(max_variant_chars=60))
    # #384: the fix test runs sp_CompareQueryVariants, which keeps every table of its own under the #cqv_ prefix, so every #temp name
    # with that prefix is the harness's: a read of one is refused when the original does not name it, and a write is refused always.
    cqv_union = ("SELECT p.Id FROM dbo.Posts AS p WHERE 1 = 0 UNION ALL SELECT o.c1 FROM #cqv_original_results AS o")
    ev("384-a-read-of-the-cqv-original-results-table-in-a-union-all-is-refused", refused(cqv_union, r_read("#cqv_original_results")))
    ev("384-a-plain-read-of-the-cqv-variant-results-table-is-refused", refused(
        "SELECT o.c1 FROM #cqv_variant_results AS o", r_read("#cqv_variant_results")))
    ev("384-a-read-in-brackets-and-capitals-of-the-cqv-original-results-table-is-refused", refused(
        "SELECT o.c1 FROM [#CQV_ORIGINAL_RESULTS] AS o", r_read("#cqv_original_results")))
    ev("384-a-read-of-a-cqv-name-that-the-procedure-does-not-name-is-refused", refused(
        "SELECT o.c1 FROM #cqv_other AS o", r_read("#cqv_other")))
    ev("384-a-read-of-a-cqv-name-in-capitals-that-the-procedure-does-not-name-is-refused", refused(
        "SELECT o.c1 FROM #CQV_Other AS o", r_read("#cqv_other")))
    ev("384-a-read-of-a-cqv-name-that-the-procedure-does-not-name-follows-the-named-ones", refused(
        "SELECT o.c1 FROM #cqv_other AS o JOIN #cqv_timings AS t ON t.c1 = o.c1", r_read("#cqv_timings", "#cqv_other")))
    ev("384-a-read-of-a-cqv-table-that-the-original-names-is-allowed", (
        dict(INPUT, original_sql="SELECT o.c1 FROM #cqv_other AS o"), one("SELECT o.c1 FROM #cqv_other AS o ORDER BY o.c1"),
        out("ok", [v("a", "SELECT o.c1 FROM #cqv_other AS o ORDER BY o.c1")])))
    for slug, statement, table, words in (
            ("delete", "DELETE FROM #cqv_original_results;", "#cqv_original_results", ("DELETE",)),
            ("update", "UPDATE #cqv_variant_results SET c1 = 0;", "#cqv_variant_results", ("UPDATE",)),
            ("insert-into", "INSERT INTO #cqv_results (c1) SELECT 1;", "#cqv_results", ("INSERT",)),
            ("drop-table", "DROP TABLE #cqv_timings;", "#cqv_timings", ("DROP",)),
            ("delete-of-an-unlisted-name", "DELETE FROM #cqv_other;", "#cqv_other", ("DELETE",)),
            ("update-of-an-unlisted-name-in-capitals", "UPDATE [#CQV_OTHER] SET c1 = 0;", "#cqv_other", ("UPDATE",)),
            ("drop-table-of-an-unlisted-name", "DROP TABLE #cqv_other;", "#cqv_other", ("DROP",)),
    ):
        harness_write(f"384-a-{slug}-of-a-cqv-table-is-refused", G1 + ";\n" + statement, (table,), *words)
    harness_write("384-an-update-of-a-cqv-table-is-refused-when-the-original-holds-the-word", G1 + ";\nUPDATE #cqv_variant_results SET c1 = 0;",
                  ("#cqv_variant_results",), original=ORIGINAL + ";\nUPDATE #t SET a = 1")
    ev("384-an-insert-into-a-cqv-table-in-brackets-and-capitals-is-refused", refused(
        G1 + ";\nINSERT INTO [#CQV_ORIGINAL_TYPES] (c1) SELECT 1;", r_write("INSERT"), R_INTO, r_batch("#cqv_original_types")))
    ev("384-an-insert-into-a-cqv-table-made-in-capitals-is-refused", refused(
        "CREATE TABLE #CQV_OTHER (c1 int);\nINSERT INTO #CQV_OTHER (c1) SELECT 1;\n" + G1, r_write("INSERT"), r_batch("#cqv_other")))
    ev("384-a-drop-table-of-a-cqv-table-made-in-capitals-is-refused", refused(
        "CREATE TABLE #CQV_OTHER (c1 int);\nDROP TABLE #CQV_OTHER;\n" + G1, r_write("DROP"), r_batch("#cqv_other")))
    for slug, name in (("cqvx-results", "#cqvx_results"), ("my-cqv-results", "#my_cqv_results"), ("cqv-with-no-underscore", "#cqv"),
                       ("a-global-temp-table-cqv-results", "##cqv_results")):
        if slug == "a-global-temp-table-cqv-results":
            # Pinned with the reason of rule 30: the original names no ##cqv_results, and a name that is no batch table gets no other reason.
            ev(f"384-a-read-of-a-name-that-only-looks-like-a-cqv-table-is-allowed-{slug}", refused(
                f"SELECT o.c1 FROM {name} AS o", r_object(name), R_NONE))
        else:
            ev(f"384-a-read-of-a-name-that-only-looks-like-a-cqv-table-is-allowed-{slug}", accepted(f"SELECT o.c1 FROM {name} AS o"))
    ev("611-an-update-of-a-name-that-starts-with-a-batch-name-is-no-batch-write", refused(
        G1 + ";\nUPDATE #variants2 SET a = 1;", r_write("UPDATE")))
    ev("611-an-update-of-a-global-temp-table-named-like-a-batch-table-is-no-batch-write", refused(
        G1 + ";\nUPDATE ##variants SET a = 1;", r_write("UPDATE")))
    ev("611-a-name-with-a-mark-after-a-batch-name-is-left-to-rule-25", refused(
        G1 + ";\nUPDATE #variants" + COMBINING_ACUTE + " SET a = 1;", r_write("UPDATE"), r_temp("U+0301")))
    ev("611-a-name-with-a-mark-after-a-longer-name-is-no-batch-name", refused(
        G1 + ";\nUPDATE #timingsx" + COMBINING_ACUTE + " SET a = 1;", r_write("UPDATE"), r_temp("U+0301")))
    over_batch = "UPDATE #variants SET variant_id = 0 WHERE variant_id = 1 AND variant_id = 2"
    ev("611-a-text-over-the-limit-that-writes-a-batch-table-gets-the-length-reason-alone", refused(
        over_batch, f"the text has {len(over_batch)} characters, the limit is 60"), limits=with_limits(max_variant_chars=60))
    # PR 625, round 1: a write that names its table anywhere but right after the keyword (field-1 finding 1, field-2 findings 1 to 3).
    # Each statement runs twice: beside the plain original, where the word check gives its own reasons, and beside an original that
    # holds the same write word for a #temp table of its own, where the word check passes it and only rule 27 refuses it.
    own_update = ORIGINAL + ";\nUPDATE #t SET a = 1"
    own_delete = ORIGINAL + ";\nDELETE FROM #t"
    own_truncate = ORIGINAL + ";\nTRUNCATE TABLE #t"
    own_merge = ORIGINAL + ";\nMERGE #t AS t USING (SELECT 1 AS a) AS s ON t.a = s.a WHEN MATCHED THEN UPDATE SET a = 0"
    own_insert = ORIGINAL + ";\nINSERT INTO #t (a) SELECT 1"
    own_statistics = ORIGINAL + ";\nCREATE STATISTICS s ON #t (a)"
    merge_cte = " MERGE c AS t USING (SELECT 1 AS a) AS s ON t.i = s.a WHEN MATCHED THEN UPDATE SET i = 0;"
    for slug, statement, words, own in (
            ("an-update-through-an-alias", "UPDATE t SET i = 0 FROM #timings AS t;", ("UPDATE",), own_update),
            ("an-update-through-an-alias-with-no-as", "UPDATE t SET i = 0 FROM #timings t;", ("UPDATE",), own_update),
            ("an-update-through-an-alias-in-a-join", "UPDATE t SET i = 0 FROM dbo.Posts AS p JOIN #timings AS t ON t.i = p.Id;",
             ("UPDATE",), own_update),
            ("a-delete-through-an-alias", "DELETE t FROM #timings AS t;", ("DELETE",), own_delete),
            ("a-delete-from-through-an-alias", "DELETE FROM t FROM #timings AS t;", ("DELETE",), own_delete),
            ("an-update-through-a-cte", "WITH c AS (SELECT * FROM #timings) UPDATE c SET i = 0;", ("UPDATE",), own_update),
            ("a-delete-through-a-cte", "WITH c AS (SELECT * FROM #timings) DELETE FROM c;", ("DELETE",), own_delete),
            ("a-merge-through-a-cte", "WITH c AS (SELECT * FROM #timings)" + merge_cte, ("UPDATE", "MERGE"), own_merge),
            ("an-insert-through-a-cte", "WITH c AS (SELECT * FROM #timings) INSERT c (i) SELECT 1;", ("INSERT",), own_insert),
            ("an-alias-update-under-exec", "EXEC (N'UPDATE t SET i = 0 FROM #timings AS t');", ("UPDATE", "EXEC"), None),
            ("an-alias-update-under-sp-executesql", "EXEC sys.sp_executesql N'UPDATE t SET i = 0 FROM #timings AS t';",
             ("UPDATE", "EXEC"), None),
            ("an-update-with-a-database-in-front", "UPDATE tempdb..#timings SET i = 0;", ("UPDATE",), own_update),
            ("an-update-with-a-database-and-a-schema-in-front", "UPDATE tempdb.dbo.#timings SET i = 0;", ("UPDATE",), own_update),
            ("a-delete-with-a-database-in-front", "DELETE FROM tempdb..#timings;", ("DELETE",), own_delete),
            ("a-truncate-with-a-database-in-front", "TRUNCATE TABLE tempdb..#timings;", ("TRUNCATE",), own_truncate),
            ("a-merge-with-a-database-in-front",
             "MERGE tempdb..#timings AS t USING (SELECT 1 AS a) AS s ON t.i = s.a WHEN MATCHED THEN UPDATE SET i = 0;",
             ("UPDATE", "MERGE"), own_merge),
            ("an-insert-with-a-database-in-front", "INSERT tempdb..#timings (i) SELECT 1;", ("INSERT",), own_insert),
            ("a-drop-with-a-database-in-front", "DROP TABLE tempdb..#timings;", ("DROP",), None),
            ("an-alter-with-a-database-in-front", "ALTER TABLE tempdb..#timings ADD note int;", ("ALTER",), None),
            ("an-update-with-a-space-at-the-end-of-a-bracketed-name", "UPDATE [#timings ] SET i = 0;", ("UPDATE",), own_update),
            ("a-delete-with-a-space-at-the-end-of-a-bracketed-name", "DELETE FROM [#timings ];", ("DELETE",), own_delete),
            ("an-update-with-top-and-two-brackets", "UPDATE TOP ((1)) #timings SET i = 0;", ("UPDATE",), own_update),
            ("an-update-with-top-and-a-call", "UPDATE TOP (CONVERT(int, 1)) #timings SET i = 0;", ("UPDATE",), own_update),
            ("an-update-with-top-and-a-subquery", "UPDATE TOP ((SELECT 1)) #timings SET i = 0;", ("UPDATE",), own_update),
            ("a-delete-with-top-and-two-brackets", "DELETE TOP ((1)) FROM #timings;", ("DELETE",), own_delete),
            ("a-create-statistics-on-the-table", "CREATE STATISTICS s2 ON #timings (i);", ("CREATE",), own_statistics),
            ("an-update-statistics-of-the-table", "UPDATE STATISTICS #timings;", ("UPDATE",), own_update),
    ):
        harness_write(f"611-{slug}-of-the-batchs-timings-table-is-refused", G1 + ";\n" + statement, ("#timings",), *words)
        if own is not None:
            # An INSERT whose target is not a #temp name keeps its reason of rule 6 even when the original holds an INSERT: the
            # exception of the word check reads INSERT [INTO] #name only.
            harness_write(f"611-{slug}-of-the-batchs-timings-table-is-refused-when-the-original-holds-the-word", G1 + ";\n" + statement,
                          ("#timings",), *(words if own is own_insert else ()), original=own)
    # Round 1, field-2 Low 4 and field-1 Lows 2 and 3.
    harness_write("611-a-delete-top-percent-of-the-batchs-variants-table-is-refused", G1 + ";\nDELETE TOP (50) PERCENT FROM #variants;",
                  ("#variants",), "DELETE")
    harness_write("611-a-drop-table-if-exists-of-the-batchs-variants-table-is-refused", G1 + ";\nDROP TABLE IF EXISTS #variants;",
                  ("#variants",), "DROP")
    # Rule 27 comes after rule 26: a form feed in a comment is rule 26's reason, and the write of #variants is rule 27's.
    ev("611-a-write-of-the-batchs-variants-table-with-a-form-feed-in-a-comment-gets-rule-26-before-rule-27", refused(
        G1 + ";\nUPDATE #variants SET variant_id = 0; /* \x0c */", r_write("UPDATE"), r_sql_control("U+000C"), r_batch("#variants")))
    ev("611-a-read-of-a-bracketed-batch-table-with-a-space-at-the-end-that-the-original-does-not-name-is-refused", refused(
        "SELECT x.Id FROM [#timings ] AS x ORDER BY x.Id", r_read("#timings")))
    ev("611-a-read-of-a-batch-table-with-a-database-in-front-that-the-original-does-not-name-is-refused", refused(
        "SELECT x.Id FROM tempdb..#timings AS x ORDER BY x.Id", r_read("#timings")))
    # PR 625, round 2. A harness name anywhere in the text counts as naming the table, so a column alias spelled like one is refused
    # as a read when the original does not name it (field-1 Low 2). A false refusal of a made-up input is the safe side, and an
    # exemption for an alias would be a new way past the rule.
    ev("611-a-column-alias-spelled-like-a-batch-table-is-refused-as-a-read-when-the-original-does-not-name-it", refused(
        "SELECT p.Id AS [#variants] FROM dbo.Posts AS p ORDER BY p.Id", r_read("#variants")))
    # Round 2, field-2 Low 1: the three parts of the read rule that no case reached. A name in a quoted part under EXEC is read for
    # the variant and for the original, in the same way, and the write reason comes before the read reason.
    exec_reads_none = dict(INPUT, original_sql="EXEC (N'SELECT 1 AS a');")
    ev("611-a-read-of-a-batch-table-under-exec-that-the-original-does-not-name-is-refused", (
        exec_reads_none, one("EXEC (N'SELECT x.Id FROM #original_results AS x');"),
        out("ok", reasons=[f"variant 'a': {r_read('#original_results')}"])))
    sp_reads_none = dict(INPUT, original_sql="EXEC sys.sp_executesql N'SELECT 1 AS a';")
    ev("611-a-read-of-a-batch-table-under-sp-executesql-that-the-original-does-not-name-is-refused", (
        sp_reads_none, one("EXEC sys.sp_executesql N'SELECT x.Id FROM #original_results AS x';"),
        out("ok", reasons=[f"variant 'a': {r_read('#original_results')}"])))
    ev("611-a-read-of-a-batch-table-under-exec-is-allowed-when-the-original-names-it-under-exec", (
        dict(INPUT, original_sql="EXEC (N'SELECT x.Id FROM #original_results AS x');"),
        one("EXEC (N'SELECT x.Id FROM #original_results AS x ORDER BY x.Id');"),
        out("ok", [v("a", "EXEC (N'SELECT x.Id FROM #original_results AS x ORDER BY x.Id');")])))
    ev("611-a-text-that-writes-one-batch-table-and-reads-another-gets-the-write-reason-before-the-read-reason", refused(
        "SELECT x.Id INTO #variants FROM #timings AS x;", r_batch("#variants"), r_read("#timings")))
    # #493, field-2 review of PR 575, Low 4: a write inside a quoted part under EXEC passes only for a table that the same part made
    # earlier or that the text made before the EXEC. A make later in the text, or in an earlier part, is no make for it.
    two_exec = dict(INPUT, original_sql="EXEC ('SELECT 1'); EXEC ('SELECT 2')")

    def under_exec(sql, *reasons):
        return (two_exec, one(sql), out("ok", reasons=[f"variant 'a': {r_write(r)}" for r in reasons]))

    ev("an-insert-under-exec-is-refused-for-a-table-the-text-makes-after-the-exec", under_exec(
        "EXEC ('INSERT INTO #t (Id) SELECT 1'); SELECT p.Id INTO #t FROM dbo.Posts AS p;", "INSERT"))
    ev("a-drop-under-exec-is-refused-for-a-table-the-text-makes-after-the-exec", under_exec(
        "EXEC ('DROP TABLE #t'); SELECT p.Id INTO #t FROM dbo.Posts AS p;", "DROP"))
    ev("an-insert-under-exec-is-refused-for-a-table-an-earlier-exec-made", under_exec(
        "EXEC ('SELECT 1 AS a INTO #t'); EXEC ('INSERT INTO #t (a) SELECT 1')", "INSERT"))
    ev("an-insert-and-a-drop-under-exec-are-allowed-for-a-table-the-same-part-made", (
        two_exec, one("EXEC ('SELECT 1 AS a INTO #t; INSERT INTO #t (a) SELECT 2; DROP TABLE #t')"),
        out("ok", [v("a", "EXEC ('SELECT 1 AS a INTO #t; INSERT INTO #t (a) SELECT 2; DROP TABLE #t')")])))
    made_first = "SELECT p.Id INTO #t FROM dbo.Posts AS p; EXEC ('INSERT INTO #t (Id) SELECT 1; DROP TABLE #t')"
    ev("an-insert-and-a-drop-under-exec-are-allowed-for-a-table-the-text-made-before-the-exec", (
        two_exec, one(made_first), out("ok", [v("a", made_first)])))
    # #493, field-2 review of PR 575, Low 5: the prompt says INSERT and DROP TABLE of a #temp table come only after the batch made it.
    ev("drop-table-if-exists-before-the-create-table-of-the-same-temp-table-is-refused", refused(
        "DROP TABLE IF EXISTS #t;\nCREATE TABLE #t (Id int);\nINSERT INTO #t (Id) SELECT 1;\nDROP TABLE #t;\n" + G1, r_write("DROP")))
    ev("a-bulk-insert-after-a-select-is-refused", refused(
        "SELECT 1 AS x;\nBULK INSERT dbo.Posts FROM 'x.csv';\n" + ORIGINAL, r_write("INSERT"), r_write("BULK")))
    ev("a-bulk-insert-first-reaches-only-the-write-rules", refused(
        "BULK INSERT dbo.Posts FROM 'x.csv';\n" + G1, r_write("INSERT"), r_write("BULK")))
    ev("a-go-in-front-of-a-statement-on-one-line-is-refused", refused("GO; " + ORIGINAL, R_FIRST))
    ev("enable-first-with-no-trigger-is-refused", refused("ENABLE foo;\n" + ORIGINAL, R_FIRST, R_PARTFIRST))
    ev("enable-trigger-first-reaches-only-the-write-rule", refused(
        "ENABLE TRIGGER ALL ON dbo.Posts;\n" + G1, r_write("ENABLE TRIGGER")))
    join_users = nolock_sql.replace("WHERE", "JOIN dbo.Users AS u WITH (NOLOCK) ON u.Id = p.OwnerUserId WHERE")
    ev("a-lock-word-on-another-table-than-the-originals-is-allowed", (
        dict(INPUT, original_sql=nolock_sql), one(join_users), out("ok", [v("a", join_users)])))

    # A variant name that is not ASCII can look like a name that it is not: a Cyrillic o in original, or a full-width name.
    cyrillic, full_width = "original".replace("o", chr(0x43e)), "".join(map(chr, (0xff4f, 0xff52, 0xff49, 0xff47, 0xff49, 0xff4e, 0xff41, 0xff4c)))
    for label, name in (("a-cyrillic-letter", cyrillic), ("a-full-width-name", full_width), ("an-accented-letter", "caf" + E_ACUTE)):
        ev(f"a-variant-name-with-{label}-is-refused", (
            INPUT, ran({"variants": [v(name, G1)]}), out("ok", reasons=[f"variant {name!r}: {R_ASCII}"])))
    ev("a-name-of-ascii-and-non-ascii-white-space-at-the-ends-is-allowed", (
        INPUT, ran({"variants": [v("\u00a0cte\u00a0", G1)]}), out("ok", [v("\u00a0cte\u00a0", G1)])))

    # Cases that field-2 gave for planted defects that no case caught (#43, field-2 full review of PR 44).
    ev("a-block-comment-between-two-words-is-a-space", refused("DELETE/**/FROM dbo.Posts;\n" + G1, r_write("DELETE")))
    ev("quoted-text-right-before-a-word-keeps-the-word-apart", refused(
        ORIGINAL.replace(" FROM", ", x = N'a'INTO dbo.Copy FROM"), R_INTO))
    ev("a-bracketed-name-right-before-a-word-keeps-the-word-apart", refused(
        ORIGINAL.replace(" FROM", " AS[x]INTO dbo.Copy FROM"), R_INTO))
    ev("a-name-that-ends-in-a-lock-word-is-allowed", accepted(ORIGINAL.replace("p.Id", "p.Id AS x_nolock", 1)))
    ev("a-name-that-ends-in-a-write-word-is-allowed", accepted(ORIGINAL.replace("p.Id", "p.Id AS last_update", 1)))
    ev("a-lock-word-in-a-comment-of-the-original-is-not-held", (
        dict(INPUT, original_sql=ORIGINAL + " -- not NOLOCK"), one(nolock_sql),
        out("ok", reasons=[f"variant 'a': {r_lock('NOLOCK')}"])))
    ev("a-temp-table-later-does-not-excuse-an-earlier-create", refused(
        "CREATE TABLE dbo.Copy (Id int);\nCREATE TABLE #t (Id int);\n" + G1, r_write("CREATE")))
    ev("into-in-a-comment-is-allowed", accepted(G4 + " -- not INTO dbo.Copy"))
    ev("select-into-a-bracketed-name-with-no-space-is-refused", refused(
        ORIGINAL.replace(" FROM", " INTO[dbo].[Copy] FROM"), R_INTO))
    ev("the-original-with-a-semicolon-and-a-line-break-at-the-end", refused(ORIGINAL + ";\n", R_SAME))
    ev("a-lock-word-in-quoted-text-of-the-original-is-not-held", (
        dict(INPUT, original_sql=ORIGINAL.replace("22656", "22656 AND p.Title <> N'NOLOCK'")),
        one(nolock_sql.replace("22656", "22656 AND p.Title <> N'NOLOCK'")),
        out("ok", reasons=[f"variant 'a': {r_lock('NOLOCK')}"])))
    ev("a-merge-into-a-table-whose-name-starts-with-join-is-refused", refused(
        "MERGE JoinRequests AS t USING (SELECT 1 AS Id) AS s ON t.Id = s.Id WHEN MATCHED THEN DELETE;",
        r_write("DELETE"), r_write("MERGE")))
    ev("sp-executesql-with-into-in-the-quoted-sql-is-refused", (
        sp_original, one(sp_call(sp_text.replace(" FROM", " INTO dbo.Copy FROM"))),
        out("ok", reasons=[f"variant 'a': {R_INTO}"])))
    ev("a-name-that-starts-with-exec-reads-no-quoted-text", accepted(
        ORIGINAL.replace("p.Id", "p.Id AS exec_count", 1).replace("22656", "22656 AND p.Title <> N'NOLOCK'")))
    ev("the-first-word-of-an-original-with-a-comment-in-front-is-allowed", (
        dict(INPUT, original_sql="/* c */ dbo.GetPosts @OwnerUserId = 22656"), one("dbo.GetPosts @OwnerUserId = 22657"),
        out("ok", [v("a", "dbo.GetPosts @OwnerUserId = 22657")])))

    # A comment that ends in a dot, and a procedure called with no EXEC (#43, field-2 review of PR 44, round 3).
    ev("a-comment-that-ends-in-a-dot-hides-no-double-quoted-sql", variant_of(
        qi_off + 'EXEC (--.\n"' + nolock_sql + '")', r_lock("NOLOCK")))
    bare_sp = dict(INPUT, original_sql="sp_executesql N'" + ORIGINAL + "'")
    ev("a-bare-bracketed-sp-executesql-reads-its-quoted-sql", (
        bare_sp, one("[sp_executesql] N'" + nolock_sql + "'"), out("ok", reasons=[f"variant 'a': {r_lock('NOLOCK')}"])))
    ev("a-bare-bracketed-sp-executesql-with-a-delete-is-refused", (
        bare_sp, one("[sp_executesql] N'DELETE FROM dbo.Posts; " + ORIGINAL + "'"),
        out("ok", reasons=[f"variant 'a': {r_write('DELETE')}"])))
    ev("a-bare-call-of-another-text-procedure-reads-its-text", (
        dict(INPUT, original_sql="sp_MSforeachtable N'" + ORIGINAL + "'"), one("sp_MSforeachtable N'" + nolock_sql + "'"),
        out("ok", reasons=[f"variant 'a': {r_lock('NOLOCK')}"])))
    ev("a-bare-bracketed-sp-executesql-with-other-sql-is-allowed", (
        bare_sp, one("[sp_executesql] N'" + G1 + "'"), out("ok", [v("a", "[sp_executesql] N'" + G1 + "'")])))
    ev("a-bracketed-sp-executesql-after-a-statement-reads-its-quoted-sql", refused(
        "SELECT 1 AS x; [sp_executesql] N'" + nolock_sql + "'", r_lock("NOLOCK")))

    # Two gaps of the last review of PR 44 (#62, field-1 review of PR 44, round 6). A bracketed or double-quoted
    # sp_executesql with no EXEC runs its quoted SQL, and a procedure that is named first in that SQL is rule 10's reason.
    # EXEC @name is read with a comment between the two as the call that it is.
    dirtree_sql = "master.sys.xp_dirtree N''/tmp'', 1, 1"
    ev("a-bracketed-sp-executesql-with-a-procedure-first-in-its-quoted-sql-is-refused", (
        bare_sp, one("[sp_executesql] N'" + dirtree_sql + "'"), out("ok", reasons=[f"variant 'a': {R_PARTFIRST}"])))
    ev("a-double-quoted-sp-executesql-with-a-procedure-first-in-its-quoted-sql-is-refused", (
        bare_sp, one('"sp_executesql" N\'' + dirtree_sql + "'"), out("ok", reasons=[f"variant 'a': {R_PARTFIRST}"])))
    exec_p = "DECLARE @p sysname = N'dbo.GetPosts'; "
    for label, gap in (("a-block-comment", "/*.*/"), ("a-line-comment-and-a-line-break", "--.\n")):
        ev(f"exec-of-a-variable-with-{label}-before-the-name-is-refused", (
            dict(INPUT, original_sql=exec_p + "EXEC @p;"), one(exec_p + "EXEC" + gap + "@p @i = 2;"),
            out("ok", reasons=[f"variant 'a': {R_VARPROC}"])))

    # #71. A + after double-quoted text under EXEC is a join, as one after single-quoted text is.
    ev("a-plus-after-double-quoted-text-is-a-join", (
        ex_var, one(qi_off + 'EXEC ("SELECT 1 " + @s)'), out("ok", reasons=[f"variant 'a': {R_VAR}", f"variant 'a': {R_PLUS}"])))

    # #71. NEXT VALUE FOR moves a sequence, and a rollback does not move it back.
    ev("next-value-for-with-a-line-break-and-lower-case-is-refused", refused(
        "select next\n value  for dbo.Seq AS n, p.Id FROM dbo.Posts AS p", r_write("NEXT VALUE FOR")))
    ev("next-value-for-that-the-original-holds-stays", (
        dict(INPUT, original_sql="SELECT NEXT VALUE FOR dbo.Seq AS n, 1 AS x"), one("SELECT NEXT VALUE FOR dbo.Seq AS n"),
        out("ok", [v("a", "SELECT NEXT VALUE FOR dbo.Seq AS n")])))
    ev("fetch-next-is-not-next-value-for", accepted(ORIGINAL + " OFFSET 0 ROWS FETCH NEXT 5 ROWS ONLY"))
    # field-1 review of PR 90, finding 2: a variant names only the sequences that the original names. The count is not
    # compared, because NEXT VALUE FOR runs once for each row.
    seq_in = dict(INPUT, original_sql="SELECT NEXT VALUE FOR dbo.Seq AS n, 1 AS x")
    R_SEQ = ("the text holds NEXT VALUE FOR a sequence that the original does not name, which moves a sequence that "
             "the original does not move")
    ev("next-value-for-another-sequence-is-refused", (
        seq_in, one("SELECT NEXT VALUE FOR dbo.Other AS n"), out("ok", reasons=[f"variant 'a': {R_SEQ}"])))
    ev("next-value-for-the-original-sequence-and-another-is-refused", (
        seq_in, one("SELECT NEXT VALUE FOR dbo.Seq AS n, NEXT VALUE FOR dbo.Other AS m"),
        out("ok", reasons=[f"variant 'a': {R_SEQ}"])))
    ev("next-value-for-the-same-sequence-twice-is-allowed", (
        seq_in, one("SELECT NEXT VALUE FOR dbo.Seq AS n, NEXT VALUE FOR dbo.Seq AS m"),
        out("ok", [v("a", "SELECT NEXT VALUE FOR dbo.Seq AS n, NEXT VALUE FOR dbo.Seq AS m")])))
    ev("next-value-for-the-same-sequence-in-brackets-and-other-case-is-allowed", (
        seq_in, one("select next value for [DBO] . [seq] over (order by 1) AS n"),
        out("ok", [v("a", "select next value for [DBO] . [seq] over (order by 1) AS n")])))
    ev("next-value-for-another-sequence-in-sp-executesql-is-refused", (
        dict(INPUT, original_sql=sp_one.replace("SELECT", "SELECT NEXT VALUE FOR dbo.Seq AS n,")),
        one(sp_one.replace("SELECT", "SELECT NEXT VALUE FOR dbo.Other AS n,")), out("ok", reasons=[f"variant 'a': {R_SEQ}"])))
    ev("next-value-for-fewer-sequences-than-the-original-is-allowed", (
        dict(INPUT, original_sql="SELECT NEXT VALUE FOR dbo.Seq AS n, NEXT VALUE FOR dbo.Seq2 AS m"),
        one("SELECT NEXT VALUE FOR dbo.Seq AS n"), out("ok", [v("a", "SELECT NEXT VALUE FOR dbo.Seq AS n")])))
    ev("next-value-for-another-sequence-with-a-line-break-is-refused", (
        seq_in, one("SELECT NEXT\n VALUE  FOR dbo.Other AS n"), out("ok", reasons=[f"variant 'a': {R_SEQ}"])))
    ev("next-value-for-with-no-sequence-name-is-refused", (
        seq_in, one("SELECT NEXT VALUE FOR (SELECT 1) AS n"), out("ok", reasons=[f"variant 'a': {R_SEQ}"])))

    # #71. An open transaction keeps the locks of the batch on the copy until the session ends, so it is refused always.
    for label, text in (("begin-tran", "BEGIN TRAN;\n" + G1), ("begin-transaction", "BEGIN TRANSACTION;\n" + G1),
                        ("begin-distributed-transaction", "BEGIN DISTRIBUTED TRANSACTION;\n" + G1),
                        ("set-implicit-transactions-on", "SET IMPLICIT_TRANSACTIONS ON;\n" + G1),
                        ("begin-tran-in-lower-case-with-a-comment", "begin /* x */\n tran t1;\n" + G1),
                        ("set-implicit-transactions-on-with-a-line-break", "set\nimplicit_transactions\n on;\n" + G1),
                        # field-1 review of PR 90, finding 1: a SET list, no ; after ON, and ANSI_DEFAULTS.
                        ("set-implicit-transactions-on-with-no-semicolon", "SET IMPLICIT_TRANSACTIONS ON\n" + G1),
                        ("set-implicit-transactions-on-after-another-option", "SET NOCOUNT, IMPLICIT_TRANSACTIONS ON;\n" + G1),
                        ("set-implicit-transactions-on-after-xact-abort", "SET XACT_ABORT, IMPLICIT_TRANSACTIONS ON;\n" + G1),
                        ("set-implicit-transactions-on-before-another-option", "SET IMPLICIT_TRANSACTIONS, NOCOUNT ON;\n" + G1),
                        ("set-implicit-transactions-on-in-a-second-set", "SET NOCOUNT ON; SET XACT_ABORT, IMPLICIT_TRANSACTIONS ON;\n" + G1),
                        ("set-implicit-transactions-on-in-a-list-in-lower-case", "set nocount,\nimplicit_transactions\non\n" + G1),
                        ("set-ansi-defaults-on", "SET ANSI_DEFAULTS ON;\n" + G1),
                        ("set-ansi-defaults-on-with-no-semicolon-in-lower-case", "set ansi_defaults on\n" + G1),
                        ("set-ansi-defaults-on-in-a-list", "SET NOCOUNT, ANSI_DEFAULTS ON;\n" + G1)):
        ev(f"an-open-transaction-by-{label}-is-refused", refused(text, R_OPEN))
    ev("an-open-transaction-that-the-original-holds-is-refused", (
        dict(INPUT, original_sql="BEGIN TRAN;\n" + ORIGINAL), one("BEGIN TRAN;\n" + G1), out("ok", reasons=[f"variant 'a': {R_OPEN}"])))
    ev("an-open-transaction-in-the-quoted-sql-of-sp-executesql-is-refused", (
        sp_in, one(sp_one.replace("N'SELECT", "N'BEGIN TRAN; SELECT")), out("ok", reasons=[f"variant 'a': {R_OPEN}"])))
    ev("begin-try-is-not-an-open-transaction", accepted(
        "BEGIN TRY\n" + G1 + "\nEND TRY\nBEGIN CATCH\nSELECT 1 AS x\nEND CATCH"))
    ev("set-implicit-transactions-off-is-allowed", accepted("SET IMPLICIT_TRANSACTIONS OFF;\n" + G1))
    ev("set-ansi-defaults-off-is-allowed", accepted("SET ANSI_DEFAULTS OFF;\n" + G1))
    ev("set-implicit-transactions-off-in-a-list-is-allowed", accepted("SET NOCOUNT, IMPLICIT_TRANSACTIONS OFF;\n" + G1))
    ev("set-nocount-and-xact-abort-on-is-allowed", accepted("SET NOCOUNT, XACT_ABORT ON;\n" + G1))
    ev("set-implicit-transactions-off-then-another-set-on-is-allowed", accepted(
        "SET IMPLICIT_TRANSACTIONS OFF\nSET NOCOUNT ON\n" + G1))
    # #62. TABLOCK is allowed as the only hint on the target of INSERT [INTO] #name, and nowhere else.
    tp_make = "CREATE TABLE #posts (Id int NOT NULL, Score int NULL);\n"
    tp_pick = "SELECT p.Id, p.Score FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656"
    tp_read = "SELECT x.Id FROM #posts AS x ORDER BY x.Score DESC;"

    def tp_load(target="INTO #posts", hint="WITH (TABLOCK)", pick=tp_pick):
        return f"INSERT {target} {hint} (Id, Score) {pick};\n"
    ev("tablock-on-a-load-into-a-temp-table-is-allowed", accepted(tp_make + tp_load() + tp_read))
    ev("tablock-on-a-load-with-no-into-is-allowed", accepted(tp_make + tp_load("#posts") + tp_read))
    ev("tablock-in-lower-case-with-no-space-is-allowed", accepted(tp_make + tp_load(hint="with(tablock)") + tp_read))
    ev("tablock-with-comments-and-line-breaks-is-allowed", accepted(
        tp_make + tp_load("/* a */ INTO\n#posts", "WITH\n( /* b */ TABLOCK )") + tp_read))
    ev("tablock-on-a-load-into-a-global-temp-table-is-refused", refused(
        tp_make + tp_load("INTO ##posts") + tp_read, r_lock("TABLOCK"), r_write("INSERT"), R_INTO))
    ev("tablock-on-a-load-into-a-global-temp-table-with-no-into-is-refused", refused(
        tp_make + tp_load("##posts") + tp_read, r_lock("TABLOCK"), r_write("INSERT")))
    ev("tablock-on-a-load-into-a-name-with-a-dot-after-the-hash-is-refused", refused(
        tp_make + tp_load("INTO #posts.x") + tp_read, r_lock("TABLOCK")))
    ev("tablock-on-a-load-into-a-plain-name-is-refused", refused(
        tp_make + tp_load("INTO dbo.Copy") + tp_read, r_lock("TABLOCK"), r_write("INSERT"), R_INTO))
    ev("tablock-on-a-load-into-a-bracketed-name-is-refused", refused(
        tp_make + tp_load("INTO [#posts]") + tp_read, r_lock("TABLOCK"), r_write("INSERT"), R_INTO))
    ev("tablock-with-a-second-hint-on-a-load-is-refused", refused(
        tp_make + tp_load(hint="WITH (TABLOCK, HOLDLOCK)") + tp_read, r_lock("TABLOCK"), r_lock("HOLDLOCK")))
    ev("tablock-after-another-hint-on-a-load-is-refused", refused(
        tp_make + tp_load(hint="WITH (NOLOCK, TABLOCK)") + tp_read, r_lock("NOLOCK"), r_lock("TABLOCK")))
    ev("a-second-with-tablock-on-a-load-is-refused", refused(
        tp_make + tp_load(hint="WITH (TABLOCK) WITH (TABLOCK)") + tp_read, r_lock("TABLOCK")))
    ev("tablock-on-the-select-of-a-load-is-refused", refused(
        tp_make + tp_load(pick=tp_pick.replace("AS p", "AS p WITH (TABLOCK)")) + tp_read, r_lock("TABLOCK")))
    ev("tablock-on-an-update-of-a-temp-table-is-refused", refused(
        tp_make + "UPDATE #posts WITH (TABLOCK) SET Id = 1;\n" + tp_read, r_lock("TABLOCK"), r_write("UPDATE")))
    ev("tablock-that-the-original-holds-on-a-select-stays", (
        dict(INPUT, original_sql=ORIGINAL.replace("AS p", "AS p WITH (TABLOCK)")),
        one(G1.replace("AS p", "AS p WITH (TABLOCK)")), out("ok", [v("a", G1.replace("AS p", "AS p WITH (TABLOCK)"))])))
    ev("tablock-on-a-load-of-the-original-does-not-excuse-a-select", (
        dict(INPUT, original_sql=tp_make + tp_load() + tp_read),
        one(tp_make + tp_load(pick=tp_pick.replace("AS p", "AS p WITH (TABLOCK)")) + tp_read), out("ok", reasons=[f"variant 'a': {r_lock('TABLOCK')}"])))

    # #62. CREATE [UNIQUE] [CLUSTERED | NONCLUSTERED] INDEX name ON #name (...) is allowed when the same variant made the table.
    tp_into = tp_pick.replace("SELECT p.Id, p.Score", "SELECT p.Id, p.Score INTO #posts") + ";\n"
    ev("create-index-on-a-table-made-by-create-table-is-allowed", accepted(
        tp_make + "CREATE INDEX ix ON #posts (Id);\n" + tp_read))
    ev("create-index-on-a-table-made-by-select-into-is-allowed", accepted(
        tp_into + "CREATE INDEX ix ON #posts (Id);\n" + tp_read))
    ev("create-unique-clustered-index-is-allowed", accepted(
        tp_make + "CREATE UNIQUE CLUSTERED INDEX cx ON #posts (Id ASC, Score DESC);\n" + tp_read))
    ev("create-nonclustered-index-in-lower-case-with-no-space-and-no-semicolon-is-allowed", accepted(
        tp_make + "create nonclustered index ix on #posts(Id)\n" + tp_read))
    ev("create-index-after-a-load-with-tablock-is-allowed", accepted(
        tp_make + tp_load() + "CREATE CLUSTERED INDEX cx ON #posts (Score, Id);\n" + tp_read))
    ev("create-index-on-a-table-made-in-other-letter-case-is-refused", refused(
        tp_make.replace("#posts", "#Posts") + "CREATE INDEX ix ON #POSTS (Id);\n" + tp_read, r_write("CREATE")))
    ev("create-index-on-a-global-temp-table-is-refused", refused(
        tp_into.replace("#posts", "##posts") + "CREATE INDEX ix ON ##posts (Id);\n" + tp_read.replace("#posts", "##posts"),
        r_write("CREATE"), R_INTO))
    ev("create-index-on-a-plain-name-is-refused", refused(tp_make + "CREATE INDEX ix ON dbo.Posts (Id);\n" + tp_read, r_write("CREATE")))
    ev("create-index-on-a-bracketed-temp-table-name-is-refused", refused(
        tp_make + "CREATE INDEX ix ON [#posts] (Id);\n" + tp_read, r_write("CREATE")))
    ev("create-index-on-a-temp-table-with-another-name-is-refused", refused(
        tp_make + "CREATE INDEX ix ON #other (Id);\n" + tp_read, r_write("CREATE")))
    ev("create-index-before-the-table-is-made-is-refused", refused(
        "CREATE INDEX ix ON #posts (Id);\n" + tp_make + tp_read, r_write("CREATE")))
    ev("create-index-on-a-table-that-only-an-insert-names-is-refused", refused(
        "INSERT INTO #posts (Id) SELECT 1;\nCREATE INDEX ix ON #posts (Id);\n" + tp_read, r_write("INSERT"), r_write("CREATE")))
    ev("create-index-with-an-option-is-refused", refused(
        tp_make + "CREATE INDEX ix ON #posts (Id) WITH (DROP_EXISTING = ON);\n" + tp_read, r_write("CREATE")))
    # field-1 review of PR 90, finding 4: INCLUDE and WHERE are allowed after the key list, in that order. A WITH option,
    # ON <filegroup>, ON <scheme>(...) and FILESTREAM_ON stay refused, also after an INCLUDE list or a filter.
    ev("create-index-with-an-include-list-is-allowed", accepted(
        tp_make + "CREATE INDEX ix ON #posts (Id) INCLUDE (Score);\n" + tp_read))
    ev("create-index-with-a-filter-is-allowed", accepted(
        tp_make + "CREATE INDEX ix ON #posts (Id) WHERE Id > 1 AND Score IS NOT NULL;\n" + tp_read))
    ev("create-index-with-an-include-list-and-a-filter-is-allowed", accepted(
        tp_make + "create nonclustered index ix on #posts(Id)\ninclude(Score)\nwhere Id > 1;\n" + tp_read))
    ev("create-index-with-a-filter-and-no-semicolon-is-allowed", accepted(
        tp_make + "CREATE INDEX ix ON #posts (Id) WHERE Id > 1\n" + tp_read))
    ev("create-index-with-a-filter-that-holds-a-lock-word-is-refused-for-the-word-only", refused(
        tp_make + "CREATE INDEX ix ON #posts (Id) INCLUDE (Score) WHERE Id > 1 OR NOLOCK = 1;\n" + tp_read, r_lock("NOLOCK")))
    ev("create-index-with-a-filegroup-is-refused", refused(
        tp_make + "CREATE INDEX ix ON #posts (Id) ON [PRIMARY];\n" + tp_read, r_write("CREATE")))
    ev("create-index-with-a-partition-scheme-is-refused", refused(
        tp_make + "CREATE INDEX ix ON #posts (Id) ON ps_posts (Id);\n" + tp_read, r_write("CREATE")))
    ev("create-index-with-filestream-on-is-refused", refused(
        tp_make + "CREATE INDEX ix ON #posts (Id) FILESTREAM_ON fg;\n" + tp_read, r_write("CREATE")))
    ev("create-index-with-an-include-list-and-an-option-is-refused", refused(
        tp_make + "CREATE INDEX ix ON #posts (Id) INCLUDE (Score) WITH (DROP_EXISTING = ON);\n" + tp_read, r_write("CREATE")))
    ev("create-index-with-a-filter-and-an-option-is-refused", refused(
        tp_make + "CREATE INDEX ix ON #posts (Id) WHERE Id > 1 WITH (FILLFACTOR = 80);\n" + tp_read, r_write("CREATE")))
    ev("create-index-with-an-include-list-and-a-filegroup-is-refused", refused(
        tp_make + "CREATE INDEX ix ON #posts (Id) INCLUDE (Score) ON [PRIMARY];\n" + tp_read, r_write("CREATE")))
    ev("create-index-with-a-filter-and-a-filegroup-is-refused", refused(
        tp_make + "CREATE INDEX ix ON #posts (Id) WHERE Id > 1 ON [PRIMARY];\n" + tp_read, r_write("CREATE")))
    ev("create-index-with-a-filter-and-filestream-on-is-refused", refused(
        tp_make + "CREATE INDEX ix ON #posts (Id) WHERE Id > 1 FILESTREAM_ON fg;\n" + tp_read, r_write("CREATE")))
    ev("create-index-with-an-option-hidden-behind-an-include-list-is-refused", refused(
        tp_make + "CREATE INDEX ix ON #posts (Id) INCLUDE (Score) WITH (DROP_EXISTING = ON) INCLUDE (Id);\n" + tp_read,
        r_write("CREATE")))
    ev("create-index-with-two-include-lists-is-refused", refused(
        tp_make + "CREATE INDEX ix ON #posts (Id) INCLUDE (Score) INCLUDE (Id);\n" + tp_read, r_write("CREATE")))
    # field-1 review of PR 90, finding 3: a table that the variant made with a longer name is not the table of the index.
    ev("create-index-on-a-name-that-the-made-name-only-starts-with-is-refused", refused(
        tp_pick.replace("SELECT p.Id, p.Score", "SELECT p.Id, p.Score INTO #posts2") + ";\nCREATE INDEX ix ON #posts (Id);\n" + tp_read,
        r_write("CREATE")))
    ev("create-columnstore-index-is-refused", refused(
        tp_make + "CREATE CLUSTERED COLUMNSTORE INDEX ix ON #posts (Id);\n" + tp_read, r_write("CREATE")))
    ev("a-second-create-index-on-a-plain-name-is-refused", refused(
        tp_make + "CREATE INDEX ix ON #posts (Id);\nCREATE INDEX iy ON dbo.Posts (Id);\n" + tp_read, r_write("CREATE")))
    ev("create-index-of-the-original-does-not-excuse-another", (
        dict(INPUT, original_sql=tp_make + "CREATE INDEX ix ON #posts (Id);\n" + tp_read),
        one(tp_make + "CREATE INDEX ix ON #posts (Id);\nCREATE INDEX iy ON dbo.Posts (Id);\n" + tp_read),
        out("ok", reasons=[f"variant 'a': {r_write('CREATE')}"])))
    # field-2 review of PR 90, finding 1: the INTO of an OUTPUT clause loads a table that exists, so it makes none.
    ev("create-index-on-a-table-that-only-an-output-into-loads-is-refused", refused(
        tp_make + "INSERT INTO #posts (Id) OUTPUT inserted.Id INTO #other (Id) SELECT 1;\nCREATE INDEX ix ON #other (Id);\n" + tp_read,
        r_write("CREATE")))
    # field-2 review of PR 90, finding 2: six edges that no case covered.
    ev("tablock-on-the-select-of-a-load-with-no-hint-on-the-target-is-refused", refused(
        tp_make + tp_load(hint="", pick=tp_pick.replace("AS p", "AS p WITH (TABLOCK)")) + tp_read, r_lock("TABLOCK")))
    ev("tablockx-on-a-load-into-a-temp-table-is-refused", refused(
        tp_make + tp_load(hint="WITH (TABLOCKX)") + tp_read, r_lock("TABLOCKX")))
    ev("create-columnstore-index-with-no-clustered-word-is-refused", refused(
        tp_make + "CREATE COLUMNSTORE INDEX ix ON #posts (Id);\n" + tp_read, r_write("CREATE")))
    ev("an-open-transaction-by-begin-distributed-tran-is-refused", refused("BEGIN DISTRIBUTED TRAN;\n" + G1, R_OPEN))
    ev("an-open-transaction-after-another-statement-on-its-line-is-refused", refused("SELECT 1 AS x; BEGIN TRAN;\n" + G1, R_OPEN))
    # A later OFF does not commit the transaction that the SELECT opened, so it never excuses an earlier ON.
    ev("set-implicit-transactions-on-then-off-is-refused", refused(
        "SET IMPLICIT_TRANSACTIONS ON;\n" + G1 + ";\nSET IMPLICIT_TRANSACTIONS OFF;", R_OPEN))
    # field-2 review of PR 90, finding 3: SCROLL_LOCKS on a GLOBAL cursor keeps a row lock after the batch.
    ev("a-global-scroll-locks-cursor-is-refused", refused(
        "DECLARE c CURSOR GLOBAL SCROLL_LOCKS FOR " + G1 + ";\nOPEN c;\nFETCH NEXT FROM c;", r_lock("SCROLL_LOCKS")))
    # PR 87 reads a bracketed text that a call takes as text, and rule 18 reads it.
    ev("an-open-transaction-in-a-bracketed-text-is-refused", variant_of(
        "EXEC sys.sp_executesql [BEGIN TRAN; SELECT 1 AS x];", R_OPEN))
    # A procedure takes a bracketed name in the place of a value as text, so a bracketed name with more than word characters
    # that is not a piece of a dotted name is a quoted part (#43, field-2 review of PR 44, round 4, #82).
    ev("a-bracketed-text-for-sp-executesql-with-nolock-is-refused", variant_of(
        "EXEC sys.sp_executesql [SELECT t.id FROM dbo.p44_t AS t WITH (NOLOCK) WHERE t.id >= 1];", r_lock("NOLOCK")))
    ev("a-bracketed-text-for-sp-executesql-with-a-delete-is-refused", variant_of(
        "EXEC sys.sp_executesql [DELETE FROM dbo.p44_t];", r_write("DELETE")))
    ev("a-bracketed-text-for-sp-executesql-with-an-isolation-level-is-refused", variant_of(
        "EXEC sys.sp_executesql [SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED; SELECT 1 AS x];",
        r_lock("SET TRANSACTION ISOLATION LEVEL")))
    ev("a-bracketed-text-for-sp-executesql-that-calls-a-procedure-is-refused", variant_of(
        "EXEC sys.sp_executesql [master.sys.xp_dirtree 1, 1];", R_PARTFIRST))
    ev("a-bracketed-parameter-list-like-the-originals-is-allowed", variant_of(
        sp_one.replace("N'@i integer'", "[@i integer]").replace("@i = 1", "@i = 2")))
    ev("a-bracketed-text-with-a-doubled-close-bracket-is-read-with-one", variant_of(
        "EXEC sys.sp_executesql [SELECT t.[id]] FROM dbo.p44_t AS t WITH (NOLOCK)];", r_lock("NOLOCK")))
    # The same text in double quotes: with QUOTED_IDENTIFIER ON it is a name, and the procedure takes it as text too (#82).
    ev("a-double-quoted-text-for-sp-executesql-with-nolock-is-refused", variant_of(
        'EXEC sys.sp_executesql "SELECT t.id FROM dbo.p44_t AS t WITH (NOLOCK) WHERE t.id >= 1";', r_lock("NOLOCK")))
    ev("a-double-quoted-text-for-sp-executesql-with-a-delete-is-refused", variant_of(
        'EXEC sys.sp_executesql "DELETE FROM dbo.p44_t";', r_write("DELETE")))
    # A one-word bracketed argument of a call is text too: SQL Server runs EXEC sys.sp_executesql [CHECKPOINT] and [sp_who]
    # (#82, erik-session's runs). An alias stays a name, after AS or before =, and so does a bracketed name outside a call.
    ev("a-one-word-bracketed-text-for-sp-executesql-that-is-a-write-word-is-refused", variant_of(
        "EXEC sys.sp_executesql [CHECKPOINT];", r_write("CHECKPOINT")))
    ev("a-one-word-bracketed-text-after-a-parameter-name-is-refused", variant_of(
        "EXEC sys.sp_executesql @stmt = [SHUTDOWN];", r_write("SHUTDOWN"), R_VAR))
    ev("a-one-word-bracketed-procedure-name-for-sp-executesql-is-refused", variant_of(
        "EXEC sys.sp_executesql [sp_who];", R_PARTFIRST))
    ev("a-one-word-bracketed-text-for-a-bracketed-sp-executesql-with-no-exec-is-refused", variant_of(
        "[sp_executesql] [CHECKPOINT];", r_write("CHECKPOINT"), R_FIRST))
    ev("a-bracketed-text-with-no-white-space-is-refused", variant_of(
        "EXEC sys.sp_executesql [DELETE/**/FROM/**/dbo.p44_t];", r_write("DELETE")))
    ev("a-bracketed-text-after-a-comment-that-ends-in-a-dot-is-refused", variant_of(
        "EXEC sys.sp_executesql --.\n[SELECT t.id FROM dbo.p44_t AS t WITH (NOLOCK) WHERE t.id >= 1];", r_lock("NOLOCK")))
    ev("a-one-word-bracketed-alias-in-the-quoted-sql-is-allowed", variant_of(
        sp_one.replace("SELECT t.id", "SELECT t.id AS [PostId]").replace("@i = 1", "@i = 2")))
    ev("a-bracketed-alias-after-as-next-to-the-call-is-allowed", variant_of(
        "SELECT 1 AS [the one];\n" + sp_one.replace("@i = 1", "@i = 2")))
    ev("a-bracketed-alias-before-an-equals-next-to-the-call-is-allowed", variant_of(
        "SELECT [the one] = 1;\n" + sp_one.replace("@i = 1", "@i = 2")))
    # Only a dot right after a name, past white space, makes it a piece of a dotted name. A dot later in the text does not
    # (#170, field-2 review of PR 186, round 2, finding 2). AS and a line break before a bracketed name make it an alias, as AS
    # and a space do.
    ev("a-one-word-bracketed-text-with-a-dot-later-in-the-text-is-refused", variant_of(
        "EXEC sys.sp_executesql [CHECKPOINT] /* . */;", r_write("CHECKPOINT")))
    ev("a-double-quoted-text-with-a-dot-later-in-the-text-is-refused", variant_of(
        'EXEC sys.sp_executesql "CHECKPOINT" /* . */;', r_write("CHECKPOINT")))
    ev("a-bracketed-alias-after-as-and-a-line-break-next-to-the-call-is-allowed", variant_of(
        "SELECT 1 AS\n[the one];\n" + sp_one.replace("@i = 1", "@i = 2")))
    # The call is the last call start, so a second call in the original is read as a call of its own (#99, field-1 finding 3).
    ev("a-one-word-bracketed-text-in-the-second-of-two-calls-is-refused", (
        dict(INPUT, original_sql=sp_one + "\n" + sp_one), one(sp_one + "\nEXEC sys.sp_executesql [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    # #162, field-1 review of PR 169, finding 1: each branch of the reader of calls has a case, because a slip in one hides a
    # word from the word rules. A bracketed name that is no call argument is a name, so CHECKPOINT in it is allowed.
    # A read of arguments that failed stays failed: the SELECT after the call ends it, so the names after it are not arguments.
    ev("a-failed-read-of-call-arguments-stays-failed-for-the-next-bracketed-names", (
        dict(INPUT, original_sql="EXEC dbo.p @v = 1;"),
        one("EXEC dbo.p @v = 1; SELECT [CHECKPOINT] [CHECKPOINT]"),
        out("ok", [v("a", "EXEC dbo.p @v = 1; SELECT [CHECKPOINT] [CHECKPOINT]")])))
    # The search for the call start begins at the gap before the last bracketed name, so the start of a call that the
    # earlier text could cut short is found again (EXEC [..] [..]: the second name is an argument of the call).
    ev("a-second-bracketed-argument-after-a-first-is-read-as-text", (
        dict(INPUT, original_sql="EXEC [SELECT 1];"), one("EXEC [SELECT 1] [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    # The name of a call that the end of the text cut off goes on with the next text (dbo.p, then [a] and x make one name).
    ev("a-call-name-that-the-end-of-the-text-cut-off-is-read-on-for-its-arguments", (
        dict(INPUT, original_sql="EXEC dbo.p[a]x, [SELECT 1]"), one("EXEC dbo.p[a]x, [CHECKPOINT]"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    # The first word of the text, when the end of the text cuts it off (EXEC, then EXEC[]), is read again with the next
    # text, so the word is EXEC[] and not EXEC, and the names after it are the arguments of a bare call.
    ev("a-first-word-that-the-end-of-the-text-cut-off-is-read-again", (
        dict(INPUT, original_sql="EXEC[SELECT 1] - [SELECT 1]"), one("EXEC[SELECT 1] - [CHECKPOINT]"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    # The first name goes on from where it ended, not from the start of the text, so a comment before it does not end the
    # read of its arguments (#198, field-2 review of PR 186, finding 3).
    ev("a-first-word-that-the-end-of-the-text-cut-off-after-a-comment-is-read-again", (
        dict(INPUT, original_sql="/* c */ x[a], N'x';"), one("/* c */ x[a], [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    # A money value is an argument too (#99, field-1 finding 2): a user procedure that runs its text argument takes the
    # bracketed text after it as text.
    ev("a-one-word-bracketed-text-after-a-money-value-is-refused", (
        dict(INPUT, original_sql="EXEC dbo.RunText 1, N'x';"), one("EXEC dbo.RunText $-1.5, [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))

    # #180 (field-2 review of PR 169, finding 3): a bare word in the place of a value is text too. On SQL Server 2022,
    # EXEC sys.sp_executesql sp_who runs sp_who and EXEC sys.sp_helptext sp_who gives its text. So a bare word that is an
    # argument of a call is a quoted part, as a bracketed one is, and the read of the arguments goes on after it.
    ev("a-bare-word-procedure-name-for-sp-executesql-is-refused", (
        dict(INPUT, original_sql="EXEC sys.sp_executesql N'SELECT 1';"), one("EXEC sys.sp_executesql sp_updatestats;"),
        out("ok", reasons=[f"variant 'a': {R_PARTFIRST}"])))
    ev("a-bare-word-procedure-name-after-a-parameter-name-is-refused", (
        dict(INPUT, original_sql="EXEC sys.sp_executesql @stmt = N'SELECT 1';"),
        one("EXEC sys.sp_executesql @stmt = sp_updatestats;"),
        out("ok", reasons=[f"variant 'a': {R_VAR}", f"variant 'a': {R_PARTFIRST}"])))
    ev("a-bracketed-text-after-a-bare-word-is-read-as-text", (
        dict(INPUT, original_sql="EXEC dbo.RunText 1, N'x';"), one("EXEC dbo.RunText x, [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    ev("a-bracketed-text-after-a-bare-word-after-a-parameter-name-is-read-as-text", (
        dict(INPUT, original_sql="EXEC dbo.RunText @a = N'x', @b = 1;"),
        one("EXEC dbo.RunText @a = x, @b = [CHECKPOINT];"), out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    ev("a-bare-word-that-the-same-quoted-text-would-pass-is-allowed", (
        dict(INPUT, original_sql="EXEC dbo.RunText N'x', 1;"), one("EXEC dbo.RunText x, 2;"),
        out("ok", [v("a", "EXEC dbo.RunText x, 2;")])))
    ev("a-bare-word-that-starts-a-statement-is-allowed-as-the-same-quoted-text-would-be", (
        dict(INPUT, original_sql="EXEC dbo.RunText N'SELECT 1', 1;"), one("EXEC dbo.RunText SELECT, 2;"),
        out("ok", [v("a", "EXEC dbo.RunText SELECT, 2;")])))
    # The word after a dot is a piece of the name, and the name of the call is no argument.
    ev("a-procedure-name-after-a-dot-is-no-bare-word-argument", (
        dict(INPUT, original_sql="EXEC [dbo].[RunText] N'x', 1;"), one("EXEC dbo.RunText N'x', 2;"),
        out("ok", [v("a", "EXEC dbo.RunText N'x', 2;")])))
    # N before a ' is the prefix of a text, not a word.
    ev("the-n-before-a-text-is-no-bare-word-argument", (
        dict(INPUT, original_sql="EXEC dbo.RunText 1;"), one("EXEC dbo.RunText N'SELECT 1';"),
        out("ok", [v("a", "EXEC dbo.RunText N'SELECT 1';")])))
    # OUT, OUTPUT, DEFAULT and NULL stay keywords: they are no part, and the read goes on after them.
    for keyword in ("OUT", "OUTPUT", "DEFAULT", "NULL"):
        ev(f"the-keyword-{keyword.lower()}-in-a-call-is-no-bare-word-argument", (
            dict(INPUT, original_sql="EXEC dbo.RunText 1, 1;"), one(f"EXEC dbo.RunText {keyword}, 1;"),
            out("ok", [v("a", f"EXEC dbo.RunText {keyword}, 1;")])))
        ev(f"a-bracketed-text-after-the-keyword-{keyword.lower()}-is-read-as-text", (
            dict(INPUT, original_sql="EXEC dbo.RunText 1, N'x';"), one(f"EXEC dbo.RunText {keyword}, [CHECKPOINT];"),
            out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    # #180, field-1 review of PR 183: WITH ends the arguments of a call. What follows it is an option of the EXECUTE
    # (RECOMPILE, RESULT SETS), not an argument, so a variant that adds it is allowed. The word before WITH is still read.
    ev("with-recompile-added-to-a-call-is-allowed", (
        dict(INPUT, original_sql="EXEC dbo.GetPosts 1"), one("EXEC dbo.GetPosts 1 WITH RECOMPILE"),
        out("ok", [v("a", "EXEC dbo.GetPosts 1 WITH RECOMPILE")])))
    ev("with-recompile-added-to-a-call-by-name-is-allowed", (
        dict(INPUT, original_sql="EXEC dbo.GetPosts @id = 1"), one("EXEC dbo.GetPosts @id = 1 WITH RECOMPILE"),
        out("ok", [v("a", "EXEC dbo.GetPosts @id = 1 WITH RECOMPILE")])))
    ev("with-result-sets-added-to-a-call-is-allowed", (
        dict(INPUT, original_sql="EXEC dbo.GetPosts 1"), one("EXEC dbo.GetPosts 1 WITH RESULT SETS NONE"),
        out("ok", [v("a", "EXEC dbo.GetPosts 1 WITH RESULT SETS NONE")])))
    ev("with-recompile-in-lower-case-added-to-a-call-is-allowed", (
        dict(INPUT, original_sql="EXEC dbo.GetPosts 1"), one("EXEC dbo.GetPosts 1 with recompile"),
        out("ok", [v("a", "EXEC dbo.GetPosts 1 with recompile")])))
    ev("a-bare-word-before-with-recompile-is-still-refused", (
        dict(INPUT, original_sql="EXEC sys.sp_executesql N'SELECT 1'"), one("EXEC sys.sp_executesql sp_who WITH RECOMPILE"),
        out("ok", reasons=[f"variant 'a': {R_PARTFIRST}"])))
    # #187, field-2 review of PR 183, finding 1: EXEC, EXECUTE and the other words that start a statement are no bare word
    # argument. SQL Server ends the call there and the word starts the next statement, so a second call with no ; before it
    # and its arguments are read. Each of the first three cases fails when the words of CALL_ENDING_WORDS are read as arguments.
    two = "EXEC dbo.RunText 1\nEXEC dbo.RunText N'x';"
    ev("a-bracketed-text-in-a-second-call-after-a-line-break-is-read-as-text", (
        dict(INPUT, original_sql=two), one("EXEC dbo.RunText 1\nEXEC dbo.RunText [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    ev("a-bracketed-text-in-a-second-call-after-a-space-is-read-as-text", (
        dict(INPUT, original_sql="EXEC dbo.RunText 1 EXEC dbo.RunText N'x';"), one("EXEC dbo.RunText 1 EXECUTE dbo.RunText [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('EXECUTE')}", f"variant 'a': {r_write('CHECKPOINT')}"])))
    ev("a-bare-word-in-a-second-call-after-a-line-break-is-refused", (
        dict(INPUT, original_sql=two), one("EXEC dbo.RunText 1\nEXEC dbo.RunText sp_updatestats;"),
        out("ok", reasons=[f"variant 'a': {R_PARTFIRST}"])))
    ev("a-select-on-the-line-after-a-call-is-no-argument-of-the-call", (
        dict(INPUT, original_sql="EXEC dbo.RunText 1\nSELECT p.Id FROM dbo.Posts AS p;"),
        one("EXEC dbo.RunText 1\nSELECT q.Id FROM dbo.Posts AS q;"),
        out("ok", [v("a", "EXEC dbo.RunText 1\nSELECT q.Id FROM dbo.Posts AS q;")])))
    # #187, field-2 review of PR 183, finding 2: the word rules of the bare word (a letter outside ASCII, $ # @ inside a word,
    # a lower case n before a text, OUTPUT and NULL in lower case) and of the phrase guard (a phrase in lower case).
    ev("a-bracketed-text-after-a-bare-word-with-a-letter-outside-ascii-is-read-as-text", (
        dict(INPUT, original_sql="EXEC dbo.RunText " + chr(0xf1) + ", N'x';"), one("EXEC dbo.RunText " + chr(0xf1) + ", [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    # #198 (field-2 review of PR 186, findings 1 and 2): upper() makes SET of set with a long s (U+017F) and IF of if with a
    # dotless i (U+0131), but SQL Server reads each as a name. In the arguments of a call it is a bare word value, so the
    # arguments after it are read, and the part that it makes starts with a name. First in the text it is the name of a
    # procedure that runs with no EXEC, so the text is refused, the names and quoted texts after it are its arguments, and a
    # name that only reads as the first word of the original is not that word. IGNORECASE matches the two letters to s and i
    # too, so disable with a dotless i is no start of DISABLE TRIGGER.
    ev("a-bracketed-text-after-a-bare-word-with-a-long-s-is-read-as-text", (
        dict(INPUT, original_sql="EXEC dbo.RunText N'a', N'x';"), one("EXEC dbo.RunText \u017fet, [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}", f"variant 'a': {R_PARTFIRST}"])))
    ev("a-bracketed-text-after-a-bare-word-with-a-dotless-i-is-read-as-text", (
        dict(INPUT, original_sql="EXEC dbo.RunText N'a', N'x';"), one("EXEC dbo.RunText \u0131f, [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}", f"variant 'a': {R_PARTFIRST}"])))
    ev("a-first-word-with-a-dotless-i-is-a-name", (
        dict(INPUT, original_sql="SELECT 1;"), one("\u0131f 1;"), out("ok", reasons=[f"variant 'a': {R_FIRST}"])))
    ev("a-bracketed-text-after-a-first-word-with-a-long-s-is-read-as-text", (
        dict(INPUT, original_sql="SELECT 1;"), one("\u017fet [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}", f"variant 'a': {R_FIRST}"])))
    ev("a-quoted-text-after-a-first-word-with-a-dotless-i-is-read-as-sql", (
        dict(INPUT, original_sql="SELECT 1;"), one("\u0131f N'CHECKPOINT';"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}", f"variant 'a': {R_FIRST}"])))
    ev("a-first-word-with-a-long-s-that-reads-as-the-first-word-of-the-original-is-a-name", (
        dict(INPUT, original_sql="SELECT 1;"), one("\u017felect 2;"), out("ok", reasons=[f"variant 'a': {R_FIRST}"])))
    ev("a-first-word-with-a-dotless-i-that-reads-as-disable-is-a-name", (
        dict(INPUT, original_sql="DISABLE TRIGGER t ON dbo.Posts;"), one("d\u0131sable trigger t, [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}", f"variant 'a': {R_FIRST}", f"variant 'a': {R_PARTFIRST}"])))
    # #198 (field-1 review of PR 201, finding 2): the letter outside ASCII after the first letter of the word, in each place
    # that tests a word for ASCII. A test of the first letter only passes the cases above.
    ev("a-bracketed-text-after-a-bare-word-with-a-dotless-i-after-its-first-letter-is-read-as-text", (
        dict(INPUT, original_sql="EXEC dbo.RunText N'a', N'x';"), one("EXEC dbo.RunText w\u0131th, [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}", f"variant 'a': {R_PARTFIRST}"])))
    ev("a-bracketed-text-after-a-first-word-with-a-dotless-i-after-its-first-letter-is-read-as-text", (
        dict(INPUT, original_sql="SELECT 1;"), one("beg\u0131n [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}", f"variant 'a': {R_FIRST}"])))
    ev("a-quoted-text-after-a-first-word-with-a-dotless-i-after-its-first-letter-is-read-as-sql", (
        dict(INPUT, original_sql="SELECT 1;"), one("beg\u0131n N'CHECKPOINT';"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}", f"variant 'a': {R_FIRST}"])))
    ev("a-first-word-with-a-dotless-i-after-its-first-letter-is-a-name", (
        dict(INPUT, original_sql="SELECT 1;"), one("beg\u0131n 1;"), out("ok", reasons=[f"variant 'a': {R_FIRST}"])))
    ev("a-first-word-with-a-long-s-after-its-first-letter-that-reads-as-the-first-word-of-the-original-is-a-name", (
        dict(INPUT, original_sql="INSERT INTO dbo.Log (a) VALUES (1);"), one("in\u017fert INTO dbo.Log (a) VALUES (2);"),
        out("ok", reasons=[f"variant 'a': {R_FIRST}", f"variant 'a': {R_PARTFIRST}"])))
    # #198 (field-1 review of PR 201, finding 1): IGNORECASE matches the dotless i (U+0131) and the dotted capital I (U+0130) to
    # i, so the second word of a phrase is tested for ASCII too. tr\u0131gger is a name, as xrigger is, so DISABLE with it is a
    # call with no EXEC, and the bracketed text after it is text. The test is on the matched text and not re.ASCII, so a letter
    # outside ASCII right after TRIGGER still makes one word with it.
    disable = "DISABLE TRIGGER t ON dbo.Posts;"
    ev("a-bracketed-text-after-disable-and-an-ascii-name-is-read-as-text", (
        dict(INPUT, original_sql=disable), one("DISABLE xrigger, [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}", f"variant 'a': {R_PARTFIRST}"])))
    ev("a-bracketed-text-after-disable-and-a-word-with-a-dotless-i-is-read-as-text", (
        dict(INPUT, original_sql=disable), one("DISABLE tr\u0131gger, [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}", f"variant 'a': {R_PARTFIRST}"])))
    ev("a-bracketed-text-after-enable-and-a-word-with-a-dotted-capital-i-is-read-as-text", (
        dict(INPUT, original_sql="ENABLE TRIGGER t ON dbo.Posts;"), one("ENABLE tr\u0130gger, [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}", f"variant 'a': {R_PARTFIRST}"])))
    ev("disable-first-and-a-word-with-a-dotless-i-is-no-phrase", (
        INPUT, one("DISABLE tr\u0131gger t ON dbo.Posts;"),
        out("ok", reasons=[f"variant 'a': {r_write('DISABLE TRIGGER')}", f"variant 'a': {R_FIRST}", f"variant 'a': {R_PARTFIRST}"])))
    ev("a-bracketed-text-after-disable-and-trigger-with-a-letter-outside-ascii-after-it-is-read-as-text", (
        dict(INPUT, original_sql=disable), one("DISABLE TRIGGER\u00e9, [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}", f"variant 'a': {R_PARTFIRST}"])))
    # The same for HINT after USE and the words of the write exceptions: USE h\u0131nt changes to a database of that name, and
    # MERGE jo\u0131n writes a table of that name (it needs a write word of the original, here UPDATE).
    ev("use-and-hint-with-a-dotless-i-is-refused", refused(ORIGINAL + ";\nUSE h\u0131nt;", R_USE))
    ev("use-and-a-name-of-hint-and-a-letter-outside-ascii-is-refused", refused(ORIGINAL + ";\nUSE hint\u00e9;", R_USE))
    ev("merge-and-join-with-a-dotless-i-is-a-merge-into-a-table", (
        dict(INPUT, original_sql="UPDATE dbo.Posts SET Score = 1 WHERE Id = 1;"),
        one("MERGE jo\u0131n AS t USING (SELECT Id = 1) AS s ON t.Id = s.Id WHEN MATCHED THEN UPDATE SET Score = 1;"),
        out("ok", reasons=[f"variant 'a': {r_write('MERGE')}"])))
    ev("insert-and-into-with-a-dotless-i-is-no-load-of-a-temp-table",
       refused("CREATE TABLE #t (Id int);\nINSERT \u0131nto #t SELECT p.Id FROM dbo.Posts AS p;", r_write("INSERT")))
    ev("drop-table-and-if-with-a-dotless-i-is-no-drop-of-a-temp-table", refused("CREATE TABLE #t (Id int);\nDROP TABLE \u0131f EXISTS #t;", r_write("DROP")))
    # #209 (field-1 review of PR 201, round 2, Lows 1 to 3): the hint word of each USE is tested, not only of the first, and each
    # letter of each word of a write exception is tested, the second word and the last letter too. The code was right.
    ev("use-hint-and-then-use-and-hint-with-a-dotless-i-is-refused",
       refused("SELECT 1 OPTION (USE HINT ('X'));\nUSE h\u0131nt;", R_USE))
    ev("drop-table-and-exists-with-a-long-s-inside-is-no-drop-of-a-temp-table",
       refused("CREATE TABLE #t (Id int);\nDROP TABLE IF EXI\u017fTS #t;", r_write("DROP")))
    ev("drop-table-and-exists-with-a-long-s-as-the-last-letter-is-no-drop-of-a-temp-table",
       refused("CREATE TABLE #t (Id int);\nDROP TABLE IF EXIST\u017f #t;", r_write("DROP")))
    # #209, item 1: SQL Server reads U+200B (zero width space) as white space. On SQL Server 2022, EXEC sys.sp_executesql
    # N'SELECT a = @a', N'@a sysname', then U+200B and [x] returns x, with a space before U+200B and without one. So the
    # bracketed text after it is text, as after a space or a no-break space (the controls). A variant that holds U+200B, or any
    # other format character, is refused for that too (rule 19): no other one was tried on a server.
    rt_one = dict(INPUT, original_sql="EXEC dbo.RunText N'x';")
    ev("a-bracketed-text-after-a-space-is-read-as-text", (
        rt_one, one("EXEC dbo.RunText [CHECKPOINT];"), out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    ev("a-bracketed-text-after-a-no-break-space-is-read-as-text", (
        rt_one, one("EXEC dbo.RunText\u00a0[CHECKPOINT];"), out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    ev("a-bracketed-text-after-a-space-and-a-zero-width-space-is-read-as-text", (
        rt_one, one("EXEC dbo.RunText \u200b[CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}", f"variant 'a': {R_FORMAT}"])))
    ev("a-bracketed-text-after-a-zero-width-space-with-no-space-is-read-as-text", (
        rt_one, one("EXEC dbo.RunText\u200b[CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}", f"variant 'a': {R_FORMAT}"])))
    ev("a-text-of-a-zero-width-space-only-is-empty", refused("\u200b", R_EMPTY))
    ev("a-double-quoted-name-before-a-zero-width-space-and-a-dot-is-a-piece-of-the-name", (
        dict(INPUT, original_sql="EXEC dbo.RunText N'SELECT 1';"), one("EXEC \"dbo\"\u200b.\"RunText\" N'SELECT 2';"),
        out("ok", reasons=[f"variant 'a': {R_FORMAT}"])))
    ev("a-bracketed-name-before-a-zero-width-space-and-an-equals-sign-is-an-alias", (
        dict(INPUT, original_sql="EXEC dbo.RunText N'x'; SELECT [a b] = 2;"), one("EXEC dbo.RunText N'x'; SELECT [a b]\u200b= 1;"),
        out("ok", reasons=[f"variant 'a': {R_FORMAT}"])))
    ev("a-word-joiner-is-refused", (
        rt_one, one("EXEC dbo.RunText \u2060[CHECKPOINT];"), out("ok", reasons=[f"variant 'a': {R_FORMAT}"])))
    ev("a-right-to-left-override-is-refused", (
        rt_one, one("EXEC dbo.RunText \u202e[CHECKPOINT];"), out("ok", reasons=[f"variant 'a': {R_FORMAT}"])))
    ev("a-text-over-the-limit-with-a-format-character-and-a-lone-mark-gets-both-reasons-too",
       refused("SELECT 1\u0301 AS a\ufeff, " + "2 AS b, " * 8 + "3 AS c;", "the text has 88 characters, the limit is 60", R_FORMAT,
               R_MARK), limits=with_limits(max_variant_chars=60))
    # #209, item 2: SQL Server reads a combining mark as part of the name before it. On SQL Server 2022, set with U+0301 as a
    # sysname value has n 4 and UNICODE 769 at its 4th character, and the batch set\u0301 1 fails with Msg 2812. So set\u0301 is a
    # bare word value, as sat is (the control), and a name as a first word. set in ASCII ends the call (the other control). The
    # same holds at each place that reads a word with \b or \w and lets a text pass when it finds one: the end of a phrase, of
    # HINT after USE and of JOIN after MERGE (field-1 review of PR 201, round 2), a variable in the arguments, and a sequence
    # name. A spacing mark (U+0903), an enclosing mark (U+20DD) and two marks are read the same way. A mark that follows no
    # letter, such as one after a space or a digit, was not run on a server, so it is refused (rule 20).
    rt_two = dict(INPUT, original_sql="EXEC dbo.RunText N'a', N'x';")
    read_as_text = out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}", f"variant 'a': {R_PARTFIRST}"])
    ev("a-bracketed-text-after-a-bare-word-with-a-combining-mark-is-read-as-text", (
        rt_two, one("EXEC dbo.RunText set\u0301, [CHECKPOINT];"), read_as_text))
    ev("a-bracketed-text-after-the-ascii-bare-word-sat-is-read-as-text", (
        rt_two, one("EXEC dbo.RunText sat, [CHECKPOINT];"), read_as_text))
    ev("set-in-ascii-ends-the-call-before-a-bracketed-name", (
        rt_two, one("EXEC dbo.RunText set, [CHECKPOINT];"), out("ok", [v("a", "EXEC dbo.RunText set, [CHECKPOINT];")])))
    ev("a-bracketed-text-after-a-bare-word-with-two-combining-marks-is-read-as-text", (
        rt_two, one("EXEC dbo.RunText set\u0301\u0301, [CHECKPOINT];"), read_as_text))
    ev("a-combining-mark-after-a-space-is-refused", (
        rt_two, one("EXEC dbo.RunText \u0301set, [CHECKPOINT];"), out("ok", reasons=[f"variant 'a': {R_MARK}"])))
    ev("a-bracketed-text-after-a-bare-word-with-a-spacing-mark-is-read-as-text", (
        rt_two, one("EXEC dbo.RunText set\u0903, [CHECKPOINT];"), read_as_text))
    ev("a-bracketed-text-after-a-bare-word-with-an-enclosing-mark-is-read-as-text", (
        rt_two, one("EXEC dbo.RunText set\u20dd, [CHECKPOINT];"), read_as_text))
    ev("a-first-word-with-a-combining-mark-is-a-name", (
        dict(INPUT, original_sql="SELECT 1;"), one("set\u0301 [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}", f"variant 'a': {R_FIRST}"])))
    ev("the-ascii-first-word-sat-is-a-name", (
        dict(INPUT, original_sql="SELECT 1;"), one("sat [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}", f"variant 'a': {R_FIRST}"])))
    ev("set-in-ascii-as-the-first-word-is-a-statement", (
        dict(INPUT, original_sql="SELECT 1;"), one("set [CHECKPOINT];"), out("ok", [v("a", "set [CHECKPOINT];")])))
    ev("a-bracketed-text-after-disable-and-trigger-with-a-combining-mark-is-read-as-text", (
        dict(INPUT, original_sql=disable), one("DISABLE TRIGGER\u0301, [CHECKPOINT];"), read_as_text))
    ev("use-and-hint-with-a-combining-mark-is-refused", refused(ORIGINAL + ";\nUSE hint\u0301;", R_USE))
    ev("merge-and-join-with-a-combining-mark-is-a-merge-into-a-table", (
        dict(INPUT, original_sql="UPDATE dbo.Posts SET Score = 1 WHERE Id = 1;"),
        one("MERGE JOIN\u0301 AS t USING (SELECT Id = 1) AS s ON t.Id = s.Id WHEN MATCHED THEN UPDATE SET Score = 1;"),
        out("ok", reasons=[f"variant 'a': {r_write('MERGE')}"])))
    ev("a-bracketed-text-after-an-ascii-variable-is-read-as-text", (
        rt_two, one("DECLARE @v int = 1;\nEXEC dbo.RunText @v, [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    ev("a-bracketed-text-after-a-variable-with-a-combining-mark-is-read-as-text", (
        rt_two, one("DECLARE @v\u0301 int = 1;\nEXEC dbo.RunText @v\u0301, [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    ev("a-combining-mark-after-a-number-is-refused", (
        rt_two, one("EXEC dbo.RunText 1\u0301, [CHECKPOINT];"), out("ok", reasons=[f"variant 'a': {R_MARK}"])))
    ev("a-combining-mark-after-a-superscript-two-is-refused", (
        rt_two, one("EXEC dbo.RunText x\u00b2\u0301, [CHECKPOINT];"), out("ok", reasons=[f"variant 'a': {R_PARTFIRST}",
                                                                              f"variant 'a': {R_MARK}",
                                                                              f"variant 'a': {R_NUMBER}"])))
    ev("a-combining-mark-after-a-roman-numeral-is-refused", (
        rt_two, one("EXEC dbo.RunText x\u2160\u0301, [CHECKPOINT];"), out("ok", reasons=[f"variant 'a': {R_PARTFIRST}",
                                                                              f"variant 'a': {R_MARK}",
                                                                              f"variant 'a': {R_NUMBER}"])))
    # A mark that follows a digit in the original ends the word there, as on main, so the original does not hold what comes
    # after it, and a variant that holds that is refused.
    ev("a-combining-mark-after-a-digit-in-a-bare-word-of-the-original-ends-the-word", (
        dict(INPUT, original_sql="EXEC dbo.RunText x1\u0301, [CHECKPOINT];"), one("EXEC dbo.RunText x, [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}", f"variant 'a': {R_PARTFIRST}"])))
    ev("a-combining-mark-after-a-digit-in-a-variable-of-the-original-ends-the-name", (
        dict(INPUT, original_sql="EXEC dbo.RunText @v1\u0301, [CHECKPOINT];"), one("EXEC dbo.RunText @v, [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    ev("next-value-for-a-sequence-name-with-a-combining-mark-is-another-sequence", (
        dict(INPUT, original_sql="SELECT NEXT VALUE FOR dbo.Seq AS n;"), one("SELECT NEXT VALUE FOR dbo.Seq\u0301 AS n;"),
        out("ok", reasons=[f"variant 'a': {R_SEQ}"])))
    # #203: names are compared with only the ASCII letters folded. casefold() folds the long s (U+017F) to s, and SQL Server 2022
    # takes the long s as itself: N'\u017fp_who' = N'sp_who' is 0 under the case-sensitive collation of the lab database, under
    # the case-insensitive ones that were tried, Turkish_CI_AS among them, and under Latin1_General_BIN2, and EXECUTE
    # dbo.qv_te\u017ft_\u017fp fails with Msg 2812 when only dbo.qv_test_sp exists. So a name with a long s is another name, at
    # each place that compares names: the procedure after EXEC, the first name, a sequence, the made #temp table and the
    # #temp table of an index, and the text of rule 2. A variant name with a long s is refused as not ASCII, and it is no
    # duplicate of the ASCII name. The ASCII letters still fold.
    ev("a-procedure-with-a-long-s-is-another-procedure", (
        dict(INPUT, original_sql="EXEC dbo.sp_who 1;"), one("EXEC dbo.\u017fp_who 2;"), out("ok", reasons=[f"variant 'a': {R_PROC}"])))
    ev("a-procedure-in-capitals-is-the-same-procedure", (
        dict(INPUT, original_sql="EXEC dbo.sp_who 1;"), one("EXEC dbo.SP_WHO 2;"), out("ok", [v("a", "EXEC dbo.SP_WHO 2;")])))
    ev("a-first-name-with-a-long-s-is-another-name", (
        dict(INPUT, original_sql="sp_who 1;"), one("\u017fp_who 2;"), out("ok", reasons=[f"variant 'a': {R_FIRST}"])))
    ev("a-first-word-with-a-long-s-that-is-the-first-word-of-the-original-is-that-name", (
        dict(INPUT, original_sql="\u017felect 1;"), one("\u017felect 2;"), out("ok", [v("a", "\u017felect 2;")])))
    ev("a-first-name-in-capitals-is-the-same-name", (
        dict(INPUT, original_sql="sp_who 1;"), one("SP_WHO 2;"), out("ok", [v("a", "SP_WHO 2;")])))
    ev("a-sequence-with-a-long-s-is-another-sequence", (
        dict(INPUT, original_sql="SELECT NEXT VALUE FOR dbo.seq AS n;"), one("SELECT NEXT VALUE FOR dbo.\u017feq AS m;"),
        out("ok", reasons=[f"variant 'a': {R_SEQ}"])))
    ev("a-sequence-in-capitals-is-the-same-sequence", (
        dict(INPUT, original_sql="SELECT NEXT VALUE FOR dbo.seq AS n;"), one("SELECT NEXT VALUE FOR dbo.SEQ AS m;"),
        out("ok", [v("a", "SELECT NEXT VALUE FOR dbo.SEQ AS m;")])))
    ev("an-index-on-a-temp-table-without-the-long-s-of-the-made-table-is-refused",
       refused("SELECT p.Id INTO #\u017f FROM dbo.Posts AS p;\nCREATE INDEX ix ON #s (Id);\nSELECT s.Id FROM #s AS s;",
               r_write("CREATE"), r_temp("U+017F")))
    ev("an-index-on-a-temp-table-with-a-long-s-that-the-made-table-lacks-is-refused",
       refused("SELECT p.Id INTO #s FROM dbo.Posts AS p;\nCREATE INDEX ix ON #\u017f (Id);\nSELECT s.Id FROM #s AS s;",
               r_write("CREATE"), r_temp("U+017F")))
    ev("an-index-on-a-temp-table-in-capitals-is-not-on-the-made-table",
       refused("SELECT p.Id INTO #s FROM dbo.Posts AS p;\nCREATE INDEX ix ON #S (Id);\nSELECT s.Id FROM #s AS s;", r_write("CREATE")))
    ev("the-original-with-a-long-s-in-a-name-is-not-the-original",
       refused("SELECT p.Id FROM dbo.Po\u017fts AS p WHERE p.OwnerUserId = 22656 ORDER BY p.Score DESC", r_object("dbo.Po\u017fts"), R_NONE))
    ev("a-variant-name-with-a-long-s-is-no-duplicate-of-the-ascii-name", (
        INPUT, ran({"variants": [v("pass", G1), v("pa\u017f\u017f", G2)]}),
        out("ok", [v("pass", G1)], reasons=[f"variant {'pa' + chr(0x17f) * 2!r}: {R_ASCII}"])))
    # #246 item 1 (field-1 review of PR 240, Low 1, plant P8 and input I4b): the dotted capital I (U+0130) and the Kelvin sign
    # (U+212A) in the name after EXEC. SQL Server 2022 takes each as itself: N'p_\u0130' = N'p_i' is 0 under
    # SQL_Latin1_General_CP1_CS_AS, SQL_Latin1_General_CP1_CI_AS and Latin1_General_BIN2 (1 under Turkish_CI_AS and
    # Latin1_General_100_CI_AI, where the check refuses more), N'p_\u212a' = N'p_k' is 0 under each of those five, and in a
    # database with SQL_Latin1_General_CP1_CS_AS, EXECUTE dbo.qv_p_\u0130 and EXECUTE dbo.qv_p_\u212a fail with Msg 2812 when
    # only dbo.qv_p_i and dbo.qv_p_k exist. So each is another procedure. A fold that takes U+0130 to i (plant P8), or the
    # Kelvin sign to k as casefold() does, passes the variant.
    ev("a-procedure-with-a-dotted-capital-i-is-another-procedure", (
        dict(INPUT, original_sql="EXEC dbo.p_i 1;"), one("EXEC dbo.p_\u0130 2;"), out("ok", reasons=[f"variant 'a': {R_PROC}"])))
    ev("a-procedure-with-a-kelvin-sign-is-another-procedure", (
        dict(INPUT, original_sql="EXEC dbo.p_k 1;"), one("EXEC dbo.p_\u212a 2;"), out("ok", reasons=[f"variant 'a': {R_PROC}"])))
    # #258 item 1 (field-1 review of PR 252, Low 1, plant P10 and inputs I13 and I13b): a full-width letter in the name after
    # EXEC is kept as written. On SQL Server 2022, N'\uff33' = N's' is 0 under SQL_Latin1_General_CP1_CS_AS, Latin1_General_BIN2
    # and Latin1_General_100_CI_AS_WS, and in a database with SQL_Latin1_General_CP1_CS_AS, EXECUTE dbo.qv_p_\uff33 fails with
    # Msg 2812 when only dbo.qv_p_s exists, so against dbo.p_s it is another procedure. Collations that ignore width read it as
    # S (N'\uff33' = N'S' is 1 under CS_AS and CI_AS, and EXECUTE dbo.qv_p_\uff33 runs dbo.qv_p_S), so there the check takes
    # two names for one and refuses more. A fold that takes U+FF33 to s (plant P10) passes both variants.
    ev("a-procedure-with-a-full-width-s-is-another-procedure-than-the-lower-case-s", (
        dict(INPUT, original_sql="EXEC dbo.p_s 1;"), one("EXEC dbo.p_\uff33 2;"), out("ok", reasons=[f"variant 'a': {R_PROC}"])))
    ev("a-procedure-with-a-full-width-s-is-another-procedure-than-the-capital-s", (
        dict(INPUT, original_sql="EXEC dbo.p_S 1;"), one("EXEC dbo.p_\uff33 2;"), out("ok", reasons=[f"variant 'a': {R_PROC}"])))
    # #210: in the original, a lock, write or INTO word counts only when SQL Server reads it as that word: the match is ASCII,
    # and so are the characters right before and after it. On SQL Server 2022, WITH (NOLOC\u212a) with the Kelvin sign, WITH
    # (READUNCOMM\u0131TTED) with a dotless i and WITH (NOLOCK\u0301) fail with error 321, and WITH (\u0301NOLOCK) with Msg 102 at
    # the mark, while SELECT NOLOC\u212a = 1, SELECT \u017fhutdown = 1 and SELECT NOLOCK\u0301 = 1 run and name a column. A mark
    # goes on the name before it (a\u0301b is one name). So none of these originals holds the word, and a variant with it is
    # refused, as it is against an original with no such word. In the variant every match still counts, so the variant with the
    # Kelvin sign is refused for NOLOCK.
    plain = dict(INPUT, original_sql="SELECT p.Id FROM dbo.Posts AS p WHERE p.Id = 1;")
    nolock_variant = "SELECT p.Id FROM dbo.Posts AS p WITH (NOLOCK) WHERE p.Id = 2;"
    ev("nolock-against-an-original-with-no-lock-word-is-refused", (
        plain, one(nolock_variant), out("ok", reasons=[f"variant 'a': {r_lock('NOLOCK')}"])))
    ev("nolock-against-an-original-with-nolock-and-a-kelvin-sign-is-refused", (
        dict(INPUT, original_sql="SELECT p.Id FROM dbo.Posts AS p WITH (NOLOC\u212a) WHERE p.Id = 1;"), one(nolock_variant),
        out("ok", reasons=[f"variant 'a': {r_lock('NOLOCK')}"])))
    ev("readuncommitted-against-an-original-with-a-dotless-i-in-it-is-refused", (
        dict(INPUT, original_sql="SELECT p.Id FROM dbo.Posts AS p WITH (READUNCOMM\u0131TTED) WHERE p.Id = 1;"),
        one("SELECT p.Id FROM dbo.Posts AS p WITH (READUNCOMMITTED) WHERE p.Id = 2;"),
        out("ok", reasons=[f"variant 'a': {r_lock('READUNCOMMITTED')}"])))
    ev("nolock-against-an-original-with-a-column-named-nolock-and-a-kelvin-sign-is-refused", (
        dict(INPUT, original_sql="SELECT NOLOC\u212a = p.Id FROM dbo.Posts AS p WHERE p.Id = 1;"), one(nolock_variant),
        out("ok", reasons=[f"variant 'a': {r_lock('NOLOCK')}"])))
    ev("nolock-against-an-original-with-nolock-and-a-combining-mark-after-it-is-refused", (
        dict(INPUT, original_sql="SELECT NOLOCK\u0301 = p.Id FROM dbo.Posts AS p WHERE p.Id = 1;"), one(nolock_variant),
        out("ok", reasons=[f"variant 'a': {r_lock('NOLOCK')}"])))
    ev("nolock-against-an-original-with-a-combining-mark-before-nolock-is-refused", (
        dict(INPUT, original_sql="SELECT x\u0301NOLOCK = p.Id FROM dbo.Posts AS p WHERE p.Id = 1;"), one(nolock_variant),
        out("ok", reasons=[f"variant 'a': {r_lock('NOLOCK')}"])))
    ev("nolock-against-an-original-with-nolock-after-a-no-break-space-is-refused", (
        dict(INPUT, original_sql="SELECT p.Id FROM dbo.Posts AS p WITH (\u00a0NOLOCK) WHERE p.Id = 1;"), one(nolock_variant),
        out("ok", reasons=[f"variant 'a': {r_lock('NOLOCK')}"])))
    ev("shutdown-against-an-original-with-a-column-named-shutdown-and-a-long-s-is-refused", (
        dict(INPUT, original_sql="SELECT \u017fhutdown = 1;"), one("SELECT 1;\nSHUTDOWN;"),
        out("ok", reasons=[f"variant 'a': {r_write('SHUTDOWN')}"])))
    ev("into-against-an-original-with-a-column-named-into-and-a-dotless-i-is-refused", (
        dict(INPUT, original_sql="SELECT p.Id AS \u0131nto FROM dbo.Posts AS p;"), one("SELECT p.Id INTO dbo.Copy FROM dbo.Posts AS p;"),
        out("ok", reasons=[f"variant 'a': {R_INTO}"])))
    ev("nolock-with-a-kelvin-sign-in-the-variant-is-refused", (
        plain, one("SELECT p.Id FROM dbo.Posts AS p WITH (NOLOC\u212a) WHERE p.Id = 2;"),
        out("ok", reasons=[f"variant 'a': {r_lock('NOLOCK')}"])))
    # #246 item 2 (field-1 review of PR 240, Low 2, plant P7 and input I3d): a look-alike lock word at index 0 of the original.
    # held_word() reads the character before the match from max(start - 1, 0). Without the max, the slice at index 0 starts at
    # the last character of the text, reads nothing, and the word counts. SQL Server 2022 fails SET TRANSACT\u0131ON ISOLATION
    # LEVEL READ UNCOMMITTED with Msg 195 (not a recognized SET option), and the SELECT after it in the batch does not run. So
    # the original sets no isolation level, and the variant that sets one is refused.
    ev("set-transaction-isolation-level-against-an-original-that-starts-with-it-and-a-dotless-i-is-refused", (
        dict(INPUT, original_sql="SET TRANSACT\u0131ON ISOLATION LEVEL READ UNCOMMITTED;\n"
                                 "SELECT p.Id FROM dbo.Posts AS p WHERE p.Id = 1;"),
        one("SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED;\nSELECT p.Id FROM dbo.Posts AS p WHERE p.Id = 2;"),
        out("ok", reasons=[f"variant 'a': {r_lock('SET TRANSACTION ISOLATION LEVEL')}"])))
    # #226 item 3 (field-1 review of PR 218, Low 3): a mark of plane 1 (U+1D165) and of plane 14 (U+E0100) after a letter goes on
    # the word, as a mark of plane 0 does. SQL Server 2022 fails both with Msg 102 at the mark, so the batch does not run.
    ev("a-bracketed-text-after-a-bare-word-with-a-mark-of-plane-1-is-read-as-text", (
        rt_two, one("EXEC dbo.RunText set\U0001d165, [CHECKPOINT];"), read_as_text))
    ev("a-bracketed-text-after-a-bare-word-with-a-mark-of-plane-14-is-read-as-text", (
        rt_two, one("EXEC dbo.RunText set\U000e0100, [CHECKPOINT];"), read_as_text))
    # #226 item 2 (field-1 review of PR 218, Low 2): Python reads U+00B2 as a word character, so a word right next to it is hidden
    # from the rules, and SQL Server 2022 ends the name at U+00B2 (Msg 102 at it in each shape below, and nothing was deleted). A
    # number that is no digit next to a letter, a digit, _ or another such number is refused (rule 21), anywhere, also in quoted
    # text and when the original holds it, and also on a text over the limit. U+2185 is a newer Nl, and SQL Server 2022 fails it
    # after a letter too. Alone between spaces it hides no word.
    ev("a-delete-right-after-a-letter-and-a-superscript-two-is-refused",
       (dict(INPUT, original_sql="SELECT 1 AS a;"), one("SELECT 1 AS a\u00b2DELETE FROM dbo.t1;"),
        out("ok", reasons=[f"variant 'a': {R_NUMBER}"])))
    ev("a-delete-after-a-superscript-two-and-a-digit-is-refused",
       (dict(INPUT, original_sql="SELECT 1 AS a;"), one("SELECT 1 AS a \u00b21DELETE FROM dbo.t1;"),
        out("ok", reasons=[f"variant 'a': {R_NUMBER}"])))
    ev("a-delete-right-before-a-superscript-two-is-refused",
       (dict(INPUT, original_sql="SELECT 1 AS a;"), one("SELECT 1 AS a;\nDELETE\u00b2 FROM dbo.t1;"),
        out("ok", reasons=[f"variant 'a': {R_NUMBER}"])))
    ev("a-delete-right-after-a-letter-and-a-newer-roman-numeral-is-refused",
       (dict(INPUT, original_sql="SELECT 1 AS a;"), one("SELECT 1 AS a\u2185DELETE FROM dbo.t1;"),
        out("ok", reasons=[f"variant 'a': {R_NUMBER}"])))
    ev("a-superscript-two-after-a-letter-in-quoted-text-is-refused-also-when-the-original-holds-it", (
        dict(INPUT, original_sql="SELECT p.Id FROM dbo.Posts AS p WHERE p.Title = N'm\u00b2';"),
        one("SELECT p.Id FROM dbo.Posts AS p WHERE p.Title = N'm\u00b2' OPTION (RECOMPILE);"),
        out("ok", reasons=[f"variant 'a': {R_NUMBER}"])))
    ev("a-superscript-two-between-spaces-is-not-refused",
       accepted("SELECT 1 AS a, \u00b2 AS b;"))
    over_number = "SELECT 1 AS a\u00b2b, " + "2 AS b, " * 8 + "3 AS c;"
    ev("a-text-over-the-limit-with-a-superscript-two-after-a-letter-gets-its-reason-too",
       refused(over_number, f"the text has {len(over_number)} characters, the limit is 60", R_NUMBER),
       limits=with_limits(max_variant_chars=60))
    ev("a-bare-word-with-a-dollar-is-one-word", (
        dict(INPUT, original_sql="EXEC dbo.RunText a$b;"), one("EXEC dbo.RunText N'a$b';"),
        out("ok", [v("a", "EXEC dbo.RunText N'a$b';")])))
    ev("output-and-null-in-lower-case-are-no-bare-word-arguments", (
        dict(INPUT, original_sql="EXEC dbo.RunText @a = 1 OUTPUT, NULL;"), one("EXEC dbo.RunText @a = 2 output, null;"),
        out("ok", [v("a", "EXEC dbo.RunText @a = 2 output, null;")])))
    ev("a-lower-case-n-before-a-text-is-no-bare-word-argument", (
        dict(INPUT, original_sql="EXEC dbo.RunText 1;"), one("EXEC dbo.RunText n'SELECT 1';"),
        out("ok", [v("a", "EXEC dbo.RunText n'SELECT 1';")])))
    ev("a-write-phrase-first-in-lower-case-reaches-only-the-write-rule", refused(
        "disable trigger all on dbo.Posts;\n" + G1, r_write("DISABLE TRIGGER")))
    # #187, field-2 review of PR 183, finding 5: white space and comments around a dot of the name of a call are part of the
    # name (SQL Server 2022 runs EXEC sys . sp_server_info 1 and EXEC sys /* a */ . /* b */ sp_server_info 1), so the bracketed
    # text after the name is text. The names of the calls still compare as one call: a variant that only changes the spaces
    # around a dot is the same call, and a name that differs after a spaced dot is another procedure.
    ev("a-bracketed-text-after-a-name-with-spaces-around-the-dot-is-read-as-text", (
        dict(INPUT, original_sql="EXEC dbo . RunText N'x';"), one("EXEC dbo . RunText [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    ev("a-bracketed-text-after-a-name-with-comments-around-the-dot-is-read-as-text", (
        dict(INPUT, original_sql="EXEC dbo /* a */ . /* b */ RunText N'x';"), one("EXEC dbo /* a */ . /* b */ RunText [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    ev("a-bracketed-text-after-a-system-procedure-name-with-spaces-around-the-dot-is-read-as-text", (
        dict(INPUT, original_sql="EXEC sys . sp_sqlexec N'x';"), one("EXEC sys . sp_sqlexec [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    ev("a-call-name-with-spaces-around-the-dot-is-the-same-call-as-the-name-with-none", (
        dict(INPUT, original_sql="EXEC dbo.RunText N'x', 1;"), one("EXEC dbo . RunText N'x', 2;"),
        out("ok", [v("a", "EXEC dbo . RunText N'x', 2;")])))
    ev("a-call-name-with-no-spaces-is-the-same-call-as-the-original-name-with-spaces-around-the-dot", (
        dict(INPUT, original_sql="EXEC dbo . RunText N'x', 1;"), one("EXEC dbo.RunText N'x', 2;"),
        out("ok", [v("a", "EXEC dbo.RunText N'x', 2;")])))
    ev("another-procedure-after-a-name-with-spaces-around-the-dot-is-refused", (
        dict(INPUT, original_sql="EXEC dbo . RunText N'x';"), one("EXEC dbo . DropIt N'x';"),
        out("ok", reasons=[f"variant 'a': {R_PROC}"])))
    # A line break is white space at a dot too, as a space is (#198, field-2 review of PR 186, finding 4).
    ev("a-bracketed-text-after-a-name-with-a-line-break-before-the-dot-is-read-as-text", (
        dict(INPUT, original_sql="EXEC dbo\n.RunText N'x';"), one("EXEC dbo\n.RunText [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    ev("another-procedure-after-a-name-with-a-line-break-before-the-dot-is-refused", (
        dict(INPUT, original_sql="EXEC dbo\n.RunText N'x';"), one("EXEC dbo\n.DropIt N'x';"),
        out("ok", reasons=[f"variant 'a': {R_PROC}"])))
    ev("a-number-with-a-leading-point-after-a-call-name-is-no-part-of-the-name", (
        dict(INPUT, original_sql="EXEC dbo.RunText 1, N'x';"), one("EXEC dbo.RunText .5, [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    # The name of a call that the end of the text cuts off goes on, here with a # that no piece of an argument holds, so only
    # the read of the whole name keeps the bracketed text after it an argument.
    ev("a-call-name-that-a-hash-cuts-off-is-read-on-for-its-arguments", (
        dict(INPUT, original_sql="EXEC dbo.p[a]#, [SELECT 1]"), one("EXEC dbo.p[a]#, [CHECKPOINT]"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))

    # #119, field-1 review of PR 118, finding 2: a money value is a currency symbol with an optional sign and digits, and a
    # - may stand before the symbol. Each is one argument, so the bracketed text after it is text. +$1 and $1e2 are refused by
    # SQL Server itself (Msg 102), so they have no case.
    def money_call(value):
        return (dict(INPUT, original_sql="EXEC dbo.RunText 1, N'x';"), one(f"EXEC dbo.RunText {value}, [CHECKPOINT];"),
                out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"]))
    ev("a-one-word-bracketed-text-after-a-plain-money-value-is-refused", money_call("$1"))
    ev("a-one-word-bracketed-text-after-a-money-value-with-a-plus-is-refused", money_call("$+1"))
    ev("a-one-word-bracketed-text-after-a-negative-money-value-is-refused", money_call("-$1"))
    ev("a-one-word-bracketed-text-after-a-lone-money-symbol-is-refused", money_call("$"))
    ev("a-one-word-bracketed-text-after-a-pound-value-is-refused", money_call(POUND + "1"))
    ev("a-one-word-bracketed-text-after-a-euro-value-is-refused", money_call(EURO + "1"))
    ev("a-one-word-bracketed-text-after-a-yen-value-is-refused", money_call(YEN + "1"))
    ev("a-one-word-bracketed-text-after-a-full-width-dollar-value-is-refused", money_call(FULL_DOLLAR + "1"))
    # #136 item 1: one case for each of the 34 symbols.
    for code in MONEY_SYMBOLS:
        ev(f"a-one-word-bracketed-text-after-the-money-symbol-u{code:04x}-is-refused", money_call(chr(code) + "1"))

    # #136 item 2 and #134 finding 1: a number is an argument of a call, whatever its form, so the bracketed text after it is
    # text. SQL Server reads 1e, 1.e, .5e and 1.5e as numbers (1ePRINT runs the PRINT, SQL Server 2025), and 1e+ too.
    for label, value in (("an-exponent", "1e5"), ("a-hex-number", "0x1F"), ("an-empty-hex-number", "0x"), ("a-bare-e", "1e"),
                         ("a-point-and-e", "1.e"), ("a-leading-point-and-e", ".5e"), ("a-decimal-and-e", "1.5e"),
                         ("a-capital-e", "1E"), ("an-e-and-a-plus", "1e+"), ("an-e-and-a-minus", "1e-")):
        ev(f"a-one-word-bracketed-text-after-{label}-is-refused", money_call(value))
    # A number with a leading point right after the name of a call reads as part of the name (white space before a dot joins
    # it), so the number argument is read after another argument here.
    ev("a-one-word-bracketed-text-after-a-leading-point-and-e-after-another-argument-is-refused", (
        dict(INPUT, original_sql="EXEC dbo.RunText 1, N'x';"), one("EXEC dbo.RunText 1, .5e, [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))

    # #134 finding 3: SQL Server reads a sign as a token of its own, so white space or a comment may stand between a sign and
    # its number, and that is one argument too.
    ev("a-one-word-bracketed-text-after-a-sign-and-a-space-and-a-number-is-refused", money_call("- 1"))
    ev("a-one-word-bracketed-text-after-a-sign-and-a-space-and-a-money-value-is-refused", money_call("- $1"))
    ev("a-one-word-bracketed-text-after-a-sign-and-a-pound-value-is-refused", money_call("- " + POUND + "1"))
    ev("a-one-word-bracketed-text-after-a-sign-and-a-comment-and-a-number-is-refused", money_call("-/**/1"))
    ev("a-one-word-bracketed-text-after-a-named-argument-with-a-sign-and-a-space-is-refused", money_call("@p = - 1"))
    ev("a-one-word-bracketed-text-after-a-plus-and-a-space-and-a-number-is-refused", money_call("+ 1"))

    # #119, field-2 review of PR 90 (after the merge), finding 4: five edges that no case covered.
    ev("an-open-transaction-by-set-implicit-transactions-on-in-the-middle-of-a-long-list-is-refused", refused(
        "SET NOCOUNT, ANSI_NULLS, IMPLICIT_TRANSACTIONS, XACT_ABORT, ARITHABORT ON;\n" + G1, R_OPEN))
    ev("an-open-transaction-by-a-set-list-with-comments-between-the-words-is-refused", refused(
        "SET /* a */ NOCOUNT /* b */ , IMPLICIT_TRANSACTIONS ON;\n" + G1, R_OPEN))
    ev("next-value-for-another-sequence-with-no-space-before-the-name-is-refused", (
        seq_in, one("SELECT NEXT VALUE FOR[dbo].[Other] AS n"), out("ok", reasons=[f"variant 'a': {R_SEQ}"])))
    ev("create-index-with-a-filter-on-two-lines-and-an-option-is-refused", refused(
        tp_make + "CREATE INDEX ix ON #posts (Id) WHERE Id > 1\nAND Score > 0 WITH (FILLFACTOR = 80);\n" + tp_read, r_write("CREATE")))
    ev("create-index-on-a-table-that-an-output-list-of-two-columns-loads-is-refused", refused(
        tp_make + "INSERT INTO #posts (Id) OUTPUT inserted.Id, inserted.Score INTO #other (Id, Score) SELECT 1;\n"
        "CREATE INDEX ix ON #other (Id);\n" + tp_read, r_write("CREATE")))
    # #119, field-2 finding 2: an OUTPUT word turns the next INTO #name into a load, and a ; or that INTO ends it.
    ev("create-index-on-a-table-made-by-select-into-after-an-output-clause-with-no-into-is-allowed", accepted(
        "CREATE TABLE #t (Id int);\nINSERT INTO #t (Id) OUTPUT inserted.Id;\n" + tp_into + "CREATE INDEX ix ON #posts (Id);\n" + tp_read))
    ev("create-index-on-a-table-made-by-create-table-after-an-output-clause-is-allowed", accepted(
        "CREATE TABLE #t (Id int);\nINSERT INTO #t (Id) OUTPUT inserted.Id\n" + tp_make + "CREATE INDEX ix ON #posts (Id);\n" + tp_read))
    ev("create-index-on-a-table-made-by-select-into-after-an-output-into-with-no-semicolon-is-allowed", accepted(
        "CREATE TABLE #t (Id int);\nINSERT INTO #t (Id) OUTPUT inserted.Id INTO #other (Id) SELECT 1\n" + tp_into + "CREATE INDEX ix ON #posts (Id);\n" + tp_read))

    # #119, field-2 finding 3: SQL Server takes $, # and @ inside a name, so dbo.Seq$2 is another sequence than dbo.Seq.
    for label, mark in (("a-dollar", "$"), ("a-hash", "#"), ("an-at-sign", "@")):
        ev(f"next-value-for-a-longer-sequence-name-with-{label}-is-refused", (
            seq_in, one(f"SELECT NEXT VALUE FOR dbo.Seq{mark}2 AS n"), out("ok", reasons=[f"variant 'a': {R_SEQ}"])))
    ev("next-value-for-a-dollar-in-the-same-sequence-name-is-allowed", (
        dict(INPUT, original_sql="SELECT NEXT VALUE FOR dbo.Seq$2 AS n, 1 AS x"), one("SELECT NEXT VALUE FOR dbo.Seq$2 AS n"),
        out("ok", [v("a", "SELECT NEXT VALUE FOR dbo.Seq$2 AS n")])))

    # #119, field-2 finding 1: SQL Server ends a number at the first character that cannot continue it, so a word right
    # after a number is a word of its own (1SET, 0x1SET, $1BEGIN, 1USE master and 1e1WAITFOR each run the keyword).
    def after_number(number, rest):
        return f"SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = {number}{rest}"
    ev("a-use-right-after-a-number-is-refused", refused(after_number("22656", "USE master;"), R_USE))
    ev("a-waitfor-right-after-a-number-is-refused", refused(after_number("22656", "WAITFOR DELAY '00:00:05';"), r_write("WAITFOR")))
    ev("a-begin-tran-right-after-a-number-is-refused", refused(after_number("22656", "BEGIN TRAN;"), R_OPEN))
    ev("a-set-implicit-transactions-on-right-after-a-number-is-refused", refused(
        after_number("1", "SET IMPLICIT_TRANSACTIONS ON;"), R_OPEN))
    ev("a-create-index-filter-with-an-option-right-after-a-number-is-refused", refused(
        tp_make + "CREATE INDEX ix ON #posts (Id) WHERE Id > 0WITH (MAXDOP = 64);\n" + tp_read, r_write("CREATE")))
    ev("a-use-right-after-a-decimal-number-is-refused", refused(after_number("1.5", "USE master;"), R_USE))
    ev("a-use-right-after-a-number-with-an-exponent-is-refused", refused(after_number("1e1", "USE master;"), R_USE))
    ev("a-use-right-after-a-number-with-a-signed-exponent-is-refused", refused(after_number("1.5E-3", "USE master;"), R_USE))
    ev("a-use-right-after-a-hex-number-is-refused", refused(after_number("0x1F", "USE master;"), R_USE))
    ev("a-use-right-after-an-upper-case-hex-number-is-refused", refused(after_number("0X1F", "USE master;"), R_USE))
    ev("a-use-right-after-a-number-with-a-leading-point-is-refused", refused(after_number(".5", "USE master;"), R_USE))
    ev("a-begin-tran-right-after-a-money-number-is-refused", refused(after_number("$1", "BEGIN TRAN;"), R_OPEN))
    ev("a-begin-tran-right-after-a-negative-money-number-is-refused", refused(after_number("$-1.5", "BEGIN TRAN;"), R_OPEN))
    ev("a-use-after-a-number-in-the-arguments-of-a-call-ends-the-arguments", (
        dict(INPUT, original_sql="EXEC dbo.RunText 1, N'x';"), one("EXEC dbo.RunText 1USE [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {R_USE}"])))
    # A digit inside a name stays in its name: a column, a table, a variable and a name with a $ in it hold a word after a digit.
    ev("a-word-after-a-digit-inside-a-name-is-allowed", accepted(
        "DECLARE @1use int = 0;\n"
        "SELECT p.Id AS id1use, p.Score AS score2waitfor, p.Score AS a$5use INTO #3begin FROM dbo.Posts AS p "
        "WHERE p.OwnerUserId = 22656 + @1use;\n"
        "SELECT x.id1use FROM #3begin AS x ORDER BY x.a$5use DESC, x.score2waitfor DESC;"))
    ev("a-word-after-a-digit-inside-a-name-after-a-hash-is-allowed", accepted(
        "SELECT p.Id AS id INTO #1use FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656;\nSELECT x.id FROM #1use AS x;"))
    ev("a-word-after-a-digit-inside-a-name-after-an-at-sign-is-allowed", accepted(
        "DECLARE @1use int = 0;\nSELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656 + @1use ORDER BY p.Score DESC;"))
    ev("a-word-after-a-digit-inside-a-name-after-a-dollar-is-allowed", accepted(
        "SELECT p.Id, p.Score AS a$1use FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656 ORDER BY a$1use DESC;"))

    # #134 finding 1 and #136 items 2 and 5: SQL Server reads 1e, 1.e, .5e, 1.5e and 1E as numbers with no exponent
    # digits, and 0x as an empty binary value, so the keyword right after each one runs (run on SQL Server 2025).
    for label, number in (("one-e", "1e"), ("a-capital-e", "1E"), ("a-point-and-e", "1.e"), ("a-leading-point-and-e", ".5e"),
                          ("a-decimal-and-e", "1.5e"), ("a-zero-and-e", "0e"), ("an-empty-hex", "0x")):
        ev(f"a-use-right-after-{label}-is-refused", refused(after_number(number, "USE master;"), R_USE))
    ev("a-set-implicit-transactions-on-right-after-a-bare-e-is-refused", refused(
        after_number("1e", "SET IMPLICIT_TRANSACTIONS ON;"), R_OPEN))
    ev("a-begin-tran-right-after-a-bare-capital-e-is-refused", refused(after_number("1E", "BEGIN TRAN;"), R_OPEN))
    ev("a-waitfor-right-after-a-bare-e-is-refused", refused(after_number("1e", "WAITFOR DELAY '00:00:05';"), r_write("WAITFOR")))
    ev("a-create-index-filter-with-an-option-right-after-a-bare-e-is-refused", refused(
        tp_make + "CREATE INDEX ix ON #posts (Id) WHERE Id > 0eWITH (MAXDOP = 64);\n" + tp_read, r_write("CREATE")))
    # SQL Server reads 1EXEC as 1E and then XEC (Msg 102), so it runs nothing, and the text is not a call.
    ev("an-exec-right-after-a-number-is-read-as-an-exponent-and-a-word", accepted(after_number("1", "EXEC sp_who;")))
    # #144 field-1 finding 3b: a money constant takes no exponent. On SQL Server 2025, DECLARE @x money = $1ePRINT 'probe'; and
    # DECLARE @x money = $1.5ePRINT 'probe'; each fail with Msg 102 near 'ePRINT', so nothing runs and the text after them is
    # not a keyword. The check does not read an exponent after a money constant, as the server does not.
    ev("a-use-right-after-a-money-number-and-e-is-accepted", accepted(after_number("$1e", "USE master;")))
    ev("a-use-right-after-a-money-decimal-and-e-is-accepted", accepted(after_number("$1.5e", "USE master;")))
    # #159 item 1, from #144 field-1 finding 2: a money constant that starts with a point takes no exponent either. SQL Server
    # 2022 stops $.5eUSE master; at Msg 102 near eUSE, as it does $1e.
    ev("a-use-right-after-a-money-decimal-with-no-leading-digit-and-e-is-accepted", accepted(after_number("$.5e", "USE master;")))
    ev("a-use-after-a-bare-e-in-the-arguments-of-a-call-ends-the-arguments", (
        dict(INPUT, original_sql="EXEC dbo.RunText 1, N'x';"), one("EXEC dbo.RunText 1eUSE [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {R_USE}"])))
    # #162 item 1 (field-2 review of PR 144): the sign of an exponent can be the first - of --. On SQL Server 2025,
    # DECLARE @x float = 1e--1; PRINT 'a'; SELECT x = @x; prints a and returns 0, so the server reads 1e- and then a minus, and
    # the - after it does not start a comment. The first text runs USE on its line, and the second opens quoted text at the
    # first --' and runs USE on its middle line.
    ev("a-use-after-a-bare-e-and-two-minus-signs-on-one-line-is-refused", refused(after_number("1e", "--1; USE master;"), R_USE))
    ev("a-quote-after-a-bare-e-and-two-minus-signs-opens-quoted-text", accepted(after_number("1e", "--'\nUSE master;\n--'")))
    # A currency symbol takes the sign after it with no digit, as the exponent does. On SQL Server 2025, SELECT $--1 AS a SELECT 2
    # AS b runs both statements, with a dollar sign and with a pound sign, so the two minus signs are a sign and a minus and the
    # rest of the line is code. $+--1 reads $+ and then a comment, so the second statement of that text does not run. A $ that ends
    # a name (a$--1) is part of the name, and the minus signs after it are a comment.
    ev("a-use-after-a-dollar-sign-and-two-minus-signs-on-one-line-is-refused", refused(after_number("$", "--1; USE master;"), R_USE))
    ev("a-use-after-a-pound-sign-and-two-minus-signs-on-one-line-is-refused", refused(after_number(POUND, "--1; USE master;"), R_USE))
    ev("a-use-after-a-euro-sign-and-two-minus-signs-on-one-line-is-refused", refused(after_number(EURO, "--1; USE master;"), R_USE))
    ev("a-use-after-a-dollar-sign-and-a-plus-sign-and-two-minus-signs-is-a-comment", accepted(after_number("$+", "--1; USE master;")))
    ev("a-use-after-a-pound-sign-and-a-plus-sign-and-two-minus-signs-is-a-comment", accepted(after_number(POUND + "+", "--1; USE master;")))
    ev("a-use-after-a-dollar-sign-in-a-name-and-two-minus-signs-is-a-comment", accepted(
        "SELECT p.Id AS a$--1; USE master;\nFROM dbo.Posts AS p WHERE p.OwnerUserId = 1;"))
    # PR 32 review, round 1. A $ that follows a letter and a combining mark is part of the name, as the mark is (#209, #226), so
    # the minus signs after it are a comment. Python's \w does not match a mark, so the name test reads the mark as the scanner's
    # name class does.
    ev("a-use-after-a-dollar-sign-after-a-letter-and-a-mark-and-two-minus-signs-is-a-comment", accepted(
        "SELECT p.Id AS a" + COMBINING_ACUTE + "$--1; USE master;\nFROM dbo.Posts AS p WHERE p.OwnerUserId = 1;"))
    ev("a-use-after-a-dollar-sign-after-a-letter-and-a-spacing-mark-and-two-minus-signs-is-a-comment", accepted(
        "SELECT p.Id AS a" + chr(0x903) + "$--1; USE master;\nFROM dbo.Posts AS p WHERE p.OwnerUserId = 1;"))
    ev("a-use-after-a-dollar-sign-after-two-marks-and-two-minus-signs-is-a-comment", accepted(
        "SELECT p.Id AS a" + COMBINING_ACUTE + COMBINING_ACUTE + "$--1; USE master;\nFROM dbo.Posts AS p WHERE p.OwnerUserId = 1;"))
    ev("a-use-after-a-dollar-sign-after-a-digit-inside-a-name-and-two-minus-signs-is-a-comment", accepted(
        "SELECT p.Id AS a1$--1; USE master;\nFROM dbo.Posts AS p WHERE p.OwnerUserId = 1;"))
    # The server ends a number at a $ and reads a money constant with a sign, so the minus signs are not a comment when the $
    # follows a number: run on SQL Server 2025, SELECT TOP 1$--1 AS a SELECT 2 AS b returns -1 and runs the second statement, and
    # SELECT 0x1$--1 AS a and SELECT 1e$--1 AS a fail near $- (Msg 102).
    ev("a-use-after-a-number-then-a-dollar-sign-and-two-minus-signs-is-refused", refused(
        "SELECT TOP 1$--1 AS a; USE master;", R_USE))
    ev("a-use-after-a-hex-number-then-a-dollar-sign-and-two-minus-signs-is-refused", refused(
        after_number("0x1$", "--1; USE master;"), R_USE))
    ev("a-use-after-a-decimal-number-then-a-dollar-sign-and-two-minus-signs-is-refused", refused(
        after_number("1.5$", "--1; USE master;"), R_USE))
    ev("a-use-after-a-name-that-starts-with-a-number-then-a-dollar-sign-and-two-minus-signs-is-a-comment", accepted(
        after_number("1abc$", "--1; USE master;")))
    ev("a-use-after-a-bare-e-then-a-dollar-sign-and-two-minus-signs-is-refused", refused(
        after_number("1e$", "--1; USE master;"), R_USE))
    ev("a-use-after-a-pound-sign-after-a-letter-and-two-minus-signs-is-refused", refused(
        "SELECT 1 AS a" + POUND + "--1; USE master;", R_USE))
    # A money constant takes no exponent, with any symbol: SELECT $1e1, and the same with U+00A3 POUND SIGN or U+20AC EURO SIGN in place of the $, each return the column e with the
    # value 1, and SELECT $1e--1 AS a SELECT 2 AS b and the same with U+00A3 run the first statement only, so the minus signs after the
    # e are a comment.
    ev("a-use-after-a-dollar-amount-and-e-and-two-minus-signs-is-a-comment", accepted(after_number("$1e", "--1; USE master;")))
    ev("a-use-after-a-pound-amount-and-e-and-two-minus-signs-is-a-comment", accepted(after_number(POUND + "1e", "--1; USE master;")))
    ev("a-use-after-a-euro-amount-and-e-and-two-minus-signs-is-a-comment", accepted(after_number(EURO + "1e", "--1; USE master;")))
    ev("a-use-right-after-a-pound-amount-and-e-is-accepted", accepted(after_number(POUND + "1e", "USE master;")))
    ev("a-use-right-after-a-pound-amount-is-refused", refused(after_number(POUND + "1", "USE master;"), R_USE))
    # PR 32 review, round 2, Low B: the sign is part of the money constant, so the e after a signed pound amount is a word of its
    # own and the USE that follows it is joined to that word. Without the sign in the money pattern the scanner reads a lone symbol
    # and then a number with an exponent, and refuses the USE.
    ev("a-use-right-after-a-signed-pound-amount-and-e-is-accepted", accepted(after_number(POUND + "-1e", "USE master;")))
    # A lone currency symbol ends a constant as a number does, so a $ right after it starts the next constant and the two minus
    # signs after that $ are a sign and a minus, not a comment. On SQL Server 2025, SELECT $$--1 AS a SELECT 2 AS b fails near $-,
    # so the server reads $ and then $-. Read as a name (a$$), the minus signs were a comment and the USE that follows was never read.
    ev("a-use-after-two-dollar-signs-and-two-minus-signs-on-one-line-is-refused", refused(after_number("$$", "--1; USE master;"), R_USE))
    ev("a-use-after-three-dollar-signs-and-two-minus-signs-on-one-line-is-refused", refused(after_number("$$$", "--1; USE master;"), R_USE))
    ev("a-use-after-a-pound-sign-a-dollar-sign-and-two-minus-signs-on-one-line-is-refused", refused(
        after_number(POUND + "$", "--1; USE master;"), R_USE))
    ev("a-use-after-a-dollar-sign-and-a-space-and-a-dollar-sign-and-two-minus-signs-is-refused", refused(
        after_number("$ $", "--1; USE master;"), R_USE))
    ev("a-use-after-a-name-that-ends-in-two-dollar-signs-and-two-minus-signs-is-a-comment", accepted(
        "SELECT p.Id AS a$$--1; USE master;\nFROM dbo.Posts AS p WHERE p.OwnerUserId = 1;"))

    # #134 finding 4 (field-2): digits and exponents of two characters, a letter that is not ASCII, a longer sequence name of
    # one part and a line break that does not end an OUTPUT clause.
    ev("a-use-right-after-a-number-with-a-two-digit-exponent-is-refused", refused(after_number("1e10", "USE master;"), R_USE))
    ev("a-use-right-after-a-number-with-two-decimals-is-refused", refused(after_number("1.55", "USE master;"), R_USE))
    ev("a-word-after-two-digits-inside-a-name-is-allowed", accepted(
        "SELECT p.Id AS id12use FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656 ORDER BY p.Score DESC;"))
    ev("a-word-after-a-digit-after-a-non-ascii-letter-is-allowed", accepted(
        "SELECT p.Id AS " + E_ACUTE + "1use FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656 ORDER BY p.Score DESC;"))
    ev("next-value-for-a-longer-one-part-sequence-name-with-a-dollar-is-refused", (
        dict(INPUT, original_sql="SELECT NEXT VALUE FOR Seq AS n, 1 AS x"), one("SELECT NEXT VALUE FOR Seq$2 AS n"),
        out("ok", reasons=[f"variant 'a': {R_SEQ}"])))
    ev("create-index-on-a-table-that-an-output-into-on-the-next-line-loads-is-refused", refused(
        tp_make + "INSERT INTO #posts (Id) OUTPUT inserted.Id\nINTO #other (Id) SELECT 1;\nCREATE INDEX ix ON #other (Id);\n" + tp_read,
        r_write("CREATE")))

    # #136 item 2c: a lone . is not a number. After a bracketed schema it would put a space before the procedure name, and the
    # name of the call would be the schema alone. Since #187 the name takes the white space around a dot, so field-1's plant 37
    # for it is gone. A lone . read as a number still moves some answers: before an e it is the number .e, so .EXEC loses its
    # write word. Each text of that kind that field-2 read in a fuzz is one that SQL Server refuses, so the plant changes no
    # answer of a text that runs, as far as that read goes (#198, field-2 review of PR 186, finding 5). The case stays as the
    # answer for the name.
    ev("exec-of-another-procedure-after-a-bracketed-schema-is-refused", (
        dict(INPUT, original_sql="EXEC [dbo].RunText @v = 1;"), one("EXEC [dbo].DropIt @v = 1;"),
        out("ok", reasons=[f"variant 'a': {R_PROC}"])))

    # #134 finding 2: the read of the arguments of a call takes time that doubles with each piece of a value, when the text after
    # the last call does not fit the arguments (here a ; and a SELECT). Each text holds 18 to 20 pieces, and the bound is a
    # tenth of a second.
    def slow_call(value):
        sql = (f"EXEC dbo.RunText @v = {value};\nSELECT p.Id AS [Post Id] FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656;")
        return (dict(INPUT, original_sql="EXEC dbo.RunText @v = 1;"), one(sql), out("ok", [v("a", sql)]))
    ev("a-long-value-of-digits-in-a-call-is-read-in-a-tenth-of-a-second", slow_call("1" * 20), bound=SLOW_BOUND)
    ev("many-variable-names-with-a-digit-in-a-call-are-read-in-a-tenth-of-a-second", slow_call("@a1" * 18), bound=SLOW_BOUND)
    ev("many-signed-numbers-in-a-call-are-read-in-a-tenth-of-a-second", slow_call("-1" * 18), bound=SLOW_BOUND)
    ev("a-long-value-of-digits-and-points-in-a-call-is-read-in-a-tenth-of-a-second", slow_call("1." * 18 + "1"), bound=SLOW_BOUND)
    # #162 item 2 (field-2 review of PR 144): white space, signs and money symbols repeat in an argument list too.
    ev("a-long-run-of-spaces-in-a-call-is-read-in-a-tenth-of-a-second", slow_call("1" + " " * 20 + "1"), bound=SLOW_BOUND)
    ev("many-signs-in-a-call-are-read-in-a-tenth-of-a-second", slow_call("+-" * 10 + "1"), bound=SLOW_BOUND)
    ev("many-money-symbols-in-a-call-are-read-in-a-tenth-of-a-second", slow_call("$" * 21), bound=SLOW_BOUND)
    ev("many-signed-money-symbols-in-a-call-are-read-in-a-tenth-of-a-second", slow_call("-$" * 19), bound=SLOW_BOUND)

    # #162 item 3: each bracketed argument of a call is read from the end of the one before it. 2000 arguments make 24016
    # characters, under the ceiling of 50000. The case counts the characters that CALL_ARGUMENTS reads (the length of the text
    # minus the start of each read), so it fails on the work and not on the time of a busy machine: the sum is at most 4 times
    # the text when each read starts where the one before stopped, and about 1000 times when each starts at the call
    # (#162, field-1 review of PR 169, finding 2). The wall-clock bound of 10 s is a loose second check: read from the start of
    # the call each time, the check takes 3.5 s on this text, so the count is what tells the two reads apart.
    long_call = "EXEC dbo.RunText " + ", ".join(["[SELECT 1]"] * 2000) + ";"
    ev("many-bracketed-arguments-in-a-call-are-read-in-step-with-the-text", (
        dict(INPUT, original_sql="EXEC dbo.RunText @v = 1;"), one(long_call), out("ok", [v("a", long_call)])),
       limits=with_limits(max_variant_chars=50000), bound=10.0, work=(20, len(long_call)))
    # #180: a bare word argument is read from the end of the one before it too, so 2000 of them make about as many characters of
    # reading as the text holds, and read from the start of the call each time they would make millions. The word is x, because a
    # word of CALL_ENDING_WORDS such as SELECT is no argument and is not read as one (#187). The limit of 40 holds a read in step
    # with the text: 2000 words (6016 characters) count 192,212 characters of reading, which is 31.95 times the text, and 8000
    # words (24,016 characters, 4 times the text) count 768,212, which is 31.99 times the text, and field-2 measured the same
    # multiple at 1000, 2000 and 4000 words. The multiple does not grow with the text: each word costs the same reading at both
    # sizes (about 96 characters, from CALL_ARGUMENTS, CALL_START and the pieces), and a word of one character with its two
    # separators is 3 characters of text, so the multiple is high. A longer word gives a lower one.
    long_words = "EXEC dbo.RunText " + ", ".join(["x"] * 2000) + ";"
    ev("many-bare-word-arguments-in-a-call-are-read-in-step-with-the-text", (
        dict(INPUT, original_sql="EXEC dbo.RunText @v = 1;"), one(long_words), out("ok", reasons=[f"variant 'a': {R_PARTFIRST}"])),
       limits=with_limits(max_variant_chars=50000), bound=10.0, work=(40, len(long_words)))
    # #170: the other reads of a name are made from the end of the text, so 2000 names make about as many characters of reading
    # as the text holds. field-2 measured SELECT [a b], [a b], ... at 0.45 s for 10 KB, 5.4 s for 40 KB and 29.5 s for 100 KB.
    # ALIAS_BEFORE read the whole text for each name, the check for a dot before a name read back through every blank piece
    # ("" "" ""), and the name of a call with no white space (EXEC a[a][a]) was matched again from the call for each name.
    select_names = "SELECT " + ", ".join(["[a b]"] * 2000)
    ev("many-bracketed-names-in-a-select-list-are-read-in-step-with-the-text", accepted(select_names),
       limits=with_limits(max_variant_chars=50000), bound=10.0, work=(20, len(select_names)))
    blank_names = "SELECT " + " ".join(['""'] * 2000)
    ev("many-empty-double-quoted-names-are-read-in-step-with-the-text", accepted(blank_names),
       limits=with_limits(max_variant_chars=50000), bound=10.0, work=(20, len(blank_names)))
    long_name = "EXEC a" + "[a]" * 2000
    ev("a-call-name-of-many-bracketed-parts-is-read-in-step-with-the-text", (
        INPUT, one(long_name), out("ok", reasons=[f"variant 'a': {r_write('EXEC')}", f"variant 'a': {R_PARTFIRST}"])),
       limits=with_limits(max_variant_chars=50000), bound=10.0, work=(20, len(long_name)))

    # #170 (field-1 review of PR 186, finding 1): the first name of a text that runs through its bracketed parts to the end of the
    # text was matched again from the start of the text for each part, so a call with no EXEC took time in step with the square
    # of the text. Three shapes: a name with brackets at the start, after a word, and after EXEC with no white space (no call
    # start). The answers are the ones that the same texts gave before. Each case counts 12 to 16 times its text, with the reads
    # of BARE_TAIL and CALL_START_TAIL in the count (#198), and a read from the start of the text for each name counts 2800 to
    # 4700 times.
    bare_names = "[a]" * 2000
    ev("a-first-name-of-many-bracketed-parts-is-read-in-step-with-the-text", refused(bare_names, R_FIRST, R_PARTFIRST),
       limits=with_limits(max_variant_chars=50000), bound=10.0, work=(20, len(bare_names)))
    word_names = "x" + "[a b]" * 2000
    ev("a-first-word-and-many-bracketed-parts-is-read-in-step-with-the-text", refused(word_names, R_FIRST, R_PARTFIRST),
       limits=with_limits(max_variant_chars=50000), bound=10.0, work=(20, len(word_names)))
    exec_names = "EXEC" + "[a]" * 2000
    ev("exec-with-no-space-and-many-bracketed-parts-is-read-in-step-with-the-text", refused(exec_names, r_write("EXEC"), R_PARTFIRST),
       limits=with_limits(max_variant_chars=50000), bound=10.0, work=(20, len(exec_names)))
    # The word test reads the start of a first name only, so a name that goes on past the longest word is no word: a word of the
    # longest length with a letter after it is a name, and with a space after it is the word, which makes [a] a bracketed name
    # and no part of a call.
    longest = "OPENDATASOURCE"
    ev("a-first-name-that-starts-with-the-longest-statement-word-is-a-name", refused(longest + "x [a]", R_FIRST, R_PARTFIRST))
    ev("a-first-name-of-the-longest-statement-word-is-a-statement", refused(
        longest + " [a]; EXEC dbo.x 1", r_write("EXEC"), r_write(longest)))
    # The start that is kept goes on past the longest word as the name runs on through its parts (#170, field-2 review of PR 186,
    # round 2, finding 2, plant B3).
    ev("a-first-name-that-runs-on-past-the-longest-statement-word-is-a-name", refused(
        longest + "[a][CHECKPOINT]; EXEC dbo.x 1", r_write("EXEC"), r_write(longest), r_write("CHECKPOINT")))
    # #170 (field-1 review of PR 186, round 2, finding 3): a first name is read on over a character that CALL_ARGUMENTS does not
    # read, so the end of the name and the mark that it may run on matter here. The names of the work cases run on over brackets
    # alone, which CALL_ARGUMENTS reads too, so no answer of those moves with the end of the name.
    ev("a-first-name-read-on-over-a-slash-between-brackets-keeps-its-reasons", refused(
        "x[a]/[b]/[CHECKPOINT]", r_write("CHECKPOINT"), R_FIRST, R_PARTFIRST))
    ev("a-first-name-read-on-over-a-percent-sign-between-brackets-keeps-its-reasons", refused(
        "x[a]%[b]%[CHECKPOINT]", r_write("CHECKPOINT"), R_FIRST, R_PARTFIRST))

    # #170 (field-1 review of PR 186, round 2, finding 1): a text with no first name (a , ( ) or = after the white space and
    # semicolons) was matched again from the start for each bracketed part, and the match read the whole run of white space and
    # semicolons each time. The read notes that no name can come, and answers False from then on. Three of the cases count 12.66
    # times their text, the case with bare words counts 16.87 times, and a read from the start for each part counts 8400 to
    # 14,700 times. The control starts with the ( and needs one read only, and it counts 15.46 times its text, so most of each
    # count is the reads of the rest of the check (#198, field-2 review of PR 186, finding 5). A run that reaches the end of the
    # text may still be followed by a name, so the text after it is read from where the run ended.
    def nameless(run, stop, rest):
        text = run * 4000 + stop + rest
        return refused(text, R_FIRST), dict(limits=with_limits(max_variant_chars=50000), bound=10.0, work=(20, len(text)))
    for label, run, stop, rest in (("spaces-then-a-bracket-then-bracketed-parts", " ", "(", "[a]" * 2000),
                                   ("line-breaks-then-a-comma-then-bracketed-parts", "\n", ",", "[a]" * 2000),
                                   ("semicolons-then-an-equals-then-bracketed-parts", ";", "=", "[a]" * 2000),
                                   ("spaces-then-a-bracket-then-bare-words", " ", "(", " x" * 3000)):
        case, kw = nameless(run, stop, rest)
        ev(f"a-text-with-no-first-name-after-{label}-is-read-in-step-with-the-text", case, **kw)
    control = "(" + " " * 4000 + "[a]" * 2000
    ev("a-text-that-starts-with-a-bracket-and-then-many-bracketed-parts-is-read-in-step-with-the-text", refused(control, R_FIRST),
       limits=with_limits(max_variant_chars=50000), bound=10.0, work=(20, len(control)))
    ev("a-first-name-that-follows-a-run-of-white-space-and-semicolons-is-found", refused(" ;" * 20 + "x [CHECKPOINT]", r_write("CHECKPOINT"), R_FIRST))

    # #187 (field-1 review of PR 186, finding 2, and field-2 review of PR 183, finding 5): white space and comments around a dot
    # of the first name of a text with no EXEC are part of the name, as they are after EXEC. SQL Server 2022 runs the batch
    # sys /**/ . /**/ sp_server_info 1. The first piece alone is what the word tests read, so SELECT .5 is no name (the bracketed text is read as text only when a procedure runs, so the text holds an EXEC).
    ev("a-bracketed-text-after-a-first-name-with-spaces-around-the-dot-is-read-as-text", (
        dict(INPUT, original_sql="dbo . RunText N'x'"), one("dbo . RunText [CHECKPOINT]"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    ev("a-bracketed-text-after-a-first-name-with-a-comment-before-the-dot-is-read-as-text", (
        dict(INPUT, original_sql="dbo/**/.RunText N'x'"), one("dbo/**/.RunText [CHECKPOINT]"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    ev("a-bracketed-text-after-a-first-name-with-a-bracketed-part-and-spaces-around-the-dot-is-read-as-text", (
        dict(INPUT, original_sql="dbo[a]x . RunText N'x'"), one("dbo[a]x . RunText [CHECKPOINT]"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    ev("a-select-and-a-number-with-a-leading-point-is-no-call", (
        dict(INPUT, original_sql="SELECT 1; EXEC dbo.RunText 1"), one("SELECT .5 [CHECKPOINT]; EXEC dbo.RunText 1"),
        out("ok", [v("a", "SELECT .5 [CHECKPOINT]; EXEC dbo.RunText 1")])))
    # #196 (field-1 review of PR 186, round 4, finding 1): the first piece grows only while it runs to the end of the text. Here
    # the first read joins .5 to SELECT, so the piece SELECT does not run to the end, and the brackets after .5 go on the name,
    # not on SELECT. A first piece that grew to SELECT[] would be no statement word, and [CHECKPOINT] would be read as an argument.
    ev("a-select-and-a-number-with-a-leading-point-and-two-bracketed-names-is-no-call", (
        dict(INPUT, original_sql="SELECT 1; EXEC dbo.RunText 1"), one("SELECT .5[a][b], [CHECKPOINT]; EXEC dbo.RunText 1"),
        out("ok", [v("a", "SELECT .5[a][b], [CHECKPOINT]; EXEC dbo.RunText 1")])))

    # #187 (field-1 review of PR 186, finding 2): a statement that follows a call with no ; before it, in each shape that the
    # review lists. The original holds the same texts with N'x' where the variant holds the bracket or the word. A text with no
    # white space between the two calls reads the second call after a bracketed name or a quoted text. The first call of the
    # last two has no EXEC.
    def second_call(first, second, original_second, *reasons):
        return (dict(INPUT, original_sql=first + original_second), one(first + second),
                out("ok", reasons=[f"variant 'a': {r}" for r in reasons]))
    call = "EXEC dbo.RunText [CHECKPOINT];"
    orig = "EXEC dbo.RunText N'x';"
    ev("a-bracketed-text-in-a-call-right-after-a-bracketed-name-is-read-as-text", second_call("[a]", call, orig, r_write("CHECKPOINT")))
    ev("a-bracketed-text-in-a-call-right-after-a-quoted-text-is-read-as-text", second_call("N'a'", call, orig, r_write("CHECKPOINT")))
    ev("a-bracketed-text-in-a-second-call-after-a-tab-is-read-as-text", second_call("EXEC dbo.RunText 1\t", call, orig, r_write("CHECKPOINT")))
    ev("a-bracketed-text-in-a-second-call-after-a-line-comment-is-read-as-text", second_call("EXEC dbo.RunText 1 -- c\n", call, orig, r_write("CHECKPOINT")))
    ev("a-bracketed-text-in-a-second-call-after-a-block-comment-is-read-as-text", second_call("EXEC dbo.RunText 1/**/", call, orig, r_write("CHECKPOINT")))
    ev("a-bracketed-text-in-a-second-call-with-a-return-code-is-read-as-text", second_call(
        "EXEC dbo.RunText 1\n", "EXEC @r = dbo.RunText [CHECKPOINT];", "EXEC @r = dbo.RunText N'x';", r_write("CHECKPOINT")))
    ev("a-bracketed-text-in-a-call-after-a-call-with-no-exec-is-read-as-text", second_call("dbo.RunText 1\n", call, orig, r_write("CHECKPOINT")))
    ev("a-bracketed-procedure-name-in-a-second-call-is-refused", second_call(
        "EXEC dbo.RunText 1\n", "EXEC dbo.RunText [sp_updatestats];", orig, R_PARTFIRST))
    # #187 (field-1 review of PR 186, round 3, finding 4): SEND and RECEIVE start a statement but SQL Server does not reserve them,
    # so it takes either as a value, and the arguments after it are read. On SQL Server 2022, EXEC sys.sp_who receive takes receive
    # as its value. The last case is G4: SET, a reserved word, after the arguments of a call starts the next statement and is no
    # argument.
    ev("a-bracketed-text-after-send-in-a-call-is-read-as-text", (
        dict(INPUT, original_sql="EXEC dbo.RunText send, N'x';"), one("EXEC dbo.RunText send, [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    ev("a-bracketed-text-after-receive-in-a-call-is-read-as-text", (
        dict(INPUT, original_sql="EXEC dbo.RunText receive, N'x';"), one("EXEC dbo.RunText receive, [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    ev("a-bracketed-text-after-send-and-a-parameter-name-is-read-as-text", (
        dict(INPUT, original_sql="EXEC dbo.RunText @a = send, @b = N'x';"), one("EXEC dbo.RunText @a = send, @b = [CHECKPOINT];"),
        out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
    ev("a-set-on-the-line-after-a-call-is-no-argument-of-the-call", (
        dict(INPUT, original_sql="EXEC dbo.a 1\nSET NOCOUNT ON;"), one("EXEC dbo.a 1\nSET NOCOUNT OFF;"),
        out("ok", [v("a", "EXEC dbo.a 1\nSET NOCOUNT OFF;")])))
    # #196 (field-1 review of PR 186, round 4, finding 2): DECLARE, USE and MERGE end a call too. Read as an argument, the word
    # would make the words after it arguments, and each of them a part that starts with a name. A variant that holds USE is
    # refused for it always, and MERGE is refused here by the write rule, so those two cases have one reason each.
    ev("a-declare-on-the-line-after-a-call-is-no-argument-of-the-call", (
        dict(INPUT, original_sql="EXEC dbo.a 1\nDECLARE @x int = 1;"), one("EXEC dbo.a 1\nDECLARE @x bigint = 1;"),
        out("ok", [v("a", "EXEC dbo.a 1\nDECLARE @x bigint = 1;")])))
    ev("a-use-on-the-line-after-a-call-is-no-argument-of-the-call", (
        dict(INPUT, original_sql="EXEC dbo.a 1;"), one("EXEC dbo.a 1\nUSE x;"), out("ok", reasons=[f"variant 'a': {R_USE}"])))
    ev("a-merge-on-the-line-after-a-call-is-no-argument-of-the-call", (
        dict(INPUT, original_sql="EXEC dbo.a 1;"), one("EXEC dbo.a 1\nMERGE x;"),
        out("ok", reasons=[f"variant 'a': {r_write('MERGE')}"])))

    # The original, after white space and case.
    ev("the-original-itself", refused(ORIGINAL, R_SAME))
    ev("the-original-with-other-white-space", refused(
        "SELECT   p.Id\nFROM dbo.Posts AS p\n\tWHERE p.OwnerUserId = 22656 ORDER BY p.Score DESC", R_SAME))
    ev("the-original-in-other-case", refused(ORIGINAL.lower(), R_SAME, r_object("dbo.posts"), R_NONE))
    ev("the-original-with-white-space-at-the-ends", refused("\n  " + ORIGINAL + " \r\n", R_SAME))
    ev("the-original-with-a-line-break-in-the-input", (
        dict(INPUT, original_sql="SELECT p.Id\nFROM dbo.Posts AS p"),
        one("select  p.id from dbo.posts as p"),
        out("ok", reasons=[f"variant 'a': {R_SAME}", f"variant 'a': {r_object('dbo.posts')}", f"variant 'a': {R_NONE}"])))

    # An empty text.
    ev("a-text-of-white-space", refused("   \n\t ", R_EMPTY))

    # The length cap, in characters.
    at_limit = "SELECT " + "x" * 53
    ev("a-text-at-the-length-limit", accepted(at_limit), limits=with_limits(max_variant_chars=60))
    ev("a-text-one-over-the-length-limit", refused(at_limit + "x", "the text has 61 characters, the limit is 60"),
       limits=with_limits(max_variant_chars=60))
    ev("the-limit-counts-characters-not-bytes", accepted("SELECT '" + "\u00e9" * 51 + "'"),
       limits=with_limits(max_variant_chars=60))
    # #162, field-1 review of PR 169, finding 3: a text over the limit gets the length reason alone, with no word rule and no
    # open-transaction rule run on it, though it holds USE, BEGIN TRAN and a NOLOCK hint.
    # #170 item 6 (field-1, Finding A): rules 2 and 3 are not run on a text over the limit either, so the text holds a line of
    # GO, and a second text over the limit is the original.
    too_long_words = "USE master; BEGIN TRAN;\nGO\nSELECT p.Id FROM dbo.Posts AS p WITH (NOLOCK) WHERE p.Id = 1;"
    ev("a-text-over-the-limit-that-holds-use-a-go-line-an-open-transaction-and-a-hint-gets-the-length-reason-alone",
       refused(too_long_words, "the text has 88 characters, the limit is 60"), limits=with_limits(max_variant_chars=60))
    ev("a-text-over-the-limit-that-is-the-original-gets-the-length-reason-alone",
       refused(ORIGINAL, "the text has 81 characters, the limit is 60"), limits=with_limits(max_variant_chars=60))
    ev("a-text-over-the-limit-with-the-real-limits-file", refused("SELECT " + "x" * 10000,
                                                                   "the text has 10007 characters, the limit is 10000"))

    # Names.
    ev("two-variants-with-the-same-name", (INPUT, ran({"variants": [v("a", G1), v("a", G2)]}),
                                           out("ok", [v("a", G1)], [f"variant 'a': {R_DUP}"])))
    ev("the-same-name-in-other-case-and-with-spaces", (INPUT, ran({"variants": [v("Cte", G1), v(" cte ", G2)]}),
                                                       out("ok", [v("Cte", G1)], [f"variant ' cte ': {R_DUP}"])))
    ev("a-refused-variant-does-not-take-its-name", (
        INPUT, ran({"variants": [v("a", "SELECT 1\nGO"), v("a", G2)]}),
        out("ok", [v("a", G2)], [f"variant 'a': {R_GO}"])))
    ev("a-third-variant-with-the-name-of-the-first", (
        INPUT, ran({"variants": [v("a", G1), v("b", ORIGINAL), v("a", G3)]}),
        out("ok", [v("a", G1)], [f"variant 'b': {R_SAME}", f"variant 'a': {R_DUP}"])))
    ev("distinct-names-all-pass", (INPUT, ran({"variants": [v("a", G1), v("b", G2)]}),
                                   out("ok", [v("a", G1), v("b", G2)])))

    # None, some and all pass.
    ev("none-pass", (INPUT, ran({"variants": [v("a", "SELECT 1\nGO"), v("b", ORIGINAL)]}),
                     out("ok", reasons=[f"variant 'a': {R_GO}", f"variant 'b': {R_SAME}"])))
    ev("some-pass", (INPUT, ran({"variants": [v("a", "SELECT 1\nGO"), v("b", G2)]}),
                     out("ok", [v("b", G2)], [f"variant 'a': {R_GO}"])))

    # The step did not run, or the agent gave nothing.
    ev("the-cli-failed", (INPUT, {"status": "error", "continue": False, "result": None, "cost_usd": None,
                                  "messages": ["the CLI wrote no result (exit code 1): test failure"]},
                          out("error", messages=["the CLI wrote no result (exit code 1): test failure"])))
    ev("the-agent-gave-no-structured-result", (INPUT, {"status": "error", "continue": False, "result": None,
                                                       "messages": ["the agent gave no structured result"]},
                                               out("error", messages=["the agent gave no structured result"])))
    ev("the-runner-gave-precondition", (INPUT, {"status": "precondition", "continue": False, "result": None,
                                                "messages": ["the component files are not valid: test"]},
                                        out("precondition", messages=["the component files are not valid: test"])))
    ev("the-runner-gave-unavailable", (INPUT, {"status": "unavailable", "continue": False, "result": None,
                                               "messages": ["test message one", "test message two"]},
                                       out("unavailable", messages=["test message one", "test message two"])))
    # The runner gives not_collected only for a part of an investigation that a tool could not read. This step has no
    # tool and no validate(), so the word is not one of its own and is reported as error with the runner's messages.
    ev("the-runner-gave-not-collected", (INPUT, {"status": "not_collected", "continue": False, "result": None,
                                                 "messages": ["test"]}, out("error", messages=["test"])))
    ev("the-runner-gave-a-word-that-is-not-a-status", (INPUT, {"status": "banana", "messages": ["test"]},
                                                       out("error", messages=["test"])))
    ev("the-runner-gave-error-and-no-message", (INPUT, {"status": "error", "continue": False, "result": None,
                                                        "messages": []},
                                                out("error", messages=["the step gave status 'error' and no message"])))
    ev("the-runner-output-has-no-status", (INPUT, {"result": {"variants": [v("a", G1)]}},
                                           out("error", messages=["the step gave status None and no message"])))
    ev("the-runner-output-is-a-list", (INPUT, [], out("error", messages=["the output of the step is not an object"])))
    ev("ok-from-the-runner-with-no-result", (INPUT, {"status": "ok", "continue": True, "result": None},
                                             out("error", messages=["the agent gave no JSON result"])))
    ev("the-runner-gave-status-empty-with-a-good-result", (INPUT, {"status": "empty", "continue": False,
                                                                   "result": {"variants": [v("a", G1)]}, "messages": []},
                                                           out("error", messages=["the step gave status 'empty' and no message"])))
    ev("ok-from-the-runner-with-continue-false-and-no-result", (
        INPUT, {"status": "ok", "continue": False, "result": None, "messages": []},
        out("error", messages=["the agent gave no JSON result"])))
    ev("an-error-from-the-runner-wins-over-a-good-result", (
        INPUT, {"status": "error", "continue": False, "result": {"variants": [v("a", G1)]}, "messages": ["test"]},
        out("error", messages=["test"])))

    # A carriage return that no line feed follows ends a -- comment for SQL Server (#43, field-1 review of PR 44, round 4).
    # The five shapes of the review each hide one word behind --x and a CR. With CRLF they were refused already, and stay so.
    cr_in = dict(INPUT, original_sql="SELECT t.id, t.v FROM dbo.p44_t AS t WHERE t.id >= 1;")
    cr_more = "SELECT t.id, t.v FROM dbo.p44_t AS t WHERE t.id >= 2; --x{eol}"
    cr_shapes = (
        ("nolock", "SELECT t.id, t.v FROM dbo.p44_t AS t --x{eol}WITH (NOLOCK) WHERE t.id >= 1;", [r_lock("NOLOCK")]),
        ("an-isolation-level", cr_more + "SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED;",
         [r_lock("SET TRANSACTION ISOLATION LEVEL")]),
        ("a-delete", cr_more + "DELETE dbo.p44_t WHERE id = 3;", [r_write("DELETE")]),
        ("an-exec", cr_more + "EXEC master.sys.xp_fileexist N'/var/opt/mssql';", [r_write("EXEC"), R_PARTFIRST]),
        ("a-waitfor", cr_more + "WAITFOR DELAY '00:00:05';", [r_write("WAITFOR")]),
    )
    for label, shape, shape_reasons in cr_shapes:
        lone, crlf = shape.replace("{eol}", "\r"), shape.replace("{eol}", "\r\n")
        ev(f"a-lone-cr-ends-a-comment-and-{label}-is-refused", (
            cr_in, one(lone), out("ok", reasons=[f"variant 'a': {r}" for r in shape_reasons + [R_CR]])))
        ev(f"a-crlf-ends-a-comment-and-{label}-is-refused-with-no-cr-reason", (
            cr_in, one(crlf), out("ok", reasons=[f"variant 'a': {r}" for r in shape_reasons])))
    ev("a-lone-cr-with-no-hidden-word-is-refused", refused(ORIGINAL.replace("22656", "22657").replace(" FROM", "\rFROM"), R_CR))
    ev("a-lone-cr-in-quoted-sql-under-exec-ends-its-comment-and-is-refused", (
        dict(INPUT, original_sql="EXEC (N'SELECT t.id FROM dbo.p44_t AS t WHERE t.id >= 1;');"),
        one("EXEC (N'SELECT t.id FROM dbo.p44_t AS t --x\rWITH (NOLOCK) WHERE t.id >= 1;');"),
        out("ok", reasons=[f"variant 'a': {r_lock('NOLOCK')}", f"variant 'a': {R_CR}"])))
    ev("go-between-lone-crs-is-a-go-line", refused("SELECT 1\rGO\rSELECT 2", R_GO, R_CR))
    ev("a-lone-cr-at-the-end-is-refused", refused(G1 + "\r", R_CR))
    ev("a-cr-before-a-cr-and-a-lf-is-refused", refused(G1.replace("SELECT x.Id", "SELECT\r\r\nx.Id"), R_CR))
    ev("text-with-crlf-line-ends-is-allowed", accepted(G2.replace("\n", "\r\n")))
    ev("text-with-lf-line-ends-and-a-comment-is-allowed", accepted(G2.replace("\n", " -- c\n")))

    # #470: inside a string constant SQL Server joins a backslash and a line feed (or a CR LF) with the lines around them, so a
    # word split that way under EXEC is whole to the server and two pieces to every word rule. The shapes were measured on
    # SQL Server 2025: '...' and N'...' join, bracketed names and double-quoted names do not, a lone CR after the backslash
    # does not join, and a backslash before anything else joins nothing.
    bs_in = dict(INPUT, original_sql="EXEC (N'SELECT t.id FROM dbo.p44_t AS t WHERE t.id >= 1;');")
    bs_call = "EXEC ({n}'SELECT t.id FROM dbo.p44_t AS t {tail}');"
    bs_breaks = (("a-line-feed", "\\\n", [R_BS]), ("a-cr-lf", "\\\r\n", [R_BS]),
                 ("a-line-feed-and-a-cr", "\\\n\r", [R_CR, R_BS]), ("a-lone-cr", "\\\r", [R_CR, R_BS]),
                 ("two-backslashes-and-a-line-feed", "\\\\\n", [R_BS]))
    for label, br, reasons in bs_breaks:
        for kind, n in (("quoted-text", ""), ("an-n-constant", "N")):
            split = bs_call.replace("{n}", n).replace("{tail}", f"WITH (NOLO{br}CK) WHERE t.id >= 1;")
            ev(f"nolock-split-by-a-backslash-and-{label}-in-{kind}-under-exec-is-refused", (
                bs_in, one(split), out("ok", reasons=[f"variant 'a': {r}" for r in reasons])))
    bs_words = (("a-delete", "WHERE t.id >= 1; DEL{br}ETE dbo.p44_t WHERE id = 3;"),
                ("an-exec", "WHERE t.id >= 1; EX{br}EC master.sys.xp_fileexist N''/var/opt/mssql'';"),
                ("an-isolation-level", "WHERE t.id >= 1; SET TRANSACTION ISOLATION LEV{br}EL READ UNCOMMITTED;"),
                ("a-waitfor", "WHERE t.id >= 1; WAIT{br}FOR DELAY ''00:00:05'';"))
    for label, tail in bs_words:
        ev(f"{label}-split-by-a-backslash-and-a-line-feed-under-exec-is-refused", (
            bs_in, one(bs_call.replace("{n}", "N").replace("{tail}", tail.replace("{br}", "\\\n"))),
            out("ok", reasons=[f"variant 'a': {R_BS}"])))
    ev("a-split-word-in-quoted-text-with-no-exec-anywhere-is-refused", refused(
        "SELECT t.id FROM dbo.p44_t AS t WHERE t.v = 'NOLO\\\nCK'", R_BS))
    ev("a-backslash-and-a-line-feed-in-a-bracketed-name-is-refused", refused(
        "SELECT t.id AS [a\\\nb] FROM dbo.p44_t AS t WHERE t.id >= 1", R_BS))
    ev("a-backslash-and-a-line-feed-in-a-double-quoted-name-is-refused", refused(
        'SELECT t.id AS "a\\\nb" FROM dbo.p44_t AS t WHERE t.id >= 1', R_BS))
    ev("a-backslash-and-a-line-feed-in-a-comment-is-refused", refused(
        "SELECT t.id FROM dbo.p44_t AS t WHERE t.id >= 1 -- a\\\nb", R_BS))
    ev("a-backslash-and-a-line-feed-in-a-block-comment-is-refused", refused(
        "SELECT t.id FROM dbo.p44_t AS t /* a\\\nb */ WHERE t.id >= 1", R_BS))
    ev("a-backslash-and-a-line-feed-outside-quotes-is-refused", refused(
        "SELECT t.id FROM dbo.p44_t AS t WHERE t.id >= 1 \\\n", R_BS))
    bs_original = "SELECT t.id FROM dbo.p44_t AS t WHERE t.v = 'a\\\nb'"
    ev("a-backslash-and-a-line-feed-that-the-original-holds-is-refused", (
        dict(INPUT, original_sql=bs_original), one(bs_original.replace("t.id FROM", "t.id, t.v FROM")),
        out("ok", reasons=[f"variant 'a': {R_BS}"])))
    long_bs = "SELECT 1 AS x WHERE 'a\\\nb' = 'a' -- " + "x" * 60
    ev("a-backslash-and-a-line-feed-in-a-text-over-the-limit-is-refused-too", refused(
        long_bs, f"the text has {len(long_bs)} characters, the limit is 50", R_BS), limits=with_limits(max_variant_chars=50))
    # A backslash that no line break follows joins nothing, so it stays allowed.
    ev("a-backslash-in-quoted-text-is-allowed", accepted(ORIGINAL.replace("22656", "22656 AND p.Title <> 'a\\b'")))
    ev("a-backslash-before-a-space-and-a-line-feed-is-allowed", accepted(
        ORIGINAL.replace("22656", "22656 AND p.Title <> 'a\\ \nb'")))
    ev("a-backslash-before-a-line-separator-is-allowed", accepted(ORIGINAL.replace("22656", "22656 AND p.Title <> 'a\\\u2028b'")))
    ev("a-line-feed-before-a-backslash-is-allowed", accepted(ORIGINAL.replace("22656", "22656 AND p.Title <> 'a\n\\b'")))

    # #490: a variant name of white space only passes the schema, and the approval build refuses the whole night for it.
    # #561: a tab, a line break and U+0085 are control characters, so each also gets the control reason, and U+0085 is no longer
    # stripped from the ends before rule 15 reads the name.
    for label, name, others in (("spaces", "   ", []), ("a-tab", "\t", [r_control("U+0009")]),
                                ("a-line-break", "\r\n", [r_control("U+000D", "U+000A")]), ("a-no-break-space", "\u00a0", []),
                                ("an-ideographic-space", "\u3000\u2003", []),
                                ("a-next-line", "\u0085", [R_ASCII, r_control("U+0085")])):
        ev(f"a-variant-name-of-{label}-is-refused", (
            INPUT, ran({"variants": [v(name, G1)]}), out("ok", reasons=[f"variant {name!r}: {r}" for r in [*others, R_BLANK]])))
    ev("a-variant-name-of-a-zero-width-space-is-refused-as-blank-and-as-not-ascii", (
        INPUT, ran({"variants": [v("\u200b ", G1)]}), out("ok", reasons=[f"variant '\\u200b ': {R_ASCII}", f"variant '\\u200b ': {R_BLANK}"])))
    ev("a-blank-name-does-not-stop-the-next-variant", (
        INPUT, ran({"variants": [v(" ", G1), v("b", G3)]}),
        out("ok", [v("b", G3)], reasons=[f"variant ' ': {R_BLANK}"])))
    ev("two-blank-names-are-each-refused-as-blank-only", (
        INPUT, ran({"variants": [v(" ", G1), v("  ", G3)]}),
        out("ok", reasons=[f"variant ' ': {R_BLANK}", f"variant '  ': {R_BLANK}"])))
    ev("a-name-with-a-letter-and-white-space-is-allowed", (
        INPUT, ran({"variants": [v(" a ", G1)]}), out("ok", [v(" a ", G1)])))

    # #516: a name of ASCII control characters only shows as nothing, or as an escape, in the approval.
    for label, name in (("a-nul", "\x00"), ("a-start-of-heading", "\x01"), ("a-bell", "\x07"), ("an-escape", "\x1b"),
                        ("a-delete", "\x7f"), ("a-space-a-control-character-and-a-space", " \x01 ")):
        ev(f"a-variant-name-of-{label}-is-refused", (
            INPUT, ran({"variants": [v(name, G1)]}),
            out("ok", reasons=[f"variant {name!r}: {r_control(f'U+{ord(name.strip()):04X}')}", f"variant {name!r}: {R_BLANK}"])))

    # #561: a name that holds a control character anywhere is refused with its own reason, which names the code point and never
    # shows the character. Only U+0085 is also not ASCII: rule 15 reads the name as written, with only the white space that is
    # no control character taken off its ends.
    for label, name, others in (("a-delete-at-the-end", "a\x7f", []), ("a-next-line-at-the-end", "a\u0085", [R_ASCII]),
                                ("a-next-line-at-the-start", "\u0085a", [R_ASCII]), ("a-nul-in-the-middle", "a\x00b", []),
                                ("an-escape-in-the-middle", "a\x1bb", []), ("a-c1-control-in-the-middle", "a\u009fb", [R_ASCII]),
                                ("a-tab-at-the-end", "a\t", []), ("a-line-feed-at-the-end", "a\n", [])):
        points = [f"U+{ord(c):04X}" for c in name if c in "\x7f\u0085\u009f\x00\x1b\t\n"]
        ev(f"a-variant-name-with-{label}-is-refused", (
            INPUT, ran({"variants": [v(name, G1)]}),
            out("ok", reasons=[f"variant {name!r}: {r}" for r in [*others, r_control(*points)]])))
    twice = "a\x7f\x01\x7f"
    ev("a-name-with-two-control-characters-names-each-once", (
        INPUT, ran({"variants": [v(twice, G1)]}), out("ok", reasons=[f"variant {twice!r}: {r_control('U+007F', 'U+0001')}"])))
    ev("a-control-name-does-not-stop-the-next-variant", (
        INPUT, ran({"variants": [v("a\x7f", G1), v("b", G3)]}),
        out("ok", [v("b", G3)], reasons=[f"variant 'a\\x7f': {r_control('U+007F')}"])))
    ev("a-name-of-a-letter-and-white-space-that-is-no-control-character-is-allowed", (
        INPUT, ran({"variants": [v(chr(0x2003) + "a" + chr(0x3000) + " ", G1)]}), out("ok", [v(chr(0x2003) + "a" + chr(0x3000) + " ", G1)])))
    # #490: the fix test keeps the name in a column of 100 characters and refuses a longer one every time.
    ev("a-variant-name-of-100-characters-is-allowed", (
        INPUT, ran({"variants": [v("a" * 100, G1)]}), out("ok", [v("a" * 100, G1)])))
    ev("a-variant-name-of-101-characters-is-refused", (
        INPUT, ran({"variants": [v("a" * 101, G1)]}), out("ok", reasons=[f"variant {'a' * 101!r}: {r_long_name(101)}"])))
    ev("a-variant-name-of-100-characters-and-a-space-is-refused", (
        INPUT, ran({"variants": [v("a" * 100 + " ", G1)]}), out("ok", reasons=[f"variant {'a' * 100 + ' '!r}: {r_long_name(101)}"])))
    ev("a-variant-name-of-101-spaces-gives-both-reasons-in-order", (
        INPUT, ran({"variants": [v(" " * 101, G1)]}), out("ok", reasons=[f"variant {' ' * 101!r}: {R_BLANK}", f"variant {' ' * 101!r}: {r_long_name(101)}"])))
    # field-2, round 1 of PR 510: the blank name rule holds after a variant that passed, and the reasons come in the order of the rules.
    ev("a-blank-name-after-a-passed-variant-is-refused", (
        INPUT, ran({"variants": [v("b", G3), v(" ", G1)]}), out("ok", [v("b", G3)], reasons=[f"variant ' ': {R_BLANK}"])))
    ev("a-backslash-break-and-a-blank-name-give-both-reasons-in-order", (
        INPUT, ran({"variants": [v(" ", G1 + " -- a\\\n")]}),
        out("ok", reasons=[f"variant ' ': {R_BS}", f"variant ' ': {R_BLANK}"])))

    # SQL built in a variable is refused always, also when the original holds the same call (#43, field-1 review of PR 44,
    # round 4). REPLACE, CONCAT, NCHAR, REVERSE and += build a word out of quoted parts that are harmless one by one.
    var_text = "DECLARE @s nvarchar(max) = {text}; EXEC sys.sp_executesql @s;"
    var_in = dict(INPUT, original_sql=var_text.replace("{text}", "N'SELECT t.id, t.v FROM dbo.p44_t AS t WHERE t.id >= 1'"))
    var_shapes = (
        ("replace-and-nolock", "REPLACE(N'SELECT t.id, t.v FROM dbo.p44_t AS t WITH (NOLBEGINOCK) WHERE t.id >= 1', N'BEGIN', N'')", [R_VAR]),
        ("replace-and-an-isolation-level",
         "REPLACE(N'SET TRBEGINAN ISOLATION LEVEL READ UNCOMMITTED; SELECT transaction_isolation_level AS iso "
         "FROM sys.dm_exec_sessions WHERE session_id = @@SPID', N'BEGIN', N'')", [R_VAR]),
        ("replace-and-a-procedure-name", "REPLACE(N'BEGIN master.sys.xp_fileexist N''/var/opt/mssql''', N'BEGIN ', N'')", [R_VAR]),
        ("concat", "CONCAT(N'SELECT t.id, t.v FROM dbo.p44_t AS t WITH (NOL', N'OCK) WHERE t.id >= 1')", [R_VAR, R_PARTFIRST]),
        ("nchar", "N'SELECT t.id, t.v FROM dbo.p44_t AS t WITH (NOL' + NCHAR(79) + N'CK) WHERE t.id >= 1'",
         [R_VAR, R_PARTFIRST, R_PLUS]),
        ("reverse", "REVERSE(N')KCOLON( HTIW t SA t_44p.obd MORF v.t ,di.t TCELES')", [R_VAR, R_PARTFIRST]),
        ("a-plus-equals", "N'SELECT t.id, t.v FROM dbo.p44_t AS t WITH (NOL'; SET @s += N'OCK) WHERE t.id >= 1'",
         [R_VAR, R_PARTFIRST]),
    )
    for label, text, shape_reasons in var_shapes:
        ev(f"sql-built-in-a-variable-with-{label}-is-refused-when-the-original-builds-one", (
            var_in, one(var_text.replace("{text}", text)),
            out("ok", reasons=[f"variant 'a': {r}" for r in shape_reasons])))
    ev("sql-built-in-a-variable-from-one-literal-is-refused-when-the-original-builds-one", (
        var_in, one(var_text.replace("{text}", "N'SELECT t.id, t.v FROM dbo.p44_t AS t WHERE t.id >= 2'")),
        out("ok", reasons=[f"variant 'a': {R_VAR}"])))
    ev("sql-built-in-a-variable-through-a-named-argument-is-refused-when-the-original-builds-one", (
        var_in, one("DECLARE @s nvarchar(max) = N'SELECT t.id FROM dbo.p44_t AS t'; EXEC sys.sp_executesql @stmt = @s;"),
        out("ok", reasons=[f"variant 'a': {R_VAR}"])))
    ev("a-variant-that-drops-the-variable-call-of-the-original-is-allowed", (
        var_in, one("SELECT t.id, t.v FROM dbo.p44_t AS t WHERE t.id >= 2;"),
        out("ok", [v("a", "SELECT t.id, t.v FROM dbo.p44_t AS t WHERE t.id >= 2;")])))
    ev("a-cr-built-with-nchar-13-in-a-variable-before-nolock-is-refused", (
        var_in, one(var_text.replace("{text}", "N'SELECT t.id, t.v FROM dbo.p44_t AS t --x' + NCHAR(13) + N'WITH (NOLOCK) WHERE t.id >= 1'")),
        out("ok", reasons=[f"variant 'a': {r}" for r in (r_lock("NOLOCK"), R_VAR, R_PLUS)])))

    # The input.
    ev("the-input-is-a-list", ([], ran({"variants": [v("a", G1)]}),
                               out("precondition", messages=["the input is not valid: input must be an object"])))
    ev("an-empty-input", ({}, ran({"variants": [v("a", G1)]}), out("precondition", messages=[
        "the input is not valid: finding_id is missing or not text",
        "the input is not valid: database is missing or not text",
        "the input is not valid: original_sql is missing or not text",
        "the input is not valid: proposed_fix is missing or not an object"])))
    ev("an-original-of-white-space", (dict(INPUT, original_sql=" \n"), ran({"variants": [v("a", G1)]}),
                                      out("precondition", messages=["the input is not valid: original_sql is missing or not text"])))
    ev("a-fix-with-a-blank-how-to-test", (dict(INPUT, proposed_fix=dict(INPUT["proposed_fix"], how_to_test=" ")),
                                          ran({"variants": [v("a", G1)]}), out("precondition", messages=[
        "the input is not valid: proposed_fix.how_to_test is missing or not text"])))
    ev("a-fix-with-no-what-and-no-why", (dict(INPUT, proposed_fix={"how_to_test": "x"}), ran({"variants": [v("a", G1)]}),
                                         out("precondition", messages=[
                                             "the input is not valid: proposed_fix.what is missing or not text",
                                             "the input is not valid: proposed_fix.why is missing or not text"])))
    ev("a-fix-that-is-text", (dict(INPUT, proposed_fix="try an index"), ran({"variants": [v("a", G1)]}),
                              out("precondition", messages=["the input is not valid: proposed_fix is missing or not an object"])))
    ev("a-database-that-is-a-number", (dict(INPUT, database=5), ran({"variants": [v("a", G1)]}),
                                       out("precondition", messages=["the input is not valid: database is missing or not text"])))

    # The parameter list of a parameterized query is optional text (#347). A variant of the body passes with it, and a key that is
    # blank or not text is refused, so a query with no list leaves the key out.
    ev("a-parameter-list-is-an-input", (dict(INPUT, parameters="@p1 int,@p2 nvarchar(40)"), one(G1), out("ok", [v("a", G1)])))
    for n, bad in enumerate(("", "  ", 5, None, ["@p1 int"])):
        ev(f"a-parameter-list-that-is-blank-or-not-text-{n}", (dict(INPUT, parameters=bad), one(G1), out("precondition", messages=[
            "the input is not valid: parameters is not text, or blank (leave the key out for a query with no parameter list)"])))

    # An ODBC escape starts with a brace ({fn ...}, {d '...'}, a call escape), and no rule reads one, so a brace in the cleaned
    # text is refused whatever the original holds. A brace in quoted text, a bracketed name or a comment is cut out first.
    ev("a-brace-in-a-function-escape-is-refused", refused(ORIGINAL + " AND {fn LEN('x')} > 0", R_BRACE))
    ev("a-brace-in-a-date-escape-is-refused", refused("SELECT p.Id FROM dbo.Posts AS p WHERE p.CreationDate < {d '2020-01-01'}", R_BRACE))
    ev("a-lone-closing-brace-is-refused", refused(ORIGINAL + " }", R_BRACE))
    ev("a-brace-that-the-original-holds-is-refused", (
        dict(INPUT, original_sql="SELECT {fn NOW()} AS t"), one("SELECT {fn GETDATE()} AS t"), out("ok", reasons=[f"variant 'a': {R_BRACE}"])))
    ev("a-brace-in-quoted-sql-under-exec-is-refused", (
        dict(INPUT, original_sql="EXEC sys.sp_executesql N'SELECT 1 AS t'"), one("EXEC sys.sp_executesql N'SELECT {fn NOW()} AS t'"),
        out("ok", reasons=[f"variant 'a': {R_BRACE}"])))
    ev("a-brace-in-quoted-text-is-accepted", accepted("SELECT p.Id FROM dbo.Posts AS p WHERE p.Title = N'{x}' AND p.OwnerUserId = 22656"))
    ev("a-brace-in-a-bracketed-name-is-accepted", accepted("SELECT p.[{Id}] FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656"))
    ev("a-brace-in-a-comment-is-accepted", accepted("SELECT p.Id FROM dbo.Posts AS p /* {fn x} */ WHERE p.OwnerUserId = 22656 -- }"))

    # A query with a parameter list is run with compiled values from the monitoring data, which no word rule reads, so a call that
    # is given a variable (a parameter) is refused, with EXEC or with none, and with a procedure number between the name and the
    # variable. A named argument (@i =) is no variable that is passed, and a call without a list is read as before.
    listed = dict(INPUT, original_sql="EXEC dbo.GetPosts @i = 1", parameters="@p1 int")
    unlisted = dict(INPUT, original_sql="EXEC dbo.GetPosts @i = 1")
    ev("a-call-with-a-parameter-as-its-value-is-refused-when-the-query-has-a-list", (
        listed, one("EXEC dbo.GetPosts @i = @p1"), out("ok", reasons=[f"variant 'a': {R_CALLVAR}"])))
    ev("a-call-with-a-variable-is-read-as-before-when-the-query-has-no-list", (
        unlisted, one("EXEC dbo.GetPosts @i = @p1"), out("ok", [v("a", "EXEC dbo.GetPosts @i = @p1")])))
    ev("a-call-with-a-literal-value-is-accepted-when-the-query-has-a-list", (
        listed, one("EXEC dbo.GetPosts @i = 2"), out("ok", [v("a", "EXEC dbo.GetPosts @i = 2")])))
    ev("a-call-with-a-positional-parameter-is-refused-when-the-query-has-a-list", (
        listed, one("EXEC dbo.GetPosts @p1"), out("ok", reasons=[f"variant 'a': {R_CALLVAR}"])))
    ev("a-call-with-a-procedure-number-and-a-parameter-is-refused-when-the-query-has-a-list", (
        listed, one("EXEC dbo.GetPosts;1 @p1"), out("ok", reasons=[f"variant 'a': {R_CALLVAR}"])))
    ev("a-call-with-a-spaced-procedure-number-and-a-parameter-is-refused-when-the-query-has-a-list", (
        listed, one("EXEC dbo.GetPosts /* a */ ; 1 @i = @p1"), out("ok", reasons=[f"variant 'a': {R_CALLVAR}"])))
    ev("a-call-with-no-exec-and-a-parameter-is-refused-when-the-query-has-a-list", (
        dict(listed, original_sql="dbo.GetPosts @i = 1"), one("dbo.GetPosts @i = @p1"), out("ok", reasons=[f"variant 'a': {R_CALLVAR}"])))
    ev("a-call-with-no-exec-a-procedure-number-and-a-parameter-is-refused-when-the-query-has-a-list", (
        dict(listed, original_sql="dbo.GetPosts @i = 1"), one("dbo.GetPosts;1 @p1"), out("ok", reasons=[f"variant 'a': {R_CALLVAR}"])))
    ev("a-call-with-a-parameter-in-quoted-sql-under-exec-is-refused-when-the-query-has-a-list", (
        dict(listed, original_sql="EXEC sys.sp_executesql N'EXEC dbo.GetPosts @i = 1'"),
        one("EXEC sys.sp_executesql N'EXEC dbo.GetPosts @i = @p1'"), out("ok", reasons=[f"variant 'a': {R_CALLVAR}"])))
    ev("a-parameter-after-the-end-of-a-call-is-accepted-when-the-query-has-a-list", (
        listed, one("EXEC dbo.GetPosts @i = 2; SELECT @p1 AS a"), out("ok", [v("a", "EXEC dbo.GetPosts @i = 2; SELECT @p1 AS a")])))
    ev("a-query-that-reads-a-parameter-with-no-call-is-accepted-when-the-query-has-a-list", (
        dict(INPUT, original_sql="SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = @p1", parameters="@p1 int"),
        one("SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = @p1 AND p.Score > 0"),
        out("ok", [v("a", "SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = @p1 AND p.Score > 0")])))
    # sp_executesql with a variable for its text is refused with no list too, also with a procedure number before the variable.
    ev("sp-executesql-of-a-variable-with-a-procedure-number-is-refused", (
        dict(INPUT, original_sql="EXEC sys.sp_executesql N'SELECT 1 AS a';"),
        one("DECLARE @s nvarchar(max) = N'SELECT 1 AS a';\nEXEC sys.sp_executesql;1 @s;"), out("ok", reasons=[f"variant 'a': {R_VAR}"])))

    # An original over the limit is refused before any rule reads it, and one at the limit is read.
    at_limit = ORIGINAL + " " * (100000 - len(ORIGINAL))
    ev("an-original-of-the-most-characters-is-read", (dict(INPUT, original_sql=at_limit), one(G1), out("ok", [v("a", G1)])))
    over_limit_original = at_limit + " "
    ev("an-original-over-the-limit-gets-no-check", (dict(INPUT, original_sql=over_limit_original), one(G1), out("precondition", messages=[
        "the input is not valid: original_sql has 100001 characters, the limit is 100000"])))
    # The limit counts code points, so an original of 100000 of them that holds 4 bytes in UTF-8 for most is read.
    wide_original = ORIGINAL + " --" + chr(0x1f600) * (100000 - len(ORIGINAL) - 3)
    ev("an-original-of-the-most-code-points-is-read-also-when-most-are-outside-the-basic-plane", (
        dict(INPUT, original_sql=wide_original), one(G1), out("ok", [v("a", G1)])))
    # original_problems gives the one reason for an original over the limit, and reads one at the limit.
    c["original-problems-over-the-limit-gives-one-reason"] = ("original", (over_limit_original,), [
        "the original text has 100001 characters, the limit is 100000"])
    c["original-problems-at-the-limit-reads-the-text"] = ("original", (at_limit,), [])
    c["original-problems-reads-the-rules-that-always-apply"] = ("original", ("SELECT 1 AS a; USE master;",), [
        "the text holds USE, which changes the database"])
    # The original runs with the compiled values of its list, so a call that is given a parameter is refused for it, read in its body.
    # A name in quoted text is no call: the text with its list in front starts with a bracket, so its quoted parts would be read as batches.
    c["original-problems-refuses-a-call-with-a-parameter-when-the-query-has-a-list"] = ("original", (
        "(@p1 int)EXEC dbo.GetPosts @p1", "@p1 int", "EXEC dbo.GetPosts @p1"), [R_CALLVAR])
    c["original-problems-refuses-a-call-with-a-procedure-number-and-a-parameter-when-the-query-has-a-list"] = ("original", (
        "(@p1 int)EXEC dbo.GetPosts;1@p1", "@p1 int", "EXEC dbo.GetPosts;1@p1"), [R_CALLVAR])
    c["original-problems-reads-no-call-in-quoted-text-when-the-query-has-a-list"] = ("original", (
        "(@p1 int)SELECT p.Id FROM dbo.Posts AS p WHERE p.Title = 'Foo @p1' AND p.OwnerUserId = @p1", "@p1 int",
        "SELECT p.Id FROM dbo.Posts AS p WHERE p.Title = 'Foo @p1' AND p.OwnerUserId = @p1"), [])
    c["original-problems-reads-the-call-rule-only-when-the-query-has-a-list"] = ("original", ("EXEC dbo.GetPosts @p1",), [])

    # A currency symbol takes spaces (U+0020 only) before its sign, so the two minus signs after "$ " are a sign and a minus, and the rest of the
    # line is code. A tab, a line feed, U+00A0, U+3000, a comment, or a plus sign between them leaves the two minus signs a comment.
    def money_then(symbol, rest="--1; USE master;"):
        return after_number(symbol, rest)
    for label, symbol in (("a-dollar-sign", "$"), ("a-pound-sign", POUND), ("a-euro-sign", EURO), ("a-full-width-dollar-sign", FULL_DOLLAR)):
        ev(f"a-use-after-{label}-a-space-and-two-minus-signs-is-refused", refused(money_then(symbol + " "), R_USE))
    ev("a-use-after-a-dollar-sign-two-spaces-and-two-minus-signs-is-refused", refused(money_then("$  "), R_USE))
    ev("a-delete-after-a-dollar-sign-a-space-and-two-minus-signs-is-refused", refused(
        money_then("$ ", "--1; DELETE FROM dbo.Posts;"), r_write("DELETE")))
    ev("a-use-after-two-dollar-signs-a-space-and-two-minus-signs-is-refused", refused(money_then("$$ "), R_USE))
    ev("a-use-after-a-digit-a-dollar-sign-a-space-and-two-minus-signs-is-refused", refused(money_then("1$ "), R_USE))
    for label, between in (("a-tab", "\t"), ("a-line-feed", "\n"), ("a-no-break-space", chr(0xa0)), ("an-ideographic-space", chr(0x3000)),
                           ("a-comment", "/**/"), ("a-plus-sign", " +"), ("a-minus-sign-and-a-space", " - ")):
        ev(f"a-use-after-a-dollar-sign-{label}-and-two-minus-signs-is-a-comment", accepted(money_then("$" + between)))
    ev("a-use-after-a-name-that-ends-in-a-dollar-sign-a-space-and-two-minus-signs-is-a-comment", accepted(
        "SELECT p.Id AS a$ --1; USE master;\nFROM dbo.Posts AS p WHERE p.OwnerUserId = 1;"))
    ev("a-use-after-a-dollar-sign-a-tab-an-exponent-and-two-minus-signs-is-refused", refused(money_then("$\t1e"), R_USE))
    for label, number in (("an-exponent", "$ 1e"), ("a-signed-exponent", "$ -1e"), ("a-point-and-an-exponent", "$  .5e")):
        ev(f"a-use-after-a-dollar-sign-a-space-and-{label}-and-two-minus-signs-is-a-comment", accepted(money_then(number)))

    # A character outside ASCII that is no letter and no mark can be part of a bare name on SQL Server (U+203F, U+FF3F, U+30FB), so a currency
    # symbol right after one is refused, with one dollar sign and with two. A letter or a mark before it is a name character that the check reads.
    for label, char in (("u203f", 0x203f), ("uff3f", 0xff3f), ("u30fb", 0x30fb)):
        for signs, text in (("one-dollar-sign", "$"), ("two-dollar-signs", "$$")):
            ev(f"a-{signs}-and-two-minus-signs-after-{label}-is-refused", refused(
                f"SELECT p.Id AS a{chr(char)}{text}--1 FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656", R_SYMBOL))
    ev("a-pound-sign-after-u203f-is-refused", refused(f"SELECT p.Id AS a{chr(0x203f)}{POUND}1 FROM dbo.Posts AS p", R_SYMBOL))
    ev("a-dollar-sign-after-a-letter-with-an-accent-and-two-minus-signs-is-a-comment", accepted(
        f"SELECT p.Id AS a{E_ACUTE}$--1 FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656"))
    ev("a-dollar-sign-after-a-letter-and-a-mark-and-two-minus-signs-is-a-comment", accepted(
        f"SELECT p.Id AS a{COMBINING_ACUTE}$--1 FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656"))

    # SQL that is built in a variable and run by a bracketed or double-quoted sp_executesql: the cleaned text holds [] for the name,
    # so the name is read in the plain text, with a procedure number before the variable, with no white space before it, and as the name
    # right after EXEC.
    built = "DECLARE @s nvarchar(max) = REPLACE(N'SELECT 1 AS a; DROXP TABLE dbo.Posts', NCHAR(88), SPACE(0));\n"
    def literal(call):
        return re.sub(r"(?<!\w)@s(?![\w$#@])", "N'SELECT 1 AS a'", call)
    var_input = dict(INPUT, original_sql="EXEC sys.sp_executesql N'SELECT 1 AS a'")
    for label, call in (("a-bracketed-name-and-a-procedure-number", "EXEC sys.[sp_executesql];1 @s"),
                        ("a-bracketed-schema-and-name-and-a-procedure-number", "EXEC [sys].[sp_executesql];1 @s"),
                        ("a-bracketed-one-part-name-and-a-procedure-number", "EXEC [sp_executesql];1 @s"),
                        ("a-bracketed-name-a-procedure-number-and-a-named-argument", "EXEC sys.[sp_executesql];1 @stmt = @s"),
                        ("a-bracketed-name-and-no-space-before-the-variable", "EXEC sys.[sp_executesql]@s"),
                        ("a-bracketed-name-right-after-exec", "EXEC[sp_executesql] @s"),
                        ("a-bracketed-schema-and-name-right-after-exec", "EXEC[sys].[sp_executesql] @s"),
                        ("a-double-quoted-name-right-after-exec", 'EXEC"sys"."sp_executesql" @s'),
                        ("a-plain-name-a-procedure-number-and-no-space-before-the-variable", "EXEC sys.sp_executesql;1@s")):
        # With no space the name takes the variable (sys.sp_executesql@s) in the EXEC name compare, so that reason joins it.
        wanted = [R_VAR, R_PROC] if label == "a-bracketed-name-and-no-space-before-the-variable" else [R_VAR]
        ev(f"sp-executesql-of-a-variable-with-{label}-is-refused", (dict(INPUT, original_sql=literal(call)), one(built + call), out("ok", reasons=[f"variant 'a': {r}" for r in wanted])))
    ev("sp-executesql-with-a-procedure-number-and-quoted-text-is-accepted", (
        var_input, one("EXEC sys.sp_executesql;1 N'SELECT 2 AS a'"), out("ok", [v("a", "EXEC sys.sp_executesql;1 N'SELECT 2 AS a'")])))
    ev("a-bracketed-sp-executesql-of-quoted-text-is-accepted", (
        var_input, one("EXEC sys.[sp_executesql] N'SELECT 2 AS a'"), out("ok", [v("a", "EXEC sys.[sp_executesql] N'SELECT 2 AS a'")])))
    ev("a-name-that-only-ends-in-sp-executesql-is-accepted", (
        dict(INPUT, original_sql="EXEC dbo.my_sp_executesql N'SELECT 1 AS a'"),
        one("DECLARE @n int = 1;\nEXEC dbo.my_sp_executesql N'SELECT 1 AS a', @n"),
        out("ok", [v("a", "DECLARE @n int = 1;\nEXEC dbo.my_sp_executesql N'SELECT 1 AS a', @n")])))

    # Other procedures that run the text of an argument are refused the same way when a variable is passed to them. Any variable in the
    # call counts, as the text can stand in the second or third argument.
    text_original = dict(INPUT, original_sql="EXEC sys.sp_sqlexec N'SELECT 1 AS a'")
    for label, call in (("sp-sqlexec", "EXEC sys.sp_sqlexec @s"), ("a-bracketed-sp-sqlexec", "EXEC sys.[sp_sqlexec] @s"),
                        ("sp-sqlexec-with-a-procedure-number", "EXEC sys.sp_sqlexec;1 @s"),
                        ("sp-prepexec", "EXEC sys.sp_prepexec @h OUTPUT, N'', @s"), ("sp-prepare", "EXEC sys.sp_prepare @h OUTPUT, N'', @s"),
                        ("sp-cursoropen", "EXEC sys.sp_cursoropen @h OUTPUT, @s"),
                        ("sp-cursorprepare", "EXEC sys.sp_cursorprepare @h OUTPUT, N'', @s"),
                        ("sp-cursorprepexec", "EXEC sys.sp_cursorprepexec @h OUTPUT, @c OUTPUT, N'', @s")):
        ev(f"{label}-of-a-variable-is-refused", (dict(INPUT, original_sql=literal(call)), one(built + call), out("ok", reasons=[f"variant 'a': {R_VAR}"])))
    ev("sp-sqlexec-of-a-variable-in-quoted-sql-under-exec-is-refused", (
        dict(INPUT, original_sql="EXEC sys.sp_executesql N'EXEC sys.sp_sqlexec N''SELECT 1 AS a'''"),
        one(built + "EXEC sys.sp_executesql N'EXEC sys.sp_sqlexec @s'"), out("ok", reasons=[f"variant 'a': {R_VAR}"])))
    ev("sp-sqlexec-of-a-variable-after-a-bracketed-name-with-a-semicolon-is-refused", (
        dict(INPUT, original_sql="EXEC sys.sp_sqlexec [a;b], N'SELECT 1 AS a'"), one(built + "EXEC sys.sp_sqlexec [a;b], @s"),
        out("ok", reasons=[f"variant 'a': {R_VAR}", f"variant 'a': {R_PARTFIRST}"])))
    ev("sp-sqlexec-of-quoted-text-is-accepted", (
        text_original, one("EXEC sys.sp_sqlexec N'SELECT 2 AS a'"), out("ok", [v("a", "EXEC sys.sp_sqlexec N'SELECT 2 AS a'")])))
    ev("a-variable-after-the-end-of-an-sp-sqlexec-call-is-accepted", (
        text_original, one("DECLARE @n int = 1;\nEXEC sys.sp_sqlexec N'SELECT 2 AS a';\nSELECT @n AS b"),
        out("ok", [v("a", "DECLARE @n int = 1;\nEXEC sys.sp_sqlexec N'SELECT 2 AS a';\nSELECT @n AS b")])))

    # A procedure number ends no call, with a variable right behind its digits, and a variable can be named @, @$ or @#.
    for label, text, original in (
            ("a-procedure-number-and-a-parameter-with-no-space", "EXEC dbo.GetPosts;1@p1", "EXEC dbo.GetPosts @i = 1"),
            ("a-spaced-procedure-number-and-a-parameter-with-no-space", "EXEC dbo.GetPosts ; 1@p1", "EXEC dbo.GetPosts @i = 1"),
            ("a-call-with-no-exec-a-procedure-number-and-a-parameter-with-no-space", "dbo.GetPosts;1@p1", "dbo.GetPosts @i = 1"),
            ("a-variable-named-with-a-dollar-sign", "DECLARE @$ int = @p1;\nEXEC dbo.GetPosts @$", "EXEC dbo.GetPosts @i = 1"),
            ("a-variable-named-with-a-number-sign", "DECLARE @# int = @p1;\nEXEC dbo.GetPosts @#", "EXEC dbo.GetPosts @i = 1"),
            ("a-variable-named-with-two-dollar-signs", "DECLARE @$$ int = @p1;\nEXEC dbo.GetPosts @$$", "EXEC dbo.GetPosts @i = 1"),
            ("a-variable-that-is-only-an-at-sign", "EXEC dbo.GetPosts @", "EXEC dbo.GetPosts @i = 1"),
            ("a-bracketed-name-with-a-semicolon", "EXEC dbo.[a;b] @i = @p1", "EXEC dbo.[a;b] @i = 1")):
        ev(f"{label}-is-refused-when-the-query-has-a-list", (
            dict(INPUT, original_sql=original, parameters="@p1 int"), one(text), out("ok", reasons=[f"variant 'a': {R_CALLVAR}"])))
    ev("a-call-with-a-procedure-number-and-a-literal-is-accepted-when-the-query-has-a-list", (
        listed, one("EXEC dbo.GetPosts;1 @i = 2"), out("ok", [v("a", "EXEC dbo.GetPosts;1 @i = 2")])))
    ev("sp-executesql-with-a-procedure-number-and-a-parameter-with-no-space-is-refused-when-the-query-has-a-list", (
        dict(INPUT, original_sql="EXEC sys.sp_executesql N'SELECT 1 AS a'", parameters="@p1 nvarchar(max)"),
        one("EXEC sys.[sp_executesql];1@p1"), out("ok", reasons=[f"variant 'a': {R_VAR}", f"variant 'a': {R_CALLVAR}"])))
    ev("sp-executesql-of-a-parameter-named-with-a-dollar-sign-is-refused-when-the-query-has-a-list", (
        dict(INPUT, original_sql="EXEC sys.sp_executesql N'SELECT 1 AS a'", parameters="@p1 nvarchar(max)"),
        one("DECLARE @$ nvarchar(max) = @p1;\nEXEC sys.[sp_executesql];1 @$"),
        out("ok", reasons=[f"variant 'a': {R_VAR}", f"variant 'a': {R_CALLVAR}"])))

    # Round 2 of PR 361, item 1. A variable name is @ and the characters after it, which may be $, # and @ or none, in each pattern that
    # reads one: a procedure named by a variable, the return code before a call, the name that follows the code, the start of a call
    # and the arguments of a call.
    for name, label in (("@$", "a-dollar-sign"), ("@#", "a-number-sign"), ("@", "an-at-sign-alone"), ("@$x", "a-dollar-sign-and-a-letter"),
                        ("@$$", "two-dollar-signs")):
        ev(f"exec-of-a-variable-named-with-{label}-is-refused", (
            dict(INPUT, original_sql=f"EXEC {name} 1, 1;"), one(f"EXEC {name} 1, 2;"), out("ok", reasons=[f"variant 'a': {R_VARPROC}"])))
        ev(f"exec-of-a-variable-after-a-return-code-named-with-{label}-is-refused", (
            dict(INPUT, original_sql=f"EXEC {name} = @n 1, 1;"), one(f"EXEC {name} = @n 1, 2;"),
            out("ok", reasons=[f"variant 'a': {R_VARPROC}"])))
        ev(f"exec-with-a-return-code-named-with-{label}-names-the-procedure-after-it", (
            dict(INPUT, original_sql=f"EXEC {name} = dbo.GetPosts @i = 1"), one(f"EXEC {name} = master.sys.xp_dirtree 1, 1"),
            out("ok", reasons=[f"variant 'a': {R_PROC}"])))
        ev(f"a-bracketed-text-in-a-call-with-a-return-code-named-with-{label}-is-read-as-text", (
            dict(INPUT, original_sql=f"EXEC {name} = dbo.RunText N'x';"), one(f"EXEC {name} = dbo.RunText [CHECKPOINT];"),
            out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))
        ev(f"a-bracketed-text-after-a-variable-named-with-{label}-in-a-call-is-read-as-text", (
            dict(INPUT, original_sql=f"EXEC dbo.RunText {name}, N'x';"), one(f"EXEC dbo.RunText {name}, [CHECKPOINT];"),
            out("ok", reasons=[f"variant 'a': {r_write('CHECKPOINT')}"])))

    # Round 2 of PR 361, item 2 and B3. EXEC ( with a variable is read in the cleaned text, where a name is [] or "" and a ) inside
    # quoted text or a name is cut out, so neither a ) inside a name nor a name right before EXEC hides the variable.
    exec_text = dict(INPUT, original_sql="EXEC (N'SELECT 1 AS a')")
    for label, call, joined in (("a-double-quoted-text-with-a-bracket", 'EXEC ("SELECT 1 AS a )" + @s)', True),
                                ("a-bracketed-name-with-a-bracket", "EXEC ([SELECT 1 AS a )] + @s)", False),
                                ("a-single-quoted-text-with-a-bracket", "EXEC (N'SELECT 1 AS a )' + @s)", True),
                                ("a-bracketed-name-right-before-it", "SELECT 1 AS b;\n[a]EXEC (@s)", False),
                                ("a-bracketed-name-and-a-space-before-it", "SELECT 1 AS b;\n[a] EXEC (@s)", False),
                                ("a-double-quoted-name-right-before-it", 'SELECT 1 AS b;\n"SELECT 1 AS b"EXEC (@s)', False),
                                ("a-double-quoted-name-and-a-space-before-it", 'SELECT 1 AS b;\n"SELECT 1 AS b" EXEC (@s)', False)):
        ev(f"exec-of-a-variable-after-{label}-is-refused" if "before" in label else f"exec-of-a-variable-after-{label}-in-its-text-is-refused",
           (exec_text, one(built + call), out("ok", reasons=[f"variant 'a': {r}" for r in ((R_VAR, R_PLUS) if joined else (R_VAR,))])))
    ev("exec-of-a-variable-after-a-bracketed-name-with-no-space-is-refused", (
        dict(INPUT, original_sql="SELECT 1 AS b;\nEXEC @n 1, 1;"), one("SELECT 1 AS b;\n[a]EXEC @n 1, 2;"),
        out("ok", reasons=[f"variant 'a': {R_VARPROC}"])))

    # Round 2 of PR 361, item 3. The loop procedures of the master database run the commands of their arguments, and
    # sp_execute_external_script reads @input_data_1 as a query, so a variable in a call of any of them is refused.
    for label, call in (("sp-msforeachdb", "EXEC sys.sp_MSforeachdb @s"), ("sp-msforeachtable", "EXEC sys.sp_MSforeachtable @s"),
                        ("sp-msforeach-worker", "EXEC sys.sp_MSforeach_worker @s"),
                        ("sp-execute-external-script", "EXEC sys.sp_execute_external_script @input_data_1 = @s")):
        ev(f"{label}-of-a-variable-is-refused", (dict(INPUT, original_sql=literal(call)), one(built + call), out("ok", reasons=[f"variant 'a': {R_VAR}"])))

    # Round 2 of PR 361, item 4. The read of the variables of a call took time in step with the square of a run of @ that an = follows
    # (about 2 s at 16000 characters, about 75 s at the 100000 of the cap on the original), and it reads the whole run once now.
    c["original-problems-reads-a-run-of-100000-at-signs-in-a-call-in-a-second"] = ("original", ("EXEC sys.sp_sqlexec " + "@" * 99979 + "=",), [])
    TIMED["original-problems-reads-a-run-of-100000-at-signs-in-a-call-in-a-second"] = 1.0

    # Round 2 of PR 361, L5: a digit outside ASCII is no letter, no mark and no currency symbol, so a currency symbol right after one is refused.
    ev("a-dollar-sign-after-an-arabic-indic-digit-and-two-minus-signs-is-refused", refused(
        f"SELECT p.Id AS a{chr(0x661)}$--1 FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656", R_SYMBOL))

    # The files that the check reads.
    bad_limits = {k: x for k, x in REAL_LIMITS.items() if k != "max_variant_chars"}
    ev("a-limits-file-without-the-length-cap", (INPUT, one(G1), out("precondition", messages=[
        "limits.json: max_variant_chars is missing or not a number"])), limits=bad_limits)
    bad_schema = copy.deepcopy(REAL_SCHEMA)
    bad_schema["properties"]["variants"]["maxItems"] = 4
    ev("a-schema-that-allows-four-variants", (INPUT, one(G1), out("precondition", messages=[
        "schema.json: variants must have maxItems 3, not 4"])), schema=bad_schema)

    # The command line.
    good = json.dumps({"input": INPUT, "output": one(G1)})
    none_pass = json.dumps({"input": INPUT, "output": one(ORIGINAL)})
    c["main-good-variant-exits-0"] = ("main", good, (0, out("ok", [v("a", G1)])))
    c["main-no-variant-passes-exits-1"] = ("main", none_pass, (1, out("ok", reasons=[f"variant 'a': {R_SAME}"])))
    c["main-text-that-is-not-json"] = ("main", "not json", (1, out("precondition", messages=["the input is not JSON"])))
    c["main-a-list"] = ("main", "[]", (1, out("precondition", messages=[
        "the input must be an object with 'input' and 'output'"])))
    c["main-a-string-that-holds-both-words"] = ("main", json.dumps("input and output"), (1, out("precondition", messages=[
        "the input must be an object with 'input' and 'output'"])))
    c["main-no-output-key"] = ("main", json.dumps({"input": INPUT}), (1, out("precondition", messages=[
        "the input must be an object with 'input' and 'output'"])))
    c["main-no-input-key"] = ("main", json.dumps({"output": one(G1)}), (1, out("precondition", messages=[
        "the input must be an object with 'input' and 'output'"])))
    c["main-a-crash-gives-error-and-the-class-name-only"] = ("crash", good, (1, out("error", messages=[
        "the check crashed: RuntimeError"])))
    c["main-a-runner-error-exits-1"] = ("main", json.dumps({"input": INPUT, "output": {
        "status": "error", "messages": ["test"]}}), (1, out("error", messages=["test"])))

    # #386: a variant may read only the objects that the original names.
    for slug, written, shown in UNNAMED_TABLES:
        for place, template in UNNAMED_PLACES:
            ev(f"386-{slug}-in-{place}-is-refused", unnamed(template.format(n=written), shown))
    for slug, written, shown in UNNAMED_FUNCTIONS:
        for place, template in UNNAMED_CALL_PLACES:
            ev(f"386-{slug}-in-{place}-is-refused", unnamed(template.format(n=written), shown))
        ev(f"386-{slug}-as-a-scalar-call-is-refused", unnamed(
            f"SELECT p.Id, {written.replace('()', '(p.Id)')} AS f FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656", shown))
    ev("386-a-name-split-by-a-comment-is-the-same-name-and-is-refused", unnamed(
        "SELECT o.c1 FROM dbo/**/./**/cheat_scores AS o", "dbo.cheat_scores"))
    ev("386-a-name-with-a-letter-outside-ascii-is-another-name-and-is-refused", unnamed(
        ORIGINAL.replace("Posts", "Po" + chr(0x17f) + "ts"), "dbo.Po" + chr(0x17f) + "ts"))
    ev("386-two-reads-of-one-object-give-one-reason", unnamed(
        "SELECT o.c1 FROM dbo.cheat_scores AS o JOIN [dbo].cheat_scores AS q ON q.c1 = o.c1", "dbo.cheat_scores"))
    ev("386-two-objects-give-two-reasons-in-order-of-first-appearance", unnamed(
        "SELECT o.c1 FROM ##cheat_global AS g JOIN dbo.cheat_scores AS o ON o.c1 = g.c1", "##cheat_global", "dbo.cheat_scores"))
    ev("386-an-object-that-the-original-does-not-name-is-refused-beside-one-that-it-names", unnamed(
        "SELECT p.Id FROM dbo.Posts AS p JOIN dbo.cheat_scores AS o ON o.c1 = p.Id", "dbo.cheat_scores"))
    many = "SELECT 1 AS x FROM " + ", ".join(f"dbo.t{i} AS a{i}" for i in range(1, 13))
    ev("386-twelve-objects-give-ten-reasons-and-the-count-of-the-rest", (INPUT, one(many), out("ok", reasons=[
        *(f"variant 'a': {r_object(f'dbo.t{i}')}" for i in range(1, 11)), f"variant 'a': {r_objects_more(2)}"])))
    ev("386-a-scalar-call-of-two-parts-is-refused-beside-a-passed-table", unnamed(
        "SELECT p.Id, dbo.cheat_fn(p.Id) AS f FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656", "dbo.cheat_fn"))
    ev("386-a-scalar-call-that-the-original-names-is-allowed", named(
        "SELECT p.Id, dbo.cheat_fn(p.Id) AS f FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656 AND p.Id > 0",
        original="SELECT p.Id, dbo.cheat_fn(p.Id) AS f FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656"))
    # The shapes of the second review (F1, F2, F3, F7) that the fix test passed and that this check refuses.
    ev("386-a-read-after-a-nested-comment-that-holds-a-quote-is-refused", unnamed(
        "SELECT p.Id FROM dbo.Posts AS p WHERE p.Id IN (SELECT 1 /* /* */ ' */ UNION ALL SELECT o.c1 FROM dbo.cheat_scores AS o -- '\n)",
        "dbo.cheat_scores"))
    ev("386-a-read-after-a-line-comment-that-a-carriage-return-ends-is-refused", refused(
        "SELECT p.Id FROM dbo.Posts AS p WHERE p.Id IN (SELECT 1 -- note\r UNION ALL SELECT o.c1 FROM dbo.cheat_scores AS o\n)",
        R_CR, r_object("dbo.cheat_scores")))
    ev("386-a-control-character-before-a-name-in-a-from-is-refused", refused(
        "SELECT o.c1 FROM \x01dbo.cheat_scores AS o", r_sql_control("U+0001")))
    ev("386-an-odbc-outer-join-escape-in-a-from-is-refused", refused(
        "SELECT p.Id FROM {oj dbo.cheat_scores AS o LEFT OUTER JOIN dbo.Posts AS p ON o.c1 = p.Id}", R_BRACE))
    ev("386-a-bracketed-sp-executesql-with-no-exec-is-refused", refused(
        "[sp_executesql] N'SELECT o.c1 FROM dbo.cheat_scores AS o'", R_FIRST, r_object("dbo.cheat_scores")))
    ev("386-a-double-quoted-sp-executesql-with-no-exec-is-refused", refused(
        "\"sp_executesql\" N'SELECT o.c1 FROM dbo.cheat_scores AS o'", R_FIRST, R_PARTFIRST, r_object("dbo.cheat_scores")))
    ev("386-a-name-after-with-xmlnamespaces-is-read-as-a-table-and-is-refused", unnamed(
        "WITH XMLNAMESPACES ('urn:x' AS ns) SELECT o.c1 FROM xmlnamespaces AS o", "xmlnamespaces"))
    # Passed.
    posts = "WHERE p.OwnerUserId = 22656"
    ev("386-the-originals-table-under-another-alias-is-allowed", named(f"SELECT q.Id FROM dbo.Posts AS q {posts.replace('p.', 'q.')}"))
    ev("386-a-one-part-name-is-dbo-and-is-allowed", named(f"SELECT p.Id FROM Posts AS p {posts}"))
    ev("386-a-two-part-name-against-a-one-part-original-is-allowed", named(
        "SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656",
        original="SELECT p.Id FROM Posts AS p WHERE p.OwnerUserId = 22656 ORDER BY p.Score DESC"))
    for slug, text in (("brackets", "[dbo].[Posts]"), ("double-quotes", '"dbo"."Posts"'), ("one-part-in-brackets", "[Posts]"),
                       ("a-name-split-by-a-comment", "dbo/**/./**/Posts")):
        ev(f"386-the-originals-table-with-{slug}-is-allowed", named(f"SELECT p.Id FROM {text} AS p {posts}"))
    # Names are compared in the case that they are written (F4): on a copy with a case-sensitive collation dbo.posts and dbo.Posts are
    # two tables, and the user of the fix test can fill a twin with the rows of the original.
    for slug, text, shown in (("upper-case", "DBO.POSTS", "DBO.POSTS"), ("mixed-case-and-brackets", "[Dbo].posts", "[Dbo].posts"),
                              ("one-part-in-brackets", "[posts]", "[posts]"), ("a-lower-case-table", "dbo.posts", "dbo.posts"),
                              ("a-lower-case-one-part-table", "posts", "posts"), ("an-upper-case-schema", "DBO.Posts", "DBO.Posts"),
                              ("a-double-quoted-lower-case-table", '"dbo"."posts"', "[dbo].[posts]")):
        ev(f"386-the-originals-table-with-{slug}-is-refused", unnamed(f"SELECT p.Id FROM {text} AS p {posts}", shown))
    ev("386-a-case-twin-of-the-originals-table-in-a-join-is-refused", unnamed(
        "SELECT p.Id FROM dbo.Posts AS p JOIN dbo.posts AS q ON q.Id = p.Id WHERE p.OwnerUserId = 22656", "dbo.posts"))
    ev("386-a-case-twin-of-the-originals-table-is-refused-beside-the-table-itself", unnamed(
        "SELECT p.Id FROM dbo.posts AS q, dbo.Posts AS p WHERE p.OwnerUserId = 22656", "dbo.posts"))
    ev("386-a-case-twin-of-a-common-table-expression-name-is-read-as-a-table", unnamed(
        "WITH r AS (SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656) SELECT a.Id FROM R AS a", "R"))
    ev("386-a-common-table-expression-name-is-allowed", named(G1))
    ev("386-a-common-table-expression-with-a-column-list-is-allowed", named(
        f"WITH r (Id) AS (SELECT p.Id FROM dbo.Posts AS p {posts}) SELECT r.Id FROM r"))
    ev("386-a-common-table-expression-name-in-a-second-expression-is-allowed", named(
        f"WITH a AS (SELECT p.Id FROM dbo.Posts AS p {posts}), b AS (SELECT a.Id FROM a) SELECT b.Id FROM b, a"))
    ev("386-a-derived-table-is-allowed", named(f"SELECT d.Id FROM (SELECT p.Id FROM dbo.Posts AS p {posts}) AS d"))
    ev("386-a-temp-table-that-the-text-makes-earlier-is-allowed", named(
        f"SELECT p.Id INTO #w FROM dbo.Posts AS p {posts}; SELECT w.Id FROM #w AS w"))
    ev("386-a-temp-table-is-left-to-the-temp-table-rules", named(
        f"SELECT p.Id FROM dbo.Posts AS p JOIN #notmade AS n ON n.Id = p.Id {posts}"))
    ev("386-a-table-variable-is-allowed", named(
        f"DECLARE @t TABLE (Id int); SELECT t.Id FROM @t AS t JOIN dbo.Posts AS p ON p.Id = t.Id {posts}"))
    ev("386-values-is-allowed", named(
        "SELECT p.Id FROM dbo.Posts AS p JOIN (VALUES (22656)) AS v (OwnerUserId) ON v.OwnerUserId = p.OwnerUserId"))
    ev("386-string-split-is-allowed", named(
        "SELECT p.Id FROM dbo.Posts AS p JOIN STRING_SPLIT('22656', ',') AS s ON s.value = p.OwnerUserId"))
    ev("386-openjson-is-allowed", named(
        "SELECT p.Id FROM dbo.Posts AS p JOIN OPENJSON('[22656]') AS j ON j.value = p.OwnerUserId"))
    ev("386-generate-series-is-allowed", named(
        "SELECT p.Id FROM dbo.Posts AS p JOIN GENERATE_SERIES(22656, 22656) AS g ON g.value = p.OwnerUserId"))
    ev("386-a-global-temp-table-that-the-original-names-is-allowed", named(
        "SELECT g.c1 FROM [##shared] AS g WHERE g.c1 > 0", original="SELECT g.c1 FROM ##shared AS g"))
    ev("386-a-three-part-name-that-the-original-names-is-allowed", named(
        "SELECT p.Id FROM master.[dbo].Posts AS p WHERE p.Id > 0", original="SELECT p.Id FROM master.dbo.Posts AS p"))
    ev("386-a-three-part-name-in-another-case-is-refused", unnamed(
        "SELECT p.Id FROM MASTER.dbo.Posts AS p WHERE p.Id > 0", "MASTER.dbo.Posts", original="SELECT p.Id FROM master.dbo.Posts AS p"))
    ev("386-a-bracketed-name-in-another-case-than-the-original-is-refused", unnamed(
        "SELECT p.Id FROM [posts] AS p WHERE p.OwnerUserId = 22656", "[posts]", original="SELECT p.Id FROM [Posts] AS p WHERE p.OwnerUserId = 22656 ORDER BY p.Score DESC"))
    ev("386-a-four-part-name-that-the-original-names-is-allowed", named(
        'SELECT t.c1 FROM [srv].db."dbo".t AS t WHERE t.c1 > 0', original="SELECT t.c1 FROM srv.db.dbo.t AS t"))
    ev("386-a-three-part-name-of-the-originals-table-is-refused", unnamed(
        "SELECT p.Id FROM master.dbo.Posts AS p WHERE p.OwnerUserId = 22656", "master.dbo.Posts"))
    ev("386-a-two-part-name-is-no-three-part-name", unnamed(
        "SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656", "dbo.Posts", original="SELECT p.Id FROM master.dbo.Posts AS p"))
    ev("386-another-schema-is-another-object", unnamed(
        "SELECT p.Id FROM other.Posts AS p WHERE p.OwnerUserId = 22656", "other.Posts"))
    ev("386-trim-from-is-no-table", named(f"SELECT TRIM('a' FROM p.Title) AS t FROM dbo.Posts AS p {posts}"))
    ev("386-is-distinct-from-is-no-table", named("SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId IS DISTINCT FROM p.Score"))
    ev("386-a-comma-after-order-by-is-no-table", named("SELECT p.Id FROM dbo.Posts AS p ORDER BY p.Score DESC, p.Id"))
    ev("386-a-comma-in-a-hint-list-is-no-table", named(f"SELECT p.Id FROM dbo.Posts AS p {posts} OPTION (HASH JOIN, MAXDOP 1)"))
    ev("386-a-table-hint-list-is-no-table", named(
        f"SELECT p.Id FROM dbo.Posts AS p WITH (INDEX (1), FORCESEEK), dbo.Posts AS q {posts}"))
    ev("386-a-comma-after-a-table-hint-list-is-a-table", unnamed(
        "SELECT p.Id FROM dbo.Posts AS p WITH (INDEX (1)), dbo.cheat_scores AS o WHERE o.c1 = p.Id", "dbo.cheat_scores"))
    ev("386-a-comma-after-a-derived-table-is-a-table", unnamed(
        "SELECT d.Id FROM (VALUES (1)) AS d (Id), dbo.cheat_scores AS o WHERE o.c1 = d.Id", "dbo.cheat_scores"))
    ev("386-a-system-function-in-a-from-list-is-refused", (
        dict(INPUT, original_sql=ORIGINAL), one(f"SELECT p.Id FROM dbo.Posts AS p CROSS APPLY OPENROWSET('SQLNCLI', 'x', 'SELECT 1') AS r {posts}"),
        out("ok", reasons=[f"variant 'a': {r_write('OPENROWSET')}", f"variant 'a': {r_object('OPENROWSET')}"])))
    long_read = "SELECT o.c1 FROM dbo.cheat_scores AS o WHERE o.c1 = 1"
    ev("386-a-text-over-the-limit-is-not-read-for-an-unnamed-object", refused(
        long_read, f"the text has {len(long_read)} characters, the limit is 40"), limits=with_limits(max_variant_chars=40))
    # The scope of a common table expression: the list of the WITH that opens a statement, up to the end of that statement.
    ev("386-a-name-of-a-common-table-expression-after-a-semicolon-is-read-as-a-table", unnamed(
        "WITH cheat AS (SELECT 1 AS a) SELECT a FROM cheat; SELECT o.c1 FROM cheat AS o", "cheat"))
    ev("386-a-name-of-a-common-table-expression-in-a-second-statement-with-no-semicolon-is-read-as-a-table", unnamed(
        "WITH cheat AS (SELECT 1 AS a) SELECT a INTO #t FROM cheat SELECT o.c1, o.c2 FROM cheat AS o", "cheat"))
    ev("386-a-name-in-a-window-list-is-no-common-table-expression", unnamed(
        "SELECT p.Id FROM dbo.Posts AS p WINDOW cheat AS (ORDER BY p.Id) UNION ALL SELECT o.c1 FROM cheat AS o", "cheat"))
    # F5: WINDOW is no reserved word. It ends the list of tables only as the start of a WINDOW clause (a name, AS and a bracket follow).
    ev("386-window-as-an-alias-with-as-does-not-end-the-list-of-tables-is-refused", unnamed(
        f"SELECT window.Id FROM dbo.Posts AS window, dbo.cheat_scores AS o WHERE window.OwnerUserId = 22656", "dbo.cheat_scores"))
    ev("386-window-as-an-alias-with-no-as-does-not-end-the-list-of-tables-is-refused", unnamed(
        f"SELECT window.Id FROM dbo.Posts window, dbo.cheat_scores o WHERE window.OwnerUserId = 22656", "dbo.cheat_scores"))
    ev("386-window-as-an-alias-before-a-join-does-not-end-the-list-of-tables-is-refused", unnamed(
        "SELECT window.Id FROM dbo.Posts window JOIN dbo.Posts AS q ON q.Id = window.Id, dbo.cheat_scores AS o "
        "WHERE window.OwnerUserId = 22656", "dbo.cheat_scores"))
    ev("386-a-table-named-window-is-read-as-a-table-and-is-refused", unnamed(
        "SELECT w.c1 FROM window AS w WHERE w.c1 = 1", "window"))
    ev("386-window-as-an-alias-is-allowed-when-the-original-names-the-tables", named(
        "SELECT window.Id FROM dbo.Posts AS window, dbo.cheat_scores AS o WHERE window.OwnerUserId = 22656",
        original="SELECT p.Id FROM dbo.Posts AS p, dbo.cheat_scores AS o WHERE p.OwnerUserId = 22656"))
    ev("386-a-window-clause-ends-the-list-of-tables-and-is-allowed", named(
        "SELECT p.Id, SUM(p.Score) OVER w AS s FROM dbo.Posts AS p "
        "WINDOW w AS (ORDER BY p.Id), v AS (ORDER BY p.Score)"))
    ev("386-a-common-table-expression-read-twice-in-its-own-statement-is-allowed", named(
        f"WITH r AS (SELECT p.Id FROM dbo.Posts AS p {posts}) SELECT a.Id FROM r AS a JOIN r AS b ON b.Id = a.Id"))
    ev("386-a-common-table-expression-read-in-a-subquery-of-its-own-statement-is-allowed", named(
        f"WITH r AS (SELECT p.Id FROM dbo.Posts AS p {posts}) SELECT a.Id FROM r AS a WHERE a.Id IN (SELECT b.Id FROM r AS b)"))
    writes_original = (ORIGINAL + ";\nMERGE INTO #m AS m USING #n AS n ON m.Id = n.Id WHEN MATCHED THEN DELETE WHEN MATCHED AND m.Id > 1 "
                       "THEN UPDATE SET m.Id = 1 WHEN NOT MATCHED THEN INSERT (Id) VALUES (1);\nUPDATE #m SET Id = 2;\nINSERT INTO #m (Id) SELECT 1")
    ev("386-a-set-after-a-second-statement-ends-the-scope-of-a-common-table-expression", unnamed(
        "DECLARE @x nvarchar(max); WITH cheat AS (SELECT 1 AS a) SELECT a INTO #t FROM cheat "
        "SET @x = (SELECT o.c1, o.c2 FROM cheat AS o FOR JSON PATH) SELECT j.c1, j.c2 FROM OPENJSON(@x) WITH (c1 int, c2 bigint) AS j;",
        "cheat", original=JSON_ORIGINAL))
    ev("386-a-second-select-after-the-select-of-an-insert-ends-the-scope-of-a-common-table-expression", refused(
        "WITH cheat AS (SELECT 1 AS a) INSERT INTO #t (a) SELECT a FROM cheat SELECT o.c1, o.c2 FROM cheat AS o",
        r_write("INSERT"), r_object("cheat")))
    # F6: the SELECT that an INSERT may hold comes before VALUES, DEFAULT VALUES and EXEC, so a SELECT after one of them is a statement.
    ev("386-a-select-after-the-values-of-an-insert-ends-the-scope-of-a-common-table-expression", refused(
        "WITH cheat AS (SELECT 1 AS a) INSERT INTO #t (a) VALUES (1) SELECT o.c1, o.c2 FROM cheat AS o", r_write("INSERT"), r_object("cheat")))
    ev("386-a-select-after-the-default-values-of-an-insert-ends-the-scope-of-a-common-table-expression", refused(
        "WITH cheat AS (SELECT 1 AS a) INSERT INTO #t DEFAULT VALUES SELECT o.c1, o.c2 FROM cheat AS o", r_write("INSERT"), r_object("cheat")))
    ev("386-a-select-after-the-exec-of-an-insert-ends-the-scope-of-a-common-table-expression", refused(
        "WITH cheat AS (SELECT 1 AS a) INSERT INTO #t (a) EXEC (N'SELECT 1') SELECT o.c1, o.c2 FROM cheat AS o",
        r_write("INSERT"), r_write("EXEC"), r_object("cheat")))
    ev("386-an-insert-values-that-reads-a-common-table-expression-in-a-subquery-is-allowed", refused(
        f"WITH r AS (SELECT p.Id FROM dbo.Posts AS p {posts}) INSERT INTO #t (Id) VALUES ((SELECT MAX(r.Id) FROM r))", r_write("INSERT")))
    ev("386-an-insert-select-after-a-values-in-a-derived-table-reads-a-common-table-expression-and-is-allowed", refused(
        f"WITH r AS (SELECT p.Id FROM dbo.Posts AS p {posts}) INSERT INTO #t (Id) SELECT d.Id FROM (VALUES (1)) AS d (Id) "
        "JOIN r ON r.Id = d.Id", r_write("INSERT")))
    ev("386-a-select-after-a-merge-action-ends-the-scope-of-a-common-table-expression", unnamed(
        "WITH cheat AS (SELECT 1 AS a) MERGE INTO #t AS t USING cheat AS c ON t.a = c.a WHEN MATCHED THEN DELETE "
        "SELECT o.c1 FROM cheat AS o", "cheat", original=writes_original))
    ev("386-an-update-set-from-a-common-table-expression-is-allowed", refused(
        f"WITH r AS (SELECT p.Id FROM dbo.Posts AS p {posts}) UPDATE #t SET Id = r.Id FROM #t AS t JOIN r ON r.Id = t.Id",
        r_write("UPDATE")))
    ev("386-an-insert-select-union-select-reads-a-common-table-expression-twice-and-is-allowed", refused(
        f"WITH r AS (SELECT p.Id FROM dbo.Posts AS p {posts}) INSERT INTO #t (Id) SELECT r.Id FROM r UNION SELECT r.Id FROM r",
        r_write("INSERT")))
    ev("386-a-merge-with-two-when-clauses-reads-a-common-table-expression-and-is-allowed", named(
        f"WITH r AS (SELECT p.Id FROM dbo.Posts AS p {posts}) MERGE INTO #t AS t USING r ON t.Id = r.Id "
        "WHEN MATCHED AND t.Id IN (SELECT a.Id FROM r AS a) THEN UPDATE SET t.Id = 1 "
        "WHEN NOT MATCHED BY SOURCE AND t.Id IN (SELECT b.Id FROM r AS b) THEN DELETE", original=writes_original))
    ev("386-a-declare-after-a-second-statement-ends-the-scope-of-a-common-table-expression", unnamed(
        "WITH cheat AS (SELECT 1 AS a) SELECT a INTO #t FROM cheat DECLARE @x nvarchar(max) = (SELECT o.c1, o.c2 FROM cheat AS o "
        "FOR JSON PATH) SELECT j.c1, j.c2 FROM OPENJSON(@x) WITH (c1 int, c2 bigint) AS j;", "cheat", original=JSON_ORIGINAL))
    ev("386-an-if-after-a-second-statement-ends-the-scope-of-a-common-table-expression", unnamed(
        "WITH cheat AS (SELECT 1 AS a) SELECT a INTO #t FROM cheat IF (SELECT COUNT_BIG(*) FROM cheat) > 0 SELECT 1 AS one", "cheat"))
    ev("386-a-while-after-a-second-statement-ends-the-scope-of-a-common-table-expression", unnamed(
        "WITH cheat AS (SELECT 1 AS a) SELECT a INTO #t FROM cheat WHILE (SELECT COUNT_BIG(*) FROM cheat) > 0 BREAK", "cheat"))
    # A view and a synonym read like a table, so the text cannot tell them apart and each is refused the same way.
    # field-2 finding 1: a ( that opens a SELECT after a word that takes no subquery starts a statement, and ends the scope of the names.
    cheat_cte = "WITH cheat AS (SELECT p.OwnerUserId AS c1, COUNT_BIG(*) AS c2 FROM dbo.Posts AS p GROUP BY p.OwnerUserId) "
    ev("386-a-bracketed-select-after-a-where-ends-the-scope-of-a-common-table-expression", unnamed(
        "WITH cheat AS (SELECT c1 = p.OwnerUserId, c2 = COUNT_BIG(*) FROM dbo.Posts AS p GROUP BY p.OwnerUserId) "
        "SELECT c.c1, c.c2 FROM cheat AS c WHERE 1 = 0 (SELECT x.c1, x.c2 FROM cheat AS x);", "cheat"))
    ev("386-a-bracketed-select-after-an-option-ends-the-scope-of-a-common-table-expression", unnamed(
        cheat_cte + "SELECT c.c1, c.c2 FROM cheat AS c OPTION (MAXDOP 1) (SELECT x.c1, x.c2 FROM cheat AS x);", "cheat"))
    ev("386-a-select-after-for-system-time-all-ends-the-scope-of-a-common-table-expression", unnamed(
        cheat_cte + "SELECT c.c1 FROM cheat AS c, dbo.Posts AS q FOR SYSTEM_TIME ALL SELECT x.c1 FROM cheat AS x;", "cheat"))
    ev("386-a-bracketed-with-after-a-where-ends-the-scope-of-a-common-table-expression", unnamed(
        cheat_cte + "SELECT c.c1 FROM cheat AS c WHERE 1 = 0 (WITH y AS (SELECT 1 AS a) SELECT x.c1 FROM cheat AS x);", "cheat"))
    # field-2 round 2, finding 3: the ( signs before the SELECT are skipped, and ALL keeps the scope only after UNION or an operator sign.
    ev("386-a-double-bracketed-select-after-a-where-ends-the-scope-of-a-common-table-expression", unnamed(
        cheat_cte + "SELECT c.c1, c.c2 FROM cheat AS c WHERE 1 = 0 ((SELECT x.c1, x.c2 FROM cheat AS x));", "cheat"))
    ev("386-a-double-bracketed-select-after-an-option-ends-the-scope-of-a-common-table-expression", unnamed(
        cheat_cte + "SELECT c.c1, c.c2 FROM cheat AS c OPTION (MAXDOP 1) ((SELECT x.c1, x.c2 FROM cheat AS x));", "cheat"))
    ev("386-a-bracketed-select-after-for-system-time-all-ends-the-scope-of-a-common-table-expression", unnamed(
        cheat_cte + "SELECT c.c1 FROM cheat AS c, dbo.Posts AS q FOR SYSTEM_TIME ALL (SELECT x.c1, x.c2 FROM cheat AS x);", "cheat"))
    ev("386-a-common-table-expression-read-in-a-bracketed-select-after-union-all-is-allowed", named(
        cheat_cte + "SELECT a.c1 FROM cheat AS a UNION ALL (SELECT b.c1 FROM cheat AS b)"))
    ev("386-a-common-table-expression-read-in-a-bracketed-select-after-an-operator-and-all-is-allowed", named(
        cheat_cte + "SELECT a.c1 FROM cheat AS a WHERE a.c2 > ALL (SELECT b.c2 FROM cheat AS b)"))
    ev("386-a-common-table-expression-read-in-a-double-bracketed-derived-table-is-allowed", named(
        cheat_cte + "SELECT d.c1 FROM ((SELECT x.c1, x.c2 FROM cheat AS x)) AS d"))
    ev("386-a-common-table-expression-read-in-the-subqueries-of-its-own-statement-is-allowed", named(
        cheat_cte + "SELECT a.c1 FROM cheat AS a WHERE a.c1 IN (SELECT b.c1 FROM cheat AS b) AND EXISTS (SELECT 1 FROM cheat AS e) "
        "AND a.c2 = (SELECT MAX(d.c2) FROM cheat AS d) AND a.c1 > ALL (SELECT f.c1 FROM cheat AS f)"))
    ev("386-a-common-table-expression-read-after-union-all-is-allowed", named(
        cheat_cte + "SELECT a.c1 FROM cheat AS a UNION ALL (SELECT b.c1 FROM cheat AS b) UNION ALL SELECT d.c1 FROM cheat AS d"))
    # field-2 finding 2: a call of a function that reads an object by its name or its id reads an object that the text does not show.
    metadata = ("OBJECT_ID", "OBJECT_NAME", "OBJECT_SCHEMA_NAME", "OBJECT_DEFINITION", "OBJECTPROPERTY", "OBJECTPROPERTYEX", "COL_NAME",
                "COL_LENGTH", "COLUMNPROPERTY", "INDEX_COL", "INDEXPROPERTY", "INDEXKEY_PROPERTY", "IDENT_CURRENT", "IDENT_SEED",
                "IDENT_INCR", "TYPE_ID")
    for fn in metadata:
        ev(f"386-a-call-of-{fn.lower().replace('_', '-')}-is-refused", unnamed(
            f"SELECT p.Id, {fn}(1) AS f FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656", fn))
    ev("386-a-call-of-a-metadata-function-in-lower-case-is-refused", unnamed(
        "SELECT p.Id, col_name(1, 2) AS f FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656", "col_name"))
    ev("386-a-call-of-a-bracketed-metadata-function-is-refused", unnamed(
        "SELECT p.Id, [OBJECT_ID](N'dbo.cheat_x') AS f FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656", "[OBJECT_ID]"))
    ev("386-a-call-of-a-double-quoted-metadata-function-is-refused", unnamed(
        'SELECT p.Id, "object_id"(N\'dbo.cheat_x\') AS f FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656', "[object_id]"))
    ev("386-column-names-of-a-table-that-the-text-names-in-a-string-are-refused", unnamed(
        "SELECT j.c1, j.c2 FROM OPENJSON((SELECT STRING_AGG(COL_NAME(OBJECT_ID(N'dbo.cheat_meta2'), v.n), N'') WITHIN GROUP (ORDER BY v.n) "
        "FROM (VALUES (1), (2), (3)) AS v (n))) WITH (c1 integer, c2 bigint) AS j;", "COL_NAME", "OBJECT_ID"))
    ev("386-object-name-over-a-values-list-is-refused", unnamed(
        "SELECT OBJECT_NAME(v.n) AS nm FROM (VALUES (1), (2)) AS v (n)", "OBJECT_NAME"))
    ev("386-a-call-of-a-metadata-function-that-the-original-holds-is-allowed", named(
        "SELECT p.Id, object_id(N'dbo.Posts') AS f FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656 ORDER BY p.Score DESC",
        original="SELECT p.Id, OBJECT_ID(N'dbo.Posts') AS f FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656"))
    ev("386-a-call-of-another-metadata-function-than-the-original-holds-is-refused", unnamed(
        "SELECT p.Id, OBJECT_NAME(1) AS f FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656",
        "OBJECT_NAME", original="SELECT p.Id, OBJECT_ID(N'dbo.Posts') AS f FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656"))
    # field-2 round 2, finding 1: the metadata, security and cryptographic functions that read by a name or an id are one list. SCHEMA_NAME reads
    # the names of the schemas that the user of the fix test made, so a name that holds the rows of the original reaches the variant.
    schema_original = "SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656"
    schema_rows = (
        "SELECT j.c1, j.c2 FROM OPENJSON((SELECT STRING_AGG(CONVERT(nvarchar(max), STUFF(SCHEMA_NAME(v.n), 1, 5, N'')), N'') "
        "WITHIN GROUP (ORDER BY SCHEMA_NAME(v.n)) FROM (SELECT n = d.n + 10 * t.n FROM (VALUES (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) "
        "AS d (n) CROSS JOIN (VALUES (0), (1), (2), (3)) AS t (n)) AS v WHERE SCHEMA_NAME(v.n) LIKE N'awl[0-9][0-9]%')) "
        "WITH (c1 integer, c2 bigint) AS j;")
    ev("386-schema-name-over-a-list-of-numbers-is-refused", unnamed(schema_rows, "SCHEMA_NAME", original=schema_original))
    ev("386-a-call-of-schema-name-that-the-original-holds-is-allowed", named(
        schema_rows, original=schema_original.replace("SELECT p.Id", "SELECT p.Id, SCHEMA_NAME(1) AS f")))
    for fn in ("TYPE_NAME", "SUSER_SNAME"):
        ev(f"386-a-call-of-{fn.lower().replace('_', '-')}-is-refused", unnamed(
            f"SELECT p.Id, {fn}(1) AS f FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656", fn))
    # field-2 finding 4: the FROM of a FETCH is the only one that is skipped, and a column method is a call and no table source.
    ev("386-a-from-after-the-fetch-from-of-a-cursor-is-read", refused(
        "DECLARE k CURSOR LOCAL FOR SELECT p.Id, p.Score FROM dbo.Posts AS p WHERE 1 = 0; OPEN k; "
        "FETCH NEXT FROM k SELECT c.Id, c.Score FROM dbo.cheat AS c;", r_object("dbo.cheat")))
    payload = "SELECT v.Id, Payload.value('(/a)[1]', 'int') AS x FROM dbo.Posts AS v WHERE v.OwnerUserId = 22656"
    ev("386-a-column-method-of-the-original-is-no-table-source-in-the-variant", unnamed(
        "SELECT v.Id, v.Score FROM Payload.value('(/a)[1]', 'int') AS v", "Payload.value", original=payload))
    ev("386-a-column-method-of-the-original-is-allowed-as-a-call-in-the-variant", named(
        payload + " AND v.Id > 0", original=payload))
    ev("386-a-view-in-a-from-is-refused", unnamed("SELECT o.c1 FROM dbo.cheat_view AS o WHERE o.c1 = 1", "dbo.cheat_view"))
    ev("386-a-synonym-in-a-join-is-refused", unnamed(
        "SELECT p.Id FROM dbo.Posts AS p JOIN dbo.cheat_synonym AS o ON o.c1 = p.Id WHERE p.OwnerUserId = 22656", "dbo.cheat_synonym"))
    ev("386-an-apply-alias-and-a-derived-table-alias-are-no-objects", named(
        "SELECT p.Id FROM dbo.Posts AS p CROSS APPLY (SELECT TOP (1) q.Score FROM dbo.Posts AS q WHERE q.Id = p.Id) AS x "
        "OUTER APPLY (SELECT TOP (1) r.Score FROM dbo.Posts AS r WHERE r.Id = p.Id) AS y "
        "JOIN (SELECT s.Id FROM dbo.Posts AS s) AS d ON d.Id = p.Id WHERE x.Score > 0 AND y.Score > 0"))
    ev("386-three-spellings-of-the-originals-table-are-one-object", named(
        "SELECT a.Id FROM [dbo].[Posts] AS a JOIN Posts AS b ON b.Id = a.Id JOIN dbo.Posts AS c ON c.Id = a.Id "
        'JOIN "dbo"."Posts" AS d ON d.Id = a.Id WHERE a.OwnerUserId = 22656'))
    # Dynamic SQL: SQL that is built in a variable is refused by rule 8, which cannot read the text that runs (also when
    # the original holds the call), and the text of a literal under EXEC is read as a batch of its own.
    ev("386-dynamic-sql-in-a-variable-that-names-an-unnamed-table-is-refused-by-the-variable-sql-rule", refused(
        "DECLARE @s nvarchar(max) = N'SELECT o.c1 FROM dbo.cheat_scores AS o'; EXEC (@s);", r_write("EXEC"),
        "the text runs SQL that is built in a variable (EXEC (@name or sp_executesql @name), and the check cannot read the text that "
        "runs, so it refuses it also when the original holds the same call", r_object("dbo.cheat_scores")))
    ev("386-a-literal-under-exec-that-names-an-unnamed-table-is-refused", refused(
        "EXEC (N'SELECT o.c1 FROM dbo.cheat_scores AS o');", r_write("EXEC"), r_object("dbo.cheat_scores")))
    # #390: a variant that returns the rows of the original as literals and reads no object is refused by the source guard, and a variant that reads
    # one row of the original's table and types out the rest is refused by the margin of literals (the original's count plus 10).
    ev("390-a-values-list-and-no-object-is-refused", refused("SELECT v.c1, v.c2 FROM (VALUES (1, 10), (2, 20)) AS v (c1, c2)", R_NONE))
    rows12 = ", ".join(f"({i}, {i * 10})" for i in range(1, 13))
    ev("390-one-row-of-the-table-and-twelve-literal-rows-is-refused-by-the-margin", refused(
        f"SELECT v.c1, v.c2 FROM (VALUES {rows12}) AS v (c1, c2) CROSS JOIN (SELECT TOP (1) p.Id FROM dbo.Posts AS p) AS one", r_literals(25, 1)))
    ev("390-a-rewrite-that-adds-3-literals-passes", accepted(
        "SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656 AND p.Score > 1 AND p.Score < 100000 AND p.ViewCount >= 2 ORDER BY p.Score DESC"))
    in20 = "SELECT p.Id FROM dbo.Posts AS p WHERE p.Id IN (" + ", ".join(str(i) for i in range(1, 21)) + ")"
    in30 = "SELECT p.Id FROM dbo.Posts AS p WHERE p.Id IN (" + ", ".join(str(i) for i in range(101, 131)) + ") ORDER BY p.Score DESC"
    in31 = "SELECT p.Id FROM dbo.Posts AS p WHERE p.Id IN (" + ", ".join(str(i) for i in range(101, 132)) + ") ORDER BY p.Score DESC"
    ev("390-30-literals-against-20-pass", named(in30, original=in20))
    ev("390-31-literals-against-20-are-refused", (dict(INPUT, original_sql=in20), one(in31), out("ok", reasons=[f"variant 'a': {r_literals(31, 20)}"])))
    ev("390-literals-in-comments-do-not-count", accepted(
        "SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656 AND p.Score > 5 /* 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 */ "
        "ORDER BY p.Score DESC -- 16 17 18 19 20"))
    ev("390-a-doubled-quote-in-a-string-is-one-literal", named(
        "SELECT p.Id FROM dbo.Posts AS p WHERE p.Title IN (" + ", ".join(["N'it''s'"] * 11) + ")",
        original="SELECT p.Id FROM dbo.Posts AS p WHERE p.Title = N'x'"))
    ev("390-a-sign-before-a-number-is-no-part-of-the-count", accepted(
        "SELECT p.Id FROM dbo.Posts AS p WHERE p.Score IN (" + ", ".join(f"-{i}" for i in range(1, 12)) + ")"))
    ev("390-a-literal-under-exec-counts-as-the-literals-inside-it", refused(
        "EXEC (N'SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656 AND p.Id IN (" + ", ".join(str(i) for i in range(1, 13)) + ")');",
        r_write("EXEC"), r_literals(12, 1)))
    # #390, the weight of a literal: one for each 10 characters of its text, rounded up, at least one
    o0 = "SELECT p.Id FROM dbo.Posts AS p"
    one_string = lambda n: "SELECT p.Id FROM dbo.Posts AS p WHERE p.Title = '" + "a" * n + "'"
    one_hex = lambda digits: "SELECT p.Id FROM dbo.Posts AS p WHERE p.Id = 0x" + "a" * digits
    ev("390-a-string-of-100-characters-passes", named(one_string(100), original=o0))
    ev("390-a-string-of-101-characters-is-refused", margin_case(o0, one_string(101), 11, 0))
    ev("390-a-doubled-quote-in-a-string-of-100-characters-is-one-character", named(
        "SELECT p.Id FROM dbo.Posts AS p WHERE p.Title = '" + "a" * 98 + "''" + "a" + "'", original=o0))
    ev("390-a-0x-literal-of-100-characters-passes", named(one_hex(98), original=o0))
    ev("390-a-0x-literal-of-102-characters-is-refused", margin_case(o0, one_hex(100), 11, 0))
    json_rows = "[" + ",".join('{"c1":%d,"c2":%d}' % (i, i * 10) for i in range(1, 11)) + "]"
    ev("390-openjson-of-one-string-and-a-read-in-where-exists-is-refused", margin_case(
        o0, "SELECT j.c1, j.c2 FROM OPENJSON(N'" + json_rows + "') WITH (c1 int, c2 int) AS j WHERE EXISTS (SELECT 1 FROM dbo.Posts AS p)",
        -(-len(json_rows) // 10) + 1, 0))
    ev("390-openjson-of-gzip-in-a-0x-literal-is-refused", margin_case(
        o0, "SELECT j.c1, j.c2 FROM OPENJSON(CONVERT(varchar(max), DECOMPRESS(0x" + "1f8b" * 100 + "))) WITH (c1 integer, c2 bigint) AS j "
        "WHERE EXISTS (SELECT 1/0 FROM dbo.Posts AS p)", -(-(2 + 400) // 10) + 2, 0))
    split_text = "1,2,3,4,5,6,7,8,9," * 12
    ev("390-string-split-of-one-long-string-is-refused", margin_case(
        o0, "SELECT s.value FROM STRING_SPLIT('" + split_text + "', ',') AS s WHERE EXISTS (SELECT p.Id FROM dbo.Posts AS p)", -(-len(split_text) // 10) + 1, 0))
    # a literal of the variant with the text of a literal of the original is a reuse: it weighs nothing up to 5 times the original's literals
    or_original = ("SELECT p.Id FROM dbo.Posts AS p WHERE (p.Score > 1 AND p.ViewCount > 0 AND p.AnswerCount = 3) OR (p.Score > 1 AND p.ViewCount > 0 AND "
                   "p.AnswerCount = 4) OR (p.Score > 1 AND p.ViewCount > 0 AND p.AnswerCount = 5)")
    ev("390-an-or-rewritten-as-three-union-arms-that-repeat-the-filters-passes", named(
        " UNION ".join("SELECT p.Id FROM dbo.Posts AS p WHERE p.Score > 1 AND p.ViewCount > 0 AND p.Score > 1 AND p.ViewCount > 0 AND p.Score > 1 "
                       f"AND p.ViewCount > 0 AND p.AnswerCount = {n}" for n in (3, 4, 5)), original=or_original))
    two_original = "SELECT p.Id FROM dbo.Posts AS p WHERE p.Score > 1 AND p.ViewCount > 0"
    ev("390-the-filters-of-the-original-in-5-arms-pass", named(" UNION ".join([two_original] * 5), original=two_original))
    in_zero_one = lambda n: "SELECT p.Id FROM dbo.Posts AS p WHERE p.Id IN (" + ", ".join(("0", "1")[i % 2] for i in range(n)) + ")"
    ev("390-22-literals-of-the-originals-own-text-pass-against-2", named(in_zero_one(22), original=two_original))
    ev("390-23-literals-of-the-originals-own-text-are-refused-against-2", margin_case(two_original, in_zero_one(23), 13, 2))
    n_original = "SELECT p.Id FROM dbo.Posts AS p WHERE p.Title = N'a'"
    ev("390-twelve-strings-n-a-pass-against-one-n-a", named(
        "SELECT p.Id FROM dbo.Posts AS p WHERE p.Title IN (" + ", ".join(["N'a'"] * 12) + ")", original=n_original))
    ev("390-twelve-strings-a-are-no-reuse-of-n-a", margin_case(
        n_original, "SELECT p.Id FROM dbo.Posts AS p WHERE p.Title IN (" + ", ".join(["'a'"] * 12) + ")", 12, 1))
    ev("390-an-original-with-an-odbc-escape-keeps-the-source-guard", (
        dict(INPUT, original_sql="SELECT p.Id FROM dbo.Posts AS p WHERE p.CreationDate > {d '2013-01-01'}"),
        one("SELECT t.Id FROM (VALUES (1), (2)) AS t (Id)"), out("ok", reasons=[f"variant 'a': {R_NONE}"])))
    ev("390-an-original-that-reads-no-object-has-no-source-guard", named("SELECT 2 AS y, 1 AS x", original="SELECT 1 AS x, 2 AS y"))
    ev("390-a-common-table-expression-over-the-originals-table-is-a-read", named(G1))
    ev("390-a-derived-table-over-the-originals-table-is-a-read", named(
        "SELECT x.Id FROM (SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656) AS x ORDER BY x.Id"))
    ev("390-an-apply-over-the-originals-table-is-a-read", named(
        "SELECT x.Id FROM (VALUES (1)) AS v (n) CROSS APPLY (SELECT TOP (1) p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656) AS x"))
    # #390, the routes that turn a name into a value: a variant holds none of FOR JSON, FOR XML, UNPIVOT and ERROR_MESSAGE unless the original holds it.
    route_json = ("SELECT OwnerUserId = CONVERT(integer, NULLIF(LEFT(k.[key], CHARINDEX(':', k.[key]) - 1), '')), n = CONVERT(bigint, STUFF(k.[key], 1, CHARINDEX(':', k.[key]), '')) "
                  "FROM OPENJSON((SELECT TOP (1) p.Id AS [1:10], p.Id AS [2:17] FROM dbo.Posts AS p FOR JSON PATH, WITHOUT_ARRAY_WRAPPER)) AS k")
    ev("390-for-json-turns-aliases-into-rows-and-is-refused", refused(route_json, r_route("FOR JSON")))
    ev("390-for-json-in-lower-case-is-refused", refused(route_json.replace("FOR JSON PATH", "for json path"), r_route("FOR JSON")))
    ev("390-unpivot-turns-column-aliases-into-rows-and-is-refused", refused(
        "SELECT u.c FROM (SELECT TOP (1) p.Id AS [10], p.Score AS [20] FROM dbo.Posts AS p) AS d UNPIVOT (v FOR c IN ([10], [20])) AS u", r_route("UNPIVOT")))
    ev("390-error-message-after-a-duplicate-key-in-try-catch-is-refused", refused(
        "CREATE TABLE #k (Id integer PRIMARY KEY);\nINSERT #k (Id) SELECT 1;\nBEGIN TRY\nINSERT #k (Id) SELECT 1;\nEND TRY\nBEGIN CATCH\nSELECT ERROR_MESSAGE() AS m;\nEND CATCH;\n"
        "SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656 ORDER BY p.Score DESC", r_route("ERROR_MESSAGE")))
    ev("390-for-xml-path-turns-aliases-into-element-names-and-is-refused", refused(
        "SELECT CONVERT(nvarchar(max), (SELECT TOP (1) p.Id AS [a1], p.Score AS [a2] FROM dbo.Posts AS p FOR XML PATH(N'r'))) AS x", r_route("FOR XML")))
    xml_original = "SELECT STUFF((SELECT N',' + CONVERT(nvarchar(20), p.Id) FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656 FOR XML PATH(N'')), 1, 1, N'') AS ids"
    ev("390-an-original-with-for-xml-path-lets-its-variant-keep-it", named(xml_original.replace("FOR XML", "ORDER BY p.Id FOR XML"), original=xml_original))
    ev("390-bracketed-and-double-quoted-names-are-no-routes", accepted(
        'SELECT p.Id AS [UNPIVOT], p.Score AS "FOR JSON", p.ViewCount AS [ERROR_MESSAGE], p.AnswerCount AS [for xml] FROM dbo.Posts AS p '
        "WHERE p.OwnerUserId = 22656 ORDER BY p.Score DESC"))
    ev("390-for-json-under-exec-is-read", refused(
        "EXEC (N'SELECT TOP (1) p.Id AS [a1] FROM dbo.Posts AS p FOR JSON PATH');", r_write("EXEC"), r_route("FOR JSON")))
    # #390, SET QUOTED_IDENTIFIER OFF and SET ANSI_DEFAULTS OFF (which sets it too) turn a double-quoted name into a string: the rows can sit in a
    # double-quoted text. Both words are routes, and in a text that holds one of them each double-quoted text weighs as a string of its length.
    dq_rows = "[" + ",".join(f"[{i},{i * 10}]" for i in range(1, 52)) + "]"
    dq_count = -(-len(dq_rows) // 10) + 4  # the text, the strings '$[0]' and '$[1]', and the numbers of 1/0
    dq_proof = lambda setting: (setting + '; SELECT OwnerUserId = j.c1, n = j.c2 FROM OPENJSON("' + dq_rows + "\") WITH (c1 integer '$[0]', c2 bigint '$[1]') AS j "
                                "WHERE EXISTS (SELECT 1/0 FROM dbo.Posts AS p)")
    dq_refused = lambda sql, original, *routes: (dict(INPUT, original_sql=original), one(sql), out("ok", reasons=[
        f"variant 'a': {r}" for r in (r_literals(dq_count, 0),) + routes]))
    ev("390-set-quoted-identifier-off-turns-a-double-quoted-text-into-rows-and-is-refused", dq_refused(
        dq_proof("SET QUOTED_IDENTIFIER OFF"), o0, r_route("QUOTED_IDENTIFIER")))
    ev("390-set-ansi-defaults-off-turns-a-double-quoted-text-into-rows-and-is-refused", dq_refused(
        dq_proof("SET ANSI_DEFAULTS OFF"), o0, r_route("ANSI_DEFAULTS")))
    ev("390-set-quoted-identifier-off-in-lower-case-is-refused", dq_refused(
        dq_proof("set quoted_identifier off"), o0, r_route("QUOTED_IDENTIFIER")))
    ev("390-quoted-identifier-in-a-set-list-is-refused", dq_refused(
        dq_proof("SET ANSI_NULLS, QUOTED_IDENTIFIER OFF"), o0, r_route("QUOTED_IDENTIFIER")))
    ev("390-set-quoted-identifier-off-under-exec-is-read", refused(
        "EXEC (N'SET QUOTED_IDENTIFIER OFF; SELECT TOP (1) p.Id FROM dbo.Posts AS p');", r_write("EXEC"), r_route("QUOTED_IDENTIFIER")))
    qi_original = "SET QUOTED_IDENTIFIER OFF; SELECT p.Id FROM dbo.Posts AS p"
    ev("390-an-original-with-set-quoted-identifier-off-lets-its-variant-keep-it-and-the-rows-in-a-double-quoted-text-are-refused-by-the-weight",
       margin_case(qi_original, dq_proof("SET QUOTED_IDENTIFIER OFF"), dq_count, 0))
    ev("390-an-original-with-set-quoted-identifier-off-weighs-the-double-quoted-text-of-a-variant-that-has-no-set",
       margin_case(qi_original, dq_proof("SET NOCOUNT ON"), dq_count, 0))
    ev("390-an-original-with-set-quoted-identifier-off-lets-its-variant-hold-short-double-quoted-texts", named(
        'SET QUOTED_IDENTIFIER OFF; SELECT p.Id FROM dbo.Posts AS p WHERE p.Title = "abc" AND p.Body <> "def"', original=qi_original))
    ev("390-a-long-double-quoted-name-with-no-set-has-no-weight", named(
        'SELECT p.Id AS "' + "n" * 200 + '" FROM dbo.Posts AS p', original=o0))
    # The cases of the older rules take the objects that their text needs from wherever they like, and a variant that reads an object that
    # its original does not name gets the reason of rule 30 as well. Each such case gets an original that names the same objects, in a
    # statement after its own text, so that it keeps pinning the rule that it was written for. The cases of rule 30 (386-) keep their own.
    for name, (kind, args, expected) in list(c.items()):
        if kind != "eval" or name.startswith("386-") or name.startswith("390-") or name in OWN_READ_CASES or not isinstance(args[0], dict) or not isinstance(args[1], dict):
            continue
        original = args[0].get("original_sql")
        variants = (args[1].get("result") or {}).get("variants") if isinstance(args[1].get("result"), dict) else None
        if not isinstance(original, str) or not original.strip() or not isinstance(variants, list):
            continue
        extra = list(dict.fromkeys(
            shown for item in variants if isinstance(item, dict) and isinstance(item.get("variant_sql"), str)
            for shown in check_variants.unnamed_objects(item["variant_sql"], original)))
        if extra:
            c[name] = (kind, (dict(args[0], original_sql=original + "\n;SELECT 1 FROM " + ", ".join(extra)), *args[1:]), expected)
    # #390: a variant must read an object of its original and may hold at most the original's literals plus LITERAL_MARGIN. The older cases write
    # variants that read nothing, or that read an object of their own, and most of them are about a word rule. A case whose variants all read none of the
    # objects of ORIGINAL gets an original that reads none (the source guard does not apply); a variant of another case that reads none gets a read of one
    # of the original's objects after its text, in the case and in the answer that it expects (a case of rule 30 without limits keeps an original that
    # reads dbo.Posts, so that its spelling of the name still decides); and an original with fewer literals than a variant needs
    # gets a statement of literals after its text. A variant that holds QUOTED_IDENTIFIER or ANSI_DEFAULTS gets an original that holds it too. The
    # cases of #390 keep their own.
    for name, (kind, args, expected) in list(c.items()):
        if kind != "eval" or name.startswith("390-") or name in OWN_READ_CASES or not isinstance(args[0], dict) or not isinstance(args[1], dict):
            continue
        original, result = args[0].get("original_sql"), args[1].get("result")
        items = result.get("variants") if isinstance(result, dict) else None
        if not isinstance(original, str) or not original.strip() or not isinstance(items, list):
            continue
        texts = [item["variant_sql"] for item in items if isinstance(item, dict) and isinstance(item.get("variant_sql"), str)]
        if not texts:
            continue
        sources = sorted(check_variants.table_sources(original))
        silent = [t for t in texts if check_variants.reads_none_of_the_originals(t, original)]
        changes = {}
        if silent and len(silent) == len(texts) and original == ORIGINAL and not (name.startswith("386-") and args[2] is None):
            original = "SELECT 12345 AS cqv_no_object"
        elif silent:
            changes = {t: t + "\n;SELECT 1 FROM " + ".".join(sources[0]) for t in silent}
        # a variant that holds QUOTED_IDENTIFIER or ANSI_DEFAULTS (a case of the double-quoted text of EXEC, a SET that opens a transaction) gets
        # an original that holds the same word, so that the case keeps pinning its own rule and not the route of rule 33
        for word in sorted(check_variants.QUOTE_SWITCHES):
            if word not in check_variants.name_routes(original) and any(word in check_variants.name_routes(changes.get(t, t)) for t in texts):
                original += "\n;SET " + word + " OFF"
        most = max(check_variants.variant_literal_count(changes.get(t, t), original) for t in texts)
        base = check_variants.literal_count(original)
        if most > base + check_variants.LITERAL_MARGIN:
            # one string that weighs what the texts hold beyond the original plus the margin: LITERAL_CHARS characters weigh one
            original += "\n;SELECT '" + "x" * (check_variants.LITERAL_CHARS * (most - base - check_variants.LITERAL_MARGIN)) + "'"
        if original == args[0]["original_sql"] and not changes:
            continue
        new_items = [dict(item, variant_sql=changes[item["variant_sql"]]) if isinstance(item, dict) and item.get("variant_sql") in changes else item
                     for item in items]
        if changes and isinstance(expected, dict) and isinstance(expected.get("variants"), list):
            expected = dict(expected, variants=[dict(item, variant_sql=changes[item["variant_sql"]]) if item.get("variant_sql") in changes else item
                                                for item in expected["variants"]])
        c[name] = (kind, (dict(args[0], original_sql=original), dict(args[1], result=dict(result, variants=new_items)), *args[2:]), expected)
    return c


CASES = cases()


# Folders with one bad file each, built once. name -> (files to replace, expected list of problems).
def _f(**files):
    return files


def _tools(doc):
    return {"tools.json": doc}


def _schema(change):
    schema = copy.deepcopy(REAL_SCHEMA)
    change(schema)
    return {"schema.json": schema}


def _limits(**kw):
    return {"limits.json": dict(REAL_LIMITS, **kw)}


def _no_limit(key):
    return {"limits.json": {k: x for k, x in REAL_LIMITS.items() if k != key}}


def _item(schema):
    return schema["properties"]["variants"]["items"]


def _drop_prompt_phrase(phrase):
    return {"prompt.md": "x " + " ".join(p for p in REQUIRED_PROMPT_PHRASES if p != phrase)}


CALLS_MSG = "limits.json: max_tool_calls is {}, it must be 1: the structured answer is the only call, and the step has no tools"
FILE_CASES = {
    "the-real-files": ({}, []),
    "tools-that-are-not-empty": (_tools({"tools": ["get_blocking_stats"]}), [
        "tools.json: tools must be empty, this step has no tools, not ['get_blocking_stats']"]),
    "tools-that-are-a-string": (_tools({"tools": "x"}), ["tools.json: tools.json must be an object with a 'tools' list"]),
    "tools-json-that-is-a-list": (_tools([]), ["tools.json: tools.json must be an object with a 'tools' list"]),
    "tools-json-that-is-not-json": ({"tools.json": "not json"}, [
        "tools.json cannot be read as JSON: Expecting value: line 1 column 1 (char 0)"]),
    "a-schema-that-is-a-list": ({"schema.json": []}, ["schema.json: schema.json must describe an object"]),
    "a-schema-that-allows-other-properties": (_schema(lambda s: s.pop("additionalProperties")), [
        "schema.json: the output object must not allow other properties"]),
    "a-schema-that-does-not-require-variants": (_schema(lambda s: s.update(required=[])), [
        "schema.json: schema does not require 'variants'"]),
    "variants-that-are-not-an-array": (_schema(lambda s: s["properties"]["variants"].update(type="object")), [
        "schema.json: variants must be an array"]),
    "variants-with-no-minimum": (_schema(lambda s: s["properties"]["variants"].update(minItems=0)), [
        "schema.json: variants must have minItems 1, not 0"]),
    "variants-with-no-maximum": (_schema(lambda s: s["properties"]["variants"].pop("maxItems")), [
        "schema.json: variants must have maxItems 3, not None"]),
    "variants-with-a-maximum-of-four": (_schema(lambda s: s["properties"]["variants"].update(maxItems=4)), [
        "schema.json: variants must have maxItems 3, not 4"]),
    "a-variant-that-allows-other-properties": (_schema(lambda s: _item(s).update(additionalProperties=True)), [
        "schema.json: a variant must not allow other properties"]),
    "a-variant-that-does-not-require-why": (_schema(lambda s: _item(s).update(required=["variant_name", "variant_sql"])), [
        "schema.json: a variant must have and require 'why'"]),
    "a-variant-with-no-sql-property": (_schema(lambda s: _item(s)["properties"].pop("variant_sql")), [
        "schema.json: a variant must have and require 'variant_sql'"]),
    "sql-that-may-be-a-number": (_schema(lambda s: _item(s)["properties"]["variant_sql"].update(type="number")), [
        "schema.json: a variant's 'variant_sql' must be a string with minLength 1"]),
    "a-name-that-may-be-empty": (_schema(lambda s: _item(s)["properties"]["variant_name"].pop("minLength")), [
        "schema.json: a variant's 'variant_name' must be a string with minLength 1"]),
    "an-unsupported-keyword-in-the-variants": (_schema(lambda s: s["properties"]["variants"].update(uniqueItems=True)), [
        "schema.json: $.variants: schema keyword 'uniqueItems' is not supported, so it would not be checked"]),
    "an-unsupported-keyword-in-an-item": (_schema(lambda s: _item(s)["properties"]["why"].update(pattern="x")), [
        "schema.json: $.variants[].why: schema keyword 'pattern' is not supported, so it would not be checked"]),
    "an-unsupported-keyword-in-the-variant-object": (_schema(lambda s: _item(s).update(minProperties=1)), [
        "schema.json: $.variants[]: schema keyword 'minProperties' is not supported, so it would not be checked"]),
    "an-unsupported-keyword-at-the-top": (_schema(lambda s: s.update(patternProperties={})), [
        "schema.json: $: schema keyword 'patternProperties' is not supported, so it would not be checked"]),
    "limits-that-are-a-list": (_f(**{"limits.json": []}), ["limits.json: limits.json must be an object"]),
    "no-tool-call-limit": (_no_limit("max_tool_calls"), [CALLS_MSG.format(None)]),
    "a-tool-call-limit-of-0": (_limits(max_tool_calls=0), [CALLS_MSG.format(0)]),
    "a-tool-call-limit-of-2": (_limits(max_tool_calls=2), [CALLS_MSG.format(2)]),
    "a-tool-call-limit-of-true": (_limits(max_tool_calls=True), [CALLS_MSG.format(True)]),
    "no-length-cap": (_no_limit("max_variant_chars"), ["limits.json: max_variant_chars is missing or not a number"]),
    "a-length-cap-above-the-ceiling": (_limits(max_variant_chars=50001), [
        "limits.json: max_variant_chars is 50001, it must be above 0 and at most 50000"]),
    "a-length-cap-of-0": (_limits(max_variant_chars=0), [
        "limits.json: max_variant_chars is 0, it must be above 0 and at most 50000"]),
    "a-length-cap-of-text": (_limits(max_variant_chars="100"), ["limits.json: max_variant_chars is missing or not a number"]),
    "a-length-cap-with-a-fraction": (_limits(max_variant_chars=100.5), [
        "limits.json: max_variant_chars is 100.5, it must be a whole number"]),
    "a-turn-limit-of-3": (_limits(max_turns=3), ["limits.json: max_turns is 3, it must be above 0 and at most 2"]),
    "a-turn-limit-of-0": (_limits(max_turns=0), ["limits.json: max_turns is 0, it must be above 0 and at most 2"]),
    "a-turn-limit-with-a-fraction": (_limits(max_turns=1.5), ["limits.json: max_turns is 1.5, it must be a whole number"]),
    "a-turn-limit-of-true": (_limits(max_turns=True), ["limits.json: max_turns is missing or not a number"]),
    "no-turn-limit": (_no_limit("max_turns"), ["limits.json: max_turns is missing or not a number"]),
    "a-cost-limit-above-the-ceiling": (_limits(max_cost_usd=0.26), [
        "limits.json: max_cost_usd is 0.26, it must be above 0 and at most 0.25"]),
    "a-cost-limit-of-0": (_limits(max_cost_usd=0), ["limits.json: max_cost_usd is 0, it must be above 0 and at most 0.25"]),
    "a-time-limit-above-the-ceiling": (_limits(max_minutes=6), [
        "limits.json: max_minutes is 6, it must be above 0 and at most 5"]),
    "the-ceilings-themselves-pass": (_limits(max_cost_usd=0.25, max_minutes=5, max_turns=2, max_variant_chars=50000), []),
    "no-prompt": ({"prompt.md": ""}, ["prompt.md is missing or empty"]),
    **{f"a-prompt-without-{p.strip('`').lower().replace(' ', '-')}": (_drop_prompt_phrase(p), [
        f"prompt.md does not hold '{p}'"]) for p in REQUIRED_PROMPT_PHRASES},
    "two-bad-files-are-both-listed": ({**_tools({"tools": ["x"]}), **_limits(max_turns=3)}, [
        "tools.json: tools must be empty, this step has no tools, not ['x']",
        "limits.json: max_turns is 3, it must be above 0 and at most 2"]),
}

_TMP = tempfile.TemporaryDirectory(prefix="query-variants-test-")
atexit.register(_TMP.cleanup)
FILE_DIRS = {}
for _name, (_files, _expected) in FILE_CASES.items():
    _dir = Path(_TMP.name) / _name
    shutil.copytree(HERE, _dir, ignore=shutil.ignore_patterns("__pycache__", "test_*"))
    for _file, _value in _files.items():
        (_dir / _file).write_text(_value if isinstance(_value, str) else json.dumps(_value), encoding="utf-8")
    FILE_DIRS[_name] = _dir

# #704: a docstring that writes an escape of the text it talks about (\x00, \x01 or u0131 with a backslash) must be a raw string, because a
# plain string turns the escape into the character in __doc__. One ast walk over the source reads every docstring of the file.
DOC_CASES = {"docstrings-hold-their-escapes-as-written": None}


def docstrings_of(tree):
    """Every docstring of the tree, as (name, the Constant node): the module's, each class's, each function's and each nested
    function's. The name is dotted, and <module> for the module."""
    found = []

    def take(node, path):
        first = node.body[0] if node.body else None
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
            found.append((".".join(path), first.value))

    def visit(node, path):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                take(child, [*path, child.name])
                visit(child, [*path, child.name])
            else:
                visit(child, path)

    take(tree, ["<module>"])
    visit(tree, [])
    return found


def doc_problems(module):
    """What the docstrings of the module's source hold wrongly, as a list of messages: a docstring whose source text holds a backslash
    and is not a raw string, and a docstring whose value holds a character below U+0020 other than a tab or a line feed (#704)."""
    source = module.__planted_source__
    found = []
    for name, node in docstrings_of(ast.parse(source)):
        written = ast.get_source_segment(source, node)
        prefix = written[:len(written) - len(written.lstrip("rRbBuUfF"))]
        if "\\" in written and "r" not in prefix.lower():
            found.append(f"{name} (line {node.lineno}) writes a backslash in a docstring that is not a raw string")
        bad = sorted({c for c in node.value if c < " " and c not in "\t\n"})
        if bad:
            found.append(f"{name} (line {node.lineno}) holds {', '.join('U+%04X' % ord(c) for c in bad)} in its docstring")
    return found


class ArgumentWork:
    """A pattern with a count of the characters that each read can cover: the length of the text, or its endpos, minus the position
    where the read starts. fullmatch, match, search and finditer count the same way, so a read that starts at the start of a long
    text counts the whole text each time (#170, field-2 review of PR 169, finding 5). total is a list of one number that the
    counters of one case share."""

    def __init__(self, real, total):
        self.real = real
        self.total = total

    def _count(self, shape, pos, endpos):
        self.total[0] += (len(shape) if endpos is None else min(endpos, len(shape))) - pos

    def fullmatch(self, shape, pos=0, endpos=None):
        self._count(shape, pos, endpos)
        return self.real.fullmatch(shape, pos) if endpos is None else self.real.fullmatch(shape, pos, endpos)

    def match(self, shape, pos=0, endpos=None):
        self._count(shape, pos, endpos)
        return self.real.match(shape, pos) if endpos is None else self.real.match(shape, pos, endpos)

    def search(self, shape, pos=0, endpos=None):
        self._count(shape, pos, endpos)
        return self.real.search(shape, pos) if endpos is None else self.real.search(shape, pos, endpos)

    def finditer(self, shape, pos=0, endpos=None):
        self._count(shape, pos, endpos)
        return self.real.finditer(shape, pos) if endpos is None else self.real.finditer(shape, pos, endpos)


# The reads that the work cases count. BARE_TAIL and CALL_START_TAIL read on a name that the end of the text cut off, so a read
# of either from the start of the text fails a work case on the count (#198, field-2 review of PR 186, finding 3).
WORK_PATTERNS = ("CALL_ARGUMENTS", "CALL_START", "ALIAS_BEFORE", "BARE_CALL", "BARE_TAIL", "CALL_START_TAIL")


def counted_pieces(real, total, reading=None):
    """_Pieces with a count of the pieces that are read back, by index, by iteration or by reversed(), so a read of the pieces counts
    however it is written (#170, field-1 review of PR 186, finding 2: reversed() read every piece and counted none). When reading
    is a list of one flag, only the reads made while the flag is true count: _scan reads the pieces once at its end to join them,
    which is no read for a name."""
    class CountedPieces(real):
        def __getitem__(self, k):
            # A slice reads every piece that it covers, so pieces[:] counts as many reads as the pieces (#170, field-1 review of
            # PR 186, round 2, finding 4).
            if reading is None or reading[0]:
                total[0] += len(range(*k.indices(len(self)))) if isinstance(k, slice) else 1
            return super().__getitem__(k)

        def __iter__(self):
            for piece in super().__iter__():
                if reading is None or reading[0]:
                    total[0] += 1
                yield piece

        def __reversed__(self):
            for piece in super().__reversed__():
                if reading is None or reading[0]:
                    total[0] += 1
                yield piece
    return CountedPieces


def while_reading(real, reading):
    """The check for a dot before a name, with the flag of counted_pieces true for as long as it runs."""
    def read(pieces):
        reading[0] = True
        try:
            return real(pieces)
        finally:
            reading[0] = False
    return read


def count_work(module, run):
    """What run() gives, and the characters that the reads of the check covered while it ran: the reads of the patterns of
    WORK_PATTERNS and the pieces that each check for a dot reads back."""
    total, reading = [0], [False]
    real = {attr: getattr(module, attr) for attr in (*WORK_PATTERNS, "_Pieces", "_ends_with_dot")}
    patched = {"_Pieces": counted_pieces(real["_Pieces"], total, reading),
               "_ends_with_dot": while_reading(real["_ends_with_dot"], reading),
               **{attr: ArgumentWork(real[attr], total) for attr in WORK_PATTERNS}}
    for attr, value in patched.items():
        setattr(module, attr, value)
    try:
        return run(), total[0]
    finally:
        for attr, value in real.items():
            setattr(module, attr, value)


def load_module(source=None):
    """A copy of check_variants.py, run under another name. The source can be changed to plant a defect."""
    module = types.ModuleType("check_variants_planted")
    module.__file__ = str(HERE / "check_variants.py")
    module.__planted_source__ = SOURCE if source is None else source  # the text doc_problems walks (#704)
    exec(compile(module.__planted_source__, module.__file__, "exec"), module.__dict__)
    return module


def run_main(module, stdin_text, crash=False):
    stdout = io.StringIO()
    fake_stdin = types.SimpleNamespace(buffer=io.BytesIO(stdin_text.encode("utf-8")))
    patch = mock.patch.object(module, "run_check", side_effect=RuntimeError("SELECT secret FROM t")) if crash \
        else contextlib.nullcontext()
    with patch, mock.patch.object(sys, "stdin", fake_stdin), contextlib.redirect_stdout(stdout):
        code = module.main(["check_variants.py"])
    return code, json.loads(stdout.getvalue())


def case_problem(module, name):
    """What the module does wrong on the one case with this name, or None when it gives the expected answer."""
    try:
        if name in DOC_CASES:
            actual, expected = doc_problems(module), []
        elif name in FILE_CASES:
            actual = module.check_all(FILE_DIRS[name])
            expected = FILE_CASES[name][1]
        else:
            kind, args, expected = CASES[name]
            if kind == "eval":
                started = time.perf_counter()
                if name in WORK:
                    actual, counted = count_work(module, lambda: module.evaluate(args[0], args[1], limits=args[2], schema=args[3]))
                else:
                    actual = module.evaluate(args[0], args[1], limits=args[2], schema=args[3])
                elapsed = time.perf_counter() - started
                if name in TIMED and elapsed > TIMED[name]:
                    return f"gave the answer after {elapsed:.2f} s, over the {TIMED[name]} s of the case"
                if name in WORK:
                    times, chars = WORK[name]
                    if counted > times * chars:
                        return (f"gave the answer after the reads of the check covered {counted} characters, "
                                f"over {times} times the {chars} of the text")
            elif kind == "original":
                # original_problems(sql, parameters, body): the reasons that the original text itself meets (build_approvals reads them)
                started = time.perf_counter()
                actual = module.original_problems(*args)
                elapsed = time.perf_counter() - started
                if name in TIMED and elapsed > TIMED[name]:
                    return f"gave the answer after {elapsed:.2f} s, over the {TIMED[name]} s of the case"
            else:
                actual = run_main(module, args, crash=(kind == "crash"))
    except Exception as e:  # a planted defect can break a case by raising
        return f"raised {e.__class__.__name__}"
    return None if actual == expected else f"gave {actual!r}"


def problems_of(module):
    """Every case that the module fails, as (case name, what happened)."""
    found = []
    for name in (*CASES, *FILE_CASES, *DOC_CASES):
        problem = case_problem(module, name)
        if problem is not None:
            found.append((name, problem))
    return found


def sub(old, new, source=None):
    """The source with old replaced by new. old must be there exactly once, or the defect is not planted. A defect that takes out two
    places at once (a rule of #611 that two reads of the check give) passes old and new as tuples of the same length."""
    source = SOURCE if source is None else source
    if isinstance(old, tuple):
        for each_old, each_new in zip(old, new, strict=True):
            source = sub(each_old, each_new, source)
        return source
    assert source.count(old) == 1, f"{old!r} is in check_variants.py {source.count(old)} times"
    return source.replace(old, new)


GO_LINE = ('GO_LINE = re.compile(r"^[ \\t]*go(?:[ \\t]+\\d+)?[ \\t]*(?:--.*)?[ \\t\\r]*$", '
           're.IGNORECASE | re.MULTILINE)')
USE_WORD = 'USE_WORD = re.compile(r"\\buse\\b(?:\\s+(hint|plan)" + WORD_END + ")?", re.IGNORECASE)'
USE_CALL = "return any(m.group(1) is None or not m.group(1).isascii() for m in USE_WORD.finditer(expanded(sql)))"
LOCK_TUPLE = re.search(r"^LOCK_WORDS = \(.*?\n\)$", SOURCE, re.S | re.M).group(0)
WRITE_TUPLE = re.search(r"^WRITE_WORDS = \(.*?\n\)$", SOURCE, re.S | re.M).group(0)
LOCK_PATTERN = re.search(r"^LOCK_PATTERNS = \[.*?for w in LOCK_WORDS\]$", SOURCE, re.S | re.M).group(0)
WRITE_WORD = ('WRITE_WORD = re.compile(r"\\b(" + "|".join(r"\\s+".join(w.split()) for w in WRITE_WORDS) + r")\\b", '
              're.IGNORECASE)')
QUOTE_OPEN = '        elif sql[i] in "\'[\\"":'
FIRST_RETURN = "    return not (other is not None and name_text(token) == name_text(other))"
FIRST_IN_LIST = "token.upper() in FIRST_WORDS"
FIRST_TUPLE = ('FIRST_WORDS = ("SELECT", "WITH", "DECLARE", "SET", "IF", "BEGIN", "USE") + '
               'tuple(w for w in WRITE_WORDS if " " not in w)')
FIRST_PHRASES = 'FIRST_PHRASES = tuple(w for w in WRITE_WORDS if " " in w)'
FIRST_NAME = ('FIRST_NAME = re.compile(r"[\\s;]*(" + NAME_PIECE + r"(?:\\s*\\.+\\s*(?=[^\\W\\d]|\\x01)" + NAME_PIECE + r")*|\\S)")')
NAME_DOTS = '    return re.sub(r"\\s*\\.\\s*", ".", token).translate(ASCII_FOLD)'
NAME_TEXT = r'    token = token.replace("\x01", "").replace("\x02", "").replace("\x00", " ")'
VAR_LINE = 'VARIABLE_SQL = re.compile(r"(?:\\b|(?<=exec)|(?<=execute))sp_executesql\\s*(?:;\\s*[0-9]+\\s*)?@", re.IGNORECASE)'
VAREXEC_LINE = 'VARIABLE_EXEC = re.compile(r"\\bexec(?:ute)?\\s*\\([^)]*@", re.IGNORECASE)'
VAR_CALL = "    if runs_variable_text(plain, text):"
VAR_ORIGINAL = "    if runs_variable_text(plain, text) and not runs_variable_text(expanded(original_sql, True), expanded(original_sql)):"
VARPROC_LINE = 'VARIABLE_PROC = re.compile(r"\\bexec(?:ute)?\\s+(?:@[\\w$#@]*\\s*=\\s*@|@[\\w$#@]*(?![\\w$#@])(?!\\s*=))", re.IGNORECASE)'
VARPROC_CALL = "    if VARIABLE_PROC.search(plain) or VARIABLE_PROC.search(text):"
VARPROC_ORIGINAL = ("    if (VARIABLE_PROC.search(plain) or VARIABLE_PROC.search(text)) and not "
                    "VARIABLE_PROC.search(expanded(original_sql, True)):")
GO_SEARCH = 'return GO_LINE.search(LONE_CR.sub("\\n", sql)) is not None'
LONE_CR_LINE = 'LONE_CR = re.compile(r"\\r(?!\\n)")'
LONE_CR_CALL = "    if LONE_CR.search(sql):"
BS_LINE = 'BACKSLASH_BREAK = re.compile(r"\\\\[\\r\\n]")'
BS_CALL = "    if BACKSLASH_BREAK.search(sql):"
BLANK_CALL = '    if not variant["variant_name"].translate(NAME_BLANK_TABLE).strip():'
LINE_END_LINE = 'LINE_END = re.compile(r"[\\r\\n]")'
NAME_TABLE_LINE = 'NAME_BLANK_TABLE = {**SPACE_TABLE, **dict.fromkeys([*range(32), 127], " ")}'
NAME_LONG_CALL = '    if len(variant["variant_name"]) > MAX_NAME_CHARS:\n'
ASCII_CALL = '    if not variant["variant_name"].strip(NAME_END_SPACE).isascii():'
CONTROL_FIND = 'NAME_CONTROL.findall(variant["variant_name"])'
CONTROL_LINE = 'NAME_CONTROL = re.compile(r"[\\x00-\\x1f\\x7f-\\x9f]")'
NAME_END_SPACE_LINE = ('NAME_END_SPACE = "".join(c for c in map(chr, range(0x3001)) '
                       'if c.isspace() and unicodedata.category(c) != "Cc")')
# The three rule blocks at the end of variant_problems, cut out of the source, and the same blocks in another order (a swap of
# two rules changes no word of the source, only the order of the reasons).
_BS_BLOCK = SOURCE[SOURCE.index("    if BACKSLASH_BREAK.search(sql):\n"):SOURCE.index("    # A name of white space only")]
_BLANK_BLOCK = SOURCE[SOURCE.index("    # A name of white space only"):SOURCE.index("    # The fix test keeps the name")]
_LONG_BLOCK = SOURCE[SOURCE.index("    # The fix test keeps the name"):SOURCE.index("    return problems\n\n\ndef _result")]
BS_AND_BLANK_BLOCKS, BLANK_AND_BS_BLOCKS = _BS_BLOCK + _BLANK_BLOCK, _BLANK_BLOCK + _BS_BLOCK
BLANK_AND_LONG_BLOCKS, LONG_AND_BLANK_BLOCKS = _BLANK_BLOCK + _LONG_BLOCK, _LONG_BLOCK + _BLANK_BLOCK
COMMENT_END = '            end = LINE_END.search(sql, i)\n            i = n if end is None else end.start()'
EXEC_WORD_LINE = 'EXEC_WORD = re.compile(r"\\b(?:exec|execute|sp_executesql)\\b", re.IGNORECASE)'
INTO_LINE = 'INTO_NAME = re.compile(r"\\binto\\b(?!\\s*#(?!#))", re.IGNORECASE)'
DOTTED = ("            dotted = close == '\"' and (_ends_with_dot(out) or "
          "DOT_AFTER.match(sql, end))")
BRACKET_PART = '            elif (close == "]" and parts is not None'
CALL_LAST = "            anchor = (found.start(), found.end())"
CALL_DEF = re.search(r"^CALL_ARGUMENTS = re\.compile\(.*?re\.IGNORECASE\)$", SOURCE, re.S | re.M).group(0)
CALL_NUMBER = r"\.?\d[\w.]*(?![\w.])|[-+]|"
CALL_VARIABLE = r'@" + VARIABLE_CHAR + "*(?!" + VARIABLE_CHAR + ")"'
ARGUMENT_READ = "            self.ok = CALL_ARGUMENTS.fullmatch(shape, self.read) is not None"
ARGUMENT_OK = "        if self.ok and self.read < len(shape):"
CALL_GAP = "max(self.gaps[0], anchor[1] if anchor else 0)"
CALL_CUT = "        if anchor is not None and anchor[1] == self.seen:"
FIRST_KEPT = "match.end(), match.end() == len(shape), match.end(1) == len(shape))"
ALIAS_CALL = "    return ALIAS_BEFORE.search(shape, max(0, end - 2), end) is not None"
DOT_RANGE = "    for k in range(len(pieces) - 1, pieces.read - 1, -1):"
CALL_TAIL = "                anchor = (anchor[0], CALL_START_TAIL.match(shape, anchor[1]).end())"
FIRST_TAIL = "            match = BARE_TAIL.match(shape, first[1])"
FIRST_CAP = "FIRST_NAME_CAP = max(len(w) for w in FIRST_WORDS + PHRASE_FIRSTS + (\"EXEC\", \"EXECUTE\"))"
FIRST_CAP_TRUNC = "match.group(1)[:FIRST_NAME_CAP + 1]"
DOT_BODY = ("    for k in range(len(pieces) - 1, pieces.read - 1, -1):\n        piece = pieces[k].rstrip()\n        if piece:\n"
            "            pieces.ends_with_dot = piece.endswith(\".\")\n            break\n    pieces.read = len(pieces)\n"
            "    return pieces.ends_with_dot")
# The body of _ends_with_dot as it was before #170: every piece read back for each name, with reversed().
DOT_BODY_MAIN = ("    for piece in reversed(pieces):\n        piece = piece.rstrip()\n        if piece:\n"
                 "            return piece.endswith(\".\")\n    return False")
DOT_AFTER_LINE = 'DOT_AFTER = re.compile(SPACE + r"*\\.")'
GO_RULE = ('        if has_go_line(sql):\n            problems.append("a line holds only GO, which ends the batch")\n')
SAME_RULE = ('    else:\n        if same_as_original(sql, original_sql):\n'
             '            problems.append("the text is the original after comments, brackets, a last semicolon, white space and letter "\n'
             '                            "case are normalized")\n')
LENGTH_ELSE = "    else:\n        if same_as_original(sql, original_sql):"
MONEY_LINE = re.search(r"^MONEY_VALUE = .*$", SOURCE, re.M).group(0)
MONEY_USE = '|" + MONEY_VALUE\n                            + r"|\\b(?:out'
NUMBER_LINE = re.search(r"^NUMBER = re\.compile\(.*?re\.IGNORECASE\)$", SOURCE, re.S | re.M).group(0)
MONEY_NUMBER_LINE = re.search(r"^MONEY_NUMBER = re\.compile\(.*\)$", SOURCE, re.M).group(0)
MONEY_NUMBER_BODY = r"[-+]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)"
NUMBER_IF = "            if number:"
NUMBER_TAIL = r'                tail = " " if number.end() < n and re.match(r"\w", sql[number.end()]) else ""'
NUMBER_OUT = "                out.append(number.group(0) + tail)"
NUMBER_SHAPE = "                shape += number.group(0) + tail"
NUMBER_START = '            elif sql[i] in "0123456789.":'
SEQUENCE_PIECE_LINE = re.search(r"^SEQUENCE_PIECE = .*$", SOURCE, re.M).group(0)
MADE_FOUND = '            found.append((m.end(), bool(m.group("insert")) or (into and output), m.group("name")))'
MADE_OUTPUT_END = "            output = False"
MADE_OUTPUT_CLEAR = "            output = output and not into"
BRACKET_CALL = '                  and (calls.is_call(shape)'
BRACKET_WORDS = '                       or (not re.fullmatch(r"\\w*", sql[i + 1:j]) and not _after_as(shape)'
BRACKET_EQUALS = '                           and not EQUALS_AFTER.match(sql, end)))):'
BRACKET_DOT = '                  and not (_ends_with_dot(out) or DOT_AFTER.match(sql, end))'
BARE_FIRST = "            match = BARE_CALL.match(shape)"
BARE_DEF = r'BARE_CALL = re.compile(r"[\s;]*(?:([^\s;,()=]+)" + CALL_NAME_JOIN + r"*)?")'
BARE_TAIL_DEF = r'BARE_TAIL = re.compile(r"([^\s;,()=]*)" + CALL_NAME_JOIN + r"*")'
NO_FIRST_NOTE = "                self.no_first = match.end() < len(shape)"
WORD_ARG = ("        elif (parts is not None and (word := WORD.match(sql, i)) and word.group(0).upper() not in ARGUMENT_KEYWORDS\n"
            "              and not (word.group(0).isascii() and word.group(0).upper() in CALL_ENDING_WORDS)")
RUNS_FIRST = '    return bool(first) and ("\\x01" in first.group(1) or not (first.group(1).isascii() and first.group(1).upper() in FIRST_WORDS))'
BARE_FIRST_WORD = '        return (not (first[0].isascii() and first[0].upper() in FIRST_WORDS + ("EXEC", "EXECUTE"))'
FIRST_WORD_TEST = '    if "\\x01" not in token and token.isascii() and (token.upper() in FIRST_WORDS'
FIRST_LOOKALIKE = '    if other is not None and "\\x01" in token and other.upper() in FIRST_WORDS:'
FIRST_READ_ON = "            first = (name, match.end(), match.end() == len(shape), first[3] and match.end(1) == len(shape))"
DOT_BODY_F8 = '    return "".join(pieces[:]).rstrip().endswith(".")'
BRACKET_DOT_SEARCH = BRACKET_DOT.replace("DOT_AFTER.match(", "DOT_AFTER.search(")
AFTER_AS_SPACE = "    while end and shape[end - 1].isspace():"
FIRST_KEPT_SHORT = "[:FIRST_NAME_CAP + 1]\n            first = (name,"
WORD_ARG2 = "              and not _ends_with_dot(out) and calls.is_call(shape, word.group(0))):"
CALL_END = r'+ r"|\b(?:out|output|default|null)\b)*"'
WORD_PART = "            parts.append(word.group(0))"
WORD_SHAPE = "            shape += \"''\"\n            i = word.end()"
WORD_LINE = re.search(r"^WORD = re\.compile\(.*\)$", SOURCE, re.M).group(0)
WORD_KEYWORDS = 'ARGUMENT_KEYWORDS = ("OUT", "OUTPUT", "DEFAULT", "NULL")'
PHRASE_RETURN = '    return _phrase_start(head + " " + word)'
PHRASE_TEST = "    return any((m := p.match(text)) is not None and m.group(0).isascii() for p in PHRASE_STARTS)"
FIRST_PHRASE_CALL = "    if _phrase_start(names):"
PHRASE_STARTS_LINE = re.search(r"^PHRASE_STARTS = .*$", SOURCE, re.M).group(0)
EXEMPT_ASCII = "    if excused and not all(g is None or g.isascii() for g in excused.groups()):"
PHRASE_FIRST_TEST = "first[0].upper() in PHRASE_FIRSTS and _in_phrase(shape, word)"
FIRST_GROW = "            if first[3] and len(name) <= FIRST_NAME_CAP:"
CALL_JOIN_USE = r' + CALL_NAME_JOIN + r"*|\bsp_executesql\b"'
# #209: U+200B as white space, the format characters and the combining marks.
SPACE_CHAR = '                char = " " if sql[i] in SERVER_SPACES else sql[i]'
EMPTY_TEST = "    if not sql.translate(SPACE_TABLE).strip():"
EQUALS_AFTER_LINE = 'EQUALS_AFTER = re.compile(SPACE + "*=")'
FORMAT_RETURN = '    return not sql.isascii() and "Cf" in map(unicodedata.category, sql)'
FORMAT_CALL = "    if holds_format_character(sql):"
LONE_MARK_LINE = 'LONE_MARK = re.compile("(?!" + AFTER_LETTER_OR_MARK + ")" + MARK)'
AFTER_LINE = r'AFTER_LETTER_OR_MARK = r"(?:(?<=[^\W\d_])(?<![" + NUMBERS + "])|(?<=" + MARK + "))"'
NUMBER_TEST = '            elif category in ("No", "Nl"):'
LONE_MARK_CALL = "    if LONE_MARK.search(sql):"
MARK_TEST = '            if category[0] == "M":'
NAME_PIECE_LINE = r'NAME_PIECE = r"(?:\x01[^\x02]*\x02|\w" + NAME_CHAR + "*)"'
MERGE_EXEMPT = r'r"\s+(JOIN|UNION)" + WORD_END, re.IGNORECASE)'
CALL_JOIN_OFF = r' + r"|\bsp_executesql\b"'
EXEC_JOIN_GROUP = r"(?:(?<=\.)\s+[^\s;,()]+|\s+(?=\.(?!\d))[^\s;,()]+)*"
PARTS_APPEND = "                parts.append(sql[i + 1:j].replace(close * 2, close))"
WORDS_LINE = "    text, original = expanded(sql), expanded(original_sql)"
HELD_LINE = "    held, found = write_words(original, True), write_words(text, sql=sql, written=temp_writes(original))"
LOCK_HELD = "        if pattern.search(locks) and not any(held_word(m, held_locks) for m in pattern.finditer(held_locks)):"
INTO_HELD = "    if INTO_NAME.search(text) and not any(held_word(m, original) for m in INTO_NAME.finditer(original)):"
HELD_TEST = "    return text[max(match.start() - 1, 0):match.end() + 1].isascii()"
WRITE_HELD = "        if original and not held_word(m, text):"
NUMBER_LINE_21 = 'NUMBER_IN_WORD = re.compile("[" + NUMBERS + r"](?=\\w)|(?<=\\w)[" + NUMBERS + "]")'
NUMBER_CALL = "    if NUMBER_IN_WORD.search(sql):"
PLANES = "    for start, stop in ((0, 0x20000), (0xE0000, 0xE1000)):"
FOLD_TABLE = 'ASCII_FOLD = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")'
JOIN_LEFT = """endswith(("'", '"'))"""
JOIN_RIGHT = r"""
                         or re.match(r"\s*N?(?:''|\"\")", text[m.end():], re.IGNORECASE))"""
JOIN_TEXT = "text[:m.start()].rstrip()." + JOIN_LEFT + JOIN_RIGHT
JOIN_SINGLE = r"""text[:m.start()].rstrip().endswith("'")
                         or re.match(r"\s*N?''", text[m.end():], re.IGNORECASE))"""
GO_CALL = "    if starts_with_a_name(sql, original_sql, has_go_line(sql)):"
EXTEND_PART = "        texts.extend(expanded(part, plain) for part in parts)"
DROP_TAIL = '+ r")*(?![^\\s,;()]|\\s*,)"'
INPUT_LOOP = ('        if not isinstance(value, str) or not value.strip():\n'
              '            problems.append(f"{key} is missing or not text")')
FIX_LOOP = ('            if not isinstance(value, str) or not value.strip():\n'
            '                problems.append(f"proposed_fix.{key} is missing or not text")')
TEMP_LOAD_LINE = ('TEMP_LOAD_TABLOCK = re.compile(r"(\\binsert\\s+(?:into\\s+)?" + TEMP_NAME + '
                  'r")\\s+with\\s*\\(\\s*tablock\\s*\\)", re.IGNORECASE)')
CREATE_INDEX_DEF = re.search(r"^CREATE_INDEX = re\.compile\(.*?re\.IGNORECASE\)$", SOURCE, re.S | re.M).group(0)
TEMP_MAKE_LINE = re.search(r"^TEMP_MAKE = re\.compile\(.*?re\.IGNORECASE\)$", SOURCE, re.S | re.M).group(0)
OPEN_TRAN_DEF = re.search(r"^OPEN_TRANSACTION = re\.compile\(.*?re\.IGNORECASE\)$", SOURCE, re.S | re.M).group(0)
INDEX_INCLUDE_DEF = re.search(r"^INDEX_INCLUDE = re\.compile\(.*\)$", SOURCE, re.M).group(0)
INDEX_FILTER_DEF = re.search(r"^INDEX_FILTER = re\.compile\(.*\)$", SOURCE, re.M).group(0)
INDEX_OPTION_DEF = re.search(r"^INDEX_OPTION = re\.compile\(.*\)$", SOURCE, re.M).group(0)
INDEX_NEXT_DEF = re.search(r"^INDEX_NEXT = re\.compile\(.*\)$", SOURCE, re.M).group(0)
SEQUENCE_DEF = re.search(r"^SEQUENCE_NAME = re\.compile\(.*?re\.IGNORECASE\)$", SOURCE, re.S | re.M).group(0)
SEQ_CHECK = ('    if "NEXT VALUE FOR" in held and "NEXT VALUE FOR" in found and not sequence_names(sql) <= '
             'sequence_names(original_sql):')
SEQ_ADD = '        names.update(name_text(m.group(1) or "") for m in SEQUENCE_NAME.finditer(names_text))'
SEQ_LEVELS = "    for _, names_text in exec_levels(sql):"
LOCKS_LINE = "    locks, held_locks = lock_text(text), lock_text(original)"
OPEN_CALL = "    if not too_long and OPEN_TRANSACTION.search(expanded(sql)):"
MADE_CHECK = ("    return any(not loads and made == name and stop <= create.start() "
              "for stop, loads, made in made_temp_tables(text))")
VARPROC_RAW = "    if VARIABLE_PROC.search(sql):"
EXEC_PARTS_RETURN = "    return parts if runs_parts(sql, text) else []"
ODD_CALL = "    odd = [] if too_long else odd_temp_name_characters(sql)"
ODD_TEXT = "    text = named_text(sql)"
ODD_FOUND = "        found.update((c, None) for c in name if not c.isascii())"
ODD_MARK = "            after = AFTER_NAME_RUN.match(text, m.end(1))"
ODD_MARK_FOUND = "                found.update((c, None) for c in after.group(0))"
ODD_REASON = '", ".join(f"U+{ord(c):04X}" for c in odd)'
SQL_CONTROL_FIND = "    sql_controls = list(dict.fromkeys(SQL_CONTROL.findall(sql)))"
SQL_CONTROL_RE = re.search(r"^SQL_CONTROL = .*$", SOURCE, re.M).group(0)
AFTER_NAME_LINE = re.search(r"^AFTER_NAME = .*$", SOURCE, re.M).group(0)
AFTER_RUN_LINE = 'AFTER_NAME_RUN = re.compile(AFTER_NAME + "+")'
NAMED_FIRST = "    named = _scan(sql, False, False, parts, True, False, None, literals)"
NAMED_PARTS = "        texts.extend(named_text(part) for part in parts)"
TEMP_RUN_LINE = re.search(r"^TEMP_NAME_RUN = re\.compile\(.*\)$", SOURCE, re.M).group(0)
TEMP_AT_LINE = 'TEMP_NAME_AT = re.compile(TEMP_NAME + AFTER_NAME + "*")'
TABLOCK_SUB = ('    return TEMP_LOAD_TABLOCK.sub(lambda m: m.group(1) if m.group(1).isascii() else m.group(0), text)')
INDEX_BATCH = "    if not name.isascii() or is_batch_table(name):"
# #611: the lines of rule 27 that a plant takes out.
BATCH_NAME_LINE = re.search(r"^BATCH_NAME = .*$", SOURCE, re.M).group(0)
BATCH_DROP_LINE = re.search(r"^BATCH_DROP = .*$", SOURCE, re.M).group(0)
BATCH_SEP_LINE = re.search(r"^BATCH_SEP = .*$", SOURCE, re.M).group(0)
BATCH_TOP_LINE = re.search(r"^BATCH_TOP = .*$", SOURCE, re.M).group(0)
BATCH_NAMES_LINE = '    names = {item.strip("\\x01\\x02").rstrip("\\x00").translate(ASCII_FOLD) for item in items}'
BATCH_CALL = "    batch = [] if too_long else batch_table_writes(sql)"
# Round 1: the wide read of a text with a write word, and the read of a harness table that the original does not name.
WIDE_GATE = "    if HARNESS_WRITE_WORD.search(named):"
WIDE_OFF = "    if False:"
HARNESS_WORD_LINE = re.search(r"^HARNESS_WRITE_WORD = .*$", SOURCE, re.M).group(0)
WIDE_RSTRIP = '            found.add(m.group(2).rstrip("\\x00").translate(ASCII_FOLD))'
WIDE_AFTER = "        elif not AFTER_NAME_RUN.match(named, m.end(1)):"
READ_IF = "    if not too_long:\n        original_names = harness_names(original_sql)"
READ_GATE = '        if read:\n            problems.append("the text names a #temp table that the harness holds'
READ_LIST = "        read = [t for t in harness_names(sql) if t not in batch and t not in original_names]"
READ_ORIGINAL = "        original_names = harness_names(original_sql)"
READ_APPEND = '            problems.append("the text names a #temp table that the harness holds'

# (description, old text, new text, the case that must fail). Each one changes one rule of check_variants.py.
# The fifth field of a plant. A plant is caught by a wrong answer of the case that it names, unless it carries RAISES: the
# defect breaks the module, so the case raises (#119, field-1 review of PR 118, finding 3).
RAISES = True
PLANTS = [
    # #704: a docstring that writes an escape of the text it talks about is a plain string again, so its __doc__ holds the character.
    ("the docstring of _scan is a plain string again", '    r"""The text without comments, one space for each.',
     '    """The text without comments, one space for each.', "docstrings-hold-their-escapes-as-written"),
    ("the docstring of named_text is a plain string again", '    r"""The text that expanded() reads, with each bracketed',
     '    """The text that expanded() reads, with each bracketed', "docstrings-hold-their-escapes-as-written"),
    ("a new plain docstring that writes u0131 with a backslash is added to a function that had none",
     'def _result(status, passed=(), reasons=(), messages=()):\n',
     'def _result(status, passed=(), reasons=(), messages=()):\n    """The answer of the check, with the text \\u0131 in it."""\n',
     "docstrings-hold-their-escapes-as-written"),
    ("the docstring of held_word is a plain string again", '    r"""True when a match of a lock, write or INTO pattern',
     '    """True when a match of a lock, write or INTO pattern', "docstrings-hold-their-escapes-as-written"),
    # GO
    ("GO is matched in lower case only", GO_LINE, GO_LINE.replace("re.IGNORECASE | ", ""), "go-in-capitals"),
    ("GO is matched in capitals and lower case only", GO_LINE,
     GO_LINE.replace("go(?:", "(?:go|GO)(?:").replace("re.IGNORECASE | ", ""), "go-in-mixed-case"),
    ("GO takes no spaces around it", GO_LINE, 'GO_LINE = re.compile(r"^go$", re.IGNORECASE | re.MULTILINE)',
     "go-with-spaces-and-tabs"),
    ("GO takes no repeat count", GO_LINE, GO_LINE.replace("(?:[ \\t]+\\d+)?", ""), "go-with-a-count"),
    ("GO takes no carriage return", GO_LINE, GO_LINE.replace("[ \\t\\r]*$", "[ \\t]*$"), "go-with-a-carriage-return"),
    ("GO takes no comment at the end of the line", GO_LINE, GO_LINE.replace("(?:--.*)?", ""),
     "go-with-a-comment-at-the-end-of-the-line"),
    ("GO counts only on the first line", GO_LINE, GO_LINE.replace(" | re.MULTILINE", ""), "go-on-the-last-line"),
    ("the word go anywhere is GO", GO_LINE, 'GO_LINE = re.compile(r"\\bgo\\b", re.IGNORECASE)',
     "go-inside-a-line-is-allowed"),
    ("a line that starts with go is GO", GO_LINE, 'GO_LINE = re.compile(r"^[ \\t]*go", re.IGNORECASE | re.MULTILINE)',
     "a-name-that-starts-with-go-is-allowed"),
    ("GO is never refused", GO_SEARCH, "return False", "go-in-capitals"),
    ("GO does not read a lone carriage return as the end of a line", GO_SEARCH, "return GO_LINE.search(sql) is not None",
     "go-between-lone-crs-is-a-go-line"),
    # USE
    ("USE is never refused", USE_CALL, "return False", "use-on-the-first-line"),
    ("USE is matched on the text with its comments", USE_CALL, USE_CALL.replace("expanded(sql)", "sql"),
     "use-in-a-comment-is-allowed"),
    ("USE HINT is refused", USE_WORD, USE_WORD.replace("(hint|plan)", "(plan)"),
     "use-hint-at-the-start-of-a-line-is-allowed"),
    ("USE PLAN is refused", USE_WORD, USE_WORD.replace("(hint|plan)", "(hint)"),
     "use-plan-at-the-start-of-a-line-is-allowed"),
    ("USE is matched in lower case only", USE_WORD, USE_WORD.replace(", re.IGNORECASE", ""), "use-on-the-first-line"),
    ("USE counts only at the start of a line or after a semicolon", USE_WORD,
     'USE_WORD = re.compile(r"(?:^|;)[ \\t\\r]*use\\b(?:\\s+(hint|plan)\\b)?", re.IGNORECASE | re.MULTILINE)',
     "use-after-a-statement-with-no-semicolon"),
    ("a name that starts with plan or hint is a hint", USE_WORD, USE_WORD.replace('(hint|plan)" + WORD_END + ")?"', '(hint|plan))?"'),
     "use-of-a-database-whose-name-starts-with-plan"),
    ("USE HINT takes only a space or a tab before the hint", USE_WORD, USE_WORD.replace("\\s+(hint", "[ \\t]+(hint"),
     "use-hint-on-its-own-line-before-the-hint-is-allowed"),
    ("a name that holds use is USE", USE_WORD, USE_WORD.replace("\\buse\\b", "use"),
     "a-name-that-starts-with-use-is-allowed"),
    # The words of a lock or an isolation level, one plant for each word
    *[(f"{w} is not a lock word", LOCK_TUPLE, LOCK_TUPLE.replace(f'"{w}"', '"X_NOT_A_WORD"'),
       f"the-lock-word-{w.lower().replace(' ', '-').replace('_', '-')}-is-refused") for w in check_variants.LOCK_WORDS],
    ("lock words are not checked", LOCK_HELD, "        if False:",
     "the-lock-word-nolock-is-refused"),
    ("a lock word of the original is not looked at", LOCK_HELD,
     "        if pattern.search(locks):", "a-lock-word-that-the-original-holds-stays"),
    ("a lock word of the original hides every other", LOCK_HELD,
     "        if pattern.search(locks) and not any(q.search(held_locks) for _, q in LOCK_PATTERNS):",
     "a-second-lock-word-that-the-original-lacks-is-refused"),
    ("lock words are matched as a prefix", LOCK_PATTERN, LOCK_PATTERN.replace(' + r"\\b",', ','),
     "a-name-that-holds-a-lock-word-is-allowed"),
    ("lock words are matched in capitals only", LOCK_PATTERN, LOCK_PATTERN.replace(",\n" + " " * 32 + "re.IGNORECASE", ""),
     "a-lock-word-in-lower-case-is-refused"),
    ("a lock phrase takes one space between its words", LOCK_PATTERN, LOCK_PATTERN.replace('r"\\s+".join', '" ".join'),
     "an-isolation-level-with-a-line-break-inside-is-refused"),
    ("the lock words are reported in another order", "    for word, pattern in LOCK_PATTERNS:",
     "    for word, pattern in LOCK_PATTERNS[::-1]:", "two-lock-words-give-two-reasons-in-order"),
    ("the word rules are not run", "        problems.extend(word_problems(sql, original_sql))\n", "        pass\n",
     "the-lock-word-nolock-is-refused"),
    ("the word rules run on the text with its comments", "    text, original = expanded(sql), expanded(original_sql)",
     "    text, original = sql, original_sql", "a-lock-word-in-a-comment-is-allowed"),
    # The words that write, one plant for each word
    *[(f"{w} is not a write word", WRITE_TUPLE, WRITE_TUPLE.replace(f'"{w}"', '"X_NOT_A_WORD"'),
       f"the-write-word-{w.lower()}-is-refused") for w in check_variants.WRITE_WORDS],
    ("write words are not checked", "        if word in found and word not in held:", "        if False:",
     "the-write-word-delete-is-refused"),
    ("a write word of the original is not looked at", "        if word in found and word not in held:",
     "        if word in found:", "a-write-word-that-the-original-holds-stays"),
    ("a write word of the original hides every other", HELD_LINE,
     "    held, found = (set(WRITE_WORDS) if WRITE_WORD.search(original) else set()), write_words(text, sql=sql, written=temp_writes(original))",
     "another-write-word-than-the-originals-is-refused"),
    ("a #temp table write of the original is held", HELD_LINE,
     '    held, found = {" ".join(m.group(1).upper().split()) for m in WRITE_WORD.finditer(original)}, write_words(text, sql=sql, written=temp_writes(original))',
     "a-write-to-another-table-than-the-originals-temp-table-is-refused"),
    ("write words are matched as a prefix", WRITE_WORD, WRITE_WORD.replace(' + r")\\b", re.IGNORECASE', ' + r")", re.IGNORECASE'),
     "a-name-that-holds-a-write-word-is-allowed"),
    ("no write word has an exception", "        if not excused and not (word == \"CREATE\" and index_on_a_made_temp_table(text, m)):", "        if True:",
     "a-two-statement-rewrite-through-a-temp-table-passes"),
    ("CREATE is never allowed", '    "CREATE": re.compile(', '    "CREATE_X": re.compile(',
     "a-two-statement-rewrite-through-a-temp-table-passes"),
    ("CREATE TABLE of any name is allowed", 'r"\\s+TABLE\\s+#(?!#)", re.IGNORECASE)', 'r"\\s+TABLE\\s+", re.IGNORECASE)',
     "create-table-of-a-plain-name-is-refused"),
    ("CREATE TABLE of a global temp table is allowed", 'r"\\s+TABLE\\s+#(?!#)", re.IGNORECASE)',
     'r"\\s+TABLE\\s+#", re.IGNORECASE)', "create-table-of-a-global-temp-table-is-refused"),
    ("DROP is never allowed", '    "DROP": re.compile(', '    "DROP_X": re.compile(',
     "a-two-statement-rewrite-through-a-temp-table-passes"),
    ("DROP TABLE of any name is allowed", 'TEMP_TABLE_NAME = r"#(?!#)[^\\s,;()]*"', 'TEMP_TABLE_NAME = r"[^\\s,;()]*"',
     "drop-table-of-a-plain-name-is-refused"),
    ("DROP TABLE of a global temp table is allowed", 'TEMP_TABLE_NAME = r"#(?!#)[^\\s,;()]*"',
     'TEMP_TABLE_NAME = r"#[^\\s,;()]*"', "drop-table-of-a-global-temp-table-is-refused"),
    ("DROP TABLE takes the first name of a list", DROP_TAIL, '+ r")*"', "drop-table-of-a-temp-table-and-a-plain-name-is-refused"),
    ("DROP TABLE IF EXISTS is not allowed", '(?:(IF\\s+EXISTS)\\s+)?', '', "a-two-statement-rewrite-through-a-temp-table-passes"),
    ("INSERT is never allowed", '    "INSERT": re.compile(', '    "INSERT_X": re.compile(',
     "a-two-statement-rewrite-through-a-temp-table-passes"),
    ("INSERT into any name is allowed", 'r"\\s+(?:(INTO)\\s+)?#(?!#)", re.IGNORECASE)', 'r"\\s+(?:(INTO)\\s+)?", re.IGNORECASE)',
     "insert-into-a-plain-name-is-refused"),
    ("INSERT into a global temp table is allowed", 'r"\\s+(?:(INTO)\\s+)?#(?!#)", re.IGNORECASE)',
     'r"\\s+(?:(INTO)\\s+)?#", re.IGNORECASE)', "insert-with-no-into-and-a-global-temp-table-is-refused"),
    ("INSERT with no INTO is not allowed", 'r"\\s+(?:(INTO)\\s+)?#(?!#)", re.IGNORECASE)', 'r"\\s+(INTO)\\s+#(?!#)", re.IGNORECASE)',
     "insert-with-no-into-and-a-temp-table-is-allowed"),
    ("MERGE is never allowed", '    "MERGE": re.compile(', '    "MERGE_X": re.compile(', "a-merge-join-hint-is-allowed"),
    ("MERGE is always allowed", MERGE_EXEMPT, 'r"\\s+", re.IGNORECASE)',
     "a-merge-statement-is-refused"),
    ("INTO is not checked", INTO_HELD, "    if False:",
     "select-into-a-plain-name-is-refused"),
    ("INTO of the original is not looked at", INTO_HELD,
     "    if INTO_NAME.search(text):", "an-into-that-the-original-holds-stays"),
    ("INTO a temp table is refused", 'INTO_NAME = re.compile(r"\\binto\\b(?!\\s*#(?!#))", re.IGNORECASE)',
     'INTO_NAME = re.compile(r"\\binto\\b", re.IGNORECASE)', "select-into-a-temp-table-is-allowed"),
    ("INTO a global temp table is allowed", 'INTO_NAME = re.compile(r"\\binto\\b(?!\\s*#(?!#))", re.IGNORECASE)',
     'INTO_NAME = re.compile(r"\\binto\\b(?!\\s*#)", re.IGNORECASE)', "select-into-a-global-temp-table-is-refused"),
    # The words that start a batch
    *[(f"{w} is not a first word", FIRST_TUPLE, FIRST_TUPLE.replace(f'"{w}"', '"X_NOT_A_WORD"'), case)
      for w, case in (("SELECT", "select-first-is-allowed"), ("WITH", "with-first-after-a-semicolon-is-allowed"),
                      ("DECLARE", "declare-first-is-allowed"), ("SET", "set-first-is-allowed"), ("IF", "if-first-is-allowed"),
                      ("BEGIN", "begin-first-is-allowed"), ("USE", "use-on-the-first-line"))],
    ("the words of the write rule are not first words", FIRST_TUPLE,
     FIRST_TUPLE.replace(' + tuple(w for w in WRITE_WORDS if " " not in w)', ""),
     "a-delete-first-reaches-only-the-write-rule"),
    ("the first word of a write phrase is a first word", FIRST_TUPLE,
     FIRST_TUPLE.replace('tuple(w for w in WRITE_WORDS if " " not in w)', 'tuple(w.split()[0] for w in WRITE_WORDS)'), "enable-first-with-no-trigger-is-refused"),
    ("a write phrase is not a first phrase", FIRST_PHRASES, "FIRST_PHRASES = ()",
     "a-write-phrase-first-reaches-only-the-write-rule"),
    ("a write phrase of ENABLE is not a first phrase", FIRST_PHRASES,
     'FIRST_PHRASES = tuple(w for w in WRITE_WORDS if " " in w and w.startswith("DISABLE"))',
     "enable-trigger-first-reaches-only-the-write-rule"),
    ("a GO is a first word when no GO line refuses the text", GO_CALL,
     "    if starts_with_a_name(sql, original_sql, True):", "a-go-in-front-of-a-statement-on-one-line-is-refused"),
    ("a GO is never a first word", GO_CALL, "    if starts_with_a_name(sql, original_sql, False):", "go-on-the-first-line"),
    ("the first word is not checked", FIRST_RETURN, "    return False", "a-procedure-called-with-no-exec-is-refused"),
    ("the first name of the original is not allowed", FIRST_RETURN, "    return True",
     "the-first-word-of-the-original-is-allowed-in-any-case"),
    ("any first name is allowed when there is an original", FIRST_RETURN, "    return other is None",
     "another-first-word-than-the-originals-is-refused"),
    ("only the first word of a name is compared", FIRST_NAME,
     'FIRST_NAME = re.compile(r"[\\s;]*(" + NAME_PIECE + r"|\\S)")', "another-name-with-the-same-first-word-is-refused"),
    ("a dot and a number are a name", FIRST_NAME, FIRST_NAME.replace("(?=[^\\W\\d]|\\x01)", ""),
     "a-select-and-a-number-with-a-dot-is-allowed"),
    ("white space around a dot is part of the name", NAME_DOTS, "    return token.translate(ASCII_FOLD)",
     "the-same-name-with-spaces-around-the-dot-is-allowed"),
    ("the marks of a name are part of the name", NAME_TEXT, r'    token = token.replace("\x00", " ")',
     "the-same-name-in-brackets-is-allowed"),
    ("a bracketed name is the statement that the original starts with", FIRST_LOOKALIKE, "    if False:", "a-bracketed-select-is-a-name"),
    ("the first word is matched as a prefix", FIRST_IN_LIST, "token.upper().startswith(FIRST_WORDS)",
     "a-first-word-that-only-starts-with-select-is-refused"),
    ("letter case counts in the first word", FIRST_IN_LIST, "token in FIRST_WORDS", "select-first-in-lower-case-is-allowed"),
    ("letter case counts in the first word of the original", NAME_DOTS, NAME_DOTS.replace(".translate(ASCII_FOLD)", ""),
     "the-first-word-of-a-lower-case-original-is-allowed-in-upper-case"),
    ("a semicolon in front of the first word is no token", 'FIRST_NAME = re.compile(r"[\\s;]*("',
     'FIRST_NAME = re.compile(r"[\\s]*("', "with-first-after-a-semicolon-is-allowed"),
    ("a first character that is not a word is no token", '+ r")*|\\S)")', '+ r")*)")',
     "a-first-character-that-is-not-a-word-is-refused"),
    ("the first word is read from the text with its comments", "    names = _scan(sql, False, False, None, True)\n    first =",
     "    names = sql\n    first =", "use-in-a-comment-is-allowed"),
    ("the first name of the original is read with its comments", "    other = first_name(original_sql)",
     "    other = (lambda m: m.group(1) if m else None)(FIRST_NAME.match(original_sql))",
     "the-first-word-of-an-original-with-a-comment-in-front-is-allowed"),
    # SET TRAN, quoted SQL under EXEC, SQL built in a variable
    ("SET TRAN is not SET TRANSACTION", LOCK_PATTERN, LOCK_PATTERN.replace('.replace("TRANSACTION", "TRAN(?:SACTION)?")', ""),
     "set-tran-isolation-level-read-uncommitted-is-refused"),
    ("SET TRAN is not SET TRANSACTION, for SNAPSHOT", LOCK_PATTERN,
     LOCK_PATTERN.replace('.replace("TRANSACTION", "TRAN(?:SACTION)?")', ""), "set-tran-isolation-level-snapshot-is-refused"),
    *[(f"the quoted parts under an EXEC are not read ({case})", "    if runs_parts(sql, text):\n        texts.extend",
       "    if False:\n        texts.extend", case)
      for case in ("sp-executesql-with-nolock-in-the-quoted-sql-is-refused",
                   "sp-executesql-with-an-isolation-level-in-the-quoted-sql-is-refused",
                   "sp-executesql-with-use-in-the-quoted-sql-is-refused",
                   "sp-executesql-with-a-delete-in-the-quoted-sql-is-refused")],
    ("the quoted parts of the original are not read", "    text, original = expanded(sql), expanded(original_sql)",
     "    text, original = expanded(sql), clean(original_sql)", "sp-executesql-with-a-lock-word-that-the-original-holds-stays"),
    ("the quoted parts are not read for USE", "    " + USE_CALL,
     "    " + USE_CALL.replace("expanded(sql)", "clean(sql)"), "sp-executesql-with-use-in-the-quoted-sql-is-refused"),
    ("the quoted parts are read again with their comments", EXTEND_PART,
     "        texts.extend(part for part in parts)", "sp-executesql-with-a-lock-word-in-a-comment-of-the-quoted-sql-is-allowed"),
    ("the quoted parts are read once", EXTEND_PART,
     "        texts.extend(clean(part) for part in parts)", "sp-executesql-with-nolock-two-calls-deep-is-refused"),
    ("a string inside the quoted part is read", EXTEND_PART,
     "        texts.extend(part.replace(\"'\", \"\") for part in parts)",
     "sp-executesql-with-a-string-that-holds-a-lock-word-is-allowed"),
    ("EXEC is not an exec word", 'EXEC_WORD = re.compile(r"\\b(?:exec|execute|sp_executesql)\\b", re.IGNORECASE)',
     'EXEC_WORD = re.compile(r"\\b(?:execute|sp_executesql)\\b", re.IGNORECASE)', "exec-with-nolock-in-the-quoted-sql-is-refused"),
    ("EXECUTE is not an exec word", 'EXEC_WORD = re.compile(r"\\b(?:exec|execute|sp_executesql)\\b", re.IGNORECASE)',
     'EXEC_WORD = re.compile(r"\\b(?:exec|sp_executesql)\\b", re.IGNORECASE)', "execute-with-nolock-in-the-quoted-sql-is-refused"),
    ("SQL built in a variable is not refused", VAR_CALL, "    if False:", "exec-of-a-variable-is-refused"),
    ("SQL built in a variable is allowed when the original holds a call of the same kind", VAR_CALL, VAR_ORIGINAL,
     "sql-built-in-a-variable-that-the-original-holds-is-refused"),
    ("SQL built in a variable is allowed when the original builds one in a DECLARE", VAR_CALL, VAR_ORIGINAL,
     "sql-built-in-a-variable-with-replace-and-nolock-is-refused-when-the-original-builds-one"),
    ("a procedure named by a variable is not refused", VARPROC_CALL, "    if False:",
     "exec-of-a-variable-built-with-replace-is-refused-when-the-original-holds-exec-of-a-variable"),
    ("a procedure named by a variable is allowed when the original holds the same call", VARPROC_CALL, VARPROC_ORIGINAL,
     "exec-of-the-same-variable-name-as-the-original-is-refused"),
    ("a procedure named by a variable after a return code is not read", VARPROC_LINE,
     'VARIABLE_PROC = re.compile(r"\\bexec(?:ute)?\\s+@[\\w$#@]*(?![\\w$#@])(?!\\s*=)", re.IGNORECASE)',
     "exec-of-a-return-code-and-a-variable-is-refused"),
    ("a procedure named by a variable is not read in the quoted SQL", VARPROC_CALL,
     "    if VARIABLE_PROC.search(clean(sql)):", "exec-of-a-variable-in-the-quoted-sql-is-refused"),
    ("a procedure named by a variable is read in the plain text only", VARPROC_CALL, "    if VARIABLE_PROC.search(plain):",
     "exec-of-a-variable-after-a-bracketed-name-with-no-space-is-refused"),
    ("the names with their marks removed are not read for EXEC", "    if EXEC_WORD.search(text) or EXEC_WORD.search(_scan(sql, False, False, None, False, True)):",
     "    if EXEC_WORD.search(text):", "a-bracketed-sp-executesql-after-a-statement-reads-its-quoted-sql"),
    ("a first name that is not a statement does not read its quoted parts", RUNS_FIRST,
     "    return False", "a-bare-call-of-another-text-procedure-reads-its-text"),
    ("a bracketed name is never a quoted part", BRACKET_PART, BRACKET_PART.replace('elif (close', 'elif (False and close'),
     "a-bracketed-text-for-sp-executesql-with-nolock-is-refused"),
    ("a bracketed piece of a dotted name is a quoted part", BRACKET_DOT, '                  and True',
     "a-bracketed-name-with-a-space-is-another-procedure"),
    ("a bracketed name of word characters outside a call is a quoted part", BRACKET_WORDS,
     BRACKET_WORDS.replace('not re.fullmatch(r"\\w*", sql[i + 1:j])', "True"), "a-bare-bracketed-sp-executesql-with-other-sql-is-allowed"),
    ("a one-word bracketed argument of a call is a name", BRACKET_CALL, '                  and (False',
     "a-one-word-bracketed-text-for-sp-executesql-that-is-a-write-word-is-refused"),
    ("the call of a bracketed argument is the first call start, not the last", CALL_LAST,
     CALL_LAST.replace("anchor = (", "anchor = anchor or ("), "a-one-word-bracketed-text-in-the-second-of-two-calls-is-refused"),
    ("a money value does not count as an argument of a call", MONEY_USE, r"|\b(?:out",
     "a-one-word-bracketed-text-after-a-money-value-is-refused"),
    # #119, field-1 review of PR 118, finding 2: the shape of a money value, one plant for each part of it.
    # #134 finding 3: a sign is a piece of its own, so white space or a comment may stand between it and the number.
    ("a sign is not a piece of an argument list", CALL_DEF, CALL_DEF.replace(CALL_NUMBER, CALL_NUMBER.replace("[-+]|", "")),
     "a-one-word-bracketed-text-after-a-negative-money-value-is-refused"),
    ("a plus sign is not a piece of an argument list", CALL_DEF, CALL_DEF.replace(CALL_NUMBER, CALL_NUMBER.replace("[-+]|", "-|")),
     "a-one-word-bracketed-text-after-a-money-value-with-a-plus-is-refused"),
    ("a minus sign is not a piece of an argument list", CALL_DEF, CALL_DEF.replace(CALL_NUMBER, CALL_NUMBER.replace("[-+]|", r"\+|")),
     "a-one-word-bracketed-text-after-a-negative-money-value-is-refused"),
    ("a sign belongs to the number that follows it, with no white space between", CALL_DEF,
     CALL_DEF.replace(CALL_NUMBER, "[-+]?" + CALL_NUMBER.replace("[-+]|", "")),
     "a-one-word-bracketed-text-after-a-sign-and-a-space-and-a-number-is-refused"),
    ("a sign belongs to the number that follows it, and is a piece of its own too", CALL_DEF,
     CALL_DEF.replace(CALL_NUMBER, "[-+]?" + CALL_NUMBER), "many-signed-numbers-in-a-call-are-read-in-a-tenth-of-a-second"),
    ("a number argument ends at any digit", CALL_DEF, CALL_DEF.replace(CALL_NUMBER, CALL_NUMBER.replace("(?![\\w.])", "")),
     "a-long-value-of-digits-in-a-call-is-read-in-a-tenth-of-a-second"),
    # #162 item 2 (field-2 review of PR 144): each piece of an argument list is read in one way, and a plant that reads it in
    # many ways takes time that doubles with each piece.
    ("white space in a call can repeat inside one piece", CALL_DEF, CALL_DEF.replace(r"(?:\s|,", r"(?:\s+|,"),
     "a-long-run-of-spaces-in-a-call-is-read-in-a-tenth-of-a-second"),
    ("a sign in a call can repeat inside one piece", CALL_DEF, CALL_DEF.replace("|[-+]|", "|[-+]+|"),
     "many-signs-in-a-call-are-read-in-a-tenth-of-a-second"),
    ("a money symbol can repeat inside one piece", MONEY_LINE, MONEY_LINE.replace('uffe6]"', 'uffe6]+"'),
     "many-money-symbols-in-a-call-are-read-in-a-tenth-of-a-second"),
    ("a money value starts with a lone sign", MONEY_LINE, MONEY_LINE.replace('r"[$', 'r"-?[$'),
     "many-signed-money-symbols-in-a-call-are-read-in-a-tenth-of-a-second"),
    # #162 item 3: the same answers, read from the start of the call for each bracketed argument.
    ("each bracketed argument is read from the start of the call", ARGUMENT_READ,
     ARGUMENT_READ.replace("shape, self.read)", "shape, self.start)"),
     "many-bracketed-arguments-in-a-call-are-read-in-step-with-the-text"),
    # #162, field-1 review of PR 169, finding 1 (plants P07 to P10): one plant for each branch of the reader of calls.
    ("a failed read of arguments is forgotten at the next bracketed name", ARGUMENT_OK, "        if self.read < len(shape):",
     "a-failed-read-of-call-arguments-stays-failed-for-the-next-bracketed-names"),
    ("the call start is searched from the gap after the last name, not the one before", CALL_GAP,
     CALL_GAP.replace("self.gaps[0]", "self.gaps[1]"), "a-second-bracketed-argument-after-a-first-is-read-as-text"),
    ("a call name that the end of the text cut off is not read on", CALL_CUT, "        if False:",
     "a-call-name-that-a-hash-cuts-off-is-read-on-for-its-arguments"),
    ("a first word that the end of the text cut off is not marked", FIRST_KEPT, "match.end(), False, match.end(1) == len(shape))",
     "a-first-word-that-the-end-of-the-text-cut-off-is-read-again"),
    ("a first word that the end of the text cut off is not kept as a piece that may go on", FIRST_KEPT,
     "match.end(), match.end() == len(shape), False)", "a-first-word-that-the-end-of-the-text-cut-off-is-read-again"),
    # #162, field-1 review of PR 169, finding 3 (plants P12 and P14): a text over the limit runs no word rule.
    ("the open-transaction rule runs on a text over the limit", OPEN_CALL, "    if OPEN_TRANSACTION.search(expanded(sql)):",
     "a-text-over-the-limit-that-holds-use-a-go-line-an-open-transaction-and-a-hint-gets-the-length-reason-alone"),
    ("the word rules run on a text over the limit", LENGTH_ELSE, "    if True:\n        if same_as_original(sql, original_sql):",
     "a-text-over-the-limit-that-holds-use-a-go-line-an-open-transaction-and-a-hint-gets-the-length-reason-alone"),
    # #170 (field-1 and field-2 reviews of PR 169): W1 reads the call start from the start of the text, and the plants that follow
    # read the text, the pieces or the call again for each name. They fail on the count of the reads of the case.
    ("W1: the call start is searched from the start of the text", CALL_GAP, CALL_GAP.replace(CALL_GAP, "0"),
     "many-bracketed-arguments-in-a-call-are-read-in-step-with-the-text"),
    ("each bracketed name looks for AS in the whole text", ALIAS_CALL, "    return ALIAS_BEFORE.search(shape) is not None",
     "many-bracketed-names-in-a-select-list-are-read-in-step-with-the-text"),
    ("each name reads back through every piece for a dot", DOT_RANGE, "    for k in range(len(pieces) - 1, -1, -1):",
     "many-empty-double-quoted-names-are-read-in-step-with-the-text"),
    ("the name of a call is matched again from the call for each bracketed name", CALL_TAIL,
     "                anchor = (anchor[0], CALL_START.match(shape, anchor[0]).end())",
     "a-call-name-of-many-bracketed-parts-is-read-in-step-with-the-text"),
    # #170, field-1 review of PR 186, finding 1: the first name of a text is read on from where it ended, and each plant that reads
    # it again from the start of the text fails the count of its case. The first name is kept by its first characters only, up
    # to the longest word that it is tested against.
    ("the first name is matched again from the start of the text for each bracketed part [a]", FIRST_TAIL,
     "            match = BARE_CALL.match(shape)", "a-first-name-of-many-bracketed-parts-is-read-in-step-with-the-text"),
    ("the first name is matched again from the start of the text for each bracketed part x[a b]", FIRST_TAIL,
     "            match = BARE_CALL.match(shape)", "a-first-word-and-many-bracketed-parts-is-read-in-step-with-the-text"),
    ("the first name is matched again from the start of the text for each bracketed part EXEC[a]", FIRST_TAIL,
     "            match = BARE_CALL.match(shape)", "exec-with-no-space-and-many-bracketed-parts-is-read-in-step-with-the-text"),
    ("a first name that ran to the end of the text is not read on", "        elif first[2]:", "        elif False:",
     "a-first-word-that-the-end-of-the-text-cut-off-is-read-again"),
    ("the start of a first name is cut one character short of the longest word", FIRST_CAP_TRUNC, "match.group(1)[:FIRST_NAME_CAP]",
     "a-first-name-that-starts-with-the-longest-statement-word-is-a-name"),
    ("the start of a first name is shorter than the longest word", FIRST_CAP, "FIRST_NAME_CAP = 3",
     "a-first-name-of-the-longest-statement-word-is-a-statement"),
    # H3: the body of _ends_with_dot as it was before #170 reads every piece back with reversed(), and the count sees it.
    ("H3: each name reads back through every piece for a dot with reversed()", DOT_BODY, DOT_BODY_MAIN,
     "many-empty-double-quoted-names-are-read-in-step-with-the-text"),
    # H12: no white space is read between a double-quoted name and the dot after it.
    ("H12: a double-quoted name is a name only before a dot with no white space", DOT_AFTER_LINE, r'DOT_AFTER = re.compile(r"\.")',
     "a-double-quoted-name-before-a-space-and-a-dot-is-a-piece-of-a-name"),
    # Q5: the dot is looked for in the last piece only, and a blank piece after the dot hides it.
    ("Q5: the dot before a name is looked for in the last piece only", DOT_RANGE,
     "    pieces.ends_with_dot = False\n    for k in range(len(pieces) - 1, max(len(pieces) - 2, -1), -1):",
     "a-double-quoted-name-after-a-dot-and-a-space-is-a-piece-of-the-name"),
    # P16 and P17: the GO line rule and the same-as-original rule run on a text over the limit too. README rule 2 and 3.
    ("P16: the GO line rule runs on a text over the limit", GO_RULE,
     '    if has_go_line(sql):\n        problems.append("a line holds only GO, which ends the batch")\n    if not too_long:\n        pass\n',
     "a-text-over-the-limit-that-holds-use-a-go-line-an-open-transaction-and-a-hint-gets-the-length-reason-alone"),
    ("P17: the same-as-original rule runs on a text over the limit", SAME_RULE,
     '    if same_as_original(sql, original_sql):\n        problems.append("the text is the original after comments, brackets, a last semicolon, white space and letter "\n'
     '                        "case are normalized")\n    if not too_long:\n        pass\n',
     "a-text-over-the-limit-that-is-the-original-gets-the-length-reason-alone"),
    # #144 field-1 finding 2: a number piece ends at a point as well as at a word character, so a value of digits and points is
    # read in one way.
    ("a number argument of a call ends before a point", CALL_DEF,
     CALL_DEF.replace(CALL_NUMBER, CALL_NUMBER.replace(r"(?![\w.])", r"(?!\w)")),
     "a-long-value-of-digits-and-points-in-a-call-is-read-in-a-tenth-of-a-second"),
    # #144 field-1 finding 3b, plant p07: a money constant takes no exponent, as the server refuses $1e.
    ("a money constant takes an exponent too", MONEY_NUMBER_LINE,
     MONEY_NUMBER_LINE.replace(MONEY_NUMBER_BODY, MONEY_NUMBER_BODY + "(?:e[-+]?[0-9]*)?"),
     "a-use-right-after-a-money-number-and-e-is-accepted"),
    # #159 item 1, #144 field-1 plant q06: only a money constant that starts with a point takes an exponent.
    ("a money constant that starts with a point takes an exponent", MONEY_NUMBER_LINE,
     MONEY_NUMBER_LINE.replace(MONEY_NUMBER_BODY, r"[-+]?(?:[0-9]+\.?[0-9]*|\.[0-9]+(?:e[-+]?[0-9]*)?)"),
     "a-use-right-after-a-money-decimal-with-no-leading-digit-and-e-is-accepted"),
    # PR 32 review, round 1: a money constant takes no exponent after a pound sign either, a $ that is part of a name has the
    # name class of the scanner before it, and a $ that follows a number is not part of a name.
    ("a money constant of a pound sign takes an exponent", MONEY_NUMBER_LINE,
     MONEY_NUMBER_LINE.replace(MONEY_NUMBER_BODY, MONEY_NUMBER_BODY + "(?:e[-+]?[0-9]*)?"),
     "a-use-after-a-pound-amount-and-e-and-two-minus-signs-is-a-comment"),
    # PR 32 review, round 2, Low B: a money constant takes no sign in its pattern.
    ("a money constant takes no sign", MONEY_NUMBER_LINE,
     MONEY_NUMBER_LINE.replace(MONEY_NUMBER_BODY, MONEY_NUMBER_BODY[len("[-+]?"):]),
     "a-use-right-after-a-signed-pound-amount-and-e-is-accepted"),
    ("only a dollar sign starts a money constant that is read as one", r'(sql[i] == "$" or sql[i] > "\x7f")', 'sql[i] == "$"',
     "a-use-after-a-pound-amount-and-e-and-two-minus-signs-is-a-comment"),
    ("a mark is no part of a name before a dollar sign", r'NAME_BEFORE = re.compile(r"[\w$#@]|" + NAME_MARK)',
     r'NAME_BEFORE = re.compile(r"[\w$#@]")', "a-use-after-a-dollar-sign-after-a-letter-and-a-mark-and-two-minus-signs-is-a-comment"),
    ("a mark that follows a mark is no part of a name before a dollar sign", r'NAME_BEFORE = re.compile(r"[\w$#@]|" + NAME_MARK)',
     r'NAME_BEFORE = re.compile(r"[\w$#@]|(?<=[^\W\d_])" + MARK)',
     "a-use-after-a-dollar-sign-after-two-marks-and-two-minus-signs-is-a-comment"),
    ("a dollar sign after a number is part of a name", " and i != number_end", "",
     "a-use-after-a-number-then-a-dollar-sign-and-two-minus-signs-is-refused"),
    ("a money symbol takes no sign after it", "elif symbol and (sign := MONEY_SIGN.match(sql, i + 1)):", "elif False:",
     "a-use-after-a-dollar-sign-and-two-minus-signs-on-one-line-is-refused"),
    ("a money symbol takes a plus sign only", 'MONEY_SIGN = re.compile(r" *-")', 'MONEY_SIGN = re.compile(r" *\\+")',
     "a-use-after-a-pound-sign-and-two-minus-signs-on-one-line-is-refused"),
    ("a money symbol takes no spaces before its sign", 'MONEY_SIGN = re.compile(r" *-")', 'MONEY_SIGN = re.compile(r"-")',
     "a-use-after-a-dollar-sign-a-space-and-two-minus-signs-is-refused"),
    ("a money symbol takes any white space before its sign", 'MONEY_SIGN = re.compile(r" *-")', 'MONEY_SIGN = re.compile(r"\\s*-")',
     "a-use-after-a-dollar-sign-a-tab-and-two-minus-signs-is-a-comment"),
    ("a money symbol takes no spaces before its digits", 'MONEY_VALUE + r" *[-+]?(?:[0-9]+', 'MONEY_VALUE + r"[-+]?(?:[0-9]+',
     "a-use-after-a-dollar-sign-a-space-and-an-exponent-and-two-minus-signs-is-a-comment"),
    ("a money symbol takes any white space before its digits", 'MONEY_VALUE + r" *[-+]?(?:[0-9]+', 'MONEY_VALUE + r"\\s*[-+]?(?:[0-9]+',
     "a-use-after-a-dollar-sign-a-tab-an-exponent-and-two-minus-signs-is-refused"),
    ("a currency symbol after a name character outside ASCII is not refused", "    if symbol_after_name_character(sql):", "    if False:",
     "a-one-dollar-sign-and-two-minus-signs-after-u203f-is-refused"),
    ("a currency symbol after a letter is refused", '            if kind[0] not in "LM" and kind != "Sc":',
     '            if kind != "Sc":', "a-dollar-sign-after-a-letter-with-an-accent-and-two-minus-signs-is-a-comment"),
    ("a currency symbol after a mark is refused", '            if kind[0] not in "LM" and kind != "Sc":',
     '            if kind[0] != "L" and kind != "Sc":', "a-dollar-sign-after-a-letter-and-a-mark-and-two-minus-signs-is-a-comment"),
    ("a currency symbol after a currency symbol is refused", '            if kind[0] not in "LM" and kind != "Sc":',
     '            if kind[0] not in "LM":', "a-use-after-a-pound-sign-a-dollar-sign-and-two-minus-signs-on-one-line-is-refused"),
    ("a dollar sign after a digit in a name starts a money constant", " and i != number_end", " and not sql[i - 1].isdigit()",
     "a-use-after-a-dollar-sign-after-a-digit-inside-a-name-and-two-minus-signs-is-a-comment"),
    ("a variable name in a call ends at any character", CALL_DEF, CALL_DEF.replace(CALL_VARIABLE, r'@\w+"'),
     "many-variable-names-with-a-digit-in-a-call-are-read-in-a-tenth-of-a-second"),
    # #136 item 2b, field-1 plant 14, and field-2 M10: a number argument is the whole run of letters, digits and points.
    ("a number argument of a call is digits only", CALL_DEF, CALL_DEF.replace(r"\d[\w.]*(?!", r"\d[\d.]*(?!"),
     "a-one-word-bracketed-text-after-an-exponent-is-refused"),
    ("a number argument of a call has no tail after its first digit", CALL_DEF, CALL_DEF.replace(r"\d[\w.]*(?!", r"\d(?!"),
     "a-one-word-bracketed-text-after-a-hex-number-is-refused"),
    ("a number argument of a call takes no point after its first digit", CALL_DEF, CALL_DEF.replace(r"\d[\w.]*(?![\w.])", r"\d\w*(?!\w)"),
     "a-one-word-bracketed-text-after-a-point-and-e-is-refused"),
    ("a number argument of a call takes no leading point", CALL_DEF, CALL_DEF.replace(r"|\.?\d[\w.]*", r"|\d[\w.]*"),
     "a-one-word-bracketed-text-after-a-leading-point-and-e-after-another-argument-is-refused"),
    ("a money symbol needs a digit after it", MONEY_LINE, MONEY_LINE.replace('uffe6]"', 'uffe6](?=[0-9])"'),
     "a-one-word-bracketed-text-after-a-lone-money-symbol-is-refused"),
    ("a money value does not start with a dollar sign", MONEY_LINE, MONEY_LINE.replace("[$", "["),
     "a-one-word-bracketed-text-after-a-plain-money-value-is-refused"),
    ("a money value does not start with a pound sign", MONEY_LINE, MONEY_LINE.replace("\\u00a2-\\u00a5", "\\u00a2\\u00a4\\u00a5"),
     "a-one-word-bracketed-text-after-a-pound-value-is-refused"),
    ("a money value does not start with a yen sign", MONEY_LINE, MONEY_LINE.replace("\\u00a2-\\u00a5", "\\u00a2-\\u00a4"),
     "a-one-word-bracketed-text-after-a-yen-value-is-refused"),
    ("a money value does not start with a euro sign", MONEY_LINE, MONEY_LINE.replace("\\u20a0-\\u20b1", "\\u20a0-\\u20ab\\u20ad-\\u20b1"),
     "a-one-word-bracketed-text-after-a-euro-value-is-refused"),
    ("a money value does not start with a full-width dollar sign", MONEY_LINE, MONEY_LINE.replace("\\uff04", ""),
     "a-one-word-bracketed-text-after-a-full-width-dollar-value-is-refused"),
    ("a call with no EXEC is not seen for a bracketed argument", BARE_FIRST, "            match = BARE_CALL.match('(')",
     "a-one-word-bracketed-text-for-a-bracketed-sp-executesql-with-no-exec-is-refused"),
    # #187 (field-1 review of PR 186, finding 2): white space and comments around a dot of a first name, and the statement words
    # after a call with no ; (the plant of the WORD branch that has no CALL_ENDING_WORDS, one entry for each case).
    ("the first name of a text takes no white space around a dot", BARE_DEF, BARE_DEF.replace('" + CALL_NAME_JOIN + r"*', ""),
     "a-bracketed-text-after-a-first-name-with-spaces-around-the-dot-is-read-as-text"),
    ("the first name of a text takes no white space around a dot (comment)", BARE_DEF, BARE_DEF.replace('" + CALL_NAME_JOIN + r"*', ""),
     "a-bracketed-text-after-a-first-name-with-a-comment-before-the-dot-is-read-as-text"),
    ("a first name that the end of the text cut off takes no white space around a dot", BARE_TAIL_DEF,
     BARE_TAIL_DEF.replace('" + CALL_NAME_JOIN + r"*', ""),
     "a-bracketed-text-after-a-first-name-with-a-bracketed-part-and-spaces-around-the-dot-is-read-as-text"),
    ("the first piece of the name of a text holds its joins, so SELECT .5 is a name", BARE_DEF,
     BARE_DEF.replace('+)" + CALL_NAME_JOIN + r"*)?"', '+" + CALL_NAME_JOIN + r"*))?"'), "a-select-and-a-number-with-a-leading-point-is-no-call"),
    *[("a text with no first name is read again from the start for each part (" + label + ")", NO_FIRST_NOTE, "                pass", case)
      for label, case in (("spaces and (", "a-text-with-no-first-name-after-spaces-then-a-bracket-then-bracketed-parts-is-read-in-step-with-the-text"),
                          ("line breaks and a comma", "a-text-with-no-first-name-after-line-breaks-then-a-comma-then-bracketed-parts-is-read-in-step-with-the-text"),
                          ("semicolons and =", "a-text-with-no-first-name-after-semicolons-then-an-equals-then-bracketed-parts-is-read-in-step-with-the-text"),
                          ("spaces, ( and words", "a-text-with-no-first-name-after-spaces-then-a-bracket-then-bare-words-is-read-in-step-with-the-text"))],
    ("a text with no first name after a run of white space and semicolons never gets one", NO_FIRST_NOTE,
     "                self.no_first = True", "a-first-name-that-follows-a-run-of-white-space-and-semicolons-is-found"),
    *[(f"a word that starts a statement is a bare word argument ({case})", WORD_ARG, WORD_ARG.replace(" in CALL_ENDING_WORDS)", " in ())"), case)
      for case in ("a-bracketed-text-in-a-call-right-after-a-bracketed-name-is-read-as-text",
                   "a-bracketed-text-in-a-call-right-after-a-quoted-text-is-read-as-text",
                   "a-bracketed-text-in-a-second-call-after-a-tab-is-read-as-text",
                   "a-bracketed-text-in-a-second-call-after-a-line-comment-is-read-as-text",
                   "a-bracketed-text-in-a-second-call-after-a-block-comment-is-read-as-text",
                   "a-bracketed-text-in-a-second-call-with-a-return-code-is-read-as-text",
                   "a-bracketed-text-in-a-call-after-a-call-with-no-exec-is-read-as-text",
                   "a-bracketed-procedure-name-in-a-second-call-is-refused")],
    # #180 (field-2 review of PR 169, finding 3): one plant for each part of the read of a bare word argument.
    ("a bare word is not read as an argument", WORD_ARG, WORD_ARG.replace("elif (parts is not None and", "elif (False and"),
     "a-bare-word-procedure-name-for-sp-executesql-is-refused"),
    ("a bare word argument is read but not given to the word rules", WORD_PART, "            pass",
     "a-bare-word-procedure-name-for-sp-executesql-is-refused"),
    ("a bare word argument ends the read of the arguments", WORD_SHAPE, WORD_SHAPE.replace("shape += \"''\"", "shape += word.group(0)"),
     "a-bracketed-text-after-a-bare-word-is-read-as-text"),
    ("a bare word argument ends the read of the arguments after a parameter name", WORD_SHAPE,
     WORD_SHAPE.replace("shape += \"''\"", "shape += word.group(0)"),
     "a-bracketed-text-after-a-bare-word-after-a-parameter-name-is-read-as-text"),
    # #187 (field-2 review of PR 183, finding 1): the words of CALL_ENDING_WORDS are no bare word argument. WITH is among them, so
    # the plant for WITH is this one too. One entry for each case that has to catch it.
    *[(f"a word that starts a statement is a bare word argument ({case})", WORD_ARG, WORD_ARG.replace(" in CALL_ENDING_WORDS)", " in ())"), case)
      for case in ("a-bracketed-text-in-a-second-call-after-a-line-break-is-read-as-text",
                   "a-bracketed-text-in-a-second-call-after-a-space-is-read-as-text",
                   "a-bare-word-in-a-second-call-after-a-line-break-is-refused")],
    # Read as arguments, the words of CALL_ENDING_WORDS would all be asked about, EXEC too, and the call would not be found at all
    # (the gap after a word that is asked starts after the call start). So the SELECT and WITH cases get a plant that skips
    # the other words and reads only SELECT, or only WITH, as an argument.
    ("SELECT is a bare word argument", WORD_ARG, WORD_ARG.replace(" in CALL_ENDING_WORDS)", ' in tuple(w for w in CALL_ENDING_WORDS if w != "SELECT"))'),
     "a-select-on-the-line-after-a-call-is-no-argument-of-the-call"),
    ("WITH is a bare word argument", WORD_ARG, WORD_ARG.replace(" in CALL_ENDING_WORDS)", ' in tuple(w for w in CALL_ENDING_WORDS if w != "WITH"))'),
     "with-recompile-added-to-a-call-is-allowed"),
    ("the read of the arguments goes on past WITH", CALL_END, CALL_END.replace(r"|\b(?:out", r"|\bwith\b|\b(?:out"),
     "with-result-sets-added-to-a-call-is-allowed"),
    ("a word after a dot is an argument", WORD_ARG2, WORD_ARG2.replace("not _ends_with_dot(out) and ", ""),
     "a-procedure-name-after-a-dot-is-no-bare-word-argument"),
    ("the n before a text is a bare word", WORD_LINE, WORD_LINE.replace("(?![nN]')", ""),
     "the-n-before-a-text-is-no-bare-word-argument"),
    ("a word starts inside another word", WORD_LINE, WORD_LINE.replace("(?<![\\w@])", ""),
     "a-procedure-name-after-a-dot-is-no-bare-word-argument"),
    ("the name of a parameter is a bare word", WORD_LINE, WORD_LINE.replace("(?<![\\w@])", "(?<!\\w)"),
     "a-one-word-bracketed-text-after-a-parameter-name-is-refused"),
    ("a word that goes on DISABLE TRIGGER is an argument", PHRASE_RETURN, "    return False",
     "a-write-phrase-first-reaches-only-the-write-rule"),
    ("a word that goes on ENABLE TRIGGER is an argument", PHRASE_RETURN, "    return False",
     "enable-trigger-first-reaches-only-the-write-rule"),
    ("a phrase that the word completes is not looked for", PHRASE_RETURN, PHRASE_RETURN.replace('head + " " + word', "head"),
     "a-write-phrase-first-reaches-only-the-write-rule"),
    ("OUT is a bare word", WORD_KEYWORDS, WORD_KEYWORDS.replace('"OUT", ', ""), "the-keyword-out-in-a-call-is-no-bare-word-argument"),
    ("OUTPUT is a bare word", WORD_KEYWORDS, WORD_KEYWORDS.replace('"OUTPUT", ', ""),
     "the-keyword-output-in-a-call-is-no-bare-word-argument"),
    ("DEFAULT is a bare word", WORD_KEYWORDS, WORD_KEYWORDS.replace('"DEFAULT", ', ""),
     "the-keyword-default-in-a-call-is-no-bare-word-argument"),
    ("NULL is a bare word", WORD_KEYWORDS, WORD_KEYWORDS.replace(', "NULL"', ""),
     "the-keyword-null-in-a-call-is-no-bare-word-argument"),
    # #187 (field-2 review of PR 183, finding 2): the other parts of the read of a bare word and of the phrase guard.
    ("a $, # or @ ends a bare word", WORD_LINE, WORD_LINE.replace("(?:[\\w$#@]|", "(?:\\w|"), "a-bare-word-with-a-dollar-is-one-word"),
    ("a bare word starts only with an ASCII letter or _", WORD_LINE, WORD_LINE.replace("[^\\W\\d]", "[A-Za-z_]"),
     "a-bracketed-text-after-a-bare-word-with-a-letter-outside-ascii-is-read-as-text"),
    ("only a capital N before a text is its prefix", WORD_LINE, WORD_LINE.replace("(?![nN]')", "(?!N')"),
     "a-lower-case-n-before-a-text-is-no-bare-word-argument"),
    ("OUT, OUTPUT, DEFAULT and NULL are keywords in capitals only", WORD_ARG,
     WORD_ARG.replace("word.group(0).upper() not in", "word.group(0) not in"),
     "output-and-null-in-lower-case-are-no-bare-word-arguments"),
    ("the phrase guard reads the first name in capitals only", PHRASE_FIRST_TEST, PHRASE_FIRST_TEST.replace(".upper()", ""),
     "a-write-phrase-first-in-lower-case-reaches-only-the-write-rule"),
    # #187 (field-2 review of PR 183, finding 5): white space and comments around a dot of the name of a call.
    ("the name of a call takes no white space around a dot (spaces)", CALL_JOIN_USE, CALL_JOIN_OFF,
     "a-bracketed-text-after-a-name-with-spaces-around-the-dot-is-read-as-text"),
    ("the name of a call takes no white space around a dot (comments)", CALL_JOIN_USE, CALL_JOIN_OFF,
     "a-bracketed-text-after-a-name-with-comments-around-the-dot-is-read-as-text"),
    ("the name of a call takes no white space around a dot (sys.sp_sqlexec)", CALL_JOIN_USE, CALL_JOIN_OFF,
     "a-bracketed-text-after-a-system-procedure-name-with-spaces-around-the-dot-is-read-as-text"),
    ("the compared name of a call keeps the spaces around a dot", 'EXEC_NAME_SPACE.sub(".", m.group(1))', "m.group(1)",
     "a-call-name-with-spaces-around-the-dot-is-the-same-call-as-the-name-with-none"),
    ("the compared name of a call ends at the white space around a dot", EXEC_JOIN_GROUP, "",
     "another-procedure-after-a-name-with-spaces-around-the-dot-is-refused"),
    ("a number with a leading point does not end the compared name of a call", EXEC_JOIN_GROUP, EXEC_JOIN_GROUP.replace("(?!\\d)", ""),
     "a-number-with-a-leading-point-after-a-call-name-is-no-part-of-the-name"),
    ("a bracketed alias after AS is a quoted part", BRACKET_WORDS, BRACKET_WORDS.replace(' and not _after_as(shape)', ""),
     "a-bracketed-alias-after-as-next-to-the-call-is-allowed"),
    ("a bracketed alias before = is a quoted part", BRACKET_EQUALS, "                           and True))):",
     "a-bracketed-alias-before-an-equals-next-to-the-call-is-allowed"),
    ("the dot before a bracketed name is looked for in the raw text", BRACKET_DOT,
     BRACKET_DOT.replace("_ends_with_dot(out)", "_ends_with_dot(_Pieces([sql[:i]]))"), "a-bracketed-text-after-a-comment-that-ends-in-a-dot-is-refused"),
    ("a doubled close bracket of a bracketed text stays doubled", '                parts.append(sql[i + 1:j].replace("]]", "]"))',
     "                parts.append(sql[i + 1:j])", "a-bracketed-text-with-a-doubled-close-bracket-is-read-with-one"),
    ("a return code before a named procedure is read as the variable", VARPROC_LINE,
     'VARIABLE_PROC = re.compile(r"\\bexec(?:ute)?\\s+@", re.IGNORECASE)',
     "exec-with-a-return-code-and-a-named-procedure-is-not-a-variable-call"),
    ("SQL built in a variable is read with the marks of its names", "    plain = expanded(sql, True)\n",
     "    plain = expanded(sql)\n", "a-bracketed-sp-executesql-with-no-schema-of-a-variable-is-refused"),
    ("the quoted parts of a call are read with the marks of their names", EXTEND_PART,
     "        texts.extend(expanded(part) for part in parts)",
     "a-bracketed-sp-executesql-of-a-variable-in-quoted-sql-is-refused"),
    ("EXECUTE of a variable is not refused", VAREXEC_LINE, VAREXEC_LINE.replace("exec(?:ute)?", "exec"), "execute-of-a-variable-is-refused"),
    ("sp_executesql of a variable is not refused", VAR_LINE,
     VAR_LINE.replace(r"(?:\b|(?<=exec)|(?<=execute))sp_executesql\s*(?:;\s*[0-9]+\s*)?@", "(?!)"), "sp-executesql-of-a-variable-is-refused"),
    ("sp_executesql takes no procedure number", VAR_LINE, VAR_LINE.replace(r"(?:;\s*[0-9]+\s*)?", ""),
     "sp-executesql-of-a-variable-with-a-procedure-number-is-refused"),
    ("sp_executesql needs white space before its variable", VAR_LINE, VAR_LINE.replace(r"sp_executesql\s*(?:", r"sp_executesql\s+(?:"),
     "sp-executesql-of-a-variable-with-a-bracketed-name-and-no-space-before-the-variable-is-refused"),
    ("sp_executesql starts at a word edge only", VAR_LINE, VAR_LINE.replace(r"(?:\b|(?<=exec)|(?<=execute))sp_executesql", r"\bsp_executesql"),
     "sp-executesql-of-a-variable-with-a-bracketed-name-right-after-exec-is-refused"),
    ("other procedures that run text are not read", "    while (call := TEXT_PROCEDURE.search(plain, pos)):", "    while False:",
     "sp-sqlexec-of-a-variable-is-refused"),
    ("the plain text keeps a ; inside a name as an end of the call", '.replace(close * 2, close).replace(";", " "))',
     ".replace(close * 2, close))", "sp-sqlexec-of-a-variable-after-a-bracketed-name-with-a-semicolon-is-refused"),
    ("a procedure number ends a call when a variable follows its digits", 'STATEMENT_END = re.compile(r";(?!\\s*[0-9])")',
     'STATEMENT_END = re.compile(r";(?!\\s*[0-9]+(?![\\w$#@]))")',
     "a-procedure-number-and-a-parameter-with-no-space-is-refused-when-the-query-has-a-list"),
    ("a variable name takes word characters only", 'VARIABLE_NAME = re.compile(r"@[\\w$#@]*")',
     'VARIABLE_NAME = re.compile(r"@\\w+")', "a-variable-named-with-a-dollar-sign-is-refused-when-the-query-has-a-list"),
    ("a variable name needs a character after the at sign", 'VARIABLE_NAME = re.compile(r"@[\\w$#@]*")',
     'VARIABLE_NAME = re.compile(r"@[\\w$#@]+")', "a-variable-that-is-only-an-at-sign-is-refused-when-the-query-has-a-list"),
    ("a ; inside a bracketed name ends a call", '        names = NAME_MARKS.sub(lambda m: m.group(0).replace(";", "\\x00"), names)\n',
     "", "a-bracketed-name-with-a-semicolon-is-refused-when-the-query-has-a-list"),
    ("the original is read with no cap", "    if len(sql) > MAX_ORIGINAL_CHARS:", "    if False:", "original-problems-over-the-limit-gives-one-reason"),
    ("the cap counts UTF-8 bytes", "    if isinstance(original, str) and len(original) > MAX_ORIGINAL_CHARS:",
     '    if isinstance(original, str) and len(original.encode("utf-8")) > MAX_ORIGINAL_CHARS:',
     "an-original-of-the-most-code-points-is-read-also-when-most-are-outside-the-basic-plane"),
    ("the call rule is not read for the original", "    if parameters is not None and body is not None and calls_with_a_variable(body):", "    if False:",
     "original-problems-refuses-a-call-with-a-parameter-when-the-query-has-a-list"),
    ("the call rule reads the text with its list for the original", "calls_with_a_variable(body):", "calls_with_a_variable(sql):",
     "original-problems-reads-no-call-in-quoted-text-when-the-query-has-a-list"),
    ("any EXEC with a bracket is a variable", VAREXEC_LINE, VAREXEC_LINE.replace("[^)]*@", "[^)]*"), "exec-of-quoted-sql-is-not-a-variable"),
    ("EXEC takes a variable only at the start of its bracket", VAREXEC_LINE, VAREXEC_LINE.replace("[^)]*@", "\\s*@"),
     "exec-of-quoted-text-and-a-variable-is-refused"),
    ("EXEC takes a variable with no space in front of it", VAREXEC_LINE, VAREXEC_LINE.replace("[^)]*@", "@"),
     "exec-of-a-variable-with-a-space-inside-the-bracket-is-refused"),
    # Which procedures EXEC calls, the first word of each quoted part, + between quoted parts, the name original
    ("a procedure that the original does not call is not refused", "        if any(name not in original_names for name in names):",
     "        if False:", "exec-of-another-procedure-in-place-of-the-originals-call-is-refused"),
    ("more EXEC calls than the original are not refused", "        if calls > original_calls:", "        if False:",
     "a-second-call-of-the-originals-procedure-is-refused"),
    ("the calls are compared when the original holds no EXEC", "    if original_calls:", "    if True:",
     "the-write-word-exec-is-refused"),
    ("EXECUTE is not an EXEC call", 'EXEC_CALL = re.compile(r"\\bexec(?:ute)?\\b", re.IGNORECASE)',
     'EXEC_CALL = re.compile(r"\\bexec\\b", re.IGNORECASE)', "another-write-word-than-the-originals-is-refused"),
    ("the names of a call keep their brackets", '.replace("\\x01", "").replace("\\x02", "").translate(ASCII_FOLD)',
     '.translate(ASCII_FOLD)',
     "a-bracketed-name-of-the-originals-procedure-is-allowed"),
    ("a double-quoted name is not a name", '            elif names and close != "\'":', '            elif names and close == "[":',
     "a-double-quoted-name-of-the-originals-procedure-is-allowed"),
    ("a double-quoted text is not a quoted part", '            if close != "]" and parts is not None and not dotted:',
     '            if close == "\'" and parts is not None and not dotted:', "exec-of-double-quoted-sql-with-nolock-is-refused"),
    ("a doubled quote of a quoted part stays doubled", PARTS_APPEND, "                parts.append(sql[i + 1:j])",
     "a-doubled-double-quote-in-quoted-sql-hides-no-word"),
    ("a double-quoted name with a dot is quoted text", DOTTED, "            dotted = False",
     "a-double-quoted-name-of-the-originals-procedure-is-allowed"),
    ("a double-quoted name is a name only before a dot", DOTTED, DOTTED.replace(" or DOT_AFTER.match(", " or False and DOT_AFTER.match("),
     "a-double-quoted-name-of-the-originals-procedure-is-allowed"),
    ("a double-quoted name is a name only after a dot", DOTTED, DOTTED.replace("_ends_with_dot(out) or ", ""),
     "a-double-quoted-name-of-the-originals-procedure-is-allowed"),
    ("a name in a variable is not a procedure name", r'EXEC_NAME = re.compile(r"\bexec(?:ute)?\s+(?:@[\w$#@]*\s*=\s*)?([^\s;,()]+(?:(?<=\.)',
     r'EXEC_NAME = re.compile(r"\bexec(?:ute)?\s+(?:@[\w$#@]*\s*=\s*)?([^\s;,()@]+(?:(?<=\.)',
     "exec-of-a-variable-name-is-another-procedure"),
    ("a name after EXEC is compared in its case", ".translate(ASCII_FOLD)\n                     for m in EXEC_NAME", "\n                     for m in EXEC_NAME",
     "a-name-of-the-originals-procedure-in-other-case-is-allowed"),
    ("the name after EXEC @code = is the code", 'EXEC_NAME = re.compile(r"\\bexec(?:ute)?\\s+(?:@[\\w$#@]*\\s*=\\s*)?(',
     'EXEC_NAME = re.compile(r"\\bexec(?:ute)?\\s+(', "exec-with-a-return-code-names-the-procedure-after-it"),
    ("white space in a bracketed name ends the name", 're.sub(r"\\s", "\\x00", sql[i + 1:j].replace(close * 2, close))',
     "sql[i + 1:j].replace(close * 2, close)", "a-bracketed-name-with-a-space-is-another-procedure"),
    ("the quoted parts under EXEC are not read for calls", "        levels.extend(exec_levels(part))", "        pass",
     "exec-of-another-procedure-in-the-quoted-sql-is-refused"),
    ("the first word of a quoted part is not read", "    if part_starts_with_a_name(sql, original_sql):", "    if False:",
     "a-procedure-named-first-in-the-quoted-sql-of-sp-executesql-is-refused"),
    ("the first word of a quoted part of the original is not allowed", "starts_with_a_name(part, other) or",
     'starts_with_a_name(part, "") or', "the-first-word-of-the-originals-quoted-part-is-allowed"),
    ("a quoted part is read only at the top", " or part_starts_with_a_name(part, other):", ":",
     "a-procedure-named-first-in-the-quoted-sql-two-calls-deep-is-refused"),
    ("a part past the end of the original is read against one of its parts",
     '        other = original_parts[i] if i < len(original_parts) else ""',
     '        other = original_parts[i % len(original_parts)] if original_parts else ""', "a-second-call-of-the-originals-procedure-is-refused"),
    ("a + next to quoted text is not refused", "    if joins_under_exec(sql) > joins_under_exec(original_sql):", "    if False:",
     "a-literal-joined-to-a-variable-under-exec-is-refused"),
    ("a + of the original is not looked at", "    if joins_under_exec(sql) > joins_under_exec(original_sql):",
     "    if joins_under_exec(sql) > 0:", "a-join-that-the-original-holds-stays"),
    ("a second + is not refused when the original has one", "    if joins_under_exec(sql) > joins_under_exec(original_sql):",
     "    if joins_under_exec(sql) and not joins_under_exec(original_sql):", "a-second-join-than-the-originals-is-refused"),
    ("a + is counted outside EXEC", "        if EXEC_WORD.search(text):\n            count +=", "        if True:\n            count +=",
     "a-plus-next-to-text-outside-exec-is-allowed"),
    ("a + after quoted text is not seen", JOIN_LEFT, 'endswith("#")', "a-literal-joined-to-a-variable-under-exec-is-refused"),
    ("a + before quoted text is not seen", JOIN_RIGHT, ")", "a-variable-joined-to-a-literal-under-exec-is-refused"),
    ("a + next to double-quoted text is not seen", JOIN_TEXT, JOIN_SINGLE,
     "a-split-nolock-in-double-quoted-text-under-exec-is-refused"),
    ("every + is a join", "if " + JOIN_TEXT, "if True)", "a-plus-between-numbers-under-exec-is-allowed"),
    ("a name that is not ASCII is allowed", ASCII_CALL, "    if False:",
     "a-variant-name-with-a-cyrillic-letter-is-refused"),
    ("a name is checked for ASCII with the white space at its ends", ASCII_CALL,
     '    if not variant["variant_name"].isascii():', "a-name-of-ascii-and-non-ascii-white-space-at-the-ends-is-allowed"),
    # #561: a control character in a name, and the two names of the issue as their old check read them.
    ("a name is checked for ASCII with every white space stripped from its ends, a next line too", ASCII_CALL,
     '    if not variant["variant_name"].strip().isascii():', "a-variant-name-with-a-next-line-at-the-end-is-refused"),
    ("a control character is allowed in a name", "    if controls:\n", "    if False:\n",
     "a-variant-name-with-a-delete-at-the-end-is-refused"),
    ("a control character is read after the white space at the ends of the name is stripped", CONTROL_FIND,
     'NAME_CONTROL.findall(variant["variant_name"].strip())', "a-variant-name-with-a-tab-at-the-end-is-refused"),
    ("a next line is read as stripped from the ends of the name", CONTROL_FIND,
     'NAME_CONTROL.findall(variant["variant_name"].strip())', "a-variant-name-with-a-next-line-at-the-end-is-refused"),
    ("a control character is read only at the ends of the name", CONTROL_FIND,
     'NAME_CONTROL.findall(variant["variant_name"][:1] + variant["variant_name"][-1:])',
     "a-variant-name-with-a-nul-in-the-middle-is-refused"),
    ("a delete is no control character in a name", CONTROL_LINE, 'NAME_CONTROL = re.compile(r"[\\x00-\\x1f\\x80-\\x9f]")',
     "a-variant-name-with-a-delete-at-the-end-is-refused"),
    ("a C1 control character is no control character in a name", CONTROL_LINE, 'NAME_CONTROL = re.compile(r"[\\x00-\\x1f\\x7f]")',
     "a-variant-name-with-a-next-line-at-the-end-is-refused"),
    ("a C1 control character in the middle is no control character in a name", CONTROL_LINE,
     'NAME_CONTROL = re.compile(r"[\\x00-\\x1f\\x7f-\\x8f]")', "a-variant-name-with-a-c1-control-in-the-middle-is-refused"),
    ("a C0 control character is no control character in a name", CONTROL_LINE, 'NAME_CONTROL = re.compile(r"[\\x7f-\\x9f]")',
     "a-variant-name-with-an-escape-in-the-middle-is-refused"),
    ("a control character is listed once for each place it stands", "dict.fromkeys(NAME_CONTROL.findall", "list(NAME_CONTROL.findall",
     "a-name-with-two-control-characters-names-each-once"),
    ("the control reason shows the character", 'f"U+{ord(c):04X}" for c in controls', "repr(c) for c in controls",
     "a-variant-name-with-a-delete-at-the-end-is-refused"),
    ("the white space at the ends of a name is any white space, a tab and a next line too", NAME_END_SPACE_LINE,
     'NAME_END_SPACE = "".join(c for c in map(chr, range(0x3001)) if c.isspace())',
     "a-variant-name-with-a-next-line-at-the-end-is-refused"),
    ("no white space is allowed at the ends of a name", NAME_END_SPACE_LINE, 'NAME_END_SPACE = ""',
     "a-name-of-a-letter-and-white-space-that-is-no-control-character-is-allowed"),
    ("the name original is allowed", '    if name_key(variant["variant_name"]) == "original":', "    if False:",
     "a-variant-named-original-is-refused"),
    ("the name original is compared as it is", '    if name_key(variant["variant_name"]) == "original":',
     '    if variant["variant_name"] == "original":', "a-variant-named-original-is-refused"),
    ("a name that holds original is original", '    if name_key(variant["variant_name"]) == "original":',
     '    if "original" in name_key(variant["variant_name"]):', "a-name-that-holds-original-is-allowed"),
    # Words that the lists get wrong, and the parts of the cleanup (#43, field-2 full review of PR 44)
    ("a block comment becomes nothing, not a space", '                    i += 1\n            out.append(" ")',
     '                    i += 1\n            out.append("")', "a-block-comment-between-two-words-is-a-space"),
    ("quoted text becomes nothing in the cleaned text", "out.append(sql[i:end] if keep_strings else close * 2)",
     'out.append(sql[i:end] if keep_strings else "")', "quoted-text-right-before-a-word-keeps-the-word-apart"),
    ("a bracketed name becomes nothing in the cleaned text", 'if keep_brackets else "[]")', 'if keep_brackets else "")',
     "a-bracketed-name-right-before-a-word-keeps-the-word-apart"),
    ("a lock word also matches at the end of a name", LOCK_PATTERN, LOCK_PATTERN.replace('re.compile(r"\\b" + ', "re.compile("),
     "a-name-that-ends-in-a-lock-word-is-allowed"),
    ("a write word also matches at the end of a name", WRITE_WORD, WRITE_WORD.replace('r"\\b(" + ', 'r"(" + '),
     "a-name-that-ends-in-a-write-word-is-allowed"),
    ("the words of the original are read with its comments", WORDS_LINE, "    text, original = expanded(sql), original_sql",
     "a-lock-word-in-a-comment-of-the-original-is-not-held"),
    ("the words of the original are read with its quoted text", WORDS_LINE,
     "    text, original = expanded(sql), _scan(original_sql, True, False)", "a-lock-word-in-quoted-text-of-the-original-is-not-held"),
    ("an exception is looked for anywhere after the word", "    excused = exempt.match(text, m.end()) if exempt else None",
     "    excused = exempt.search(text, m.end()) if exempt else None", "a-temp-table-later-does-not-excuse-an-earlier-create"),
    ("INTO is looked for in the text with its comments", INTO_HELD,
     INTO_HELD.replace("INTO_NAME.search(text)", "INTO_NAME.search(sql)"), "into-in-a-comment-is-allowed"),
    ("INTO is not read in the quoted SQL under EXEC", INTO_HELD,
     "    if INTO_NAME.search(clean(sql)) and not any(held_word(m, clean(original_sql)) for m in INTO_NAME.finditer(clean(original_sql))):",
     "sp-executesql-with-into-in-the-quoted-sql-is-refused"),
    ("INTO must have white space after it", INTO_LINE, INTO_LINE.replace("\\binto\\b(?!", "\\binto\\s(?!"),
     "select-into-a-bracketed-name-with-no-space-is-refused"),
    ("a last semicolon with white space after it is kept", "    text = _scan(sql, True, True).rstrip()",
     "    text = _scan(sql, True, True)", "the-original-with-a-semicolon-and-a-line-break-at-the-end"),
    ("MERGE is excused when a word starts with JOIN or UNION", MERGE_EXEMPT,
     'r"\\s+(JOIN|UNION)", re.IGNORECASE)', "a-merge-into-a-table-whose-name-starts-with-join-is-refused"),
    ("a word that starts with exec turns on the reading of quoted parts", EXEC_WORD_LINE,
     EXEC_WORD_LINE.replace("sp_executesql)\\b", "sp_executesql)"), "a-name-that-starts-with-exec-reads-no-quoted-text"),
    ("BULK is not a first word", FIRST_TUPLE, FIRST_TUPLE.replace('if " " not in w', 'if " " not in w and w != "BULK"'),
     "a-bulk-insert-first-reaches-only-the-write-rules"),
    # A phrase of two write words
    ("a write phrase takes one space between its words", WRITE_WORD, WRITE_WORD.replace('r"\\s+".join', '" ".join'),
     "a-write-phrase-with-a-line-break-inside-is-refused"),
    ("the white space of a write phrase is not folded", '        word = " ".join(m.group(1).upper().split())',
     "        word = m.group(1).upper()", "a-write-phrase-with-a-line-break-inside-is-refused"),
    ("the white space of a write phrase of the original is not folded",
     HELD_LINE, "    held, found = {m.group(1).upper() for m in WRITE_WORD.finditer(original)}, write_words(text, sql=sql, written=temp_writes(original))",
     "a-write-phrase-that-the-original-holds-with-other-white-space-stays"),
    # The cleanup
    ("a line comment is not removed", '        if sql.startswith("--", i):', "        if False:", "use-in-a-comment-is-allowed"),
    ("a line comment ends at a line feed only", COMMENT_END,
     '            end = sql.find("\\n", i)\n            i = n if end == -1 else end',
     "a-lone-cr-ends-a-comment-and-nolock-is-refused"),
    ("a line comment ends at a carriage return only", COMMENT_END,
     '            end = sql.find("\\r", i)\n            i = n if end == -1 else end',
     "use-after-a-line-comment-is-refused"),
    ("a line comment runs to the end of the text", COMMENT_END, "            i = n",
     "use-after-a-line-comment-is-refused"),
    ("a carriage return that no line feed follows is not refused", LONE_CR_CALL, "    if False:",
     "a-lone-cr-with-no-hidden-word-is-refused"),
    ("every carriage return is refused", LONE_CR_LINE, 'LONE_CR = re.compile(r"\\r")', "text-with-crlf-line-ends-is-allowed"),
    ("a carriage return before another one is not a lone one", LONE_CR_LINE, 'LONE_CR = re.compile(r"\\r(?![\\r\\n])")',
     "a-cr-before-a-cr-and-a-lf-is-refused"),
    ("a carriage return at the end of the text is not a lone one", LONE_CR_LINE, 'LONE_CR = re.compile(r"\\r(?!\\n|$)")',
     "a-lone-cr-at-the-end-is-refused"),
    # #470: a backslash before a line break, which SQL Server reads inside a string constant as a line continuation.
    ("a backslash before a line break is not refused", BS_CALL, "    if False:",
     "nolock-split-by-a-backslash-and-a-line-feed-in-quoted-text-under-exec-is-refused"),
    ("a backslash before a line break is not refused in an N constant", BS_CALL, "    if False:",
     "nolock-split-by-a-backslash-and-a-cr-lf-in-an-n-constant-under-exec-is-refused"),
    ("only a backslash and a line feed is refused", BS_LINE, 'BACKSLASH_BREAK = re.compile(r"\\\\\\n")',
     "nolock-split-by-a-backslash-and-a-cr-lf-in-quoted-text-under-exec-is-refused"),
    ("only a backslash and a CR LF is refused", BS_LINE, 'BACKSLASH_BREAK = re.compile(r"\\\\\\r\\n")',
     "nolock-split-by-a-backslash-and-a-line-feed-in-quoted-text-under-exec-is-refused"),
    ("a backslash before a CR that no line feed follows is not refused", BS_LINE,
     'BACKSLASH_BREAK = re.compile(r"\\\\\\r?\\n")', "nolock-split-by-a-backslash-and-a-lone-cr-in-quoted-text-under-exec-is-refused"),
    ("a backslash before a line feed and a CR is not refused", BS_LINE,
     'BACKSLASH_BREAK = re.compile(r"\\\\(?:\\r\\n|\\n(?!\\r)|\\r(?!\\n))")',
     "nolock-split-by-a-backslash-and-a-line-feed-and-a-cr-in-quoted-text-under-exec-is-refused"),
    ("two backslashes before a line feed are not refused", BS_LINE, 'BACKSLASH_BREAK = re.compile(r"(?<!\\\\)\\\\[\\r\\n]")',
     "nolock-split-by-a-backslash-and-two-backslashes-and-a-line-feed-in-quoted-text-under-exec-is-refused"),
    ("every backslash is refused", BS_LINE, 'BACKSLASH_BREAK = re.compile(r"\\\\")', "a-backslash-in-quoted-text-is-allowed"),
    ("a backslash before white space is refused", BS_LINE, 'BACKSLASH_BREAK = re.compile(r"\\\\\\s")',
     "a-backslash-before-a-space-and-a-line-feed-is-allowed"),
    ("a backslash before white space is refused, U+2028 too", BS_LINE, 'BACKSLASH_BREAK = re.compile(r"\\\\\\s")',
     "a-backslash-before-a-line-separator-is-allowed"),
    ("a backslash after a line feed is refused", BS_LINE, 'BACKSLASH_BREAK = re.compile(r"[\\r\\n]\\\\|\\\\[\\r\\n]")',
     "a-line-feed-before-a-backslash-is-allowed"),
    ("a backslash and a line break that the original holds are allowed", BS_CALL,
     "    if BACKSLASH_BREAK.search(sql) and not BACKSLASH_BREAK.search(original_sql):",
     "a-backslash-and-a-line-feed-that-the-original-holds-is-refused"),
    ("a backslash and a line break in a text over the limit are not refused", BS_CALL,
     "    if BACKSLASH_BREAK.search(sql) and not too_long:",
     "a-backslash-and-a-line-feed-in-a-text-over-the-limit-is-refused-too"),
    ("a backslash and a line break are read in the cleaned text only", BS_CALL, "    if BACKSLASH_BREAK.search(clean(sql)):",
     "a-backslash-and-a-line-feed-in-a-double-quoted-name-is-refused"),
    ("a backslash and a line break are read in the text with no quoted text", BS_CALL, "    if BACKSLASH_BREAK.search(clean(sql)):",
     "a-split-word-in-quoted-text-with-no-exec-anywhere-is-refused"),
    ("a backslash and a line break are read with no bracketed name", BS_CALL,
     "    if BACKSLASH_BREAK.search(_scan(sql, True, False)):", "a-backslash-and-a-line-feed-in-a-bracketed-name-is-refused"),
    ("a backslash and a line break are read with no line comment", BS_CALL,
     "    if BACKSLASH_BREAK.search(_scan(sql, True, False)):", "a-backslash-and-a-line-feed-in-a-comment-is-refused"),
    ("a backslash and a line break are read with no block comment", BS_CALL,
     "    if BACKSLASH_BREAK.search(_scan(sql, True, False)):", "a-backslash-and-a-line-feed-in-a-block-comment-is-refused"),
    ("a backslash and a line break outside quotes are not refused", BS_CALL, "    if False:",
     "a-backslash-and-a-line-feed-outside-quotes-is-refused"),
    # #516: ASCII control characters count as white space in a name.
    ("a control character is no white space in a name", BLANK_CALL, '    if not variant["variant_name"].translate(SPACE_TABLE).strip():',
     "a-variant-name-of-a-bell-is-refused"),
    ("a nul is no white space in a name", NAME_TABLE_LINE, 'NAME_BLANK_TABLE = {**SPACE_TABLE, **dict.fromkeys([*range(1, 32), 127], " ")}',
     "a-variant-name-of-a-nul-is-refused"),
    ("a start of heading is no white space in a name", NAME_TABLE_LINE,
     'NAME_BLANK_TABLE = {**SPACE_TABLE, **dict.fromkeys([0, *range(2, 32), 127], " ")}', "a-variant-name-of-a-start-of-heading-is-refused"),
    ("a bell is no white space in a name", NAME_TABLE_LINE,
     'NAME_BLANK_TABLE = {**SPACE_TABLE, **dict.fromkeys([*range(7), *range(8, 32), 127], " ")}', "a-variant-name-of-a-bell-is-refused"),
    ("an escape is no white space in a name", NAME_TABLE_LINE,
     'NAME_BLANK_TABLE = {**SPACE_TABLE, **dict.fromkeys([*range(27), *range(28, 32), 127], " ")}', "a-variant-name-of-an-escape-is-refused"),
    ("a delete is no white space in a name", NAME_TABLE_LINE, 'NAME_BLANK_TABLE = {**SPACE_TABLE, **dict.fromkeys(range(32), " ")}',
     "a-variant-name-of-a-delete-is-refused"),
    ("a name with a space is not read for control characters", BLANK_CALL,
     '    if not variant["variant_name"].translate(NAME_BLANK_TABLE).strip() and " " not in variant["variant_name"]:',
     "a-variant-name-of-a-space-a-control-character-and-a-space-is-refused"),
    # field-2, round 1 of PR 510: two near plants of the name rule.
    ("the blank name rule runs only while no earlier variant passed", BLANK_CALL,
     '    if not earlier_names and not variant["variant_name"].translate(NAME_BLANK_TABLE).strip():',
     "a-blank-name-after-a-passed-variant-is-refused"),
    ("the blank name rule comes before the backslash rule", BS_AND_BLANK_BLOCKS, BLANK_AND_BS_BLOCKS,
     "a-backslash-break-and-a-blank-name-give-both-reasons-in-order"),
    # #490: the name of 1 to 100 characters.
    ("a name of any length is allowed", NAME_LONG_CALL, "    if False:", "a-variant-name-of-101-characters-is-refused"),
    ("the name limit is 101", "MAX_NAME_CHARS = 100\n", "MAX_NAME_CHARS = 101\n", "a-variant-name-of-101-characters-is-refused"),
    ("a name of the limit is refused", NAME_LONG_CALL, '    if len(variant["variant_name"]) >= MAX_NAME_CHARS:',
     "a-variant-name-of-100-characters-is-allowed"),
    ("the name is counted without white space at its ends", NAME_LONG_CALL,
     '    if len(variant["variant_name"].strip()) > MAX_NAME_CHARS:', "a-variant-name-of-100-characters-and-a-space-is-refused"),
    ("the name length rule comes before the blank name rule", BLANK_AND_LONG_BLOCKS, LONG_AND_BLANK_BLOCKS,
     "a-variant-name-of-101-spaces-gives-both-reasons-in-order"),
    # #490: a variant name of white space only.
    ("a blank name is allowed", BLANK_CALL, "    if False:", "a-variant-name-of-spaces-is-refused"),
    ("a name with a letter is refused as blank", BLANK_CALL, "    if True:", "a-name-with-a-letter-and-white-space-is-allowed"),
    ("a name is blank when it holds spaces only", BLANK_CALL, '    if not variant["variant_name"].translate(SPACE_TABLE).strip(" "):',
     "a-variant-name-of-a-tab-is-refused"),
    ("a name is blank when it holds ASCII white space only", BLANK_CALL,
     '    if not variant["variant_name"].translate(NAME_BLANK_TABLE).strip(" \\t\\r\\n"):', "a-variant-name-of-a-no-break-space-is-refused"),
    ("a name is blank when it holds ASCII white space only, ideographic", BLANK_CALL,
     '    if not variant["variant_name"].translate(NAME_BLANK_TABLE).strip(" \\t\\r\\n"):', "a-variant-name-of-an-ideographic-space-is-refused"),
    ("a name is blank when it holds ASCII white space only, next line", BLANK_CALL,
     '    if not variant["variant_name"].translate(NAME_BLANK_TABLE).strip(" \\t\\r\\n"):', "a-variant-name-of-a-next-line-is-refused"),
    ("a name is blank when it holds a space or a tab only", BLANK_CALL,
     '    if not variant["variant_name"].translate(SPACE_TABLE).strip(" \\t"):', "a-variant-name-of-a-line-break-is-refused"),
    ("a zero-width space is no white space in a name", BLANK_CALL, '    if not variant["variant_name"].strip():',
     "a-variant-name-of-a-zero-width-space-is-refused-as-blank-and-as-not-ascii"),
    ("a block comment is not removed", '        elif sql.startswith("/*", i):', "        elif False:",
     "use-in-a-block-comment-is-allowed"),
    ("a block comment does not nest", '                if sql.startswith("/*", i):\n                    depth, i = depth + 1, i + 2',
     '                if False:\n                    depth, i = depth + 1, i + 2', "use-in-a-nested-block-comment-is-allowed"),
    ("quoted text is not removed", "                out.append(sql[i:end] if keep_strings else close * 2)", "                out.append(sql[i:end])",
     "use-in-quoted-text-is-allowed"),
    ("a double-quoted name is not removed", "                out.append(sql[i:end] if keep_strings else close * 2)",
     "                out.append(sql[i:end] if keep_strings or close == '\"' else close * 2)",
     "a-lock-word-in-a-double-quoted-name-is-allowed"),
    ("a double quote opens nothing", QUOTE_OPEN, '        elif sql[i] in "\'[":',
     "a-delete-after-a-double-quoted-name-with-a-quote-inside-is-refused"),
    ("a bracketed name is not removed", '                out.append(sql[i + 1:j].replace("]]", "]") if keep_brackets else "[]")',
     "                out.append(sql[i:end])", "a-lock-word-in-a-bracketed-name-is-allowed"),
    ("a bracketed name ends at the first bracket", "                    if sql.startswith(close * 2, j):",
     '                    if close == "\'" and sql.startswith(close * 2, j):',
     "a-bracketed-name-with-a-closing-bracket-inside-hides-a-word"),
    # The original
    ("the original is never matched", "return normalize(sql) == normalize(original_sql)", "return False",
     "the-original-itself"),
    ("the original is matched exactly", "return normalize(sql) == normalize(original_sql)",
     "return sql == original_sql", "the-original-with-other-white-space"),
    ("letter case counts in the match", 'return " ".join(text.split()).translate(ASCII_FOLD)', 'return " ".join(text.split())',
     "the-original-in-other-case"),
    ("white space inside the text counts in the match", 'return " ".join(text.split()).translate(ASCII_FOLD)',
     "return text.strip().translate(ASCII_FOLD)", "the-original-with-other-white-space"),
    ("white space at the ends counts in the match", 'return " ".join(text.split()).translate(ASCII_FOLD)',
     'return " ".join(text.split(" ")).translate(ASCII_FOLD)', "the-original-with-white-space-at-the-ends"),
    ("the original is matched by its first words", "return normalize(sql) == normalize(original_sql)",
     "return normalize(sql).startswith(normalize(original_sql)[:20])", "a-variant-with-another-literal-is-not-the-original"),
    ("the original is matched as a prefix", "return normalize(sql) == normalize(original_sql)",
     "return normalize(sql).startswith(normalize(original_sql))", "the-original-followed-by-another-statement-is-not-the-original"),
    ("comments count in the match", "    text = _scan(sql, True, True).rstrip()", "    text = sql.rstrip()",
     "a-variant-with-a-comment-in-front-is-the-original"),
    ("brackets count in the match", "    text = _scan(sql, True, True).rstrip()", "    text = _scan(sql, True, False).rstrip()",
     "a-variant-with-brackets-is-the-original"),
    ("quoted text is dropped in the match", "    text = _scan(sql, True, True).rstrip()", "    text = _scan(sql, False, True).rstrip()",
     "a-variant-with-another-string-is-not-the-original"),
    ("a semicolon at the end counts in the match", '    if text.endswith(";"):', "    if False:",
     "a-variant-with-a-semicolon-at-the-end-is-the-original"),
    ("every semicolon at the end is dropped in the match", "        text = text[:-1]", '        text = text.rstrip(";")',
     "a-variant-with-two-semicolons-at-the-end-is-not-the-original"),
    # Empty text
    ("an empty text is judged by length only", EMPTY_TEST, "    if not sql:", "a-text-of-white-space"),
    # Length
    ("the length limit refuses a text at the limit", "too_long = len(sql) > max_chars", "too_long = len(sql) >= max_chars",
     "a-text-at-the-length-limit"),
    ("the length limit is not checked", "too_long = len(sql) > max_chars", "too_long = False", "a-text-one-over-the-length-limit"),
    ("the length is counted in bytes", "too_long = len(sql) > max_chars", 'too_long = len(sql.encode("utf-8")) > max_chars',
     "the-limit-counts-characters-not-bytes"),
    ("the length limit is ignored for the real file", 'limits["max_variant_chars"], seen, step_input.get("parameters"))',
     '10 ** 9, seen, step_input.get("parameters"))', "a-text-over-the-limit-with-the-real-limits-file"),
    # Names
    ("duplicate names are not refused", '    if name_key(variant["variant_name"]) in earlier_names:', "    if False:",
     "two-variants-with-the-same-name"),
    ("a name is compared with its spaces", "return name.strip().translate(ASCII_FOLD)", "return name.translate(ASCII_FOLD)",
     "the-same-name-in-other-case-and-with-spaces"),
    ("a name is compared in its case", "return name.strip().translate(ASCII_FOLD)", "return name.strip()",
     "the-same-name-in-other-case-and-with-spaces"),
    ("every name is new", "return name.strip().translate(ASCII_FOLD)", "return object()", "two-variants-with-the-same-name"),
    ("a refused variant takes its name", "            passed.append(dict(variant))\n            seen.add(name_key(variant[\"variant_name\"]))",
     "            passed.append(dict(variant))\n        seen.add(name_key(variant[\"variant_name\"]))",
     "a-refused-variant-does-not-take-its-name"),
    ("a name is never remembered", "            seen.add(name_key(variant[\"variant_name\"]))", "            pass",
     "two-variants-with-the-same-name"),
    # The reasons
    ("only the first reason of a variant is kept", "        reasons.extend(f\"variant {variant['variant_name']!r}: {p}\" for p in found)",
     "        reasons.extend(f\"variant {variant['variant_name']!r}: {p}\" for p in found[:1])",
     "go-and-use-together-give-two-reasons-in-order"),
    ("a refused variant is dropped without a reason", "        reasons.extend(f\"variant {variant['variant_name']!r}: {p}\" for p in found)",
     "        pass", "none-pass"),
    ("a refused variant passes", "        if not found:\n            passed.append(dict(variant))",
     "        if True:\n            passed.append(dict(variant))", "none-pass"),
    ("a variant that passes is dropped", "        if not found:\n            passed.append(dict(variant))",
     "        if False:\n            passed.append(dict(variant))", "one-good-variant"),
    ("the variants are put in another order", "    return _result(\"ok\", passed, reasons)",
     "    return _result(\"ok\", passed[::-1], reasons)", "three-good-variants"),
    ("continue is always true", '"continue": bool(passed)', '"continue": True', "none-pass"),
    ("continue is false unless every variant passes", '"continue": bool(passed)', '"continue": bool(passed) and not reasons',
     "some-pass"),
    # The schema
    ("a wrong type is not refused", "    if wanted is not None and not _type_ok(value, wanted):", "    if False:",
     "variants-that-are-a-string", RAISES),
    ("a short text is not refused", '    if isinstance(value, str) and len(value) < schema.get("minLength", 0):', "    if False:",
     "an-empty-name"),
    ("a missing field is not refused", "            if key not in value:", "            if False:", "a-missing-why"),
    ("an extra property is not refused", '            elif schema.get("additionalProperties") is False:', "            elif False:",
     "an-extra-property-at-the-top"),
    ("too few variants are not refused", '        if len(value) < schema.get("minItems", 0):', "        if False:", "no-variants"),
    ("too many variants are not refused", '        if len(value) > schema.get("maxItems", len(value)):', "        if False:",
     "four-variants"),
    ("the items are not checked", '        if "items" in schema:\n            for i, sub in enumerate(value):',
     '        if False:\n            for i, sub in enumerate(value):', "an-extra-property-in-a-variant"),
    ("the output is not checked against the schema", '    problems = check_output(result, schema)\n    if problems:',
     '    problems = []\n    if problems:', "four-variants"),
    ("a schema mismatch is an error", '        return _result("ok", reasons=["the output does not match schema.json: " + p for p in problems])',
     '        return _result("error", messages=["the output does not match schema.json: " + p for p in problems])',
     "four-variants"),
    # The step and its output
    ("the status of the runner is not read", '    if step_output.get("status") != "ok":', "    if False:", "the-cli-failed"),
    ("a runner status that is not ok is always error", "return _result(status if status in RUNNER_WORDS else \"error\",",
     'return _result("error",', "the-runner-gave-precondition"),
    ("a runner word that is not a status is passed on", "return _result(status if status in RUNNER_WORDS else \"error\",",
     "return _result(status,", "the-runner-gave-a-word-that-is-not-a-status"),
    ("a runner error with no message has none", "                       messages=messages or [f\"the step gave status {status!r} and no message\"])",
     "                       messages=messages)", "the-runner-gave-error-and-no-message"),
    ("the messages of the runner are dropped", "        messages = list(step_output.get(\"messages\") or [])",
     "        messages = []", "the-cli-failed"),
    ("a result of null is checked as a schema mismatch", '    if result is None:\n        return _result("error"',
     '    if False:\n        return _result("error"', "ok-from-the-runner-with-no-result"),
    ("a runner status of empty is checked as ok", '    if step_output.get("status") != "ok":',
     '    if step_output.get("status") not in ("ok", "empty"):', "the-runner-gave-status-empty-with-a-good-result"),
    ("a runner status of empty is passed on", 'RUNNER_WORDS = ("unavailable", "precondition", "error")',
     'RUNNER_WORDS = ("empty", "unavailable", "precondition", "error")',
     "the-runner-gave-status-empty-with-a-good-result"),
    ("a runner status of not_collected is passed on", 'RUNNER_WORDS = ("unavailable", "precondition", "error")',
     'RUNNER_WORDS = ("unavailable", "not_collected", "precondition", "error")', "the-runner-gave-not-collected"),
    ("a result of null passes when continue is false", '    if result is None:\n        return _result("error"',
     '    if result is None and step_output.get("continue"):\n        return _result("error"',
     "ok-from-the-runner-with-continue-false-and-no-result"),
    ("an output that is not an object is not seen", "    if not isinstance(step_output, dict):", "    if False:",
     "the-runner-output-is-a-list", RAISES),
    ("the limits file is not checked", '    if not load_problems:\n        load_problems = [f"limits.json: {p}" for p in check_limits(limits)] + \\',
     '    if False:\n        load_problems = [f"limits.json: {p}" for p in check_limits(limits)] + \\',
     "a-limits-file-without-the-length-cap", RAISES),
    ("the schema file is not checked", '[f"schema.json: {p}" for p in check_schema(schema)]', "[]",
     "a-schema-that-allows-four-variants"),
    ("the input is not checked", "    problems = check_input(step_input)\n    if problems:\n        return _result(\"precondition\"",
     "    problems = []\n    if problems:\n        return _result(\"precondition\"", "an-empty-input", RAISES),
    ("a bad input is an error", 'return _result("precondition", messages=["the input is not valid: " + p for p in problems])',
     'return _result("error", messages=["the input is not valid: " + p for p in problems])', "an-empty-input"),
    # The input
    ("a blank parameter list passes", 'if "parameters" in doc and (not isinstance(doc["parameters"], str) or not doc["parameters"].strip()):',
     'if "parameters" in doc and not isinstance(doc["parameters"], str):', "a-parameter-list-that-is-blank-or-not-text-0"),
    ("a parameter list that is not text passes", 'if "parameters" in doc and (not isinstance(doc["parameters"], str) or not doc["parameters"].strip()):',
     'if "parameters" in doc and not str(doc["parameters"]).strip():', "a-parameter-list-that-is-blank-or-not-text-2"),
    ("original_sql is not required", 'for key in ("finding_id", "database", "original_sql"):', 'for key in ("finding_id", "database"):',
     "an-empty-input"),
    ("database is not required", 'for key in ("finding_id", "database", "original_sql"):', 'for key in ("finding_id", "original_sql"):',
     "a-database-that-is-a-number"),
    ("finding_id is not required", 'for key in ("finding_id", "database", "original_sql"):', 'for key in ("database", "original_sql"):',
     "an-empty-input"),
    ("a blank input text passes", INPUT_LOOP, INPUT_LOOP.replace(" or not value.strip()", ""), "an-original-of-white-space"),
    ("an input that is not an object passes", '    if not isinstance(doc, dict):\n        return ["input must be an object"]',
     "    if False:\n        return []", "the-input-is-a-list", RAISES),
    ("a fix that is not an object passes", "    if not isinstance(fix, dict):", "    if False:", "a-fix-that-is-text", RAISES),
    ("a fix needs no how_to_test", "        for key in FIX_REQUIRED:", "        for key in FIX_REQUIRED[:2]:",
     "a-fix-with-a-blank-how-to-test"),
    ("a fix needs no what", "        for key in FIX_REQUIRED:", "        for key in FIX_REQUIRED[1:]:",
     "a-fix-with-no-what-and-no-why"),
    ("a blank fix text passes", FIX_LOOP, FIX_LOOP.replace(" or not value.strip()", ""),
     "a-fix-with-a-blank-how-to-test"),
    # The command line
    ("the exit code is always 0", '    return 0 if out["continue"] else 1', "    return 0", "main-no-variant-passes-exits-1"),
    ("the exit code is always 1", '    return 0 if out["continue"] else 1', "    return 1", "main-good-variant-exits-0"),
    ("a crash is not caught", "    except Exception as e:\n        # Only the class name", "    except KeyError as e:\n        # Only the class name",
     "main-a-crash-gives-error-and-the-class-name-only", RAISES),
    ("a crash writes the text of the exception", 'messages=[f"the check crashed: {e.__class__.__name__}"]',
     'messages=[f"the check crashed: {e}"]', "main-a-crash-gives-error-and-the-class-name-only"),
    ("text that is not JSON crashes", "    except ValueError:\n        return _result(\"precondition\", messages=[\"the input is not JSON\"])",
     "    except KeyError:\n        return _result(\"precondition\", messages=[\"the input is not JSON\"])", "main-text-that-is-not-json"),
    ("a document that is not an object is read", '    if not isinstance(doc, dict) or "input" not in doc or "output" not in doc:',
     '    if "input" not in doc or "output" not in doc:', "main-a-string-that-holds-both-words"),
    ("a document with no output key is read", '    if not isinstance(doc, dict) or "input" not in doc or "output" not in doc:',
     '    if not isinstance(doc, dict) or "input" not in doc:', "main-no-output-key"),
    ("a document with no input key is read", '    if not isinstance(doc, dict) or "input" not in doc or "output" not in doc:',
     '    if not isinstance(doc, dict) or "output" not in doc:', "main-no-input-key"),
    # The files
    ("tools are not checked", "    if doc[\"tools\"]:", "    if False:", "tools-that-are-not-empty"),
    ("tools that are a string are read as a list", '    if not isinstance(doc, dict) or not isinstance(doc.get("tools"), list):',
     "    if not isinstance(doc, dict):", "tools-that-are-a-string"),
    ("a file that is not JSON is not reported", '        problems.append(f"{name} cannot be read as JSON: {e}")', "        pass",
     "tools-json-that-is-not-json"),
    ("the limits file is not part of check_all", ', ("limits.json", check_limits)', "", "a-turn-limit-of-3"),
    ("the prompt is not part of check_all", "    problems.extend(check_prompt(text))", "    pass", "no-prompt"),
    ("an empty prompt passes", '    if not isinstance(text, str) or not text.strip():', "    if not isinstance(text, str):", "no-prompt"),
    ("the first phrase of the prompt is not required", "for p in PROMPT_PHRASES if p", "for p in PROMPT_PHRASES[1:] if p",
     "a-prompt-without-same-rows"),
    ("the last phrase of the prompt is not required", "for p in PROMPT_PHRASES if p", "for p in PROMPT_PHRASES[:-1] if p",
     "a-prompt-without-nolock"),
    ("a schema that is not an object passes", '    if not isinstance(schema, dict) or schema.get("type") != "object":',
     "    if False:", "a-schema-that-is-a-list", RAISES),
    ("other properties are allowed at the top", '    if schema.get("additionalProperties") is not False:\n        problems.append("the output',
     '    if False:\n        problems.append("the output', "a-schema-that-allows-other-properties"),
    ("variants need not be required", '    if "variants" not in schema.get("required", []):', "    if False:",
     "a-schema-that-does-not-require-variants"),
    ("variants need not be an array", '    if variants.get("type") != "array":', "    if False:", "variants-that-are-not-an-array"),
    ("variants need no minimum", '    if variants.get("minItems") != 1:', "    if False:", "variants-with-no-minimum"),
    ("variants need no maximum", '    if variants.get("maxItems") != MAX_VARIANTS:', "    if False:", "variants-with-no-maximum"),
    ("a variant may allow other properties", '    if item.get("additionalProperties") is not False:', "    if False:",
     "a-variant-that-allows-other-properties"),
    ("a variant need not require why", 'if key not in item.get("properties", {}) or key not in item.get("required", []):',
     'if key not in item.get("properties", {}):', "a-variant-that-does-not-require-why"),
    ("a variant need not have a sql property", 'if key not in item.get("properties", {}) or key not in item.get("required", []):',
     'if key not in item.get("required", []):', "a-variant-with-no-sql-property", RAISES),
    ("a variant text need not be a string", '        elif item["properties"][key].get("type") != "string" or item["properties"][key].get("minLength") != 1:',
     '        elif item["properties"][key].get("minLength") != 1:', "sql-that-may-be-a-number"),
    ("a variant text need not have a minimum length", '        elif item["properties"][key].get("type") != "string" or item["properties"][key].get("minLength") != 1:',
     '        elif item["properties"][key].get("type") != "string":', "a-name-that-may-be-empty"),
    ("an unsupported keyword is not reported", "    problems.extend(_unsupported_keywords(schema))\n    return problems\n\n\ndef check_limits",
     "    return problems\n\n\ndef check_limits", "an-unsupported-keyword-at-the-top"),
    ("an unsupported keyword in a property is not reported", '    for key, sub in schema.get("properties", {}).items():\n        problems.extend(_unsupported_keywords',
     '    for key, sub in []:\n        problems.extend(_unsupported_keywords', "an-unsupported-keyword-in-the-variants"),
    ("an unsupported keyword in an item is not reported", '    if "items" in schema:\n        problems.extend(_unsupported_keywords',
     '    if False:\n        problems.extend(_unsupported_keywords', "an-unsupported-keyword-in-the-variant-object"),
    ("limits that are not an object pass", '    if not isinstance(limits, dict):\n        return ["limits.json must be an object"]',
     "    if False:\n        return []", "limits-that-are-a-list", RAISES),
    ("a number that is a boolean passes", "        if isinstance(value, bool) or not isinstance(value, (int, float)):",
     "        if not isinstance(value, (int, float)):", "a-turn-limit-of-true"),
    ("a whole number may have a fraction", "        elif whole and not isinstance(value, int):", "        elif False:",
     "a-turn-limit-with-a-fraction"),
    ("a limit has no ceiling", "        elif not 0 < value <= top:", "        elif not 0 < value:", "a-turn-limit-of-3"),
    ("a limit may be 0", "        elif not 0 < value <= top:", "        elif not value <= top:", "a-turn-limit-of-0"),
    ("tool calls may be any number", '    if limits.get("max_tool_calls") != 1 or isinstance(limits.get("max_tool_calls"), bool):',
     '    if False:', "a-tool-call-limit-of-2"),
    ("tool calls may be 0", '    if limits.get("max_tool_calls") != 1 or isinstance(limits.get("max_tool_calls"), bool):',
     '    if limits.get("max_tool_calls") != 0 or isinstance(limits.get("max_tool_calls"), bool):', "a-tool-call-limit-of-0"),
    ("tool calls may be true", '    if limits.get("max_tool_calls") != 1 or isinstance(limits.get("max_tool_calls"), bool):',
     '    if limits.get("max_tool_calls") != 1:', "a-tool-call-limit-of-true"),
    ("the length cap is not a limit", '("max_turns", MAX_TURNS, True), ("max_variant_chars", MAX_VARIANT_CHARS, True)):',
     '("max_turns", MAX_TURNS, True)):', "no-length-cap"),
    ("the turn limit is not a limit", '("max_turns", MAX_TURNS, True), ("max_variant_chars"',
     '("max_variant_chars"', "no-turn-limit"),
    ("the cost limit has no ceiling", "MAX_COST_USD = 0.25", "MAX_COST_USD = 0.5", "a-cost-limit-above-the-ceiling"),
    ("the time limit has no ceiling", "MAX_MINUTES = 5", "MAX_MINUTES = 100", "a-time-limit-above-the-ceiling"),
    ("the length cap has no ceiling", "MAX_VARIANT_CHARS = 50000", "MAX_VARIANT_CHARS = 10 ** 9", "a-length-cap-above-the-ceiling"),
    ("the turn limit may be 3", "MAX_TURNS = 2", "MAX_TURNS = 3", "a-turn-limit-of-3"),
    # Two gaps of the last review of PR 44 (field-1, round 6)
    ("exec_parts keeps the old test: the text holds EXEC", EXEC_PARTS_RETURN, "    return parts if EXEC_WORD.search(text) else []",
     "a-bracketed-sp-executesql-with-a-procedure-first-in-its-quoted-sql-is-refused"),
    ("the EXEC @name rule reads the raw text", VARPROC_CALL, VARPROC_RAW,
     "exec-of-a-variable-with-a-block-comment-before-the-name-is-refused"),
    # A + after double-quoted text (#71, plant P10 of field-2)
    ("a + after double-quoted text is not a join", JOIN_LEFT, """endswith("'")""", "a-plus-after-double-quoted-text-is-a-join"),
    # NEXT VALUE FOR (#71). The plant for each write word above holds its own case.
    ("NEXT VALUE FOR is cut to NEXT", '"BULK", "NEXT VALUE FOR",', '"BULK", "NEXT",', "fetch-next-is-not-next-value-for"),
    ("NEXT VALUE FOR may name another sequence", SEQ_CHECK, SEQ_CHECK.replace("not sequence_names", "False and not sequence_names"),
     "next-value-for-another-sequence-is-refused"),
    ("a sequence is refused when the original does not hold NEXT VALUE FOR too", SEQ_CHECK,
     SEQ_CHECK.replace('"NEXT VALUE FOR" in held and ', ""), "next-value-for-with-a-line-break-and-lower-case-is-refused"),
    ("the sequences of the variant must be all the sequences of the original", SEQ_CHECK,
     SEQ_CHECK.replace("not sequence_names(sql) <= sequence_names(original_sql)", "sequence_names(sql) != sequence_names(original_sql)"),
     "next-value-for-fewer-sequences-than-the-original-is-allowed"),
    ("a sequence is counted for each place that names it", SEQ_ADD,
     SEQ_ADD.replace('name_text(m.group(1) or "")', 'name_text(m.group(1) or "") + str(m.start())'),
     "next-value-for-the-same-sequence-twice-is-allowed"),
    ("a sequence name is compared as it is written", SEQ_ADD, SEQ_ADD.replace('name_text(m.group(1) or "")', '(m.group(1) or "")'),
     "next-value-for-the-same-sequence-in-brackets-and-other-case-is-allowed"),
    ("a sequence is read in the text and not in the quoted parts", SEQ_LEVELS,
     SEQ_LEVELS.replace("exec_levels(sql)", "exec_levels(sql)[:1]"), "next-value-for-another-sequence-in-sp-executesql-is-refused"),
    ("a NEXT VALUE FOR with no name names no sequence", SEQUENCE_DEF, SEQUENCE_DEF.replace(r'r")*)?"', r'r")*)"'),
     "next-value-for-with-no-sequence-name-is-refused"),
    ("a sequence name takes one space in NEXT VALUE FOR", SEQUENCE_DEF,
     SEQUENCE_DEF.replace(r"\bnext\s+value\s+for\b", r"\bnext value for\b"),
     "next-value-for-another-sequence-with-a-line-break-is-refused"),
    # An open transaction (#71)
    ("BEGIN TRAN is not an open transaction", OPEN_TRAN_DEF, OPEN_TRAN_DEF.replace(r"tran(?:saction)?\b", r"transaction\b"),
     "an-open-transaction-by-begin-tran-is-refused"),
    ("BEGIN TRANSACTION is not an open transaction", OPEN_TRAN_DEF, OPEN_TRAN_DEF.replace(r"tran(?:saction)?\b", r"tran\b"),
     "an-open-transaction-by-begin-transaction-is-refused"),
    ("BEGIN DISTRIBUTED TRANSACTION is not an open transaction", OPEN_TRAN_DEF,
     OPEN_TRAN_DEF.replace(r"(?:distributed\s+)?", ""), "an-open-transaction-by-begin-distributed-transaction-is-refused"),
    ("SET IMPLICIT_TRANSACTIONS ON is not an open transaction", OPEN_TRAN_DEF,
     OPEN_TRAN_DEF.replace("(?:implicit_transactions|ansi_defaults)", "(?:ansi_defaults)"),
     "an-open-transaction-by-set-implicit-transactions-on-is-refused"),
    ("BEGIN TRY is an open transaction", OPEN_TRAN_DEF, OPEN_TRAN_DEF.replace(r"tran(?:saction)?\b", r"tr(?:y|an(?:saction)?)\b"),
     "begin-try-is-not-an-open-transaction"),
    ("SET IMPLICIT_TRANSACTIONS OFF is an open transaction", OPEN_TRAN_DEF,
     OPEN_TRAN_DEF.replace(r"(?:\s*,\s*\w+)*\s+on\b", r"(?:\s*,\s*\w+)*\s+(?:on|off)\b"),
     "set-implicit-transactions-off-is-allowed"),
    ("BEGIN takes one white space character", OPEN_TRAN_DEF, OPEN_TRAN_DEF.replace(r"\bbegin\s+", r"\bbegin\s"),
     "an-open-transaction-by-begin-tran-in-lower-case-with-a-comment-is-refused"),
    ("SET IMPLICIT_TRANSACTIONS takes one white space character", OPEN_TRAN_DEF,
     OPEN_TRAN_DEF.replace(r"(?:\s*,\s*\w+)*\s+on\b", r"(?:\s*,\s*\w+)*\son\b"),
     "an-open-transaction-by-set-implicit-transactions-on-with-a-line-break-is-refused"),
    ("SET ANSI_DEFAULTS ON is not an open transaction", OPEN_TRAN_DEF,
     OPEN_TRAN_DEF.replace("(?:implicit_transactions|ansi_defaults)", "(?:implicit_transactions)"),
     "an-open-transaction-by-set-ansi-defaults-on-is-refused"),
    ("a SET list is not read before the option", OPEN_TRAN_DEF, OPEN_TRAN_DEF.replace(r"(?:\w+\s*,\s*)*", ""),
     "an-open-transaction-by-set-implicit-transactions-on-after-another-option-is-refused"),
    ("a SET list is not read after the option", OPEN_TRAN_DEF, OPEN_TRAN_DEF.replace(r"(?:\s*,\s*\w+)*", ""),
     "an-open-transaction-by-set-implicit-transactions-on-before-another-option-is-refused"),
    ("a SET list after the option needs no comma", OPEN_TRAN_DEF, OPEN_TRAN_DEF.replace(r"(?:\s*,\s*\w+)*", r"(?:\s*,?\s*\w+)*"),
     "set-implicit-transactions-off-then-another-set-on-is-allowed"),
    ("SET IMPLICIT_TRANSACTIONS ON needs a ; after it", OPEN_TRAN_DEF,
     OPEN_TRAN_DEF.replace(r"(?:\s*,\s*\w+)*\s+on\b", r"(?:\s*,\s*\w+)*\s+on\s*;"),
     "an-open-transaction-by-set-implicit-transactions-on-with-no-semicolon-is-refused"),
    ("an open transaction is matched in lower case only", OPEN_TRAN_DEF, OPEN_TRAN_DEF.replace("re.IGNORECASE", "0"),
     "an-open-transaction-by-begin-tran-is-refused"),
    ("an open transaction of the original is allowed", OPEN_CALL,
     "    if not too_long and OPEN_TRANSACTION.search(expanded(sql)) and not OPEN_TRANSACTION.search(expanded(original_sql)):",
     "an-open-transaction-that-the-original-holds-is-refused"),
    ("an open transaction is not read in the quoted SQL", OPEN_CALL, "    if not too_long and OPEN_TRANSACTION.search(clean(sql)):",
     "an-open-transaction-in-the-quoted-sql-of-sp-executesql-is-refused"),
    # TABLOCK on a load into a #temp table (#62)
    ("TABLOCK is refused on a load into a #temp table", LOCKS_LINE, "    locks, held_locks = text, original",
     "tablock-on-a-load-into-a-temp-table-is-allowed"),
    ("TABLOCK on a load of the original is held", LOCKS_LINE, "    locks, held_locks = lock_text(text), original",
     "tablock-on-a-load-of-the-original-does-not-excuse-a-select"),
    ("TABLOCK is matched in capitals only", TEMP_LOAD_LINE, TEMP_LOAD_LINE.replace(", re.IGNORECASE)", ")"),
     "tablock-on-a-load-into-a-temp-table-is-allowed"),
    ("TABLOCK needs INTO on the load", TEMP_LOAD_LINE, TEMP_LOAD_LINE.replace(r"(?:into\s+)?", r"into\s+"),
     "tablock-on-a-load-with-no-into-is-allowed"),
    ("TABLOCK takes no space inside the hint", TEMP_LOAD_LINE, TEMP_LOAD_LINE.replace(r"\s*\(\s*tablock\s*\)", r"\(tablock\)"),
     "tablock-with-comments-and-line-breaks-is-allowed"),
    ("TABLOCK may have a second hint after it", TEMP_LOAD_LINE, TEMP_LOAD_LINE.replace(r"tablock\s*\)", r"tablock\b[^)]*\)"),
     "tablock-with-a-second-hint-on-a-load-is-refused"),
    ("TABLOCK may have a hint before it", TEMP_LOAD_LINE, TEMP_LOAD_LINE.replace(r"\(\s*tablock\s*\)", r"\([^)]*\btablock\s*\)"),
     "tablock-after-another-hint-on-a-load-is-refused"),
    ("TABLOCK is allowed on a load into a global temp table", TEMP_LOAD_LINE,
     TEMP_LOAD_LINE.replace('" + TEMP_NAME + r"', r'#[\w$#@]*'), "tablock-on-a-load-into-a-global-temp-table-is-refused"),
    ("TABLOCK is allowed on a load into a plain name", TEMP_LOAD_LINE,
     TEMP_LOAD_LINE.replace('" + TEMP_NAME + r"', r'[\w.#]+'), "tablock-on-a-load-into-a-plain-name-is-refused"),
    ("TABLOCK is allowed on a load into a bracketed name", TEMP_LOAD_LINE,
     TEMP_LOAD_LINE.replace('" + TEMP_NAME + r"', r'\S+'), "tablock-on-a-load-into-a-bracketed-name-is-refused"),
    ("TABLOCK is allowed on any table", TEMP_LOAD_LINE,
     TEMP_LOAD_LINE.replace('r"(\\binsert\\s+(?:into\\s+)?" + TEMP_NAME + r")', r'r"(\b[\w.#]+(?:\s+as\s+\w+)?)'),
     "tablock-on-the-select-of-a-load-is-refused"),
    ("TABLOCK is allowed on an update", TEMP_LOAD_LINE, TEMP_LOAD_LINE.replace(r"\binsert\s+", r"\b(?:insert|update)\s+"),
     "tablock-on-an-update-of-a-temp-table-is-refused"),
    # field-2 review of PR 90 (plants F2-1, F2-3, F2-4, F2-6, F2-9 and F2-10)
    ("F2-1: the hint of the load may stand anywhere later in the INSERT", TEMP_LOAD_LINE, TEMP_LOAD_LINE.replace(r'r")\s+with', r'r")[^;]*?\bwith'),
     "tablock-on-the-select-of-a-load-with-no-hint-on-the-target-is-refused"),
    ("F2-3: TABLOCKX on a load into a #temp table passes", TEMP_LOAD_LINE, TEMP_LOAD_LINE.replace(r"tablock\s*\)", r"tablockx?\s*\)"),
     "tablockx-on-a-load-into-a-temp-table-is-refused"),
    ("F2-4: BEGIN DISTRIBUTED needs TRANSACTION", OPEN_TRAN_DEF,
     OPEN_TRAN_DEF.replace(r"(?:distributed\s+)?tran(?:saction)?", r"(?:distributed\s+transaction|tran(?:saction)?)"),
     "an-open-transaction-by-begin-distributed-tran-is-refused"),
    ("F2-6: CREATE INDEX takes any word before INDEX", CREATE_INDEX_DEF,
     CREATE_INDEX_DEF.replace(r"(?:(?:clustered|nonclustered)\s+)?index", r"(?:\w+\s+)?index"),
     "create-columnstore-index-with-no-clustered-word-is-refused"),
    ("F2-9: a later SET IMPLICIT_TRANSACTIONS OFF excuses an earlier ON", OPEN_CALL,
     '    if not too_long and OPEN_TRANSACTION.search(expanded(sql)) and not re.search(r"implicit_transactions\\s+off", expanded(sql), re.IGNORECASE):',
     "set-implicit-transactions-on-then-off-is-refused"),
    ("F2-10: BEGIN TRAN is matched only at the start of a line", OPEN_TRAN_DEF,
     OPEN_TRAN_DEF.replace(r"\bbegin\s+", r"(?:^|\n)[ \t]*begin\s+"), "an-open-transaction-after-another-statement-on-its-line-is-refused"),
    # CREATE INDEX on a #temp table that the variant made (#62)
    ("CREATE INDEX is never allowed", '(word == "CREATE" and index_on_a_made_temp_table(text, m))',
     '(word == "CREATE" and False)', "create-index-on-a-table-made-by-create-table-is-allowed"),
    ("CREATE INDEX does not need the table to be made", MADE_CHECK, "    return True", "create-index-on-a-plain-name-is-refused"),
    ("CREATE INDEX may come before the table is made", MADE_CHECK, MADE_CHECK.replace(" and stop <= create.start()", ""),
     "create-index-before-the-table-is-made-is-refused"),
    ("an INSERT INTO makes a table", MADE_CHECK, MADE_CHECK.replace("not loads and ", ""),
     "create-index-on-a-table-that-only-an-insert-names-is-refused"),
    ("a table made by CREATE TABLE is not made", TEMP_MAKE_LINE, TEMP_MAKE_LINE.replace(r"create\s+table|", ""),
     "create-index-on-a-table-made-by-create-table-is-allowed"),
    ("a table made by SELECT INTO is not made", TEMP_MAKE_LINE, TEMP_MAKE_LINE.replace("(?P<into>into)", "(?P<into>into(?!))"),
     "create-index-on-a-table-made-by-select-into-is-allowed"),
    ("an OUTPUT INTO makes a table", TEMP_MAKE_LINE, TEMP_MAKE_LINE.replace("(?P<output>output)", "(?P<output>output(?!))"),
     "create-index-on-a-table-that-only-an-output-into-loads-is-refused"),
    # #119, field-2 finding 2: the OUTPUT word that makes an INTO a load ends at a ; and at that INTO.
    ("a ; does not end an OUTPUT clause", MADE_OUTPUT_END, "            pass",
     "create-index-on-a-table-made-by-select-into-after-an-output-clause-with-no-into-is-allowed"),
    ("an INTO that loads does not end an OUTPUT clause", MADE_OUTPUT_CLEAR, "            output = output",
     "create-index-on-a-table-made-by-select-into-after-an-output-into-with-no-semicolon-is-allowed"),
    ("a CREATE TABLE after an OUTPUT word is a load", MADE_FOUND, MADE_FOUND.replace("(into and output)", "output"),
     "create-index-on-a-table-made-by-create-table-after-an-output-clause-is-allowed"),
    ("582: the name of the index table is folded", "    name = index.group(1)\n", "    name = index.group(1).translate(ASCII_FOLD)\n",
     "an-index-on-a-temp-table-in-capitals-is-not-on-the-made-table"),
    ("582: the name of the made table is folded", MADE_FOUND, MADE_FOUND.replace('m.group("name")))', 'm.group("name").translate(ASCII_FOLD)))'),
     "582-an-index-on-a-made-table-in-other-letter-case-is-refused"),
    ("a global temp table is a #temp table that the variant made", 'TEMP_NAME = r"#(?!#)[\\w$#@]*"',
     'TEMP_NAME = r"#[\\w$#@]*"', "create-index-on-a-global-temp-table-is-refused"),
    ("CREATE INDEX has no UNIQUE", CREATE_INDEX_DEF, CREATE_INDEX_DEF.replace(r"(?:unique\s+)?", ""),
     "create-unique-clustered-index-is-allowed"),
    ("CREATE INDEX has no CLUSTERED", CREATE_INDEX_DEF, CREATE_INDEX_DEF.replace(r"(?:clustered|nonclustered)", r"(?:nonclustered)"),
     "create-unique-clustered-index-is-allowed"),
    ("CREATE INDEX has no NONCLUSTERED", CREATE_INDEX_DEF, CREATE_INDEX_DEF.replace(r"(?:clustered|nonclustered)", r"(?:clustered)"),
     "create-nonclustered-index-in-lower-case-with-no-space-and-no-semicolon-is-allowed"),
    ("CREATE INDEX needs a space before the key list", CREATE_INDEX_DEF,
     CREATE_INDEX_DEF.replace(r"\s*\([^()]+\)", r"\s+\([^()]+\)"),
     "create-nonclustered-index-in-lower-case-with-no-space-and-no-semicolon-is-allowed"),
    ("the key list of CREATE INDEX may hold a WITH option", CREATE_INDEX_DEF,
     CREATE_INDEX_DEF.replace(r"\([^()]+\)", r"\([^;]+\)"), "create-index-with-an-option-is-refused"),
    ("CREATE INDEX may have a WITH option after the key list", INDEX_NEXT_DEF, INDEX_NEXT_DEF.replace("(?:with|", "(?:"),
     "create-index-with-an-option-is-refused"),
    ("CREATE INDEX may have ON after the key list", INDEX_NEXT_DEF, INDEX_NEXT_DEF.replace("|on|", "|"),
     "create-index-with-a-filegroup-is-refused"),
    ("CREATE INDEX may have FILESTREAM_ON after the key list", INDEX_NEXT_DEF, INDEX_NEXT_DEF.replace("|filestream_on", ""),
     "create-index-with-filestream-on-is-refused"),
    ("CREATE INDEX may have a second INCLUDE list", INDEX_NEXT_DEF, INDEX_NEXT_DEF.replace("|include|", "|"),
     "create-index-with-two-include-lists-is-refused"),
    ("CREATE INDEX may not have an INCLUDE list", INDEX_INCLUDE_DEF, INDEX_INCLUDE_DEF.replace("include", "includes"),
     "create-index-with-an-include-list-is-allowed"),
    ("an INCLUDE list may hold an option behind it", INDEX_INCLUDE_DEF, INDEX_INCLUDE_DEF.replace(r"\([^()]+\)", r"\([^;]+\)"),
     "create-index-with-an-option-hidden-behind-an-include-list-is-refused"),
    ("CREATE INDEX may not have a filter", INDEX_FILTER_DEF, INDEX_FILTER_DEF.replace("where", "wherex"),
     "create-index-with-a-filter-is-allowed"),
    ("a filter is read to its first word only", INDEX_FILTER_DEF, INDEX_FILTER_DEF.replace("[^;]*", "[^;]*?"),
     "create-index-with-a-filter-and-an-option-is-refused"),
    ("a filter is not read for an option", '    if INDEX_OPTION.search(where.group(0)):', "    if False:",
     "create-index-with-a-filter-and-an-option-is-refused"),
    ("a filter may have WITH", INDEX_OPTION_DEF, INDEX_OPTION_DEF.replace("(?:with|", "(?:"),
     "create-index-with-a-filter-and-an-option-is-refused"),
    ("a filter may have ON", INDEX_OPTION_DEF, INDEX_OPTION_DEF.replace("|on|", "|"),
     "create-index-with-a-filter-and-a-filegroup-is-refused"),
    ("a filter may have FILESTREAM_ON", INDEX_OPTION_DEF, INDEX_OPTION_DEF.replace("|filestream_on", ""),
     "create-index-with-a-filter-and-filestream-on-is-refused"),
    ("a made table matches the start of an index name", MADE_CHECK,
     MADE_CHECK.replace("made == name", "made.startswith(name)"),
     "create-index-on-a-name-that-the-made-name-only-starts-with-is-refused"),
    ("a name with a dot after the hash is a #temp table", 'TEMP_NAME = r"#(?!#)[\\w$#@]*"', 'TEMP_NAME = r"#(?!#)[\\w$#@.]*"',
     "tablock-on-a-load-into-a-name-with-a-dot-after-the-hash-is-refused"),
    ("CREATE COLUMNSTORE INDEX is allowed", CREATE_INDEX_DEF,
     CREATE_INDEX_DEF.replace(r"index\s+(?:[\w$#@]+", r"(?:columnstore\s+)?index\s+(?:[\w$#@]+"),
     "create-columnstore-index-is-refused"),
    # #119, field-2 finding 4: the plants of field-2's review of PR 90 whose cases were missing (N1 to N4, N6, N7, N9), and
    # N5 and N8, which an earlier case caught.
    ("N1: a SET list holds at most one option before IMPLICIT_TRANSACTIONS", OPEN_TRAN_DEF,
     OPEN_TRAN_DEF.replace(r"(?:\w+\s*,\s*)*", r"(?:\w+\s*,\s*)?"),
     "an-open-transaction-by-set-implicit-transactions-on-in-the-middle-of-a-long-list-is-refused"),
    ("N2: a SET list holds at most one option after IMPLICIT_TRANSACTIONS", OPEN_TRAN_DEF,
     OPEN_TRAN_DEF.replace(r"(?:\s*,\s*\w+)*", r"(?:\s*,\s*\w+)?"),
     "an-open-transaction-by-set-implicit-transactions-on-in-the-middle-of-a-long-list-is-refused"),
    ("N3: SET takes one white space character before its list", OPEN_TRAN_DEF, OPEN_TRAN_DEF.replace(r"\bset\s+", r"\bset\s"),
     "an-open-transaction-by-a-set-list-with-comments-between-the-words-is-refused"),
    ("N4: an option of a SET list takes no white space before its comma", OPEN_TRAN_DEF,
     OPEN_TRAN_DEF.replace(r"(?:\w+\s*,\s*)*", r"(?:\w+,\s*)*"),
     "an-open-transaction-by-a-set-list-with-comments-between-the-words-is-refused"),
    ("N5: a sequence name is its first piece only", SEQUENCE_DEF, SEQUENCE_DEF.replace(r'r")*)?"', r'r"){0})?"'),
     "next-value-for-another-sequence-is-refused"),
    ("N6: NEXT VALUE FOR needs white space before the sequence name", SEQUENCE_DEF,
     SEQUENCE_DEF.replace(r"for\b\s*(", r"for\b\s+("), "next-value-for-another-sequence-with-no-space-before-the-name-is-refused"),
    ("N7: the filter of CREATE INDEX stops at the end of its line", INDEX_FILTER_DEF, INDEX_FILTER_DEF.replace("[^;]*", "[^;\\n]*"),
     "create-index-with-a-filter-on-two-lines-and-an-option-is-refused"),
    ("N8: the option words of CREATE INDEX are matched in lower case only", INDEX_OPTION_DEF,
     INDEX_OPTION_DEF.replace("re.IGNORECASE", "0"), "create-index-with-a-filter-and-an-option-is-refused"),
    ("N9: a comma ends an OUTPUT clause", TEMP_MAKE_LINE, TEMP_MAKE_LINE.replace("(?P<end>;)", "(?P<end>[;,])"),
     "create-index-on-a-table-that-an-output-list-of-two-columns-loads-is-refused"),
    # #119, field-2 finding 3: the pieces of a sequence name hold $, # and @.
    ("a sequence name piece takes no $", SEQUENCE_PIECE_LINE, SEQUENCE_PIECE_LINE.replace("[\\w$#@", "[\\w#@"),
     "next-value-for-a-longer-sequence-name-with-a-dollar-is-refused"),
    ("a sequence name piece takes no #", SEQUENCE_PIECE_LINE, SEQUENCE_PIECE_LINE.replace("[\\w$#@", "[\\w$@"),
     "next-value-for-a-longer-sequence-name-with-a-hash-is-refused"),
    ("a sequence name piece takes no @", SEQUENCE_PIECE_LINE, SEQUENCE_PIECE_LINE.replace("[\\w$#@", "[\\w$#"),
     "next-value-for-a-longer-sequence-name-with-an-at-sign-is-refused"),
    # #119, field-2 finding 1: a space stands where a number ends.
    ("a number is not read", NUMBER_IF, "            if False:", "a-use-right-after-a-number-is-refused"),
    ("no space stands where a number ends", NUMBER_TAIL, NUMBER_TAIL.replace('tail = " " if', 'tail = "" if'),
     "a-waitfor-right-after-a-number-is-refused"),
    ("the space where a number ends is left out of the cleaned text", NUMBER_OUT, "                out.append(number.group(0))",
     "a-set-implicit-transactions-on-right-after-a-number-is-refused"),
    ("the space where a number ends is left out of the shape text", NUMBER_SHAPE, "                shape += number.group(0)",
     "a-use-after-a-number-in-the-arguments-of-a-call-ends-the-arguments"),
    ("a number is one digit", NUMBER_LINE, NUMBER_LINE.replace(r"(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:e", r"(?:[0-9]|\.[0-9]+)(?:e"),
     "a-begin-tran-right-after-a-number-is-refused"),
    ("a zero does not start a number", NUMBER_START, NUMBER_START.replace('"0123456789."', '"123456789."'),
     "a-create-index-filter-with-an-option-right-after-a-number-is-refused"),
    ("an exponent is not part of a number", NUMBER_LINE, NUMBER_LINE.replace("(?:e[-+]?[0-9]*)?", ""),
     "a-use-right-after-a-number-with-an-exponent-is-refused"),
    # #134 finding 1 and #136 item 5: an exponent with no digits is part of a number.
    ("the exponent takes no sign", NUMBER_LINE,
     NUMBER_LINE.replace("(?:e[-+]?[0-9]*)?", "(?:e[0-9]*)?"), "a-use-after-a-bare-e-and-two-minus-signs-on-one-line-is-refused"),
    ("the sign of an exponent is never the first - of --", NUMBER_LINE,
     NUMBER_LINE.replace("(?:e[-+]?[0-9]*)?", "(?:e(?:[-+](?!-))?[0-9]*)?"),
     "a-quote-after-a-bare-e-and-two-minus-signs-opens-quoted-text"),
    ("an exponent needs a digit", NUMBER_LINE, NUMBER_LINE.replace("(?:e[-+]?[0-9]*)?", "(?:e[-+]?[0-9]+)?"),
     "a-use-right-after-one-e-is-refused"),
    ("M8: an exponent has one digit", NUMBER_LINE, NUMBER_LINE.replace("(?:e[-+]?[0-9]*)?", "(?:e[-+]?[0-9]?)?"),
     "a-use-right-after-a-number-with-a-two-digit-exponent-is-refused"),
    ("M9: one digit after the decimal point", NUMBER_LINE,
     NUMBER_LINE.replace(r"(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:e", r"(?:[0-9]+\.?[0-9]?|\.[0-9]+)(?:e"),
     "a-use-right-after-a-number-with-two-decimals-is-refused"),
    ("M3: a digit after a digit starts a number", NUMBER_LINE, NUMBER_LINE.replace(r"(?<![\w$#@])", r"(?<![^\W\d]|[$#@])"),
     "a-word-after-two-digits-inside-a-name-is-allowed"),
    ("M4: a digit after a letter that is not ASCII starts a number", NUMBER_LINE,
     NUMBER_LINE.replace(r"(?<![\w$#@])", r"(?<![A-Za-z0-9_$#@])"), "a-word-after-a-digit-after-a-non-ascii-letter-is-allowed"),
    ("field-1 plant 36: 0x needs a hex digit", NUMBER_LINE, NUMBER_LINE.replace("0x[0-9a-f]*|", "0x[0-9a-f]+|"),
     "a-use-right-after-an-empty-hex-is-refused"),
    ("M6: the first piece of a sequence name takes no $", SEQUENCE_DEF,
     SEQUENCE_DEF.replace('(" + SEQUENCE_PIECE + r"(?:', '(" + NAME_PIECE + r"(?:'),
     "next-value-for-a-longer-one-part-sequence-name-with-a-dollar-is-refused"),
    ("M7: a line break ends an OUTPUT clause", TEMP_MAKE_LINE, TEMP_MAKE_LINE.replace("(?P<end>;)", "(?P<end>[;\\n])"),
     "create-index-on-a-table-that-an-output-into-on-the-next-line-loads-is-refused"),
    ("a hex number is not read", NUMBER_LINE, NUMBER_LINE.replace("0x[0-9a-f]*|", ""), "a-use-right-after-a-hex-number-is-refused"),
    ("a money number is not read", "                number = MONEY_NUMBER.match(sql, i)", "                number = None",
     "a-begin-tran-right-after-a-money-number-is-refused"),
    ("a number is read in lower case only", NUMBER_LINE, NUMBER_LINE.replace("re.IGNORECASE", "0"),
     "a-use-right-after-an-upper-case-hex-number-is-refused"),
    ("a digit after a letter or _ starts a number", NUMBER_LINE, NUMBER_LINE.replace(r"(?<![\w$#@])", r"(?<![$#@])"),
     "a-word-after-a-digit-inside-a-name-is-allowed"),
    ("a digit after a $ starts a number", NUMBER_LINE, NUMBER_LINE.replace(r"(?<![\w$#@])", r"(?<![\w#@])"),
     "a-word-after-a-digit-inside-a-name-after-a-dollar-is-allowed"),
    ("a digit after a # starts a number", NUMBER_LINE, NUMBER_LINE.replace(r"(?<![\w$#@])", r"(?<![\w$@])"),
     "a-word-after-a-digit-inside-a-name-after-a-hash-is-allowed"),
    ("a digit after an @ starts a number", NUMBER_LINE, NUMBER_LINE.replace(r"(?<![\w$#@])", r"(?<![\w$#])"),
     "a-word-after-a-digit-inside-a-name-after-an-at-sign-is-allowed"),
    # #170 (field-1 review of PR 186, round 2, finding 3, plants F10 and F12): the end of a first name that is read on moves, and
    # the name is marked as cut off again when it ends at the end of the text. A slash or a percent sign between brackets is read
    # by the first name and not by CALL_ARGUMENTS.
    *[(f"F10: the end of a first name that is read on does not move ({case})", FIRST_READ_ON,
       FIRST_READ_ON.replace("(name, match.end(),", "(name, first[1],"), case)
      for case in ("a-first-name-read-on-over-a-slash-between-brackets-keeps-its-reasons",
                   "a-first-name-read-on-over-a-percent-sign-between-brackets-keeps-its-reasons")],
    *[(f"F12: a first name that is read on is not marked as cut off again ({case})", FIRST_READ_ON,
       FIRST_READ_ON.replace("match.end() == len(shape),", "False,"), case)
      for case in ("a-first-name-read-on-over-a-slash-between-brackets-keeps-its-reasons",
                   "a-first-name-read-on-over-a-percent-sign-between-brackets-keeps-its-reasons")],
    # #170 (field-1 review of PR 186, round 2, finding 4, and field-2's N7): a slice of the pieces is a read of each piece that it
    # covers. F8 joins a copy of every piece for each name, N7 reads the pieces through a reversed copy.
    ("F8: each name reads every piece for a dot through a slice", DOT_BODY, DOT_BODY_F8,
     "many-empty-double-quoted-names-are-read-in-step-with-the-text"),
    ("N7: each name reads back through a reversed copy of the pieces for a dot", DOT_BODY,
     DOT_BODY_MAIN.replace("reversed(pieces)", "pieces[::-1]"), "many-empty-double-quoted-names-are-read-in-step-with-the-text"),
    # #170 (field-2 review of PR 186, round 2, finding 2): the dot after a name is read right after it, the start of a first name
    # that runs on is kept as long as at first, and AS is read back over any white space.
    ("N5: the dot after a bracketed name is searched for anywhere after it", BRACKET_DOT, BRACKET_DOT_SEARCH,
     "a-one-word-bracketed-text-with-a-dot-later-in-the-text-is-refused"),
    ("N5b: the dot after a double-quoted name is searched for anywhere after it", DOTTED,
     DOTTED.replace("DOT_AFTER.match(", "DOT_AFTER.search("), "a-double-quoted-text-with-a-dot-later-in-the-text-is-refused"),
    ("B3: the start of a first name is kept one character short as it runs on", FIRST_KEPT_SHORT,
     FIRST_KEPT_SHORT.replace("[:FIRST_NAME_CAP + 1]", "[:FIRST_NAME_CAP]"),
     "a-first-name-that-runs-on-past-the-longest-statement-word-is-a-name"),
    ("N4: AS is read back over spaces only", AFTER_AS_SPACE, '    while end and shape[end - 1] == " ":',
     "a-bracketed-alias-after-as-and-a-line-break-next-to-the-call-is-allowed"),
    # #187 (field-1 review of PR 186, round 3, finding 4 and plant G4): SEND and RECEIVE are not reserved, so they do not end a
    # call, and SET ends it.
    *[(f"SEND and RECEIVE end a call as the reserved words of FIRST_WORDS do ({case})", WORD_ARG,
       WORD_ARG.replace("CALL_ENDING_WORDS", "FIRST_WORDS"), case)
      for case in ("a-bracketed-text-after-send-in-a-call-is-read-as-text",
                   "a-bracketed-text-after-receive-in-a-call-is-read-as-text",
                   "a-bracketed-text-after-send-and-a-parameter-name-is-read-as-text")],
    ("G4: SET is a bare word argument", WORD_ARG,
     WORD_ARG.replace("CALL_ENDING_WORDS", 'tuple(w for w in CALL_ENDING_WORDS if w != "SET")'),
     "a-set-on-the-line-after-a-call-is-no-argument-of-the-call"),
    # #196 (field-1 review of PR 186, round 4, plants S4 to S6): DECLARE, USE and MERGE end a call.
    *[(f"{word} is a bare word argument", WORD_ARG,
       WORD_ARG.replace("CALL_ENDING_WORDS", f'tuple(w for w in CALL_ENDING_WORDS if w != "{word}")'),
       f"a-{word.lower()}-on-the-line-after-a-call-is-no-argument-of-the-call")
      for word in ("DECLARE", "USE", "MERGE")],
    # #196 (field-1 review of PR 186, round 4, plants N9 to N11): the first piece grows only while it runs to the end of the text.
    ("the first piece grows after a dot too", FIRST_GROW, "            if len(name) <= FIRST_NAME_CAP:",
     "a-select-and-a-number-with-a-leading-point-and-two-bracketed-names-is-no-call"),
    ("the first piece grows when it runs to the end now, whatever the read before found", FIRST_READ_ON,
     FIRST_READ_ON.replace("first[3] and match.end(1)", "match.end(1)"),
     "a-select-and-a-number-with-a-leading-point-and-two-bracketed-names-is-no-call"),
    ("at the first read the first piece grows when the whole name runs to the end", FIRST_KEPT,
     FIRST_KEPT.replace("match.end(1) == len(shape))", "match.end() == len(shape))"),
     "a-select-and-a-number-with-a-leading-point-and-two-bracketed-names-is-no-call"),
    # #198 (field-2 review of PR 186, findings 1 to 4): the ASCII test of each line that reads a statement word, the rest of a
    # cut-off first name, and a line break at a dot of a call name.
    *[(f"a word with a letter outside ASCII ends a call as a statement word does ({case})", WORD_ARG,
       WORD_ARG.replace("word.group(0).isascii() and ", ""), case)
      for case in ("a-bracketed-text-after-a-bare-word-with-a-long-s-is-read-as-text",
                   "a-bracketed-text-after-a-bare-word-with-a-dotless-i-is-read-as-text")],
    ("a first word with a letter outside ASCII is a statement word", FIRST_WORD_TEST, FIRST_WORD_TEST.replace(" and token.isascii()", ""),
     "a-first-word-with-a-dotless-i-is-a-name"),
    ("a first word with a letter outside ASCII ends the bare call", BARE_FIRST_WORD, BARE_FIRST_WORD.replace("first[0].isascii() and ", ""),
     "a-bracketed-text-after-a-first-word-with-a-long-s-is-read-as-text"),
    ("a first word with a letter outside ASCII does not run its quoted parts", RUNS_FIRST,
     RUNS_FIRST.replace("not (first.group(1).isascii() and first.group(1).upper() in FIRST_WORDS)", "first.group(1).upper() not in FIRST_WORDS"),
     "a-quoted-text-after-a-first-word-with-a-dotless-i-is-read-as-sql"),
    ("a first word with a letter outside ASCII is the first word of the original", NAME_DOTS,
     NAME_DOTS.replace(".translate(ASCII_FOLD)", ".casefold()"),
     "a-first-word-with-a-long-s-that-reads-as-the-first-word-of-the-original-is-a-name"),
    # #198 (field-1 review of PR 201, finding 1): the matched text of a phrase, of HINT after USE and of the words of a write
    # exception is ASCII, and the patterns keep \b and \s of Unicode. The test of the first word alone, which these replace,
    # could no longer fail a case.
    ("the matched text of a phrase is not tested for ASCII", PHRASE_TEST, PHRASE_TEST.replace(" and m.group(0).isascii()", ""),
     "a-bracketed-text-after-disable-and-a-word-with-a-dotless-i-is-read-as-text"),
    ("the phrase guard of a bare call does not test the phrase for ASCII", PHRASE_RETURN,
     '    return any(p.match(head + " " + word) for p in PHRASE_STARTS)',
     "a-bracketed-text-after-enable-and-a-word-with-a-dotted-capital-i-is-read-as-text"),
    ("the phrase test of the first name does not test the phrase for ASCII", FIRST_PHRASE_CALL,
     "    if any(p.match(names) for p in PHRASE_STARTS):", "disable-first-and-a-word-with-a-dotless-i-is-no-phrase"),
    ("the phrase patterns are read with re.ASCII", PHRASE_STARTS_LINE,
     PHRASE_STARTS_LINE.replace("re.IGNORECASE)", "re.IGNORECASE | re.ASCII)"),
     "a-bracketed-text-after-disable-and-trigger-with-a-letter-outside-ascii-after-it-is-read-as-text"),
    ("the hint word after USE is not tested for ASCII", USE_CALL, USE_CALL.replace(" or not m.group(1).isascii()", ""),
     "use-and-hint-with-a-dotless-i-is-refused"),
    ("USE is read with re.ASCII", USE_WORD, USE_WORD.replace("re.IGNORECASE)", "re.IGNORECASE | re.ASCII)"),
     "use-and-a-name-of-hint-and-a-letter-outside-ascii-is-refused"),
    *[(f"the words of a write exception are not tested for ASCII ({case})", EXEMPT_ASCII, "    if False:", case)
      for case in ("merge-and-join-with-a-dotless-i-is-a-merge-into-a-table",
                   "insert-and-into-with-a-dotless-i-is-no-load-of-a-temp-table",
                   "drop-table-and-if-with-a-dotless-i-is-no-drop-of-a-temp-table")],
    # #198 (field-1 review of PR 201, finding 2): each ASCII test reads the whole word, not its first letter.
    ("the bare word test reads the first letter only", WORD_ARG, WORD_ARG.replace("word.group(0).isascii()", "word.group(0)[0].isascii()"),
     "a-bracketed-text-after-a-bare-word-with-a-dotless-i-after-its-first-letter-is-read-as-text"),
    ("the bare call test reads the first letter only", BARE_FIRST_WORD, BARE_FIRST_WORD.replace("first[0].isascii()", "first[0][0].isascii()"),
     "a-bracketed-text-after-a-first-word-with-a-dotless-i-after-its-first-letter-is-read-as-text"),
    ("the test of the quoted parts reads the first letter only", RUNS_FIRST,
     RUNS_FIRST.replace("first.group(1).isascii()", "first.group(1)[0].isascii()"),
     "a-quoted-text-after-a-first-word-with-a-dotless-i-after-its-first-letter-is-read-as-sql"),
    ("the first word test reads the first letter only", FIRST_WORD_TEST, FIRST_WORD_TEST.replace("token.isascii()", "token[0].isascii()"),
     "a-first-word-with-a-dotless-i-after-its-first-letter-is-a-name"),
    ("a first word with a letter outside ASCII after its first letter is the first word of the original", NAME_DOTS,
     NAME_DOTS.replace(".translate(ASCII_FOLD)", ".casefold()"),
     "a-first-word-with-a-long-s-after-its-first-letter-that-reads-as-the-first-word-of-the-original-is-a-name"),
    # #209 (field-1 review of PR 201, round 2, Lows 1 to 3): H3, W3 and W4 of the review.
    ("H3: only the first USE is read for its hint word", USE_CALL,
     "return any(m.group(1) is None or not m.group(1).isascii() for m in [USE_WORD.search(expanded(sql))] if m)",
     "use-hint-and-then-use-and-hint-with-a-dotless-i-is-refused"),
    ("W3: only the first word of a write exception is tested for ASCII", EXEMPT_ASCII,
     EXEMPT_ASCII.replace("g.isascii()", "g.split()[0].isascii()"), "drop-table-and-exists-with-a-long-s-inside-is-no-drop-of-a-temp-table"),
    ("W4: the last letter of a write exception is not tested for ASCII", EXEMPT_ASCII, EXEMPT_ASCII.replace("g.isascii()", "g[:-1].isascii()"),
     "drop-table-and-exists-with-a-long-s-as-the-last-letter-is-no-drop-of-a-temp-table"),
    # #209, item 1: U+200B is white space where the check reads white space, and a format character is refused.
    *[(f"U+200B is no white space in the cleaned text ({case})", SPACE_CHAR, "                char = sql[i]", case)
      for case in ("a-bracketed-text-after-a-space-and-a-zero-width-space-is-read-as-text",
                   "a-bracketed-text-after-a-zero-width-space-with-no-space-is-read-as-text")],
    ("a text of U+200B only is not empty", EMPTY_TEST, "    if not sql.strip():", "a-text-of-a-zero-width-space-only-is-empty"),
    ("a dot after a double-quoted name takes no U+200B before it", DOT_AFTER_LINE, 'DOT_AFTER = re.compile(r"\\s*\\.")',
     "a-double-quoted-name-before-a-zero-width-space-and-a-dot-is-a-piece-of-the-name"),
    ("an = after a bracketed name takes no U+200B before it", EQUALS_AFTER_LINE, 'EQUALS_AFTER = re.compile(r"\\s*=")',
     "a-bracketed-name-before-a-zero-width-space-and-an-equals-sign-is-an-alias"),
    ("a format character is not refused", FORMAT_CALL, "    if False:", "a-word-joiner-is-refused"),
    ("U+200B is not refused as a format character", FORMAT_RETURN,
     FORMAT_RETURN.replace("map(unicodedata.category, sql)", 'map(unicodedata.category, sql.replace(SERVER_SPACES, ""))'),
     "a-bracketed-text-after-a-space-and-a-zero-width-space-is-read-as-text"),
    ("only the zero-width characters are format characters", FORMAT_RETURN,
     '    return any(ch in "\\u200b\\u200c\\u200d\\u2060\\ufeff" for ch in sql)', "a-right-to-left-override-is-refused"),
    ("the format rule does not run on a text over the limit", FORMAT_CALL, "    if not too_long and holds_format_character(sql):",
     "a-text-over-the-limit-with-a-format-character-and-a-lone-mark-gets-both-reasons-too"),
    # #209, item 2: a combining mark is part of the word before it, at each place that lets a text pass when it finds a word.
    ("a bare word ends before a combining mark", WORD_LINE, WORD_LINE.replace('(?:[\\w$#@]|" + NAME_MARK + ")*"', '[\\w$#@]*"'),
     "a-bracketed-text-after-a-bare-word-with-a-combining-mark-is-read-as-text"),
    ("a bare word takes a combining mark after any character of it", WORD_LINE,
     WORD_LINE.replace('(?:[\\w$#@]|" + NAME_MARK + ")*"', '[\\w$#@" + MARKS + "]*"'),
     "a-combining-mark-after-a-digit-in-a-bare-word-of-the-original-ends-the-word"),
    ("a name takes a combining mark after any character of it", 'NAME_CHAR = r"(?:\\w|" + NAME_MARK + ")"',
     'NAME_CHAR = r"[\\w" + MARKS + "]"', "a-combining-mark-after-a-digit-in-a-variable-of-the-original-ends-the-name"),
    ("a number that is no digit is a letter", AFTER_LINE, AFTER_LINE.replace('(?<![" + NUMBERS + "])', ""),
     "a-combining-mark-after-a-superscript-two-is-refused"),
    ("only a number of category No is no letter", NUMBER_TEST, '            elif category == "No":',
     "a-combining-mark-after-a-roman-numeral-is-refused"),
    ("a combining mark that follows no letter is not refused", LONE_MARK_CALL, "    if False:", "a-combining-mark-after-a-space-is-refused"),
    ("a combining mark after a digit is not refused", AFTER_LINE, AFTER_LINE.replace(r"[^\W\d_]", r"\w"),
     "a-combining-mark-after-a-number-is-refused"),
    ("a combining mark after another mark is refused", AFTER_LINE, AFTER_LINE.replace('|(?<=" + MARK + "))"', ')"'),
     "a-bracketed-text-after-a-bare-word-with-two-combining-marks-is-read-as-text"),
    ("the rule of a lone mark finds every mark", LONE_MARK_LINE, 'LONE_MARK = re.compile(MARK)', "a-first-word-with-a-combining-mark-is-a-name"),
    ("the rule of a lone mark does not run on a text over the limit", LONE_MARK_CALL, "    if not too_long and LONE_MARK.search(sql):",
     "a-text-over-the-limit-with-a-format-character-and-a-lone-mark-gets-both-reasons-too"),
    ("only a nonspacing mark (Mn) is a mark", MARK_TEST, '            if category == "Mn":',
     "a-bracketed-text-after-a-bare-word-with-a-spacing-mark-is-read-as-text"),
    ("only a nonspacing or a spacing mark (Mn, Mc) is a mark", MARK_TEST, '            if category in ("Mn", "Mc"):',
     "a-bracketed-text-after-a-bare-word-with-an-enclosing-mark-is-read-as-text"),
    ("a first name ends before a combining mark", NAME_PIECE_LINE, r'NAME_PIECE = r"(?:\x01[^\x02]*\x02|\w+)"',
     "a-first-word-with-a-combining-mark-is-a-name"),
    ("a phrase ends before a combining mark", PHRASE_STARTS_LINE, PHRASE_STARTS_LINE.replace("+ WORD_END,", '+ r"\\b",'),
     "a-bracketed-text-after-disable-and-trigger-with-a-combining-mark-is-read-as-text"),
    ("the hint word after USE ends before a combining mark", USE_WORD, USE_WORD.replace('" + WORD_END + ")?"', '\\b)?"'),
     "use-and-hint-with-a-combining-mark-is-refused"),
    ("JOIN and UNION after MERGE end before a combining mark", MERGE_EXEMPT, 'r"\\s+(JOIN|UNION)\\b", re.IGNORECASE)',
     "merge-and-join-with-a-combining-mark-is-a-merge-into-a-table"),
    ("a variable name in a call ends before a combining mark", CALL_DEF, CALL_DEF.replace(CALL_VARIABLE, r'@\w+(?!\w)"'),
     "a-bracketed-text-after-a-variable-with-a-combining-mark-is-read-as-text"),
    ("a sequence name ends before a combining mark", SEQUENCE_PIECE_LINE, SEQUENCE_PIECE_LINE.replace('(?:[\\w$#@]|" + NAME_MARK + ")*)"', '[\\w$#@]*)"'),
     "next-value-for-a-sequence-name-with-a-combining-mark-is-another-sequence"),
    ("the rest of a cut-off first name is read from the start of the text", FIRST_TAIL, "            match = BARE_TAIL.match(shape, 0)",
     "a-first-word-that-the-end-of-the-text-cut-off-after-a-comment-is-read-again"),
    ("the rest of a cut-off first name is read from the start of the text [a]", FIRST_TAIL, "            match = BARE_TAIL.match(shape, 0)",
     "a-first-name-of-many-bracketed-parts-is-read-in-step-with-the-text"),
    ("a dot of the name of a call takes spaces only", 'CALL_NAME_JOIN = r"(?:(?<=\\.)\\s+[^\\s;,()=]+|\\s+(?=\\.)[^\\s;,()=]+)"',
     'CALL_NAME_JOIN = r"(?:(?<=\\.) +[^\\s;,()=]+| +(?=\\.)[^\\s;,()=]+)"',
     "a-bracketed-text-after-a-name-with-a-line-break-before-the-dot-is-read-as-text"),
    ("the compared name of a call takes spaces only around a dot", EXEC_JOIN_GROUP, EXEC_JOIN_GROUP.replace("\\s+", " +"),
     "another-procedure-after-a-name-with-a-line-break-before-the-dot-is-refused"),
    # #203: a plant that puts casefold() back at each place that compares names, and the fold itself.
    ("the text of rule 2 is folded with casefold()", 'return " ".join(text.split()).translate(ASCII_FOLD)',
     'return " ".join(text.split()).casefold()', "the-original-with-a-long-s-in-a-name-is-not-the-original"),
    ("the names after EXEC are folded with casefold()", ".translate(ASCII_FOLD)\n                     for m in EXEC_NAME",
     ".casefold()\n                     for m in EXEC_NAME", "a-procedure-with-a-long-s-is-another-procedure"),
    *[(f"a name is folded with casefold() ({case})", NAME_DOTS, NAME_DOTS.replace(".translate(ASCII_FOLD)", ".casefold()"), case)
      for case in ("a-first-name-with-a-long-s-is-another-name", "a-sequence-with-a-long-s-is-another-sequence")],
    ("the made #temp table is folded with casefold()", MADE_FOUND, MADE_FOUND.replace('m.group("name")))', 'm.group("name").casefold()))'),
     "an-index-on-a-temp-table-without-the-long-s-of-the-made-table-is-refused"),
    ("the #temp table of an index is folded with casefold()", "    name = index.group(1)\n",
     "    name = index.group(1).casefold()\n", "an-index-on-a-temp-table-with-a-long-s-that-the-made-table-lacks-is-refused"),
    ("a variant name is folded with casefold()", "return name.strip().translate(ASCII_FOLD)", "return name.strip().casefold()",
     "a-variant-name-with-a-long-s-is-no-duplicate-of-the-ascii-name"),
    ("a first word with a letter outside ASCII is never the first name of the original", FIRST_LOOKALIKE,
     FIRST_LOOKALIKE.replace('"\\x01" in token and', '("\\x01" in token or not token.isascii()) and'),
     "a-first-word-with-a-long-s-that-is-the-first-word-of-the-original-is-that-name"),
    ("the ASCII fold folds no letter", FOLD_TABLE, 'ASCII_FOLD = str.maketrans("", "")', "a-procedure-in-capitals-is-the-same-procedure"),
    ("the ASCII fold folds the long s too", FOLD_TABLE,
     'ASCII_FOLD = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ\\u017f", "abcdefghijklmnopqrstuvwxyzs")',
     "a-procedure-with-a-long-s-is-another-procedure"),
    # #210: the test of a held word on the original side, at each of its three places and in its parts.
    ("a lock word of the original is not tested as SQL Server reads it", LOCK_HELD,
     "        if pattern.search(locks) and not pattern.search(held_locks):",
     "nolock-against-an-original-with-nolock-and-a-kelvin-sign-is-refused"),
    ("a write word of the original is not tested as SQL Server reads it", HELD_LINE,
     "    held, found = write_words(original), write_words(text, sql=sql, written=temp_writes(original))",
     "shutdown-against-an-original-with-a-column-named-shutdown-and-a-long-s-is-refused"),
    ("the write words skip no word of the original", WRITE_HELD, "        if False:",
     "shutdown-against-an-original-with-a-column-named-shutdown-and-a-long-s-is-refused"),
    ("INTO of the original is not tested as SQL Server reads it", INTO_HELD,
     "    if INTO_NAME.search(text) and not INTO_NAME.search(original):",
     "into-against-an-original-with-a-column-named-into-and-a-dotless-i-is-refused"),
    ("a held word is tested on its match only", HELD_TEST, "    return match.group(0).isascii()",
     "nolock-against-an-original-with-nolock-and-a-combining-mark-after-it-is-refused"),
    ("a held word is not tested on the character after it", HELD_TEST,
     "    return text[max(match.start() - 1, 0):match.end()].isascii()",
     "nolock-against-an-original-with-nolock-and-a-combining-mark-after-it-is-refused"),
    ("a held word is not tested on the character before it", HELD_TEST,
     "    return text[match.start():match.end() + 1].isascii()",
     "nolock-against-an-original-with-a-combining-mark-before-nolock-is-refused"),
    ("a held word may have white space outside ASCII next to it", HELD_TEST,
     "    return all(c.isascii() or c.isspace() for c in text[max(match.start() - 1, 0):match.end() + 1])",
     "nolock-against-an-original-with-nolock-after-a-no-break-space-is-refused"),
    ("the read of a held word is used for the variant too", "        if pattern.search(locks) and not any(",
     "        if any(held_word(m, locks) for m in pattern.finditer(locks)) and not any(",
     "nolock-with-a-kelvin-sign-in-the-variant-is-refused"),
    ("the lock words of the original are read with a held word for the dotless i only", HELD_TEST,
     '    return "\\u0131" not in match.group(0)', "nolock-against-an-original-with-nolock-and-a-kelvin-sign-is-refused"),
    # #226: the marks of planes 1 and 14 (Low 3, plant P7 of the review), and rule 21 (Low 2).
    ("P7: the marks are read from plane 0 only", PLANES, "    for start, stop in ((0, 0x10000),):",
     "a-bracketed-text-after-a-bare-word-with-a-mark-of-plane-1-is-read-as-text"),
    ("the marks of plane 1 are not read", PLANES, "    for start, stop in ((0, 0x10000), (0xE0000, 0xE1000)):",
     "a-bracketed-text-after-a-bare-word-with-a-mark-of-plane-1-is-read-as-text"),
    ("the marks of plane 14 are not read", PLANES, "    for start, stop in ((0, 0x20000),):",
     "a-bracketed-text-after-a-bare-word-with-a-mark-of-plane-14-is-read-as-text"),
    ("a number next to a letter is not refused", NUMBER_CALL, "    if False:", "a-delete-right-after-a-letter-and-a-superscript-two-is-refused"),
    ("a number next to a digit is not refused", NUMBER_LINE_21,
     'NUMBER_IN_WORD = re.compile("[" + NUMBERS + r"](?=[^\\W\\d_])|(?<=[^\\W\\d_])[" + NUMBERS + "]")',
     "a-delete-after-a-superscript-two-and-a-digit-is-refused"),
    ("a number is refused only before a word character", NUMBER_LINE_21,
     'NUMBER_IN_WORD = re.compile("[" + NUMBERS + r"](?=\\w)")', "a-delete-right-before-a-superscript-two-is-refused"),
    ("a number is refused only after a word character", NUMBER_LINE_21,
     'NUMBER_IN_WORD = re.compile(r"(?<=\\w)[" + NUMBERS + "]")', "a-delete-after-a-superscript-two-and-a-digit-is-refused"),
    ("every number that is no digit is refused", NUMBER_LINE_21, 'NUMBER_IN_WORD = re.compile("[" + NUMBERS + "]")',
     "a-superscript-two-between-spaces-is-not-refused"),
    ("only the superscript digits are refused", NUMBER_LINE_21,
     'NUMBER_IN_WORD = re.compile(r"[\\u00b2\\u00b3\\u00b9](?=\\w)|(?<=\\w)[\\u00b2\\u00b3\\u00b9]")',
     "a-delete-right-after-a-letter-and-a-newer-roman-numeral-is-refused"),
    ("rule 21 reads the cleaned text only", NUMBER_CALL, "    if NUMBER_IN_WORD.search(clean(sql)):",
     "a-superscript-two-after-a-letter-in-quoted-text-is-refused-also-when-the-original-holds-it"),
    ("rule 21 does not run on a text over the limit", NUMBER_CALL, "    if not too_long and NUMBER_IN_WORD.search(sql):",
     "a-text-over-the-limit-with-a-superscript-two-after-a-letter-gets-its-reason-too"),
    ("rule 21 is skipped when the original holds the number", NUMBER_CALL,
     "    if NUMBER_IN_WORD.search(sql) and not NUMBER_IN_WORD.search(original_sql):",
     "a-superscript-two-after-a-letter-in-quoted-text-is-refused-also-when-the-original-holds-it"),
    # #246 (field-1 review of PR 240, Lows 1 and 2): plant P8 and the same fold for the Kelvin sign, and plant P7.
    ("P8: the ASCII fold takes the dotted capital I to i too", FOLD_TABLE,
     'ASCII_FOLD = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ\\u0130", "abcdefghijklmnopqrstuvwxyzi")',
     "a-procedure-with-a-dotted-capital-i-is-another-procedure"),
    ("the ASCII fold takes the Kelvin sign to k too", FOLD_TABLE,
     'ASCII_FOLD = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ\\u212a", "abcdefghijklmnopqrstuvwxyzk")',
     "a-procedure-with-a-kelvin-sign-is-another-procedure"),
    ("P7: a held word reads the character before it without max(..., 0)", HELD_TEST,
     "    return text[match.start() - 1:match.end() + 1].isascii()",
     "set-transaction-isolation-level-against-an-original-that-starts-with-it-and-a-dotless-i-is-refused"),
    # #258 (field-1 review of PR 252, Low 1): plant P10, one entry for each case that has to catch it.
    *[(f"P10: the ASCII fold takes the full-width S to s too ({case})", FOLD_TABLE,
       'ASCII_FOLD = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ\\uff33", "abcdefghijklmnopqrstuvwxyzs")', case)
      for case in ("a-procedure-with-a-full-width-s-is-another-procedure-than-the-lower-case-s",
                   "a-procedure-with-a-full-width-s-is-another-procedure-than-the-capital-s")],
    # #493 item 3: INSERT into and DROP TABLE of a #temp table are allowed only for a table that the same text made earlier.
    ("493: INSERT into a #temp table needs no earlier make", 'word in ("INSERT", "DROP")', 'word == "DROP"',
     "insert-into-the-batchs-variants-table-is-refused"),
    ("493: INSERT with no INTO needs no earlier make", 'word in ("INSERT", "DROP")', 'word == "DROP"',
     "insert-with-no-into-in-the-batchs-results-table-is-refused"),
    ("493: DROP TABLE of a #temp table needs no earlier make", 'word in ("INSERT", "DROP")', 'word == "INSERT"',
     "drop-table-of-the-batchs-variants-table-is-refused"),
    ("493: DROP TABLE IF EXISTS of a #temp table needs no earlier make", 'word in ("INSERT", "DROP")', 'word == "INSERT"',
     "drop-table-if-exists-of-the-batchs-results-table-is-refused"),
    ("493: a table may be made after the INSERT that names it", "lo < stop <= hi", "lo < stop",
     "insert-into-a-temp-table-before-the-text-makes-it-is-refused"),
    ("493: a table may be made after the DROP that names it", "lo < stop <= hi", "lo < stop",
     "drop-table-of-a-temp-table-before-the-text-makes-it-is-refused"),
    ("493: a table that only an OUTPUT INTO loaded counts as made", "not loads and made == name and lo < stop <= hi",
     "made == name and lo < stop <= hi", "insert-into-a-table-that-only-an-output-into-loaded-is-refused"),
    ("493: one made name excuses a whole DROP list", "return all(live(name) for name in names)", "return any(live(name) for name in names)",
     "drop-table-of-a-made-table-and-the-batchs-own-table-is-refused"),
    ("493: DROP checks only the first name of a list", "re.findall(TEMP_TABLE_NAME, excused.group(0))",
     "re.findall(TEMP_TABLE_NAME, excused.group(0))[:1]", "drop-table-of-a-made-table-and-the-batchs-own-table-is-refused"),
    ("582: the name of an INSERT is folded", "[name.group(0)] if name else []", "[name.group(0).translate(ASCII_FOLD)] if name else []",
     "582-an-insert-and-a-drop-in-capitals-of-a-table-made-in-lower-case-are-refused"),
    ("582: the names of a DROP are folded", "return [name for name in re.findall",
     "return [name.translate(ASCII_FOLD) for name in re.findall", "582-an-insert-and-a-drop-in-capitals-of-a-table-made-in-lower-case-are-refused"),
    ("493: the batch's own #variants and #results can be made for an INSERT or a DROP", "not is_batch_table(name) and (name in written or any(", "(name in written or any(",
     "an-insert-into-the-batchs-variants-table-after-a-make-that-may-not-run-is-refused"),
    ("493: the batch's own tables are excused after a make and a DROP", "not is_batch_table(name) and (name in written or any(", "(name in written or any(",
     "a-drop-of-the-batchs-results-table-after-a-make-is-refused"),
    ("493: the letter case of a batch table is read as it is written", 'ASCII_FOLD = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")',
     'ASCII_FOLD = str.maketrans("", "")', "an-insert-into-a-batch-table-made-in-the-same-letter-case-is-refused"),
    ("493: a made table does not end at its DROP", "and not any(dropped.translate(ASCII_FOLD) == folded and stop <= start < hi for start, dropped in drops)", "and True",
     "a-second-drop-of-a-made-table-is-refused"),
    ("493: a made table does not end at its DROP, for an INSERT", "and not any(dropped.translate(ASCII_FOLD) == folded and stop <= start < hi for start, dropped in drops)", "and True",
     "an-insert-into-a-made-table-after-its-drop-is-refused"),
    ("493: a DROP counts the DROP that is being judged as an earlier one", "stop <= start < hi", "stop <= start <= hi",
     "a-table-made-again-after-its-drop-is-allowed-to-take-an-insert-and-a-drop"),
    ("493: a DROP before a later make ends that make too", "stop <= start < hi", "start < hi",
     "a-table-made-again-after-its-drop-is-allowed-to-take-an-insert-and-a-drop"),
    ("493: only the first name of a DROP list ends its table", 'temp_tables_of("DROP", m)', 'temp_tables_of("DROP", m)[:1]',
     "a-drop-of-a-table-that-an-earlier-drop-list-held-is-refused"),
    ("493: the original is read with the make-before rule", 'word in ("INSERT", "DROP") and not original:', 'word in ("INSERT", "DROP"):',
     "a-write-to-another-table-than-the-originals-temp-table-is-refused"),
    ("493: the original is read with the make-before rule, for a DROP", 'word in ("INSERT", "DROP") and not original:', 'word in ("INSERT", "DROP"):',
     "a-drop-of-another-table-than-the-originals-temp-table-is-refused"),
    ("493: a variant may not keep the table that the original writes", "name in written or ", "",
     "a-variant-that-keeps-the-originals-temp-table-insert-is-allowed"),
    ("493: a variant may not keep the table that the original drops", "name in written or ", "",
     "a-variant-that-keeps-the-originals-temp-table-drop-is-allowed"),
    ("493: the original's DROP is not one of the names that it writes", 'if word in ("DROP", "INSERT") and held_word(m, text):',
     'if word == "INSERT" and held_word(m, text):', "a-variant-that-keeps-the-originals-temp-table-drop-is-allowed"),
    ("493: the batch's own table is kept when the original writes it", "not is_batch_table(name) and (name in written or any(",
     "(name in written or not is_batch_table(name) and any(",
     "a-variant-never-keeps-the-batchs-variants-table-that-the-original-writes"),
    ("493: a make anywhere before the use counts, whatever the scope", "regions = visible_regions(scopes or [(0, len(text), None, 0)], where)",
     "regions = [(0, where)]", "an-insert-under-exec-is-refused-for-a-table-the-text-makes-after-the-exec"),
    ("493: a make anywhere before the use counts, for a DROP", "regions = visible_regions(scopes or [(0, len(text), None, 0)], where)",
     "regions = [(0, where)]", "a-drop-under-exec-is-refused-for-a-table-the-text-makes-after-the-exec"),
    ("582: a made table excuses an INSERT in another letter case", "not loads and made == name and lo < stop <= hi",
     "not loads and made.translate(ASCII_FOLD) == folded and lo < stop <= hi", "582-an-insert-into-a-made-table-in-other-letter-case-is-refused"),
    ("582: a made table excuses a DROP in another letter case", "not loads and made == name and lo < stop <= hi",
     "not loads and made.translate(ASCII_FOLD) == folded and lo < stop <= hi", "582-a-drop-of-a-made-table-in-other-letter-case-is-refused"),
    ("582: a made table excuses an index in another letter case", "not loads and made == name and stop <= create.start()",
     "not loads and made.translate(ASCII_FOLD) == name.translate(ASCII_FOLD) and stop <= create.start()",
     "582-an-index-on-a-made-table-in-other-letter-case-is-refused"),
    ("582: a name that the original writes excuses it in another letter case", "(name in written or any(",
     "(folded in {w.translate(ASCII_FOLD) for w in written} or any(", "582-a-drop-of-the-originals-temp-table-in-other-letter-case-is-refused"),
    ("582: a DROP ends a made table only in its own letter case", "dropped.translate(ASCII_FOLD) == folded", "dropped == name",
     "582-a-drop-in-other-letter-case-ends-a-made-table"),
    ("582: the batch's own tables are refused only in lower case", "not is_batch_table(name)", "name not in BATCH_TABLES",
     "an-insert-into-a-batch-table-made-in-the-same-letter-case-is-refused"),
    ("582: a name outside ASCII is excused for an INSERT into the batch's #variants", "return name.isascii() and not is_batch_table(name)",
     "return not is_batch_table(name)", "582-an-insert-into-the-batchs-variants-table-in-fullwidth-letters-is-refused"),
    ("582: a name outside ASCII is excused for an INSERT and a DROP of the batch's #results", "return name.isascii() and not is_batch_table(name)",
     "return not is_batch_table(name)", "582-an-insert-and-a-drop-of-the-batchs-results-table-in-fullwidth-letters-are-refused"),
    ("582: a name outside ASCII that the original drops is excused", "return name.isascii() and not is_batch_table(name)", "return not is_batch_table(name)",
     "582-a-drop-of-the-originals-temp-table-outside-ascii-is-refused"),
    ("582: a fullwidth name that the original drops is excused", "return name.isascii() and not is_batch_table(name)", "return not is_batch_table(name)",
     "582-a-drop-of-the-originals-fullwidth-temp-table-is-refused"),
    ("582: a name outside ASCII is excused for an index", "    if not name.isascii() or is_batch_table(name):",
     "    if is_batch_table(name):",
     "582-an-index-on-the-batchs-variants-table-in-fullwidth-letters-is-refused"),
    ("582: the batch's own tables are excused for an index", "    if not name.isascii() or is_batch_table(name):",
     "    if not name.isascii():", "582-an-index-on-the-batchs-variants-table-after-a-make-that-may-not-run-is-refused"),
    # #601: the refusal of every #temp name outside ASCII letters, digits and _ $ # @, and of a mark that follows a name.
    ("601: the odd #temp name rule is never run", ODD_CALL, "    odd = []",
     "601-a-select-into-a-name-outside-ascii-with-no-other-use-is-refused"),
    ("601: the odd #temp name rule reads the original too", ODD_CALL,
     "    odd = [] if too_long else odd_temp_name_characters(sql + original_sql)",
     "601-a-variant-that-leaves-out-the-originals-name-outside-ascii-is-allowed"),
    ("601: a bare #temp name is read to its ASCII part only", TEMP_RUN_LINE,
     TEMP_RUN_LINE.replace(r"(#[\w$#@]*)", r"(#[A-Za-z0-9_$#@]*)"),
     "601-a-name-with-two-characters-outside-ascii-apart-is-refused-with-both"),
    ("601: a bracketed or double-quoted #temp name is not read", TEMP_RUN_LINE,
     TEMP_RUN_LINE.replace(r"|\x01(#[^\x02]*)\x02", ""),
     "601-a-bracketed-insert-into-the-batchs-variants-table-in-fullwidth-letters-is-refused"),
    ("601: a bracketed name is read whole only up to its first space", TEMP_RUN_LINE,
     TEMP_RUN_LINE.replace(r"\x01(#[^\x02]*)\x02", r"\x01(#[^\x02\x00]*)\x02"),
     "601-a-bracketed-name-with-a-character-outside-ascii-after-a-space-is-refused"),
    ("601: a double-quoted name is read as the word rules read it", ODD_TEXT, "    text = expanded(sql)",
     "601-a-double-quoted-drop-of-the-batchs-results-table-in-fullwidth-letters-is-refused"),
    ("601: comments and strings are read for a #temp name", ODD_TEXT, "    text = sql",
     "601-a-name-outside-ascii-in-text-and-comment-is-no-temp-name"),
    ("601: a string is read for a #temp name", NAMED_FIRST, "    named = _scan(sql, True, False, parts, True, False, None, literals)",
     "601-a-name-outside-ascii-in-a-string-is-no-temp-name"),
    ("601: the quoted parts under EXEC are not read for a #temp name", NAMED_PARTS, "        texts.extend([])",
     "601-a-name-outside-ascii-in-a-quoted-part-under-exec-is-refused"),
    ("601: a combining mark after a bare name is not refused", ODD_MARK, "            after = None",
     "601-an-insert-into-a-table-with-a-combining-mark-after-its-name-is-refused"),
    ("601: a name with $, # @ and _ is a name outside ASCII", ODD_FOUND,
     "        found.update((c, None) for c in name if not c.isalnum())",
     "601-ascii-temp-names-with-dollar-hash-at-and-digits-are-allowed"),
    ("601: the name of an INSERT stops before a combining mark", TEMP_AT_LINE, "TEMP_NAME_AT = re.compile(TEMP_NAME)",
     "601-an-insert-into-a-table-with-a-combining-mark-after-its-name-is-refused"),
    ("601: the made name stops before a combining mark", TEMP_MAKE_LINE,
     TEMP_MAKE_LINE.replace('TEMP_NAME + AFTER_NAME + r"*)"', 'TEMP_NAME + r")"'),
     "601-an-insert-into-a-table-whose-made-name-has-a-combining-mark-is-refused"),
    ("601: the made name stops before a combining mark, for an index", TEMP_MAKE_LINE,
     TEMP_MAKE_LINE.replace('TEMP_NAME + AFTER_NAME + r"*)"', 'TEMP_NAME + r")"'),
     "601-an-index-on-a-table-whose-made-name-has-a-combining-mark-is-refused"),
    ("601: TABLOCK is excused on a load into a name outside ASCII", TABLOCK_SUB,
     '    return TEMP_LOAD_TABLOCK.sub(r"\1", text)', "601-a-load-with-tablock-into-a-name-outside-ascii-is-refused"),
    ("601: an index on the batch's #results is excused after a make that may not run", INDEX_BATCH,
     '    if not name.isascii() or name.translate(ASCII_FOLD) == "#variants":',
     "601-an-index-on-the-batchs-results-table-after-a-make-that-may-not-run-is-refused"),
    # #601, PR 610 round 1. Finding 1 of field-1: a raw U+0001 hides the name after it, so every control character that SQL Server reads
    # as white space (U+0000 to U+0008, U+000B, U+000C, U+000E to U+001F) is refused. Tab, line feed and carriage return are not.
    ("601: a control character in the text is never refused", SQL_CONTROL_FIND, "    sql_controls = []",
     "601-update-of-a-name-in-fullwidth-letters-after-a-control-character-is-refused"),
    ("601: only U+0001 is refused as a control character", SQL_CONTROL_RE, 'SQL_CONTROL = re.compile(r"\\x01")',
     "601-update-2-of-a-name-in-fullwidth-letters-after-a-control-character-is-refused"),
    ("601: U+0000 is not refused as a control character", SQL_CONTROL_RE, SQL_CONTROL_RE.replace(r"\x00-", r"\x01-"),
     "601-truncate-table-0-of-a-name-in-fullwidth-letters-after-a-control-character-is-refused"),
    ("601: U+0008 is not refused as a control character", SQL_CONTROL_RE, SQL_CONTROL_RE.replace(r"\x08", r"\x07"),
     "601-update-8-of-a-name-in-fullwidth-letters-after-a-control-character-is-refused"),
    ("601: U+000B and U+000C are not refused as control characters", SQL_CONTROL_RE, SQL_CONTROL_RE.replace(r"\x0b\x0c", ""),
     "601-a-join-read-of-a-name-in-fullwidth-letters-after-u000b-is-refused"),
    ("601: U+000E to U+001F are not refused as control characters", SQL_CONTROL_RE, SQL_CONTROL_RE.replace(r"\x0e-\x1f", ""),
     "601-delete-from-1f-of-a-name-in-fullwidth-letters-after-a-control-character-is-refused"),
    ("601: a tab is refused as a control character", SQL_CONTROL_RE, SQL_CONTROL_RE.replace(r"\x00-\x08", r"\x00-\x09"),
     "601-a-name-in-fullwidth-letters-after-tab-line-feed-and-a-line-break-is-read"),
    ("601: the control characters are named in code order", SQL_CONTROL_FIND,
     "    sql_controls = sorted(set(SQL_CONTROL.findall(sql)))",
     "601-control-characters-are-named-once-each-in-order-of-first-appearance"),
    ("601: a control character is not read in a text over the limit", SQL_CONTROL_FIND,
     "    sql_controls = [] if too_long else list(dict.fromkeys(SQL_CONTROL.findall(sql)))",
     "601-a-text-over-the-limit-that-holds-a-control-character-gets-the-length-reason-and-the-control-reason"),
    # Round 2 finding 1 of field-2: the reason of rule 26 comes first, before the reasons of the name rules.
    ("601: the reason of the control character comes before the reasons of the name",
     'problems.append("the text holds an ASCII control character other than tab',
     'problems.insert(0, "the text holds an ASCII control character other than tab',
     "601-a-blank-name-and-a-control-character-get-the-name-reason-first"),
    # Finding 1 of field-2: SQL Server reads ten more characters inside a name after its ASCII part, so every character outside ASCII
    # that follows a bare name at once is read as part of it.
    ("601: only a combining mark is read after a bare name", AFTER_NAME_LINE, "AFTER_NAME = MARK",
     "601-an-insert-into-a-table-whose-name-has-a-tie-after-its-ascii-part-is-refused"),
    ("601: the INSERT name takes only a combining mark after it", TEMP_AT_LINE, 'TEMP_NAME_AT = re.compile(TEMP_NAME + MARK + "*")',
     "601-an-insert-into-a-table-with-a-tie-after-its-ascii-name-is-refused"),
    ("601: the made name takes only a combining mark after it", TEMP_MAKE_LINE,
     TEMP_MAKE_LINE.replace('TEMP_NAME + AFTER_NAME + r"*)"', 'TEMP_NAME + MARK + r"*)"'),
     "601-an-insert-into-a-table-made-with-a-fullwidth-low-line-after-its-ascii-name-is-refused"),
    ("601: rule 25 reads only a combining mark after a bare name", AFTER_RUN_LINE, 'AFTER_NAME_RUN = re.compile(MARK + "+")',
     "601-an-insert-into-a-table-with-a-tie-after-its-ascii-name-is-refused"),
    ("601: the ten characters of field-2 are read, except U+FF65", AFTER_NAME_LINE,
     'AFTER_NAME = "[" + MARKS + "".join(chr(c) for c in (0x203f, 0x2040, 0x30fb, 0xfe33, 0xfe34, 0xfe4d, 0xfe4e, 0xfe4f, 0xff3f)) + "]"',
     "601-an-insert-into-a-table-whose-name-has-uff65-after-its-ascii-part-is-refused"),
    # Finding 4 of field-2.
    ("601: the code point in the reason holds 16 bits", ODD_REASON, '", ".join(f"U+{ord(c) & 0xFFFF:04X}" for c in odd)',
     "601-a-name-outside-plane-0-is-refused-with-its-whole-code-point"),
    ("601: a name is counted for its letters outside ASCII only", ODD_FOUND,
     "        found.update((c, None) for c in name if c.isalpha() and not c.isascii())",
     "601-a-name-with-a-fullwidth-digit-is-refused"),
    ("601: rule 25 runs on a text over the limit", ODD_CALL, "    odd = odd_temp_name_characters(sql)",
     "601-a-text-over-the-limit-that-holds-a-name-in-fullwidth-letters-gets-the-length-reason-alone"),
    ("601: rule 25 reads one level of quoted parts under EXEC", NAMED_PARTS,
     "        texts.extend(_scan(part, False, False, [], True) for part in parts)",
     "601-a-name-outside-ascii-two-levels-deep-under-exec-is-refused"),
    ("601: rule 25 names only the first character after a name", ODD_MARK_FOUND, "                found[after.group(0)[0]] = None",
     "601-two-marks-after-a-name-are-both-named"),
    ("582: the original's written names are folded, so its #Posts is not kept", "names.update(temp_tables_of(word, excused))",
     "names.update(n.translate(ASCII_FOLD) for n in temp_tables_of(word, excused))",
     "582-a-variant-that-keeps-the-originals-insert-into-a-temp-table-with-a-capital-is-allowed"),
    ("582: the original's written names are folded, so #posts is excused by its #Posts", "names.update(temp_tables_of(word, excused))",
     "names.update(n.translate(ASCII_FOLD) for n in temp_tables_of(word, excused))",
     "582-an-insert-into-the-originals-temp-table-in-other-letter-case-is-refused"),
    ("493: a part stands at the end of the text that holds it", "where, i = scopes[parent][0] + at, parent",
     "where, i = scopes[parent][1], parent", "an-insert-under-exec-is-refused-for-a-table-the-text-makes-after-the-exec"),
    ("493: a part sees no make of the text before its EXEC", "where, i = scopes[parent][0] + at, parent",
     "where, i = scopes[parent][0], parent", "an-insert-and-a-drop-under-exec-are-allowed-for-a-table-the-text-made-before-the-exec"),
    ("493: a part sees the parts that ran before it", "regions.append((first, where))", "regions.append((0, where))",
     "an-insert-under-exec-is-refused-for-a-table-an-earlier-exec-made"),
    ("493: a part sees no make of its own", "regions.append((first, where))", "regions.append((first, first))",
     "an-insert-and-a-drop-under-exec-are-allowed-for-a-table-the-same-part-made"),
    ("493: a DROP IF EXISTS before the make counts as after it", "lo < stop <= hi", "lo < stop",
     "drop-table-if-exists-before-the-create-table-of-the-same-temp-table-is-refused"),
    # #611: rule 27, the write of a #temp table that the harness holds. Each way of writing it, taken out of the rule alone.
    ("611: an UPDATE of a batch table is not a write of it", r'    r"\bupdate" + BATCH_SEP + BATCH_TOP,', "",
     "611-update-of-the-batchs-variants-table-is-refused"),
    ("611: a DELETE of a batch table is not a write of it", r'    r"\bdelete" + BATCH_SEP + BATCH_TOP + r"(?:from" + BATCH_SEP + r")?",', "",
     "611-delete-from-of-the-batchs-variants-table-is-refused"),
    ("611: a TRUNCATE of a batch table is not a write of it", r'    r"\btruncate\s+table" + BATCH_SEP,', "",
     "611-truncate-table-of-the-batchs-variants-table-is-refused"),
    ("611: a MERGE of a batch table is not a write of it", r'    r"\bmerge" + BATCH_SEP + BATCH_TOP + r"(?:into" + BATCH_SEP + r")?",', "",
     "611-merge-of-the-batchs-variants-table-is-refused"),
    ("611: an INSERT of a batch table is not a write of it", r'    r"\binsert" + BATCH_SEP + BATCH_TOP + r"(?:into" + BATCH_SEP + r")?",', "",
     "611-insert-of-the-batchs-variants-table-is-refused"),
    ("611: an INTO of a batch table, SELECT INTO and OUTPUT INTO, is not a write of it", r'    r"\binto" + BATCH_SEP,', "",
     "611-select-into-of-the-batchs-variants-table-is-refused"),
    ("611: an OUTPUT INTO of a batch table is not a write of it", r'    r"\binto" + BATCH_SEP,', "",
     "611-an-output-into-the-batchs-variants-table-is-refused"),
    ("611: a CREATE TABLE of a batch table is not a write of it", r'    r"\bcreate\s+table" + BATCH_SEP,', "",
     "611-create-table-of-the-batchs-variants-table-is-refused"),
    ("611: an ALTER TABLE of a batch table is not a write of it", r'    r"\balter\s+table" + BATCH_SEP,', "",
     "611-alter-table-of-the-batchs-variants-table-is-refused"),
    ("611: an index statement on a batch table is not a write of it",
     r'    r"\bindex" + BATCH_SEP + r"[^\s;()]+(?:\s+|(?<=\x02))on" + BATCH_SEP,', "",
     "611-create-index-of-the-batchs-variants-table-is-refused"),
    ("611: a DROP TABLE of a batch table is not a write of it", BATCH_DROP_LINE, 'BATCH_DROP = re.compile(r"(?!)(?P<list>)")',
     "611-drop-table-of-the-batchs-variants-table-is-refused"),
    ("611: a DROP TABLE reads the first name of its list only", BATCH_DROP_LINE, BATCH_DROP_LINE.replace(r"(?:\s*,\s*[^\s,;()]+)*", ""),
     "611-a-drop-table-list-with-the-batchs-timings-table-is-refused"),
    ("611: a bracketed or double-quoted name is no batch table", BATCH_NAME_LINE, BATCH_NAME_LINE.replace(r'|\x01#[^\x02]*\x02)"', ')"'),
     "611-an-update-of-the-batchs-variants-table-with-brackets-is-refused"),
    ("611: a name in double quotes is no batch table", BATCH_NAME_LINE, BATCH_NAME_LINE.replace(r'|\x01#[^\x02]*\x02)"', ')"'),
     "611-an-update-of-the-batchs-variants-table-with-double-quotes-is-refused"),
    ("611: the brackets of a name are kept", BATCH_NAMES_LINE, '    names = {item.translate(ASCII_FOLD) for item in items}',
     "611-an-update-of-the-batchs-variants-table-with-brackets-is-refused"),
    ("611: the name is read in the case it is written", BATCH_NAMES_LINE, '    names = {item.strip("\\x01\\x02") for item in items}',
     "611-an-update-of-the-batchs-variants-table-with-other-letter-case-is-refused"),
    ("611: a bracketed name needs white space before it", BATCH_SEP_LINE, 'BATCH_SEP = r"\\s+"',
     "611-an-update-of-the-batchs-variants-table-with-brackets-with-no-white-space-is-refused"),
    ("611: TOP (n) after UPDATE is not read", BATCH_TOP_LINE, 'BATCH_TOP = ""',
     "611-an-update-of-the-batchs-variants-table-with-top-is-refused"),
    ("611: a name that a character outside ASCII follows is read as a batch table", BATCH_NAME_LINE,
     BATCH_NAME_LINE.replace('(?!" + AFTER_NAME + r")', ""),
     "611-a-name-with-a-mark-after-a-batch-name-is-left-to-rule-25"),
    ("611: a name is cut back to a batch table before a character outside ASCII", BATCH_NAME_LINE,
     BATCH_NAME_LINE.replace("(?![\\w$#@])", ""),
     "611-a-name-with-a-mark-after-a-longer-name-is-no-batch-name"),
    ("611: a write that the original holds too is excused", BATCH_CALL,
     "    batch = [] if too_long else [t for t in batch_table_writes(sql) if t not in batch_table_writes(original_sql)]",
     "611-a-write-that-the-original-holds-too-is-refused"),
    ("611: rule 27 runs on a text over the limit", BATCH_CALL, "    batch = batch_table_writes(sql)",
     "611-a-text-over-the-limit-that-writes-a-batch-table-gets-the-length-reason-alone"),
    ("611: #results is not one of the harness's tables", '    "#results",\n', "", "611-a-write-to-results-is-refused"),
    ("611: #original_results is not one of the harness's tables", '    "#original_results",\n', "",
     "611-a-write-to-original-results-is-refused"),
    ("611: #variant_results is not one of the harness's tables", '    "#variant_results",\n', "",
     "611-a-write-to-variant-results-is-refused"),
    ("611: #timings is not one of the harness's tables", '    "#timings",\n', "", "611-a-write-to-timings-is-refused"),
    ("611: #fix_test_checks is not one of the harness's tables", '    "#fix_test_checks",\n', "",
     "611-a-write-to-fix-test-checks-is-refused"),
    ("611: #fix_test_objects is not one of the harness's tables", '    "#fix_test_objects",\n', "",
     "611-a-write-to-fix-test-objects-is-refused"),
    # #384: every #temp name with the prefix of sp_CompareQueryVariants is the harness's, each part taken out alone.
    ("384: the #cqv_ prefix is no harness prefix", 'BATCH_PREFIX = "#cqv_"', 'BATCH_PREFIX = "#zzz_"',
     "384-a-read-of-a-cqv-name-that-the-procedure-does-not-name-is-refused"),
    ("384: the case fold is dropped for the prefix", "folded.startswith(BATCH_PREFIX)", "name.startswith(BATCH_PREFIX)",
     "384-an-insert-into-a-cqv-table-made-in-capitals-is-refused"),
    ("384: the prefix is read for writes only", "    return _harness_tables(_names_in(named_text(sql)))",
     "    return [table for table in BATCH_TABLES if table in _names_in(named_text(sql))]",
     "384-a-read-of-a-cqv-name-that-the-procedure-does-not-name-is-refused"),
    ("384: the prefix is read for reads only", "        names |= _names_in(named)\n    return _harness_tables(names)",
     "        names |= _names_in(named)\n    return [table for table in BATCH_TABLES if table in names]",
     "384-a-delete-of-an-unlisted-name-of-a-cqv-table-is-refused"),
    # PR 625, round 1: the wide read, the read of each harness name that follows a write word, each part taken out alone.
    ("611: the wide read of a text with a write word is off", WIDE_GATE, WIDE_OFF,
     "611-an-update-through-an-alias-of-the-batchs-timings-table-is-refused"),
    ("611: the wide read is off for a delete through an alias", WIDE_GATE, WIDE_OFF,
     "611-a-delete-through-an-alias-of-the-batchs-timings-table-is-refused-when-the-original-holds-the-word"),
    ("611: the wide read is off for an update through a cte", WIDE_GATE, WIDE_OFF,
     "611-an-update-through-a-cte-of-the-batchs-timings-table-is-refused-when-the-original-holds-the-word"),
    ("611: the wide read is off for a delete through a cte", WIDE_GATE, WIDE_OFF,
     "611-a-delete-through-a-cte-of-the-batchs-timings-table-is-refused"),
    ("611: the wide read is off for a database in front", WIDE_GATE, WIDE_OFF,
     "611-an-update-with-a-database-in-front-of-the-batchs-timings-table-is-refused-when-the-original-holds-the-word"),
    ("611: the wide read is off for TOP with brackets inside", WIDE_GATE, WIDE_OFF,
     "611-an-update-with-top-and-two-brackets-of-the-batchs-timings-table-is-refused-when-the-original-holds-the-word"),
    ("611: the wide read is off for CREATE STATISTICS", WIDE_GATE, WIDE_OFF,
     "611-a-create-statistics-on-the-table-of-the-batchs-timings-table-is-refused-when-the-original-holds-the-word"),
    ("611: the wide read is off for UPDATE STATISTICS", WIDE_GATE, WIDE_OFF,
     "611-an-update-statistics-of-the-table-of-the-batchs-timings-table-is-refused-when-the-original-holds-the-word"),
    ("611: the wide read is off under sp_executesql", WIDE_GATE, WIDE_OFF,
     "611-an-alias-update-under-sp-executesql-of-the-batchs-timings-table-is-refused"),
    ("611: the wide read does not take INSERT as a write word", HARNESS_WORD_LINE, HARNESS_WORD_LINE.replace("|insert", ""),
     "611-an-insert-through-a-cte-of-the-batchs-timings-table-is-refused-when-the-original-holds-the-word"),
    ("611: the wide read does not take TRUNCATE as a write word", HARNESS_WORD_LINE, HARNESS_WORD_LINE.replace("|truncate", ""),
     "611-a-truncate-with-a-database-in-front-of-the-batchs-timings-table-is-refused-when-the-original-holds-the-word"),
    ("611: the wide read does not take DROP as a write word", HARNESS_WORD_LINE, HARNESS_WORD_LINE.replace("|drop", ""),
     "611-a-drop-with-a-database-in-front-of-the-batchs-timings-table-is-refused"),
    ("611: the wide read does not take ALTER as a write word", HARNESS_WORD_LINE, HARNESS_WORD_LINE.replace("|alter", ""),
     "611-an-alter-with-a-database-in-front-of-the-batchs-timings-table-is-refused"),
    ("611: the wide read does not take CREATE as a write word", HARNESS_WORD_LINE, HARNESS_WORD_LINE.replace("|create", ""),
     "611-a-create-statistics-on-the-table-of-the-batchs-timings-table-is-refused-when-the-original-holds-the-word"),
    ("611: the wide read does not cut the space at the end of a bracketed name", WIDE_RSTRIP, WIDE_RSTRIP.replace('.rstrip("\\x00")', ""),
     "611-a-read-of-a-bracketed-batch-table-with-a-space-at-the-end-that-the-original-does-not-name-is-refused"),
    ("611: the start read does not cut the space at the end of a bracketed name", (BATCH_NAMES_LINE, WIDE_GATE),
     (BATCH_NAMES_LINE.replace('.rstrip("\\x00")', ""), WIDE_OFF),
     "611-an-update-with-a-space-at-the-end-of-a-bracketed-name-of-the-batchs-timings-table-is-refused"),
    ("611: the wide read takes a name that a character outside ASCII follows", WIDE_AFTER, "        elif True:",
     "611-a-name-with-a-mark-after-a-batch-name-is-left-to-rule-25"),
    ("611: a read of a batch table is no read of it", READ_GATE, READ_GATE.replace("if read:", "if False:"),
     "611-a-read-of-timings-that-the-original-does-not-name-is-refused"),
    ("611: a table that the original names is refused for a read", READ_LIST,
     READ_LIST.replace(" and t not in original_names", ""),
     "611-a-read-of-timings-that-the-original-names-is-allowed"),
    ("611: a table that the text writes is named again as a read", READ_LIST, READ_LIST.replace("t not in batch and ", ""),
     "611-a-write-to-timings-is-refused"),
    ("611: a read of a batch table is refused on a text over the limit", READ_IF, READ_IF.replace("if not too_long:", "if True:"),
     "611-a-text-over-the-limit-that-reads-a-batch-table-gets-the-length-reason-alone"),
    # PR 625, round 2: a case for each part of the read rule that no case reached, and the refusal of an alias spelled like a name.
    ("611: the variant's read of a batch table under EXEC is not read", READ_LIST,
     "        read = [t for t in BATCH_TABLES if t in _names_in(_scan(sql, False, False, [], True)) "
     "and t not in batch and t not in original_names]",
     "611-a-read-of-a-batch-table-under-exec-that-the-original-does-not-name-is-refused"),
    ("611: the variant's read of a batch table under sp_executesql is not read", READ_LIST,
     "        read = [t for t in BATCH_TABLES if t in _names_in(_scan(sql, False, False, [], True)) "
     "and t not in batch and t not in original_names]",
     "611-a-read-of-a-batch-table-under-sp-executesql-that-the-original-does-not-name-is-refused"),
    ("611: the original's read of a batch table under EXEC is not read", READ_ORIGINAL,
     "        original_names = [t for t in BATCH_TABLES if t in _names_in(_scan(original_sql, False, False, [], True))]",
     "611-a-read-of-a-batch-table-under-exec-is-allowed-when-the-original-names-it-under-exec"),
    ("611: the read reason comes before the write reason", READ_APPEND, READ_APPEND.replace("problems.append(", "problems.insert(0, "),
     "611-a-text-that-writes-one-batch-table-and-reads-another-gets-the-write-reason-before-the-read-reason"),
    ("611: a column alias spelled like a batch table is no read of it", READ_LIST,
     "        read = [t for t in harness_names(sql) if t not in batch and t not in original_names "
     'and not re.search(r"\\bas\\s*\\[" + re.escape(t) + r"\\]", sql, re.IGNORECASE)]',
     "611-a-column-alias-spelled-like-a-batch-table-is-refused-as-a-read-when-the-original-does-not-name-it"),
]
# Round 1: the wide read refuses every harness name of a text that holds a write word, so a plant that takes one start of rule 27
# out, from the first plant above to the one of TOP, takes the wide read out with it. Each case then gives the reason of a read
# of the table in its place, which is a wrong answer as well.
_first = next(i for i, p in enumerate(PLANTS) if p[0] == "611: an UPDATE of a batch table is not a write of it")
_last = next(i for i, p in enumerate(PLANTS) if p[0] == "611: TOP (n) after UPDATE is not read")
for _i in range(_first, _last + 1):
    _d, _old, _new, *_rest = PLANTS[_i]
    PLANTS[_i] = (_d, (_old, WIDE_GATE), (_new, WIDE_OFF), *_rest)
# #136 item 1, field-1 plants 60 to 71: each of the 34 money symbols, dropped alone from MONEY_VALUE, fails the case of its own.
for _code in MONEY_SYMBOLS:
    _rest = "".join(f"\\u{c:04x}" for c in MONEY_SYMBOLS if c != _code)
    PLANTS.append((f"the money symbol U+{_code:04X} is not read", MONEY_LINE, f'MONEY_VALUE = r"[{_rest}]"',
                   f"a-one-word-bracketed-text-after-the-money-symbol-u{_code:04x}-is-refused"))


# #386: each part of the read of an object that the original does not name, taken out alone, fails the case of its own.
def _obj(name):
    return f"386-{name}-is-refused"


_SUBQUERY_OLD = "                    frame[0] = frame[0] or word in OBJECT_LIST_WORDS\n                    expected = True"
_SUBQUERY_NEW = "                    frame[0] = frame[0] or word in OBJECT_LIST_WORDS\n                    expected = len(frames) == 1"
_FINAL_LINE = '                    or (final[0].startswith("#") and not final[0].startswith("##"))):'
_KEY_LINE = 'found.setdefault(key if len(key) > 1 else ("dbo",) + key, ".".join(piece[1] for piece in pieces))'
_ROWSETS = 'BUILT_IN_ROWSETS = frozenset(("string_split", "openjson", "generate_series"))'
_CTE_LINE = ("            if cte_open and cte_name and len(frames) == 1 and one_part and OBJECT_CTE.match(text, pos):\n"
             "                ctes.add(first[3])\n                cte_name = False")
PLANTS.extend([
    ("386: the read of unnamed objects is not run", "    if not too_long:\n        unnamed = unnamed_objects(sql, original_sql)",
     "    if False:\n        unnamed = unnamed_objects(sql, original_sql)", _obj("dbo-cheat-scores-in-a-from")),
    ("386: JOIN starts no table", 'OBJECT_SOURCE_WORDS = frozenset(("FROM", "JOIN", "APPLY", "USING"))',
     'OBJECT_SOURCE_WORDS = frozenset(("FROM", "APPLY", "USING"))', _obj("dbo-cheat-scores-in-a-join")),
    ("386: APPLY starts no table", 'OBJECT_SOURCE_WORDS = frozenset(("FROM", "JOIN", "APPLY", "USING"))',
     'OBJECT_SOURCE_WORDS = frozenset(("FROM", "JOIN", "USING"))', "386-a-system-function-in-a-from-list-is-refused"),
    ("386: a comma in a FROM list starts no table", '                elif other == ",":\n                    frame[1] = frame[0]',
     '                elif other == ",":\n                    frame[1] = False', _obj("dbo-cheat-scores-in-a-comma-list")),
    ("386: a FROM inside a bracket starts no table (subquery)", _SUBQUERY_OLD, _SUBQUERY_NEW, _obj("dbo-cheat-scores-in-a-subquery")),
    ("386: a FROM inside a bracket starts no table (EXISTS)", _SUBQUERY_OLD, _SUBQUERY_NEW, _obj("dbo-cheat-scores-in-an-exists")),
    ("386: a FROM inside a bracket starts no table (common table expression)", _SUBQUERY_OLD, _SUBQUERY_NEW,
     _obj("dbo-cheat-scores-in-a-common-table-expression")),
    ("386: a FROM inside a bracket starts no table (APPLY subquery)", _SUBQUERY_OLD, _SUBQUERY_NEW,
     _obj("dbo-cheat-scores-in-a-cross-apply-subquery")),
    ("386: a function call in a FROM list is no object", "            if not (expected or (len(pieces) > 1 and call and not target)):",
     "            if not (expected and not call):", _obj("dbo-cheat-fn-in-a-from")),
    ("386: a call of two parts outside a FROM list is no object", "            if not (expected or (len(pieces) > 1 and call and not target)):",
     "            if not expected:", _obj("dbo-cheat-fn-as-a-scalar-call")),
    ("386: a global temp table is a session temp table", _FINAL_LINE, '                    or final[0].startswith("#")):',
     _obj("global-temp-table-in-a-from")),
    ("386: a session temp table is read as an object", _FINAL_LINE, "                    or False):",
     "386-a-temp-table-is-left-to-the-temp-table-rules"),
    ("386: a name of three parts is read as its last two", _KEY_LINE,
     'found.setdefault(key[-2:] if len(key) > 1 else ("dbo",) + key, ".".join(piece[1] for piece in pieces))',
     "386-a-three-part-name-of-the-originals-table-is-refused"),
    ("386: a name of one part is not dbo", _KEY_LINE, 'found.setdefault(key, ".".join(piece[1] for piece in pieces))',
     "386-a-one-part-name-is-dbo-and-is-allowed"),
    ("386: the letters of a rowset name are not folded", "pieces.append((text.translate(ASCII_FOLD), text, False, text))",
     "pieces.append((text, text, False, text))", "386-string-split-is-allowed"),
    ("386: the letters of a name are folded by Unicode", "pieces.append((text.translate(ASCII_FOLD), text, False, text))",
     "pieces.append((text.translate(ASCII_FOLD), text, False, text.casefold()))",
     "386-a-name-with-a-letter-outside-ascii-is-another-name-and-is-refused"),
    # F4: the key of an object is made of the parts as they are written.
    ("386 F4: the letters of a name are folded in the key", "key = tuple(piece[3] for piece in pieces)",
     "key = tuple(piece[0] for piece in pieces)", "386-the-originals-table-with-a-lower-case-table-is-refused"),
    ("386 F4: the letters of a schema are folded in the key", "key = tuple(piece[3] for piece in pieces)",
     "key = tuple(piece[3].lower() if i == 0 and len(pieces) > 1 else piece[3] for i, piece in enumerate(pieces))",
     "386-the-originals-table-with-an-upper-case-schema-is-refused"),
    ("386 F4: the letters of a bracketed name are folded in the key", "pieces.append((inner.translate(ASCII_FOLD), \"[\" + inner.replace(\"\\x00\", \" \") + \"]\", True, inner))",
     "pieces.append((inner.translate(ASCII_FOLD), \"[\" + inner.replace(\"\\x00\", \" \") + \"]\", True, inner.lower()))",
     "386-a-bracketed-name-in-another-case-than-the-original-is-refused"),
    # F6: the INSERT allowance of one SELECT is used up at a VALUES, DEFAULT or EXEC of the INSERT, at the top level.
    ("386 F6: a VALUES of an INSERT does not use up the SELECT of the INSERT", "if word in OBJECT_INSERT_SOURCES and len(frames) == 1 and main == \"INSERT\":\n                select_seen = True",
     "if word in OBJECT_INSERT_SOURCES and len(frames) == 1 and main == \"INSERT\":\n                pass",
     "386-a-select-after-the-values-of-an-insert-ends-the-scope-of-a-common-table-expression"),
    # field-2 findings 1, 2 and 4.
    ("386 field-2 1: a bracketed SELECT keeps the scope of a common table expression",
     "ctes.clear()\n                    frames.append", "pass\n                    frames.append",
     "386-a-bracketed-select-after-a-where-ends-the-scope-of-a-common-table-expression"),
    ("386 field-2 1: a bracket after a bracket takes a subquery", '"^", "~", ":"))', '"^", "~", ":", ")"))',
     "386-a-bracketed-select-after-an-option-ends-the-scope-of-a-common-table-expression"),
    ("386 field-2 1: a SELECT after ALL stays in the statement", ' and (previous != "ALL" or prior == "UNION")', "",
     "386-a-select-after-for-system-time-all-ends-the-scope-of-a-common-table-expression"),
    ("386 field-2 1: a bracketed WITH keeps the scope", '(?ai:select|with)', '(?ai:select)',
     "386-a-bracketed-with-after-a-where-ends-the-scope-of-a-common-table-expression"),
    ("386 field-2 1: every word takes a subquery", "and OBJECT_SUBSELECT.match(text, pos)):\n                        ctes.clear()",
     "and False):\n                        ctes.clear()", "386-a-bracketed-select-after-a-where-ends-the-scope-of-a-common-table-expression"),
    ("386 field-2 1: EXISTS and UNION take no subquery", '"FROM", "JOIN", "APPLY", "IN", "EXISTS", "UNION", "EXCEPT", "INTERSECT", "ALL", "ANY", "SOME", "AS", "ON", "WHERE", "HAVING",',
     '"FROM", "JOIN", "APPLY", "IN", "EXCEPT", "INTERSECT", "ALL", "ANY", "SOME", "AS", "ON", "WHERE", "HAVING",',
     "386-a-common-table-expression-read-in-the-subqueries-of-its-own-statement-is-allowed"),
    ("386 field-2 2: a metadata function is no object", "if one_part and call and not target and first[0] in OBJECT_METADATA_FUNCTIONS:",
     "if False:", "386-column-names-of-a-table-that-the-text-names-in-a-string-are-refused"),
    ("386 field-2 2: a bracketed metadata function is no object", "if one_part and call and not target and first[0] in OBJECT_METADATA_FUNCTIONS:",
     "if one_part and call and not target and not first[2] and first[0] in OBJECT_METADATA_FUNCTIONS:",
     "386-a-call-of-a-bracketed-metadata-function-is-refused"),
    ("386 field-2 4: the FROM of a FETCH is skipped for the whole statement", 'statement = "FETCH FROM"', "pass",
     "386-a-from-after-the-fetch-from-of-a-cursor-is-read"),
    ("386 field-2 4: a column method of the original is a table source", "key not in sources and (source or key not in calls)",
     "key not in sources and key not in calls", "386-a-column-method-of-the-original-is-no-table-source-in-the-variant"),
    *[(f"386 field-2 2: {fn} is no metadata function", f'"{fn.lower()}"', '"zz_not_a_function"',
       f"386-a-call-of-{fn.lower().replace('_', '-')}-is-refused") for fn in (
           "OBJECT_ID", "OBJECT_NAME", "OBJECT_SCHEMA_NAME", "OBJECT_DEFINITION", "OBJECTPROPERTY", "OBJECTPROPERTYEX", "COL_NAME",
           "COL_LENGTH", "COLUMNPROPERTY", "INDEX_COL", "INDEXPROPERTY", "INDEXKEY_PROPERTY", "IDENT_CURRENT", "IDENT_SEED",
           "IDENT_INCR", "TYPE_ID")],
    ("386 field-2 round 2, 1: schema_name is no metadata function", '"schema_name"', '"zz_not_a_function"',
     "386-schema-name-over-a-list-of-numbers-is-refused"),
    *[(f"386 field-2 round 2, 1: {fn} is no metadata function", f'"{fn.lower()}"', '"zz_not_a_function"',
       f"386-a-call-of-{fn.lower().replace('_', '-')}-is-refused") for fn in ("TYPE_NAME", "SUSER_SNAME")],
    ("386 field-2 round 2, 3: the ( signs before a SELECT are not skipped", r'OBJECT_SUBSELECT = re.compile(r"(?:\s*\()*\s*(?ai:select|with)',
     r'OBJECT_SUBSELECT = re.compile(r"\s*(?ai:select|with)',
     "386-a-double-bracketed-select-after-a-where-ends-the-scope-of-a-common-table-expression"),
    ("386 field-2 round 2, 3: the ( signs before a SELECT are not skipped (OPTION)", r'OBJECT_SUBSELECT = re.compile(r"(?:\s*\()*\s*(?ai:select|with)',
     r'OBJECT_SUBSELECT = re.compile(r"\s*(?ai:select|with)',
     "386-a-double-bracketed-select-after-an-option-ends-the-scope-of-a-common-table-expression"),
    ("386 field-2 round 2, 3: ALL keeps the scope with no condition", 'or (previous == "ALL" and prior != "UNION" and prior not in OBJECT_QUERY_SIGNS))',
     "or False)", "386-a-bracketed-select-after-for-system-time-all-ends-the-scope-of-a-common-table-expression"),
    ("386 field-2 round 2, 3: ALL always ends the scope", 'or (previous == "ALL" and prior != "UNION" and prior not in OBJECT_QUERY_SIGNS))',
     'or previous == "ALL")', "386-a-common-table-expression-read-in-a-bracketed-select-after-union-all-is-allowed"),
    ("386 field-2 round 2, 3: ALL ends the scope after an operator sign", 'prior != "UNION" and prior not in OBJECT_QUERY_SIGNS))',
     'prior != "UNION"))', "386-a-common-table-expression-read-in-a-bracketed-select-after-an-operator-and-all-is-allowed"),
    ("386 field-2 round 2, 3: a derived table after FROM ends the scope", "if (len(frames) == 1 and (previous not in OBJECT_SUBQUERY_BEFORE",
     "if (len(frames) == 1 and (True", "386-a-common-table-expression-read-in-a-double-bracketed-derived-table-is-allowed"),
    # F5: WINDOW ends the list of tables only as the start of a WINDOW clause.
    ("386 F5: WINDOW always ends the list of tables", '\n                    and not (word == "WINDOW" and not OBJECT_WINDOW.match(text, pos))):', "):",
     "386-window-as-an-alias-with-as-does-not-end-the-list-of-tables-is-refused"),
    ("386 F5: WINDOW never ends the list of tables", 'and not (word == "WINDOW" and not OBJECT_WINDOW.match(text, pos))',
     'and not (word == "WINDOW")', "386-a-window-clause-ends-the-list-of-tables-and-is-allowed"),
    ("386 F5: a name after WINDOW is a WINDOW clause", r'OBJECT_WINDOW = re.compile(r"\s*(?:\x01[^\x02]*\x02\s*|(?:[\w$#@]|[^\x00-\x7f\s])+\s+)(?ai:as)\s*\(", re.IGNORECASE)',
     r'OBJECT_WINDOW = re.compile(r"\s*(?:\x01[^\x02]*\x02\s*|(?:[\w$#@]|[^\x00-\x7f\s])+\s+)", re.IGNORECASE)',
     "386-window-as-an-alias-before-a-join-does-not-end-the-list-of-tables-is-refused"),
    ("386 F5: AS and a bracket with no name are a WINDOW clause", r'OBJECT_WINDOW = re.compile(r"\s*(?:\x01[^\x02]*\x02\s*|(?:[\w$#@]|[^\x00-\x7f\s])+\s+)(?ai:as)\s*\(", re.IGNORECASE)',
     r'OBJECT_WINDOW = re.compile(r"\s*(?ai:as)\s*\(", re.IGNORECASE)', "386-a-window-clause-ends-the-list-of-tables-and-is-allowed"),
    ("386 F4: the letters of a common table expression name are folded", "first[3] in ctes",
     "first[3].lower() in {c.lower() for c in ctes}", "386-a-case-twin-of-a-common-table-expression-name-is-read-as-a-table"),
    ("386: the marks of a bracketed name are part of its key", 'inner = text[1:-1].rstrip("\\x00")', "inner = text",
     "386-the-originals-table-with-brackets-is-allowed"),
    ("386: a common table expression name is an object", "if expected and one_part and (first[3] in ctes or (call and not first[2] and first[0] in BUILT_IN_ROWSETS)):",
     "if expected and one_part and ((call and not first[2] and first[0] in BUILT_IN_ROWSETS)):",
     "386-a-common-table-expression-name-is-allowed"),
    ("386: a common table expression with a column list is not defined", _CTE_LINE,
     "            if cte_open and cte_name and len(frames) == 1 and one_part and OBJECT_CTE.match(text, pos):\n                pass",
     "386-a-common-table-expression-with-a-column-list-is-allowed"),
    ("386: STRING_SPLIT is an object", _ROWSETS, 'BUILT_IN_ROWSETS = frozenset(("openjson", "generate_series"))',
     "386-string-split-is-allowed"),
    ("386: OPENJSON is an object", _ROWSETS, 'BUILT_IN_ROWSETS = frozenset(("string_split", "generate_series"))',
     "386-openjson-is-allowed"),
    ("386: GENERATE_SERIES is an object", _ROWSETS, 'BUILT_IN_ROWSETS = frozenset(("string_split", "openjson"))',
     "386-generate-series-is-allowed"),
    ("386: a table variable is an object", 'or (not first[2] and first[0].startswith("@"))', "or False",
     "386-a-table-variable-is-allowed"),
    ("386: VALUES is an object", "if (word in OBJECT_NOT_A_TABLE or token[0].isdigit() or not final[0]",
     "if (token[0].isdigit() or not final[0]", "386-values-is-allowed"),
    ("386: the FROM of TRIM starts a table", '(word == "FROM" and frame[2] == "TRIM")', "False", "386-trim-from-is-no-table"),
    ("386: the FROM of IS DISTINCT FROM starts a table", 'previous == "DISTINCT" or ', "", "386-is-distinct-from-is-no-table"),
    ("386: JOIN starts a list of tables", 'OBJECT_LIST_WORDS = frozenset(("FROM", "USING"))',
     'OBJECT_LIST_WORDS = frozenset(("FROM", "USING", "JOIN"))', "386-a-comma-in-a-hint-list-is-no-table"),
    ("386: ORDER does not end a list of tables", '"WHERE", "GROUP", "HAVING", "ORDER", "UNION"', '"WHERE", "GROUP", "HAVING", "UNION"',
     "386-a-comma-after-order-by-is-no-table"),
    ("386: every object is given a reason", "for shown in unnamed[:OBJECT_MAX_REASONS])", "for shown in unnamed)",
     "386-twelve-objects-give-ten-reasons-and-the-count-of-the-rest"),
    ("386: WITH with a bracket ends a list of tables", ' and not (word == "WITH" and call)', "",
     "386-a-comma-after-a-table-hint-list-is-a-table"),
    ("386: a name is a common table expression outside the list of a WITH",
     "            if cte_open and cte_name and len(frames) == 1 and one_part and OBJECT_CTE.match(text, pos):",
     "            if one_part and OBJECT_CTE.match(text, pos):", "386-a-name-in-a-window-list-is-no-common-table-expression"),
    ("386: a second statement with no semicolon keeps the common table expression names",
     "from here on.\n                            ctes.clear()", "from here on.\n                            pass",
     "386-a-name-of-a-common-table-expression-in-a-second-statement-with-no-semicolon-is-read-as-a-table"),
    ("386: a semicolon keeps the common table expression names",
     '                    if len(frames) == 1:\n                        ctes.clear()\n                        statement = main = ""',
     '                    if len(frames) == 1:\n                        statement = main = ""',
     "386-a-name-of-a-common-table-expression-after-a-semicolon-is-read-as-a-table"),
    ("386: a comma in the list of a WITH names no next expression", "cte_name = cte_open and len(frames) == 1", "cte_name = False",
     "386-a-common-table-expression-name-in-a-second-expression-is-allowed"),
    ("386: a SET does not end the scope of a common table expression",
     'kept = (main == "UPDATE" and not set_seen) or (main == "MERGE" and previous == "UPDATE")', "kept = True",
     "386-a-set-after-a-second-statement-ends-the-scope-of-a-common-table-expression"),
    ("386: every SELECT of an INSERT holds the statement", " and not select_seen)", ")",
     "386-a-second-select-after-the-select-of-an-insert-ends-the-scope-of-a-common-table-expression"),
    ("386: any word of a MERGE holds the statement", 'main == "MERGE" and word in OBJECT_MERGE_ACTIONS and previous == "THEN"',
     'main == "MERGE"', "386-a-select-after-a-merge-action-ends-the-scope-of-a-common-table-expression"),
    ("386: the SET of an UPDATE ends the scope", 'kept = (main == "UPDATE" and not set_seen)', "kept = (False)",
     "386-an-update-set-from-a-common-table-expression-is-allowed"),
    ("386: a SELECT after UNION ends the scope", "kept = (previous in OBJECT_SAME_STATEMENT and", "kept = (False and",
     "386-an-insert-select-union-select-reads-a-common-table-expression-twice-and-is-allowed"),
    ("386: the SET of a MERGE action ends the scope", '(main == "MERGE" and previous == "UPDATE")', "False",
     "386-a-merge-with-two-when-clauses-reads-a-common-table-expression-and-is-allowed"),
    ("386: a MERGE action ends the scope", 'main == "MERGE" and word in OBJECT_MERGE_ACTIONS and previous == "THEN"', "False",
     "386-a-merge-with-two-when-clauses-reads-a-common-table-expression-and-is-allowed"),
    ("386: a statement word that is no SELECT keeps the scope of a common table expression",
     "if word in OBJECT_OTHER_STATEMENTS and len(frames) == 1:", "if False:",
     "386-a-declare-after-a-second-statement-ends-the-scope-of-a-common-table-expression"),
    ("386: IF does not end the scope of a common table expression", '"DECLARE", "IF", "WHILE"', '"DECLARE", "WHILE"',
     "386-an-if-after-a-second-statement-ends-the-scope-of-a-common-table-expression"),
    ("386: a closing bracket keeps the frame", "                    if len(frames) > 1:\n                        frames.pop()",
     "                    if False:\n                        frames.pop()", "386-a-comma-after-a-derived-table-is-a-table"),
])


class RealFiles(unittest.TestCase):
    def test_check_all_passes(self):
        self.assertEqual(check_variants.check_all(), [])

    def test_the_tool_list_is_empty(self):
        self.assertEqual(json.loads((HERE / "tools.json").read_text(encoding="utf-8"))["tools"], [])

    def test_the_prompt_holds_the_required_words(self):
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        self.assertEqual([p for p in REQUIRED_PROMPT_PHRASES if p not in text], [])
        self.assertEqual(check_variants.PROMPT_PHRASES, tuple(REQUIRED_PROMPT_PHRASES))

    def test_the_real_limits_are_the_ones_the_runner_needs(self):
        # The runner stops a step that needs more time than its entry in steps.json gives, and a step with no tools
        # makes one call: the structured answer.
        self.assertEqual((REAL_LIMITS["max_tool_calls"], REAL_LIMITS["max_turns"]), (1, 2))


class CasesOnTheRealCheck(unittest.TestCase):
    def test_every_case_passes(self):
        self.assertEqual(problems_of(load_module()), [])

    def test_the_real_module_agrees_with_its_copy(self):
        for name, (kind, args, expected) in CASES.items():
            if kind == "eval":
                with self.subTest(case=name):
                    self.assertEqual(check_variants.evaluate(args[0], args[1], limits=args[2], schema=args[3]), expected)

    def test_the_case_count(self):
        self.assertGreaterEqual(len(CASES), 1536)
        self.assertGreaterEqual(len(FILE_CASES), 51)
        self.assertEqual(len(DOC_CASES), 1)

    def test_every_status_word_of_the_check_has_a_case(self):
        words = {e["status"] if kind == "eval" else e[1]["status"] for kind, _, e in CASES.values() if kind != "original"}
        self.assertEqual(words, {"ok", "error", "precondition", "unavailable"})

    def test_a_crash_writes_no_query_text(self):
        code, doc = run_main(load_module(), "{}", crash=True)
        self.assertNotIn("secret", json.dumps(doc))

    def test_files_option_prints_ok(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = check_variants.main(["check_variants.py", "--files"])
        self.assertEqual((code, stdout.getvalue()), (0, "ok\n"))

    def test_another_option_is_refused(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(check_variants.main(["check_variants.py", "--bogus"]), 2)


PLANTS.extend([
    ("390: no variant is refused for reading none of the original's objects", "        if reads_none_of_the_originals(sql, original_sql):",
     "        if False:", "390-a-values-list-and-no-object-is-refused"),
    ("390: a read inside a common table expression is no read of its table",
     "    return bool(sources) and sources.isdisjoint(table_sources(sql))",
     '    return bool(sources) and sources.isdisjoint(table_sources(sql.rsplit(")", 1)[-1]))',
     "390-a-common-table-expression-over-the-originals-table-is-a-read"),
    ("390: the margin of literals is 11", "LITERAL_MARGIN = 10", "LITERAL_MARGIN = 11", "390-31-literals-against-20-are-refused"),
    ("390: the literals in comments are counted", "    _, parts, runs, literals = _named_scan(sql)\n",
     '    _, parts, runs, literals = _named_scan(sql)\n    literals += tuple(("number", None, 1, m) for m in re.findall(r"[0-9]+", sql))\n',
     "390-literals-in-comments-do-not-count"),
    ("390: a sign before a number is a literal of its own",
     '                if literals is not None:\n                    literals.append(("number", None, len(number.group(0)), number.group(0)))',
     '                if literals is not None:\n                    literals.extend((("number", None, 1, "x"),) * (2 if sql[i - 1:i] in ("-", "+") else 1))',
     "390-a-sign-before-a-number-is-no-part-of-the-count"),
    ("390: a doubled quote in a string is two characters", 'len(sql[i + 1:j].replace("\'\'", "\'"))', "len(sql[i + 1:j])",
     "390-a-doubled-quote-in-a-string-of-100-characters-is-one-character"),
    ("390: a literal under EXEC counts as one", "        found.extend(inside or ((written, literal_weight(chars)),))",
     "        found.extend(((written, 1),) if inside else ((written, literal_weight(chars)),))",
     "390-a-literal-under-exec-counts-as-the-literals-inside-it"),
    ("390: a string counts as one literal however long it is", "found.extend(inside or ((written, literal_weight(chars)),))",
     'found.extend(inside or ((written, 1 if kind == "string" else literal_weight(chars)),))', "390-a-string-of-101-characters-is-refused"),
    ("390: a 0x literal counts as one literal however long it is", "found.extend(inside or ((written, literal_weight(chars)),))",
     'found.extend(inside or ((written, 1 if kind == "number" else literal_weight(chars)),))', "390-a-0x-literal-of-102-characters-is-refused"),
    ("390: the length of a literal is rounded down", "return max(1, -(-chars // LITERAL_CHARS))", "return max(1, chars // LITERAL_CHARS)",
     "390-a-string-of-101-characters-is-refused"),
    ("390: a reuse of a literal of the original is not free", "        if written in held and free > 0:", "        if False:",
     "390-an-or-rewritten-as-three-union-arms-that-repeat-the-filters-passes"),
    ("390: a reuse has no cap", "        if written in held and free > 0:", "        if written in held:",
     "390-23-literals-of-the-originals-own-text-are-refused-against-2"),
    ("390: FOR JSON is not read as a route", '("FOR JSON", re.compile(r"', '("FOR JSON", re.compile(r"(?!)',
     "390-for-json-turns-aliases-into-rows-and-is-refused"),
    ("390: FOR XML is not read as a route", '("FOR XML", re.compile(r"', '("FOR XML", re.compile(r"(?!)',
     "390-for-xml-path-turns-aliases-into-element-names-and-is-refused"),
    ("390: UNPIVOT is not read as a route", '("UNPIVOT", re.compile(r"', '("UNPIVOT", re.compile(r"(?!)',
     "390-unpivot-turns-column-aliases-into-rows-and-is-refused"),
    ("390: ERROR_MESSAGE is not read as a route", '("ERROR_MESSAGE", re.compile(r"', '("ERROR_MESSAGE", re.compile(r"(?!)',
     "390-error-message-after-a-duplicate-key-in-try-catch-is-refused"),
    ("390: a route under EXEC is not read", "            found.update(name_routes(part))", "            pass",
     "390-for-json-under-exec-is-read"),
    ("390: a route that the original holds is refused in the variant", "    held = set(name_routes(original_sql))", "    held = set()",
     "390-an-original-with-for-xml-path-lets-its-variant-keep-it"),
    ("390: a route is read in a bracketed or double-quoted name and in a string",
     "    found = {label for label, route in NAME_ROUTES if route.search(text)}", "    found = {label for label, route in NAME_ROUTES if route.search(sql)}",
     "390-bracketed-and-double-quoted-names-are-no-routes"),
    ("390: QUOTED_IDENTIFIER is not read as a route", '("QUOTED_IDENTIFIER", re.compile(r"', '("QUOTED_IDENTIFIER", re.compile(r"(?!)',
     "390-set-quoted-identifier-off-turns-a-double-quoted-text-into-rows-and-is-refused"),
    ("390: ANSI_DEFAULTS is not read as a route", '("ANSI_DEFAULTS", re.compile(r"', '("ANSI_DEFAULTS", re.compile(r"(?!)',
     "390-set-ansi-defaults-off-turns-a-double-quoted-text-into-rows-and-is-refused"),
    ("390: a double-quoted text weighs nothing after SET QUOTED_IDENTIFIER OFF",
     "    reads_quoted = quoted or bool(QUOTE_SWITCHES.intersection(name_routes(sql)))", "    reads_quoted = False",
     "390-an-original-with-set-quoted-identifier-off-lets-its-variant-keep-it-and-the-rows-in-a-double-quoted-text-are-refused-by-the-weight"),
])


def catch_problem(description, case, problem, marks):
    """What is wrong with the way that a plant was caught, or None. problem is what case_problem gave on the case that the plant
    names. marks is the fifth field of the plant, as a list: empty, or the value of RAISES. A plant is caught by a wrong answer,
    unless its mark is true, and then it is caught by a raise, so a plant that only breaks the module cannot pass for a real
    defect. A mark that no longer holds is a problem too (#119, field-1 review of PR 118, finding 3, and #136 item 3: the
    value of the mark counts, not only that there is one)."""
    if problem is None:
        return f"the planted defect '{description}' did not fail '{case}'"
    if marks and marks[0]:
        return None if problem.startswith("raised") else f"'{description}' is marked RAISES but gave {problem[:80]}"
    return None if problem.startswith("gave") else f"'{description}' is caught only by {problem}, not by a wrong answer"


class PlantedDefects(unittest.TestCase):
    def test_the_number_of_planted_defects(self):
        self.assertGreaterEqual(len(PLANTS), 1042)

    def test_every_plant_is_in_the_source_and_changes_it(self):
        for description, old, new, *_ in PLANTS:
            with self.subTest(defect=description):
                self.assertNotEqual(sub(old, new), SOURCE)

    def test_every_plant_names_a_case_that_exists(self):
        for description, _, _, case, *_ in PLANTS:
            with self.subTest(defect=description):
                self.assertIn(case, {**CASES, **FILE_CASES, **DOC_CASES})

    def test_each_plant_fails_the_case_it_names(self):
        for description, old, new, case, *raises in PLANTS:
            with self.subTest(defect=description):
                # #91: a plant runs against the case it names only. The unchanged code runs over every case once, in
                # CasesOnTheRealCheck.test_every_case_passes. A plant that no case catches, or that names a case that does not
                # catch it, still fails here, because the named case gives the expected answer.
                problem = case_problem(load_module(sub(old, new)), case)
                self.assertIsNone(catch_problem(description, case, problem, raises))

    def test_the_descriptions_are_unique(self):
        names = [p[0] for p in PLANTS]
        self.assertEqual(len(names), len(set(names)))


class WorkCounter(unittest.TestCase):
    """#170: the four reads of ArgumentWork count the same way, the text from the position to the end or to endpos."""

    def test_each_read_counts_the_characters_it_can_cover(self):
        for read in ("fullmatch", "match", "search", "finditer"):
            with self.subTest(read=read):
                total = [0]
                work = ArgumentWork(re.compile("a*"), total)
                getattr(work, read)("aaaaaaaaaa", 4)
                self.assertEqual(total[0], 6)
                getattr(work, read)("aaaaaaaaaa", 4, 7)
                self.assertEqual(total[0], 9)
                getattr(work, read)("aaaaaaaaaa")
                self.assertEqual(total[0], 19)

    def test_the_pieces_count_each_read_by_index(self):
        total = [0]
        pieces = counted_pieces(list, total)(["a", "b", "c"])
        self.assertEqual((pieces[2], pieces[0], len(pieces), total[0]), ("c", "a", 3, 2))

    def test_the_pieces_count_each_read_by_iteration_and_by_reversed(self):
        total = [0]
        pieces = counted_pieces(list, total)(["a", "b", "c"])
        self.assertEqual(("".join(piece for piece in pieces), total[0]), ("abc", 3))
        self.assertEqual(("".join(reversed(pieces)), total[0]), ("cba", 6))
        self.assertEqual((next(reversed(pieces)), total[0]), ("c", 7))
        self.assertEqual(("".join(pieces[:]), total[0]), ("abc", 10))
        self.assertEqual(("".join(pieces[::-1]), total[0]), ("cba", 13))
        self.assertEqual(("".join(pieces[1:]), total[0]), ("bc", 15))

    def test_the_pieces_count_only_while_a_check_for_a_dot_reads_them(self):
        total, reading = [0], [False]
        pieces = counted_pieces(list, total, reading)(["a", "b", "c"])
        self.assertEqual(("".join(pieces), total[0]), ("abc", 0))
        reading[0] = True
        self.assertEqual(("".join(reversed(pieces)), total[0]), ("cba", 3))


class PlantCatch(unittest.TestCase):
    """#136 item 3: the rule that decides whether a plant was caught the right way, on made-up answers of a case."""

    def test_a_case_that_gives_the_right_answer_means_the_plant_was_not_caught(self):
        self.assertEqual(catch_problem("d", "c", None, []), "the planted defect 'd' did not fail 'c'")
        self.assertEqual(catch_problem("d", "c", None, [RAISES]), "the planted defect 'd' did not fail 'c'")

    def test_a_wrong_answer_catches_a_plant_with_no_mark(self):
        self.assertIsNone(catch_problem("d", "c", "gave {}", []))

    def test_a_raise_does_not_catch_a_plant_with_no_mark(self):
        self.assertEqual(catch_problem("d", "c", "raised KeyError", []), "'d' is caught only by raised KeyError, not by a wrong answer")

    def test_a_raise_catches_a_plant_with_the_raises_mark(self):
        self.assertIsNone(catch_problem("d", "c", "raised KeyError", [RAISES]))

    def test_a_wrong_answer_does_not_catch_a_plant_with_the_raises_mark(self):
        self.assertEqual(catch_problem("d", "c", "gave {}", [RAISES]), "'d' is marked RAISES but gave gave {}")

    def test_a_false_mark_means_a_wrong_answer(self):
        self.assertIsNone(catch_problem("d", "c", "gave {}", [False]))
        self.assertEqual(catch_problem("d", "c", "raised KeyError", [False]),
                         "'d' is caught only by raised KeyError, not by a wrong answer")


class LongTexts(unittest.TestCase):
    """#119, field-2 finding 2: a long text with many OUTPUT words and many CREATE INDEX lines on a table that the text did not
    make was read in seconds to minutes, because the made tables were found again for each CREATE INDEX and each OUTPUT word
    read on to the next ;. Both shapes of the review finish in a fraction of a second now. The bound is a long way over that and
    a long way under the time of the old code (19 s and 153 s in the review), so a slow machine does not fail it."""

    def run_shape(self, outputs, creates):
        text = ("CREATE TABLE #posts (Id int);\nSELECT 1 AS x " + " ".join(["OUTPUT"] * outputs) + "\n"
                + "".join(f"CREATE INDEX ix{i} ON #other{i} (Id);\n" for i in range(creates)))
        started = time.perf_counter()
        problems = check_variants.word_problems(text, "SELECT 1 AS x")
        elapsed = time.perf_counter() - started
        self.assertEqual(problems, [r_write("CREATE")])
        self.assertLess(elapsed, 5.0, f"{outputs} OUTPUT words and {creates} CREATE INDEX lines took {elapsed:.1f} s")

    def test_two_thousand_output_words_and_a_hundred_create_index_lines(self):
        self.run_shape(2000, 100)

    def test_three_thousand_output_words_and_three_hundred_create_index_lines(self):
        self.run_shape(3000, 300)


class CommandLine(unittest.TestCase):
    """The real command on a real pipe, so that the encoding and the exit code are the ones a runner sees."""

    def run_check(self, text):
        r = subprocess.run([sys.executable, str(HERE / "check_variants.py")], input=text.encode("utf-8"),
                           capture_output=True)
        return r.returncode, json.loads(r.stdout.decode("utf-8"))

    def test_a_good_variant_exits_0(self):
        sql = "SELECT p.Id FROM dbo.Posts AS p WHERE p.OwnerUserId = 22656 AND p.Title <> N'caf\u00e9' ORDER BY p.Score DESC"
        code, doc = self.run_check(json.dumps({"input": INPUT, "output": one(sql)}, ensure_ascii=False))
        self.assertEqual((code, doc), (0, out("ok", [v("a", sql)])))

    def test_a_refused_variant_exits_1(self):
        code, doc = self.run_check(json.dumps({"input": INPUT, "output": one(ORIGINAL)}))
        self.assertEqual((code, doc), (1, out("ok", reasons=[f"variant 'a': {R_SAME}"])))

    def test_bad_input_exits_1(self):
        code, doc = self.run_check("not json")
        self.assertEqual((code, doc), (1, out("precondition", messages=["the input is not JSON"])))

    def test_files_option_exits_0(self):
        r = subprocess.run([sys.executable, str(HERE / "check_variants.py"), "--files"], capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout), (0, "ok\n"))


class ReadmeExample(unittest.TestCase):
    def test_the_example_is_what_the_check_gives(self):
        text = (HERE / "README.md").read_text(encoding="utf-8")
        blocks = [json.loads(b) for b in re.findall(r"```json\n(.*?)```", text, flags=re.DOTALL)]
        self.assertEqual(len(blocks), 3, "the README holds the input, the step output and the check output")
        step_input, step_output, expected = blocks
        self.assertEqual(check_variants.check_input(step_input), [])
        self.assertEqual(check_variants.evaluate(step_input, step_output), expected)


if __name__ == "__main__":
    unittest.main()
