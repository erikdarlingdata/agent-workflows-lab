"""change-samples: turn the reads of one change set into the input of change-significance, one metric at a
time, so a later step can judge each metric with the same check and the same thresholds.

usage: python change_samples.py [input.json]

Reads one JSON object from the named file, or from standard input: the three windows of the set, the answers of
get_wait_stats, get_wait_trend (one for each wait type) and get_query_store_duration_trend, and optionally a config.
Prints one JSON object. `metrics` holds the input of components/change-significance for each metric that has
samples in all three windows. `outcomes` says what happened to every metric, judged or not. The input may be UTF-8,
or UTF-16 with a byte order mark. The output is ASCII on every host. The contract is in README.md.
Standard library only.

Exit codes: 0 when `continue` is true, which is every input that was valid. 1 for bad input and for a crash, so an
engine that branches on the exit code fails closed.
"""
import json
import math
import os
import re
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")

UNIT = "ms"  # both reads are in milliseconds per second, and change-significance takes this unit
WINDOW_NAMES = ("baseline", "current", "confirm")
INPUT_FIELDS = {"windows", "answers", "config"}
ANSWER_KEYS = ("wait_stats", "wait_trend", "query_store_duration_trend")
CONFIG_FIELDS = {"top_wait_types", "waits", "query_store"}
# The words a failed read can give to its metric. A read that Lite refused, or that has a word this step does not
# know, is `error` for its metric. For the step it counts as `unavailable` (#151): the step status is `error` only when
# the step itself cannot run, because the step runner stops a run that says error. Worst first, with `ok` last.
READ_WORDS = ("unavailable", "not_collected", "precondition", "error")
WORST_FIRST = ("precondition", "unavailable", "not_collected", "ok")
SPAN_SLACK_SECONDS = 1  # the gaps of one Query Store series equal its span within this
COVER_MINUTES = 300  # a Query Store metric asks for samples that cover this many minutes of each window
MIN_SAMPLES_FLOOR = 3  # the least min_samples that change-significance takes
MOST_MIN_SAMPLES = 100000  # the most it takes (MOST_MIN_SAMPLES there): a span that needs more is too short to read (#163)
MAX_DEPTH = 100  # input nested deeper than this, in arrays and objects, is not read, at the same depth on every Python
TOO_DEEP = f"the input is nested too deeply: at most {MAX_DEPTH} levels of arrays and objects are read"
READ_FAILURES = (OSError, ValueError, RecursionError)

# One ISO 8601 time, in ASCII digits only. The offset is optional, because Lite writes its times in UTC with no suffix.
TIME = re.compile(r"(\d{4})-(\d\d)-(\d\d)T([01]\d|2[0-3]):([0-5]\d):([0-5]\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)?", re.ASCII)


class Problem(Exception):
    """One thing wrong with the input, in plain words."""


def shown(value):
    """A short form of a value for a message."""
    text = value if isinstance(value, str) else json.dumps(value)  # the input is at most MAX_DEPTH levels deep
    return text if len(text) <= 60 else text[:57] + "..."


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def too_large(value):
    """An integer too large for a float. JSON allows one, and math.isfinite raises on it."""
    try:
        float(value)
    except OverflowError:
        return True
    return False


def finite(value):
    return is_number(value) and not too_large(value) and math.isfinite(value)


def unknown(given, allowed, where, problems):
    for key in sorted(set(given) - set(allowed), key=str):
        problems.append(f"{where} has a field this step does not read: {key}")


def utc_text(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%S") + "Z"


def parse_time(value, where, explicit):
    """An ISO 8601 time as an aware UTC datetime. A time of a window must say that it is UTC (Z or +00:00), as the
    gate does. A time of an answer may have no suffix, because Lite writes UTC without one. A time with any other
    offset is not UTC, and is refused instead of being converted, so a read of another source is not mixed in."""
    if not isinstance(value, str):
        raise Problem(f"{where} is not a time string: {shown(value)}")
    match = TIME.fullmatch(value)
    if not match:
        raise Problem(f"{where} is not an ISO 8601 time: {shown(value)}")
    year, month, day, hour, minute, second, fraction, offset = match.groups()
    if offset is None:
        if explicit:
            raise Problem(f"{where} has no UTC offset: {shown(value)}. Write it with Z")
    elif offset not in ("Z", "+00:00"):
        raise Problem(f"{where} is not UTC: {shown(value)}")
    try:
        return datetime(int(year), int(month), int(day), int(hour), int(minute), int(second),
                        int((fraction or "0")[:6].ljust(6, "0")), timezone.utc)
    except ValueError:
        raise Problem(f"{where} is not a valid time: {shown(value)}") from None


def windows_overlap(first_end, second_start):
    """True when a window ends after the next one starts. A point would then count in both, and change-significance
    reads a confirm that holds the same samples as current as a second window."""
    return first_end > second_start


def read_windows(raw, problems):
    """{name: (start, end)} in UTC, or None. The windows must not overlap, and run baseline, current, confirm."""
    if raw is None:
        problems.append("windows is missing: it needs baseline, current and confirm")
        return None
    if not isinstance(raw, dict):
        problems.append("windows is not a JSON object")
        return None
    unknown(raw, WINDOW_NAMES, "windows", problems)
    before = len(problems)
    windows = {}
    for name in WINDOW_NAMES:
        given = raw.get(name)
        if given is None:
            problems.append(f"windows.{name} is missing")
            continue
        if not isinstance(given, dict):
            problems.append(f"windows.{name} is not a JSON object")
            continue
        unknown(given, ("start", "end"), f"windows.{name}", problems)
        bounds = []
        for edge in ("start", "end"):
            try:
                bounds.append(parse_time(given.get(edge), f"windows.{name}.{edge}", True))
            except Problem as problem:
                problems.append(str(problem))
        if len(bounds) == 2:
            if bounds[1] <= bounds[0]:
                problems.append(f"windows.{name} ends at {utc_text(bounds[1])}, which is not after its start {utc_text(bounds[0])}")
            else:
                windows[name] = (bounds[0], bounds[1])
    if len(problems) > before or len(windows) < len(WINDOW_NAMES):
        return None
    for first, second in zip(WINDOW_NAMES, WINDOW_NAMES[1:]):
        if windows_overlap(windows[first][1], windows[second][0]):
            problems.append(f"windows.{first} and windows.{second} overlap: {first} must end before {second} starts")
    return windows if len(problems) == before else None


def read_config(raw, problems):
    """The config: the one in the input, else config.json beside this file."""
    if raw is None:
        with open(CONFIG_PATH, "rb") as handle:
            raw = json.loads(decode(handle.read()))
        where = "config.json"
    else:
        where = "config"
    if not isinstance(raw, dict):
        problems.append(f"{where} is not a JSON object")
        return None
    before = len(problems)
    unknown(raw, CONFIG_FIELDS, where, problems)
    for key in sorted(CONFIG_FIELDS - set(raw)):
        problems.append(f"{where}.{key} is missing")
    top = raw.get("top_wait_types")
    if "top_wait_types" in raw and not (isinstance(top, int) and not isinstance(top, bool) and top >= 1):
        problems.append(f"{where}.top_wait_types must be a whole number of at least 1, not {shown(top)}")
    for key in ("waits", "query_store"):
        if key in raw and not isinstance(raw[key], dict):
            problems.append(f"{where}.{key} is not a JSON object of thresholds")
    # The thresholds themselves are not checked here: change-significance checks them and answers precondition.
    return raw if len(problems) == before else None


def read_answers(raw, problems):
    if raw is None:
        problems.append("answers is missing: it needs the answers of the three reads")
        return None
    if not isinstance(raw, dict):
        problems.append("answers is not a JSON object")
        return None
    unknown(raw, ANSWER_KEYS, "answers", problems)
    if "wait_trend" in raw and not isinstance(raw["wait_trend"], dict):
        problems.append("answers.wait_trend is not a JSON object of answers, keyed by wait type")
        return None
    return raw


def read_status(answer, read):
    """(word, why) when the answer is not data, else (None, None). A data answer of Lite has no status. `empty` is a
    quiet window or a never-sampled source, so it holds no sample: not_collected. The text of Lite's message is not
    copied, because it can hold more than this step should pass on."""
    if not isinstance(answer, dict):
        return "precondition", f"the answer of {read} is not a JSON object: {shown(answer)}"
    if "status" not in answer:
        return None, None
    status = answer["status"]
    if not isinstance(status, str):
        return "precondition", f"the answer of {read} has a status that is not a word: {shown(status)}"
    if status == "ok":
        return None, None
    if status == "empty":
        return "not_collected", f"the answer of {read} is empty, so it holds no samples"
    if status in READ_WORDS:
        return status, f"the answer of {read} is {status}"
    return "error", f"the answer of {read} has the status {shown(status)}, which is a refusal or a word this step does not know"


def whole_span_inside(start, end, window_start, window_end):
    """A point counts only when its whole span, from start to end, is inside the window. A span that ends where
    the window ends counts, and a span that starts where it starts counts."""
    return window_start <= start and end <= window_end


def point_value(value):
    """The sample of a point: its value, or None for a null. A null is dropped and never read as 0."""
    return value


def repeated_time(times):
    """The first time that is in the list twice, else None."""
    seen = set()
    for moment in times:
        if moment in seen:
            return moment
        seen.add(moment)
    return None


def parse_points(trend, where, value_key):
    """The points of a trend: for each, its label for a message, its start, its value (a number or null) and whether it
    was still open (partial true). Raises Problem for a point of another shape, and for two points with the same time:
    Lite groups by the time of a point, so a real answer has none, and a repeated point would count twice (#151)."""
    if not isinstance(trend, list):
        raise Problem(f"{where} is not a list of points")
    points = []
    for i, point in enumerate(trend):
        label = f"{where}[{i}]"
        if not isinstance(point, dict):
            raise Problem(f"{label} is not a JSON object: {shown(point)}")
        start = parse_time(point.get("time"), f"{label}.time", False)
        if value_key not in point:
            raise Problem(f"{label} has no {value_key}")
        value = point[value_key]
        if value is not None and not (finite(value) and value >= 0):
            raise Problem(f"{label}.{value_key} is not a number of at least 0 or null: {shown(value)}")
        points.append({"label": label, "start": start, "value": value, "partial": point.get("partial") is True})
    twice = repeated_time([point["start"] for point in points])
    if twice is not None:
        raise Problem(f"{where} has two points with the time {utc_text(twice)}, and Lite writes one point for each time")
    return points


def count_points(points, span_minutes, windows, honor_partial):
    """(samples, counts) for each window. A point of Lite is one span: it starts at `time` and runs span_minutes.
    A point whose whole span is inside a window is a sample, unless its value is null, or it is a Query Store
    interval that was still open (partial: true). A point that overlaps a window without being inside it is dropped
    as partial. A point in no window is not counted. Raises Problem for a span that cannot be added to a time."""
    try:
        span = timedelta(minutes=span_minutes)
    except OverflowError:
        raise Problem(f"the span of a point is too long: {shown(span_minutes)} minutes") from None
    samples = {name: [] for name in WINDOW_NAMES}
    counts = {name: {"samples": 0, "dropped_partial": 0, "dropped_null": 0} for name in WINDOW_NAMES}
    for point in points:
        start, value = point["start"], point["value"]
        try:
            end = start + span
        except OverflowError:
            raise Problem(f"{point['label']}.time is too late to hold a span: {utc_text(start)}") from None
        for name in WINDOW_NAMES:
            window_start, window_end = windows[name]
            if end <= window_start or start >= window_end:
                continue
            if not whole_span_inside(start, end, window_start, window_end):
                counts[name]["dropped_partial"] += 1
            elif honor_partial and point["partial"]:
                counts[name]["dropped_partial"] += 1
            elif point_value(value) is None:
                counts[name]["dropped_null"] += 1
            else:
                samples[name].append(value)
                counts[name]["samples"] += 1
            break
    return samples, counts


def top_wait_types(rows, count):
    """The wait types with the most wait time in the wait-stats answer, highest first. Equal totals go by name."""
    ranked = sorted(rows, key=lambda row: (-row["total"], row["wait_type"]))
    return [row["wait_type"] for row in ranked[:count]]


def read_wait_rows(doc):
    waits = doc.get("waits")
    if not isinstance(waits, list):
        raise Problem("the answer of get_wait_stats has no waits list")
    rows = []
    for i, row in enumerate(waits):
        if not isinstance(row, dict):
            raise Problem(f"waits[{i}] is not a JSON object: {shown(row)}")
        wait_type, total = row.get("wait_type"), row.get("total_wait_time_ms")
        if not (isinstance(wait_type, str) and wait_type.strip()):
            raise Problem(f"waits[{i}].wait_type is not a name: {shown(wait_type)}")
        if not (finite(total) and total >= 0):
            raise Problem(f"waits[{i}].total_wait_time_ms is not a number of at least 0: {shown(total)}")
        rows.append({"wait_type": wait_type, "total": total})
    return rows


def outcome(name, status, reasons, counts=None):
    return {"name": name, "status": status, "reasons": reasons, "windows": counts}


def failed_read(name, word, why, answer, more=()):
    """The outcome of a read that is not data. An `error` keeps the word of the read in `lite_status`, because for the
    step it counts as unavailable and the word would be lost (#151)."""
    one = outcome(name, word, [why, *more])
    if word == "error":
        one["lite_status"] = shown(answer["status"])
    return one


def describe_counts(counts):
    parts = []
    for name in WINDOW_NAMES:
        c = counts[name]
        text = f"{name} {c['samples']}"
        dropped = [f"{c[key]} {label}" for key, label in (("dropped_partial", "partial"), ("dropped_null", "null")) if c[key]]
        parts.append(text + (f" (dropped {', '.join(dropped)})" if dropped else ""))
    return "Samples: " + ", ".join(parts) + "."


def read_coverage(answer, read):
    """Where the data of an answer starts, when the answer says it was cut: window_truncated true with an effective_start
    (both trend reads carry them, #147 CR8). None when the answer says nothing, or says it covers its window. Raises
    Problem for keys of another shape."""
    if "window_truncated" not in answer:
        return None
    truncated = answer["window_truncated"]
    if not isinstance(truncated, bool):
        raise Problem(f"the answer of {read} has a window_truncated that is not true or false: {shown(truncated)}")
    if not truncated:
        return None
    return parse_time(answer.get("effective_start"), f"the effective_start of {read}", False)


def uncovered_windows(windows, effective_start):
    """The windows that start before the data of a cut answer starts. The answer holds no part of the head of such a
    window, so its samples are short in a way that reads as data."""
    if effective_start is None:
        return []
    return [name for name in WINDOW_NAMES if windows[name][0] < effective_start]


def empty_windows(samples, uncovered):
    """The windows with no sample. A window that is not covered is already named, so it is left out."""
    return [window for window in WINDOW_NAMES if not samples[window] and window not in uncovered]


def check_input(name, samples, thresholds):
    """Exactly the input of change-significance: its FIELDS are metric, baseline, current, confirm, thresholds and totals
    (change_significance.py:35), its metric takes name and unit (:36), and it refuses any other field."""
    return {
        "metric": {"name": name, "unit": UNIT},
        "baseline": samples["baseline"],
        "current": samples["current"],
        "confirm": samples["confirm"],
        "thresholds": dict(thresholds),
    }


def wait_span(bucket_minutes):
    """The span of a wait-trend point, in minutes: the bucket the answer names."""
    return bucket_minutes


def query_store_span(points, windows):
    """(span in minutes, None) of a Query Store series, or (None, (word, why)) when the answer does not tell it (#151, #163).
    The points that start inside each window are sorted by time, and the span is the smallest gap between consecutive
    points of one window. Every gap must be a whole multiple of the span, within SPAN_SLACK_SECONDS: a series of mixed
    interval lengths has no one span, and a point cut with the wrong span would be a wrong sample. A gap of k spans is
    k minus 1 intervals with no executions, and Lite writes no row for such an interval (#163), so it is not a mix and
    it adds no sample."""
    gaps = []
    for name in WINDOW_NAMES:
        window_start, window_end = windows[name]
        starts = sorted(point["start"] for point in points if window_start <= point["start"] < window_end)
        gaps.extend((later - earlier).total_seconds() for earlier, later in zip(starts, starts[1:]))
    if not gaps:
        return None, ("not_collected", "the Query Store interval cannot be read from the answer: no window holds two points.")
    span = min(gaps)
    if any(abs(gap - round(gap / span) * span) > SPAN_SLACK_SECONDS for gap in gaps):
        shortest, longest = span / 60, max(gaps) / 60
        return None, ("not_collected",
                      f"mixed Query Store interval lengths: gaps from {fmt_minutes(shortest)} to {fmt_minutes(longest)} minutes "
                      "between the points of a window, and not every gap is a whole number of the shortest.")
    if query_store_min_samples(span / 60) > MOST_MIN_SAMPLES:
        return None, ("not_collected", f"the Query Store interval is too short to read: {span:g} seconds between points.")
    return span / 60, None


def fmt_minutes(minutes):
    return f"{minutes:g}"


def query_store_min_samples(span_minutes):
    """The samples that a Query Store window must have for the check: enough points to cover COVER_MINUTES, and at
    least what change-significance takes. It is the same stretch of time for any interval length (#151)."""
    return max(MIN_SAMPLES_FLOOR, math.ceil(COVER_MINUTES / span_minutes))


def windows_too_short(windows, min_samples, span_minutes):
    """The windows that cannot hold min_samples points of this span, so the check could never get that many."""
    needed = timedelta(minutes=min_samples * span_minutes)
    return [name for name in WINDOW_NAMES if windows[name][1] - windows[name][0] < needed]


def wait_thresholds(config):
    return config["waits"]


def query_store_thresholds(config, min_samples):
    """The thresholds of the Query Store metric: the config's, except min_samples, which the span decides (rule 9)."""
    return {**config["query_store"], "min_samples": min_samples}


def judge(name, points, span_minutes, windows, honor_partial, thresholds, effective_start=None):
    """(outcome, metric input or None) for one metric whose answer held data."""
    try:
        samples, counts = count_points(points, span_minutes, windows, honor_partial)
    except Problem as problem:
        return outcome(name, "precondition", [str(problem)]), None
    uncovered = uncovered_windows(windows, effective_start)
    empty = empty_windows(samples, uncovered)
    if uncovered or empty:
        reasons = [
            f"{window} starts before {utc_text(effective_start)}, where the data of the answer starts (window_truncated is true), "
            f"so the window is not covered." for window in uncovered
        ]
        reasons.extend(f"{window} has no sample: no point has its whole span inside the window." for window in empty)
        reasons.append(describe_counts(counts))
        return outcome(name, "not_collected", reasons, counts), None
    reasons = [describe_counts(counts), "The samples go to change-significance as they are, whatever their count."]
    return outcome(name, "ok", reasons, counts), check_input(name, samples, thresholds)


def trend_is_for(answer, wait_type):
    """False when the answer names another wait type than the key it is filed under (TrendPayloads.cs:355). It would be
    judged as the wrong wait type."""
    return "wait_type" not in answer or answer["wait_type"] == wait_type


def wait_trend_metric(wait_type, answers, windows, config):
    name = f"wait_time_ms_per_second:{wait_type}"
    read = f"get_wait_trend for {wait_type}"
    trends = answers["wait_trend"]
    if wait_type not in trends:
        return outcome(name, "precondition", [f"no answer of get_wait_trend is given for {wait_type}"]), None
    answer = trends[wait_type]
    word, why = read_status(answer, read)
    if word:
        return failed_read(name, word, why, answer), None
    if not trend_is_for(answer, wait_type):
        return outcome(name, "precondition", [f"the answer of {read} is for {shown(answer['wait_type'])}"]), None
    minutes = answer.get("bucket_minutes")
    if not (finite(minutes) and minutes > 0):
        return outcome(name, "precondition", [f"the answer of {read} has no bucket_minutes above 0: {shown(minutes)}"]), None
    try:
        coverage = read_coverage(answer, read)
    except Problem as problem:
        return outcome(name, "precondition", [str(problem)]), None
    try:
        points = parse_points(answer.get("trend"), f"{read} trend", "wait_time_ms_per_second")
    except Problem as problem:
        return outcome(name, "precondition", [str(problem)]), None
    return judge(name, points, wait_span(minutes), windows, False, wait_thresholds(config), coverage)


def wait_metrics(answers, windows, config):
    answer = answers.get("wait_stats")
    word, why = read_status(answer, "get_wait_stats") if "wait_stats" in answers else ("precondition", "the answer of get_wait_stats is not given")
    name = "wait_time_ms_per_second"
    if word:
        return [(failed_read(name, word, why, answer, ["So the top wait types are not known, and no wait type is judged."]), None)]
    try:
        rows = read_wait_rows(answer)
    except Problem as problem:
        return [(outcome(name, "precondition", [str(problem), "So the top wait types are not known, and no wait type is judged."]), None)]
    if not rows:
        return [(outcome(name, "not_collected", ["get_wait_stats lists no wait type, so there is nothing to judge."]), None)]
    return [wait_trend_metric(wait_type, answers, windows, config) for wait_type in top_wait_types(rows, config["top_wait_types"])]


def query_store_metric(answers, windows, config):
    name = "query_store_elapsed_ms_per_second"
    read = "get_query_store_duration_trend"
    if "query_store_duration_trend" not in answers:
        return outcome(name, "precondition", [f"the answer of {read} is not given"]), None
    answer = answers["query_store_duration_trend"]
    word, why = read_status(answer, read)
    if word:
        return failed_read(name, word, why, answer), None
    try:
        coverage = read_coverage(answer, read)
        points = parse_points(answer.get("trend"), f"{read} trend", "elapsed_ms_per_second")
    except Problem as problem:
        return outcome(name, "precondition", [str(problem)]), None
    minutes, unreadable = query_store_span(points, windows)
    if unreadable:
        return outcome(name, unreadable[0], [unreadable[1]]), None
    min_samples = query_store_min_samples(minutes)
    short = windows_too_short(windows, min_samples, minutes)
    if short:
        return outcome(name, "not_collected", [
            f"the Query Store interval is too long for the window: {', '.join(short)} cannot hold {min_samples} points "
            f"of {fmt_minutes(minutes)} minutes."]), None
    return judge(name, points, minutes, windows, True, query_store_thresholds(config, min_samples), coverage)


def step_word(word):
    """The word of a metric for the status of the step: an `error` counts as `unavailable`, because the step runner stops
    a run whose step status is error, and a metric that failed to read must not stop the others from being judged (#151)."""
    return "unavailable" if word == "error" else word


def worst_word(words):
    """The worst status word of a list, in the order of WORST_FIRST."""
    words = {step_word(word) for word in words}
    for word in WORST_FIRST:
        if word in words:
            return word
    return "ok"


def failure(status, reasons):
    return {"status": status, "continue": False, "windows": None, "metrics": [], "outcomes": [], "reasons": reasons}


def evaluate(document):
    problems = []
    if not isinstance(document, dict):
        return failure("precondition", ["the input is not a JSON object"])
    unknown(document, INPUT_FIELDS, "the input", problems)
    windows = read_windows(document.get("windows"), problems)
    answers = read_answers(document.get("answers"), problems)
    config = read_config(document.get("config"), problems)
    if problems:
        return failure("precondition", problems)
    results = wait_metrics(answers, windows, config) + [query_store_metric(answers, windows, config)]
    outcomes = [one for one, _ in results]
    metrics = [metric for _, metric in results if metric is not None]
    status = worst_word([one["status"] for one in outcomes])
    reasons = [f"{len(metrics)} of {len(outcomes)} metrics go to change-significance."]
    reasons.extend(f"{one['name']}: {one['status']}. {one['reasons'][0]}" for one in outcomes if one["status"] != "ok")
    return {
        "status": status,
        "continue": True,
        "windows": {name: {"start": utc_text(windows[name][0]), "end": utc_text(windows[name][1])} for name in WINDOW_NAMES},
        "metrics": metrics,
        "outcomes": outcomes,
        "reasons": reasons,
    }


def decode(data):
    """Text from bytes in UTF-8 or UTF-16, which PowerShell 5 writes with a redirect."""
    if isinstance(data, str):
        return data
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


def nested_deeper_than(value, limit):
    """True when the arrays and objects in value nest more than limit levels deep. The count keeps a list of the values
    still to visit and never recurses, so it gives one answer at any depth that a parser reads, on every Python."""
    stack = [(value, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, (dict, list)):
            if depth > limit:
                return True
            stack.extend((child, depth + 1) for child in (value.values() if isinstance(value, dict) else value))
    return False


def read_input(argv, stdin):
    """Read bytes, never text in the locale's encoding, which differs by host."""
    if len(argv) > 1:
        with open(argv[1], "rb") as handle:
            data = handle.read()
    else:
        data = stdin.buffer.read() if hasattr(stdin, "buffer") else stdin.read()
    return json.loads(decode(data))


def write(out):
    """Write ASCII bytes, with \\u escapes for any other character, so no code page can change the output."""
    text = json.dumps(out, indent=2) + "\n"
    if hasattr(sys.stdout, "buffer"):
        sys.stdout.flush()
        sys.stdout.buffer.write(text.encode("ascii"))
        sys.stdout.buffer.flush()
    else:
        sys.stdout.write(text)


def main(argv):
    try:
        document = read_input(argv, sys.stdin)
    except READ_FAILURES as problem:
        reason = TOO_DEEP if isinstance(problem, RecursionError) else f"the input could not be read as JSON: {problem.__class__.__name__}"
        write(failure("precondition", [reason]))
        return 1
    if nested_deeper_than(document, MAX_DEPTH):
        write(failure("precondition", [TOO_DEEP]))
        return 1
    try:
        out = evaluate(document)
    except Exception as problem:  # a crash never lets the run go on
        out = failure("error", [f"the step failed: {problem.__class__.__name__}"])
    write(out)
    return 0 if out.get("continue") is True else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
