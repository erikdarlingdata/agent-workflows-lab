"""An investigation that is only partly checked, for test_trimmed_equivalence.py: `partial_investigation_step.py` (body on standard input).

It answers as the investigation of stub_step.py does (a write-up that cites a number in its tool data), with the status
`unavailable` and a message that says which part was not checked. That is the answer whose messages the report step shows
("Not checked, as the investigation step said"), so the three nights of the equivalence test hold one record whose
`investigation.output.messages` a step reads.
"""

import json
import sys

body = json.loads(sys.stdin.read() or "null")
finding = (body or {}).get("finding") or {}
server = finding.get("server")
print(json.dumps({
    "status": "unavailable", "continue": True,
    "messages": ["a tool that the write-up cites was called only for another server"],
    "result": {"finding_id": finding.get("id"), "status": "ok", "summary": "There were 2 blocked process reports.",
               "evidence": [{"tool": "get_blocked_process_reports", "field": "reports_returned", "value": 2}],
               "proposed_fix": {"what": "Add an index for the test scan.", "why": "The waits came from one scan.",
                                "how_to_test": "Compare waits on a copy."}},
    "cost_usd": 0, "tool_data_truncated": False,
    "tool_data": [{"tool": "get_blocked_process_reports",
                   "input": {"server_name": server, "hours_back": 12, "as_of": finding.get("window_end")},
                   "result": {"reports_returned": 2}, "is_error": False}]}))
