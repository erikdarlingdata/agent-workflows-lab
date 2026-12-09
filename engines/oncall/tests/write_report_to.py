"""oncall_write_report with the report folder of ONCALL_REPORT_DIR (test code, #131).

The step writes under reports/oncall of the repository. A test must not leave files there, so the flow driver runs the step through
this file: it sets the folder, then runs the step unchanged.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import oc_common as oc  # noqa: E402
import oncall_write_report  # noqa: E402

oncall_write_report.REPORT_DIR = Path(os.environ["ONCALL_REPORT_DIR"])
sys.exit(oc.main(oncall_write_report.run))
