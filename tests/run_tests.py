"""Runs the demo self-check and the three evaluations in quick mode; each asserts the
claims it makes. Run from the project root:  python tests/run_tests.py"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STEPS = [["run_demo.py"], ["eval/eval_a_physical.py", "--quick"],
         ["eval/eval_b_scheduling.py", "--quick"], ["eval/eval_c_crash.py", "--quick"]]

failed = []
for step in STEPS:
    r = subprocess.run([sys.executable, *step], cwd=ROOT, capture_output=True, text=True)
    print(("PASS " if r.returncode == 0 else "FAIL ") + " ".join(step))
    if r.returncode:
        failed.append(step)
        print(r.stdout[-2000:], r.stderr[-2000:])
sys.exit(1 if failed else 0)
