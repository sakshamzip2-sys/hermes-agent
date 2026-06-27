"""Tests for skills/status-ledger/scripts/status.py"""
import json
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "skills" / "status-ledger" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import status as st


def _run(capsys, argv):
    rc = st.main(argv)
    out = json.loads(capsys.readouterr().out)
    return rc, out


def test_init_creates_four_ordered_sections(tmp_path, capsys):
    rc, out = _run(capsys, ["init", "--dir", str(tmp_path)])
    assert rc == 0 and out["success"]
    text = (tmp_path / "STATUS.md").read_text()
    assert (
        text.index("## Done")
        < text.index("## In progress")
        < text.index("## Next")
        < text.index("## Never touch (off-limits)")
    )


def test_init_refuses_overwrite(tmp_path, capsys):
    _run(capsys, ["init", "--dir", str(tmp_path)])
    rc, out = _run(capsys, ["init", "--dir", str(tmp_path)])
    assert rc == 1 and not out["success"]


def test_add_lands_in_section_and_is_idempotent(tmp_path, capsys):
    _run(capsys, ["init", "--dir", str(tmp_path)])
    _run(capsys, ["add", "--section", "next", "--dir", str(tmp_path), "port v1 dreaming"])
    rc, out = _run(capsys, ["add", "--section", "next", "--dir", str(tmp_path), "port v1 dreaming"])
    assert out["noop"] is True
    rc, show = _run(capsys, ["show", "--dir", str(tmp_path)])
    assert show["sections"]["next"].count("port v1 dreaming") == 1


def test_move_and_done_relocate(tmp_path, capsys):
    _run(capsys, ["init", "--dir", str(tmp_path)])
    _run(capsys, ["add", "--section", "next", "--dir", str(tmp_path), "ship cap"])
    _run(capsys, ["move", "--to", "in-progress", "--dir", str(tmp_path), "ship cap"])
    rc, show = _run(capsys, ["show", "--dir", str(tmp_path)])
    assert "ship cap" in show["sections"]["in-progress"]
    assert "ship cap" not in show["sections"]["next"]
    _run(capsys, ["done", "--dir", str(tmp_path), "ship cap"])
    rc, show = _run(capsys, ["show", "--dir", str(tmp_path)])
    assert "ship cap" in show["sections"]["done"]


def test_never_touch_survives_add_move_cycle(tmp_path, capsys):
    _run(capsys, ["init", "--dir", str(tmp_path)])
    _run(capsys, ["add", "--section", "never-touch", "--dir", str(tmp_path), "prod db"])
    _run(capsys, ["add", "--section", "next", "--dir", str(tmp_path), "task a"])
    _run(capsys, ["done", "--dir", str(tmp_path), "task a"])
    rc, show = _run(capsys, ["show", "--dir", str(tmp_path)])
    assert "prod db" in show["sections"]["never-touch"]
    assert "task a" in show["sections"]["done"]
