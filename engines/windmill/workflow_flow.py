"""Builds a Windmill flow from a workflow file (schema 1, components/workflow-spec/README.md) (part 6a of #148). build(doc) returns the flow
in the shape of a flow.json of the wmill CLI (summary, description, value.modules, schema), with the text of no script in it: each module names a script of engines/windmill/scripts as "!inline <file>", and
push.py puts the text in. The file must pass components/workflow-spec/check_workflow.py first. This module decides nothing
about the morning check and holds no logic of it: a step is a call of runner_step.py, a Lite read a call of lite_call.py.

The shapes, from #148 section 4 and the rulings GW13 to GW16:
- Every call has continue_on_error, so a failed call answers {"error": ...} and the flow goes on. A step with `tries` n retries
  n - 1 times, 2 seconds apart, and raises when the runner gave no answer, so that only that case is retried (GW9).
- A step whose on_false is stop (the default) has the rest of its list nested under a branchone on its `continue`. The other arm
  answers the stop record {step, status, outcome} (stop_record.py). `report` and `finish_run` come after the nest, at the level
  of start_run, so a stop after start_run reaches them. A stop before start_run ends the run: a clean one (ok or empty) with
  {"stopped": outcome}, any other by raising. After finish_run a stop that is not clean raises (rule 6).
- A module inside a branch is not readable outside it, so each nest arm ends with an export module that holds the ids of the
  arm, the ids of its own nest, and the stop. A path reads an id where it is (results.<id>) or through the nest that holds it.
- for_each is a forloopflow that does not stop at an item (skip_failures false). Each arm of an item ends with a record
  (loop_record.py), so the loop's result is the list of records. key and collect are one script after the loop.
- The approval wait is a whileloopflow, `wait_loop`: the suspend step, the answer, the check, the end of the round. It is asked for only when
  the run made no stop (run_stop's stop is null): a run that ended at a clean stop ends there, as on LangGraph and n8n.
- The input of each script module that is computed from earlier answers is one JSON text (data()), which the script parses: no collected
  string is then an argument that the worker could read as a reference to a variable or a resource.
- $now is read once per step run, in a module of its own before the step (`<id>_now`). $run_at and $run_key come from engine_run.
- ledger.report_before_start true (GW37 of #148, the rule of engines/langgraph/interpreter.py): the arm of a stop with the default
  on_false at or before start_after makes the stop record, which raises for a failure (GW37a: no report, no ledger call). For a
  clean stop (ok or empty, GW37b) the arm then holds a copy of `report`, with no start_run and no finish_run, and the run ends
  with the first stop of the stop and the report (GW23): it raises for a failure of the report, else it answers {stop, stopped}.
  A module id is one name in the whole flow, so each module of the copy ends in `_at_<id of the stop>`; the file's ids stay the
  keys of the records and the exports. A path of the copy to an id of `parts` after the stop, which did not run, reads null for
  the id and nothing for a path into it, as the interpreter reads it. An `end` stop there ends the run with no report (GW34).

THE PATH RULE, written once (field-2's rule, GW13). A value that a module takes is one of:
  - a plain path: results.<id>, flow_input.<key>, flow_input.iter.value or resume, then ?.<field> for each field;
  - one object literal of such paths and JSON constants: ({ key: path, other: "text" });
  - a plain path and `?? {}`, for a whole body read from a step that goes on (GW20);
  - as a value of that object literal, the trimmed form of a loop (#276): TRIM_HEAD called with a plain path, keep (null or a list of
    names), drop (a list of lists of names) and where (null, or [the names of a field, a plain path]), which cuts the records as project_records.py does;
and nothing else. plain_problems(expr) says what is wrong with an expression. The only other expressions are the fixed templates:
a branch test (a plain path === true, or === null for the run's stop, branch_problems), a loop iterator (a plain path), the clock of $now (NOW), and the end of
the wait (STOP_AFTER_IF) and its retry (RETRY_IF).
"""
import importlib.util
import json
import re
from pathlib import Path

NAME = r"[A-Za-z_][A-Za-z0-9_]*"
ROOTS = rf"(?:results\.{NAME}|flow_input\.iter\.value|flow_input\.(?!iter(?![A-Za-z0-9_])){NAME}|resume)"
PATH = rf"{ROOTS}(?:\?\.{NAME})*"
CONSTANT = r'(?:true|false|null|-?[0-9]+(?:\.[0-9]+)?|"(?:[^"\\]|\\.)*")'
# The trimmed form of a loop in `in` (#276): TRIM_HEAD called with the path of the loop's records, keep (null or the names), drop
# (the dotted paths, each split into its parts) and where (null, or the field split into its names and the plain path of `equals`).
# TRIM_HEAD is the rules of components/workflow-spec/project_records.py in JavaScript,
# one fixed text, so the entry is a plain path plus the constants of the file: no code of the file's reaches an expression.
# It is one expression with no `return`, no semicolon and no statement, as the flow's own rules need: Windmill reads an input
# expression that holds `return` as a function body. The recursive cut is passed to itself, and `reduce` stands for the loop.
TRIM_HEAD = (
    "((r, k, d, w) => ((obj) => ((cut) => Array.isArray(r) ? (w === null ? r : r.filter((o) => typeof w[1] === 'string' && "
    "w[0].reduce((c, f) => obj(c) && Object.prototype.hasOwnProperty.call(c, f) ? c[f] : undefined, o) === w[1])).map((o) => !obj(o) ? o : "
    "d.reduce((c, p) => cut(cut, c, p), k === null ? o : Object.fromEntries(Object.entries(o).filter(([x]) => k.includes(x))))) : r)"
    "((cut, v, p) => !obj(v) || !Object.prototype.hasOwnProperty.call(v, p[0]) ? v : "
    "p.length === 1 ? Object.fromEntries(Object.entries(v).filter(([x]) => x !== p[0])) : "
    "((inner) => inner === v[p[0]] ? v : Object.fromEntries(Object.entries(v).map(([x, y]) => [x, x === p[0] ? inner : y])))"
    "(cut(cut, v[p[0]], p.slice(1)))))"
    "((v) => v !== null && typeof v === 'object' && !Array.isArray(v)))"
)
STRING = r'"(?:[^"\\]|\\.)*"'
NAMES = rf"\[(?:{STRING}(?:, {STRING})*)?\]"
WHERE = rf"(?:null|\[{NAMES}, {PATH}\])"
TRIM_CALL = rf"{re.escape(TRIM_HEAD)}\({PATH}, (?:null|{NAMES}), \[(?:{NAMES}(?:, {NAMES})*)?\], {WHERE}\)"
ENTRY = rf"{NAME}: (?:{PATH}|{CONSTANT}|{TRIM_CALL})"
PATH_RE = re.compile(PATH)
OBJECT_RE = re.compile(rf"\(\{{(?: {ENTRY}(?:, {ENTRY})* )?\}}\)")
# A whole body read from a step that goes on: the path, then `?? {}` for a step that stopped and left no object (GW20).
WHOLE_RE = re.compile(rf"{PATH} \?\? \{{\}}")
# A branch test is a plain path === true (a step that goes on), or a plain path === null (no stop: the run ends at any stop, clean or not).
BRANCH_RE = re.compile(rf"(?:{PATH} === null \|\| )?{PATH} === true|{PATH} === null")

NOW = r"({ now: new Date().toISOString().replace(/\.\d+Z$/, 'Z') })"
STOP_AFTER_IF = "result.resumed === true || result.deadline_passed === true"
RETRY_IF = "error?.name === 'RunnerDidNotAnswer'"
SUSPEND = {"required_events": 1, "timeout": 7260, "continue_on_disapprove_timeout": True}

STEP_SECONDS = {"morning-check-run-ledger": 100, "run-ledger": 100, "morning-check-read-collection-log": 330, "investigation-step": 420,
                "query-variants": 270, "morning-check-write-report-with-ledger": 190, "fix-test": 375}
TOOL_SECONDS = 60
# The Lite tools whose call is made with is_error_fails true: lite_call.py then reads an isError answer as a failed call
# and hides the token from the result (#696). Only List servers has it, as its text holds the servers.
ERROR_FAILS = {"list_servers"}
RETRY_SECONDS = 2
RUNNER = {"runner_url": "$var:f/lab/step_runner_url", "runner_key": "$var:f/lab/step_runner_key"}
# The runner's default max_body_bytes (step_runner.DEFAULT_MAX_BODY_BYTES, the interpreter's MAX_BODY_BYTES): runner_step.py and
# wait_step.py do not send a body of more bytes, and the step stops with status error and outcome body_too_large (#212).
MAX_BODY_BYTES = 6_000_000
# #255: the key of an effect unit's answer that holds the answers of its `around` entries, by id (effect_end.py writes it, under
# the same name). No key of the unit uses it (the answer's own keys, stop, stopped and go_on), so an around id cannot be shadowed.
AROUND_KEY = "around"
LITE = {"lite_url": "$var:f/lab/lite_mcp_url", "lite_token": "$var:f/lab/lite_mcp_token"}
# Names the builder makes for itself. A file id may not use them: a module id is one name in the whole flow.
RESERVED = {"engine_run", "start_run", "finish_run", "run_stop", "run_failed", "wait_loop", "wait_for_approval", "answer",
            "check_resume", "wait_end", "decide_input", "stop", "approval_runs"}


def checker():
    """The module of components/workflow-spec/check_workflow.py, loaded from its path so that no import path is changed."""
    path = Path(__file__).resolve().parents[2] / "components" / "workflow-spec" / "check_workflow.py"
    spec = importlib.util.spec_from_file_location("check_workflow_of_the_builder", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def plain_problems(expr):
    """What is wrong with the expression of an input transform, as a list of texts: empty when it is a plain path or one
    object literal of plain paths and constants (or the clock of $now), alone or inside data()'s JSON.stringify( )."""
    if not isinstance(expr, str):
        return [f"{expr!r} is not text"]
    expr = unwrapped(expr)
    if expr == NOW or expr == "({})" or PATH_RE.fullmatch(expr) or OBJECT_RE.fullmatch(expr) or WHOLE_RE.fullmatch(expr):
        return []
    return [f"{expr[:80]!r} is not a plain path, an object literal of plain paths, or the clock of $now"]


def branch_problems(expr):
    return [] if isinstance(expr, str) and BRANCH_RE.fullmatch(expr) else [f"{str(expr)[:80]!r} is not a plain path === true or === null"]


def static(value):
    return {"type": "static", "value": value}


def js(expr):
    return {"type": "javascript", "expr": expr}


def data(expr):
    """The input of a script module that is computed from earlier answers: the value of the expression as one JSON text, which the
    script parses (json.loads). The worker replaces a string of the form of a variable or resource reference ($var:..., $res:...)
    in the arguments of a job, at the top level and inside an object or a list. A collected string that had that form would
    become the value of a variable, such as the runner key or the Lite token. As a JSON text the whole argument starts with a brace,
    a bracket, a quote or a digit and not with `$`, and the strings inside it are not arguments, so nothing in it is replaced,
    whether or not the worker resolves a computed input. Only the constants of the flow (static) hold references."""
    return js(f"JSON.stringify({expr})")


def unwrapped(expr):
    """The expression inside data(): what the path rule (plain_problems) reads. Any other text is returned as it is."""
    head, tail = "JSON.stringify(", ")"
    return expr[len(head):-len(tail)] if isinstance(expr, str) and expr.startswith(head) and expr.endswith(tail) else expr


class Scope:
    """One list of modules (the flow, a branch arm or a loop body): the ids it defines, its nest, and the ids that nest exports."""

    def __init__(self, parent=None, as_name=None, suffix=None):
        self.parent, self.as_name = parent, as_name
        # GW37: the end of each module id made in this list, `_at_<id>` in the copy of `report` for a stop before start_run, else
        # empty. A list inside takes its parent's. The ids in defs are the file's (and the builder's own), with no suffix.
        self.suffix = suffix if suffix is not None else (parent.suffix if parent is not None else "")
        # (nest module id, ids it exports): a list may hold two, the nest of `parts` and the nest of `report`.
        self.defs, self.nests = [], []
        # nest module id -> the key of its answer that holds the exported ids (#255): an effect's unit keeps its around answers
        # under one key, so an around id never meets the unit's own keys (stop, stopped, go_on, and the answer's). Other nests
        # export their ids at the top of their answer, as the export module makes it.
        self.under = {}

    def chain(self):
        scope = self
        while scope is not None:
            yield scope
            scope = scope.parent

    def exports(self):
        return self.defs + [i for _, exported in self.nests for i in exported if i not in self.defs]


class Builder:
    def __init__(self, doc):
        self.doc, self.ids, self.resume = doc, set(), "results.engine_run?.resume_url"
        self.counts = {}
        # The ids of the steps with on_false go_on: a step that stopped leaves no output, so a path through it can be missing.
        self.go_on = set()
        # GW37: while the copy of `report` for a stop before start_run is built, the end of each module id it makes, and the ids
        # of `parts` (an id of them that is not readable there did not run: did_not_run). Else "" and None.
        self.suffix, self.not_run = "", None

        def collect(entries):
            for e in entries:
                if "step" in e and e.get("on_false") == "go_on":
                    self.go_on.add(e["id"])
                if "effect" in e:
                    # M1 of PR 252: the around entries of an effect that `when` skipped did not run, and a later path through one
                    # reads nothing, as it does through a step that stopped.
                    self.go_on.update(e["effect"]["around"])
                collect(e.get("do", []))
        collect(doc["parts"] + doc["report"] + doc.get("approval", {}).get("then", []))
        # GW31: the effect entry that starts at each first `around` entry, where begin_step runs. An effect inside a loop is refused
        # (the interpreters refuse it too: a retried item would claim its key again).
        self.starts = {}
        for e in doc["parts"] + doc["report"] + doc.get("approval", {}).get("then", []):
            if "effect" in e:
                self.starts[e["effect"]["around"][0]] = e
            for item in e.get("do", []):
                if "effect" in item:
                    raise ValueError(f"{item['id']}: an effect inside a loop is not built (a retried item would claim its key again)")

    # ---- modules
    def module(self, mid, summary, value, **extra):
        mid += self.suffix
        if mid in self.ids:
            raise ValueError(f"the module id {mid!r} is used twice: a file id may not be one of the builder's own ids")
        self.ids.add(mid)
        return {"id": mid, "summary": summary, "value": value, **extra}

    def script(self, mid, summary, file, transforms, **extra):
        value = {"type": "rawscript", "language": "python3", "content": "!inline " + file, "input_transforms": transforms}
        return self.module(mid, summary, value, **extra)

    def branch(self, mid, summary, test, arm, default):
        return self.module(mid, summary, {"type": "branchone", "branches": [{"summary": "true", "expr": test, "modules": arm}],
                                          "default": default})

    def numbered(self, prefix):
        self.counts[prefix] = self.counts.get(prefix, 0) + 1
        return f"{prefix}{self.counts[prefix]}"

    # ---- paths
    @staticmethod
    def nest_path(scope, nest_id):
        """The path of the object that holds the ids a nest exports: its answer, or the key of it that holds them (Scope.under)."""
        return f"results.{nest_id}" + (f"?.{scope.under[nest_id]}" if nest_id in scope.under else "")

    def locate(self, name, scope):
        for s in scope.chain():
            if name in s.defs:
                return f"results.{name}{s.suffix}"
            for nest_id, exported in s.nests:
                if name in exported:
                    return f"{self.nest_path(s, nest_id)}?.{name}"
        raise ValueError(f"the path reads {name!r}, which is not an id that is readable here")

    def path(self, text, scope, now_id=None):
        if text.startswith("$run."):
            if text[len("$run."):].split(".")[0] == "iter":
                # flow_input.iter is the item of the loop that runs the module, so a manual-run input named iter would be read as it
                raise ValueError(f"{text} reads a manual-run input named iter, and flow_input.iter is the loop's own item inside a loop")
            return "flow_input." + text[len("$run."):]
        fixed = {"$engine": json.dumps("windmill"), "$execution_id": "results.engine_run?.execution_id",
                 "$run_key": "results.engine_run?.run_key", "$run_at": "results.engine_run?.run_at", "$resume_url": self.resume}
        if text in fixed:
            return fixed[text]
        if text == "$now":
            if now_id is None:
                raise ValueError("$now outside a step's own input")
            # The clock module is an id of its list like the step, so it is read through the nest that holds it (M2 of PR 207:
            # the wait builds the input of `approval.after` again from a list further out).
            return f"{self.locate(now_id, scope)}?.now"
        head, *rest = text.split(".")
        suffix = "".join("?." + field for field in rest)
        if any(s.as_name == head for s in scope.chain()):
            return "flow_input.iter.value" + suffix
        return self.locate(head, scope) + suffix

    def trimmed(self, v, scope, now_id):
        """The trimmed form of a loop (#276): the records the path gives, read as any path is, then cut by TRIM_HEAD (the rules of
        project_records.py). keep and drop are the file's own constants, drop with each dotted path split into its parts."""
        keep = "null" if v.get("keep") is None else json.dumps(v["keep"])
        drop = json.dumps([path.split(".") for path in v.get("drop") or []])
        where = v.get("where")
        # `equals` is read as any path is. A path that reads nothing gives undefined in the flow, which keeps no record, as a value
        # that is not a string does in project_records.py.
        cond = "null" if where is None else f"[{json.dumps(where['field'].split('.'))}, {self.path(where['equals'], scope, now_id)}]"
        return f"{TRIM_HEAD}({self.path(v['path'], scope, now_id)}, {keep}, {drop}, {cond})"

    def value(self, v, scope, now_id):
        if isinstance(v, dict) and "path" in v:
            return self.trimmed(v, scope, now_id)
        if isinstance(v, dict):
            if set(v) != {"value"} or isinstance(v["value"], (dict, list)):
                raise ValueError(f"a constant is {{\"value\": <text, number, true, false or null>}}, not {v!r}")
            return json.dumps(v["value"], allow_nan=False)
        return self.path(v, scope, now_id)

    def did_not_run(self, text, scope):
        """GW37: True for a path of the copy of `report` (for a stop before start_run) whose head is an id of `parts` that is not
        readable there. Such an entry comes after the stop and did not run. The interpreter reads it as null, and a path into it
        as nothing (resolve in engines/langgraph/interpreter.py). False everywhere else, where such a path raises in locate."""
        if self.not_run is None or not isinstance(text, str) or text.startswith("$"):
            return False
        head = text.split(".")[0]
        if head not in self.not_run or any(s.as_name == head for s in scope.chain()):
            return False
        try:
            self.locate(head, scope)
        except ValueError:
            return True
        return False

    def body(self, spec, scope, now_id=None, drop=()):
        if spec is None:
            return "({})"
        if isinstance(spec, str):
            if self.did_not_run(spec, scope):
                if "." not in spec:
                    # the interpreter sends a body of null here, and a body of the runner is an object
                    raise ValueError(f"{spec}: a whole body that is an id of parts after the stop is null, which is no body")
                return "({})"  # a path into an entry that did not run gives nothing, and the interpreter sends {}
            # A whole body read from a step that goes on is {} when that step stopped and left no object (ruling GW20 on #148: the
            # gate gets {} after a to_gate stop, as the interpreter sends), since a body of null is no object for the runner.
            return self.path(spec, scope, now_id) + (" ?? {}" if spec.split(".")[0] in self.go_on else "")
        pairs = []
        for key, v in spec.items():
            if not re.fullmatch(NAME, key) or key == "__proto__":
                raise ValueError(f"the key {key!r} of an input map is not a plain name")
            if key in drop:
                continue
            at = v["path"] if isinstance(v, dict) and "path" in v else v  # the loop of a trimmed form reads as any path
            if self.did_not_run(at, scope):
                # GW37: an entry that did not run reads null, and a path into it leaves its key out, as in the interpreter
                # (the trimmed form of null is null)
                if "." not in at:
                    pairs.append(f"{key}: null")
                continue
            pairs.append(f"{key}: {self.value(v, scope, now_id)}")
        return "({ " + ", ".join(pairs) + " })" if pairs else "({})"

    def uses_now(self, spec):
        return spec == "$now" or (isinstance(spec, dict) and any(v == "$now" for v in spec.values()))

    # ---- entries
    def runner(self, mid, step, body, tries=1, seconds=None):
        transforms = {"step": static(step), "body": data(body), "timeout_seconds": static(seconds or STEP_SECONDS.get(step, 60)),
                      **{k: static(v) for k, v in RUNNER.items()}, "max_body_bytes": static(MAX_BODY_BYTES)}
        extra = {"continue_on_error": True}
        if tries > 1:
            transforms["raise_when_unreachable"] = static(True)
            extra["retry"] = {"constant": {"attempts": tries - 1, "seconds": RETRY_SECONDS}}
        return self.script(mid, f"Step {step}", "runner_step.py", transforms, **extra)

    def call(self, e, mid, scope, now_id):
        if "step" in e:
            return self.runner(mid, e["step"], self.body(e.get("in"), scope, now_id), e.get("tries", 1))
        transforms = {"tool": static(e["tool"]), "arguments": data(self.body(e.get("in"), scope, now_id)),
                      "timeout_seconds": static(TOOL_SECONDS), **{k: static(v) for k, v in LITE.items()},
                      # GW36 (#148): a tool answers its parsed answer, as LangGraph's lite() does, and not the MCP result
                      "answer_only": static(True)}
        if e["tool"] in ERROR_FAILS:
            transforms["is_error_fails"] = static(True)
        return self.script(mid, f"Lite {e['tool']}", "lite_call.py", transforms, continue_on_error=True)

    def stops(self, e):
        # `end` (GW34) stops the list like the default does: the difference is where the run goes next (end_check.py)
        return "step" in e and e.get("on_false", "stop") in ("stop", "end")

    def entry(self, e, scope):
        """The modules of one entry, without the nest that its stop makes."""
        if "effect" in e:
            raise ValueError(f"{e['id']}: an effect is not built by this part")
        eid, out = e["id"], []
        if "for_each" in e:
            out = self.loop(e, scope)
        elif self.did_not_run(e.get("when"), scope):
            # GW37: the `when` names an entry after the stop, which did not run, so this one is skipped and answers null
            out.append(self.script(eid, f"{eid} skipped", "set_fields.py", {"value": static(None)}))
        else:
            # A step with `when` and a stop (the default or end) stops only when it ran and did not continue: a skip answers null and
            # goes on (workflows/oncall.json, oncall-investigation-check, GW33 and GW34). build_list reads that in its test.
            now_id = None
            if self.uses_now(e.get("in")):
                now_id = f"{eid}_now"
                out.append(self.script(now_id, f"Clock of {eid}", "set_fields.py", {"value": data(NOW)}))
                scope.defs.append(now_id)
            if e.get("when"):
                test = f"{self.locate(e['when'], scope)}?.output?.continue === true"
                inner = self.call(e, f"{eid}_call", scope, now_id)
                skipped = self.script(f"{eid}_skipped", f"{eid} skipped", "set_fields.py", {"value": static(None)})
                out.append(self.branch(eid, f"{eid}, when {e['when']} continues", test, [inner], [skipped]))
            else:
                out.append(self.call(e, eid, scope, now_id))
        scope.defs.append(eid)
        return out

    def loop(self, e, scope):
        eid, item = e["id"], e["as"]
        if self.did_not_run(e.get("when"), scope) or self.did_not_run(e["for_each"], scope):
            # GW37: a loop whose `when` or list is an entry after the stop has no item: {} for a keyed loop, else []
            return [self.script(eid, f"{eid} skipped", "set_fields.py", {"value": static({} if "key" in e else [])})]
        inner = Scope(scope, as_name=item)
        do_ids = [d["id"] for d in e["do"]]

        def record(s):
            seen = {i for sc in s.chain() for i in sc.defs}
            answers = ("({ " + ", ".join(f"{i}: results.{i}{s.suffix}" for i in do_ids if i in seen) + " })" if seen & set(do_ids)
                       else "({})")
            return [self.script(self.numbered(f"{eid}_record"), f"Record of an item of {eid}", "loop_record.py",
                                {"as_name": static(item), "item": data("flow_input.iter.value"), "ids": static(do_ids),
                                 "answers": data(answers)})]

        modules, _ = self.build_list(e["do"], inner, "record", record)
        keyed = "key" in e or "collect" in e
        loop_id = f"{eid}_loop" if keyed or e.get("when") else eid
        loop = self.module(loop_id, f"For each {item} in {e['for_each']}",
                           {"type": "forloopflow", "iterator": js(self.path(e["for_each"], scope)), "skip_failures": False,
                            "parallel": False, "modules": modules})
        arm = [loop]
        if keyed:
            transforms = {"records": data(f"results.{loop['id']}"), "key_path": static(e.get("key"))}
            if "collect" in e:
                transforms["collect"] = static(e["collect"])
            arm.append(self.script(f"{eid}_keyed" if e.get("when") else eid, f"Keyed records of {eid}", "loop_collect.py", transforms))
        if e.get("when"):
            test = f"{self.locate(e['when'], scope)}?.output?.continue === true"
            skipped = self.script(f"{eid}_skipped", f"{eid} skipped", "set_fields.py",
                                  {"value": static({} if keyed and "key" in e else [])})
            return [self.branch(eid, f"{eid}, when {e['when']} continues", test, arm, [skipped])]
        return arm

    def export(self, nest_id, scope):
        pairs = [f"{i}: results.{i}{scope.suffix}" for i in scope.defs]
        for nest, exported in scope.nests:
            pairs += [f"{i}: {self.nest_path(scope, nest)}?.{i}" for i in exported if i not in scope.defs]
            pairs.append(f"stop: results.{nest}?.stop")
        return self.script(f"{nest_id}_export", f"Ids of the arm after {nest_id}", "set_fields.py",
                           {"value": data("({ " + ", ".join(pairs) + " })" if pairs else "({})")})

    def stop_record(self, step_id, scope, raise_when_failed):
        transforms = {"step": static(step_id), "answer": data(self.locate(step_id, scope)),
                      "raise_when_failed": static(raise_when_failed)}
        return self.script(self.numbered(f"{step_id}_stopped"), f"{step_id} stopped the list", "stop_record.py", transforms)

    def effect_unit(self, effect, around, scope, kind):
        """The modules of an effect (GW31) and the entries it runs around, as one unit that answers {..., stop, stopped, go_on}
        (effect_end.py) under the id of the effect entry. begin_step runs before the first around entry, with the key made by
        effect_key.py (a path rule value has no concatenation). A begin_step that does not say go ends the unit with its stop.
        After the last around entry finish_step is sent `finished`. A stop at an around entry sends `failed` when its outcome is in
        release_on (effect_release.py) and nothing for any other stop. A `when` skips the whole unit: no call and no entry of it."""
        eid, spec, ledger = effect["id"], effect["effect"], self.doc["ledger"]
        raising = kind == "raise"
        run_key = self.path(ledger["run_key"], scope)
        key = f"{eid}_key"
        key_module = self.script(key, f"Key of {eid}", "effect_key.py",
                                 {"prefix": static(spec.get("prefix", "")), "value": data(self.path(spec["key"], scope))})
        step_name = spec.get("step_name") or around[-1]["step"]

        def ledger_call(mid, call, paths, **constants):
            """The body of the on-call driver's ledger_call: the call, its own keys, then run_key (LangGraph's ledger_body)."""
            pairs = [("call", json.dumps(call))] + [(k, json.dumps(v)) for k, v in constants.items()] + list(paths.items())
            body = "({ " + ", ".join(f"{k}: {v}" for k, v in pairs + [("run_key", run_key)]) + " })"
            return self.runner(mid, ledger["step"], body, 1)

        def finish(mid, status):
            return ledger_call(mid, "finish_step", {"effect_key": f"results.{key}?.key", "attempt": f"results.{eid}_begin?.output?.attempts"},
                               step_status=status)

        around_ids = [a["id"] for a in around]

        def read(sc):
            """The around entries that a path can read from the arm `sc` (the ones that ran, and those the arm holds), as an object
            literal of paths. An entry that did not run (a stop before it, begin_step's stop, a `when` skip) is not in the answer, and a
            later path reads it as null, as the interpreter reads an entry that did not run (M1 of PR 252)."""
            pairs = []
            for aid in around_ids:
                try:
                    pairs.append(f"{aid}: {self.locate(aid, sc)}")
                except ValueError:
                    pass
            return "({ " + ", ".join(pairs) + " })" if pairs else None

        def end(mode, answer, step=None, finish_answer=None, stops=None, sc=None):
            transforms = {"mode": static(mode), "effect": static(eid), "step": static(step or eid), "answer": data(answer),
                          "raise_when_failed": static(raising)}
            ids = read(sc) if sc is not None else None
            if ids:
                transforms["ids"] = data(ids)
            if finish_answer:
                transforms["finish"] = data(finish_answer)
            if stops:
                transforms["stops"] = static(stops)
            return self.script(self.numbered(f"{eid}_end"), f"End of {eid}", "effect_end.py", transforms)

        def after_last(sc):
            return [finish(f"{eid}_finish", "finished"), end("finish", f"results.{eid}_finish", sc=sc)]

        def at_stop(aid, sc):
            answer = self.locate(aid, sc)
            if not spec.get("release_on"):
                return [end("around", answer, aid, sc=sc)]
            check = self.script(self.numbered(f"{eid}_release"), f"Does the stop of {aid} free the key of {eid}?", "effect_release.py",
                                {"answer": data(answer), "release_on": static(spec["release_on"])})
            sent = self.numbered(f"{eid}_finish_failed")
            skipped = self.script(f"{sent}_skipped", f"No finish_step for the stop of {aid}", "set_fields.py", {"value": static(None)})
            branch = self.branch(f"{sent}_if", f"Send finish_step failed for the stop of {aid}?", f"results.{check['id']}?.release === true",
                                 [finish(sent, "failed")], [skipped])
            return [check, branch, end("around", answer, aid, f"results.{branch['id']}", sc=sc)]

        inner = Scope(scope)
        arm, _ = self.build_list(around, inner, "group", after_last, on_stop=at_stop)
        begin = ledger_call(f"{eid}_begin", "begin_step", {"effect_key": f"results.{key}?.key"}, step_name=step_name,
                            stale_after_seconds=spec["stale_after_seconds"], take_over_stale=spec.get("take_over_stale", 1))
        began_id = f"{eid}_began" if "when" in effect else eid
        began = self.branch(began_id, f"{eid}: did begin_step say go?", f"results.{eid}_begin?.output?.continue === true", arm,
                            [end("begin", f"results.{eid}_begin", stops=spec["stops"])])
        modules = [key_module, begin, began]
        if "when" in effect:
            test = f"{self.locate(effect['when'], scope)}?.output?.continue === true"
            skipped = self.script(f"{eid}_skipped", f"{eid} skipped", "set_fields.py",
                                  {"value": static({"go_on": True, "stop": None, "stopped": None})})
            modules = [self.branch(eid, f"{eid}, when {effect['when']} continues", test, modules, [skipped])]
        scope.defs.append(eid)
        # M1 of PR 252: the unit answers the around entries that ran, so a path after the effect reads one as it reads a nest's ids
        # (the spec's effect row, and the interpreter's state). An effect that stopped at begin_step, or a `when` that skipped it,
        # leaves them out, and a read gives null.
        # #255: they are read under the one key AROUND_KEY of the unit's answer. Next to stop, stopped and go_on an around entry
        # named like one of them was shadowed, and ledger.report naming it sent finish_run a null report.
        scope.nests.append((eid, around_ids))
        scope.under[eid] = AROUND_KEY
        return modules

    def build_list(self, entries, scope, kind, leaf=None, nest_arm=False, on_stop=None):
        """The modules of a list of entries, and the path of its stop (kind export only, else None). kind is `raise` (a stop ends
        the run: before start_run, and in approval.then), `export` (a stop is carried to the report), `record` (a stop ends
        one item: a record is made at the end of each arm) or `group` (the around entries of an effect: on_stop(id, scope) gives the
        modules of a stop). leaf(scope) gives the modules at the end of an arm that went on."""
        modules = []
        for n, e in enumerate(entries):
            if kind != "group" and e["id"] in self.starts:
                if self.suffix:
                    # the checker refuses an effect in report when report_before_start is true (GW37b), so a copy holds none
                    raise ValueError(f"{e['id']}: an effect in the report of a run that never started is not built (GW37b)")
                # GW31: the effect is one unit from its first around entry to its own entry, and the rest of the list follows it
                effect = self.starts[e["id"]]
                count = len(effect["effect"]["around"])
                modules += self.effect_unit(effect, entries[n:n + count], scope, kind)
                eid, nest_id = effect["id"], f"{effect['id']}_continues"
                arm = Scope(scope)
                arm_modules, _ = self.build_list(entries[n + count + 1:], arm, kind, leaf, nest_arm=kind == "export")
                stop = data(f"({{ stop: results.{eid}?.stop, stopped: results.{eid}?.stopped }})")
                default = [self.script(f"{eid}_stopped", f"{eid} stopped the list", "set_fields.py", {"value": stop})]
                modules.append(self.branch(nest_id, f"{eid} continues?", f"results.{eid}?.go_on === true", arm_modules, default))
                scope.nests.append((nest_id, arm.exports()))
                if kind == "export" and nest_arm:
                    modules.append(self.export(self.numbered("arm"), scope))
                return modules, (f"results.{nest_id}?.stop" if kind == "export" else None)
            modules += self.entry(e, scope)
            if not self.stops(e):
                continue
            eid, nest_id = e["id"], f"{e['id']}_continues"
            arm = Scope(scope)
            arm_modules, _ = self.build_list(entries[n + 1:], arm, kind, leaf, nest_arm=kind == "export", on_stop=on_stop)
            default_scope = Scope(scope)
            # kind raise with on_stop: the stops before start_run of a file with report_before_start (GW37). Only a stop with the
            # default on_false runs the report there: an `end` stop ends the run with no report, as before (GW34).
            default = {"raise": lambda: (on_stop(eid, scope) if on_stop and e.get("on_false", "stop") == "stop"
                                         else [self.stop_record(eid, scope, True)]),
                       "export": lambda: [self.stop_record(eid, scope, False)],
                       "record": lambda: leaf(default_scope),
                       "group": lambda: on_stop(eid, scope)}[kind]()
            where = self.locate(eid, scope)
            # A skipped step (its `when` did not continue) answers null and is no stop; one that ran must continue.
            test = f"{where} === null || {where}?.output?.continue === true" if e.get("when") else f"{where}?.output?.continue === true"
            nest = self.branch(nest_id, f"{eid} continues?", test, arm_modules, default)
            modules.append(nest)
            # the id of the module as made: in a copy of `report` it ends in the copy's suffix (GW37)
            scope.nests.append((nest["id"], arm.exports()))
            if kind == "export" and nest_arm:
                modules.append(self.export(self.numbered("arm"), scope))
            return modules, (f"results.{nest['id']}?.stop" if kind == "export" else None)
        if kind in ("raise", "record", "group") and leaf:
            modules += leaf(scope)
        if kind == "export" and nest_arm:
            modules.append(self.export(self.numbered("arm"), scope))
        return modules, None


def build(doc):
    """The flow (summary, description, value, schema) of a workflow file. Raises ValueError, with the reasons of the checker, for a
    file that components/workflow-spec/check_workflow.py refuses (#222: a build reads a file only after the checker passes it)."""
    check = checker()
    steps, tools = check.load_names()
    reasons = check.evaluate(doc, steps, tools)
    if reasons:
        raise ValueError("the workflow file is refused: " + "; ".join(reasons))
    b = Builder(doc)
    if "iter" in doc.get("input", []):
        raise ValueError("a manual-run input named iter is refused: flow_input.iter is the item of a loop inside a loop")
    for section in (doc["parts"], doc["report"], doc.get("approval", {}).get("then", [])):
        for e in section:
            if e["id"] in RESERVED:
                raise ValueError(f"the id {e['id']!r} is one of the builder's own")
    ledger, name = doc["ledger"], doc["workflow"]
    top = Scope()
    modules = [b.script("engine_run", "Run ids", "engine_run.py", {})]
    top.defs.append("engine_run")
    k = next(i for i, e in enumerate(doc["parts"]) if e["id"] == ledger["start_after"])
    pre, post = doc["parts"][:k + 1], doc["parts"][k + 1:]

    def ledger_call(call, scope, stop_and_report=False):
        spec = f"{{ call: {json.dumps(call)}, run_key: {b.path(ledger['run_key'], scope)}, workflow_name: {json.dumps(name)}"
        if call == "start_run":
            # GW21: each is a path of the file, read like run_key, and null when the file leaves it out (the ledger reads null as a
            # manual run, as it reads a key that is not there).
            for key in ("scheduled_for", "started_by"):
                spec += f", {key}: {b.path(ledger[key], scope) if ledger.get(key) else 'null'}"
        if stop_and_report:
            spec += ", stop: results.run_stop?.stop, report: results.run_stop?.report"
        return b.runner(call, ledger["step"], f"({spec} }})", 1)

    def after_start(scope):
        out, (more, parts_stop) = [], b.build_list(post, scope, "export")
        out += more
        ends = [e["id"] for e in post if e.get("on_false") == "end"]
        if ends and doc["report"]:
            # GW34: the stop of an entry with on_false end goes straight to finish_run, so `report` is built as one arm that a run
            # with such a stop skips. The arm exports its ids and its stop as a nest does, so report_stop and ledger.report read them.
            check = b.script("parts_end", "Did an end entry stop the list?", "end_check.py",
                             {"stop": data(parts_stop), "ends": static(ends)})
            inner = Scope(scope)
            report_modules, _ = b.build_list(doc["report"], inner, "export", nest_arm=True)
            out.append(check)
            out.append(b.branch("report_runs", "Does the report part run?", "results.parts_end?.ends === true", [], report_modules))
            scope.nests.append(("report_runs", inner.exports()))
            report_stop = "results.report_runs?.stop"
        else:
            more, report_stop = b.build_list(doc["report"], scope, "export")
            out += more
        transforms = {}
        if parts_stop:
            transforms["parts_stop"] = data(parts_stop)
        if report_stop:
            transforms["report_stop"] = data(report_stop)
        # GW22a: finish_run sends the whole answer of the report step that the file names, and no report when it names none.
        if ledger.get("report"):
            transforms["report"] = data(b.locate(ledger["report"], scope))
        out.append(b.script("run_stop", "The stop of the run, if any", "first_stop.py", transforms))
        out.append(ledger_call("finish_run", scope, True))
        after = []
        failed = b.script("run_failed_stop", "End the run as failed", "stop_run.py", {"message": data("results.run_stop?.message")})
        after.append(b.branch("run_failed", "Did a stop fail the run?", "results.run_stop?.failed === true", [failed], []))
        if "approval" in doc:
            # LangGraph and n8n end the run at any stop, so the approval is asked for only when the run made no stop. A clean stop (a
            # `write` that finds the night's files already on disk answers one) leaves run_failed untouched and would ask a person to
            # approve fixes and test them.
            after.append(b.branch("approval_runs", "Did the run end with no stop?", "results.run_stop?.stop === null",
                                  [approval(doc["approval"], scope)], []))
        out.append(b.branch("finish_run_continues", "Run finished?", "results.finish_run?.output?.continue === true", after,
                            [b.script("finish_run_stopped", "The ledger did not finish the run", "stop_record.py",
                                      {"step": static("finish_run"), "answer": data("results.finish_run"),
                                       "raise_when_failed": static(True), "earlier": data("results.run_stop?.stop")})]))
        return out

    def approval(spec, scope):
        after = spec["after"]
        entry = next(e for e in doc["parts"] + doc["report"] if e["id"] == after)
        now_id, where = f"{after}_now", b.locate(after, scope)
        if not b.uses_now(entry.get("in")) or not isinstance(entry["in"], dict):
            raise ValueError("approval.after must be a step whose input holds $now and is a map: the wait builds it again")
        rebuild = b.body(entry["in"], scope, now_id, drop=("resume_url",))
        first = f"({{ requests: {where}?.output?.requests, wait_until: {where}?.output?.wait_until }})"
        wait = b.script("wait_for_approval", "Wait for approval", "wait_step.py",
                        {"rebuild": data(rebuild), "first": data(first), "timeout_seconds": static(60), **{k: static(v) for k, v in RUNNER.items()},
                         "max_body_bytes": static(MAX_BODY_BYTES)},
                        suspend=SUSPEND, retry={"constant": {"attempts": 2, "seconds": RETRY_SECONDS}, "retry_if": {"expr": RETRY_IF}})
        answer = b.script("answer", "Answer", "set_fields.py", {"value": data("({ body: resume })")})
        check = b.runner("check_resume", spec["check"], "({ authorization: null, body: results.answer?.body, "
                                                         "requests: results.wait_for_approval?.requests })")
        end = b.script("wait_end", "Answer counts or wait_until passed?", "wait_end.py", {
            "answer_body": data("results.answer?.body"), "check_resume": data("results.check_resume"),
            "requests": data("results.wait_for_approval?.requests"), "resume_url": data("results.wait_for_approval?.resume_url"),
            "wait_until": data(f"{where}?.output?.wait_until")},
            stop_after_if={"expr": STOP_AFTER_IF, "skip_if_stopped": False})
        loop = b.module("wait_loop", "Wait until an answer counts or wait_until passes",
                        {"type": "whileloopflow", "skip_failures": False, "modules": [wait, answer, check, end]})
        inner = Scope(scope)
        inner.defs += ["wait_loop"]
        decide_input = b.script("decide_input", "Decide input", "decide_input.py", {"rounds": data("results.wait_loop")})
        decide = b.runner("decide", spec["decide"], "results.decide_input?.body")
        inner.defs += ["decide_input", "decide"]
        b.resume = "results.decide_input?.resume_url"
        then, _ = b.build_list(spec["then"], inner, "raise")
        return b.branch("approval_after", f"Did {after} continue?", f"{where}?.output?.continue === true",
                        [loop, decide_input, decide] + then, [])

    def tail(scope):
        start = ledger_call("start_run", scope)
        arm = Scope(scope)
        return [start, b.branch("start_run_continues", "Run started?", "results.start_run?.output?.continue === true", after_start(arm),
                                [b.script("start_run_stopped", "The ledger did not start the run", "stop_record.py",
                                          {"step": static("start_run"), "answer": data("results.start_run"),
                                           "raise_when_failed": static(True), "decision_outcome": static(True)})])]

    def never_started(eid, scope):
        """GW37: the arm of a stop with the default on_false at or before start_after. The stop record raises for a failure (GW37a),
        so a failure runs no report. A clean stop (GW37b) runs a copy of `report` with no start_run and no finish_run, whose
        module ids end in `_at_<eid>`. Then the run ends with the first stop of the two (GW23): it raises for a failure of the
        report, else its answer is {stop, stopped}, as the stop record of a stop before start_run answers."""
        record = b.stop_record(eid, scope, True)
        copy = Scope(scope, suffix=f"_at_{eid}")
        b.suffix, b.not_run = copy.suffix, {e["id"] for e in doc["parts"]}
        try:
            report, report_stop = b.build_list(doc["report"], copy, "export")
            given = {"parts_stop": data(f"results.{record['id']}?.stop")}
            if report_stop:
                given["report_stop"] = data(report_stop)
            stop = b.script("run_stop", "The stop of a run that never started", "first_stop.py", given)
            where = f"results.{stop['id']}"
            failed = b.script("run_failed_stop", "End the run as failed", "stop_run.py", {"message": data(f"{where}?.message")})
            end = b.script("run_end", "The run ends with its stop", "set_fields.py",
                           {"value": data(f"({{ stop: {where}?.stop, stopped: {where}?.stop?.outcome }})")})
            ended = b.branch("run_failed", "Did a stop fail the run?", f"{where}?.failed === true", [failed], [end])
        finally:
            b.suffix, b.not_run = "", None
        return [record] + report + [stop, ended]

    # GW37 holds only for a file with a report to run, as in the interpreter (report_first)
    report_first = ledger.get("report_before_start") is True and bool(doc["report"])
    more, _ = b.build_list(pre, top, "raise", tail, on_stop=never_started if report_first else None)
    modules += more
    props = {k: {"description": f"The key {k} of a manual run ($run.{k})."} for k in doc.get("input", [])}
    return {"summary": f"lab: {name} (built from the workflow file)",
            "description": f"The {name} workflow file as one Windmill flow, built by workflow_flow.py. It holds no logic of the "
                           "check: each step calls the step runner or Lite, and the flow branches only on continue.",
            "value": {"modules": modules},
            "schema": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object",
                       "order": list(doc.get("input", [])), "properties": props, "required": []}}
