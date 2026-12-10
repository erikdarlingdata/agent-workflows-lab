"""What the tests of the change review host steps share: the paths, a fake Lite that records its calls, and the plant check.

Every file is written in a temporary folder and no case calls Lite, a model, a SQL Server or a port. A plant is a defective copy of one
rule, made by patching the step: the case of that rule must fail on it, and the same case passes on the unchanged step.
"""
import copy
import sys
import unittest
from datetime import timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
CR = HERE.parent
ROOT = CR.parent.parent
sys.path.insert(0, str(CR))
import cr_common as cr  # noqa: E402
import mc_common as mc  # noqa: E402

CONFIG = cr.load_config()
AS_OF = "2026-03-10T12:00:00Z"
KEY = "ab" * 32
SERVER = "lab-f"
TOKEN = "lab-token-1"
WINDOWS = {"baseline": {"start": "2026-03-08T20:00:00Z", "end": "2026-03-09T08:00:00Z"},
           "current": {"start": "2026-03-09T20:00:00Z", "end": "2026-03-10T02:00:00Z"},
           "confirm": {"start": "2026-03-10T02:00:00Z", "end": "2026-03-10T08:00:00Z"}}


def log_page(args):
    """A get_collection_log page with one run an hour before as_of and nothing cut."""
    moment = mc.parse_time(args["as_of"]) - timedelta(hours=1)
    return {"runs": [{"collector": args["collector_name"], "collection_time": moment.strftime("%Y-%m-%dT%H:%M:%S"), "status": "ok"}],
            "truncated": False, "window_truncated": False, "effective_start": "2026-03-01T00:00:00Z"}


def wait_stats(*rows):
    return {"waits": [{"wait_type": w, "total_wait_time_ms": t} for w, t in rows]}


class FakeLite:
    """call(name, arguments): records the call and returns the canned answer (a dict, or a function of the arguments) of that tool.
    A name in `raises` raises. A tool with no answer is a test error, so no step reads a tool the case did not plan for."""

    def __init__(self, answers=None, raises=()):
        self.answers, self.raises, self.calls = dict(answers or {}), set(raises), []

    def call(self, name, arguments):
        self.calls.append((name, dict(arguments)))
        if name in self.raises:
            raise RuntimeError(f"the call failed with {TOKEN}")
        if name == "get_collection_log" and name not in self.answers:
            return log_page(arguments)
        answer = self.answers[name]
        return answer(arguments) if callable(answer) else copy.deepcopy(answer)

    def names(self):
        return [name for name, _ in self.calls]


HOSTILE_KEYS = (KEY + "/../../x", KEY + "a")  # a valid key with a tail: re.match accepts both, re.fullmatch neither


class PrefixOnly:
    """A defective copy of a compiled key pattern whose fullmatch is match: a plant for a key check that reads only a prefix."""

    def __init__(self, pattern):
        self.pattern = pattern

    def fullmatch(self, text):
        return self.pattern.match(text)


def caught(case_class, method, patch):
    """True when the case fails or errors with the plant applied."""
    result = unittest.TestResult()
    with patch:
        case_class(method).run(result)
    return not result.wasSuccessful()
