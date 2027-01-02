import pytest

from agent_bridge import store


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_AGENT_BRIDGE_DB", str(tmp_path / "bridge.db"))
    monkeypatch.delenv("MCP_AGENT_BRIDGE_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("MCP_AGENT_BRIDGE_WEBHOOK_TOKEN", raising=False)


def bridge_lines(capsys):
    captured = capsys.readouterr()
    assert captured.out == ""
    return [line for line in captured.err.splitlines() if line.startswith("[bridge] ")]


def test_lifecycle_events_go_to_stderr(db, capsys):
    store.post_task("Add login", "example/app", "SECRET RECIPE", created_by="architect")
    store.claim_task(1, "worker-a")
    store.complete_task(1, "worker-a", patch="diff --git SECRET PATCH", summary="done")
    store.post_task("Broken", "example/app", "Do it")
    store.claim_task(2, "worker-b")
    store.complete_task(2, "worker-b", checks_passed=False, error="tests failed")
    store.post_task("Checks only", "example/app", "Do it")
    store.claim_task(3, "worker-b")
    store.complete_task(3, "worker-b", checks_passed=False)
    store.post_task("Later", "example/app", "Wait")
    store.cancel_task(4, reason="no longer needed")

    assert bridge_lines(capsys) == [
        "[bridge] queued #1 repo=example/app kind=code target= by=architect title=Add login",
        "[bridge] claimed #1 worker=worker-a repo=example/app title=Add login",
        "[bridge] completed #1 worker=worker-a repo=example/app checks_passed=true webhook=disabled",
        "[bridge] queued #2 repo=example/app kind=code target= by= title=Broken",
        "[bridge] claimed #2 worker=worker-b repo=example/app title=Broken",
        "[bridge] failed #2 worker=worker-b repo=example/app error=tests failed webhook=disabled",
        "[bridge] queued #3 repo=example/app kind=code target= by= title=Checks only",
        "[bridge] claimed #3 worker=worker-b repo=example/app title=Checks only",
        "[bridge] failed #3 worker=worker-b repo=example/app error=checks_passed=false webhook=disabled",
        "[bridge] queued #4 repo=example/app kind=code target= by= title=Later",
        "[bridge] canceled #4 repo=example/app reason=no longer needed",
    ]


def test_log_fields_are_single_line_and_short(db, capsys):
    store.post_task("Line one\nline two\x1b[31m " + "x" * 200, "example/app", "Recipe", created_by="a\tb")
    store.cancel_task(1, reason="why\r\nnot")
    lines = bridge_lines(capsys)
    assert len(lines) == 2
    assert lines[0].startswith("[bridge] queued #1 repo=example/app kind=code target= by=a b title=Line one line two [31m xxx")
    assert lines[0].endswith("...")
    assert len(lines[0].split("title=", 1)[1]) == store.MAX_LOG_FIELD_CHARS
    assert lines[1] == "[bridge] canceled #1 repo=example/app reason=why not"


def test_rejected_operations_are_not_logged(db, capsys):
    store.post_task("Once", "example/app", "Claim once")
    store.claim_task(1, "worker-a")
    capsys.readouterr()
    with pytest.raises(store.BridgeError):
        store.claim_task(1, "worker-b")
    with pytest.raises(store.BridgeError):
        store.complete_task(1, "worker-b")
    assert bridge_lines(capsys) == []
