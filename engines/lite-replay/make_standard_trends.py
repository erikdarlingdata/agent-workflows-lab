"""Writes nights/lab-night-1/get_wait_trend.json (#185), the wait trends of the standard night, from the hourly totals below.

    python engines/lite-replay/make_standard_trends.py <output folder>

get_wait_trend is Lite's on every night: one recording for each server and wait type, keyed `<server>/<wait type>`, in
buckets of the width that Lite chooses for the window (lite_replay.auto_bucket_minutes: 5 minutes for the 12 hours of this
night), each point a rate in milliseconds waited per second. The totals are the hourly figures that the night held before this
file was made, spread evenly over the buckets of their hour, so a wait type's points sum to its total in get_wait_stats
(rate times bucket length, to the 3 places a rate is rounded to). The three servers with no story hold the same hourly series
of PAGEIOLATCH_SH as lab-b, which is what their get_wait_stats says. The file is written once and committed: this script is
how it was made, not a step of any test.
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lite_replay  # noqa: E402

AS_OF = datetime(2026, 1, 15, 6, 0, tzinfo=timezone.utc)
HOURS_BACK = 12
START = AS_OF - timedelta(hours=HOURS_BACK)
PAGEIO = [1000] * 8 + [3000, 1000, 1000, 1000]
# server: {wait type: milliseconds waited in each of the 12 hours, oldest first (0 is no row)}
HOURLY = {
    "lab-a": {"SOS_SCHEDULER_YIELD": [16000] * 8 + [64000, 240000, 240000, 240000]},
    "lab-b": {"LCK_M_S": [0] * 8 + [104700, 0, 0, 0], "PAGEIOLATCH_SH": PAGEIO},
    "lab-c": {"PAGEIOLATCH_SH": PAGEIO},
    "lab-d": {"PAGEIOLATCH_SH": PAGEIO},
    "lab-e": {"PAGEIOLATCH_SH": PAGEIO},
}


def z(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%S.0000000Z")


def trend(server, wait_type, hourly):
    width = lite_replay.auto_bucket_minutes(HOURS_BACK)
    points = []
    for hour, total in enumerate(hourly):
        if not total:
            continue
        for i in range(60 // width):
            moment = START + timedelta(hours=hour, minutes=i * width)
            points.append({"time": moment.strftime("%Y-%m-%dT%H:%M:%S.0000000"), "wait_time_ms_per_second": round(total / 3600, 3)})
    return {"server": server, "wait_type": wait_type, "hours_back": HOURS_BACK, "bucket_minutes": width,
            "effective_start": z(START), "window_truncated": False, "truncation_note": None, "trend": points}


def recordings():
    return {f"{server}/{wait_type}": trend(server, wait_type, hourly)
            for server, waits in HOURLY.items() for wait_type, hourly in waits.items()}


def main(argv):
    if len(argv) != 2:
        print(__doc__)
        return 2
    folder = Path(argv[1])
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / "get_wait_trend.json", "w", encoding="utf-8", newline="\n") as f:  # LF on every host
        f.write(json.dumps(recordings(), indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
