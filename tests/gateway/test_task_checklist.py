"""Unit tests for the multi-stage task checklist render+state engine."""

from __future__ import annotations

from gateway import task_checklist as tc


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------

def test_create_basic():
    cl = tc.Checklist.create("Ship the feature", ["plan", "build", "test"])
    assert cl.goal == "Ship the feature"
    assert [s.label for s in cl.stages] == ["plan", "build", "test"]
    assert all(s.status == tc.PENDING for s in cl.stages)


def test_create_drops_junk_labels_and_caps():
    cl = tc.Checklist.create("g", ["ok", "", "   ", None, 123, "two"])
    # "" / "   " / None dropped; 123 coerced to "123"; so: ok, 123, two
    assert [s.label for s in cl.stages] == ["ok", "123", "two"]


def test_create_caps_at_max_stages():
    cl = tc.Checklist.create("g", [f"s{i}" for i in range(tc.MAX_STAGES + 10)])
    assert len(cl.stages) == tc.MAX_STAGES


def test_create_tolerates_non_list():
    assert tc.Checklist.create("g", None).stages == []
    assert tc.Checklist.create(None, "notalist").stages == []


# ---------------------------------------------------------------------------
# Mutation: set_status
# ---------------------------------------------------------------------------

def test_set_status_valid():
    cl = tc.Checklist.create("g", ["a", "b"])
    assert cl.set_status(0, tc.DONE) is True
    assert cl.stages[0].status == tc.DONE


def test_set_status_with_note():
    cl = tc.Checklist.create("g", ["a"])
    cl.set_status(0, tc.FAILED, note="timed out")
    assert cl.stages[0].status == tc.FAILED
    assert cl.stages[0].note == "timed out"


def test_set_status_rejects_bad_state():
    cl = tc.Checklist.create("g", ["a"])
    assert cl.set_status(0, "exploded") is False
    assert cl.stages[0].status == tc.PENDING


def test_set_status_rejects_out_of_range():
    cl = tc.Checklist.create("g", ["a"])
    assert cl.set_status(5, tc.DONE) is False
    assert cl.set_status(-1, tc.DONE) is False
    assert cl.set_status("x", tc.DONE) is False


# ---------------------------------------------------------------------------
# Mutation: advance
# ---------------------------------------------------------------------------

def test_advance_walks_forward():
    cl = tc.Checklist.create("g", ["a", "b", "c"])
    # First advance: a -> done, b -> in_progress
    assert cl.advance() == 0
    assert cl.stages[0].status == tc.DONE
    assert cl.stages[1].status == tc.IN_PROGRESS
    assert cl.stages[2].status == tc.PENDING
    # Second advance: b -> done, c -> in_progress
    assert cl.advance() == 1
    assert cl.stages[1].status == tc.DONE
    assert cl.stages[2].status == tc.IN_PROGRESS


def test_advance_returns_none_when_all_done():
    cl = tc.Checklist.create("g", ["a"])
    cl.advance()  # a done
    assert cl.advance() is None


def test_advance_attaches_note():
    cl = tc.Checklist.create("g", ["a", "b"])
    cl.advance(note="found the bug")
    assert cl.stages[0].note == "found the bug"


# ---------------------------------------------------------------------------
# finish + introspection
# ---------------------------------------------------------------------------

def test_finish_resolves_all_done():
    cl = tc.Checklist.create("g", ["a", "b"])
    cl.set_status(0, tc.DONE)
    cl.finish()
    assert cl.is_complete
    assert all(s.status == tc.DONE for s in cl.stages)


def test_finish_failed_marks_remaining_failed():
    cl = tc.Checklist.create("g", ["a", "b"])
    cl.set_status(0, tc.DONE)
    cl.finish(failed=True)
    assert cl.stages[0].status == tc.DONE       # already terminal, untouched
    assert cl.stages[1].status == tc.FAILED
    assert cl.is_complete


def test_done_count_and_complete():
    cl = tc.Checklist.create("g", ["a", "b", "c"])
    assert cl.done_count == 0
    assert cl.is_complete is False
    cl.set_status(0, tc.DONE)
    cl.set_status(1, tc.FAILED)
    assert cl.done_count == 2
    assert cl.is_complete is False
    cl.set_status(2, tc.DONE)
    assert cl.is_complete is True


def test_empty_checklist_is_not_complete():
    assert tc.Checklist.create("g", []).is_complete is False


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def test_render_contains_goal_markers_and_progress():
    cl = tc.Checklist.create("Build X", ["plan", "code", "test"])
    cl.set_status(0, tc.DONE)
    cl.set_status(1, tc.IN_PROGRESS)
    out = cl.render()
    assert "Build X" in out
    assert "(1/3)" in out
    assert tc._MARKERS[tc.DONE] in out
    assert tc._MARKERS[tc.IN_PROGRESS] in out
    assert tc._MARKERS[tc.PENDING] in out
    assert "plan" in out and "code" in out and "test" in out


def test_render_complete_footer():
    cl = tc.Checklist.create("g", ["a"])
    cl.set_status(0, tc.DONE)
    assert "All steps complete." in cl.render()


def test_render_complete_with_errors_footer():
    cl = tc.Checklist.create("g", ["a"])
    cl.set_status(0, tc.FAILED)
    assert "Done with errors." in cl.render()


def test_render_note_shown():
    cl = tc.Checklist.create("g", ["a"])
    cl.set_status(0, tc.DONE, note="took 3s")
    assert "took 3s" in cl.render()


def test_render_never_raises_on_unknown_status():
    cl = tc.Checklist.create("g", ["a"])
    cl.stages[0].status = "weird"  # force an invalid state directly
    # Falls back to the pending marker, does not raise.
    out = cl.render()
    assert "a" in out
