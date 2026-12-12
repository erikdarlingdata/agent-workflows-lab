"""workflow-spec: check a workflow file (schema 1) before an engine reads it.

usage: python components/workflow-spec/check_workflow.py <workflow file>

The checker reads one file and writes one JSON document to standard output. The
exit code is 0 when that document says "continue": true, and 1 otherwise.
README.md holds the file format and the contract.

    status      ok when the file was read and judged, precondition when it could not be
                read (no file, not JSON, wrong arguments or a names file that is missing),
                error when the checker itself failed
    continue    true when the file has no problem
    reasons     one line for each problem, or for each reason the file was not read.
                A line starts with the name of the rule that refused: "<rule>: <where>: <why>"

Each rule is a small function, so that the test can plant a defect in one rule
and prove that a case catches it. Python 3.10 or later, standard library only.
"""
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
STEPS_FILE = os.path.join(ROOT, "engines", "step-runner", "steps.json")
TOOLS_FILES = (
    os.path.join(ROOT, "engines", "lite-replay", "tools.json"),
    os.path.join(ROOT, "engines", "lite-replay", "tools-investigation.json"),
)

# Both are used with fullmatch: `$` also matches before a trailing newline, so an anchored `match` would accept "gate\n" (#164).
IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
CRON_FIELD = re.compile(r"[0-9A-Za-z*/,-]+")
CRON_FIELD_COUNT = 5
POLL_MINUTES_LEAST = 1

# The deepest nesting of lists and objects the checker reads. A real file is about 8 deep (a loop adds 2). The limit keeps
# a file shaped to overflow the stack (3000 loops in loops, or JSON 100000 deep) from ending as status error (#164).
MAX_DEPTH = 32

# The built-in values of a path. $run.<key> is the other one: a key of `input`.
# $run_key is GW3 of #148: <engine>:<execution_id>.
DOLLAR_VALUES = ("$engine", "$execution_id", "$run_key", "$run_at", "$now", "$resume_url")

FILE_KEYS = ("schema", "workflow", "trigger", "input", "parts", "report", "ledger", "approval")
REQUIRED_KEYS = ("schema", "workflow", "trigger", "parts", "report", "ledger")
TRIGGER_KEYS = ("schedule", "poll_minutes", "manual")
LEDGER_KEYS = ("step", "start_after", "run_key")
# GW21 and GW22a of #148 (#208): the paths of start_run's schedule fields (read at start_after, as run_key is), and the id of the step whose
# whole answer finish_run sends as the run report (a step of report). A file may leave each out.
LEDGER_OPTIONAL_KEYS = ("scheduled_for", "started_by", "report", "report_before_start")
# GW37 of #148: report_before_start is true or false (default false), so it is not one of the keys that hold text.
LEDGER_BOOL_KEYS = ("report_before_start",)
LEDGER_START_PATHS = ("run_key", "scheduled_for", "started_by")
# The workflows whose runs the ledger step ends failed when report is null: a copy of REPORT_WORKFLOWS in
# engines/morning-check/ledger_step.py (that module is in a folder with a hyphen and imports the step runner's modules, so the
# checker does not import it). A test imports both and asserts they are equal (GW25, #227).
REPORT_WORKFLOWS = ("morning-check", "oncall")
# Why $now is refused in each of them (GW24, #227), and in an effect key (#341).
NOW_IN_LEDGER = {
    "run_key": "$now is a reading of the clock, and finish_run must send the key that start_run sent: give a $ value such as $run_at "
               "or a path to something that ran up to start_after",
    "scheduled_for": "$now is the clock, not a schedule time: give $run_at or a path to the time the run was due",
    "started_by": "$now is the clock, not a starter: give a path to schedule, manual or retry, the words the ledger step takes, "
                  "such as window.output.started_by",
    # An effect key (#341): $now fits VALUE_RULE, but LangGraph reads the clock again on a pick-up after an around stop and n8n builds
    # the key twice (begin_step and finish_step), so the key differs and the effect can run twice. Windmill refuses it at build.
    "effect": "$now is a reading of the clock, and an engine can read it again on a pick-up or at finish_step, so the "
              "effect gets another key and can run twice: give a $ value such as $run_at, a field of a step's output or $run.<key>",
}
# The $ values that ledger_step takes in each role (#341), from its own rules in engines/morning-check/ledger_step.py. Every other
# $ value there stops the ledger step with precondition before any SQL, on every run of the file. The checker passes a $ value it
# does not resolve to its text, so the table holds what each engine resolves it to:
#   run_key and an effect key: check_value takes 1 to 200 letters, digits and : . _ + - (VALUE_RULE). $engine (a name),
#     $execution_id, $run_key (<engine>:<execution_id>) and $run_at (a time) all fit, and $resume_url (a link) does not. $now fits
#     the rule but is in no row: the clock is read again by each engine, so it has its own reason in every role (NOW_IN_LEDGER).
#   scheduled_for: tsql_time reads a time with an offset, which only $run_at is.
#   started_by: STARTED_BY is schedule, manual or retry, which no $ value is (GW24b, #227: $engine is the name of the engine).
# $run.<key> is a key of input, whose value the checker cannot know, so it stays accepted in every role.
LEDGER_DOLLAR_FITS = {
    "run_key": ("$engine", "$execution_id", "$run_key", "$run_at"),
    "scheduled_for": ("$run_at",),
    "started_by": (),
    "effect": ("$engine", "$execution_id", "$run_key", "$run_at"),
}
# The one refusal of each role for a $ value that is not in its row. {value} is that $ value, {fits} is what fits there.
LEDGER_DOLLAR_REFUSED = {
    "run_key": "{value} is not text the ledger step takes as a run key, which is 1 to 200 letters, digits and : . _ + - "
               "(VALUE_RULE in engines/morning-check/ledger_step.py), so every start_run of the file would fail. Read {fits} instead",
    "scheduled_for": "{value} is not a time with an offset, which the ledger step takes as a schedule time (tsql_time in "
                     "engines/morning-check/ledger_step.py), so every start_run of the file would fail. Read {fits} instead",
    "started_by": "{value} is not one of schedule, manual or retry, the only words the ledger step takes as a starter (STARTED_BY in "
                  "engines/morning-check/ledger_step.py), so every start_run of the file would fail. Read {fits} instead",
    "effect": "{value} is not text the ledger step takes as an effect key, which is 1 to 200 letters, digits and : . _ + - "
              "(VALUE_RULE in engines/morning-check/ledger_step.py), so every begin_step of the file would fail. Read {fits} instead",
}
APPROVAL_KEYS = ("after", "check", "decide", "then")
ENTRY_KEYS = ("id", "step", "tool", "for_each", "as", "do", "key", "collect", "in", "when", "on_false", "tries", "effect")
KINDS = ("step", "tool", "for_each", "effect")
# GW31 (#148 part 8a): the effect of GW11 in full. An effect is its own entry (no step, tool or for_each), placed after its
# `around` run: the ledger's begin_step runs before the first around entry, finish_step after the last.
EFFECT_KEYS = ("key", "around", "prefix", "step_name", "stale_after_seconds", "take_over_stale", "stops", "release_on")
EFFECT_REQUIRED = ("key", "around", "stale_after_seconds", "stops")
EFFECT_ENTRY_KEYS = ("id", "effect", "when")
STOP_DECISIONS = ("already_done", "in_progress")  # the begin_step answers that stop the run, each with an outcome word of `stops`
WORD = re.compile(r"[a-z][a-z0-9_]{0,63}")  # an outcome word
LEDGER_VALUE = re.compile(r"[A-Za-z0-9:._+-]{1,200}")  # VALUE_RULE of engines/morning-check/ledger_step.py: a step name, an effect key
STALE_RANGE = (1, 86400)  # the ledger step's range for stale_after_seconds
TRIM_RULE = "path-in-trim"  # the trimmed form of a loop in `in` (#276)
TRIM_KEYS = ("path", "keep", "drop", "where")
TRIM_LISTS = ("keep", "drop")
WHERE_KEYS = ("field", "equals")  # the `where` of the trimmed form is an object with exactly these keys
ON_FALSE_WORDS = ("stop", "go_on", "end")  # `end` is GW34 of #148

# The order of rule 1 of #148: parts, report, finish_run, approval. A section reads the ids of the sections before it.
SECTIONS = ("parts", "report", "then")
SECTIONS_BEFORE = {"parts": (), "report": ("parts",), "then": ("parts", "report")}
# The approval step whose answer `then` reads, as `decide.output.approved` (GW16).
DECIDE_ID = "decide"

# GW38 (#148): the ids that an engine keeps for itself, each with the engine that keeps it. An id on this list is refused at any
# depth, so one file cannot run on one engine and be refused by another. `decide` is not here: it is the approval step's own id,
# which unique-id already keeps. An engine may keep its own refusal as a second guard, but it adds no name that is not here: each
# engine's tests build a file with every name that engine keeps and check that the checker refuses it.
ENGINE_IDS = {
    # engines/langgraph/interpreter.py: ENGINE_NODES (the nodes of the graph) and the state keys of STATE_KEYS without a `_`
    "wait_for_approval": ("langgraph", "windmill"), "start_run": ("langgraph", "windmill"), "finish_run": ("langgraph", "windmill"),
    "stopped": ("langgraph",),
    "request": ("langgraph",), "stop": ("langgraph", "windmill"), "answer": ("langgraph", "windmill"), "resume_check": ("langgraph",),
    "call_check": ("langgraph",), "ran_out": ("langgraph",),
    # engines/windmill/workflow_flow.py: RESERVED, and the other module ids that build() makes with a fixed name (the builder's own
    # duplicate guard would refuse them, after the checker had passed the file)
    "engine_run": ("windmill",), "run_stop": ("windmill",), "run_failed": ("windmill",), "wait_loop": ("windmill",),
    "check_resume": ("windmill",), "wait_end": ("windmill",), "decide_input": ("windmill",),
    "run_failed_stop": ("windmill",), "parts_end": ("windmill",), "report_runs": ("windmill",), "finish_run_stopped": ("windmill",),
    "start_run_stopped": ("windmill",), "finish_run_continues": ("windmill",), "start_run_continues": ("windmill",),
    "approval_after": ("windmill",), "approval_runs": ("windmill",),
    # engines/n8n/generate.py: the node names of the generator that are one word, so that an id can be one (the others hold a space
    # or a comma, which an id cannot). `decide` is also a node name, and is the approval step's own id.
    "Schedule": ("n8n",), "Stopped": ("n8n",),
}
# Kept as a pattern: (the pattern, the engine, what it is). LangGraph makes `_begin_<id>` and `_began_<id>` and keeps every other
# `_` name for its state (_run_at, _start and the rest of STATE_KEYS, and the START and END of the graph), so an id may not start
# with `_`. Windmill numbers its arms and names the module that exports the ids of one `arm1_export`.
ENGINE_ID_PATTERNS = (
    (re.compile(r"_.*", re.DOTALL), "langgraph", "a name that starts with _ is one of its state keys and nodes"),
    (re.compile(r"arm[0-9]+_export"), "windmill", "arm<N>_export is the module that exports the ids of its numbered arm N"),
    # GW37 (#147 part 9b): the copy of `report` that runs at a clean stop before start_run makes these fixed names again, each with
    # `_at_` and the id of the stop at its end. The ids of the report entries in that copy are rows of WINDMILL_ID_SUFFIXES.
    (re.compile(r"(?:run_stop|run_failed|run_failed_stop|run_end|arm[0-9]+_export)_at_[A-Za-z_][A-Za-z0-9_]*"), "windmill",
     "<name>_at_<id> is a module of the copy of report that runs at a clean stop before start_run (GW37)"),
)

# #277 (GW38 part 2): the module ids that engines/windmill/workflow_flow.py makes from the id of an entry and a suffix of its own. A
# flow holds one module of each id, so an id of the file that is another id of the file plus one of these suffixes builds as one
# id, and the builder refuses the file after this checker passed it. A plain prefix rule would refuse `submit` with `submit_effect`,
# which the shipped files hold and which build, so each suffix carries the kind of entry that gets it (windmill_entry_kinds says what
# a kind is, and report_copy_stops says when an entry of report has the kind report-copy). <N> is any number: the builder counts up for each prefix of one list (Builder.numbered). Each row is
# (the suffix as a pattern, the suffix as shown, the kind, what the module is).
WINDMILL_ID_SUFFIXES = (
    (re.compile(r"_now"), "_now", "clock", "the clock module of a step whose input holds $now"),
    (re.compile(r"_call"), "_call", "step-when", "the call inside the branch of a step or tool with a when"),
    (re.compile(r"_skipped"), "_skipped", "when", "the module that answers when the when of an entry did not continue"),
    (re.compile(r"_loop"), "_loop", "loop-module", "the loop module of a for_each with a key, a collect or a when"),
    (re.compile(r"_keyed"), "_keyed", "loop-keyed-when", "the keyed records of a for_each with a when and a key or a collect"),
    (re.compile(r"_record[0-9]+"), "_record<N>", "loop", "the record module of an item of a for_each"),
    (re.compile(r"_continues"), "_continues", "continues", "the branch that tells whether a stopping step or an effect went on"),
    (re.compile(r"_stopped[0-9]+"), "_stopped<N>", "stop-record", "the record of the stop of a step that stops its list"),
    (re.compile(r"_stopped"), "_stopped", "effect", "the stop of the list that an effect makes"),
    (re.compile(r"_key"), "_key", "effect", "the key module of an effect"),
    (re.compile(r"_begin"), "_begin", "effect", "the begin_step call of an effect"),
    (re.compile(r"_began"), "_began", "effect-when", "the branch on begin_step of an effect with a when"),
    (re.compile(r"_finish"), "_finish", "effect", "the finish_step call of an effect"),
    (re.compile(r"_end[0-9]+"), "_end<N>", "effect", "an end module of an effect"),
    (re.compile(r"_release[0-9]+"), "_release<N>", "effect-release", "the release check of an effect with release_on and a stopping around entry"),
    (re.compile(r"_finish_failed[0-9]+"), "_finish_failed<N>", "effect-release", "the finish_step failed call of an effect with release_on"),
    (re.compile(r"_finish_failed[0-9]+_skipped"), "_finish_failed<N>_skipped", "effect-release", "the no-call side of that finish_step failed branch"),
    (re.compile(r"_finish_failed[0-9]+_if"), "_finish_failed<N>_if", "effect-release", "the branch that sends finish_step failed"),
    # GW37 (#147 part 9b): each module id of `report` again, with `_at_` and the id of the stop, in the copy of `report` that runs
    # at a clean stop before start_run. The pattern shows the shape; report_copy_match decides, because the end must be the id of
    # a stop of that file (report_copy_stops), and the middle must be a suffix of another row that the entry gets.
    (re.compile(r"(?:_[A-Za-z0-9_]+)?_at_[A-Za-z_][A-Za-z0-9_]*"), "_at_<stop>", "report-copy",
     "the module of the copy of report that runs at the clean stop <stop> before start_run"),
)


def shown(value):
    """A short form of a value for a reason."""
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


def reason(rule, where, text):
    return f"{rule}: {where}: {text}"


def is_int(value):
    return type(value) is int


def is_name(value):
    """Text with something in it besides white space."""
    return isinstance(value, str) and bool(value.strip())


def too_deep_text():
    return f"lists and objects nest deeper than {MAX_DEPTH} levels, which the checker does not read"


def check_depth(doc):
    """A file nested deeper than MAX_DEPTH is refused whole, before any rule recurses into it. The walk keeps its own stack."""
    stack = [(doc, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, dict):
            inner = value.values()
        elif isinstance(value, list):
            inner = value
        else:
            continue
        if depth > MAX_DEPTH:
            return [reason("file-shape", "file", too_deep_text())]
        stack.extend((item, depth + 1) for item in inner)
    return []


def too_deep_to_read():
    """The reason for a file that json cannot read at all because of its depth: the parser's own limit is far above MAX_DEPTH."""
    return [reason("file-shape", "file", too_deep_text())]


def describe(label, index, entry):
    """Where an entry is: `parts[2] (gate)`."""
    name = entry.get("id") if isinstance(entry, dict) else None
    return f"{label}[{index}] ({name})" if isinstance(name, str) else f"{label}[{index}]"


def entries_of(value):
    """The entries of a list, and nothing for a value that is not a list (file-shape reports that)."""
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def all_entries(doc):
    """Every entry of the file with where it is, in file order: (where, entry), nested entries after their loop."""
    found = []

    def visit(entries, label):
        if not isinstance(entries, list):
            return
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                found.append((f"{label}[{index}]", entry))
                continue
            where = describe(label, index, entry)
            found.append((where, entry))
            if "for_each" in entry:
                visit(entry.get("do"), f"{where}.do")

    visit(doc.get("parts"), "parts")
    visit(doc.get("report"), "report")
    approval = doc.get("approval")
    if isinstance(approval, dict):
        visit(approval.get("then"), "approval.then")
    return found


# ---------------------------------------------------------------- the names files


def read_names(path, key):
    with open(path, encoding="utf-8") as handle:
        doc = json.load(handle)
    return {item["name"] for item in doc[key]}


def load_names():
    """The step names of steps.json and the tool names of both Lite files."""
    steps = read_names(STEPS_FILE, "steps")
    tools = set()
    for path in TOOLS_FILES:
        tools |= read_names(path, "tools")
    return steps, tools


# ---------------------------------------------------------------- the shape of the file


def check_file_shape(doc):
    """The top-level keys, schema 1, the workflow name, and the shape of input, ledger and approval."""
    rule = "file-shape"
    problems = []
    if not isinstance(doc, dict):
        return [reason(rule, "file", f"the file is not a JSON object: {shown(doc)}")]
    for key in doc:
        if key not in FILE_KEYS:
            problems.append(reason(rule, key, "is not a key of schema 1"))
    for key in REQUIRED_KEYS:
        if key not in doc:
            problems.append(reason(rule, key, "is required and missing"))
    if "schema" in doc and not (is_int(doc["schema"]) and doc["schema"] == 1):
        problems.append(reason(rule, "schema", f"must be 1, got {shown(doc['schema'])}"))
    if "workflow" in doc and not is_name(doc["workflow"]):
        problems.append(reason(rule, "workflow", f"must be a non-empty string, got {shown(doc['workflow'])}"))
    for key in ("parts", "report"):
        if key in doc and not isinstance(doc[key], list):
            problems.append(reason(rule, key, f"must be a list of entries, got {shown(doc[key])}"))
    if "input" in doc:
        keys = doc["input"]
        if not isinstance(keys, list) or not all(isinstance(k, str) and IDENT.fullmatch(k) for k in keys):
            problems.append(reason(rule, "input", f"must be a list of key names, got {shown(keys)}"))
        elif len(set(keys)) != len(keys):
            problems.append(reason(rule, "input", "names a key twice"))
    if "ledger" in doc:
        problems += object_keys_problems(rule, "ledger", doc["ledger"], LEDGER_KEYS,
                                         text_keys=LEDGER_KEYS + tuple(k for k in LEDGER_OPTIONAL_KEYS if k not in LEDGER_BOOL_KEYS),
                                         optional=LEDGER_OPTIONAL_KEYS)
        if isinstance(doc["ledger"], dict):
            for key in LEDGER_BOOL_KEYS:
                if key in doc["ledger"] and not isinstance(doc["ledger"][key], bool):
                    problems.append(reason(rule, f"ledger.{key}", f"must be true or false, got {shown(doc['ledger'][key])}"))
        # GW25 (#227): the ledger step ends a run of these workflows failed when report is null, so a file without one fails every night.
        if isinstance(doc["ledger"], dict) and "report" not in doc["ledger"] and doc.get("workflow") in REPORT_WORKFLOWS:
            problems.append(reason(rule, "ledger.report", f"is required for workflow {doc['workflow']}: the ledger step ends a run with no report as failed"))
    if "approval" in doc:
        problems += object_keys_problems(rule, "approval", doc["approval"], APPROVAL_KEYS, text_keys=("after", "check", "decide"))
        approval = doc["approval"]
        if isinstance(approval, dict) and "then" in approval and not isinstance(approval["then"], list):
            problems.append(reason(rule, "approval.then", f"must be a list of entries, got {shown(approval['then'])}"))
    return problems


def object_keys_problems(rule, label, value, keys, text_keys, optional=()):
    """An object that has these keys, may have the optional ones, and has text in the text keys that it holds."""
    if not isinstance(value, dict):
        return [reason(rule, label, f"must be an object, got {shown(value)}")]
    problems = []
    for key in value:
        if key not in keys and key not in optional:
            problems.append(reason(rule, f"{label}.{key}", "is not a key of this object"))
    for key in keys + tuple(optional):
        if key not in value:
            if key in keys:
                problems.append(reason(rule, f"{label}.{key}", "is required and missing"))
        elif key in text_keys and not (isinstance(value[key], str) and value[key]):
            problems.append(reason(rule, f"{label}.{key}", f"must be a non-empty string, got {shown(value[key])}"))
    return problems


def cron_fields(value):
    """The fields of a cron line: the text split on a plain space, so a no-break or other Unicode space is not a separator (#164)."""
    return value.split(" ") if isinstance(value, str) else []


def check_trigger(trigger):
    """A trigger is a cron schedule (UTC, five fields) or poll_minutes, and may allow a manual run."""
    rule = "trigger"
    if not isinstance(trigger, dict):
        return [reason(rule, "trigger", f"must be an object, got {shown(trigger)}")]
    problems = []
    for key in trigger:
        if key not in TRIGGER_KEYS:
            problems.append(reason(rule, f"trigger.{key}", "is not a key of a trigger"))
    given = [key for key in ("schedule", "poll_minutes") if key in trigger]
    if len(given) != 1:
        problems.append(reason(rule, "trigger", f"needs exactly one of schedule and poll_minutes, has {len(given)}"))
    if "schedule" in trigger:
        value = trigger["schedule"]
        fields = cron_fields(value)
        if len(fields) != CRON_FIELD_COUNT or not all(CRON_FIELD.fullmatch(field) for field in fields):
            problems.append(reason(rule, "trigger.schedule", f"must be a cron line of five fields, got {shown(value)}"))
    if "poll_minutes" in trigger:
        value = trigger["poll_minutes"]
        if not (is_int(value) and value >= POLL_MINUTES_LEAST):
            problems.append(reason(rule, "trigger.poll_minutes", f"must be a whole number of 1 or more, got {shown(value)}"))
    if "manual" in trigger and not isinstance(trigger["manual"], bool):
        problems.append(reason(rule, "trigger.manual", f"must be true or false, got {shown(trigger['manual'])}"))
    return problems


# ---------------------------------------------------------------- one entry


def check_entry_kind(entry, where):
    """An entry is an object with a valid id, exactly one of step, tool and for_each, and no key of another shape."""
    rule = "entry-kind"
    if not isinstance(entry, dict):
        return [reason(rule, where, f"an entry is an object, got {shown(entry)}")]
    problems = []
    name = entry.get("id")
    if not (isinstance(name, str) and IDENT.fullmatch(name)):
        problems.append(reason(rule, where, f"id must be letters, digits and _ and not start with a digit, got {shown(name)}"))
    kinds = [kind for kind in KINDS if kind in entry]
    if len(kinds) != 1:
        problems.append(reason(rule, where, f"needs exactly one of step, tool, for_each and effect, has {len(kinds)}"))
    for key in entry:
        if key not in ENTRY_KEYS:
            problems.append(reason(rule, where, f"{key} is not a key of an entry"))
    for kind in ("step", "tool"):
        if kind in entry and not (isinstance(entry[kind], str) and entry[kind]):
            problems.append(reason(rule, where, f"{kind} must be a name, got {shown(entry[kind])}"))
    return problems


def check_unique_ids(doc):
    """Every id is unique across the whole file, nested entries and the approval step `decide` included."""
    rule = "unique-id"
    seen = {}
    problems = []
    if isinstance(doc.get("approval"), dict):
        seen[DECIDE_ID] = "the approval step"
    for where, entry in all_entries(doc):
        name = entry.get("id") if isinstance(entry, dict) else None
        if not isinstance(name, str):
            continue
        if name in seen:
            problems.append(reason(rule, where, f"id {name} is already used by {seen[name]}"))
        else:
            seen[name] = where
    return problems


def engine_id_reason(name):
    """Why an engine keeps this id, as text, or None when none does."""
    if name in ENGINE_IDS:
        engines = ENGINE_IDS[name]
        many = len(engines) > 1
        return f"the {' and '.join(engines)} engine{'s' if many else ''} keep{'' if many else 's'} this id for {'themselves' if many else 'itself'}"
    for pattern, engine, what in ENGINE_ID_PATTERNS:
        if pattern.fullmatch(name):
            return f"the {engine} engine keeps this id for itself: {what}"
    return None


def stops_its_list(entry):
    """A step entry whose stop ends its list: on_false stop (the default) or end (Builder.stops of the Windmill builder)."""
    return "step" in entry and entry.get("on_false", "stop") in ("stop", "end")


def windmill_entry_kinds(entry, in_loop, in_around, by_id):
    """The kinds of one entry, as WINDMILL_ID_SUFFIXES names them, read the way engines/windmill/workflow_flow.py builds the entry.
    in_loop: the entry is in the do list of a for_each. in_around: an effect names it in its around list. by_id: the entries by id."""
    kinds = set()
    has_when = "when" in entry
    if "for_each" in entry:
        keyed = "key" in entry or "collect" in entry
        kinds.add("loop")
        if keyed or has_when:
            kinds.add("loop-module")
        if keyed and has_when:
            kinds.add("loop-keyed-when")
    elif "effect" in entry:
        kinds.update(("effect", "continues"))
        if has_when:
            kinds.add("effect-when")
        effect = entry["effect"]
        around = effect.get("around") if isinstance(effect, dict) else None
        stopping = [name for name in around if isinstance(name, str) and name in by_id and stops_its_list(by_id[name])] \
            if isinstance(around, list) else []
        # at_stop builds the release modules only for an around entry that stops
        if isinstance(effect, dict) and effect.get("release_on") and stopping:
            kinds.add("effect-release")
    else:
        spec = entry.get("in")
        if spec == "$now" or (isinstance(spec, dict) and any(v == "$now" for v in spec.values())):
            kinds.add("clock")
        if has_when:
            kinds.add("step-when")
    if has_when:
        kinds.add("when")
    if stops_its_list(entry):
        kinds.add("continues")
        # a stop in a loop's do list makes a record, and a stop in an around list sends finish_step: neither makes a stop record
        if not in_loop and not in_around:
            kinds.add("stop-record")
    return kinds


def report_copy_stops(doc):
    """GW37 (#147 part 9b): the ids of the stops at which the Windmill builder runs a copy of `report`, whose module ids end in
    `_at_<id>`. None unless ledger.report_before_start is true and `report` has an entry. They are the steps of `parts`, outside a
    loop, up to and with ledger.start_after, whose on_false is stop (the default): an `end` stop there runs no report."""
    ledger, parts, report = (doc.get(key) if isinstance(doc, dict) else None for key in ("ledger", "parts", "report"))
    if not isinstance(ledger, dict) or ledger.get("report_before_start") is not True or not isinstance(report, list) or not report:
        return set()
    stops = set()
    for entry in parts if isinstance(parts, list) else []:
        if not isinstance(entry, dict):
            continue
        if "step" in entry and entry.get("on_false", "stop") == "stop" and isinstance(entry.get("id"), str):
            stops.add(entry["id"])
        if entry.get("id") == ledger.get("start_after"):
            break
    return stops


def report_copy_match(name, base_id, kinds, stops):
    """The stop of `stops` when name is a module id that the copy of `report` makes for the report entry base_id (GW37): base_id
    alone, or with a suffix of another row of WINDMILL_ID_SUFFIXES that the entry gets, then `_at_` and the id of the stop. Else
    None. So `write_at_plan` and `write_now_at_plan` meet the copy of `write` at the stop `plan`, and `write_at_noon` does not."""
    for stop in sorted(stops):
        end = "_at_" + stop
        core = name[:len(name) - len(end)]
        if not name.endswith(end) or not core.startswith(base_id):
            continue
        if core == base_id or any(kind in kinds and pattern.fullmatch(core, len(base_id))
                                  for pattern, _, kind, _ in WINDMILL_ID_SUFFIXES if kind != "report-copy"):
            return stop
    return None


def windmill_suffix_reasons(entries, copy_stops=()):
    """(where, name, text) for each entry of `entries` (the pairs of where and entry that all_entries gives) whose id is the id of
    another entry plus a suffix that the Windmill builder gives that other entry (#277). copy_stops: report_copy_stops of the file,
    which gives each entry of `report` the kind report-copy (GW37)."""
    found = [(where, entry) for where, entry in entries if isinstance(entry, dict) and isinstance(entry.get("id"), str)]
    by_id = {entry["id"]: entry for _, entry in found}
    around = set()
    for _, entry in found:
        effect = entry.get("effect")
        if isinstance(effect, dict) and isinstance(effect.get("around"), list):
            around.update(name for name in effect["around"] if isinstance(name, str))
    found_reasons = []
    for where, entry in found:
        name = entry["id"]
        for base_where, base in found:
            base_id = base["id"]
            if base is entry or not name.startswith(base_id):
                continue
            kinds = windmill_entry_kinds(base, ".do[" in base_where, base_id in around, by_id)
            if copy_stops and base_where.startswith("report"):
                kinds = kinds | {"report-copy"}
            for pattern, shown_suffix, kind, what in WINDMILL_ID_SUFFIXES:
                if kind not in kinds:
                    continue
                if kind == "report-copy":
                    stop = report_copy_match(name, base_id, kinds, copy_stops)
                    if stop is None:
                        continue
                    shown_suffix, what = name[len(base_id):], what.replace("<stop>", stop)
                elif not pattern.fullmatch(name, len(base_id)):
                    continue
                found_reasons.append((where, name, f"id {name}: the windmill engine builds {what} under the id {base_id} + {shown_suffix}, "
                                                   f"which is this id ({base_id} is at {base_where}), so the two ids build as one module id"))
                break
    return found_reasons


def check_engine_ids(doc):
    """No id of any entry, at any depth, is one that an engine keeps for itself (GW38), or the id of another entry plus a suffix
    that the Windmill builder adds to that entry's id (#277). `decide` stays as unique-id has it."""
    rule = "engine-id"
    problems = []
    entries = all_entries(doc)
    for where, entry in entries:
        name = entry.get("id") if isinstance(entry, dict) else None
        if isinstance(name, str):
            why = engine_id_reason(name)
            if why:
                problems.append(reason(rule, where, f"id {name}: {why}"))
    for where, _, text in windmill_suffix_reasons(entries, report_copy_stops(doc)):
        problems.append(reason(rule, where, text))
    return problems


def check_step_name(name, steps, where):
    """A step names an entry of engines/step-runner/steps.json."""
    if isinstance(name, str) and name in steps:
        return []
    return [reason("step-name", where, f"step {shown(name)} is not in steps.json")]


def check_tool_name(name, tools, where):
    """A tool names a Lite read of engines/lite-replay/tools.json or tools-investigation.json."""
    if isinstance(name, str) and name in tools:
        return []
    return [reason("tool-name", where, f"tool {shown(name)} is not in tools.json or tools-investigation.json")]


def check_on_false(entry, where):
    """on_false is stop (the default), go_on, or end (GW34 of #148: a stop that ends the run at finish_run with no report). `end`
    is for a `step` entry of `parts`, never inside a loop's do list, in `report` or in approval.then."""
    if "on_false" in entry and entry["on_false"] not in ON_FALSE_WORDS:
        return [reason("on-false-word", where, f"on_false must be stop, go_on or end, got {shown(entry['on_false'])}")]
    if entry.get("on_false") == "end" and (not where.startswith("parts[") or ".do[" in where or "step" not in entry):
        return [reason("on-false-word", where, "on_false end is for a step entry of parts, not inside a for_each, in report or in "
                       "approval.then")]
    return []


def check_tries(entry, where):
    """tries is a whole number of 1 or more, and only on a step entry."""
    if "tries" not in entry:
        return []
    problems = []
    if "step" not in entry:
        problems.append(reason("tries-only-on-step", where, "tries is only for a step entry"))
    if not (is_int(entry["tries"]) and entry["tries"] >= 1):
        problems.append(reason("tries-only-on-step", where, f"tries must be a whole number of 1 or more, got {shown(entry['tries'])}"))
    return problems


def check_for_each_shape(entry, where, used_ids):
    """A for_each entry has `as` (a name no id uses) and `do` (a list). as, do, key and collect belong to no other entry."""
    rule = "for-each-shape"
    if "for_each" not in entry:
        return [reason(rule, where, f"{key} is only for a for_each entry") for key in ("as", "do", "key", "collect") if key in entry]
    problems = []
    name = entry.get("as")
    if not (isinstance(name, str) and IDENT.fullmatch(name)):
        problems.append(reason(rule, where, f"as must name the item, got {shown(name)}"))
    elif name in used_ids:
        problems.append(reason(rule, where, f"as {name} is also an id of this file"))
    if not isinstance(entry.get("do"), list):
        problems.append(reason(rule, where, f"do must be a list of entries, got {shown(entry.get('do'))}"))
    return problems


def check_nested_for_each(entry, where):
    """No for_each inside the do list of a for_each (GW15)."""
    if "for_each" not in entry or not isinstance(entry.get("do"), list):
        return []
    problems = []
    for index, inner in enumerate(entry["do"]):
        if isinstance(inner, dict) and "for_each" in inner:
            problems.append(reason("nested-for-each", describe(f"{where}.do", index, inner), "a for_each inside a for_each is refused, loop once over flat rows"))
    return problems


# ---------------------------------------------------------------- paths and scope


def dollar_value_problem(path, input_keys):
    """None for an allowed $ value, else why not. $run needs a key of `input`, a built-in value has no fields."""
    root, dot, rest = path.partition(".")
    if root == "$run":
        if rest in input_keys:
            return None
        return f"{path} needs $run.<key> with a key of input"
    if root in DOLLAR_VALUES:
        # The dot decides, not the text after it: `$now.` has an empty field (#164).
        return None if not dot else f"{root} has no fields"
    return f"{root} is not a value of the file: the values are {', '.join(DOLLAR_VALUES)} and $run.<key>"


def exports_of(entry):
    """The names an entry makes readable to the entries after it: its id, and for a loop only its own id."""
    name = entry.get("id")
    return [(name, kind_of(entry))] if isinstance(name, str) else []


def kind_of(entry):
    for kind in KINDS:
        if kind in entry:
            return kind
    return "step"


def readable_in_list(entries, index):
    """The ids of the entries that run before entries[index] in its own list."""
    names = {}
    for entry in entries[:index]:
        if isinstance(entry, dict):
            for name, kind in exports_of(entry):
                names[name] = kind
    return names


def scope_at(entries, index, outer):
    """What an entry can read: the outer names, and the entries before it in its list."""
    scope = dict(outer)
    scope.update(readable_in_list(entries, index))
    return scope


def sections_before(section):
    return SECTIONS_BEFORE[section]


def outer_scope(doc, section):
    """The ids that a section reads from the sections before it (a whole list of each: they ran first)."""
    scope = {}
    for earlier in sections_before(section):
        entries = list_of_section(doc, earlier)
        scope.update(scope_at(entries, len(entries), {}))
    if section == "then":
        scope[DECIDE_ID] = "decide"
    return scope


def list_of_section(doc, section):
    if section == "then":
        approval = doc.get("approval")
        return approval.get("then") if isinstance(approval, dict) and isinstance(approval.get("then"), list) else []
    return doc.get(section) if isinstance(doc.get(section), list) else []


def section_of_where(where):
    if where.startswith("approval.then"):
        return "then"
    return "report" if where.startswith("report") else "parts"


def unreadable(name, ctx, where, role, text):
    """The reason for a name that is not readable here: section-order when it is in a later section, else the role."""
    section = ctx.section_of.get(name)
    if section is not None and SECTIONS.index(section) > SECTIONS.index(ctx.current_section):
        return reason("section-order", where, f"{text}, and {name} is in {section}, which runs after {ctx.current_section}")
    return reason(role, where, text)


def resolve_path(path, scope, ctx, where, role):
    """Problems of one path: a $ value the file allows, or `<name>.field` where name is readable here."""
    if not isinstance(path, str):
        return [reason(role, where, f"a path is text, got {shown(path)}")]
    if path.startswith("$"):
        why = dollar_value_problem(path, ctx.input_keys)
        return [] if why is None else [reason("dollar-values", where, why)]
    if not all(IDENT.fullmatch(part) for part in path.split(".")):
        return [reason(role, where, f"{shown(path)} is not a path: name.field, $run.<key> or a $ value")]
    root = path.split(".")[0]
    if root in scope:
        return []
    if root in ctx.everywhere:
        return [unreadable(root, ctx, where, role, f"{path} reads {root}, which does not run earlier in this list or an outer one")]
    return [reason(role, where, f"{path} reads {root}, which is not an id or an as name of this file")]


class Context:
    """What the path rules need: the ids of the whole file and their sections, and the keys of input."""

    def __init__(self, doc):
        self.ids = set()
        self.everywhere = {}
        self.section_of = {}
        self.loops = {}  # the for_each entries by id, for the trimmed form of in (#276)
        self.current_section = "parts"
        for where, entry in all_entries(doc):
            if isinstance(entry, dict):
                for name, kind in exports_of(entry):
                    self.ids.add(name)
                    self.everywhere[name] = kind
                    self.section_of[name] = section_of_where(where)
                    if "for_each" in entry:
                        self.loops.setdefault(name, entry)
                if isinstance(entry.get("as"), str):
                    self.everywhere.setdefault(entry["as"], "as")
        if isinstance(doc.get("approval"), dict):
            self.ids.add(DECIDE_ID)
            self.everywhere[DECIDE_ID] = "decide"
            self.section_of[DECIDE_ID] = "then"
        ledger = doc.get("ledger")
        self.start_after = ledger.get("start_after") if isinstance(ledger, dict) else None
        self.report_before_start = isinstance(ledger, dict) and ledger.get("report_before_start") is True  # GW37b
        # Where start_after sits in parts (the number in `parts[2]`), for an effect in parts: it must come after that entry.
        parts = doc.get("parts") if isinstance(doc.get("parts"), list) else []
        part_ids = [e.get("id") if isinstance(e, dict) else None for e in parts]
        self.start_after_index = part_ids.index(self.start_after) if self.start_after in part_ids else None
        keys = doc.get("input")
        # Only the text keys: file-shape refuses a list that holds a list or an object, and set() of one would crash first (#164).
        self.input_keys = set(k for k in keys if isinstance(k, str)) if isinstance(keys, list) else set()


# The two roles whose path becomes one ledger value (#334), and what fits there. An effect is never inside a loop, so the item name
# of a loop is readable in neither role.
LEDGER_VALUE_ROLES = ("path-run-key", "path-effect")
LEDGER_VALUE_READS = {
    "path-run-key": ["a field of a step's output that ran up to start_after (name.output.field)"],
    "path-effect": ["a field of a step's output (name.output.field)"],
}


def ledger_field(role, where):
    """The row of LEDGER_DOLLAR_FITS that a path of this role is read for: the key of ledger (`ledger.started_by`), or an effect key."""
    return "effect" if role == "path-effect" else where.rsplit(".", 1)[-1]


def ledger_fits(role, where):
    """What fits in the role of a ledger value (#341): the reads, $run.<key> and the $ values of its row, as a sentence end."""
    items = [*LEDGER_VALUE_READS[role], "$run.<key>", *LEDGER_DOLLAR_FITS[ledger_field(role, where)]]
    return f"{', '.join(items[:-1])} or {items[-1]}"


def ledger_dollar_problem(value, role, where):
    """The refusal of a $ value that ledger_step cannot take in this role (#341), as a list of reasons. $now has its own reason
    where NOW_IN_LEDGER has one for the role (the three ledger paths and an effect key), and a $ value with a field or one that is
    not a value of the file is for resolve_path."""
    field = ledger_field(role, where)
    if value not in DOLLAR_VALUES or value in LEDGER_DOLLAR_FITS[field]:
        return []
    if value == "$now" and field in NOW_IN_LEDGER:
        return [reason(role, where, NOW_IN_LEDGER[field])]
    return [reason(role, where, LEDGER_DOLLAR_REFUSED[field].format(value=value, fits=ledger_fits(role, where)))]


def read_path(path, scope, ctx, where, role):
    """Problems of one path of `in`, `for_each`, `key`, an effect key or a ledger start path: resolve_path, and no field read after
    a loop id (#325). A loop's value is a list of the per-item results, so `each.x` names nothing: one engine sent {} and the
    other threw, a key of a map in went missing, and a ledger or effect key went null. The whole loop (`each`) is still fine in
    in, for_each and key, and the item name inside the loop's do (`x`, kind as) everywhere it is readable. The refusal says only to read the loop whole: the item name is not
    readable in every role (not in for_each, ledger paths or an effect outside the loop).
    The ledger start paths and an effect key (LEDGER_VALUE_ROLES) are each one value, and ledger_step refuses a list (the null the
    engines send for an effect key too) before any SQL, so a loop id there, bare or with a field, stops every run (#334): the
    whole loop is refused for those two roles, with the advice of what fits there."""
    found = resolve_path(path, scope, ctx, where, role)
    if found or not isinstance(path, str) or path.startswith("$"):
        return found
    root = path.split(".")[0]
    if scope.get(root) != "for_each":
        return found
    if role in LEDGER_VALUE_ROLES:
        what = f"reads {root}, which is a loop" if path == root else f"reads a field of {root}, which is a loop"
        return [reason(role, where, f"{path} {what}: its value is a list of the per-item results, and here one value is needed, "
                                    f"which ledger_step refuses as a list. Read {ledger_fits(role, where)} instead")]
    if "." not in path:
        return found
    return [reason(role, where, f"{path} reads a field of {root}, which is a loop: its value is a list of the per-item results, "
                                f"so {path} names nothing. Read {root} whole instead")]


def read_in(path, scope, ctx, where):
    """Problems of one path of `in` (#325)."""
    return read_path(path, scope, ctx, where, "path-in")


def check_in(entry, where, scope, ctx):
    """in is one path for the whole body, or a map of keys to paths and {"value": ...} constants."""
    role = "path-in"
    if "in" not in entry:
        return []
    body = entry["in"]
    if isinstance(body, str):
        return read_in(body, scope, ctx, f"{where} in")
    if not isinstance(body, dict):
        return [reason(role, where, f"in must be a path or a map of paths, got {shown(body)}")]
    if "path" in body and (any(isinstance(body.get(name), list) for name in TRIM_LISTS) or isinstance(body.get("where"), dict)):
        return [reason(TRIM_RULE, f"{where} in", "the trimmed form of a loop is the value of a key of a map in, not the whole body: "
                                                  'give {"<key>": {"path": ..., "keep": ..., "drop": ..., "where": ...}}')]
    problems = []
    for key, value in body.items():
        here = f"{where} in.{key}"
        if not key:
            problems.append(reason(role, where, "in has an empty key"))
        elif isinstance(value, dict) and "path" in value:
            problems += check_trim(value, here, scope, ctx)
        elif isinstance(value, dict):
            if list(value) != ["value"]:
                problems.append(reason(role, here, f'a constant is {{"value": ...}}, got {shown(value)}'))
        else:
            problems += read_in(value, scope, ctx, here)
    return problems


def trim_names(loop):
    """The names a trimmed record keeps or drops from: the loop's `as` and the ids of its `do` list (#276)."""
    names = [item for item in (entry.get("id") for entry in entries_of(loop.get("do"))) if isinstance(item, str)]
    if isinstance(loop.get("as"), str):
        names.append(loop["as"])
    return names


def trim_where_problems(found, here, names, scope, ctx):
    """The problems of the `where` of the trimmed form: {"field": <dotted path in a record>, "equals": <a path readable here>} (#276).
    The field starts with the loop's `as` or the id of its `do` list. Equals is a path with a dot: no $ value and no loop id."""
    if not isinstance(found, dict) or sorted(found) != sorted(WHERE_KEYS):
        return [reason(TRIM_RULE, here, f"where is an object with the keys {' and '.join(WHERE_KEYS)} and no other, got {shown(found)}")]
    problems = []
    field = found["field"]
    parts = field.split(".") if isinstance(field, str) else []
    if len(parts) < 2 or not all(IDENT.fullmatch(part) for part in parts):
        problems.append(reason(TRIM_RULE, here, f"where field is a dotted path of at least two names, got {shown(field)}"))
    elif parts[0] not in names:
        problems.append(reason(TRIM_RULE, here, f"where field {shown(field)} starts with {parts[0]}, which is not the as name or an id of the do list of the loop"))
    equals = found["equals"]
    if not isinstance(equals, str) or equals.startswith("$") or "." not in equals:
        problems.append(reason(TRIM_RULE, here, f"where equals is a path with a dot that is not a $ value, got {shown(equals)}"))
    else:
        unread = resolve_path(equals, scope, ctx, here, TRIM_RULE)
        problems += unread
        # A loop id reads a list of records, not one value. At run time equals resolves to None, so the trim keeps nothing, on every server (#276)
        if not unread and scope.get(equals.split(".")[0]) == "for_each":
            problems.append(reason(TRIM_RULE, here, f"where equals {shown(equals)} starts with {equals.split('.')[0]}, which is the id of a loop, not one value"))
    return problems


def trim_list_problems(label, items, here, names, allowed_first):
    """The problems of one keep or drop list: not empty, only text, no repeats, and the first part of each name is one of allowed_first."""
    if not isinstance(items, list) or not items:
        return [reason(TRIM_RULE, here, f"{label} must be a non-empty list, got {shown(items)}")]
    problems = []
    seen = set()
    for item in items:
        parts = item.split(".") if isinstance(item, str) else []
        if not parts or not all(IDENT.fullmatch(part) for part in parts):
            what = "a name" if label == "keep" else "a dotted path of names"
            problems.append(reason(TRIM_RULE, here, f"{label} holds {what}, got {shown(item)}"))
        elif label == "keep" and len(parts) > 1:
            problems.append(reason(TRIM_RULE, here, f"keep holds the name of one part of a record, got the dotted path {shown(item)}: use drop for a part inside it"))
        elif item in seen:
            problems.append(reason(TRIM_RULE, here, f"{label} names {shown(item)} twice"))
        elif parts[0] not in names:
            problems.append(reason(TRIM_RULE, here, f"{label} {shown(item)} starts with {parts[0]}, which is not the as name or an id of the do list of the loop"))
        elif parts[0] not in allowed_first:
            problems.append(reason(TRIM_RULE, here, f"{label} {shown(item)} starts with {parts[0]}, which keep leaves out"))
        if isinstance(item, str):
            seen.add(item)
    return problems


def check_trim(value, where, scope, ctx):
    """The trimmed form of a loop, a value of a map `in`: {"path": <loop id>, "keep": [...], "drop": [...], "where": {...}} (#276).
    The path names a loop with no key and no collect, whose records the entry gets without the records that fail where,
    and each record that is left cut to keep and drop."""
    problems = []
    extra = [key for key in value if key not in TRIM_KEYS]
    if extra:
        problems.append(reason(TRIM_RULE, where, f"{', '.join(shown(key) for key in extra)} is not a key of the trimmed form: its keys are {', '.join(TRIM_KEYS)}"))
    if not any(name in value for name in TRIM_KEYS[1:]):
        problems.append(reason(TRIM_RULE, where, "the trimmed form needs keep, drop or where"))
    path = value["path"]
    if not (isinstance(path, str) and IDENT.fullmatch(path)):
        return problems + [reason(TRIM_RULE, where, f"path must be the id of a loop, got {shown(path)}")]
    found = resolve_path(path, scope, ctx, where, TRIM_RULE)
    if found:
        return problems + found
    loop = ctx.loops.get(path) if scope.get(path) == "for_each" else None
    if loop is None:
        return problems + [reason(TRIM_RULE, where, f"path {path} is not a loop: only the records of a for_each entry are trimmed")]
    for key in ("key", "collect"):
        if key in loop:
            problems.append(reason(TRIM_RULE, where, f"path {path} is a loop with {key}, which has no list of records to trim"))
    if problems:
        return problems
    names = trim_names(loop)
    if "where" in value:
        problems += trim_where_problems(value["where"], where, names, scope, ctx)
    kept = value.get("keep")
    if "keep" in value:
        problems += trim_list_problems("keep", kept, where, names, names)
    allowed = kept if isinstance(kept, list) and not problems else names
    if "drop" in value:
        problems += trim_list_problems("drop", value["drop"], where, names, allowed)
    return problems


def check_when(entry, where, scope, ctx):
    """when is the id of an earlier step: it must continue for this entry to run. A tool or a loop never branches."""
    role = "path-when"
    if "when" not in entry:
        return []
    target = entry["when"]
    if not (isinstance(target, str) and IDENT.fullmatch(target)):
        return [reason(role, where, f"when must be an id, got {shown(target)}")]
    if target not in scope:
        if target in ctx.everywhere:
            return [unreadable(target, ctx, where, role, f"when {target} does not run earlier in this list or an outer one")]
        return [reason(role, where, f"when {target} is not an id of this file")]
    if scope[target] not in ("step", "effect", "decide"):
        return [reason(role, where, f"when {target} is a {scope[target]}, and only a step has a continue to branch on")]
    return []


def check_for_each_path(entry, where, scope, ctx):
    """The list that a for_each loops over is a path to something that ran earlier."""
    if "for_each" not in entry:
        return []
    return read_path(entry["for_each"], scope, ctx, f"{where} for_each", "path-for-each")  # a field of an earlier loop too (#325)


def check_key(entry, where, scope, ctx):
    """key is a path of the item (or of what ran before the loop) that names each item's record."""
    if "key" not in entry or "for_each" not in entry:
        return []
    return read_path(entry["key"], scope, ctx, f"{where} key", "path-key")  # a field of an earlier loop too (#325)


def check_collect(entry, where):
    """collect is the id of an entry in the loop's own do list."""
    role = "path-collect"
    if "collect" not in entry or "for_each" not in entry:
        return []
    inner = [e.get("id") for e in entries_of(entry.get("do"))]
    if entry["collect"] not in inner:
        return [reason(role, where, f"collect {shown(entry['collect'])} is not an id in this loop's do list")]
    return []


def effect_shape_problems(entry, effect, where):
    """The keys and values of the effect object (GW31), each a reason of path-effect."""
    role = "path-effect"
    problems = []
    extra = [key for key in entry if key not in EFFECT_ENTRY_KEYS]
    if extra:
        problems.append(reason(role, where, f"an effect entry has only id, effect and when, got {', '.join(extra)}"))
    unknown = [key for key in effect if key not in EFFECT_KEYS]
    if unknown:
        problems.append(reason(role, where, f"effect has no key {', '.join(map(str, unknown))}: its keys are {', '.join(EFFECT_KEYS)}"))
    problems += [reason(role, where, f"effect.{key} is required") for key in EFFECT_REQUIRED if key not in effect]
    low, high = STALE_RANGE
    stale = effect.get("stale_after_seconds")
    if "stale_after_seconds" in effect and not (is_int(stale) and low <= stale <= high):
        problems.append(reason(role, where, f"effect.stale_after_seconds must be a whole number from {low} to {high}, got {shown(stale)}"))
    if "take_over_stale" in effect and not (is_int(effect["take_over_stale"]) and effect["take_over_stale"] in (0, 1)):
        problems.append(reason(role, where, f"effect.take_over_stale must be 0 or 1, got {shown(effect['take_over_stale'])}"))
    for key in ("prefix", "step_name"):
        value = effect.get(key)
        if key in effect and not (isinstance(value, str) and LEDGER_VALUE.fullmatch(value)):
            problems.append(reason(role, where, f"effect.{key} must be text of letters, digits and : . _ + - (1 to 200), got {shown(value)}"))
    if "stops" in effect:
        stops = effect["stops"]
        if not isinstance(stops, dict) or set(stops) != set(STOP_DECISIONS):
            problems.append(reason(role, where, f"effect.stops is {{already_done, in_progress}}, got {shown(stops)}"))
        else:
            for decision in STOP_DECISIONS:
                if not (isinstance(stops[decision], str) and WORD.fullmatch(stops[decision])):
                    problems.append(reason(role, where, f"effect.stops.{decision} must be an outcome word, got {shown(stops[decision])}"))
    if "release_on" in effect:
        words = effect["release_on"]
        if not (isinstance(words, list) and all(isinstance(w, str) and WORD.fullmatch(w) for w in words)):
            problems.append(reason(role, where, f"effect.release_on must be a list of outcome words, got {shown(words)}"))
    return problems


def check_effect(entry, index, entries, outer, where, ctx, label="parts"):
    """effect (GW31): an entry of its own, after its `around` run. begin_step runs before the first around entry, finish_step after
    the last, so the key and `when` read only what ran before that first one."""
    role = "path-effect"
    if "effect" not in entry:
        return []
    if label.endswith(".do"):
        # label is "<where of the loop>.do" for the do list of a loop, and the section name for a section's own list. The LangGraph
        # interpreter, the n8n generator and the Windmill builder all refuse an effect there: a retried item would claim its key again.
        return [reason(role, where, "an effect inside a loop is refused by every engine: a retried item would claim its key again, "
                                    "so give the effect its own entry in parts or report")]
    if label == "approval.then":
        # finish_run has closed the run before approval.then runs, so every begin_step there is refused for a run that is not started.
        return [reason(role, where, "an effect in approval.then is refused: finish_run has already ended the run, so begin_step "
                                    "would fail every time. Put the effect in parts or report")]
    effect = entry["effect"]
    if not isinstance(effect, dict):
        return [reason(role, where, f"effect is an object, got {shown(effect)}")]
    problems = effect_shape_problems(entry, effect, where)
    around = effect.get("around")
    if "around" not in effect:
        return problems
    if not (isinstance(around, list) and around and all(isinstance(name, str) for name in around)):
        return problems + [reason(role, where, f"effect.around must be a list of ids, got {shown(around)}")]
    ids = [e.get("id") if isinstance(e, dict) else None for e in entries]
    positions = [ids.index(name) if name in ids else None for name in around]
    if any(position is None or position >= index for position in positions):
        return problems + [reason(role, where, f"effect.around {around} must name entries of this list that run earlier")]
    if positions != list(range(positions[0], positions[0] + len(positions))):
        return problems + [reason(role, where, f"effect.around {around} must be one run of entries, in list order, with none between")]
    if positions[-1] != index - 1:
        # The finish of the key is at the carrier, so the run ends just before it and every interpreter has one place for it (#164).
        return problems + [reason(role, where, f"effect.around {around} must end at the entry just before this one")]
    last = entries[positions[-1]]
    if "step_name" not in effect and "step" not in last:
        problems.append(reason(role, where, f"effect.step_name is required when the last of around ({around[-1]}) is not a step"))
    if entry.get("when") in around:
        problems.append(reason(role, where, "effect when must name an entry before the first of around: begin_step runs before it"))
    # An around entry that is skipped or goes on after a stop would get finish_step `finished` for an effect that did not run, and the
    # ledger would hold the key as done. The effect's own `when` skips the whole run of around entries. `end` stays allowed (GW34).
    for name in around:
        inner = entries[ids.index(name)]
        if "when" in inner:
            problems.append(reason(role, where, f"effect.around entry {name} has a when: the effect's own when skips its around entries"))
        if inner.get("on_false") == "go_on":
            problems.append(reason(role, where, f"effect.around entry {name} has on_false go_on: a stop there must reach finish_step"))
    if label == "parts" and ctx.start_after_index is not None and ctx.start_after_index >= positions[0]:
        problems.append(reason(role, where, f"effect.around starts at or before ledger.start_after ({ctx.start_after}): begin_step needs a started run"))
    # GW37b: an effect records its own step in a started run, and a run that stops before start_after never starts one.
    if where.startswith("report") and ctx.report_before_start:
        problems.append(reason(role, where, "an effect in report is refused when ledger.report_before_start is true: "
                                            "a run that stops before start_after never starts, and an effect needs a started run"))
    scope = scope_at(entries, positions[0], outer)
    if "key" not in effect:
        return problems
    # A $ value that ledger_step cannot take as a key stops every begin_step of the file (#341).
    refused = ledger_dollar_problem(effect["key"], role, f"{where} effect.key") if isinstance(effect["key"], str) else []
    return problems + (refused or read_path(effect["key"], scope, ctx, f"{where} effect.key", role))


# ---------------------------------------------------------------- the whole file


def check_names(doc, steps, tools):
    """Every step and tool of an entry, and the steps of ledger and approval, is a name that exists."""
    problems = []
    for where, entry in all_entries(doc):
        if not isinstance(entry, dict):
            continue
        if isinstance(entry.get("step"), str):
            problems += check_step_name(entry["step"], steps, where)
        if isinstance(entry.get("tool"), str):
            problems += check_tool_name(entry["tool"], tools, where)
    ledger = doc.get("ledger")
    if isinstance(ledger, dict) and isinstance(ledger.get("step"), str):
        problems += check_step_name(ledger["step"], steps, "ledger.step")
    approval = doc.get("approval")
    if isinstance(approval, dict):
        for key in ("check", "decide"):
            if isinstance(approval.get(key), str):
                problems += check_step_name(approval[key], steps, f"approval.{key}")
    return problems


def check_entries(doc, ctx):
    """The rules of one entry, for every entry of the file."""
    problems = []
    used_ids = ctx.ids
    for where, entry in all_entries(doc):
        problems += check_entry_kind(entry, where)
        if not isinstance(entry, dict):
            continue
        problems += check_on_false(entry, where)
        problems += check_tries(entry, where)
        problems += check_for_each_shape(entry, where, used_ids)
        problems += check_nested_for_each(entry, where)
    return problems


def walk_list(entries, label, outer, ctx):
    """The path rules for one list of entries, and for the do list of each loop in it."""
    problems = []
    if not isinstance(entries, list):
        return problems
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        where = describe(label, index, entry)
        scope = scope_at(entries, index, outer)
        problems += check_in(entry, where, scope, ctx)
        problems += check_when(entry, where, scope, ctx)
        problems += check_effect(entry, index, entries, outer, where, ctx, label)
        if "for_each" in entry:
            problems += check_for_each_path(entry, where, scope, ctx)
            inner = dict(scope)
            if isinstance(entry.get("as"), str):
                inner[entry["as"]] = "as"
            problems += check_key(entry, where, inner, ctx)
            problems += check_collect(entry, where)
            problems += walk_list(entry.get("do"), f"{where}.do", inner, ctx)
    return problems


def check_paths(doc, ctx):
    problems = []
    for section in SECTIONS:
        label = "approval.then" if section == "then" else section
        ctx.current_section = section
        problems += walk_list(list_of_section(doc, section), label, outer_scope(doc, section), ctx)
    return problems


def is_id_of_file(doc, name):
    """Whether any entry of the file, in any section or loop, has this id."""
    return any(isinstance(e, dict) and e.get("id") == name for _, e in all_entries(doc))


def check_start_after(doc):
    """ledger.start_after is the id of a step in parts, not inside a loop: start_run runs after it continues."""
    ledger = doc.get("ledger")
    if not isinstance(ledger, dict) or not isinstance(ledger.get("start_after"), str):
        return []
    name = ledger["start_after"]
    rule = "ledger-start-after"
    for entry in entries_of(doc.get("parts")):
        if entry.get("id") == name:
            if "step" not in entry:
                return [reason(rule, "ledger.start_after", f"{name} is a {kind_of(entry)}, and start_run waits for the continue of a step")]
            # The LangGraph interpreter refuses the file when the step is skipped by a when or goes on after a stop (on_false go_on or
            # end): start_run runs only after the step continues, and a step that is skipped or stopped never reaches it. Any other
            # on_false is a word that on-false-word refuses already.
            if entry.get("on_false") in ("go_on", "end") or "when" in entry:
                return [reason(rule, "ledger.start_after", f"{name} has on_false go_on or end or a when, and start_run runs only after it continues")]
            return []
    where = "in report, in approval.then or inside a loop, where it runs after start_run" if is_id_of_file(doc, name) else "not an id of this file"
    return [reason(rule, "ledger.start_after", f"{name} is not an entry of parts: {where}")]


def check_run_key(doc, ctx):
    """ledger.run_key, scheduled_for and started_by (GW21, #208) are paths that start_run can read: a $ value, or what ran up to
    start_after. A value that is not text is the file-shape reason alone."""
    role = "path-run-key"
    ledger = doc.get("ledger")
    if not isinstance(ledger, dict):
        return []
    parts = doc.get("parts") if isinstance(doc.get("parts"), list) else []
    ids = [e.get("id") if isinstance(e, dict) else None for e in parts]
    start = ledger.get("start_after")
    index = ids.index(start) + 1 if start in ids else 0
    scope = scope_at(parts, index, {})
    ctx.current_section = "parts"
    problems = []
    for key in LEDGER_START_PATHS:
        if isinstance(ledger.get(key), str) and ledger[key]:
            if ledger[key] == "$now":
                # An engine resolves these with no clock (GW24, #227): a schedule time or a starter is never the clock, and a
                # run_key read from it would differ between start_run and finish_run.
                problems.append(reason(role, f"ledger.{key}", NOW_IN_LEDGER[key]))
                continue
            # A $ value that ledger_step cannot take here stops every start_run of the file (#341, and $engine in started_by, GW24b).
            refused = ledger_dollar_problem(ledger[key], role, f"ledger.{key}")
            if refused:
                problems += refused
                continue
            problems += read_path(ledger[key], scope, ctx, f"ledger.{key}", role)
    return problems


def check_ledger_report(doc, ctx):
    """ledger.report (GW22a of #148, #208) is the id of a step of the report section, with no further path: finish_run sends that
    step's whole answer, which the ledger step reads for the run status. A field of the answer, a $ value, a step of parts, the
    as name of a loop, a loop or a tool of report, an id of approval.then and a name that is not in the file are each refused."""
    ledger = doc.get("ledger")
    if not isinstance(ledger, dict) or not (isinstance(ledger.get("report"), str) and ledger["report"]):
        return []
    name = ledger["report"]
    where = "ledger.report"
    rule = "path-report"
    top = entries_of(doc.get("report"))
    for entry in top:
        if entry.get("id") == name:
            if "step" in entry:
                return []
            return [reason(rule, where, f"{name} is a {kind_of(entry)}, and finish_run sends the answer of a step")]
    if name.startswith("$") or not all(IDENT.fullmatch(part) for part in name.split(".")):
        return [reason(rule, where, f"{shown(name)} is not the id of a step in report: give the id alone, not a $ value or a text that is no id")]
    if "." in name:
        root = name.split(".")[0]
        if any(e.get("id") == root and "step" in e for e in top):
            return [reason(rule, where, f"{name} is a path: finish_run sends the whole answer of {root}, so give {root} alone")]
        return [reason(rule, where, f"{name} is a path, and {root} is not a step in report: give the id of a step in report alone")]
    section = "then" if name == DECIDE_ID else ctx.section_of.get(name)
    if section == "then":
        return [reason("section-order", where, f"{name} is in then, which runs after report")]
    if section == "parts":
        return [reason(rule, where, f"{name} is in parts, not in report")]
    if section == "report":
        return [reason(rule, where, f"{name} is inside a loop of report, which leaves no answer to send")]
    if name in ctx.everywhere:
        return [reason(rule, where, f"{name} is an as name, not the id of a step in report")]
    return [reason(rule, where, f"{name} is not an id of this file")]


def check_approval_after(doc):
    """approval.after is the id of a step in parts or report: the one an engine may call again for each wait (GW16)."""
    approval = doc.get("approval")
    if not isinstance(approval, dict) or not isinstance(approval.get("after"), str):
        return []
    name = approval["after"]
    rule = "approval-after"
    for section in ("parts", "report"):
        for entry in entries_of(doc.get(section)):
            if entry.get("id") == name:
                if "step" in entry:
                    return []
                return [reason(rule, "approval.after", f"{name} is a {kind_of(entry)}, and the wait calls a step again")]
    return [reason(rule, "approval.after", f"{name} is not a step in parts or report")]


def evaluate(doc, steps, tools):
    """The reasons that a workflow file is refused, in the order of the rules. An empty list is a valid file."""
    too_deep = check_depth(doc)
    if too_deep:
        return too_deep
    problems = check_file_shape(doc)
    if not isinstance(doc, dict):
        return problems
    if "trigger" in doc:
        problems += check_trigger(doc["trigger"])
    ctx = Context(doc)
    problems += check_entries(doc, ctx)
    problems += check_unique_ids(doc)
    problems += check_engine_ids(doc)
    problems += check_names(doc, steps, tools)
    problems += check_paths(doc, ctx)
    problems += check_start_after(doc)
    problems += check_run_key(doc, ctx)
    problems += check_ledger_report(doc, ctx)
    problems += check_approval_after(doc)
    return problems


# ---------------------------------------------------------------- the command line


def answer(status, reasons):
    return {"status": status, "continue": status == "ok" and not reasons, "reasons": reasons}


def decode(data):
    """Text from bytes in UTF-8 or UTF-16, which PowerShell 5 writes with a redirect."""
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


# What a names file gives when it is not the shape the checker reads: a precondition, not a failure of the checker.
NAMES_ERRORS = (OSError, ValueError, KeyError, TypeError)


def check_arguments(argv):
    """The usage reason unless the checker got exactly one argument, the workflow file."""
    return [] if len(argv) == 2 else ["usage: python check_workflow.py <workflow file>"]


def main(argv=None, stdout=None, names=None):
    argv = sys.argv if argv is None else argv
    stdout = sys.stdout if stdout is None else stdout
    try:
        usage = check_arguments(argv)
        if usage:
            output = answer("precondition", usage)
        else:
            try:
                with open(argv[1], "rb") as handle:
                    text = decode(handle.read())
                doc = json.loads(text)
            except OSError as error:
                output = answer("precondition", [f"cannot read the file: {error.strerror}"])
            except ValueError as error:
                output = answer("precondition", [f"the file is not JSON: {error}"])
            except RecursionError:
                output = answer("ok", too_deep_to_read())
            else:
                try:
                    steps, tools = names if names is not None else load_names()
                except NAMES_ERRORS as error:
                    output = answer("precondition", [f"cannot read the names of steps and tools: {type(error).__name__}"])
                else:
                    output = answer("ok", evaluate(doc, steps, tools))
    except Exception as error:
        output = answer("error", [f"the check failed: {type(error).__name__}: {error}"])
    stdout.write(json.dumps(output, indent=2) + "\n")
    return 0 if output["continue"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
