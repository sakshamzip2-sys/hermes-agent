from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
CHECKER_PATH = ROOT / "scripts" / "check-windows-footguns.py"
SPEC = importlib.util.spec_from_file_location("check_windows_footguns", CHECKER_PATH)
assert SPEC is not None and SPEC.loader is not None
checker = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = checker
SPEC.loader.exec_module(checker)


def test_diff_scan_includes_tests_and_root_python(monkeypatch) -> None:
    monkeypatch.setattr(
        checker.subprocess,
        "check_output",
        lambda *_args, **_kwargs: "tests/test_changed.py\ncli.py\n",
    )

    assert checker.get_diff_files("base") == [
        ROOT / "tests" / "test_changed.py",
        ROOT / "cli.py",
    ]
