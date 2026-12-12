"""Tests for check_workflow.py. Run: python components/workflow-spec/test_check_workflow.py

Three kinds of test:

1. Every file in tests/valid/ is accepted, and every file in tests/refused/ is
   refused with exactly the reasons that FIXTURES lists for it. Each rule has one
   valid file and one refused file at least, and the refused file holds nothing
   but the problems of its rule.
2. Planted defects, one at a time. Each one is a rule that went wrong (a reason
   that is never given, or a file that is wrongly refused), written as a
   replacement for one function of the checker. PLANTS names the case that must
   catch it. The test fails if the case passes with the plant in place, because a
   case that passes a broken rule proves nothing.
3. The command line: the exit code, the status word and a file that cannot be read.
"""
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import check_workflow as cw  # noqa: E402

TESTS = os.path.join(HERE, "tests")
CHECKER = os.path.join(HERE, "check_workflow.py")

RULES = (
    "file-shape", "trigger", "entry-kind", "unique-id", "step-name", "tool-name", "on-false-word", "tries-only-on-step",
    "for-each-shape", "nested-for-each", "path-in", "path-in-trim", "path-when", "path-for-each", "path-key", "path-collect",
    "path-run-key", "path-report", "path-effect", "dollar-values", "section-order", "ledger-start-after", "approval-after",
    "engine-id",
)

# A refused file: its rule, and one text for each reason it must give. Each text is found in exactly one reason,
# and the file gives no other reason.
def loop_field(path):
    """The refusal of a field read after a loop id (#325), from `reads a field of` to the advice at the end. One text for every role."""
    return (f"{path} reads a field of each, which is a loop: its value is a list of the per-item results, "
            f"so {path} names nothing. Read each whole instead")


# What fits in each role of a ledger value, with the $ values that ledger_step takes there (#341): the advice of every refusal below.
LEDGER_FITS = {
    "run_key": "Read a field of a step's output that ran up to start_after (name.output.field), $run.<key>, $engine, $execution_id, "
               "$run_key or $run_at instead",
    "scheduled_for": "Read a field of a step's output that ran up to start_after (name.output.field), $run.<key> or $run_at instead",
    "started_by": "Read a field of a step's output that ran up to start_after (name.output.field) or $run.<key> instead",
    "effect": "Read a field of a step's output (name.output.field), $run.<key>, $engine, $execution_id, $run_key or $run_at instead",
}
NOW_AS_EFFECT_KEY = ("$now is a reading of the clock, and an engine can read it again on a pick-up or at finish_step, "
                     "so the effect gets another key and can run twice: give a $ value such as $run_at, a field of a step's output "
                     "or $run.<key>")


def ledger_loop(path, field):
    """The refusal of a loop id, bare or with a field, in a ledger start path or an effect key (#334): one value is needed there,
    and the advice names what fits in that role (field is run_key, scheduled_for, started_by or effect)."""
    what = "reads each, which is a loop" if path == "each" else "reads a field of each, which is a loop"
    advice = LEDGER_FITS[field]
    return (f"{path} {what}: its value is a list of the per-item results, and here one value is needed, "
            f"which ledger_step refuses as a list. {advice}")


def ledger_dollar(value, field):
    """The refusal of a $ value that ledger_step cannot take in a role (#341)."""
    head = {
        "run_key": "is not text the ledger step takes as a run key, which is 1 to 200 letters, digits and : . _ + - "
                   "(VALUE_RULE in engines/morning-check/ledger_step.py), so every start_run of the file would fail.",
        "scheduled_for": "is not a time with an offset, which the ledger step takes as a schedule time (tsql_time in "
                         "engines/morning-check/ledger_step.py), so every start_run of the file would fail.",
        "started_by": "is not one of schedule, manual or retry, the only words the ledger step takes as a starter (STARTED_BY in "
                      "engines/morning-check/ledger_step.py), so every start_run of the file would fail.",
        "effect": "is not text the ledger step takes as an effect key, which is 1 to 200 letters, digits and : . _ + - "
                  "(VALUE_RULE in engines/morning-check/ledger_step.py), so every begin_step of the file would fail.",
    }[field]
    return f"{value} {head} {LEDGER_FITS[field]}"


FIXTURES = {
    "file-shape": ("file-shape", [
        "file-shape: colour: is not a key of schema 1", "file-shape: report: is required and missing", "file-shape: schema: must be 1"]),
    "trigger": ("trigger", [
        "trigger: trigger: needs exactly one of schedule and poll_minutes, has 2", "trigger: trigger.manual: must be true or false"]),
    "entry-kind": ("entry-kind", [
        "entry-kind: parts[1] (1x): id must be letters", "entry-kind: parts[1] (1x): needs exactly one of step, tool, for_each and effect, has 2",
        "entry-kind: parts[1] (1x): colour is not a key of an entry"]),
    "unique-id": ("unique-id", ["unique-id: report[0] (gate): id gate is already used by"]),
    # GW38: an id of each engine's list, one nested in a loop, one that starts with _ and one of the numbered arms
    "engine-id": ("engine-id", [
        "engine-id: parts[1] (stopped): id stopped: the langgraph engine keeps this id for itself",
        "engine-id: parts[2] (each).do[0] (answer): id answer: the langgraph and windmill engines keep this id for themselves",
        "engine-id: report[0] (_x): id _x: the langgraph engine keeps this id for itself: a name that starts with _",
        "engine-id: report[1] (arm2_export): id arm2_export: the windmill engine keeps this id for itself: arm<N>_export",
        "engine-id: report[2] (Schedule): id Schedule: the n8n engine keeps this id for itself",
        # #277: a step that stops its list gets note_continues from the Windmill builder
        "engine-id: report[4] (note_continues): id note_continues: the windmill engine builds"]),
    "step-name": ("step-name", [
        "step-name: parts[0] (window): step 'no-such-step'", "step-name: ledger.step: step 'no-such-ledger'",
        "step-name: approval.decide: step 'no-such-decide'"]),
    "tool-name": ("tool-name", ["tool-name: parts[1] (list): tool 'get_nothing_at_all'"]),
    "on-false-word": ("on-false-word", ["on-false-word: parts[0] (window): on_false must be stop, go_on or end, got 'maybe'"]),
    "on-false-word--end": ("on-false-word", [
        "on-false-word: parts[1] (loop).do[0] (inner): on_false end is for a step entry", "on-false-word: parts[2] (probe): on_false end is for a step entry",
        "on-false-word: report[0] (write): on_false end is for a step entry"]),
    "tries-only-on-step": ("tries-only-on-step", [
        "tries-only-on-step: parts[1] (list): tries is only for a step entry",
        "tries-only-on-step: report[0] (write): tries must be a whole number of 1 or more, got 0"]),
    "for-each-shape": ("for-each-shape", [
        "for-each-shape: parts[1] (loopa): as must name the item", "for-each-shape: parts[2] (loopb): as window is also an id",
        "for-each-shape: parts[2] (loopb): do must be a list", "for-each-shape: parts[3] (plain): collect is only for a for_each entry"]),
    "nested-for-each": ("nested-for-each", ["nested-for-each: parts[1] (outer).do[0] (inner): a for_each inside a for_each"]),
    "path-in": ("path-in", [
        "path-in: parts[0] (window) in.window_end: nothing.output.end reads nothing, which is not an id",
        "path-in: parts[0] (window) in.flag: a constant is", "path-in: parts[0] (window) in.bad: 'a b' is not a path",
        "path-in: parts[0] (window) in.number: a path is text, got 5"]),
    "path-in--forward": ("path-in", ["path-in: parts[0] (window) in: gate.output reads gate, which does not run earlier"]),
    "path-in--inside-loop": ("path-in", [
        "path-in: parts[2] (build) in.gate: gate.output reads gate, which does not run earlier",
        "path-in: parts[2] (build) in.server: srv.server reads srv, which does not run earlier"]),
    # #276: the trimmed form of a loop, a value of a map in. Each reason names its key of in, so the text is found once.
    "path-in-trim": ("path-in-trim", [
        "path-in-trim: parts[5] (use) in.step: path window is not a loop",
        "path-in-trim: parts[5] (use) in.tool: path list is not a loop",
        "path-in-trim: parts[5] (use) in.keyed: path keyed is a loop with key",
        "path-in-trim: parts[5] (use) in.collected: path collected is a loop with collect",
        "path-in-trim: parts[5] (use) in.as_name: srv reads srv, which does not run earlier",
        "path-in-trim: parts[5] (use) in.dotted: path must be the id of a loop, got 'servers.output'",
        "path-in-trim: parts[5] (use) in.unknown: nothing reads nothing, which is not an id",
        "path-in-trim: parts[5] (use) in.number: path must be the id of a loop, got 5",
        "path-in-trim: parts[5] (use) in.dollar: path must be the id of a loop, got '$now'"]),
    "path-in-trim--names": ("path-in-trim", [
        "in.keep_unknown: keep 'nothing' starts with nothing, which is not the as name or an id of the do list",
        "in.keep_loop_id: keep 'servers' starts with servers, which is not the as name or an id of the do list",
        "in.keep_dotted: keep holds the name of one part of a record, got the dotted path 'srv.server'",
        "in.keep_empty: keep must be a non-empty list, got []",
        "in.keep_twice: keep names 'srv' twice",
        "in.keep_not_text: keep holds a name, got 5",
        "in.keep_not_list: keep must be a non-empty list, got 'srv'",
        "in.drop_unknown: drop 'nothing.output' starts with nothing, which is not the as name or an id of the do list",
        "in.drop_outside_keep: drop 'gate.output.detail' starts with gate, which keep leaves out",
        "in.drop_empty: drop must be a non-empty list, got []",
        "in.drop_twice: drop names 'gate.output' twice",
        "in.drop_bad_part: drop holds a dotted path of names, got 'gate..output'",
        "in.drop_bad_part: drop holds a dotted path of names, got 'gate.output.'",
        "in.drop_not_text: drop holds a dotted path of names, got ['gate']",
        "in.drop_not_list: drop must be a non-empty list, got 'gate.output'"]),
    "path-in-trim--shape": ("path-in-trim", [
        "in.neither: the trimmed form needs keep, drop or where",
        "in.extra_key: 'colour' is not a key of the trimmed form",
        "in.extra_only: 'colour' is not a key of the trimmed form", "in.extra_only: the trimmed form needs keep, drop or where"]),
    # #276: the `where` of the trimmed form
    "path-in-trim--where": ("path-in-trim", [
        "in.where_text: where is an object with the keys field and equals and no other, got 'srv.server'",
        "in.extra_key: where is an object with the keys field and equals and no other, got {",
        "in.no_equals: where is an object with the keys field and equals and no other, got {'field': 'srv.server'}",
        "in.field_one_name: where field is a dotted path of at least two names, got 'srv'",
        "in.field_not_text: where field is a dotted path of at least two names, got 5",
        "in.field_bad_part: where field is a dotted path of at least two names, got 'srv..server'",
        "in.field_unknown: where field 'nothing.server' starts with nothing, which is not the as name or an id of the do list",
        "in.field_loop_id: where field 'servers.server' starts with servers, which is not the as name or an id of the do list",
        "in.equals_no_dot: where equals is a path with a dot that is not a $ value, got 'window'",
        "in.equals_dollar: where equals is a path with a dot that is not a $ value, got '$run.window_end'",
        "in.equals_not_text: where equals is a path with a dot that is not a $ value, got 5",
        "in.equals_unreadable: srv.server reads srv, which does not run earlier",
        "in.equals_unknown: nothing.end reads nothing, which is not an id",
        "in.equals_loop_id: where equals 'servers.server' starts with servers, which is the id of a loop, not one value"]),
    "path-in-trim--whole-body": ("path-in-trim", [
        "path-in-trim: parts[3] (use) in: the trimmed form of a loop is the value of a key of a map in, not the whole body"]),
    "path-in-trim--whole-body-where": ("path-in-trim", [
        "path-in-trim: parts[3] (use) in: the trimmed form of a loop is the value of a key of a map in, not the whole body"]),
    "path-when": ("path-when", [
        "path-when: parts[2] (first): when list is a tool", "path-when: parts[3] (second): when third does not run earlier",
        "path-when: parts[4] (third): when nothing is not an id of this file"]),
    "path-for-each": ("path-for-each", [
        "path-for-each: parts[1] (early) for_each: late.output.items reads late, which does not run earlier",
        "path-for-each: parts[3] (unknown) for_each: nothing.output.items reads nothing, which is not an id"]),
    "path-key": ("path-key", ["path-key: parts[1] (each) key: gate.output.name reads gate, which does not run earlier"]),
    "path-collect": ("path-collect", ["path-collect: parts[1] (each): collect 'window' is not an id in this loop's do list"]),
    "path-run-key": ("path-run-key", ["path-run-key: ledger.run_key: gate.output.ledger_run_key reads gate, which does not run earlier"]),
    "path-run-key--schedule-fields": ("path-run-key", [
        "path-run-key: ledger.scheduled_for: gate.output.scheduled_for reads gate, which does not run earlier",
        "path-run-key: ledger.started_by: gate.output.started_by reads gate, which does not run earlier"]),
    "path-report": ("path-report", ["path-report: ledger.report: inner is inside a loop of report, which leaves no answer to send"]),
    "path-report--deeper": ("path-report", ["path-report: ledger.report: write.output is a path: finish_run sends the whole answer of write, so give write alone"]),
    "path-report--parts": ("path-report", ["path-report: ledger.report: window is in parts, not in report"]),
    "path-report--loop-item": ("path-report", ["path-report: ledger.report: item is an as name, not the id of a step in report"]),
    "path-report--now": ("path-report", ["path-report: ledger.report: '$now' is not the id of a step in report: give the id alone"]),
    "path-report--unknown": ("path-report", ["path-report: ledger.report: nothing is not an id of this file"]),
    "path-report--loop": ("path-report", ["path-report: ledger.report: each is a for_each, and finish_run sends the answer of a step"]),
    "section-order--ledger-keys": ("section-order", [
        "section-order: ledger.scheduled_for: write.output.scheduled_for reads write, which does not run earlier in this list or an outer one, and write is in report",
        "section-order: ledger.started_by: fixes.output.started_by reads fixes, which does not run earlier in this list or an outer one, and fixes is in then",
        "section-order: ledger.report: fixes is in then, which runs after report"]),
    "path-effect": ("path-effect", [
        "path-effect: parts[4] (gap): effect.around ['a', 'c'] must be one run",
        "path-effect: parts[5] (late_key) effect.key: gap.output.key reads gap, which does not run earlier",
        "path-effect: parts[6] (ahead): effect.around ['later'] must name entries of this list that run earlier"]),
    "dollar-values": ("dollar-values", [
        "dollar-values: parts[0] (window) in.home: $HOME is not a value of the file", "dollar-values: parts[0] (window) in.key: $run.nokey needs",
        "dollar-values: parts[0] (window) in.fields: $now has no fields", "dollar-values: parts[0] (window) in.bare: $run needs"]),
    "section-order": ("section-order", [
        "section-order: ledger.run_key: write.output.run_key reads write", "section-order: parts[1] (approvals) in: write.output reads write",
        "section-order: report[0] (write) in: fixes.output reads fixes"]),
    "ledger-start-after": ("ledger-start-after", ["ledger-start-after: ledger.start_after: write is not an entry of parts"]),
    "ledger-start-after--tool": ("ledger-start-after", ["ledger-start-after: ledger.start_after: requests is a tool"]),
    "approval-after": ("approval-after", ["approval-after: approval.after: list is a tool"]),
    "file-shape--schema-float": ("file-shape", ["schema: must be 1, got 1.0"]),
    "file-shape--schema-bool": ("file-shape", ["schema: must be 1, got True"]),
    "file-shape--workflow-empty": ("file-shape", ["workflow: must be a non-empty string, got ''"]),
    "file-shape--workflow-blank": ("file-shape", ["workflow: must be a non-empty string, got '  '"]),
    "file-shape--input-twice": ("file-shape", ["input: names a key twice"]),
    "file-shape--input-nested": ("file-shape", ["input: must be a list of key names, got [['a'], {'b': 1}]"]),
    "file-shape--input-newline": ("file-shape", ["input: must be a list of key names, got ['k\\n']"]),
    "file-shape--ledger-text": ("file-shape", [
        "ledger.step: must be a non-empty string, got 5", "ledger.start_after: must be a non-empty string, got 5",
        "ledger.scheduled_for: must be a non-empty string, got 5", "ledger.started_by: must be a non-empty string, got ''",
        "ledger.report: must be a non-empty string, got None"]),
    "file-shape--ledger-report-before-start": ("file-shape", ["ledger.report_before_start: must be true or false, got 1"]),
    "file-shape--approval-text": ("file-shape", ["approval.after: must be a non-empty string, got 5", "approval.check: must be a non-empty string, got 5", "approval.decide: must be a non-empty string, got 5"]),
    "file-shape--approval-then": ("file-shape", ["approval.then: must be a list of entries, got 'later'"]),
    "file-shape--deep": ("file-shape", ["file: lists and objects nest deeper than 32 levels"]),
    "trigger--cron-count": ("trigger", ["trigger.schedule: must be a cron line of five fields, got '0 7 * *'"]),
    "trigger--cron-chars": ("trigger", ["trigger.schedule: must be a cron line of five fields, got '0 7 * * M;N'"]),
    "trigger--cron-space": ("trigger", ["trigger.schedule: must be a cron line of five fields, got '0\\xa07 * * *'"]),
    "trigger--cron-newline": ("trigger", ["trigger.schedule: must be a cron line of five fields, got '0 7 * * *\\n'"]),
    "trigger--poll-low": ("trigger", ["trigger.poll_minutes: must be a whole number of 1 or more, got 0"]),
    "trigger--poll-bool": ("trigger", ["trigger.poll_minutes: must be a whole number of 1 or more, got True"]),
    "trigger--not-object": ("trigger", ["trigger: trigger: must be an object, got 'daily'"]),
    "trigger--key": ("trigger", ["trigger: trigger.colour: is not a key of a trigger"]),
    "entry-kind--empty-names": (("entry-kind", "step-name", "tool-name",), ["entry-kind: parts[1] (a): step must be a name", "entry-kind: parts[2] (b): tool must be a name", "step-name: parts[1] (a): step ''", "tool-name: parts[2] (b): tool ''"]),
    "entry-kind--newline-id": ("entry-kind", ["entry-kind: parts[1] (a\n): id must be letters, digits and _ and not start with a digit, got 'a\\n'"]),
    "unique-id--decide": ("unique-id", ["unique-id: parts[1] (decide): id decide is already used by the approval step"]),
    # #325: a field of a loop's value, as the whole body and as a key, in parts, in the do list of a later loop and in report
    "path-in--loop-field": ("path-in", [
        "path-in: parts[3] (whole) in: " + loop_field("each.x"),
        "path-in: parts[4] (keyed) in.records: " + loop_field("each.x"),
        "path-in: parts[5] (more).do[0] (inner_whole) in: " + loop_field("each.x"),
        "path-in: parts[5] (more).do[1] (inner_keyed) in.records: " + loop_field("each.x"),
        "path-in: report[0] (report_whole) in: " + loop_field("each.x"),
        "path-in: report[1] (report_keyed) in.records: " + loop_field("each.x")]),
    # #325: the same field of a loop's value, as the list of a for_each and as a key
    "path-for-each--loop-field": ("path-for-each", [
        "path-for-each: parts[3] (over_field) for_each: " + loop_field("each.x")]),
    "path-key--loop-field": ("path-key", [
        "path-key: parts[3] (keyed) key: " + loop_field("each.x")]),
    # #325 follow-up: the same refusal in the three ledger start paths and in an effect key
    "path-run-key--loop-field": ("path-run-key", [
        "path-run-key: ledger.run_key: " + ledger_loop("each.x", "run_key"),
        "path-run-key: ledger.scheduled_for: " + ledger_loop("each.x.y", "scheduled_for"),
        "path-run-key: ledger.started_by: " + ledger_loop("each.x", "started_by")]),
    "path-effect--loop-field": ("path-effect", [
        "path-effect: parts[3] (claim_effect) effect.key: " + ledger_loop("each.x", "effect"),
        "path-effect: parts[5] (more_effect) effect.key: " + ledger_loop("each.x.y", "effect")]),
    # #334: the whole loop is one list too, so a ledger start path and an effect key refuse it (in, for_each and key accept it)
    "path-run-key--loop-bare": ("path-run-key", [
        "path-run-key: ledger.run_key: " + ledger_loop("each", "run_key"),
        "path-run-key: ledger.scheduled_for: " + ledger_loop("each", "scheduled_for"),
        "path-run-key: ledger.started_by: " + ledger_loop("each", "started_by")]),
    "path-effect--loop-bare": ("path-effect", [
        "path-effect: parts[3] (claim_effect) effect.key: " + ledger_loop("each", "effect")]),
    "path-in--empty-key": ("path-in", ["path-in: parts[1] (a): in has an empty key"]),
    "path-in--newline": ("path-in", ["path-in: parts[1] (a) in: 'window.output\\n' is not a path"]),
    "path-when--not-id": ("path-when", ["path-when: parts[1] (a): when must be an id, got 5", "path-when: parts[2] (b): when must be an id, got 'window\\n'"]),
    "path-effect--shape": ("path-effect", [
        "parts[2] (x): effect has no key colour: its keys are", "parts[3] (y): effect.around is required",
        "parts[4] (z): effect is an object, got 'claim'"]),
    "path-effect--keys": ("path-effect", [
        "parts[2] (e1): effect.stale_after_seconds is required",
        "parts[4] (e2): effect.stale_after_seconds must be a whole number from 1 to 86400, got True",
        "parts[6] (e3): effect.stale_after_seconds must be a whole number from 1 to 86400, got 0",
        "parts[8] (e4): effect.take_over_stale must be 0 or 1, got 2",
        "parts[10] (e5): effect.prefix must be text",
        "parts[12] (e6): effect.step_name must be text",
        "parts[14] (e7): effect.stops is required",
        "parts[16] (e8): effect.stops.already_done must be an outcome word, got 'Not A Word'",
        "parts[18] (e9): effect.stops is {already_done, in_progress}, got {'already_done': 'done'}",
        "parts[20] (e10): effect.release_on must be a list of outcome words, got 'refused'",
        "parts[22] (e11): effect.release_on must be a list of outcome words, got ['refused', 5]"]),
    "path-effect--placement": ("path-effect", [
        "parts[2] (early_effect): effect.around starts at or before ledger.start_after (start)",
        "parts[5] (tool_effect): effect.step_name is required when the last of around (listing) is not a step",
        "parts[7] (when_effect): effect when must name an entry before the first of around",
        "parts[9] (in_effect): an effect entry has only id, effect and when, got in",
        "parts[10] (nothing_effect): effect.around ['nothing'] must name entries of this list that run earlier"]),
    "path-effect--around-empty": ("path-effect", ["path-effect: parts[1] (a): effect.around must be a list of ids, got []"]),
    "path-effect--around-self": ("path-effect", ["path-effect: parts[1] (me): effect.around ['me'] must name entries of this list that run earlier"]),
    "path-effect--gap-before-carrier": ("path-effect", [
        "parts[4] (note): effect.around ['claim', 'read'] must end at the entry just before this one",
        "parts[5] (short): effect.around ['claim'] must end at the entry just before this one"]),
    # An around entry that is skipped or goes on after a stop would send finish_step `finished` for an effect that did not run.
    "path-effect--around-when": ("path-effect", [
        "parts[3] (sub_effect): effect.around entry sub has a when", "parts[5] (alone_effect): effect.around entry alone has a when"]),
    "path-effect--around-go-on": ("path-effect", [
        "parts[2] (gate_effect): effect.around entry gate has on_false go_on", "parts[5] (pair_effect): effect.around entry second has on_false go_on"]),
    # GW37b: with ledger.report_before_start true, an effect in report is refused (a run that never started has no run to record in)
    "path-effect--report-before-start": ("path-effect", [
        "path-effect: report[1] (write_effect): an effect in report is refused when ledger.report_before_start is true"]),
    # An effect in the do list of a loop is refused by every engine, in parts and in report: a retried item would claim its key again.
    "path-effect--loop": ("path-effect", [
        "path-effect: parts[1] (each).do[1] (note_effect): an effect inside a loop is refused by every engine",
        "path-effect: report[0] (more).do[1] (second_effect): an effect inside a loop is refused by every engine"]),
    # finish_run has ended the run before approval.then runs, so the begin_step of an effect there fails every time.
    "path-effect--approval-then": ("path-effect", [
        "path-effect: approval.then[1] (apply_effect): an effect in approval.then is refused: finish_run has already ended the run"]),
    "file-shape--report-morning-check": ("file-shape", ["file-shape: ledger.report: is required for workflow morning-check"]),
    "file-shape--report-oncall": ("file-shape", ["file-shape: ledger.report: is required for workflow oncall"]),
    "path-run-key--now": ("path-run-key", [
        "path-run-key: ledger.run_key: $now is a reading of the clock", "path-run-key: ledger.scheduled_for: $now is the clock, not a schedule time",
        "path-run-key: ledger.started_by: $now is the clock, not a starter"]),
    "path-run-key--engine": ("path-run-key", ["path-run-key: ledger.started_by: " + ledger_dollar("$engine", "started_by")]),
    # #341: a $ value that ledger_step cannot take in a role, one file for each role (an effect key has only the one)
    "path-run-key--dollar-run-key": ("path-run-key", ["path-run-key: ledger.run_key: " + ledger_dollar("$resume_url", "run_key")]),
    "path-run-key--dollar-scheduled-for": ("path-run-key", [
        "path-run-key: ledger.scheduled_for: " + ledger_dollar("$execution_id", "scheduled_for")]),
    "path-run-key--dollar-started-by": ("path-run-key", ["path-run-key: ledger.started_by: " + ledger_dollar("$run_at", "started_by")]),
    "path-effect--dollar": ("path-effect", [
        "path-effect: parts[2] (claim_effect) effect.key: " + ledger_dollar("$resume_url", "effect")]),
    # $now as an effect key is refused with its own reason
    "path-effect--now": ("path-effect", [
        "path-effect: parts[2] (claim_effect) effect.key: " + NOW_AS_EFFECT_KEY]),
    "dollar-values--ledger-now-fields": ("dollar-values", [
        "dollar-values: ledger.run_key: $now has no fields", "dollar-values: ledger.scheduled_for: $nowx is not a value of the file"]),
    "dollar-values--empty-field": ("dollar-values", ["dollar-values: parts[0] (window) in: $now has no fields"]),
    "ledger-start-after--loop": ("ledger-start-after", ["ledger-start-after: ledger.start_after: inner is not an entry of parts: in report, in approval.then or inside a loop"]),
    "ledger-start-after--unknown": ("ledger-start-after", ["ledger-start-after: ledger.start_after: nothing is not an entry of parts: not an id of this file"]),
    # LangGraph refuses a start_after step that is skipped by a when or that goes on or ends after a stop: start_run runs only after it continues
    "ledger-start-after--go-on": ("ledger-start-after", ["ledger-start-after: ledger.start_after: claim has on_false go_on or end or a when"]),
    "ledger-start-after--end": ("ledger-start-after", ["ledger-start-after: ledger.start_after: claim has on_false go_on or end or a when"]),
    "ledger-start-after--when": ("ledger-start-after", ["ledger-start-after: ledger.start_after: claim has on_false go_on or end or a when"]),
}


def load(kind, name):
    with open(os.path.join(TESTS, kind, name + ".json"), encoding="utf-8") as handle:
        return json.load(handle)


def names_in(kind):
    return sorted(name[:-5] for name in os.listdir(os.path.join(TESTS, kind)) if name.endswith(".json"))


STEPS, TOOLS = cw.load_names()


def check(doc):
    # The names are read on each call, so a plant on the names files shows.
    steps, tools = cw.load_names()
    return cw.evaluate(doc, steps, tools)


def rules_of(rule):
    """The rule of a FIXTURES entry as a tuple: a file may hold reasons of more than one rule, as an empty step name does."""
    return (rule,) if isinstance(rule, str) else tuple(rule)


def run_main(argv, names=(STEPS, TOOLS)):
    """The command line in this process: the exit code and the answer."""
    out = io.StringIO()
    code = cw.main(["check_workflow.py", *argv], out, names=names)
    return code, json.loads(out.getvalue())


def cli_two_arguments():
    path = os.path.join(TESTS, "valid", "trigger.json")
    code, answer = run_main([path, path])
    if (code, answer["status"], answer["continue"]) != (1, "precondition", False):
        return [f"two arguments gave {code} {answer}"]
    return []


def cli_names_file_of_the_wrong_shape():
    problems = []
    path = os.path.join(TESTS, "valid", "trigger.json")
    with tempfile.TemporaryDirectory() as folder:
        for text in ("[]", "{}", '{"steps": 5}', '{"steps": [5]}', '{"steps": [{"title": "x"}]}'):
            names_file = os.path.join(folder, "steps.json")
            with open(names_file, "w", encoding="utf-8") as handle:
                handle.write(text)
            with mock.patch.object(cw, "STEPS_FILE", names_file):
                code, answer = run_main([path], names=None)
            if (code, answer["status"]) != (1, "precondition"):
                problems.append(f"a names file {text} gave {code} {answer['status']}")
    return problems


def cli_nesting_too_deep():
    """JSON too deep for the parser, and a parsed file with 3000 loops in loops: a reason of file-shape, not status error."""
    problems = []
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "deep.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("[" * 100000 + "]" * 100000)
        code, answer = run_main([path])
    reasons = answer["reasons"]
    if (code, answer["status"], answer["continue"], len(reasons)) != (1, "ok", False, 1) or not reasons[0].startswith("file-shape: file: "):
        problems.append(f"JSON 100000 deep gave {code} {answer['status']} {reasons}")
    doc = {"schema": 1, "workflow": "w", "trigger": {"manual": True}, "ledger": {}, "report": [], "parts": []}
    inner = doc["parts"]
    for level in range(3000):
        loop = {"id": f"l{level}", "for_each": "$run_at", "as": f"i{level}", "do": []}
        inner.append(loop)
        inner = loop["do"]
    reasons = check(doc)
    if len(reasons) != 1 or not reasons[0].startswith("file-shape: file: "):
        problems.append(f"3000 loops in loops gave {len(reasons)} reasons")
    return problems


CLI_CASES = {
    "two-arguments": cli_two_arguments,
    "names-file-of-the-wrong-shape": cli_names_file_of_the_wrong_shape,
    "nesting-too-deep": cli_nesting_too_deep,
}


def case_problems(case):
    """Why one case fails: a valid file that is refused, a refused file whose reasons are not the listed ones, or a command line
    case that does not hold. A case that raises fails. Empty when it holds."""
    kind, name = case.split("/")
    if kind == "cli":
        try:
            return CLI_CASES[name]()
        except Exception as error:
            return [f"raised {type(error).__name__}: {error}"]
    try:
        reasons = check(load(kind, name))
    except Exception as error:
        return [f"raised {type(error).__name__}: {error}"]
    if kind == "valid":
        return list(reasons)
    rule, texts = FIXTURES[name]
    problems = []
    for text in texts:
        found = [r for r in reasons if text in r]
        if len(found) != 1:
            problems.append(f"{len(found)} reasons hold {text!r}")
    if len(reasons) != len(texts):
        problems.append(f"{len(reasons)} reasons, expected {len(texts)}: {reasons}")
    for r in reasons:
        if not any(r.startswith(each + ": ") for each in rules_of(rule)):
            problems.append(f"a reason of another rule than {rule}: {r}")
    return problems


def all_cases():
    return ([f"valid/{name}" for name in names_in("valid")] + [f"refused/{name}" for name in names_in("refused")]
            + [f"cli/{name}" for name in CLI_CASES])


def all_problems():
    found = []
    for case in all_cases():
        found += [f"{case}: {p}" for p in case_problems(case)]
    return found


# ---------------------------------------------------------------- the plants


def dropping(target, text):
    """The rule with one reason removed: it no longer finds that problem."""
    real = getattr(cw, target)

    def planted(*args, **kwargs):
        return [r for r in real(*args, **kwargs) if text not in r]

    return planted


def read_path_lets_loop_through(path, scope, ctx, where, role):
    """read_path of #333: a field after a loop id is refused in every role, the whole loop is let through in every role."""
    found = cw.resolve_path(path, scope, ctx, where, role)
    if found or not isinstance(path, str) or path.startswith("$") or "." not in path:
        return found
    root = path.split(".")[0]
    if scope.get(root) == "for_each":
        return [cw.reason(role, where, loop_field(path))]
    return found


def engine_ids_outside_loops(doc):
    """check_engine_ids as a first round might have read it: the entries of the sections' own lists, not those of a loop's do list."""
    return [r for r in REAL_CHECK_ENGINE_IDS(doc) if ".do[" not in r]


REAL_CHECK_ENGINE_IDS = cw.check_engine_ids


def any_readable_path(doc, ctx):
    """The check of the first round of #208: ledger.report was any path readable at the end of report, parts ids included."""
    ledger = doc.get("ledger")
    if not isinstance(ledger, dict) or not (isinstance(ledger.get("report"), str) and ledger["report"]):
        return []
    scope = cw.outer_scope(doc, "report")
    entries = cw.list_of_section(doc, "report")
    scope.update(cw.scope_at(entries, len(entries), {}))
    ctx.current_section = "report"
    return cw.resolve_path(ledger["report"], scope, ctx, "ledger.report", "path-report")


def every_sibling_readable(entries, index):
    return {e["id"]: cw.kind_of(e) for e in entries if isinstance(e, dict) and isinstance(e.get("id"), str)}


REAL_EXPORTS_OF = cw.exports_of


def loop_ids_exported(entry):
    names = REAL_EXPORTS_OF(entry)
    for inner in cw.entries_of(entry.get("do")):
        names += REAL_EXPORTS_OF(inner)
    return names


NO_PROBLEMS = lambda *args, **kwargs: []  # noqa: E731


class AnchoredMatch:
    """The id and cron patterns as they were: `^...$` with match, which accepts one trailing newline."""

    def __init__(self, pattern):
        self.pattern = re.compile(pattern)

    def fullmatch(self, text):
        return self.pattern.match(text)


OLD_IDENT = AnchoredMatch(r"^[A-Za-z_][A-Za-z0-9_]*$")
OLD_CRON_FIELD = AnchoredMatch(r"^[0-9A-Za-z*/,-]+$")


class UnfilteredContext(cw.Context):
    """The Context that did set() of the whole input list, so that a list or an object in it is a crash."""

    def __init__(self, doc):
        super().__init__({key: value for key, value in doc.items() if key != "input"})
        keys = doc.get("input")
        self.input_keys = set(keys) if isinstance(keys, list) else set()


def without_text_keys(label):
    """object_keys_problems that does not test the text keys of one object."""
    real = cw.object_keys_problems

    def planted(rule, found_label, value, keys, text_keys, optional=()):
        return real(rule, found_label, value, keys, () if found_label == label else text_keys, optional)

    return planted


def decide_not_reserved(doc):
    """check_unique_ids on a file without its approval, so that `decide` is not taken."""
    return REAL_CHECK_UNIQUE_IDS({key: value for key, value in doc.items() if key != "approval"})


def effect_extra_keys_ignored(entry, *rest):
    effect = entry.get("effect")
    if isinstance(effect, dict):
        entry = {**entry, "effect": {key: value for key, value in effect.items() if key in cw.EFFECT_KEYS}}
    return REAL_CHECK_EFFECT(entry, *rest)


def effect_may_name_the_carrier(entry, index, *rest):
    return REAL_CHECK_EFFECT(entry, index + 1, *rest)


def old_dollar_value_problem(path, input_keys):
    """dollar_value_problem when the text after the dot, not the dot, tells a field."""
    root, _, rest = path.partition(".")
    if root in cw.DOLLAR_VALUES:
        return None if not rest else f"{root} has no fields"
    return REAL_DOLLAR_VALUE_PROBLEM(path, input_keys)


def unreadable_by_role(name, ctx, where, role, text):
    """unreadable that never tells section-order."""
    return cw.reason(role, where, text)


def old_cron_fields(value):
    return value.split() if isinstance(value, str) else []


REAL_CHECK_UNIQUE_IDS = cw.check_unique_ids
REAL_CHECK_EFFECT = cw.check_effect
REAL_DOLLAR_VALUE_PROBLEM = cw.dollar_value_problem

# (rule, what went wrong, target in check_workflow, replacement, the case that must catch it)
PLANTS = [
    ("file-shape", "a key of another schema is accepted", "check_file_shape", dropping("check_file_shape", "is not a key of schema 1"), "refused/file-shape"),
    ("file-shape", "a schema other than 1 is accepted", "check_file_shape", dropping("check_file_shape", "must be 1"), "refused/file-shape"),
    ("file-shape", "a missing required key is accepted", "check_file_shape", dropping("check_file_shape", "is required and missing"), "refused/file-shape"),
    ("trigger", "both a schedule and poll_minutes are accepted", "check_trigger", dropping("check_trigger", "needs exactly one"), "refused/trigger"),
    ("trigger", "manual as text is accepted", "check_trigger", dropping("check_trigger", "must be true or false"), "refused/trigger"),
    ("entry-kind", "a step and a tool in one entry are accepted", "check_entry_kind", dropping("check_entry_kind", "needs exactly one"), "refused/entry-kind"),
    ("entry-kind", "an id that starts with a digit is accepted", "check_entry_kind", dropping("check_entry_kind", "id must be"), "refused/entry-kind"),
    ("entry-kind", "an unknown key of an entry is accepted", "check_entry_kind", dropping("check_entry_kind", "is not a key of an entry"), "refused/entry-kind"),
    ("unique-id", "a second entry with the same id is accepted", "check_unique_ids", NO_PROBLEMS, "refused/unique-id"),
    ("step-name", "a step that is not in steps.json is accepted", "check_step_name", NO_PROBLEMS, "refused/step-name"),
    ("step-name", "the step of the ledger is not looked up", "check_names", dropping("check_names", "ledger.step"), "refused/step-name"),
    ("step-name", "the decide step of the approval is not looked up", "check_names", dropping("check_names", "approval.decide"), "refused/step-name"),
    ("tool-name", "a tool that is not in the tools files is accepted", "check_tool_name", NO_PROBLEMS, "refused/tool-name"),
    ("tool-name", "tools-investigation.json is not read", "TOOLS_FILES", cw.TOOLS_FILES[:1], "valid/tool-name"),
    ("on-false-word", "any word is accepted for on_false", "check_on_false", NO_PROBLEMS, "refused/on-false-word"),
    ("on-false-word", "go_on is refused", "ON_FALSE_WORDS", ("stop",), "valid/on-false-word"),
    ("on-false-word", "end is refused", "ON_FALSE_WORDS", ("stop", "go_on"), "valid/on-false-word"),
    ("on-false-word", "end inside a loop, on a tool or in report is accepted", "check_on_false", dropping("check_on_false", "on_false end is for"),
     "refused/on-false-word--end"),
    ("tries-only-on-step", "tries on a tool is accepted", "check_tries", dropping("check_tries", "only for a step"), "refused/tries-only-on-step"),
    ("tries-only-on-step", "tries of 0 is accepted", "check_tries", dropping("check_tries", "whole number"), "refused/tries-only-on-step"),
    ("for-each-shape", "a loop with no `as` is accepted", "check_for_each_shape", dropping("check_for_each_shape", "must name the item"), "refused/for-each-shape"),
    ("for-each-shape", "an `as` that is also an id is accepted", "check_for_each_shape", dropping("check_for_each_shape", "is also an id"), "refused/for-each-shape"),
    ("for-each-shape", "collect on a step entry is accepted", "check_for_each_shape", dropping("check_for_each_shape", "only for a for_each"), "refused/for-each-shape"),
    ("nested-for-each", "a loop inside a loop is accepted", "check_nested_for_each", NO_PROBLEMS, "refused/nested-for-each"),
    ("path-in", "the paths of in are not checked", "check_in", NO_PROBLEMS, "refused/path-in"),
    ("path-in", "a constant with other keys is accepted", "check_in", dropping("check_in", "a constant is"), "refused/path-in"),
    ("path-in", "an entry reads one that runs after it", "readable_in_list", every_sibling_readable, "refused/path-in--forward"),
    ("path-in", "an entry reads the ids inside a loop", "exports_of", loop_ids_exported, "refused/path-in--inside-loop"),
    # #276: the trimmed form of a loop in a map in
    ("path-in-trim", "the trimmed form is not checked", "check_trim", NO_PROBLEMS, "refused/path-in-trim"),
    ("path-in-trim", "the trimmed form is refused as a constant", "check_trim", lambda *args, **kwargs: ["path-in-trim: x: refused"], "valid/path-in-trim"),
    ("path-in-trim", "a step is taken for a loop", "check_trim", dropping("check_trim", "is not a loop"), "refused/path-in-trim"),
    ("path-in-trim", "a loop with key is accepted", "check_trim", dropping("check_trim", "with key"), "refused/path-in-trim"),
    ("path-in-trim", "a loop with collect is accepted", "check_trim", dropping("check_trim", "with collect"), "refused/path-in-trim"),
    ("path-in-trim", "a path with a dot is accepted", "check_trim", dropping("check_trim", "must be the id of a loop"), "refused/path-in-trim"),
    ("path-in-trim", "a keep name that is neither as nor a do id is accepted", "trim_list_problems", dropping("trim_list_problems", "not the as name"), "refused/path-in-trim--names"),
    ("path-in-trim", "a dotted keep name is accepted", "trim_list_problems", dropping("trim_list_problems", "holds the name of one part"), "refused/path-in-trim--names"),
    ("path-in-trim", "an empty list is accepted", "trim_list_problems", dropping("trim_list_problems", "non-empty list"), "refused/path-in-trim--names"),
    ("path-in-trim", "a repeated name is accepted", "trim_list_problems", dropping("trim_list_problems", "twice"), "refused/path-in-trim--names"),
    ("path-in-trim", "a drop outside keep is accepted", "trim_list_problems", dropping("trim_list_problems", "keep leaves out"), "refused/path-in-trim--names"),
    ("path-in-trim", "a key besides path, keep and drop is accepted", "check_trim", dropping("check_trim", "is not a key of the trimmed form"), "refused/path-in-trim--shape"),
    ("path-in-trim", "a form with none of keep, drop and where is accepted", "check_trim", dropping("check_trim", "needs keep, drop or where"), "refused/path-in-trim--shape"),
    ("path-in-trim", "the form as the whole body is accepted", "check_in", dropping("check_in", "not the whole body"), "refused/path-in-trim--whole-body"),
    ("path-in-trim", "a where as the whole body is accepted", "check_in", dropping("check_in", "not the whole body"), "refused/path-in-trim--whole-body-where"),
    ("path-in-trim", "a where that is not an object with field and equals is accepted", "check_trim", dropping("check_trim", "where is an object"), "refused/path-in-trim--where"),
    ("path-in-trim", "a where field of one name is accepted", "check_trim", dropping("check_trim", "at least two names"), "refused/path-in-trim--where"),
    ("path-in-trim", "a where field outside the loop is accepted", "check_trim", dropping("check_trim", "where field 'nothing.server'"), "refused/path-in-trim--where"),
    ("path-in-trim", "a where equals that is no path with a dot is accepted", "check_trim", dropping("check_trim", "where equals is a path with a dot"), "refused/path-in-trim--where"),
    ("path-in-trim", "a where equals that is unreadable here is accepted", "check_trim", dropping("check_trim", "reads srv"), "refused/path-in-trim--where"),
    ("path-in-trim", "a where equals that names nothing is accepted", "check_trim", dropping("check_trim", "reads nothing"), "refused/path-in-trim--where"),
    ("path-in-trim", "a where equals that reads a loop is accepted", "check_trim", dropping("check_trim", "which is the id of a loop"), "refused/path-in-trim--where"),
    ("path-when", "when is not checked", "check_when", NO_PROBLEMS, "refused/path-when"),
    ("path-when", "when may name a tool", "check_when", dropping("check_when", "only a step has a continue"), "refused/path-when"),
    ("path-for-each", "the path of for_each is not checked", "check_for_each_path", NO_PROBLEMS, "refused/path-for-each"),
    ("path-key", "key is not checked", "check_key", NO_PROBLEMS, "refused/path-key"),
    ("path-collect", "collect may name an id outside the loop", "check_collect", NO_PROBLEMS, "refused/path-collect"),
    ("path-run-key", "run_key is not checked", "check_run_key", NO_PROBLEMS, "refused/path-run-key"),
    ("path-run-key", "$now is accepted in the ledger start keys", "check_run_key", dropping("check_run_key", "clock"), "refused/path-run-key--now"),
    ("path-run-key", "$engine is accepted in started_by", "check_run_key", dropping("check_run_key", "is not one of schedule, manual or retry"), "refused/path-run-key--engine"),
    # #341: each role takes only the $ values that ledger_step takes there
    ("path-run-key", "$resume_url is accepted as a run key", "check_run_key", dropping("check_run_key", "is not text the ledger step takes as a run key"), "refused/path-run-key--dollar-run-key"),
    ("path-run-key", "a $ value that is not a time is accepted as a schedule time", "check_run_key", dropping("check_run_key", "is not a time with an offset"), "refused/path-run-key--dollar-scheduled-for"),
    ("path-run-key", "$run_at is accepted as a starter", "check_run_key", dropping("check_run_key", "is not one of schedule, manual or retry"), "refused/path-run-key--dollar-started-by"),
    ("path-effect", "$resume_url is accepted as an effect key", "check_effect", dropping("check_effect", "is not text the ledger step takes as an effect key"), "refused/path-effect--dollar"),
    ("path-effect", "$now is accepted as an effect key", "LEDGER_DOLLAR_FITS", {**cw.LEDGER_DOLLAR_FITS, "effect": (*cw.LEDGER_DOLLAR_FITS["effect"], "$now")}, "refused/path-effect--now"),
    ("file-shape", "morning-check needs no ledger report", "REPORT_WORKFLOWS", ("oncall",), "refused/file-shape--report-morning-check"),
    ("file-shape", "oncall needs no ledger report", "REPORT_WORKFLOWS", ("morning-check",), "refused/file-shape--report-oncall"),
    ("file-shape", "every workflow needs a ledger report", "REPORT_WORKFLOWS", ("morning-check", "oncall", "lab-flow"), "valid/path-run-key"),
    ("path-effect", "effect is not checked", "check_effect", NO_PROBLEMS, "refused/path-effect"),
    ("path-effect", "around may skip an entry between", "check_effect", dropping("check_effect", "one run of entries"), "refused/path-effect"),
    ("dollar-values", "any $ value is accepted", "dollar_value_problem", lambda path, keys: None, "refused/dollar-values"),
    ("dollar-values", "$now is refused", "DOLLAR_VALUES", tuple(v for v in cw.DOLLAR_VALUES if v != "$now"), "valid/dollar-values"),
    ("section-order", "a section reads the sections after it", "sections_before", lambda section: cw.SECTIONS, "refused/section-order"),
    ("ledger-start-after", "start_after may be an id of report", "check_start_after", NO_PROBLEMS, "refused/ledger-start-after"),
    ("ledger-start-after", "start_after may be a tool", "check_start_after", dropping("check_start_after", "waits for the continue"), "refused/ledger-start-after--tool"),
    ("ledger-start-after", "start_after may go on after a stop", "check_start_after", dropping("check_start_after", "has on_false go_on or end or a when"),
     "refused/ledger-start-after--go-on"),
    ("ledger-start-after", "start_after may end the run", "check_start_after", dropping("check_start_after", "has on_false go_on or end or a when"),
     "refused/ledger-start-after--end"),
    ("ledger-start-after", "start_after may have a when", "check_start_after", dropping("check_start_after", "has on_false go_on or end or a when"),
     "refused/ledger-start-after--when"),
    ("approval-after", "approval.after may be a tool", "check_approval_after", NO_PROBLEMS, "refused/approval-after"),
    # The lines of #164 that no case caught.
    ("file-shape", "a schema of 1.0 is accepted", "is_int", lambda v: isinstance(v, (int, float)) and not isinstance(v, bool), "refused/file-shape--schema-float"),
    ("file-shape", "a schema of true is accepted", "is_int", lambda v: isinstance(v, int), "refused/file-shape--schema-bool"),
    ("file-shape", "an empty workflow name is accepted", "is_name", lambda v: isinstance(v, str), "refused/file-shape--workflow-empty"),
    ("file-shape", "a workflow name of spaces is accepted", "is_name", lambda v: isinstance(v, str) and bool(v), "refused/file-shape--workflow-blank"),
    ("file-shape", "a key named twice in input is accepted", "check_file_shape", dropping("check_file_shape", "names a key twice"), "refused/file-shape--input-twice"),
    ("file-shape", "an input list holding a list or an object crashes the Context", "Context", UnfilteredContext, "refused/file-shape--input-nested"),
    ("file-shape", "an input key with a trailing newline is accepted", "IDENT", OLD_IDENT, "refused/file-shape--input-newline"),
    ("file-shape", "ledger text keys are not tested", "object_keys_problems", without_text_keys("ledger"), "refused/file-shape--ledger-text"),
    # GW37 of #148: ledger.report_before_start is true or false
    ("file-shape", "a report_before_start that is not true or false is accepted", "check_file_shape",
     dropping("check_file_shape", "ledger.report_before_start"), "refused/file-shape--ledger-report-before-start"),
    ("file-shape", "report_before_start is refused as unknown", "LEDGER_OPTIONAL_KEYS", ("scheduled_for", "started_by", "report"),
     "valid/file-shape--report-before-start"),
    ("file-shape", "report_before_start false is refused as unknown", "LEDGER_OPTIONAL_KEYS", ("scheduled_for", "started_by", "report"),
     "valid/file-shape--report-before-start-false"),
    ("file-shape", "approval text keys are not tested", "object_keys_problems", without_text_keys("approval"), "refused/file-shape--approval-text"),
    ("file-shape", "approval.then that is not a list is accepted", "check_file_shape", dropping("check_file_shape", "approval.then"), "refused/file-shape--approval-then"),
    ("file-shape", "a file nested too deep is read", "check_depth", NO_PROBLEMS, "refused/file-shape--deep"),
    ("file-shape", "the nesting limit is far too high", "MAX_DEPTH", 100, "refused/file-shape--deep"),
    ("file-shape", "the nesting limit is too low for a real file", "MAX_DEPTH", 16, "valid/file-shape--depth-limit"),
    ("file-shape", "JSON too deep to parse gives no reason", "too_deep_to_read", NO_PROBLEMS, "cli/nesting-too-deep"),
    ("file-shape", "a file nested too deep gives no reason", "check_depth", NO_PROBLEMS, "cli/nesting-too-deep"),
    ("trigger", "a cron line of four fields is accepted", "CRON_FIELD_COUNT", 4, "refused/trigger--cron-count"),
    ("trigger", "any character is accepted in a cron field", "CRON_FIELD", re.compile(r".*"), "refused/trigger--cron-chars"),
    ("trigger", "a no-break space separates cron fields", "cron_fields", old_cron_fields, "refused/trigger--cron-space"),
    ("trigger", "a cron field with a trailing newline is accepted", "CRON_FIELD", OLD_CRON_FIELD, "refused/trigger--cron-newline"),
    ("trigger", "poll_minutes of 0 is accepted", "POLL_MINUTES_LEAST", 0, "refused/trigger--poll-low"),
    ("trigger", "poll_minutes of true is accepted", "is_int", lambda v: isinstance(v, int), "refused/trigger--poll-bool"),
    ("trigger", "a trigger that is not an object is accepted", "check_trigger", dropping("check_trigger", "must be an object"), "refused/trigger--not-object"),
    ("trigger", "an unknown key of a trigger is accepted", "check_trigger", dropping("check_trigger", "is not a key of a trigger"), "refused/trigger--key"),
    ("entry-kind", "an empty step name is not refused by the entry", "check_entry_kind", dropping("check_entry_kind", "step must be a name"), "refused/entry-kind--empty-names"),
    ("entry-kind", "an empty tool name is not refused by the entry", "check_entry_kind", dropping("check_entry_kind", "tool must be a name"), "refused/entry-kind--empty-names"),
    ("entry-kind", "an id with a trailing newline is accepted", "IDENT", OLD_IDENT, "refused/entry-kind--newline-id"),
    ("unique-id", "an entry may be named decide", "check_unique_ids", decide_not_reserved, "refused/unique-id--decide"),
    # GW38 (#148): the ids an engine keeps for itself
    ("engine-id", "an id that an engine keeps is accepted", "check_engine_ids", NO_PROBLEMS, "refused/engine-id"),
    ("engine-id", "an id nested in a loop is not looked at", "check_engine_ids", engine_ids_outside_loops, "refused/engine-id"),
    ("engine-id", "a name of a LangGraph node is dropped from the list", "ENGINE_IDS", {k: v for k, v in cw.ENGINE_IDS.items() if k != "stopped"},
     "refused/engine-id"),
    ("engine-id", "a name two engines keep is told as one engine's", "ENGINE_IDS", {**cw.ENGINE_IDS, "answer": ("langgraph",)}, "refused/engine-id"),
    ("engine-id", "a name of an n8n node is dropped from the list", "ENGINE_IDS", {k: v for k, v in cw.ENGINE_IDS.items() if k != "Schedule"},
     "refused/engine-id"),
    ("engine-id", "an id that starts with _ is accepted", "ENGINE_ID_PATTERNS", cw.ENGINE_ID_PATTERNS[1:], "refused/engine-id"),
    ("engine-id", "a numbered arm of Windmill is accepted", "ENGINE_ID_PATTERNS", cw.ENGINE_ID_PATTERNS[:1], "refused/engine-id"),
    ("engine-id", "an id that only starts like an engine name is refused", "ENGINE_ID_PATTERNS",
     cw.ENGINE_ID_PATTERNS + ((re.compile(r"(?i)stop.*"), "langgraph", "a plant"),), "valid/engine-id"),
    ("engine-id", "decide is refused as an engine id", "ENGINE_IDS", {**cw.ENGINE_IDS, "decide": ("langgraph",)}, "valid/engine-id"),
    # #277: an id that is another id plus a suffix of the Windmill builder
    ("engine-id", "an id plus a suffix of the Windmill builder is accepted", "windmill_suffix_reasons", lambda entries, copy_stops: [], "refused/engine-id"),
    ("engine-id", "the suffix _continues is dropped from the table", "WINDMILL_ID_SUFFIXES",
     tuple(row for row in cw.WINDMILL_ID_SUFFIXES if row[1] != "_continues"), "refused/engine-id"),
    ("engine-id", "every suffix is refused for every entry (a plain prefix rule)", "windmill_entry_kinds",
     lambda entry, in_loop, in_around, by_id: {row[2] for row in cw.WINDMILL_ID_SUFFIXES}, "valid/engine-id"),
    ("path-in", "a field of a loop is read like any readable path (#325)", "read_in",
     lambda path, scope, ctx, where: cw.resolve_path(path, scope, ctx, where, "path-in"), "refused/path-in--loop-field"),
    ("path-for-each", "a field of a loop is read like any readable path (#325)", "read_path",
     lambda path, scope, ctx, where, role: cw.resolve_path(path, scope, ctx, where, role), "refused/path-for-each--loop-field"),
    ("path-key", "a field of a loop is read like any readable path (#325)", "read_path",
     lambda path, scope, ctx, where, role: cw.resolve_path(path, scope, ctx, where, role), "refused/path-key--loop-field"),
    ("path-run-key", "a field of a loop is read like any readable path in the ledger start paths (#325)", "read_path",
     lambda path, scope, ctx, where, role: cw.resolve_path(path, scope, ctx, where, role), "refused/path-run-key--loop-field"),
    ("path-effect", "a field of a loop is read like any readable path in an effect key (#325)", "read_path",
     lambda path, scope, ctx, where, role: cw.resolve_path(path, scope, ctx, where, role), "refused/path-effect--loop-field"),
    ("path-run-key", "the whole loop is let through as a ledger start path (#334)", "read_path",
     read_path_lets_loop_through, "refused/path-run-key--loop-bare"),
    ("path-effect", "the whole loop is let through as an effect key (#334)", "read_path",
     read_path_lets_loop_through, "refused/path-effect--loop-bare"),
    ("path-in", "an empty key of in is accepted", "check_in", dropping("check_in", "empty key"), "refused/path-in--empty-key"),
    ("path-in", "a path with a trailing newline is accepted", "IDENT", OLD_IDENT, "refused/path-in--newline"),
    ("path-when", "a when that is not text is accepted", "check_when", dropping("check_when", "must be an id"), "refused/path-when--not-id"),
    ("path-when", "a when with a trailing newline is an id", "IDENT", OLD_IDENT, "refused/path-when--not-id"),
    ("path-effect", "an effect with other keys is accepted", "check_effect", effect_extra_keys_ignored, "refused/path-effect--shape"),
    ("path-effect", "an empty around is accepted", "check_effect", dropping("check_effect", "must be a list of ids"), "refused/path-effect--around-empty"),
    ("path-effect", "around may name the entry itself", "check_effect", effect_may_name_the_carrier, "refused/path-effect--around-self"),
    ("path-effect", "around may end before an entry that sits between it and the carrier", "check_effect", dropping("check_effect", "must end at the entry just before"), "refused/path-effect--gap-before-carrier"),
    # GW31 (#148 part 8a): the keys of the effect entry, one plant for each refusal
    ("path-effect", "a missing stale_after_seconds is accepted", "check_effect", dropping("check_effect", "stale_after_seconds is required"), "refused/path-effect--keys"),
    ("path-effect", "a stale_after_seconds that is not a whole number in range is accepted", "check_effect", dropping("check_effect", "stale_after_seconds must be"), "refused/path-effect--keys"),
    ("path-effect", "a take_over_stale that is not 0 or 1 is accepted", "check_effect", dropping("check_effect", "take_over_stale must be"), "refused/path-effect--keys"),
    ("path-effect", "a prefix that is not text is accepted", "check_effect", dropping("check_effect", "effect.prefix must be"), "refused/path-effect--keys"),
    ("path-effect", "a step_name that is not text is accepted", "check_effect", dropping("check_effect", "effect.step_name must be"), "refused/path-effect--keys"),
    ("path-effect", "a missing stops is accepted", "check_effect", dropping("check_effect", "effect.stops is required"), "refused/path-effect--keys"),
    ("path-effect", "a stops word that is not a word is accepted", "check_effect", dropping("check_effect", "must be an outcome word"), "refused/path-effect--keys"),
    ("path-effect", "a stops that lacks a decision is accepted", "check_effect", dropping("check_effect", "effect.stops is {already_done"), "refused/path-effect--keys"),
    ("path-effect", "a release_on that is not a list of words is accepted", "check_effect", dropping("check_effect", "release_on must be"), "refused/path-effect--keys"),
    ("path-effect", "a missing step_name after a tool is accepted", "check_effect", dropping("check_effect", "effect.step_name is required"), "refused/path-effect--placement"),
    ("path-effect", "a when that names an around entry is accepted", "check_effect", dropping("check_effect", "effect when must name"), "refused/path-effect--placement"),
    ("path-effect", "an effect before start_run is accepted", "check_effect", dropping("check_effect", "ledger.start_after"), "refused/path-effect--placement"),
    ("path-effect", "an effect entry with a key of its own is accepted", "check_effect", dropping("check_effect", "an effect entry has only"), "refused/path-effect--placement"),
    ("path-effect", "an effect that is not an object is accepted", "check_effect", dropping("check_effect", "effect is an object"), "refused/path-effect--shape"),
    ("path-effect", "an around that names no entry is accepted", "check_effect", dropping("check_effect", "must name entries of this list"), "refused/path-effect--placement"),
    ("path-effect", "an around entry with a when is accepted", "check_effect", dropping("check_effect", "has a when"), "refused/path-effect--around-when"),
    ("path-effect", "an effect in report is accepted with report_before_start true", "check_effect",
     dropping("check_effect", "an effect in report is refused"), "refused/path-effect--report-before-start"),
    ("path-effect", "an effect in a loop is accepted", "check_effect", dropping("check_effect", "an effect inside a loop is refused"), "refused/path-effect--loop"),
    ("path-effect", "an effect in approval.then is accepted", "check_effect", dropping("check_effect", "an effect in approval.then is refused"),
     "refused/path-effect--approval-then"),
    ("path-effect", "an around entry with on_false go_on is accepted", "check_effect", dropping("check_effect", "has on_false go_on"), "refused/path-effect--around-go-on"),
    ("dollar-values", "a built-in value with a dot and no field is accepted", "dollar_value_problem", old_dollar_value_problem, "refused/dollar-values--empty-field"),
    ("ledger-start-after", "an entry inside a loop is not told apart from an unknown id", "is_id_of_file", lambda doc, name: False, "refused/ledger-start-after--loop"),
    ("ledger-start-after", "an unknown id is told as one found elsewhere", "is_id_of_file", lambda doc, name: True, "refused/ledger-start-after--unknown"),
    # GW21 and GW22 (#208): the optional ledger keys.
    ("file-shape", "an optional key of the ledger is refused as unknown", "LEDGER_OPTIONAL_KEYS", (), "valid/path-run-key"),
    ("file-shape", "report of the ledger is refused as unknown", "LEDGER_OPTIONAL_KEYS", ("scheduled_for", "started_by"), "valid/path-report"),
    ("file-shape", "an optional key of the ledger is required", "LEDGER_KEYS", ("step", "start_after", "run_key", "report"), "valid/path-run-key"),
    ("path-run-key", "scheduled_for is not checked", "LEDGER_START_PATHS", ("run_key", "started_by"), "refused/path-run-key--schedule-fields"),
    ("path-run-key", "started_by is not checked", "LEDGER_START_PATHS", ("run_key", "scheduled_for"), "refused/path-run-key--schedule-fields"),
    ("path-report", "report is not checked", "check_ledger_report", NO_PROBLEMS, "refused/path-report"),
    ("path-report", "an id inside a loop of report is accepted", "check_ledger_report", dropping("check_ledger_report", "is inside a loop"), "refused/path-report"),
    ("path-report", "a field of the answer is accepted", "check_ledger_report", dropping("check_ledger_report", "is a path"), "refused/path-report--deeper"),
    ("path-report", "any path readable at the end of report is accepted (deeper)", "check_ledger_report", any_readable_path, "refused/path-report--deeper"),
    ("path-report", "a step of parts is accepted", "check_ledger_report", dropping("check_ledger_report", "is in parts"), "refused/path-report--parts"),
    ("path-report", "any path readable at the end of report is accepted (parts)", "check_ledger_report", any_readable_path, "refused/path-report--parts"),
    ("path-report", "an as name is accepted", "check_ledger_report", dropping("check_ledger_report", "is an as name"), "refused/path-report--loop-item"),
    ("path-report", "a $ value is accepted", "check_ledger_report", dropping("check_ledger_report", "is not the id of a step"), "refused/path-report--now"),
    ("path-report", "any path readable at the end of report is accepted (now)", "check_ledger_report", any_readable_path, "refused/path-report--now"),
    ("path-report", "a name that is not in the file is accepted", "check_ledger_report", dropping("check_ledger_report", "is not an id of this file"), "refused/path-report--unknown"),
    ("path-report", "a loop is accepted", "check_ledger_report", dropping("check_ledger_report", "sends the answer of a step"), "refused/path-report--loop"),
    ("path-report", "any path readable at the end of report is accepted (loop)", "check_ledger_report", any_readable_path, "refused/path-report--loop"),
    ("section-order", "an id of approval.then as the report is not told as a later section", "check_ledger_report", dropping("check_ledger_report", "which runs after report"), "refused/section-order--ledger-keys"),
    ("section-order", "a ledger path that reads a later section is told by its role", "unreadable", unreadable_by_role,
     "refused/section-order--ledger-keys"),
    ("file-shape", "two arguments are read as one", "check_arguments", lambda argv: [], "cli/two-arguments"),
    ("file-shape", "a names file of the wrong shape is a crash of the checker", "NAMES_ERRORS", (OSError,), "cli/names-file-of-the-wrong-shape"),
]


class FixtureTests(unittest.TestCase):
    def test_every_refused_file_is_listed_with_its_reasons(self):
        # A file that FIXTURES does not list would be refused by no test, and a listed name with no file would run nothing.
        self.assertEqual(sorted(FIXTURES), names_in("refused"))

    def test_every_valid_file_is_accepted(self):
        for name in names_in("valid"):
            with self.subTest(file=name):
                self.assertEqual(case_problems(f"valid/{name}"), [])

    def test_every_refused_file_gives_its_reasons_and_no_other(self):
        for name in names_in("refused"):
            with self.subTest(file=name):
                self.assertEqual(case_problems(f"refused/{name}"), [])

    def test_each_rule_has_a_valid_file_and_a_refused_file(self):
        valid = set(names_in("valid"))
        refused = {each for rule, _ in FIXTURES.values() for each in rules_of(rule)}
        for rule in RULES:
            with self.subTest(rule=rule):
                self.assertIn(rule, valid)
                self.assertIn(rule, refused)
        self.assertEqual(refused, set(RULES))

class ReportWorkflowsTests(unittest.TestCase):
    def test_the_checker_names_the_workflows_the_ledger_step_names(self):
        # The checker keeps a copy: ledger_step.py sits in a folder with a hyphen and imports the step runner's modules (GW25, #227).
        path = os.path.join(HERE, "..", "..", "engines", "morning-check", "ledger_step.py")
        spec = importlib.util.spec_from_file_location("ledger_step_for_the_checker_test", path)
        ledger_step = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ledger_step)
        self.assertEqual(cw.REPORT_WORKFLOWS, ledger_step.REPORT_WORKFLOWS)


# The TypeError of a stand-in that cannot be called the way the checker calls it (too few arguments, a keyword it lacks). A plant that
# raises this was never run, so it caught nothing. Any other TypeError is the checker's own crash on the planted input, and counts.
CALL_SHAPE_ERROR = re.compile(r"^raised TypeError: .*(positional argument|keyword argument)")


def caught_by(case, target, replacement):
    """What the case finds with the planted replacement in place, without the failure of a stand-in that was not called right."""
    with mock.patch.object(cw, target, replacement):
        found = case_problems(case)
    return [problem for problem in found if not CALL_SHAPE_ERROR.match(problem)]


class PlantedDefectTests(unittest.TestCase):
    def test_the_cases_find_nothing_without_a_defect(self):
        # The control for the next test: cases that always find a problem would catch every plant.
        self.assertEqual(all_problems(), [])

    def test_each_planted_defect_fails_the_case_that_names_it(self):
        for rule, description, target, replacement, case in PLANTS:
            with self.subTest(rule=rule, defect=description):
                self.assertTrue(hasattr(cw, target), target)
                self.assertEqual(case_problems(case), [], f"{case} fails before the plant")
                self.assertTrue(caught_by(case, target, replacement), f"the planted defect '{description}' passed {case}")

    def test_a_stand_in_that_takes_too_few_arguments_catches_nothing(self):
        # The plant of the Windmill suffix reasons took one argument and check_engine_ids calls it with two: the TypeError failed
        # the case, and the runner counted that as the plant being caught.
        found = caught_by("refused/engine-id", "windmill_suffix_reasons", lambda entries: [])
        self.assertEqual(found, [])
        found = caught_by("refused/engine-id", "windmill_suffix_reasons", lambda entries, copy_stops: [])
        self.assertTrue(found)

    def test_each_rule_has_a_plant(self):
        self.assertEqual({rule for rule, *_ in PLANTS}, set(RULES))


class CommandLineTests(unittest.TestCase):
    def run_checker(self, *args):
        result = subprocess.run([sys.executable, "-I", "-B", CHECKER, *args], capture_output=True)
        return result.returncode, json.loads(result.stdout.decode("utf-8"))

    def write(self, folder, name, data):
        path = os.path.join(folder, name)
        with open(path, "wb") as handle:
            handle.write(data)
        return path

    def test_a_valid_file_exits_0(self):
        code, output = self.run_checker(os.path.join(TESTS, "valid", "morning-check-shape.json"))
        self.assertEqual((code, output), (0, {"status": "ok", "continue": True, "reasons": []}))

    def test_every_shipped_workflow_file_passes_the_checker_and_a_changed_copy_does_not(self):
        # Part 5 of #148: the files an engine builds from (workflows/*.json) are checked as an engine reads them, by the command.
        folder = os.path.join(os.path.dirname(os.path.dirname(HERE)), "workflows")
        shipped = sorted(name for name in os.listdir(folder) if name.endswith(".json"))
        self.assertIn("morning-check.json", shipped)
        for name in shipped:
            with self.subTest(file=name):
                code, output = self.run_checker(os.path.join(folder, name))
                self.assertEqual((code, output), (0, {"status": "ok", "continue": True, "reasons": []}))
        # The same file with one step name changed is refused, so the loop above reads the checker's answer and not only a code.
        with open(os.path.join(folder, "morning-check.json"), encoding="utf-8") as handle:
            text = handle.read()
        with tempfile.TemporaryDirectory() as scratch:
            path = self.write(scratch, "changed.json", text.replace('"morning-check-build-findings"', '"no-such-step"').encode("utf-8"))
            code, output = self.run_checker(path)
        self.assertEqual(code, 1)
        self.assertTrue(any(r.startswith("step-name:") for r in output["reasons"]), output)

    def test_a_refused_file_exits_1_with_status_ok_and_a_reason_for_each_problem(self):
        code, output = self.run_checker(os.path.join(TESTS, "refused", "dollar-values.json"))
        self.assertEqual(code, 1)
        self.assertEqual((output["status"], output["continue"], len(output["reasons"])), ("ok", False, 4))

    def test_a_missing_file_is_a_precondition(self):
        code, output = self.run_checker(os.path.join(TESTS, "valid", "no-such-file.json"))
        self.assertEqual((code, output["status"], output["continue"]), (1, "precondition", False))

    def test_text_that_is_not_json_is_a_precondition(self):
        with tempfile.TemporaryDirectory() as folder:
            code, output = self.run_checker(self.write(folder, "x.json", b"{not json"))
        self.assertEqual((code, output["status"]), (1, "precondition"))
        self.assertIn("not JSON", output["reasons"][0])

    def test_a_json_file_that_is_not_an_object_is_refused_as_a_file(self):
        with tempfile.TemporaryDirectory() as folder:
            code, output = self.run_checker(self.write(folder, "x.json", b"[1, 2]"))
        self.assertEqual((code, output["status"], output["continue"]), (1, "ok", False))
        self.assertTrue(output["reasons"][0].startswith("file-shape: file: "))

    def test_no_argument_and_two_arguments_are_a_precondition(self):
        # The two arguments hold a file that exists: a checker that reads the first one and ignores the rest would answer ok.
        real = os.path.join(TESTS, "valid", "trigger.json")
        for args in ((), (real, "b.json"), (real, real)):
            with self.subTest(args=args):
                code, output = self.run_checker(*args)
                self.assertEqual((code, output["status"]), (1, "precondition"))

    def test_a_utf16_file_and_a_file_with_a_byte_order_mark_are_read(self):
        with open(os.path.join(TESTS, "valid", "trigger.json"), encoding="utf-8") as handle:
            text = handle.read()
        with tempfile.TemporaryDirectory() as folder:
            for name, data in (("utf16.json", text.encode("utf-16")), ("bom.json", b"\xef\xbb\xbf" + text.encode("utf-8"))):
                with self.subTest(file=name):
                    code, output = self.run_checker(self.write(folder, name, data))
                    self.assertEqual((code, output["continue"]), (0, True))

    def test_a_names_file_that_cannot_be_read_is_a_precondition_and_a_crash_is_an_error(self):
        path = os.path.join(TESTS, "valid", "trigger.json")
        out = io.StringIO()
        with mock.patch.object(cw, "STEPS_FILE", os.path.join(TESTS, "no-such-steps.json")):
            code = cw.main(["check_workflow.py", path], out)
        self.assertEqual((code, json.loads(out.getvalue())["status"]), (1, "precondition"))
        out = io.StringIO()
        with mock.patch.object(cw, "evaluate", side_effect=RuntimeError("boom")):
            code = cw.main(["check_workflow.py", path], out, names=(STEPS, TOOLS))
        answer = json.loads(out.getvalue())
        self.assertEqual((code, answer["status"], answer["continue"]), (1, "error", False))


if __name__ == "__main__":
    unittest.main()
