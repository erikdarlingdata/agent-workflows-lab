import json, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "engines" / "n8n"))
sys.path.insert(0, str(ROOT / "components" / "workflow-spec"))
import check_workflow as c
steps, tools = c.load_names()
doc = {"schema": 1, "workflow": "lab-flow", "trigger": {"poll_minutes": 5},
       "ledger": {"step": "morning-check-run-ledger", "start_after": "window", "run_key": "$run_key", "report_before_start": True},
       "parts": [{"id": "window", "step": "morning-check-run-window"}, {"id": "plan", "step": "morning-check-run-window"},
                 {"id": "x_at_plan", "tool": "list_servers"}],
       "report": [{"id": "x", "step": "morning-check-write-report"}]}
doc["ledger"]["start_after"] = "plan"
print(c.evaluate(doc, steps, tools))
