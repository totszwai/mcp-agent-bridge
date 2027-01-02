"""MCP tools for the agent task bridge."""

import functools
import os
import sys
import threading

import anyio
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from . import auth, store

SERVER_NAME = "agent-bridge"
DEFAULT_HTTP_HOST = "127.0.0.1"


def build_server() -> MCPServer:
    store.connect().close()  # create the database and migrate before the first tool call
    mcp = MCPServer(SERVER_NAME)

    @mcp.tool()
    def post_task(ctx: Context, title: str, repo: str = "", recipe: str = "", base_ref: str = "",
                  created_by: str = "", kind: str = "code", target: str = "",
                  pairing_code: str = "") -> dict:
        """Create a pending task. title and recipe are required. Returns {"id", "status"}.
        kind is "code" (default), "review", "device" or "device-pairing".
        For kind="review", repo is the story name (for example "epic-mech-adventure") and recipe is the
        review brief: state the scope (book, chapter or scene ids) and what to check (for example
        continuity, pacing, character voice, reading level).
        For kind="device", target is the paired device id that must run the task and repo may be empty;
        recipe is the device command (for example a JSON action). target is rejected for other kinds.
        kind="device-pairing" needs no target or repo: pairing creates the device identity. The job
        expires 5 minutes after creation and requires pairing_code (4-12 alphanumeric characters,
        6 digits recommended): give the code to the device user out-of-band to type on the device.
        Only a salted hash is stored; the code is never returned and must not be put in recipe.
        pairing_code is rejected for other kinds. Admin only."""
        return call_store(ctx, "post_task", {}, store.post_task,
                          title, repo, recipe, base_ref, created_by, kind, target, pairing_code)

    @mcp.tool()
    def list_tasks(ctx: Context, status: str = "", limit: int = 20, kind: str = "", target: str = "") -> list[dict]:
        """List tasks, newest first. status filters by pending, claimed, completed, failed or canceled;
        kind filters by code, review, device or device-pairing; target filters by device id.
        Each item is {id, title, repo, kind, target, status, worker_id, updated_at, expires_at}.
        Expired device-pairing jobs are never listed as pending. limit is 1 to 100.
        A device token may only list kind=device with its own target; unauthenticated callers may
        only list pending device-pairing jobs."""
        return call_store(ctx, "list_tasks", {"status": status, "kind": kind, "target": target},
                          store.list_tasks, status, limit, kind, target)

    @mcp.tool()
    def get_task(ctx: Context, task_id: int) -> dict:
        """Return the full task, including recipe, kind, target, patch, summary, checks_passed, error,
        expiry and timestamps."""
        return call_store(ctx, "get_task", {"task_id": task_id}, store.get_task, task_id)

    @mcp.tool()
    def claim_task(ctx: Context, task_id: int, worker_id: str) -> dict:
        """Claim a pending task for worker_id. Fails if the task is not pending, so only one worker can claim it.
        Device-pairing jobs also fail once expired; claiming one returns a one-time claim_secret
        (only in this response) that complete_task must present. A device must claim its own
        kind=device tasks with worker_id equal to its device id.
        If the worker hits an unresolvable error, blocker, or refusal while working on a claimed task, it should stop
        immediately and report it via complete_task with checks_passed=False and error set, instead of leaving the task claimed.
        For kind="review": do not clone anything or run any code. Read the story named in repo only through the storyboard
        MCP tools (list_outline, get_entity with include_body, search, get_changes or list_unreviewed). Leave feedback with
        add_note anchored to the scene or chapter ids, using author="muse". Never edit prose or fields."""
        return call_store(ctx, "claim_task", {"task_id": task_id, "worker_id": worker_id},
                          store.claim_task, task_id, worker_id)

    @mcp.tool()
    def complete_task(ctx: Context, task_id: int, worker_id: str, patch: str = "", summary: str = "",
                      checks_passed: bool = True, error: str = "", claim_secret: str = "") -> dict:
        """Finish a claimed task. worker_id must be the worker that claimed it. Stores the git patch and summary.
        The task becomes failed when error is non-empty or checks_passed is false, otherwise completed.
        Returns the task plus webhook_status (disabled, delivered, invalid_url, or failed).
        On any unresolvable error, blocker, or refusal, stop immediately and call complete_task with checks_passed=False
        and the exact reason in error, rather than retrying or abandoning the task in claimed state.
        For kind="review", leave patch empty and put a concise review summary in summary: overall verdict,
        top issues by severity, and the note ids created. On failure, report through complete_task with an error, as above.
        For kind="device-pairing", claim_secret from the claim response is required and completion
        is rejected after the job's expiry plus 120 seconds. A successful completion registers a
        NEW device (an existing device_id is rejected; an admin deletes it first to re-pair):
        summary must be JSON {"device_id": "...", "name": "...",
        "token_hash": "<sha256 hex of the device token>", "capabilities": ["install", ...],
        "pairing_code": "<code the user typed>"}. A wrong code or invalid payload rejects the
        completion and registers nothing; completing with error set (user declined) also registers
        nothing. The typed code is scrubbed from the stored summary."""
        return call_store(ctx, "complete_task", {"task_id": task_id, "worker_id": worker_id},
                          store.complete_task, task_id, worker_id, patch, summary,
                          checks_passed, error, claim_secret)

    @mcp.tool()
    def release_task(ctx: Context, task_id: int, worker_id: str = "", reason: str = "") -> dict:
        """Hand a claimed task back to pending with the same id, clearing worker_id and claimed_at.
        Only claimed tasks can be released; if worker_id is given it must be the worker that claimed it.
        Workers that give up on a task they can't finish should prefer complete_task with error;
        release_task is for handing a task back untouched so another attempt can claim it.
        When the status endpoint reports stale > 0, check your claimed tasks and release any you are no longer working on.
        Admin only."""
        return call_store(ctx, "release_task", {}, store.release_task, task_id, worker_id, reason)

    @mcp.tool()
    def cancel_task(ctx: Context, task_id: int, reason: str = "") -> dict:
        """Cancel a pending or claimed task. Admin only."""
        return call_store(ctx, "cancel_task", {}, store.cancel_task, task_id, reason)

    @mcp.tool()
    def list_devices(ctx: Context) -> list[dict]:
        """List paired devices: {device_id, name, capabilities, paired_at, last_seen_at, revoked}.
        Token hashes are never exposed. Admin only."""
        return call_store(ctx, "list_devices", {}, store.list_devices)

    @mcp.tool()
    def revoke_device(ctx: Context, device_id: str) -> dict:
        """Revoke a paired device; its token stops working immediately and pairing cannot
        un-revoke it. Admin only."""
        return call_store(ctx, "revoke_device", {}, store.revoke_device, device_id)

    @mcp.tool()
    def delete_device(ctx: Context, device_id: str) -> dict:
        """Delete a paired device record entirely. This is the re-pair path: pairing only creates
        new devices, so delete the old record before pairing the same device_id again. Admin only."""
        return call_store(ctx, "delete_device", {}, store.delete_device, device_id)

    return mcp


def call_store(ctx: Context, tool: str, auth_args: dict, operation, *args):
    try:
        auth.authorize(auth.resolve_principal(ctx.headers), tool, auth_args)
        return operation(*args)
    except store.BridgeError as err:
        raise ToolError(str(err)) from err


def http_port() -> int | None:
    configured = os.environ.get("MCP_AGENT_BRIDGE_HTTP_PORT", "").strip()
    if not configured:
        return None
    try:
        port = int(configured)
    except ValueError as err:
        raise ValueError("MCP_AGENT_BRIDGE_HTTP_PORT must be a valid port (1-65535)") from err
    if not 1 <= port <= 65535:
        raise ValueError("MCP_AGENT_BRIDGE_HTTP_PORT must be a valid port (1-65535)")
    return port


def http_host() -> str:
    return os.environ.get("MCP_AGENT_BRIDGE_HTTP_HOST", "").strip() or DEFAULT_HTTP_HOST


def start_http_server(mcp: MCPServer, host: str, port: int) -> threading.Thread:
    """Serve streamable HTTP at /mcp in a thread, alongside stdio.

    This is the device-facing transport: bearer tokens are checked per request
    (see auth.py), the handshake and tools/list stay open so an unpaired device
    can pair, and enforcement happens at tools/call. Stateless with JSON
    responses keeps the client trivial. DNS-rebinding protection is off because
    devices address the bridge by LAN IP/hostname; the bearer scope is the guard.
    """
    if not auth.admin_token():
        print("[bridge] MCP_AGENT_BRIDGE_ADMIN_TOKEN unset: HTTP admin access disabled, "
              "pairing and device tokens only", file=sys.stderr, flush=True)

    def serve() -> None:
        anyio.run(functools.partial(
            mcp.run_streamable_http_async, host=host, port=port, json_response=True,
            stateless_http=True,
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False)))

    thread = threading.Thread(target=serve, name="bridge-http", daemon=True)
    thread.start()
    return thread


def start_http_server_from_env(mcp: MCPServer) -> threading.Thread | None:
    port = http_port()
    if port is None:
        return None
    return start_http_server(mcp, http_host(), port)
