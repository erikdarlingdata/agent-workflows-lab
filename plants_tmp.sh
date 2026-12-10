export PYTHONUTF8=1
T=engines/langgraph/tests
M=engines/langgraph/morning_check.py
I=engines/langgraph/interpreter.py
show() { echo "== $1"; grep -E "FLAG .* FAIL" "$2" | cut -c1-110 | head -8; echo "pass=$(grep -c ' PASS' "$2") fail=$(grep -c ' FAIL' "$2")"; }
sed -i "2097a\\    return True" $M
python $T/test_tracing.py > p1.log 2>&1
show "tracing plant A" p1.log
git checkout -- $M
sed -i "73s/default=False/default=True/" $M
python $T/test_listen_wake.py > p2.log 2>&1
show "wake flag true by default" p2.log
git checkout -- $M
sed -i "s/Stopped at {stop.get/Halted at {stop.get/" $I
python $T/test_listen_answer.py > p3a.log 2>&1 &
python $T/test_clock.py > p3b.log 2>&1 &
wait
show "stopped text, listen_answer" p3a.log
show "stopped text, clock" p3b.log
git checkout -- $I
sed -i 's/"report": s.get(report_step) if isinstance(s.get(report_step), dict) else None})/"report": None})/' $I
python $T/test_clock.py > p4.log 2>&1
show "finish_run without report, clock" p4.log
git checkout -- $I
git status --short | head -3
