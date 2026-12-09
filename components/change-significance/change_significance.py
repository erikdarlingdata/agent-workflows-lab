"""change-significance: decide whether a measured change against a baseline is
a change worth a person's time, so a morning check does not raise false
regressions.

usage: python change_significance.py [input.json]

Reads one JSON object from the named file, or from standard input, and prints
one JSON object with the decision. The input may be UTF-8, or UTF-16 with a byte
order mark. The output is ASCII on every host. The contract is in README.md.
Standard library only.

Exit codes: 0 only when the decision is no_change or improvement, which is when
`continue` is true. 1 for every other decision, for bad input and for a crash,
so an engine that branches on the exit code fails closed.
"""
import json
import math
import sys

# The units of measured values that the check knows, and the default
# min_absolute for each. The time units default to 5 ms of time. Every unit
# here is a quantity that cannot be below 0.
UNITS = {
    "us": 5000,
    "ms": 5,
    "s": 0.005,
    "reads": 1000,
}
DEFAULTS = {"min_relative": 0.2, "min_samples": 10, "min_shape_share": 0.2}
LEAST_MIN_SAMPLES = 3
MOST_MIN_SAMPLES = 100000  # a larger min_samples is a wrong setting, not a window that is short of data
LEAST_SHAPE = 2  # a shape holds at least this many samples, so one cold run is never a shape
SHAPE_RATIO = 2  # the high group starts at least this many times above the top of the low group

FIELDS = {"metric", "baseline", "current", "confirm", "thresholds", "totals"}
METRIC_FIELDS = {"name", "unit"}
THRESHOLD_FIELDS = {"min_relative", "min_absolute", "min_samples", "min_shape_share"}
TOTALS_FIELDS = {"baseline", "current", "baseline_hours", "current_hours"}
DECISIONS = ("regression", "watch", "improvement", "no_change", "two_shapes", "undecided")
CLEAR = ("no_change", "improvement")
EPSILON = 1e-9
READ_FAILURES = (OSError, ValueError, RecursionError)  # input that cannot be read, so precondition
MAX_DEPTH = 100  # input nested deeper than this, in arrays and objects, is not read, at the same depth on every Python (#121)
TOO_DEEP = f"the input is nested too deeply: at most {MAX_DEPTH} levels of arrays and objects are read"

# The last reason of each decision that compared medians.
WHY = {
    "one_window": "Only one window shows it, so this is watch, not regression. Pass the next window as confirm.",
    "confirmed": "The later window shows it too, so it is a regression.",
    "not_confirmed": "The later window does not show it, so it was in one window only.",
    "improvement": "It is an improvement.",
    "did_not_hold": "The later window does not show the improvement, so it did not hold.",
    "later_worse": "Only the later window is worse, so this is watch. Pass it as current next time, with a newer window as confirm.",
    "no_change": "There is no change worth a look.",
}


def fmt(value):
    """A number for a sentence: thousands separators, at most three decimals. A huge one in powers of ten."""
    if abs(value) >= 1e15:
        return f"{value:.6g}"
    text = f"{value:,.3f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def pct(relative):
    return "no percentage (the baseline median is 0)" if relative is None else f"{relative * 100:+.1f}%"


def median(samples):
    """The median. Of an even count it is a/2 + b/2, because (a + b) / 2 overflows near the largest float."""
    ordered = sorted(samples)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return ordered[middle - 1] / 2 + ordered[middle] / 2


def signed(value):
    return ("+" if value > 0 else "") + fmt(value)


def compared(label, value, samples, base, base_samples, absolute, relative, unit):
    return (
        f"The median of {label} is {fmt(value)} {unit} ({samples} samples) against {fmt(base)} {unit} "
        f"in baseline ({base_samples} samples): {signed(absolute)} {unit}, {pct(relative)}."
    )


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def finite(value):
    return is_number(value) and not too_large(value) and math.isfinite(value)


def too_large(value):
    """An integer too large for a float. JSON allows one, and math.isfinite raises on it."""
    try:
        float(value)
    except OverflowError:
        return True
    return False


def shown(text):
    """A short form of a value for a message."""
    return text if len(text) <= 60 else text[:57] + "..."


def quoted(value):
    return shown(json.dumps(value))  # the input is at most MAX_DEPTH levels deep, so json.dumps never recurses far


def unknown(given, allowed, where, problems):
    for key in sorted(set(given) - allowed, key=str):
        problems.append(f"{where} has a field this check does not read: {key}")


def read_metric(metric, problems):
    if metric is None:
        problems.append("metric is missing: it needs a name and a unit")
        return None
    if not isinstance(metric, dict):
        problems.append("metric is not a JSON object")
        return None
    unknown(metric, METRIC_FIELDS, "metric", problems)
    before = len(problems)
    name = metric.get("name")
    unit = metric.get("unit")
    units = ", ".join(UNITS)
    if name is None:
        problems.append("metric.name is missing")
    elif not isinstance(name, str):
        problems.append(f"metric.name is not a string: {quoted(name)}")
    elif not name.strip():
        problems.append("metric.name is blank")
    if unit is None:
        problems.append(f"metric.unit is missing. Use one of: {units}")
    elif not isinstance(unit, str):
        problems.append(f"metric.unit is not a string: {quoted(unit)}. Use one of: {units}")
    elif "cost" in unit.lower():
        problems.append(f"metric.unit is {quoted(unit)}: an optimizer cost is an estimate, not a measurement. Compare measured times or reads")
    elif unit not in UNITS:
        problems.append(f"metric.unit {quoted(unit)} is not a unit this check knows. Use one of: {units}")
    return {"name": name, "unit": unit} if len(problems) == before else None


def read_samples(name, value, problems, required=True):
    if value is None:
        if required:
            problems.append(f"{name} is missing")
        return None
    if not isinstance(value, list):
        problems.append(f"{name} is not a list of numbers")
        return None
    if not value:
        problems.append(f"{name} is an empty list, so there is nothing to compare")
        return None
    good = True
    for i, sample in enumerate(value):
        if not is_number(sample):
            problems.append(f"{name}[{i}] is not a number: {quoted(sample)}")
            good = False
        elif too_large(sample):
            problems.append(f"{name}[{i}] is too large to be a measured value: {shown(str(sample))}")
            good = False
        elif not math.isfinite(sample):
            problems.append(f"{name}[{i}] is not a finite number: {sample}")
            good = False
        elif sample < 0:
            problems.append(f"{name}[{i}] is {fmt(sample)}: a time or a count of reads cannot be below 0")
            good = False
    return list(value) if good else None


def read_thresholds(given, metric, problems):
    if given is None:
        given = {}
    if not isinstance(given, dict):
        problems.append("thresholds is not a JSON object")
        return None
    unknown(given, THRESHOLD_FIELDS, "thresholds", problems)
    used = {
        "min_relative": DEFAULTS["min_relative"],
        "min_absolute": UNITS.get(metric["unit"]) if metric else None,
        "min_samples": DEFAULTS["min_samples"],
        "min_shape_share": DEFAULTS["min_shape_share"],
    }
    used.update({key: value for key, value in given.items() if key in THRESHOLD_FIELDS})
    good = True
    for key in ("min_relative", "min_absolute"):
        value = used[key]
        if key in given and not (finite(value) and value > 0):
            problems.append(f"thresholds.{key} must be a number above 0, not {quoted(value)}")
            good = False
    value = used["min_samples"]
    if not (isinstance(value, int) and not isinstance(value, bool) and value >= LEAST_MIN_SAMPLES):
        problems.append(f"thresholds.min_samples must be a whole number of at least {LEAST_MIN_SAMPLES}, not {quoted(value)}")
        good = False
    elif value > MOST_MIN_SAMPLES:
        problems.append(f"thresholds.min_samples must be at most {MOST_MIN_SAMPLES}, not {quoted(value)}")
        good = False
    value = used["min_shape_share"]
    if not (is_number(value) and 0 < value <= 0.5):
        problems.append(f"thresholds.min_shape_share must be above 0 and at most 0.5, not {quoted(value)}")
        good = False
    return used if good and used["min_absolute"] is not None else None


def read_totals(totals, problems):
    if totals is None:
        return None
    if not isinstance(totals, dict):
        problems.append("totals is not a JSON object")
        return None
    unknown(totals, TOTALS_FIELDS, "totals", problems)
    good = True
    for key in ("baseline", "current"):
        value = totals.get(key)
        if not (finite(value) and value >= 0):
            problems.append(f"totals.{key} must be a number of at least 0, not {quoted(value)}")
            good = False
    for key in ("baseline_hours", "current_hours"):
        value = totals.get(key)
        if key not in totals:
            problems.append(f"totals.{key} is missing: give the length of the {key[:-6]} window in hours")
            good = False
        elif not (finite(value) and value > 0):
            problems.append(f"totals.{key} must be a number of hours above 0, not {quoted(value)}")
            good = False
    return totals if good else None


def two_shapes(samples, share, min_absolute):
    """Find a clear hole that splits the samples into a low group and a high group.

    The hole counts when each group holds at least `share` of the samples (and at
    least 2), the lowest sample of the high group is at least SHAPE_RATIO times
    the highest sample of the low group, and the hole is at least min_absolute
    wide. Returns the widest such split, or None."""
    ordered = sorted(samples)
    n = len(ordered)
    least = max(LEAST_SHAPE, math.ceil(share * n - EPSILON))
    best = None
    for i in range(least, n - least + 1):
        low_top, high_bottom = ordered[i - 1], ordered[i]
        hole = high_bottom - low_top
        if high_bottom >= SHAPE_RATIO * low_top and hole >= min_absolute - EPSILON:
            if best is None or hole > best[0]:
                best = (hole, i)
    if best is None:
        return None
    i = best[1]
    return {
        "low": {"samples": i, "median": median(ordered[:i]), "top": ordered[i - 1]},
        "high": {"samples": n - i, "median": median(ordered[i:]), "bottom": ordered[i]},
    }


def change(base, other):
    absolute = other - base
    return absolute, (None if base == 0 else absolute / base)


def passes(absolute, relative, t):
    """True when a change passes both thresholds. A zero baseline has no relative change."""
    if abs(absolute) < t["min_absolute"] - EPSILON:
        return False
    return relative is None or abs(relative) >= t["min_relative"] - EPSILON


def missed(absolute, relative, t, unit):
    small = abs(absolute) < t["min_absolute"] - EPSILON
    slight = relative is not None and abs(relative) < t["min_relative"] - EPSILON
    absolute_text = f"{fmt(t['min_absolute'])} {unit}"
    relative_text = f"{t['min_relative'] * 100:g}%"
    if small and slight:
        return f"That is not a change worth a look: it is under both thresholds, {absolute_text} and {relative_text}."
    if small:
        return f"That is not a change worth a look: it is under the absolute threshold of {absolute_text}."
    return f"That is not a change worth a look: it is under the relative threshold of {relative_text}."


def side(samples):
    return {"samples": len(samples), "median": None, "shapes": None}


def result(status, decision, reasons, metric=None, stats=None, thresholds=None):
    return {
        "status": status,
        "decision": decision,
        "continue": status == "ok" and decision in CLEAR,
        "reasons": reasons,
        "metric": metric,
        "stats": stats,
        "thresholds": thresholds,
    }


def too_few(sides, t):
    """One reason for each side with fewer than min_samples. A given confirm counts like the other two."""
    return [
        f"{name} has {len(samples)} samples, and at least {shown(str(t['min_samples']))} are needed to decide anything."
        for name, samples in sides
        if len(samples) < t["min_samples"]
    ]


def find_shapes(sides, t):
    return {name: two_shapes(samples, t["min_shape_share"], t["min_absolute"]) for name, samples in sides}


def decide(worse, better, confirmed, confirm_worse, confirm_better):
    """The decision on the medians, and the key of its reason in WHY. confirmed: a confirm window was given."""
    if worse:
        if not confirmed:
            return "watch", "one_window"
        return ("regression", "confirmed") if confirm_worse else ("no_change", "not_confirmed")
    if confirm_worse:
        return "watch", "later_worse"
    if better:
        return ("improvement", "improvement") if confirm_better or not confirmed else ("no_change", "did_not_hold")
    return "no_change", "no_change"


def total_change(totals):
    """The change of the total per hour. Each total is scaled to the length of the other window,
    so a week against a day compares like with like."""
    base = totals["baseline"] * totals["current_hours"]
    now = totals["current"] * totals["baseline_hours"]
    return change(base, now)


def total_direction(absolute, relative):
    """1 when the total per hour rose, -1 when it fell, 0 when it did not move."""
    if relative is None:
        return 1 if absolute > 0 else 0
    return 1 if relative > EPSILON else -1 if relative < -EPSILON else 0


def total_text(direction, relative):
    if direction == 0:
        return "did not move"
    if relative is None:
        return "rose from 0"
    return f"{'rose' if direction > 0 else 'fell'} by {abs(relative) * 100:.1f}%"


# A median that got worse, with a total per hour that did not rise, is watch, not
# regression. The query may cost no more in total, or its calls may have timed out
# or stopped early, which also lowers the total. So it is never cleared.
DEMOTED_TO = "watch"


def demoted_by_total(direction, relative, t):
    """A median that got worse is demoted when the total per hour did not rise."""
    return direction <= 0


def total_rose_by_threshold(direction, relative, t):
    return direction > 0 and (relative is None or relative >= t["min_relative"] - EPSILON)


OVERFLOW_LABELS = {
    "change_relative": "current against baseline",
    "confirm_change_relative": "confirm against baseline",
    "total_change_relative": "the total per hour",
}


def not_finite(values):
    """The names of the computed values that overflowed. JSON cannot hold them, and no threshold can judge them."""
    return [name for name, value in values if value is not None and not math.isfinite(value)]


def check(document):
    if not isinstance(document, dict):
        return result("precondition", "undecided", ["the input is not a JSON object"])
    problems = []
    unknown(document, FIELDS, "the input", problems)
    metric = read_metric(document.get("metric"), problems)
    baseline = read_samples("baseline", document.get("baseline"), problems)
    current = read_samples("current", document.get("current"), problems)
    confirm = read_samples("confirm", document.get("confirm"), problems, required=False)
    t = read_thresholds(document.get("thresholds"), metric, problems)
    totals = read_totals(document.get("totals"), problems)
    if problems:
        return result("precondition", "undecided", problems, metric)

    unit = metric["unit"]
    sides = [("baseline", baseline), ("current", current)] + ([("confirm", confirm)] if confirm is not None else [])
    stats = {
        "baseline": side(baseline),
        "current": side(current),
        "confirm": None if confirm is None else side(confirm),
        "change_absolute": None,
        "change_relative": None,
        "confirm_change_absolute": None,
        "confirm_change_relative": None,
        "total_change_relative": None,
    }

    # Too few samples decide nothing, on any side that was given.
    reasons = too_few(sides, t)
    if reasons:
        return result("not_collected", "undecided", reasons, metric, stats, t)

    # Two populations: report the shapes, not a median of the mix.
    found = find_shapes(sides, t)
    for name, samples in sides:
        shapes = found.get(name)
        stats[name]["shapes"] = shapes
        if shapes:
            low, high = shapes["low"], shapes["high"]
            reasons.append(
                f"{name} has two shapes: {low['samples']} samples near {fmt(low['median'])} {unit} and "
                f"{high['samples']} near {fmt(high['median'])} {unit}, with no sample between "
                f"{fmt(low['top'])} and {fmt(high['bottom'])} {unit}."
            )
        else:
            stats[name]["median"] = median(samples)
    if reasons:
        reasons.append("A median or a mean of a mix moves when the mix moves, so the check does not compare them. Look for two plans or two kinds of call.")
        return result("ok", "two_shapes", reasons, metric, rounded(stats), t)

    # One shape on each side: compare the medians with both thresholds.
    base = stats["baseline"]["median"]
    now = stats["current"]["median"]
    absolute, relative = change(base, now)
    stats["change_absolute"], stats["change_relative"] = absolute, relative
    if confirm is not None:
        stats["confirm_change_absolute"], stats["confirm_change_relative"] = change(base, stats["confirm"]["median"])
    if totals is not None:
        total_absolute, total_relative = total_change(totals)
        stats["total_change_relative"] = total_relative
    overflowed = not_finite((name, stats[name]) for name in ("change_relative", "confirm_change_relative", "total_change_relative"))
    if overflowed:
        return result(
            "precondition",
            "undecided",
            [f"the change of {OVERFLOW_LABELS[name]} is too large to give as a percentage, so the check cannot compare it" for name in overflowed],
            metric,
        )

    reasons.append(compared("current", now, len(current), base, len(baseline), absolute, relative, unit))
    worse = absolute > 0 and passes(absolute, relative, t)
    better = absolute < 0 and passes(absolute, relative, t)
    if not (worse or better) and absolute != 0:
        reasons.append(missed(absolute, relative, t, unit))

    # One window is not a trend: the later window must agree.
    confirm_worse = confirm_better = False
    if confirm is not None:
        later = stats["confirm"]["median"]
        later_absolute, later_relative = stats["confirm_change_absolute"], stats["confirm_change_relative"]
        confirm_worse = later_absolute > 0 and passes(later_absolute, later_relative, t)
        confirm_better = later_absolute < 0 and passes(later_absolute, later_relative, t)
        reasons.append(compared("confirm, the later window,", later, len(confirm), base, len(baseline), later_absolute, later_relative, unit))
    decision, key = decide(worse, better, confirm is not None, confirm_worse, confirm_better)
    reasons.append(WHY[key])

    # Per sample and in total are two measures. Say which one moved.
    if totals is not None:
        direction = total_direction(total_absolute, total_relative)
        moved = total_text(direction, total_relative)
        if worse and decision in ("regression", "watch"):
            if demoted_by_total(direction, total_relative, t):
                decision = DEMOTED_TO
                reasons[-1] = (
                    f"Per sample it is worse, but the total per hour {moved}. It may cost no more in total, "
                    f"or calls may have timed out or stopped early, so this is watch, not regression."
                )
            else:
                reasons.append(f"The total per hour {moved} too, so it costs more in total as well.")
        elif not worse and decision in CLEAR and total_rose_by_threshold(direction, total_relative, t):
            reasons.append(
                f"But the total per hour {moved} while per sample it did not get worse. "
                f"If the total cost matters, run this check again with the totals of several windows as the samples."
            )

    return result("ok", decision, reasons, metric, rounded(stats), t)


def rounded(stats):
    """Round for the output only. The decision used the unrounded values."""
    def r(value, places):
        return None if value is None else round(value, places)
    out = dict(stats)
    for key in ("change_absolute", "confirm_change_absolute"):
        out[key] = r(stats[key], 6)
    for key in ("change_relative", "confirm_change_relative", "total_change_relative"):
        out[key] = r(stats[key], 4)
    for name in ("baseline", "current", "confirm"):
        if out[name] is not None:
            out[name] = dict(out[name], median=r(out[name]["median"], 6))
    return out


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


def unreadable_reason(problem):
    """A parser that stops at the depth of the input says RecursionError, and that is the reason of a nest that a parser reads."""
    if isinstance(problem, RecursionError):
        return TOO_DEEP
    return f"the input could not be read as JSON: {problem.__class__.__name__}"


def read_input(argv, stdin):
    """Read bytes, never text in the locale's encoding, which differs by host."""
    if len(argv) > 1:
        with open(argv[1], "rb") as f:
            data = f.read()
    else:
        data = stdin.buffer.read() if hasattr(stdin, "buffer") else stdin.read()
    return json.loads(decode(data))


def write(out):
    """Write ASCII bytes, with \\u escapes for any other character, so no code page can change the output or fail to write it."""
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
        write(result("precondition", "undecided", [unreadable_reason(problem)]))
        return 1
    if nested_deeper_than(document, MAX_DEPTH):
        write(result("precondition", "undecided", [TOO_DEEP]))
        return 1
    try:
        out = check(document)
    except Exception as problem:  # a crash never reads as no change
        out = result("error", "undecided", [f"the check failed: {problem.__class__.__name__}"])
    write(out)
    return 0 if out.get("continue") is True else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
