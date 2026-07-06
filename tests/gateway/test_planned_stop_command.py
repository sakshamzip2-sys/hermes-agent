from gateway import planned_stop


def test_planned_stop_command_writes_marker_for_pid(monkeypatch):
    calls = []

    monkeypatch.setattr(
        planned_stop,
        "write_planned_stop_marker",
        lambda pid: calls.append(pid) or True,
    )

    assert planned_stop.main(["123"]) == 0
    assert calls == [123]


def test_planned_stop_command_ignores_invalid_pid(monkeypatch):
    calls = []

    monkeypatch.setattr(
        planned_stop,
        "write_planned_stop_marker",
        lambda pid: calls.append(pid) or True,
    )

    assert planned_stop.main(["not-a-pid"]) == 0
    assert planned_stop.main(["0"]) == 0
    assert planned_stop.main([]) == 0
    assert calls == []


def test_planned_stop_command_is_best_effort(monkeypatch):
    def fail(_pid):
        raise RuntimeError("marker write failed")

    monkeypatch.setattr(planned_stop, "write_planned_stop_marker", fail)

    assert planned_stop.main(["123"]) == 0
