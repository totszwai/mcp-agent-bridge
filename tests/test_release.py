import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from agent_bridge import store


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "bridge.db"
    monkeypatch.setenv("MCP_AGENT_BRIDGE_DB", str(path))
    monkeypatch.delenv("MCP_AGENT_BRIDGE_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("MCP_AGENT_BRIDGE_CLAIM_TIMEOUT_SEC", raising=False)
    return path


def ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).replace(microsecond=0).isoformat()


def backdate(db, task_id, claimed_at, updated_at=None):
    connection = sqlite3.connect(db)
    connection.execute("UPDATE tasks SET claimed_at = ?, updated_at = ? WHERE id = ?",
                       (claimed_at, updated_at or claimed_at or ago(0), task_id))
    connection.commit()
    connection.close()


def test_release_returns_claimed_task_to_pending(db, capsys):
    store.post_task("Stuck", "example/app", "Do it")
    claimed = store.claim_task(1, "worker-a")
    assert claimed["claimed_at"] == claimed["updated_at"]
    capsys.readouterr()

    released = store.release_task(1, "worker-a", reason="worker stopped")
    assert released["id"] == 1
    assert released["status"] == "pending"
    assert released["worker_id"] == ""
    assert released["claimed_at"] is None
    assert released["recipe"] == "Do it"
    assert "[bridge] released #1 worker=worker-a reason=worker stopped" in capsys.readouterr().err

    reclaimed = store.claim_task(1, "worker-b")
    assert reclaimed["status"] == "claimed"
    assert reclaimed["worker_id"] == "worker-b"


def test_release_without_worker_id_is_allowed(db):
    store.post_task("Stuck", "example/app", "Do it")
    store.claim_task(1, "worker-a")
    assert store.release_task(1)["status"] == "pending"


def test_release_by_other_worker_is_rejected(db):
    store.post_task("Owned", "example/app", "Do it")
    store.claim_task(1, "worker-a")
    with pytest.raises(store.BridgeError, match="another worker"):
        store.release_task(1, "worker-b")
    assert store.get_task(1)["status"] == "claimed"


def test_release_non_claimed_is_rejected(db):
    store.post_task("Pending", "example/app", "Do it")
    with pytest.raises(store.BridgeError, match="not claimed"):
        store.release_task(1)
    store.claim_task(1, "worker-a")
    store.complete_task(1, "worker-a", summary="done")
    with pytest.raises(store.BridgeError, match="not claimed"):
        store.release_task(1)
    with pytest.raises(store.BridgeError, match="not found"):
        store.release_task(99)


def test_release_task_tool_is_registered(db):
    from mcp import Client
    import anyio
    from agent_bridge.server import build_server

    async def names():
        async with Client(build_server()) as client:
            return [tool.name for tool in (await client.list_tools()).tools]
    assert "release_task" in anyio.run(names)


def test_stale_claim_is_released_by_timeout(db, monkeypatch, capsys):
    monkeypatch.setenv("MCP_AGENT_BRIDGE_CLAIM_TIMEOUT_SEC", "60")
    store.post_task("Stale", "example/app", "Do it")
    store.post_task("Fresh", "example/app", "Do it")
    store.claim_task(1, "worker-a")
    store.claim_task(2, "worker-b")
    backdate(db, 1, ago(120))
    capsys.readouterr()

    listed = {task["id"]: task for task in store.list_tasks()}
    assert listed[1]["status"] == "pending"
    assert listed[1]["worker_id"] == ""
    assert listed[2]["status"] == "claimed"
    assert store.get_task(1)["claimed_at"] is None
    assert "[bridge] released #1 worker=worker-a reason=claim timeout" in capsys.readouterr().err


def test_pending_count_releases_stale_claims(db, monkeypatch):
    monkeypatch.setenv("MCP_AGENT_BRIDGE_CLAIM_TIMEOUT_SEC", "60")
    store.post_task("Stale", "example/app", "Do it")
    store.claim_task(1, "worker-a")
    backdate(db, 1, ago(120))
    assert store.status_counts()["pending"] == 1


def test_claim_releases_stale_claim_first(db, monkeypatch):
    monkeypatch.setenv("MCP_AGENT_BRIDGE_CLAIM_TIMEOUT_SEC", "60")
    store.post_task("Stale", "example/app", "Do it")
    store.claim_task(1, "worker-a")
    backdate(db, 1, ago(120))
    assert store.claim_task(1, "worker-b")["worker_id"] == "worker-b"


def test_default_timeout_is_two_hours(db):
    store.post_task("Stale", "example/app", "Do it")
    store.post_task("Recent", "example/app", "Do it")
    store.claim_task(1, "worker-a")
    store.claim_task(2, "worker-a")
    backdate(db, 1, ago(7300))
    backdate(db, 2, ago(7000))
    statuses = {task["id"]: task["status"] for task in store.list_tasks()}
    assert statuses == {1: "pending", 2: "claimed"}


@pytest.mark.parametrize("value", ["0", "", "  "])
def test_timeout_disabled(db, monkeypatch, value):
    monkeypatch.setenv("MCP_AGENT_BRIDGE_CLAIM_TIMEOUT_SEC", value)
    store.post_task("Old", "example/app", "Do it")
    store.claim_task(1, "worker-a")
    backdate(db, 1, ago(10 * 24 * 3600))
    assert store.list_tasks()[0]["status"] == "claimed"
    assert store.status_counts()["pending"] == 0


def test_legacy_null_claimed_at_uses_updated_at(db, monkeypatch):
    monkeypatch.setenv("MCP_AGENT_BRIDGE_CLAIM_TIMEOUT_SEC", "60")
    store.post_task("Legacy stale", "example/app", "Do it")
    store.post_task("Legacy fresh", "example/app", "Do it")
    store.claim_task(1, "worker-a")
    store.claim_task(2, "worker-a")
    backdate(db, 1, None, updated_at=ago(3600))
    backdate(db, 2, None, updated_at=ago(10))
    statuses = {task["id"]: task["status"] for task in store.list_tasks()}
    assert statuses == {1: "pending", 2: "claimed"}


def test_old_database_gets_claimed_at_column(db):
    connection = sqlite3.connect(db)
    old_schema = store.SCHEMA.replace("," + chr(10) + "    claimed_at TEXT" + chr(10), chr(10))
    assert "claimed_at" not in old_schema
    connection.executescript(old_schema)
    connection.execute("PRAGMA user_version = 1")
    connection.execute(
        """INSERT INTO tasks (title, repo, recipe, status, worker_id, created_at, updated_at)
           VALUES ('Old', 'example/app', 'Do it', 'claimed', 'worker-a', ?, ?)""",
        (ago(10), ago(10)),
    )
    connection.commit()
    connection.close()

    task = store.get_task(1)
    assert task["status"] == "claimed"
    assert task["claimed_at"] is None
    assert store.release_task(1)["status"] == "pending"
