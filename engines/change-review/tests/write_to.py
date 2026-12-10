"""The run report step of the change review with its folder from the environment (test code, #191).

cr_write_run_report writes under reports/ of the repository (cr_common.RUN_REPORT_DIR). A test must leave no file there, so the flow
driver runs the step through write_run_report_to.py, which gives it its folder (CR_RUN_REPORT_DIR) and then runs the real step. The
note step and the claim step call the ledger, so the driver runs them in its own process over the recording stub (flow_driver.py).
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import cr_common as cr  # noqa: E402
import cr_write_run_report  # noqa: E402


def run_report():
    sys.exit(cr.main(lambda doc, config: cr_write_run_report.run(doc, config, report_dir=os.environ["CR_RUN_REPORT_DIR"])))
