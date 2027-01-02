import json
import sqlite3

import pytest

from agent_bridge import store
from agent_bridge.server import build_server
from tests.test_bridge import call


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "bridge.db"
    monkeypatch.setenv("MCP_AGENT_BRIDGE_DB", str(path))
    monkeypatch.delenv("MCP_AGENT_BRIDGE_WEBHOOK_URL", raising=False)
    return path


def test_default_kind_is_code(db):
    mcp = build_server()
    call(mcp, "post_task", title="Add login", repo="example/app", recipe="Implement login")
    assert call(mcp, "get_task", task_id=1)["kind"] == "code"
    assert call(mcp, "list_tasks")[0]["kind"] == "code"
    assert call(mcp, "claim_task", task_id=1, worker_id="worker-a")["kind"] == "code"


def test_review_kind_round_trip(db):
    mcp = build_server()
    posted = call(mcp, "post_task", title="Review chapter 2", repo="epic-mech-adventure",
                  recipe="Review chapter 2 for continuity and pacing", kind="review", created_by="editor")
    assert posted == {"id": 1, "status": "pending"}
    call(mcp, "post_task", title="Add login", repo="example/app", recipe="Implement login")

    claimed = call(mcp, "claim_task", task_id=1, worker_id="worker-a")
    assert claimed["kind"] == "review"
    assert claimed["repo"] == "epic-mech-adventure"
    finished = call(mcp, "complete_task", task_id=1, worker_id="worker-a", summary="Verdict: minor issues")
    assert finished["kind"] == "review"
    assert call(mcp, "get_task", task_id=1)["kind"] == "review"

    assert [task["id"] for task in call(mcp, "list_tasks", kind="review")] == [1]
    assert [task["id"] for task in call(mcp, "list_tasks", kind="code")] == [2]
    assert [task["id"] for task in call(mcp, "list_tasks", kind="review", status="pending")] == []
    assert [task["id"] for task in call(mcp, "list_tasks", kind="review", status="completed")] == [1]


@pytest.mark.parametrize("kind", ["audit", "Review", 3])
def test_invalid_kind_is_rejected(db, kind):
    mcp = build_server()
    rejected = call(mcp, "post_task", title="Bad", repo="example/app", recipe="x", kind=kind)
    assert "kind" in rejected["error"]
    assert call(mcp, "list_tasks") == []
    assert "unknown kind" in call(mcp, "list_tasks", kind="audit")["error"]


def test_old_database_without_kind_migrates_to_code(db):
    connection = sqlite3.connect(db)
    old_schema = store.SCHEMA.replace("    kind TEXT NOT NULL DEFAULT 'code',\n", "")
    assert "kind" not in old_schema
    connection.executescript(old_schema)
    connection.execute("PRAGMA user_version = 2")
    connection.execute(
        """INSERT INTO tasks (title, repo, recipe, status, created_at, updated_at)
           VALUES ('Old', 'example/app', 'Do it', 'pending', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"""
    )
    connection.commit()
    connection.close()

    assert store.get_task(1)["kind"] == "code"
    assert store.list_tasks(kind="code")[0]["id"] == 1
    store.post_task("Review", "epic-mech-adventure", "Review it", kind="review")
    assert store.get_task(2)["kind"] == "review"
    connection = sqlite3.connect(db)
    assert connection.execute("PRAGMA user_version").fetchone()[0] == 6
    connection.close()


def test_webhook_payload_includes_kind(db, monkeypatch):
    monkeypatch.setenv("MCP_AGENT_BRIDGE_WEBHOOK_URL", "https://hooks.example/bridge")
    sent = []

    class FakeResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout):
        sent.append(json.loads(request.data.decode("utf-8")))
        return FakeResponse()

    monkeypatch.setattr(store.urllib.request, "urlopen", fake_urlopen)
    store.post_task("Review", "epic-mech-adventure", "Review it", kind="review")
    store.claim_task(1, "worker-a")
    store.complete_task(1, "worker-a", summary="ok")
    store.post_task("Code", "example/app", "Do it")
    store.claim_task(2, "worker-a")
    store.complete_task(2, "worker-a", checks_passed=False, error="tests failed")
    assert [payload["kind"] for payload in sent] == ["review", "code"]
