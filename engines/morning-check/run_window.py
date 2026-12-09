"""Decides the window of one morning check run: the latest window end that has already passed, and the key of that window.
Also the facts the run ledger needs about this run: its run key, the time the schedule meant, and who started it.

    python engines/morning-check/run_window.py < input.json

The window ends at a fixed hour of the day, `window_end_hour_utc` of config.json, on the hour, so that two runs of the same
night read the same window and meet the same run key. The time of the run is never the end of the window. This step reads
the clock, so that the n8n wiring holds no date logic.

Input (JSON object, every field optional):
    window_hours  the length of the window in whole hours, 1 or more. It must be `window_hours` of config.json, which is
                  also the default. The run key comes from the window end only, so a shorter window under the key of the
                  full window would leave a report that checks less than the night and blocks the full one.
    window_end    a window to run again, such as 2026-12-04T06:00:00Z. It needs an offset or Z, must be at
                  window_end_hour_utc on the hour, and must have passed already. Default: the latest one that has passed.
    trigger       schedule or webhook: what started the run. Optional, and the wiring always sends it.
    execution_id  the id the workflow engine gives this run, letters and digits, 40 at most. Optional, and the wiring always
                  sends it. Without it there is no ledger_run_key, and the ledger refuses the run.
    rerun         a whole number from 1 to 9: a person asks to write the night again. Passed on as it is.
    engine        the workflow engine that makes the call: n8n, windmill or langgraph, in lower case. The ledger run key
                  starts with it, so that the runs of two engines never meet one key. Default: n8n, so an n8n export that
                  sends nothing new keeps its keys.

Output: status, continue, window_end, window_hours, run_key, expected_collectors, ledger_run_key, scheduled_for, started_by,
rerun, messages.
    ok            window_end is the latest window end that is not after now (UTC), as 2026-12-05T06:00:00Z. run_key is
                  the key that write_report derives from it, such as 2026-12-05T06Z. At the exact hour the window that ends
                  then has passed, so the key changes on the hour and not a moment later. expected_collectors is the list
                  of config.json, so that the workflow holds no second copy of it.
                  ledger_run_key is <engine>-<execution_id>-<time of the run as yyyyMMddTHHmmssZ>, or null without an execution_id.
                  It is not the window key, because the ledger needs a key that is new for each run. The time keeps it new
                  after an engine that was set up again counts its ids from 1. scheduled_for is the latest schedule_at_utc of
                  config.json that is not after now, as 2026-12-05T07:00:00Z, for trigger schedule, and null otherwise.
                  started_by is schedule for trigger schedule and manual otherwise. rerun is as given, or null.
    precondition  a field is not valid, window_hours is not the one of config.json, expected_collectors of config.json
                  is not a non-empty list of non-empty strings, schedule_at_utc of config.json is not HH:MM, trigger,
                  execution_id, rerun or engine is not valid (engine is not exactly n8n, windmill or langgraph), or window_end is off the hour or has not passed.
                  continue is false.
"""
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mc_common as mc  # noqa: E402
from write_report import key_of_window  # noqa: E402


ENGINES = ("n8n", "windmill", "langgraph")


def engine_of(doc):
    """(engine, None) or (None, message). An absent `engine` is n8n. Any other value that is not exactly a name of
    ENGINES is refused, a null, a different case or a name with a space included, because the name opens the run key and
    a key for an engine that does not exist would file the run under no engine (#321)."""
    engine = doc.get("engine", "n8n")
    if engine in ENGINES:  # a value that is not text is never equal to a name
        return engine, None
    return None, "engine must be one of n8n, windmill or langgraph"


def ledger_facts(doc, config, now):
    """(facts, None) for the ledger, or (None, message) for an input that is not valid."""
    trigger, execution_id, rerun = doc.get("trigger"), doc.get("execution_id"), doc.get("rerun")
    engine, problem = engine_of(doc)
    if problem:
        return None, problem
    if trigger not in (None, "schedule", "webhook"):
        return None, "trigger must be schedule or webhook"
    if execution_id is not None and not (isinstance(execution_id, str) and re.fullmatch(r"[A-Za-z0-9]{1,40}", execution_id)):
        return None, "execution_id must be 1 to 40 letters and digits"
    if rerun is not None and (isinstance(rerun, bool) or not isinstance(rerun, int) or not 1 <= rerun <= 9):
        return None, "rerun must be a whole number from 1 to 9"
    at = config.get("schedule_at_utc")
    m = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", at) if isinstance(at, str) else None
    if not m:
        return None, "schedule_at_utc of config.json must be a time as HH:MM"
    scheduled_for = None
    if trigger == "schedule":
        moment = now.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
        scheduled_for = mc.iso_z(moment - timedelta(days=1) if moment > now else moment)
    return {"ledger_run_key": f"{engine}-{execution_id}-{now.strftime('%Y%m%dT%H%M%SZ')}" if execution_id else None,
            "scheduled_for": scheduled_for, "started_by": "schedule" if trigger == "schedule" else "manual",
            "rerun": rerun}, None


def run(doc, config, now=None):
    """`now` is for the tests: an aware datetime. Without it the clock is read."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    facts, problem = ledger_facts(doc, config, now)
    if problem:
        return {"status": "precondition", "continue": False, "messages": [problem]}
    hours = doc.get("window_hours", config["window_hours"])
    if isinstance(hours, bool) or not isinstance(hours, int) or hours < 1:
        return {"status": "precondition", "continue": False, "messages": ["window_hours must be a whole number of hours, 1 or more"]}
    if hours != config["window_hours"]:
        return {"status": "precondition", "continue": False,
                "messages": [f"window_hours {hours} is not the window_hours of config.json ({config['window_hours']}). "
                             "The run key is the key of the full window, so a shorter or longer read would be filed as that night"]}
    # The workflow splits this list into one read for each collector, so an empty list reads nothing, and a string or a
    # number would be read as a list of names. The same rule lite_to_gate applies to `collectors`.
    collectors = config["expected_collectors"]
    if not isinstance(collectors, list) or not collectors or not all(isinstance(c, str) and c for c in collectors):
        return {"status": "precondition", "continue": False,
                "messages": ["expected_collectors of config.json must be a list of collector names, at least one, each a non-empty string"]}
    if doc.get("window_end") is not None:
        try:
            end = mc.parse_time(doc["window_end"], require_offset=True)
            key_of_window(doc["window_end"], config)  # the hour check, with its message
        except ValueError as e:
            return {"status": "precondition", "continue": False, "messages": [str(e)]}
        if end > now:
            return {"status": "precondition", "continue": False,
                    "messages": [f"window_end {mc.iso_z(end)} has not passed yet (now is {mc.iso_z(now)})"]}
    else:
        end = now.replace(hour=config["window_end_hour_utc"], minute=0, second=0, microsecond=0)
        if end > now:
            end -= timedelta(days=1)
    return {"status": "ok", "continue": True, "window_end": mc.iso_z(end), "window_hours": hours,
            "run_key": key_of_window(mc.iso_z(end), config),
            "expected_collectors": list(collectors), **facts, "messages": []}


if __name__ == "__main__":
    sys.exit(mc.main(run))
