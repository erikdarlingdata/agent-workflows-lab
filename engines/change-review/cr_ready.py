"""Whether one set of change-candidates is ready for the sample reads (#147 section 2, part 9a).

    python engines/change-review/cr_ready.py < input.json

Input (JSON object):
    set    the set as change-candidates gives it: an object whose `state` is ready, too_recent, too_old or cannot_place

Output: status, lite_status, continue, outcome, state, reasons.
    ok, continue true    the state is ready: the sample reads, the two gates, change-samples and the significance checks run.
    ok, continue false   any other state, outcome not_ready: change-verdict judges the set with no samples.
    precondition         the input is not valid. Outcome bad_input, continue false.
"""
import sys

import cr_common as cr


def run(doc, config):
    problem = cr.check_fields(doc, ("set",))
    if problem:
        return cr.bad_input(problem)
    item = doc["set"]
    if not isinstance(item, dict) or not isinstance(item.get("state"), str) or not item["state"]:
        return cr.bad_input("set must be a set of change-candidates, with its state")
    if item["state"] == "ready":
        return cr.result("ok", True, None, state="ready", reasons=["the set is ready"])
    return cr.result("ok", False, "not_ready", state=item["state"], reasons=[f"the set is {cr.mc.shown(item['state'], 40)}, not ready"])


if __name__ == "__main__":
    sys.exit(cr.main(run))
