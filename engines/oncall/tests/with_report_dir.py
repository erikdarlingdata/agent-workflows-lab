"""An on-call step with the report folder of ONCALL_REPORT_DIR (test code, #131).

oncall_write_report and oncall_submit keep the local copy of a report under reports/oncall of the repository (oc_common.REPORT_DIR).
A test must not leave files there, so the flow driver runs both steps through write_report_to.py and submit_to.py, which call
`run_step` here: it sets the folder, then runs the named step unchanged.
"""
import importlib
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import oc_common as oc  # noqa: E402


def run_step(module_name):
    oc.REPORT_DIR = Path(os.environ["ONCALL_REPORT_DIR"])
    sys.exit(oc.main(importlib.import_module(module_name).run))
