"""Writes the recordings of the change night, nights/lab-change-1 (#174), from the numbers below.

    python engines/lite-replay/make_change_night.py <output folder>

The night is made up. One server, lab-f, has one recorded change: `cost threshold for parallelism` went from 50 to 5 at
2026-03-09T20:00:00Z, and the capture before it was at 19:00:00Z. The run window is the 48 hours that end at 2026-03-10T12:00:00Z.
CXPACKET rises at the change and stays up through the confirm window. The other two top waits and the Query Store series do
not move, so the samples call one metric worse and the others unchanged. A wait type's total in get_wait_stats is its trend
summed (rate times bucket length), so the reads agree, and the replay refuses a night where they do not (CHANGE_RULES in
lite_replay.py). The files are written once and committed: this script is how they were made, not a step of any test.
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

SERVER = "lab-f"
SETTING = "cost threshold for parallelism"
AS_OF = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
HOURS_BACK = 48
START = AS_OF - timedelta(hours=HOURS_BACK)
CHANGE = datetime(2026, 3, 9, 20, 0, tzinfo=timezone.utc)
PREVIOUS = CHANGE - timedelta(hours=1)
QUERY_ID = 5101
# wait type: (rate before the change, rate from the change), in ms waited per second
WAITS = {"SOS_SCHEDULER_YIELD": (300, 300), "CXPACKET": (100, 400), "PAGEIOLATCH_SH": (150, 150)}
BUCKET_MINUTES = 15
QUERY_STORE_RATE = 120


def z(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%S.0000000Z")


def wiggle(i, spread=5):
    """A small repeating difference, -2 to +2, so no series is a flat line."""
    return (i * 7) % spread - spread // 2


def notice():
    return {"effective_start": z(START), "window_truncated": False, "truncation_note": None}


def empty(message):
    return {"status": "empty", "message": message, "hints": notice()}


def wait_trend(wait_type):
    before, after = WAITS[wait_type]
    points, i, moment = [], 0, START
    while moment + timedelta(minutes=BUCKET_MINUTES) <= AS_OF:
        rate = (after if moment >= CHANGE else before) + wiggle(i)
        points.append({"time": moment.strftime("%Y-%m-%dT%H:%M:%S.0000000"), "wait_time_ms_per_second": rate})
        i, moment = i + 1, moment + timedelta(minutes=BUCKET_MINUTES)
    return {"server": SERVER, "wait_type": wait_type, "hours_back": HOURS_BACK, "bucket_minutes": BUCKET_MINUTES,
            **notice(), "trend": points}


def query_store():
    points = [{"time": (START + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M:%S.0000000"),
               "elapsed_ms_per_second": QUERY_STORE_RATE + wiggle(i, 3)} for i in range(HOURS_BACK)]
    # Lite's get_query_store_duration_trend sums across every query (it has no query_id, McpQueryTools.GetQueryStoreDurationTrend)
    # and echoes the database it was limited to, null for all (#197). The one query of this night, QUERY_ID, is the whole sum.
    return {"server": SERVER, "hours_back": HOURS_BACK, "database_name": None, **notice(), "trend": points}


def collection_log(collector, minutes):
    runs, moment = [], AS_OF
    while moment >= START:
        runs.append({"collector": collector, "collection_time": moment.strftime("%Y-%m-%dT%H:%M:%S.0000000"),
                     "duration_ms": 60 + (len(runs) * 7) % 5 * 10, "rows_collected": 1, "status": "SUCCESS"})
        moment -= timedelta(minutes=minutes)
    return {"server": SERVER, "window_truncated": False, "effective_start": z(START), "run_count": len(runs),
            "truncated": False, "order": "collection_time_desc", "collector_name": collector,
            "newest_returned_collection_time": runs[0]["collection_time"], "oldest_returned_collection_time": runs[-1]["collection_time"],
            "runs": runs}


def schedule(collector, minutes):
    return {"server_name": SERVER, "collector_name": collector, "overrides": [],
            "code_default": {"frequency_minutes": minutes, "enabled": True}}


def memory_trend():
    points = []
    for i in range(HOURS_BACK):
        points.append({"time": (START + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M:%S.0000000"),
                       "total_server_memory_mb": 24000 + wiggle(i) * 10, "target_server_memory_mb": 24576,
                       "buffer_pool_mb": 21000 + wiggle(i) * 10, "plan_cache_mb": 1500 + wiggle(i),
                       "total_granted_mb": None, "peak_granted_mb": None})
    return {"server": SERVER, "hours_back": HOURS_BACK, "bucket_minutes": 60, **notice(), "trend": points}


def recordings():
    trends = {w: wait_trend(w) for w in WAITS}
    totals = {w: round(sum(p["wait_time_ms_per_second"] for p in t["trend"]) * BUCKET_MINUTES * 60) for w, t in trends.items()}
    waits = [{"wait_type": w, "total_wait_time_ms": totals[w]} for w in sorted(totals, key=lambda w: (-totals[w], w))]
    change = {"change_time": z(CHANGE), "configuration_name": SETTING, "old_value_configured": 50, "new_value_configured": 5,
              "old_value_in_use": 50, "new_value_in_use": 5, "requires_restart": "No", "is_dynamic": "Yes", "is_advanced": "Yes",
              "previous_capture_time": z(PREVIOUS), "change_description": f"{SETTING} changed from 50 to 5"}
    out = {
        "night": {"as_of": AS_OF.strftime("%Y-%m-%dT%H:%M:%SZ"), "hours_back": HOURS_BACK, "query_id": QUERY_ID,
                  "captured_at": (AS_OF - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")},
        "change": {"server": SERVER, "setting": SETTING, "change_time": z(CHANGE)},
        "list_servers": {"_": {"servers": [{"server_name": SERVER, "display_name": None, "engine": "SQL Server", "enabled": True}]}},
        "get_server_config_changes": {SERVER: {"server": SERVER, "hours_back": HOURS_BACK, **notice(), "change_count": 1,
                                               "changes": [change]}},
        "get_database_config_changes": {SERVER: empty("No database configuration changes detected in the last 48 hours.")},
        "get_trace_flag_changes": {SERVER: empty("No trace flag changes detected in the last 48 hours.")},
        "get_memory_trend": {SERVER: memory_trend()},
        "get_wait_stats": {SERVER: {"server": SERVER, "hours_back": HOURS_BACK, **notice(), "waits": waits}},
        "get_wait_trend": {f"{SERVER}/{w}": t for w, t in trends.items()},
        "get_query_store_duration_trend": {SERVER: query_store()},
        "get_collection_log": {f"{SERVER}/{c}": collection_log(c, m) for c, m in (("server_config", 60), ("wait_stats", 15), ("query_store", 60))},
        "get_collector_schedules": {f"{SERVER}/{c}": schedule(c, m) for c, m in (("server_config", 60), ("wait_stats", 15), ("query_store", 60))},
    }
    return out


def main(argv):
    if len(argv) != 2:
        print(__doc__)
        return 2
    folder = Path(argv[1])
    folder.mkdir(parents=True, exist_ok=True)
    for name, doc in recordings().items():
        file_name = {"night": "night.json", "change": "change.json"}.get(name, name + ".json")
        with open(folder / file_name, "w", encoding="utf-8", newline="\n") as f:  # LF on every host
            f.write(json.dumps(doc, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
