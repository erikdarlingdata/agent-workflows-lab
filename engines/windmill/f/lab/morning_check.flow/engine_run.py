"""The ids that Windmill gives this run, for the steps that n8n feeds from $execution.

- execution_id: the id of the flow run, without its hyphens, because morning-check-run-window takes 1 to 40 letters
  and digits.
- resume_url: the link of this flow run's approval wait (resume_suspended). Windmill makes the signed resume link of a
  step only when that step runs, so no step before the wait can have it, and this is the link of the run instead. In
  the Community Edition this link refuses every caller: a call that is not signed in to Windmill gets 401, and a
  signed-in one is told that approvals by signed-in users need the Enterprise Edition.
It reads the environment that Windmill sets for every job, and decides nothing.
"""
import os


def main():
    flow_id = os.environ["WM_ROOT_FLOW_JOB_ID"]
    base = os.environ["WM_BASE_URL"].rstrip("/")
    workspace = os.environ["WM_WORKSPACE"]
    return {"execution_id": flow_id.replace("-", ""),
            "resume_url": f"{base}/api/w/{workspace}/jobs_u/flow/resume_suspended/{flow_id}"}
