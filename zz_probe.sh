cd engines/n8n/tests
cat > zz_probe.py <<'EOF'
import sys
step, label = sys.argv[1], sys.argv[2]
sys.argv = ["x"]
import test_generated_oncall_parity as t
lg, d = t.lg, t.d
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
for step in oncall-window investigation-step morning-check-read-collection-log morning-check-check-input number-check oncall-submit; do
  for label in n8n graph; do
    timeout 100 python zz_probe.py $step $label 2>&1 | tail -3 | cut -c1-300
  done
done
rm zz_probe.py
