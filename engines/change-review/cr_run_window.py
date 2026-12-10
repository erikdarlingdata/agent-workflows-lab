"""The window of one change review run (#147 section 1 and 2, step 1, #191).

    python engines/change-review/cr_run_window.py < input.json

The flow runs every hour. The window ends at `as_of`, the time of the run, and lasts `window_hours` of config.json (48). Every read of
the run uses the same `as_of` and `hours_back`, as investigation-step rule 9 and a replay night need. This step reads the clock, so
no wiring holds date logic.

Input (JSON object, every field optional):
    window_end    a window to run again, an ISO 8601 time with an offset or Z, not later than now. It becomes as_of as it is,
                  with its fraction dropped and written with Z. A replay passes its night here.
    execution_id  the id the engine gives this run, letters and digits, 40 at most. Without it there is no ledger_run_key.
    engine        n8n, windmill or langgraph, in lower case (default n8n). The run key starts with it, so two engines never meet a key.
    trigger       schedule or webhook: what started the run.

Output: status, lite_status, continue, outcome, as_of, window_hours, ledger_run_key, scheduled_for, started_by, reasons.
    ok            as_of is window_end, or the time of the run to the second. ledger_run_key is `<engine>:<execution_id>` or null.
                  scheduled_for is the start of the hour of the run for trigger schedule (the schedule is `0 * * * *`), else null.
    precondition  a field is not valid, or window_end is later than now. Outcome bad_input, continue false.
"""
import re
import sys
from datetime import datetime, timezone

import cr_common as cr
import mc_common as mc
from run_window import ENGINES, engine_of  # noqa: F401  (engine_of is the rule of the morning check: n8n, windmill or langgraph)


def run(doc, config, now=None):
    """`now` is for the tests: an aware datetime. Without it the clock is read."""
    problem = cr.check_fields(doc, (), ("window_end", "execution_id", "engine", "trigger"))
    if problem:
        return cr.bad_input(problem)
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    engine, problem = engine_of(doc)
    if problem:
        return cr.bad_input(problem)
    trigger, execution_id = doc.get("trigger"), doc.get("execution_id")
    if trigger not in (None, "schedule", "webhook"):
        return cr.bad_input("trigger must be schedule or webhook")
    if execution_id is not None and not (isinstance(execution_id, str) and re.fullmatch(r"[A-Za-z0-9]{1,40}", execution_id)):
        return cr.bad_input("execution_id must be 1 to 40 letters and digits")
    hours = config["window_hours"]
    if isinstance(hours, bool) or not isinstance(hours, int) or hours < 24:
        return cr.bad_input("window_hours of config.json must be a whole number of at least 24 (change-candidates refuses less)")
    if doc.get("window_end") is not None:
        try:
            end = mc.parse_time(doc["window_end"], require_offset=True).replace(microsecond=0)
        except ValueError as e:
            return cr.bad_input(str(e))
        if end > now:
            return cr.bad_input(f"window_end {mc.iso_z(end)} is later than now ({mc.iso_z(now)})")
    else:
        end = now
    scheduled_for = mc.iso_z(now.replace(minute=0, second=0)) if trigger == "schedule" else None
    return cr.result("ok", True, as_of=mc.iso_z(end), window_hours=hours,
                     ledger_run_key=f"{engine}:{execution_id}" if execution_id else None, scheduled_for=scheduled_for,
                     started_by="schedule" if trigger == "schedule" else "manual", reasons=[f"the window ends at {mc.iso_z(end)}"])


if __name__ == "__main__":
    sys.exit(cr.main(run))
