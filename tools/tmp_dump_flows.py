"""Dump the three built flows: unresolved (built_flow) and resolved (flows), as sorted JSON, to LAB_OUT/<tag>_*.json."""
import json
import os
import sys
from pathlib import Path

root = Path.cwd()
sys.path.insert(0, str(root / "engines" / "windmill"))
import push

tag = sys.argv[1]
out = Path(os.environ["LAB_OUT"])
for name in ("morning-check", "oncall", "change-review"):
    file = root / "workflows" / (name + ".json")
    path, flow = push.built_flow(file)
    (out / f"{tag}_{name}_unresolved.json").write_text(json.dumps(flow, indent=1, sort_keys=True), encoding="utf-8", newline="\n")
    path2, resolved = dict(push.flows(file)).popitem()
    (out / f"{tag}_{name}_resolved.json").write_text(json.dumps(resolved, indent=1, sort_keys=True), encoding="utf-8", newline="\n")
    print(name, path, path2)
