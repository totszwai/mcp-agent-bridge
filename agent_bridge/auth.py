"""Caller scopes for device access.

Three principals:
- admin: the configured admin bearer token (full access, as before), or a
  stdio/in-process caller. Stdio is trusted local transport: whoever spawned
  the server (for example mcpserve, which already authenticated the HTTP
  caller) is the admin boundary, so no header means admin.
- device: a bearer token whose sha256 matches a paired, non-revoked device.
  Scoped to that device's own kind=device tasks.
- anonymous: no or unknown bearer token over HTTP. May only work
  device-pairing jobs, which is how an unpaired device pairs.
"""

import hashlib
import hmac
import os
from dataclasses import dataclass

from . import store


@dataclass(frozen=True)
class Principal:
    role: str  # "admin", "device" or "anonymous"
    device_id: str = ""


ADMIN = Principal("admin")
ANONYMOUS = Principal("anonymous")


def admin_token() -> str:
    return os.environ.get("MCP_AGENT_BRIDGE_ADMIN_TOKEN", "").strip()


def bearer_token(headers) -> str:
    if not headers:
        return ""
    value = headers.get("authorization", "") or ""
    scheme, _, token = value.partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def resolve_principal(headers) -> Principal:
    """Map request headers to a principal. headers=None means stdio/in-process."""
    if headers is None:
        return ADMIN
    token = bearer_token(headers)
    if not token:
        return ANONYMOUS
    configured = admin_token()
    if configured and hmac.compare_digest(token, configured):
        return ADMIN
    device = store.find_device_by_token_hash(hashlib.sha256(token.encode("utf-8")).hexdigest())
    if device is None:
        return ANONYMOUS
    store.touch_device(device["device_id"])
    return Principal("device", device["device_id"])


def deny() -> None:
    raise store.BridgeError("not authorized for this operation")


def load_task_or_deny(task_id) -> dict:
    try:
        return store.get_task(task_id)
    except store.BridgeError:
        deny()


def authorize(principal: Principal, tool: str, args: dict) -> None:
    """Raise BridgeError unless principal may call tool with these arguments."""
    if principal.role == "admin":
        return
    if principal.role == "device":
        authorize_device(principal.device_id, tool, args)
        return
    authorize_anonymous(tool, args)


def authorize_device(device_id: str, tool: str, args: dict) -> None:
    if tool == "list_tasks":
        if args.get("kind") == "device" and args.get("target") == device_id:
            return
        deny()
    if tool in ("claim_task", "get_task", "complete_task"):
        task = load_task_or_deny(args.get("task_id"))
        own = task["kind"] == "device" and task["target"] == device_id
        if tool == "claim_task" and own and args.get("worker_id") == device_id:
            return
        if tool == "get_task" and own and task["worker_id"] == device_id:
            return
        if tool == "complete_task" and own and task["worker_id"] == device_id \
                and args.get("worker_id") == device_id:
            return
        deny()
    deny()


def authorize_anonymous(tool: str, args: dict) -> None:
    if tool == "list_tasks":
        if args.get("kind") == "device-pairing" and args.get("status") == "pending":
            return
        deny()
    if tool in ("claim_task", "get_task", "complete_task"):
        task = load_task_or_deny(args.get("task_id"))
        if task["kind"] != "device-pairing":
            deny()
        # A claimed pairing job is invisible anonymously: its worker_id must
        # not leak to someone who could complete the pairing as the claimer.
        # Completion itself is guarded by the per-claim secret in the store.
        if tool == "get_task" and task["status"] != "pending":
            deny()
        return
    deny()
