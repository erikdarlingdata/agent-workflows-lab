"""An on-call step with the report folder of ONCALL_REPORT_DIR (test code, #131).

    python engines/oncall/tests/with_report_dir.py oncall_write_report
    python engines/oncall/tests/with_report_dir.py oncall_submit

oncall_write_report and oncall_submit keep the local copy of a report under reports/oncall of the repository (oc_common.REPORT_DIR).
A test must not leave files there, so the flow driver runs both steps through this file: it sets the folder, then runs the named
step unchanged.
"""
import importlib
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import oc_common as oc  # noqa: E402

STEPS = ("oncall_write_report", "oncall_submit")
if sys.argv[1:2] and sys.argv[1] in STEPS:
    oc.REPORT_DIR = Path(os.environ["ONCALL_REPORT_DIR"])
    sys.exit(oc.main(importlib.import_module(sys.argv[1]).run))
sys.exit("usage: with_report_dir.py oncall_write_report|oncall_submit")
