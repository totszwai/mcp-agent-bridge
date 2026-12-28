import json
import urllib.error
import urllib.request

import pytest

from agent_bridge import status, store


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "bridge.db"
    monkeypatch.setenv("MCP_AGENT_BRIDGE_DB", str(path))
    monkeypatch.delenv("MCP_AGENT_BRIDGE_STATUS_PORT", raising=False)
    monkeypatch.delenv("MCP_AGENT_BRIDGE_STATUS_HOST", raising=False)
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
    assert json.loads(body) == {"pending": 0}


def test_root_path_behind_proxy(status_url):
    code, content_type, body = fetch(f"{status_url}/")
    assert code == 200
    assert content_type == "application/json"
    assert json.loads(body) == {"pending": 0}


def test_unknown_path_is_404(status_url):
    code, _, _ = fetch(f"{status_url}/tasks")
    assert code == 404


def test_non_get_is_405(status_url):
    code, _, _ = fetch(f"{status_url}/pending-tasks", method="POST")
    assert code == 405


def test_count_updates_as_tasks_posted_and_claimed(status_url):
    store.post_task("One", "example/app", "Do one")
    store.post_task("Two", "example/app", "Do two")
    assert json.loads(fetch(f"{status_url}/pending-tasks")[2]) == {"pending": 2}

    store.claim_task(1, "worker-a")
    assert json.loads(fetch(f"{status_url}/pending-tasks")[2]) == {"pending": 1}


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
