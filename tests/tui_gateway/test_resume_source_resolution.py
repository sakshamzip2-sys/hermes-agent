from tui_gateway import server


def test_resume_source_preserves_stored_surface(monkeypatch):
    monkeypatch.delenv("HERMES_DESKTOP", raising=False)
    monkeypatch.delenv("HERMES_DESKTOP_TERMINAL", raising=False)

    assert server._resolve_resume_source({}, {"source": "desktop"}) == "desktop"


def test_resume_source_explicit_override_wins(monkeypatch):
    monkeypatch.setenv("HERMES_DESKTOP", "1")
    monkeypatch.delenv("HERMES_DESKTOP_TERMINAL", raising=False)

    assert server._resolve_resume_source({"source": "tui"}, {"source": "desktop"}) == "tui"


def test_resume_source_falls_back_to_current_surface(monkeypatch):
    monkeypatch.setenv("HERMES_DESKTOP", "1")
    monkeypatch.delenv("HERMES_DESKTOP_TERMINAL", raising=False)

    assert server._resolve_resume_source({}, {}) == "desktop"
