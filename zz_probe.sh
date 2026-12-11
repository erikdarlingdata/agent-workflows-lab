cd engines/n8n/tests
cat > zz_probe.py <<'EOF'
import sys, faulthandler
faulthandler.dump_traceback_later(40, exit=True)
step, label = sys.argv[1], sys.argv[2]
sys.argv = ["x"]
import test_generated_oncall_parity as t
lg, d = t.lg, t.d
_real = d.step_runner.run_step
def _patched(step_def, *a, **k):
    cmd = step_def.get("command")
    if cmd and cmd[-1] == "import threading; threading.Event().wait()":
        step_def = {**step_def, "command": ["python", "-c", "import sys, threading; sys.stdin.buffer.read(); threading.Event().wait()"]}
    return _real(step_def, *a, **k)
d.step_runner.run_step = _patched
doc = {"exit_code": None, "output": None, "stderr_tail": "", "error": f"step {step} timed out after 60 s and was killed"}
try:
    if label == "graph":
        row, seen = lg.play(lg.case_named("submitted-report"), lg.FileFlow(), ledger=d.LedgerStub(), timed_out=(step,))
    else:
        row, seen = t.play(lg.case_named("submitted-report"), ledger=d.LedgerStub(), overrides={step: doc})
    print(step, label, row["outcome"], row["run_status"], [c["call"]["call"] for c in row["ledger"]], row["submit_file"] is not None, [c["step"] for c in row["calls"]][-3:], flush=True)
except Exception as e:
    print(step, label, "RAISED", type(e).__name__, str(e)[:150], flush=True)
EOF
for step in morning-check-check-input; do
  for label in graph; do
    timeout 100 python zz_probe.py $step $label 2>&1 | tail -30 | cut -c1-200
  done
done
rm zz_probe.py
