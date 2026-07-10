import json
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "moa_ab.py"


def test_dry_run_flag_validates_full_matrix_without_spending():
    completed = subprocess.run(
        [sys.executable, str(SCRIPT), "--dry-run", "--json"],
        cwd=ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )

    assert completed.returncode == 0, completed.stdout
    payload = json.loads(completed.stdout)
    assert payload["dry_run"] is True
    assert payload["case_count"] == 5
    assert payload["run_count"] == payload["case_count"] * len(payload["variants"])
    assert all("check_command" not in item for item in payload["matrix"])
