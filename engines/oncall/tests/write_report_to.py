"""oncall_write_report with the report folder of ONCALL_REPORT_DIR (test code, #131). See with_report_dir.py."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import with_report_dir  # noqa: E402

with_report_dir.run_step("oncall_write_report")
