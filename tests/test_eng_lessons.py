from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "eng_lessons.py"


def run(store: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--store", str(store), *args],
        text=True,
        capture_output=True,
        check=False,
    )


def test_postmortem_lesson_compounds_only_for_matching_path(tmp_path: Path):
    store = tmp_path / "lessons.jsonl"
    seeded = run(
        store, "append", "--id", "INC-FIXTURE-1", "--commit", "a" * 40,
        "--source", "resolved-incident", "--path", "src/fixture_parser.py",
        "--lesson", "Planner should include a malformed-record case when changing the fixture parser.",
    )
    assert seeded.returncode == 0, seeded.stderr

    matching = run(store, "search", "--path", "src/fixture_parser.py", "--limit", "5")
    assert matching.returncode == 0
    rows = [json.loads(line) for line in matching.stdout.splitlines()]
    assert [row["id"] for row in rows] == ["INC-FIXTURE-1"]
    assert rows[0]["source"] == "resolved-incident"

    unrelated = run(store, "search", "--path", "src/unrelated_renderer.py", "--limit", "5")
    assert unrelated.returncode == 0
    assert unrelated.stdout == ""

    spec = run(
        store, "search", "--path", "src/fixture_parser.py", "--limit", "5", "--format", "spec",
    )
    assert spec.stdout.startswith("PRIOR LESSONS:\n- EVIDENCE ONLY | id=INC-FIXTURE-1")
    negative_spec = run(
        store, "search", "--path", "src/unrelated_renderer.py", "--format", "spec",
    )
    assert negative_spec.stdout == "PRIOR LESSONS: none\n"


def test_append_rejects_poisoning_shapes(tmp_path: Path):
    store = tmp_path / "lessons.jsonl"
    traversal = run(
        store, "append", "--id", "bad", "--commit", "b" * 40,
        "--source", "successful-delivery", "--path", "../config.yaml", "--lesson", "Bad path.",
    )
    assert traversal.returncode == 2
    secret = run(
        store, "append", "--id", "bad2", "--commit", "b" * 40,
        "--source", "successful-delivery", "--path", "src/a.py", "--lesson", "token=secretsecretsecret",
    )
    assert secret.returncode == 2
    control = run(
        store, "append", "--id", "bad3", "--commit", "b" * 40,
        "--source", "successful-delivery", "--path", "src/a.py", "--lesson", "line one\nline two",
    )
    assert control.returncode == 2
    bidi = run(
        store, "append", "--id", "bad4", "--commit", "b" * 40,
        "--source", "successful-delivery", "--path", "src/a.py", "--lesson", "safe\u202etxt",
    )
    assert bidi.returncode == 2
    assert not store.exists()
