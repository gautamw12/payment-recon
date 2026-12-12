"""Run the whole pipeline: generate data, reconcile, build the Excel report."""
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent / "src"

for script, args in [("generate_data.py", []), ("reconcile.py", ["--as-of", "2026-12-01"]),
                     ("build_report.py", [])]:
    print(f"\n=== {script} ===")
    subprocess.run([sys.executable, str(SRC / script), *args], check=True)
