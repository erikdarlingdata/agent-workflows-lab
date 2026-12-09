"""oncall_submit that dies after Lite answered (test code, #131).

The step calls Lite as oncall_submit does, so Lite holds the report, and then the process ends with exit code 9 before it settles the
local files and before it prints anything: the end of a kill, an out-of-memory end or a crash at that point. The step runner reads
that as a step with no output. The flow driver must then leave the effect key begun, because the report may be at Lite.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import with_report_dir  # noqa: E402

oc = with_report_dir.oc
real_ask = oc.ask


def ask_then_die(*args, **kwargs):
    real_ask(*args, **kwargs)
    os._exit(9)


oc.ask = ask_then_die
with_report_dir.run_step("oncall_submit")
