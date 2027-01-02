import json
import threading
from pathlib import Path

import anyio
import pytest
from mcp import Client

from agent_bridge import store
from agent_bridge.server import build_server


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "nested" / "bridge.db"
    monkeypatch.setenv("MCP_AGENT_BRIDGE_DB", str(path))
    monkeypatch.delenv("MCP_AGENT_BRIDGE_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("MCP_AGENT_BRIDGE_WEBHOOK_TOKEN", raising=False)
    monkeypatch.delenv("MCP_AGENT_BRIDGE_MAX_PATCH_BYTES", raising=False)
    return path


def call(mcp, tool, **args):
    async def run():
        async with Client(mcp) as client:
            result = await client.call_tool(tool, args)
            texts = [content.text for content in result.content]
            if result.is_error:
                return {"error": " ".join(texts)}
            if result.structured_content is not None and "result" in result.structured_content:
                return result.structured_content["result"]
            return json.loads(texts[0])
    return anyio.run(run)


def test_full_lifecycle(db):
    mcp = build_server()
    posted = call(mcp, "post_task", title="Add login", repo="example/app", recipe="Implement login",
                  base_ref="main", created_by="architect")
    assert posted == {"id": 1, "status": "pending"}
    assert db.is_file()

    listed = call(mcp, "list_tasks")
    assert listed == [{"id": 1, "title": "Add login", "repo": "example/app", "kind": "code", "target": "",
                       "status": "pending", "worker_id": "", "updated_at": listed[0]["updated_at"],
                       "expires_at": None}]
    assert "recipe" not in listed[0]

    claimed = call(mcp, "claim_task", task_id=1, worker_id="worker-a")
    assert claimed["status"] == "claimed"
    assert claimed["worker_id"] == "worker-a"
    assert claimed["recipe"] == "Implement login"

    finished = call(mcp, "complete_task", task_id=1, worker_id="worker-a",
                    patch="diff --git a/login.py b/login.py\n", summary="Added login", checks_passed=True)
    assert finished["status"] == "completed"
    assert finished["patch"].startswith("diff --git")
    assert finished["summary"] == "Added login"
    assert finished["checks_passed"] is True
    assert finished["webhook_status"] == "disabled"

    fetched = call(mcp, "get_task", task_id=1)
    assert fetched["status"] == "completed"
    assert fetched["base_ref"] == "main"
    assert fetched["created_by"] == "architect"


def test_failed_completion_and_cancel(db):
    mcp = build_server()
    call(mcp, "post_task", title="Broken", repo="example/app", recipe="Do it")
    call(mcp, "claim_task", task_id=1, worker_id="worker-a")
    failed = call(mcp, "complete_task", task_id=1, worker_id="worker-a", checks_passed=False, error="tests failed")
    assert failed["status"] == "failed"
    assert failed["error"] == "tests failed"

    call(mcp, "post_task", title="Later", repo="example/app", recipe="Wait")
    canceled = call(mcp, "cancel_task", task_id=2, reason="no longer needed")
    assert canceled["status"] == "canceled"
    assert canceled["cancel_reason"] == "no longer needed"
    again = call(mcp, "cancel_task", task_id=2)
    assert "cannot be canceled" in again["error"]


def test_double_claim_is_rejected(db):
    store.post_task("Race", "example/app", "Claim once")
    results = []

    def claim(worker_id):
        try:
            results.append(store.claim_task(1, worker_id)["worker_id"])
        except store.BridgeError as err:
            results.append(str(err))

    threads = [threading.Thread(target=claim, args=(f"worker-{index}",)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    winners = [result for result in results if not result.startswith("task ")]
    losers = [result for result in results if result.startswith("task ")]
    assert len(winners) == 1
    assert losers == ["task 1 is claimed, not pending"]
    assert store.get_task(1)["worker_id"] == winners[0]


def test_wrong_worker_cannot_complete(db):
    mcp = build_server()
    call(mcp, "post_task", title="Owned", repo="example/app", recipe="Work")
    call(mcp, "claim_task", task_id=1, worker_id="worker-a")
    rejected = call(mcp, "complete_task", task_id=1, worker_id="worker-b", patch="diff")
    assert "another worker" in rejected["error"]
    assert call(mcp, "get_task", task_id=1)["status"] == "claimed"


def test_patch_size_limit(db, monkeypatch):
    monkeypatch.setenv("MCP_AGENT_BRIDGE_MAX_PATCH_BYTES", "8")
    store.post_task("Big", "example/app", "Patch")
    store.claim_task(1, "worker-a")
    with pytest.raises(store.BridgeError, match="limit is 8 bytes"):
        store.complete_task(1, "worker-a", patch="0123456789")
    assert store.get_task(1)["status"] == "claimed"


def test_persistence_across_reopen(db):
    store.post_task("Keep", "example/app", "Survive restart")
    store.claim_task(1, "worker-a")
    store.complete_task(1, "worker-a", patch="diff --git a/a b/a\n", summary="done")
    reopened = store.get_task(1)
    assert reopened["status"] == "completed"
    assert reopened["summary"] == "done"
    assert reopened["recipe"] == "Survive restart"
    assert Path(db).is_file()


def test_validation(db):
    mcp = build_server()
    empty = call(mcp, "post_task", title=" ", repo="example/app", recipe="x")
    assert "title must be a non-empty string" in empty["error"]
    bad_status = call(mcp, "list_tasks", status="nope")
    assert "unknown status" in bad_status["error"]
    missing = call(mcp, "get_task", task_id=99)
    assert "not found" in missing["error"]


class FakeResponse:
    def __init__(self, status=200):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_webhook_delivery_and_failure(db, monkeypatch):
    monkeypatch.setenv("MCP_AGENT_BRIDGE_WEBHOOK_URL", "https://hooks.example/bridge")
    monkeypatch.setenv("MCP_AGENT_BRIDGE_WEBHOOK_TOKEN", "secret-token")
    sent = []

    def fake_urlopen(request, timeout):
        sent.append((request, timeout))
        return FakeResponse(204)

    monkeypatch.setattr(store.urllib.request, "urlopen", fake_urlopen)
    store.post_task("Hook", "example/app", "Notify")
    store.claim_task(1, "worker-a")
    delivered = store.complete_task(1, "worker-a", summary="ok")
    assert delivered["status"] == "completed"
    assert delivered["webhook_status"] == "delivered"
    request, timeout = sent[0]
    assert timeout == 5
    assert request.get_header("Authorization") == "Bearer secret-token"
    payload = json.loads(request.data.decode("utf-8"))
    assert payload["id"] == 1
    assert payload["status"] == "completed"
    assert "patch" not in payload

    def fail_urlopen(request, timeout):
        raise store.urllib.error.URLError("down")

    monkeypatch.setattr(store.urllib.request, "urlopen", fail_urlopen)
    store.post_task("Hook fail", "example/app", "Notify")
    store.claim_task(2, "worker-a")
    failed_hook = store.complete_task(2, "worker-a", summary="still saved")
    assert failed_hook["status"] == "completed"
    assert failed_hook["summary"] == "still saved"
    assert failed_hook["webhook_status"] == "failed"

    monkeypatch.setenv("MCP_AGENT_BRIDGE_WEBHOOK_URL", "file:///tmp/hook")
    store.post_task("Bad url", "example/app", "Notify")
    store.claim_task(3, "worker-a")
    invalid = store.complete_task(3, "worker-a")
    assert invalid["status"] == "completed"
    assert invalid["webhook_status"] == "invalid_url"
