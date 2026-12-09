"""Runs change-significance once for each metric of a change set (#147 section 2, step 10, #191).

    python engines/change-review/cr_significance.py < input.json

change-significance exits 1 for regression, watch and undecided, which its contract reads as `continue` false. Here a regression is
the result and not a stop, so this step runs the check for each metric and answers ok with `continue` true. Nothing branches on the
`continue` or the exit code of a check, or on `verdict` (#147, as R4): change-verdict reads the results.

Input (JSON object):
    metrics  the `metrics` of change-samples: a list of inputs of change-significance. Each has metric.name, a non-empty text, and the
             names are all different. The list may be empty (every metric was not collected).

Each metric is one run of components/change-significance/change_significance.py with its input on standard input, for at most
`check_seconds` of config.json. An exit code of 0 or 1 with an output that is a JSON object with a text `status` is the result of the
check, whatever its decision. Any other end is a crash or a timeout: the result is {metric, status: error, decision: undecided,
reasons}, so that metric is `undecided` and the others still run. The name of the metric is put into a result that has none.

Output: status, lite_status, continue, outcome, results, reasons.
    ok            results holds one entry for each metric, in the order of the input. continue is true, and this is so when a check
                  answered regression, watch or undecided, and when a check crashed.
    precondition  the input is not valid. Outcome bad_input, continue false.
"""
import json
import subprocess
import sys

import cr_common as cr

CHECK = cr.ROOT / "components" / "change-significance" / "change_significance.py"


def check_one(metric_input, seconds):
    """The result of one run of the check: its output when it ended with 0 or 1 and wrote a JSON object with a text status, else
    {status: error, decision: undecided, reasons}."""
    name = metric_input["metric"]["name"]
    failed = {"metric": {"name": name}, "status": "error", "decision": "undecided", "continue": False}
    try:
        done = subprocess.run([sys.executable, str(CHECK)], input=json.dumps(metric_input).encode("utf-8"), capture_output=True,
                              timeout=seconds)
    except subprocess.TimeoutExpired:
        return {**failed, "reasons": [f"the check of {name} ran past {seconds} seconds"]}
    except OSError as e:
        return {**failed, "reasons": [f"the check of {name} did not start: {e.__class__.__name__}"]}
    try:
        out = json.loads(done.stdout.decode("utf-8"))
    except ValueError:
        out = None
    if done.returncode not in (0, 1) or not isinstance(out, dict) or not isinstance(out.get("status"), str):
        return {**failed, "reasons": [f"the check of {name} crashed: exit code {done.returncode}, no result"]}
    if not isinstance(out.get("metric"), dict) or not out["metric"].get("name"):
        out["metric"] = {**(out["metric"] if isinstance(out.get("metric"), dict) else {}), "name": name}
    return out


def run(doc, config):
    problem = cr.check_fields(doc, ("metrics",))
    if problem:
        return cr.bad_input(problem)
    metrics = doc["metrics"]
    if not isinstance(metrics, list):
        return cr.bad_input("metrics must be a list")
    names = []
    for i, item in enumerate(metrics):
        name = item.get("metric", {}).get("name") if isinstance(item, dict) and isinstance(item.get("metric"), dict) else None
        if not isinstance(name, str) or not name.strip():
            return cr.bad_input(f"metrics[{i}] has no metric.name")
        names.append(name)
    if len(set(names)) != len(names):
        return cr.bad_input("the metric names must be all different")
    results = [check_one(item, config["check_seconds"]) for item in metrics]
    undecided = [r["metric"]["name"] for r in results if r.get("decision") not in ("regression", "watch", "improvement", "no_change", "two_shapes")]
    return cr.result("ok", True, results=results,
                     reasons=[f"ran the check for {len(results)} metric(s)"] + ([f"undecided: {', '.join(undecided)}"] if undecided else []))


if __name__ == "__main__":
    sys.exit(cr.main(run))
