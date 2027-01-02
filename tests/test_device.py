import hashlib
import json
import socket
import sqlite3
import time
import urllib.error
import urllib.request

import pytest

from agent_bridge import server as server_module
from agent_bridge import store
from agent_bridge.server import build_server
from tests.test_bridge import call

ADMIN_TOKEN = "admin-secret"
DEVICE_TOKEN = "tablet-secret-token"


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "bridge.db"
    monkeypatch.setenv("MCP_AGENT_BRIDGE_DB", str(path))
    monkeypatch.setenv("MCP_AGENT_BRIDGE_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.delenv("MCP_AGENT_BRIDGE_WEBHOOK_URL", raising=False)
    return path


def pairing_summary(device_id="lg-gpad", token=DEVICE_TOKEN, **overrides):
    payload = {
        "device_id": device_id,
        "name": "LG G Pad",
        "token_hash": hashlib.sha256(token.encode()).hexdigest(),
        "capabilities": ["install", "launch", "close"],
    }
    payload.update(overrides)
    return json.dumps(payload)


def pair_device(device_id="lg-gpad", token=DEVICE_TOKEN):
    posted = store.post_task("Pair device", recipe="Pair this device", kind="device-pairing")
    store.claim_task(posted["id"], device_id)
    return store.complete_task(posted["id"], device_id, summary=pairing_summary(device_id, token))


def test_kind_and_target_validation(db):
    mcp = build_server()
    assert "unknown kind" in call(mcp, "post_task", title="x", recipe="y", kind="audit")["error"]
    assert "device_id" in call(mcp, "post_task", title="x", recipe="y", kind="device")["error"]
    assert "device_id" in call(mcp, "post_task", title="x", recipe="y", kind="device", target="Bad Id!")["error"]
    assert "target is only allowed" in call(
        mcp, "post_task", title="x", repo="example/app", recipe="y", target="lg-gpad")["error"]
    assert "repo must be" in call(mcp, "post_task", title="x", recipe="y")["error"]

    device = call(mcp, "post_task", title="Install app", recipe='{"action":"install"}',
                  kind="device", target="lg-gpad")
    assert device == {"id": 1, "status": "pending"}
    task = call(mcp, "get_task", task_id=1)
    assert task["kind"] == "device" and task["target"] == "lg-gpad" and task["repo"] == ""

    pairing = call(mcp, "post_task", title="Pair", recipe="Pair this device", kind="device-pairing")
    task = call(mcp, "get_task", task_id=pairing["id"])
    assert task["target"] == "" and task["repo"] == "" and task["expires_at"] > task["created_at"]


def test_pairing_registers_device(db):
    finished = pair_device()
    assert finished["status"] == "completed"
    devices = store.list_devices()
    assert len(devices) == 1
    assert devices[0]["device_id"] == "lg-gpad"
    assert devices[0]["name"] == "LG G Pad"
    assert devices[0]["capabilities"] == ["install", "launch", "close"]
    assert devices[0]["revoked"] is False
    assert "token_hash" not in devices[0]


@pytest.mark.parametrize("summary", [
    "not json",
    json.dumps({"device_id": "lg-gpad"}),
    pairing_summary(token_hash="XYZ"),
    pairing_summary(device_id="Bad Id"),
    pairing_summary(capabilities="install"),
    pairing_summary(extra="field"),
])
def test_invalid_pairing_payload_registers_nothing(db, summary):
    posted = store.post_task("Pair", recipe="Pair", kind="device-pairing")
    store.claim_task(posted["id"], "lg-gpad")
    with pytest.raises(store.BridgeError):
        store.complete_task(posted["id"], "lg-gpad", summary=summary)
    assert store.list_devices() == []
    assert store.get_task(posted["id"])["status"] == "claimed"


def test_declined_pairing_registers_nothing(db):
    posted = store.post_task("Pair", recipe="Pair", kind="device-pairing")
    store.claim_task(posted["id"], "lg-gpad")
    finished = store.complete_task(posted["id"], "lg-gpad", checks_passed=False, error="user declined")
    assert finished["status"] == "failed"
    assert store.list_devices() == []


def test_repair_replaces_token_and_clears_revocation(db):
    pair_device()
    store.revoke_device("lg-gpad")
    assert store.list_devices()[0]["revoked"] is True
    pair_device(token="new-token")
    device = store.list_devices()[0]
    assert device["revoked"] is False
    assert store.find_device_by_token_hash(hashlib.sha256(b"new-token").hexdigest())["device_id"] == "lg-gpad"
    assert store.find_device_by_token_hash(hashlib.sha256(DEVICE_TOKEN.encode()).hexdigest()) is None


def test_revoke_unknown_device(db):
    with pytest.raises(store.BridgeError, match="not found"):
        store.revoke_device("nope")


def test_expired_pairing_not_listed_or_claimable(db):
    posted = store.post_task("Pair", recipe="Pair", kind="device-pairing")
    connection = sqlite3.connect(db)
    connection.execute("UPDATE tasks SET expires_at = '2000-01-01T00:00:00+00:00' WHERE id = ?", (posted["id"],))
    connection.commit()
    connection.close()

    assert store.list_tasks(status="pending", kind="device-pairing") == []
    with pytest.raises(store.BridgeError, match="expired"):
        store.claim_task(posted["id"], "lg-gpad")
    assert store.status_counts()["pairing_pending"] == 0


def test_status_counts_exclude_device_kinds(db):
    store.post_task("Code", "example/app", "Do it")
    store.post_task("Install", recipe="{}", kind="device", target="lg-gpad")
    store.post_task("Pair", recipe="Pair", kind="device-pairing")
    claimed = store.post_task("Code claimed", "example/app", "Do it")
    store.claim_task(claimed["id"], "worker-a")
    device_claimed = store.post_task("Launch", recipe="{}", kind="device", target="lg-gpad")
    store.claim_task(device_claimed["id"], "lg-gpad")

    assert store.status_counts() == {"pending": 1, "claimed": 1, "stale": 0,
                                      "device_pending": 1, "pairing_pending": 1}


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def http_url(db):
    port = free_port()
    server_module.start_http_server(build_server(), "127.0.0.1", port)
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                break
        except OSError:
            time.sleep(0.05)
    return f"http://127.0.0.1:{port}/mcp"


def rpc(url, tool, args, token=None):
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": tool, "arguments": args}}
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=5) as response:
        body = json.loads(response.read())
    result = body["result"]
    text = result["content"][0]["text"]
    if result["isError"]:
        return {"error": text}
    structured = result.get("structuredContent") or {}
    if "result" in structured:
        return structured["result"]
    return json.loads(text)


def test_http_pairing_then_device_scope(http_url):
    # Admin posts a pairing job and a code task.
    pairing = rpc(http_url, "post_task", {"title": "Pair", "recipe": "Pair", "kind": "device-pairing"}, ADMIN_TOKEN)
    code = rpc(http_url, "post_task", {"title": "Code", "repo": "example/app", "recipe": "Do it"}, ADMIN_TOKEN)

    # Unauthenticated: pairing only.
    listed = rpc(http_url, "list_tasks", {"kind": "device-pairing", "status": "pending"})
    assert [task["id"] for task in listed] == [pairing["id"]]
    assert "not authorized" in rpc(http_url, "list_tasks", {"kind": "code"})["error"]
    assert "not authorized" in rpc(http_url, "post_task", {"title": "x", "recipe": "y"})["error"]
    assert "not authorized" in rpc(http_url, "get_task", {"task_id": code["id"]})["error"]
    assert "not authorized" in rpc(http_url, "claim_task",
                                    {"task_id": code["id"], "worker_id": "lg-gpad"})["error"]
    assert "not authorized" in rpc(http_url, "list_devices", {})["error"]

    claimed = rpc(http_url, "claim_task", {"task_id": pairing["id"], "worker_id": "lg-gpad"})
    assert claimed["status"] == "claimed"
    finished = rpc(http_url, "complete_task",
                   {"task_id": pairing["id"], "worker_id": "lg-gpad", "summary": pairing_summary()})
    assert finished["status"] == "completed"
    assert rpc(http_url, "list_devices", {}, ADMIN_TOKEN)[0]["device_id"] == "lg-gpad"

    # Admin posts device tasks for this device and another.
    mine = rpc(http_url, "post_task", {"title": "Install", "recipe": "{}", "kind": "device",
                                       "target": "lg-gpad"}, ADMIN_TOKEN)
    other = rpc(http_url, "post_task", {"title": "Install", "recipe": "{}", "kind": "device",
                                        "target": "other-device"}, ADMIN_TOKEN)

    # Device token: own tasks only, no posting, no code tasks.
    listed = rpc(http_url, "list_tasks", {"kind": "device", "target": "lg-gpad", "status": "pending"}, DEVICE_TOKEN)
    assert [task["id"] for task in listed] == [mine["id"]]
    assert "not authorized" in rpc(http_url, "list_tasks",
                                    {"kind": "device", "target": "other-device"}, DEVICE_TOKEN)["error"]
    assert "not authorized" in rpc(http_url, "list_tasks", {"kind": "code"}, DEVICE_TOKEN)["error"]
    assert "not authorized" in rpc(http_url, "post_task", {"title": "x", "recipe": "y"}, DEVICE_TOKEN)["error"]
    assert "not authorized" in rpc(http_url, "claim_task",
                                    {"task_id": other["id"], "worker_id": "lg-gpad"}, DEVICE_TOKEN)["error"]
    assert "not authorized" in rpc(http_url, "get_task", {"task_id": mine["id"]}, DEVICE_TOKEN)["error"]

    claimed = rpc(http_url, "claim_task", {"task_id": mine["id"], "worker_id": "lg-gpad"}, DEVICE_TOKEN)
    assert claimed["status"] == "claimed"
    assert rpc(http_url, "get_task", {"task_id": mine["id"]}, DEVICE_TOKEN)["id"] == mine["id"]
    finished = rpc(http_url, "complete_task",
                   {"task_id": mine["id"], "worker_id": "lg-gpad", "summary": "installed"}, DEVICE_TOKEN)
    assert finished["status"] == "completed"

    # Revoked device token falls back to anonymous pairing-only scope.
    rpc(http_url, "revoke_device", {"device_id": "lg-gpad"}, ADMIN_TOKEN)
    assert "not authorized" in rpc(http_url, "list_tasks",
                                    {"kind": "device", "target": "lg-gpad"}, DEVICE_TOKEN)["error"]


def test_http_admin_token_required_for_admin(http_url):
    assert "not authorized" in rpc(http_url, "post_task",
                                    {"title": "x", "repo": "example/app", "recipe": "y"}, "wrong-token")["error"]
    posted = rpc(http_url, "post_task", {"title": "x", "repo": "example/app", "recipe": "y"}, ADMIN_TOKEN)
    assert posted["status"] == "pending"
