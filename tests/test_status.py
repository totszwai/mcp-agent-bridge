import json
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from agent_bridge import status, store


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "bridge.db"
    monkeypatch.setenv("MCP_AGENT_BRIDGE_DB", str(path))
    monkeypatch.delenv("MCP_AGENT_BRIDGE_STATUS_PORT", raising=False)
    monkeypatch.delenv("MCP_AGENT_BRIDGE_STATUS_HOST", raising=False)
    monkeypatch.delenv("MCP_AGENT_BRIDGE_CLAIM_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("MCP_AGENT_BRIDGE_STALE_SEC", raising=False)
    return path


@pytest.fixture
def status_url(db):
    server = status.start_status_server("127.0.0.1", 0)
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def fetch(url, method="GET"):
    request = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.headers.get_content_type(), response.read()
    except urllib.error.HTTPError as err:
        return err.code, err.headers.get_content_type(), err.read()


def test_pending_tasks_endpoint(status_url):
    code, content_type, body = fetch(f"{status_url}/pending-tasks")
    assert code == 200
    assert content_type == "application/json"
    assert json.loads(body) == {"pending": 0, "claimed": 0, "stale": 0, "device_pending": 0, "pairing_pending": 0}


def test_root_path_behind_proxy(status_url):
    code, content_type, body = fetch(f"{status_url}/")
    assert code == 200
    assert content_type == "application/json"
    assert json.loads(body) == {"pending": 0, "claimed": 0, "stale": 0, "device_pending": 0, "pairing_pending": 0}


def test_unknown_path_is_404(status_url):
    code, _, _ = fetch(f"{status_url}/tasks")
    assert code == 404


def test_non_get_is_405(status_url):
    code, _, _ = fetch(f"{status_url}/pending-tasks", method="POST")
    assert code == 405


def test_count_updates_as_tasks_posted_and_claimed(status_url):
    store.post_task("One", "example/app", "Do one")
    store.post_task("Two", "example/app", "Do two")
    assert json.loads(fetch(f"{status_url}/pending-tasks")[2]) == {"pending": 2, "claimed": 0, "stale": 0, "device_pending": 0, "pairing_pending": 0}

    store.claim_task(1, "worker-a")
    assert json.loads(fetch(f"{status_url}/pending-tasks")[2]) == {"pending": 1, "claimed": 1, "stale": 0, "device_pending": 0, "pairing_pending": 0}


def test_status_server_off_by_default(db):
    assert status.start_status_server_from_env() is None


def test_status_env_config(db, monkeypatch):
    monkeypatch.setenv("MCP_AGENT_BRIDGE_STATUS_PORT", "39018")
    monkeypatch.setenv("MCP_AGENT_BRIDGE_STATUS_HOST", "0.0.0.0")
    assert status.status_port() == 39018
    assert status.status_host() == "0.0.0.0"


def test_status_port_must_be_valid(db, monkeypatch):
    monkeypatch.setenv("MCP_AGENT_BRIDGE_STATUS_PORT", "not-a-port")
    with pytest.raises(ValueError, match="valid port"):
        status.status_port()
    monkeypatch.setenv("MCP_AGENT_BRIDGE_STATUS_PORT", "70000")
    with pytest.raises(ValueError, match="valid port"):
        status.status_port()


def ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).replace(microsecond=0).isoformat()


def backdate(db, task_id, claimed_at, updated_at=None):
    connection = sqlite3.connect(db)
    connection.execute("UPDATE tasks SET claimed_at = ?, updated_at = ? WHERE id = ?",
                       (claimed_at, updated_at or claimed_at or ago(0), task_id))
    connection.commit()
    connection.close()


def counts(status_url):
    return json.loads(fetch(f"{status_url}/pending-tasks")[2])


def test_fresh_claim_is_claimed_but_not_stale(status_url):
    store.post_task("Fresh", "example/app", "Do it")
    store.claim_task(1, "worker-a")
    assert counts(status_url) == {"pending": 0, "claimed": 1, "stale": 0, "device_pending": 0, "pairing_pending": 0}


def test_backdated_claim_is_stale(status_url, db):
    store.post_task("Old", "example/app", "Do it")
    store.post_task("Fresh", "example/app", "Do it")
    store.claim_task(1, "worker-a")
    store.claim_task(2, "worker-b")
    backdate(db, 1, ago(1000))
    assert counts(status_url) == {"pending": 0, "claimed": 2, "stale": 1, "device_pending": 0, "pairing_pending": 0}
    assert store.get_task(1)["status"] == "claimed"  # the flag never releases


def test_stale_threshold_is_configurable(status_url, db, monkeypatch):
    monkeypatch.setenv("MCP_AGENT_BRIDGE_STALE_SEC", "60")
    store.post_task("Old", "example/app", "Do it")
    store.claim_task(1, "worker-a")
    backdate(db, 1, ago(120))
    assert counts(status_url) == {"pending": 0, "claimed": 1, "stale": 1, "device_pending": 0, "pairing_pending": 0}


@pytest.mark.parametrize("value", ["0", "", "  "])
def test_stale_disabled(status_url, db, monkeypatch, value):
    monkeypatch.setenv("MCP_AGENT_BRIDGE_STALE_SEC", value)
    store.post_task("Old", "example/app", "Do it")
    store.claim_task(1, "worker-a")
    backdate(db, 1, ago(3600))
    assert counts(status_url) == {"pending": 0, "claimed": 1, "stale": 0, "device_pending": 0, "pairing_pending": 0}


def test_legacy_null_claimed_at_uses_updated_at(status_url, db):
    store.post_task("Legacy old", "example/app", "Do it")
    store.post_task("Legacy fresh", "example/app", "Do it")
    store.claim_task(1, "worker-a")
    store.claim_task(2, "worker-a")
    backdate(db, 1, None, updated_at=ago(1800))
    backdate(db, 2, None, updated_at=ago(10))
    assert counts(status_url) == {"pending": 0, "claimed": 2, "stale": 1, "device_pending": 0, "pairing_pending": 0}


def test_claim_past_timeout_counts_as_pending_not_stale(status_url, db):
    store.post_task("Timed out", "example/app", "Do it")
    store.claim_task(1, "worker-a")
    backdate(db, 1, ago(7300))
    assert counts(status_url) == {"pending": 1, "claimed": 0, "stale": 0, "device_pending": 0, "pairing_pending": 0}


def test_stale_response_exposes_counts_only(status_url, db):
    store.post_task("Secret title", "private/repo", "Secret recipe")
    store.claim_task(1, "worker-secret")
    backdate(db, 1, ago(1000))
    code, content_type, body = fetch(f"{status_url}/")
    assert code == 200
    assert content_type == "application/json"
    assert json.loads(body) == {"pending": 0, "claimed": 1, "stale": 1, "device_pending": 0, "pairing_pending": 0}
    for secret in (b"Secret", b"private/repo", b"worker-secret"):
        assert secret not in body
