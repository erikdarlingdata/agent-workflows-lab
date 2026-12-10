"""The two gates of step 8 for one ready set (#147 section 2, part 9a): the baseline window and the current plus confirm window.

    python engines/change-review/cr_gates.py < input.json

Input (JSON object):
    gate_entries   {baseline, current_confirm}, as change-review-read-samples gives them: each the input of
                   morning-check-lite-to-gate (server, window_end, window_hours, collectors, collection_logs, schedules)

For each gate this step runs the code of two steps in its own process, as the runner would run them: morning-check-lite-to-gate
(engines/morning-check/lite_to_gate.py, with the runner's token command, so Lite's token is hidden in its messages) on the entry, and
collection-health-gate (components/collection-health-gate/gate.py) on its gate_input. A gate is {status, continue}, the two fields
that change-verdict and change-note read: the gate's own status and continue, and {error, false} when lite-to-gate gave no
gate_input.

Output: status, lite_status, continue, outcome, gates, reasons.
    ok, continue true    both gates continued: change-samples and the significance checks run.
    ok, continue false   a gate did not continue, outcome gate_failed: change-verdict judges the set with the gates and no samples.
    precondition         the input is not valid. Outcome bad_input, continue false.
"""
import io
import json
import sys

import cr_common as cr
import mc_common as mc
import lite_to_gate

sys.path.insert(0, str(cr.ROOT / "components" / "collection-health-gate"))
import gate as health_gate  # noqa: E402

GATES = ("baseline", "current_confirm")


def mapped(entry, token_reader):
    """The answer of lite-to-gate for one entry, as its command line gives it: the input goes through JSON, and a crash is an error."""
    try:
        return lite_to_gate.run(json.loads(json.dumps(entry)), mc.load_config(), token_reader=token_reader)
    except Exception as e:  # mc_common.main makes a crash a stop with status error, never a pass
        return {"status": "error", "continue": False, "messages": [f"the step failed: {e.__class__.__name__}"]}


def judged(gate_input):
    """The answer of the gate for one gate_input, through the gate's own main (the JSON text in and out, its depth check)."""
    out = io.StringIO()
    health_gate.main(["gate.py"], stdin=io.StringIO(json.dumps(gate_input)), stdout=out)
    return json.loads(out.getvalue())


def both_continued(gates):
    """Step 8 of #147 section 2: the samples are judged only when both gates continued."""
    return all(g["continue"] for g in gates.values())


def run(doc, config, token_reader=None):
    problem = cr.check_fields(doc, ("gate_entries",))
    if problem:
        return cr.bad_input(problem)
    entries = doc["gate_entries"]
    if not isinstance(entries, dict) or sorted(entries) != sorted(GATES) or not all(isinstance(entries[g], dict) for g in GATES):
        return cr.bad_input("gate_entries must be an object with baseline and current_confirm, each an object")
    gates, reasons = {}, []
    for name in GATES:
        answer = mapped(entries[name], token_reader)
        if not answer.get("gate_input"):
            gates[name] = {"status": "error", "continue": False}
            reasons.append(f"the {name} gate got no gate input: {mc.shown('; '.join(str(m) for m in answer.get('messages') or []), 200)}")
            continue
        result = judged(answer["gate_input"])
        gates[name] = {"status": result.get("status") or "error", "continue": result.get("continue") is True}
        reasons.append(f"the {name} gate answered {mc.shown(str(gates[name]['status']), 40)}")
    both = both_continued(gates)
    return cr.result("ok", both, None if both else "gate_failed", gates=gates, reasons=reasons)


if __name__ == "__main__":
    sys.exit(cr.main(lambda doc, config: run(doc, config, token_reader=lite_to_gate.runner_token)))
