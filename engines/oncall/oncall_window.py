"""The window of one on-call run and the entry that lite_to_gate reads, in one step (#126, part 4, R3, #131).

    python engines/oncall/oncall_window.py < input.json

Input (JSON object):
    claim  the answer of claim_investigation_request, as Lite wrote it (the `claim` of oncall_claim)

The window ends at brief.composed_at, the time Lite composed the brief when it took the claim, copied as Lite wrote it, and
lasts 1 hour (WINDOW_HOURS, the window of components/investigation-request `to-finding`). The step reads no clock. The
collectors are the ones that config.json lists for brief.request.family. For each one the step calls get_collector_schedules
for the server of the request, as the morning check does, and builds the entry.

Output: status, lite_status, continue, outcome, server, window_start, window_end, window_hours, collectors, log_reads, entry,
reasons.
    log_reads  one input of morning-check-read-collection-log for each collector: server, collector, window_end, window_hours.
               The engine calls that step with each, then puts the `collection_log` of its answer into entry.collection_logs
               under the collector name, then calls morning-check-lite-to-gate with the entry.
    entry      the input of morning-check-lite-to-gate: server, window_end, window_hours, as_of (the window end: the run reads
               the log at the claim, so the gate judges the window as it stood then), collectors, collection_logs (empty
               here) and schedules {collector: the answer of get_collector_schedules}.
    ok         the entry is ready, continue true. A schedule call that failed does not stop the step: its entry in
               `schedules` is {status: error, message}, which lite_to_gate turns into a read error and the gate into
               "could not check", so the request still gets a report. The reasons list the collectors that failed.
    precondition  the claim has no brief, no request server or family, no composed_at with a UTC offset, or config.json has no
               collectors for the family. Outcome bad_input, continue false.
    error      the client of Lite could not start (the token could not be read). Outcome window_failed, continue false.
"""
import sys
from datetime import timedelta

import oc_common as oc
import mc_common as mc

WINDOW_HOURS = 1


def read_claim(claim):
    """(server, family, composed_at text) or raises ValueError with the reason."""
    brief = claim.get("brief") if isinstance(claim, dict) else None
    request = brief.get("request") if isinstance(brief, dict) else None
    if not isinstance(request, dict):
        raise ValueError("the claim has no brief with a request")
    server, family, composed = request.get("server"), request.get("family"), brief.get("composed_at")
    if not isinstance(server, str) or not server.strip():
        raise ValueError("claim.brief.request.server is not a server name")
    if not isinstance(family, str) or not family:
        raise ValueError("claim.brief.request.family is not a family name")
    if not isinstance(composed, str):
        raise ValueError("claim.brief.composed_at is not a time")
    mc.parse_time(composed, require_offset=True)  # a ValueError says why
    return server, family, composed


def collectors_of(config, family):
    table = config.get("collectors")
    names = table.get(family) if isinstance(table, dict) else None
    if not isinstance(names, list) or not names or not all(isinstance(n, str) and n for n in names) or len(set(names)) != len(names):
        raise ValueError(f"collectors of config.json has no list of different collector names for the family {family[:40]!r}")
    return list(names)


def run(doc, config, call=None, get_token=None, lite_config=None):
    problem = oc.check_fields(doc, ("claim",))
    if problem:
        return oc.bad_input(problem)
    try:
        server, family, composed = read_claim(doc["claim"])
        collectors = collectors_of(config, family)
    except ValueError as e:
        return oc.bad_input(str(e))
    end = mc.parse_time(composed, require_offset=True)
    start = mc.iso_z(end - timedelta(hours=WINDOW_HOURS))
    token = ""
    if call is None:
        try:
            call, _, token = oc.client(get_token, lite_config)
        except (RuntimeError, ValueError) as e:
            return oc.result("error", False, "window_failed", reasons=["Lite could not be reached: " + oc.setup_text(e)])
    schedules, reasons = {}, []
    for collector in collectors:
        try:
            schedules[collector] = oc.without_token(call(oc.SCHEDULES_TOOL, {"server_name": server, "collector_name": collector}), token)
        except Exception as e:  # a read that failed is a read error for the gate, never a stop
            text = f"{oc.SCHEDULES_TOOL} failed: {e.__class__.__name__}: {oc.failed_text(e, token)}"
            schedules[collector] = {"status": "error", "message": text}
            reasons.append(f"{collector}: {text}")
    entry = {"server": server, "window_end": composed, "window_hours": WINDOW_HOURS, "as_of": composed, "collectors": collectors,
             "collection_logs": {}, "schedules": schedules}
    log_reads = [{"server": server, "collector": c, "window_end": composed, "window_hours": WINDOW_HOURS} for c in collectors]
    return oc.result("ok", True, None, None, reasons or [f"read the schedules of {len(collectors)} collector(s) for {server}"],
                     server=server, window_start=start, window_end=composed, window_hours=WINDOW_HOURS, collectors=collectors,
                     log_reads=log_reads, entry=entry)


if __name__ == "__main__":
    sys.exit(oc.main(run))
