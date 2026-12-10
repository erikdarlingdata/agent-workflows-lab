"""Rules and fixtures for the n8n exports that more than one test file reads (#148 part 9). A test file imports them from here, not
from test_morning_check_workflow.py, which the removal of the hand wiring deletes.

    the steps of the runner: STEPS, LIMITS, RUNNER_URL, too_short
    the webhook key of every export: EXPORTS, HOOK_CREDENTIAL, UNPUBLISH_HEADING, unpublished_in, webhook_key_problems
    the approval wait run offline and the size refusal of a check: WAIT_STATE, FIRST_CHECK, SECOND_CHECK, RUNNER_413, RUNNER_429,
        RUNNER_504, SIZE_ROUNDS, WAIT_REQUESTS, Decided, approval_rounds, check_label, size_refusal_problems, OLD_RESUME_CHECK

Nothing here reads engines/n8n/workflows/morning-check.json or oncall.json by name (EXPORTS reads every file of the folder), and
nothing here imports LangGraph code. The code is moved from test_morning_check_workflow.py as it was.
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import n8n_offline  # noqa: E402  (the approval wait run offline)

STEPS = {s["name"] for s in json.loads((ROOT / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]}
RUNNER_URL = "http://host.docker.internal:5199/steps/"

LIMITS = {s["name"]: s["timeout_seconds"] for s in json.loads((ROOT / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]}


def too_short(nodes, limits):
    """The names of the HTTP steps whose wait in n8n (options.timeout, in ms) is not longer than the limit of the runner for
    the step they call (timeout_seconds in steps.json). A step with no wait set counts as too short, because n8n has no
    wait of its own that a reader can see here."""
    return [n["name"] for n in nodes if n["type"] == "n8n-nodes-base.httpRequest"
            and n["parameters"].get("options", {}).get("timeout", 0) <= limits[n["parameters"]["url"][len(RUNNER_URL):]] * 1000]


WAIT_STATE = "Wait state"
# The resume_check before #243: the last run of "Check resume", which an answer refused for its size replaced (GW28).
OLD_RESUME_CHECK = "={{ $('Check resume').isExecuted ? ($('Check resume').last().json.output ?? null) : null }}"

# GW28 and GW29 (#243): an answer refused for its size before the check ran is no check, so decide gets the last check that ran.
# The approval wait of an export is run offline from "Wait state" (n8n_offline.PausableRun, with the answer of the step that built
# the requests in place): a first answer whose check refuses it, a second answer, then the end of the wait with no answer. The
# runner's 413 carries `refused` body_too_large. A 429 or a 504 has no such marker, so it counts as a check and decide gets null.
FIRST_CHECK = {"status": "ok", "continue": False,
               "output": {"status": "ok", "continue": False, "resume": False, "reasons": ["the first answer is refused by its check"]}}
SECOND_CHECK = {"status": "ok", "continue": False,
                "output": {"status": "ok", "continue": False, "resume": False, "reasons": ["the second answer is refused by its check"]}}
RUNNER_413 = {"status": "error", "continue": False, "error": "the body is over 20000 bytes (max_body_bytes of the runner config)",
              "refused": "body_too_large"}
RUNNER_429 = {"status": "unavailable", "continue": False,
              "error": "step approval-check-resume is already running, the most at once is 1. Try again later"}
RUNNER_504 = {"status": "error", "continue": False, "exit_code": None, "output": None, "stderr_tail": "",
              "error": "step approval-check-resume timed out after 45 s and was killed"}
# (the second round, what the runner answers to the check of the second answer or None when the export makes no call, the body of
# the second answer, what decide gets as resume_check)
SIZE_ROUNDS = [
    ("the runner refuses the check of the second answer for its size", RUNNER_413, "x" * 2000, FIRST_CHECK["output"]),
    ("the runner is busy for the check of the second answer", RUNNER_429, None, None),
    ("the check of the second answer timed out", RUNNER_504, None, None),
    ("the check of the second answer refuses it", SECOND_CHECK, None, SECOND_CHECK["output"]),
]
WAIT_REQUESTS = [{"request_id": "0123456789abcdef", "payload_hash": "aa"}]


class Decided(Exception):
    """The run is stopped at the call of decide, whose body is what the case reads (the fixes report after it is not run)."""


def approval_rounds(wf, after, second, body):
    """The wait of `wf` run offline: the first answer (its check answers FIRST_CHECK), the second answer with `body` (its check
    answers `second`), then the end of the wait, up to the call of decide. `after` is the node whose answer holds the requests and
    `wait_until`. Returns the bodies of the check calls and the bodies that decide got."""
    calls, decided = [], []

    def step(name, sent):
        if name == "approval-check-resume":
            calls.append(sent)
            return json.loads(json.dumps(FIRST_CHECK if len(calls) == 1 else second))
        if name == "morning-check-approval-decide":
            decided.append(sent)
            raise Decided()
        raise RuntimeError(f"the wait called {name}")

    run = n8n_offline.PausableRun(wf, step, lambda tool, arguments: "{}", "42")
    run.seen[after] = {"items": [{"status": "ok", "continue": True,
                                  "output": {"continue": True, "requests": WAIT_REQUESTS, "wait_until": "2026-01-01T01:00:00Z"}}], "executed": True}
    try:
        run.start(WAIT_STATE, [{}])
        for item in ({"headers": {"authorization": "Bearer first.answer.token"}, "body": None},
                     {"headers": {"authorization": "Bearer second.answer.token"}, "body": body}):
            run.resume(False, item)
        run.resume(True, None)
    except Decided:
        pass  # size_refusal_problems names a decide that came before the end of the wait
    finally:
        run.close()
    return calls, decided


def check_label(value):
    for label, check in (("the first check", FIRST_CHECK), ("the second check", SECOND_CHECK)):
        if value == check["output"]:
            return label
    return "null" if value is None else "another value"


def size_refusal_problems(wf, after="Build approvals", rounds=SIZE_ROUNDS):
    """For each second round, the number of check calls (one when the export refuses the body itself) and the resume_check that
    decide gets after the wait ends."""
    problems = []
    for what, second, body, want in rounds:
        calls, decided = approval_rounds(wf, after, second, body)
        made = 1 if second is None else 2
        if len(calls) != made:
            problems.append(f"{what}: {len(calls)} check calls are made, not {made}")
        if len(decided) != 1:
            problems.append(f"{what}: decide is called {len(decided)} times")
        elif decided[0].get("wait_ran_out") is not True:
            problems.append(f"{what}: decide is called before the end of the wait")
        elif check_label(decided[0].get("resume_check")) != check_label(want):
            problems.append(f"{what}: decide gets {check_label(decided[0].get('resume_check'))} as resume_check, not {check_label(want)}")
    return problems


# Every webhook of every export takes the key of the morning check (#495, item 6). A published webhook with no key starts a run
# for any caller on this computer, and each run stores its execution data. An export that cannot take the key is named in the
# README, under the heading below, with the line that unpublishes it, and the test then lets it through.
EXPORTS = {path.name: json.loads(path.read_bytes().decode("utf-8")) for path in sorted((ROOT / "engines" / "n8n" / "workflows").glob("*.json"))}
HOOK_CREDENTIAL = {"httpHeaderAuth": {"id": "morningCheckHook001", "name": "Morning check webhook key"}}
UNPUBLISH_HEADING = "### Webhooks that stay unpublished"


def unpublished_in(readme):
    """The workflow ids that the README names for unpublishing under UNPUBLISH_HEADING, and nowhere else: the other unpublish
    lines of the README are for loading a changed export again."""
    if UNPUBLISH_HEADING not in readme:
        return set()
    section = readme.split(UNPUBLISH_HEADING, 1)[1].split("\n#", 1)[0]
    return set(re.findall(r"unpublish:workflow --id=(\w+)", section))


def webhook_key_problems(exports, unpublished):
    problems = []
    for file, wf in sorted(exports.items()):
        for node in wf["nodes"]:
            # Every step with a webhookId opens a URL: a Webhook, a Form Trigger, a chat trigger. Only a Wait resumes a run that
            # is already there, and it starts none (#521).
            if "webhookId" not in node or node["type"] == "n8n-nodes-base.wait":
                continue
            if node["parameters"].get("authentication") != "headerAuth" or node.get("credentials") != HOOK_CREDENTIAL:
                if wf["id"] not in unpublished:
                    problems.append(f"{file}: the webhook {node['name']} has no header authentication with the credential "
                                    f"Morning check webhook key, and {wf['id']} is not in the unpublish list of the README")
    return problems
