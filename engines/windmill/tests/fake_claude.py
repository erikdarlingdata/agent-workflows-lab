"""A stand-in for the claude CLI, for runs of the Windmill wiring that spend no model money. Test values only.

The step runner's claude_cli.py starts it in place of `claude -p` when the runner config names it in claude_command. It
reads the task on stdin and writes the stream-json events that claude_cli.py reads, so every check of claude_cli.py (the
schema, the echo of the finding, the count of tool calls, tool_data) runs on its answer as it would on a model's answer.

- An investigation (the task holds a "finding"): one call of the Lite read of the finding's kind, made for real against the
  MCP server in --mcp-config with the token in LITE_MCP_TOKEN (the fixture Lite in a lab run), then a write-up that cites
  only numbers from that answer. A CPU regression gets a proposed fix.
- A query-variants task (the task holds "original_sql"): one variant, the original text with OPTION (RECOMPILE).

It decides nothing about the morning check. It is a fixture, like a recorded answer.
"""
import json
import os
import sys
import urllib.request

READS = {"blocking": "get_blocked_process_reports", "deadlock": "get_deadlocks", "cpu_regression": "get_query_store_regressions"}


def arg_after(flag):
    argv = sys.argv[1:]
    return argv[argv.index(flag) + 1] if flag in argv and argv.index(flag) + 1 < len(argv) else None


def emit(event):
    sys.stdout.write(json.dumps(event) + "\n")


def mcp_call(name, arguments):
    config = json.loads(arg_after("--mcp-config") or "{}")
    server = next(iter(config.get("mcpServers", {}).values()))
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": name, "arguments": arguments}}).encode()
    headers = {"Authorization": "Bearer " + os.environ.get("LITE_MCP_TOKEN", ""), "Content-Type": "application/json"}
    with urllib.request.urlopen(urllib.request.Request(server["url"], body, headers), timeout=30) as r:
        doc = json.loads(r.read().decode("utf-8"))
    return doc["result"]["content"][0]["text"]


def tool_prefix():
    allowed = arg_after("--allowedTools") or ""
    first = allowed.split(",")[0]
    return first.rsplit("__", 1)[0] + "__" if "__" in first else "mcp__lite__"


def structured(output, turns, cost=0.0):
    emit({"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": "toolu_out", "name": "StructuredOutput", "input": output}]}})
    emit({"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_out", "content": "Structured output provided successfully"}]}})
    emit({"type": "result", "subtype": "success", "is_error": False, "duration_ms": 50, "num_turns": turns,
          "total_cost_usd": cost, "result": "", "structured_output": output})


def investigate(finding):
    tool = READS[finding["kind"]]
    arguments = {"server_name": finding["server"], "hours_back": 12, "as_of": finding["window_end"]}
    if tool == "get_query_store_regressions":
        arguments["full_text"] = True
    emit({"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": "toolu_1", "name": tool_prefix() + tool, "input": arguments}]}})
    text = mcp_call(tool, arguments)
    emit({"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": [{"type": "text", "text": text}]}]}})
    answer = json.loads(text)
    echo = {"finding_id": finding["id"], "server": finding["server"], "window_start": finding["window_start"],
            "window_end": finding["window_end"]}
    if finding["kind"] == "blocking":
        waits = [r["wait_time_ms"] for r in answer["reports"]]
        out = {**echo, "status": "ok",
               "summary": f"Lite returned {answer['reports_returned']} blocked process reports. The longest wait was "
                          f"{max(waits)} ms.",
               "evidence": [{"tool": tool, "field": "reports_returned", "value": answer["reports_returned"]},
                            {"tool": tool, "field": "wait_time_ms", "value": max(waits)}]}
    elif finding["kind"] == "cpu_regression":
        row = answer["regressions"][0]
        out = {**echo, "status": "ok",
               "summary": f"Query {row['query_id']} used {row['recent_avg_cpu_ms']} ms of CPU on average in the window, "
                          f"against {row['baseline_avg_cpu_ms']} ms before.",
               "evidence": [{"tool": tool, "field": "query_id", "value": row["query_id"]},
                            {"tool": tool, "field": "recent_avg_cpu_ms", "value": row["recent_avg_cpu_ms"]},
                            {"tool": tool, "field": "baseline_avg_cpu_ms", "value": row["baseline_avg_cpu_ms"]}],
               "proposed_fix": {"what": "Compile the query for each run, so each run gets a plan for its own value.",
                                "why": f"The average CPU of the query went from {row['baseline_avg_cpu_ms']} ms to "
                                       f"{row['recent_avg_cpu_ms']} ms.",
                                "how_to_test": "Run the original and the variant on the copy, and compare the CPU time "
                                               "and the rows. No drop in CPU time shows that the change does not help."}}
    else:
        out = {**echo, "status": "ok", "summary": "Lite returned the deadlocks of the window.",
               "evidence": [{"tool": tool, "field": "status", "value": answer.get("status", "ok")}]}
    structured(out, 2)


def variants(doc):
    text = doc["original_sql"].rstrip().rstrip(";")
    structured({"variants": [{"variant_name": "recompile", "variant_sql": text + " OPTION (RECOMPILE);",
                              "why": "The same query with a plan compiled for each run. It returns the same rows."}]}, 1)


def main():
    prompt = sys.stdin.read()
    doc = json.loads(prompt[prompt.index("{"):])
    emit({"type": "system", "subtype": "init", "session_id": "fixture-session"})
    if "original_sql" in doc:
        variants(doc)
    else:
        investigate(doc["finding"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
