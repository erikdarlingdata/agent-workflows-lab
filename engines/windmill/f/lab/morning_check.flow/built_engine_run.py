"""The ids that Windmill gives this run, for the steps that n8n feeds from $execution.

- execution_id: the id of the flow run, without its hyphens, because morning-check-run-window takes 1 to 40 letters
  and digits.
- resume_url: the link of this flow run's approval wait (resume_suspended). Windmill makes the signed resume link of a
  step only when that step runs, so no step before the wait can have it, and this is the link of the run instead. In
  the Community Edition this link refuses every caller: a call that is not signed in to Windmill gets 401, and a
  signed-in one is told that approvals by signed-in users need the Enterprise Edition.
- run_key and run_at (the flow built from a workflow file, #148 GW3 and GW13): `windmill:<execution_id>`, and the time this step ran,
  once per run, in the form of the ledger (UTC, whole seconds, Z). The hand flow does not read them.
It reads the environment that Windmill sets for every job and the clock, and decides nothing.
"""
import os
from datetime import datetime, timezone


def main():
    flow_id = os.environ["WM_ROOT_FLOW_JOB_ID"]
    base = os.environ["WM_BASE_URL"].rstrip("/")
    workspace = os.environ["WM_WORKSPACE"]
    execution_id = flow_id.replace("-", "")
    return {"execution_id": execution_id,
            "resume_url": f"{base}/api/w/{workspace}/jobs_u/flow/resume_suspended/{flow_id}",
            "run_key": f"windmill:{execution_id}",
            "run_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
