"""SQLite task queue: post, claim, complete and cancel tasks."""

import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import sqlite3
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

STATUSES = ("pending", "claimed", "completed", "failed", "canceled")
KINDS = ("code", "review", "device", "device-pairing")
DEVICE_KINDS = ("device", "device-pairing")
PAIRING_TTL_SECONDS = 300
PAIRING_COMPLETION_GRACE_SECONDS = 120
PAIRING_CODE_MAX_ATTEMPTS = 5
PAIRING_CODE_PATTERN = re.compile(r"[A-Za-z0-9]{4,12}")
SECRET_TASK_FIELDS = ("pairing_code_hash", "claim_secret_hash")
DEVICE_ID_PATTERN = re.compile(r"[a-z0-9-]{1,64}")
TOKEN_HASH_PATTERN = re.compile(r"[0-9a-f]{64}")
DEFAULT_MAX_PATCH_BYTES = 2 * 1024 * 1024
DEFAULT_CLAIM_TIMEOUT_SEC = 7200
DEFAULT_STALE_SEC = 900
MAX_LIST_LIMIT = 100
WEBHOOK_TIMEOUT_SECONDS = 5
SUMMARY_COLUMNS = "id, title, repo, kind, target, status, worker_id, updated_at, expires_at"

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    repo TEXT NOT NULL,
    recipe TEXT NOT NULL,
    base_ref TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'code',
    target TEXT NOT NULL DEFAULT '',
    expires_at TEXT,
    pairing_code_hash TEXT,
    claim_secret_hash TEXT,
    pairing_code_attempts INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    worker_id TEXT NOT NULL DEFAULT '',
    patch TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    checks_passed INTEGER,
    error TEXT NOT NULL DEFAULT '',
    cancel_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    claimed_at TEXT
);
"""


class BridgeError(Exception):
    """A rejected task operation, safe to show to the caller."""


MAX_LOG_FIELD_CHARS = 120


def log_field(value: object) -> str:
    """Make a value safe for one log line: drop control characters and truncate."""
    text = " ".join("".join(char if char.isprintable() else " " for char in str(value)).split())
    if len(text) > MAX_LOG_FIELD_CHARS:
        return text[:MAX_LOG_FIELD_CHARS - 3] + "..."
    return text


def log_event(event: str, task: dict, **fields: object) -> None:
    """Write one lifecycle line to stderr (stdout carries MCP JSON-RPC). Never raises."""
    parts = [f"[bridge] {event} #{task['id']}"]
    parts += [f"{name}={log_field(value)}" for name, value in fields.items()]
    try:
        print(" ".join(parts), file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def default_db_path() -> Path:
    return Path.home() / ".local" / "share" / "mcp-agent-bridge" / "bridge.db"


def db_path() -> Path:
    configured = os.environ.get("MCP_AGENT_BRIDGE_DB", "").strip()
    return Path(configured).expanduser() if configured else default_db_path()


def max_patch_bytes() -> int:
    configured = os.environ.get("MCP_AGENT_BRIDGE_MAX_PATCH_BYTES", "").strip()
    if not configured:
        return DEFAULT_MAX_PATCH_BYTES
    try:
        limit = int(configured)
    except ValueError as err:
        raise BridgeError("MCP_AGENT_BRIDGE_MAX_PATCH_BYTES must be a positive integer") from err
    if limit < 1:
        raise BridgeError("MCP_AGENT_BRIDGE_MAX_PATCH_BYTES must be a positive integer")
    return limit


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def require_text(label: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BridgeError(f"{label} must be a non-empty string")
    return value.strip()


def optional_text(label: str, value: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise BridgeError(f"{label} must be a string")
    return value


def require_task_id(task_id: int) -> int:
    if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id < 1:
        raise BridgeError("task_id must be a positive integer")
    return task_id


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = path or db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA busy_timeout=5000")
    migrate(connection)
    return connection


def add_column(connection: sqlite3.Connection, name: str, definition: str) -> None:
    """Add a tasks column if it is missing; tolerates another process adding it first."""
    columns = {row[1] for row in connection.execute("PRAGMA table_info(tasks)")}
    if name in columns:
        return
    try:
        connection.execute(f"ALTER TABLE tasks ADD COLUMN {name} {definition}")
    except sqlite3.OperationalError as err:
        if "duplicate column" not in str(err):
            raise


DEVICES_SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    device_id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    token_hash TEXT NOT NULL,
    capabilities TEXT NOT NULL DEFAULT '[]',
    paired_at TEXT NOT NULL,
    last_seen_at TEXT,
    revoked INTEGER NOT NULL DEFAULT 0
);
"""


def migrate(connection: sqlite3.Connection) -> None:
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version >= 6:
        return
    if version < 1:
        connection.executescript(SCHEMA)
    add_column(connection, "claimed_at", "TEXT")
    add_column(connection, "kind", "TEXT NOT NULL DEFAULT 'code'")
    add_column(connection, "target", "TEXT NOT NULL DEFAULT ''")
    add_column(connection, "expires_at", "TEXT")
    add_column(connection, "pairing_code_hash", "TEXT")
    add_column(connection, "claim_secret_hash", "TEXT")
    add_column(connection, "pairing_code_attempts", "INTEGER NOT NULL DEFAULT 0")
    connection.executescript(DEVICES_SCHEMA)
    connection.execute("PRAGMA user_version = 6")
    connection.commit()


@contextmanager
def open_db(path: Path | None = None):
    connection = connect(path)
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def row_to_task(row: sqlite3.Row) -> dict:
    task = dict(row)
    if task["checks_passed"] is not None:
        task["checks_passed"] = bool(task["checks_passed"])
    for field in SECRET_TASK_FIELDS:
        task.pop(field, None)
    return task


def load_task(connection: sqlite3.Connection, task_id: int) -> dict:
    row = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise BridgeError(f"task {task_id} not found")
    return row_to_task(row)


def load_task_internal(connection: sqlite3.Connection, task_id: int) -> dict:
    """Full row including secret hashes; never return this to a caller."""
    row = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise BridgeError(f"task {task_id} not found")
    task = dict(row)
    if task["checks_passed"] is not None:
        task["checks_passed"] = bool(task["checks_passed"])
    return task


def require_kind(kind: str) -> str:
    kind = optional_text("kind", kind).strip() or "code"
    if kind not in KINDS:
        raise BridgeError(f"unknown kind {kind!r}; choose one of {', '.join(KINDS)}")
    return kind


def require_device_id(device_id: str) -> str:
    device_id = optional_text("device_id", device_id).strip()
    if not DEVICE_ID_PATTERN.fullmatch(device_id):
        raise BridgeError("device_id must be 1-64 characters of [a-z0-9-]")
    return device_id


def hash_secret(salt: str, secret: str) -> str:
    return hashlib.sha256(f"{salt}:{secret}".encode("utf-8")).hexdigest()


def require_pairing_code(pairing_code: str) -> str:
    pairing_code = optional_text("pairing_code", pairing_code).strip()
    if not PAIRING_CODE_PATTERN.fullmatch(pairing_code):
        raise BridgeError("pairing_code must be 4-12 alphanumeric characters (6 digits recommended)")
    return pairing_code


def post_task(title: str, repo: str = "", recipe: str = "", base_ref: str = "", created_by: str = "",
              kind: str = "code", target: str = "", pairing_code: str = "") -> dict:
    title = require_text("title", title)
    recipe = require_text("recipe", recipe)
    base_ref = optional_text("base_ref", base_ref).strip()
    created_by = optional_text("created_by", created_by).strip()
    kind = require_kind(kind)
    target = optional_text("target", target).strip()
    if kind == "device":
        target = require_device_id(target)
    elif target:
        raise BridgeError("target is only allowed for kind=device")
    repo = optional_text("repo", repo).strip()
    if kind not in DEVICE_KINDS:
        repo = require_text("repo", repo)
    pairing_code = optional_text("pairing_code", pairing_code).strip()
    pairing_code_hash = None
    if kind == "device-pairing":
        pairing_code = require_pairing_code(pairing_code)
        salt = secrets.token_hex(16)
        pairing_code_hash = f"{salt}${hash_secret(salt, pairing_code)}"
    elif pairing_code:
        raise BridgeError("pairing_code is only allowed for kind=device-pairing")
    timestamp = now_iso()
    expires_at = None
    if kind == "device-pairing":
        expires_at = (datetime.now(timezone.utc) + timedelta(seconds=PAIRING_TTL_SECONDS)) \
            .replace(microsecond=0).isoformat()
    with open_db() as connection:
        cursor = connection.execute(
            """INSERT INTO tasks (title, repo, recipe, base_ref, created_by, kind, target, expires_at,
                                  pairing_code_hash, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
            (title, repo, recipe, base_ref, created_by, kind, target, expires_at,
             pairing_code_hash, timestamp, timestamp),
        )
        task_id = cursor.lastrowid
    log_event("queued", {"id": task_id}, repo=repo, kind=kind, target=target, by=created_by, title=title)
    return {"id": task_id, "status": "pending"}


def env_seconds(name: str, default: int) -> int:
    """Read a non-negative seconds setting; unset uses default, empty means 0."""
    configured = os.environ.get(name)
    if configured is None:
        return default
    configured = configured.strip()
    if not configured:
        return 0
    try:
        seconds = int(configured)
    except ValueError as err:
        raise BridgeError(f"{name} must be a non-negative integer") from err
    if seconds < 0:
        raise BridgeError(f"{name} must be a non-negative integer")
    return seconds


def claim_timeout_seconds() -> int:
    return env_seconds("MCP_AGENT_BRIDGE_CLAIM_TIMEOUT_SEC", DEFAULT_CLAIM_TIMEOUT_SEC)


def stale_seconds() -> int:
    return env_seconds("MCP_AGENT_BRIDGE_STALE_SEC", DEFAULT_STALE_SEC)


def age_cutoff(seconds: int) -> str:
    """ISO timestamp seconds ago, comparable with the stored claimed_at/updated_at values."""
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).replace(microsecond=0).isoformat()


def release_stale_claims(connection: sqlite3.Connection) -> None:
    """Put claimed tasks older than the claim timeout back to pending."""
    timeout = claim_timeout_seconds()
    if timeout <= 0:
        return
    cutoff = age_cutoff(timeout)
    stale = connection.execute(
        """SELECT id, worker_id FROM tasks
           WHERE status = 'claimed' AND kind != 'device-pairing'
             AND COALESCE(claimed_at, updated_at) < ?""",
        (cutoff,),
    ).fetchall()
    timestamp = now_iso()
    for row in stale:
        cursor = connection.execute(
            """UPDATE tasks SET status = 'pending', worker_id = '', claimed_at = NULL, updated_at = ?
               WHERE id = ? AND status = 'claimed' AND COALESCE(claimed_at, updated_at) < ?""",
            (timestamp, row["id"], cutoff),
        )
        if cursor.rowcount == 1:
            log_event("released", {"id": row["id"]}, worker=row["worker_id"], reason="claim timeout")


def list_tasks(status: str = "", limit: int = 20, kind: str = "", target: str = "") -> list[dict]:
    status = optional_text("status", status).strip()
    if status and status not in STATUSES:
        raise BridgeError(f"unknown status {status!r}; choose one of {', '.join(STATUSES)}")
    kind = optional_text("kind", kind).strip()
    if kind and kind not in KINDS:
        raise BridgeError(f"unknown kind {kind!r}; choose one of {', '.join(KINDS)}")
    target = optional_text("target", target).strip()
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise BridgeError("limit must be a positive integer")
    limit = min(limit, MAX_LIST_LIMIT)
    query = f"SELECT {SUMMARY_COLUMNS} FROM tasks"
    filters = [(column, value) for column, value in (("status", status), ("kind", kind), ("target", target)) if value]
    clauses = [f"{column} = ?" for column, _ in filters]
    params = [value for _, value in filters]
    # An expired pairing job is dead: never offer it as pending work.
    clauses.append("NOT (kind = 'device-pairing' AND status = 'pending' AND expires_at <= ?)")
    params.append(now_iso())
    query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY id DESC LIMIT ?"
    with open_db() as connection:
        release_stale_claims(connection)
        rows = connection.execute(query, (*params, limit)).fetchall()
    return [dict(row) for row in rows]


def status_counts() -> dict:
    """Counts for the status endpoint: pending, claimed, and claimed tasks older than the stale threshold.

    The stale count is a flag only; it never releases anything.
    """
    with open_db() as connection:
        release_stale_claims(connection)
        # pending/claimed/stale cover code+review only, so device work never wakes a coding worker.
        counts = {
            status: connection.execute(
                "SELECT COUNT(*) FROM tasks WHERE status = ? AND kind NOT IN ('device', 'device-pairing')",
                (status,)).fetchone()[0]
            for status in ("pending", "claimed")
        }
        stale_after = stale_seconds()
        counts["stale"] = 0
        if stale_after > 0:
            counts["stale"] = connection.execute(
                """SELECT COUNT(*) FROM tasks WHERE status = 'claimed'
                     AND kind NOT IN ('device', 'device-pairing')
                     AND COALESCE(claimed_at, updated_at) < ?""",
                (age_cutoff(stale_after),),
            ).fetchone()[0]
        counts["device_pending"] = connection.execute(
            "SELECT COUNT(*) FROM tasks WHERE status = 'pending' AND kind = 'device'").fetchone()[0]
        counts["pairing_pending"] = connection.execute(
            """SELECT COUNT(*) FROM tasks WHERE status = 'pending' AND kind = 'device-pairing'
                 AND expires_at > ?""", (now_iso(),)).fetchone()[0]
    return counts


def get_task(task_id: int) -> dict:
    task_id = require_task_id(task_id)
    with open_db() as connection:
        return load_task(connection, task_id)


def claim_task(task_id: int, worker_id: str) -> dict:
    task_id = require_task_id(task_id)
    worker_id = require_text("worker_id", worker_id)
    timestamp = now_iso()
    claim_secret = secrets.token_hex(16)
    with open_db() as connection:
        release_stale_claims(connection)
        cursor = connection.execute(
            """UPDATE tasks SET status = 'claimed', worker_id = ?, updated_at = ?, claimed_at = ?,
                   claim_secret_hash = CASE WHEN kind = 'device-pairing' THEN ? ELSE claim_secret_hash END
               WHERE id = ? AND status = 'pending'
                 AND NOT (kind = 'device-pairing' AND expires_at <= ?)""",
            (worker_id, timestamp, timestamp, hash_secret(str(task_id), claim_secret),
             task_id, timestamp),
        )
        if cursor.rowcount != 1:
            task = load_task(connection, task_id)
            if task["kind"] == "device-pairing" and task["status"] == "pending":
                raise BridgeError(f"task {task_id} is an expired device-pairing job")
            raise BridgeError(f"task {task_id} is {task['status']}, not pending")
        task = load_task(connection, task_id)
    log_event("claimed", task, worker=worker_id, repo=task["repo"], title=task["title"])
    if task["kind"] == "device-pairing":
        # Only the claimer ever sees this; completion must present it.
        task["claim_secret"] = claim_secret
    return task


def release_task(task_id: int, worker_id: str = "", reason: str = "") -> dict:
    """Hand a claimed task back to pending, untouched, so another attempt can claim it.

    Workers that give up on a task they can't finish should prefer complete_task with error;
    release_task is for handing a task back untouched so another attempt can claim it.
    """
    task_id = require_task_id(task_id)
    worker_id = optional_text("worker_id", worker_id).strip()
    reason = optional_text("reason", reason)
    timestamp = now_iso()
    with open_db() as connection:
        task = load_task(connection, task_id)
        if task["status"] != "claimed":
            raise BridgeError(f"task {task_id} is {task['status']}, not claimed")
        if worker_id and worker_id != task["worker_id"]:
            raise BridgeError(f"task {task_id} is claimed by another worker")
        claimer = task["worker_id"]
        cursor = connection.execute(
            """UPDATE tasks SET status = 'pending', worker_id = '', claimed_at = NULL,
                   claim_secret_hash = NULL, updated_at = ?
               WHERE id = ? AND status = 'claimed' AND worker_id = ?""",
            (timestamp, task_id, claimer),
        )
        if cursor.rowcount != 1:
            raise BridgeError(f"task {task_id} is no longer claimed")
        task = load_task(connection, task_id)
    log_event("released", task, worker=claimer, reason=reason)
    return task


def check_patch_size(patch: str) -> str:
    patch = optional_text("patch", patch)
    size = len(patch.encode("utf-8"))
    limit = max_patch_bytes()
    if size > limit:
        raise BridgeError(f"patch is {size} bytes; limit is {limit} bytes")
    return patch


def completion_status(checks_passed: bool, error: str) -> str:
    if error or not checks_passed:
        return "failed"
    return "completed"


def complete_task(task_id: int, worker_id: str, patch: str = "", summary: str = "",
                  checks_passed: bool = True, error: str = "", claim_secret: str = "") -> dict:
    task_id = require_task_id(task_id)
    worker_id = require_text("worker_id", worker_id)
    patch = check_patch_size(patch)
    summary = optional_text("summary", summary)
    error = optional_text("error", error)
    claim_secret = optional_text("claim_secret", claim_secret).strip()
    if not isinstance(checks_passed, bool):
        raise BridgeError("checks_passed must be a boolean")
    status = completion_status(checks_passed, error.strip())
    timestamp = now_iso()
    with open_db() as connection:
        task = load_task_internal(connection, task_id)
        if task["kind"] == "device-pairing":
            # Any failure below rejects the completion and registers nothing.
            # The one exception is a wrong pairing code: its attempt count
            # (and, at the limit, the failed job) is committed before raising,
            # or the code could be brute-forced inside the expiry window.
            if task["status"] != "claimed":
                raise BridgeError(f"task {task_id} is {task['status']}, not claimed")
            check_pairing_completion(task, claim_secret)
            if status == "completed":
                device = parse_pairing_summary(summary)
                if not pairing_code_matches(task, device.pop("pairing_code")):
                    reject_wrong_pairing_code(connection, task, worker_id, timestamp)
                register_device(connection, device, timestamp)
                # The typed code must not sit in task history.
                summary = json.dumps(device)
        cursor = connection.execute(
            """UPDATE tasks SET status = ?, patch = ?, summary = ?, checks_passed = ?, error = ?, updated_at = ?
               WHERE id = ? AND status = 'claimed' AND worker_id = ?""",
            (status, patch, summary, int(checks_passed), error, timestamp, task_id, worker_id),
        )
        if cursor.rowcount != 1:
            reject_completion(connection, task_id, worker_id)
        task = load_task(connection, task_id)
    task["webhook_status"] = deliver_webhook(task)
    if task["status"] == "failed":
        log_event("failed", task, worker=worker_id, repo=task["repo"],
                  error=task["error"] or "checks_passed=false", webhook=task["webhook_status"])
    else:
        log_event("completed", task, worker=worker_id, repo=task["repo"],
                  checks_passed=str(task["checks_passed"]).lower(), webhook=task["webhook_status"])
    return task


def reject_completion(connection: sqlite3.Connection, task_id: int, worker_id: str) -> None:
    task = load_task(connection, task_id)
    if task["status"] != "claimed":
        raise BridgeError(f"task {task_id} is {task['status']}, not claimed")
    raise BridgeError(f"task {task_id} is claimed by another worker")


def check_pairing_completion(task: dict, claim_secret: str) -> None:
    """Pairing completions need the per-claim secret and must land before expiry + grace."""
    expires_at = task["expires_at"]
    deadline = datetime.fromisoformat(expires_at) + timedelta(seconds=PAIRING_COMPLETION_GRACE_SECONDS) \
        if expires_at else None
    if deadline is None or datetime.now(timezone.utc) > deadline:
        raise BridgeError(f"task {task['id']} is an expired device-pairing job")
    expected = task["claim_secret_hash"] or ""
    presented = hash_secret(str(task["id"]), claim_secret) if claim_secret else ""
    if not expected or not hmac.compare_digest(presented, expected):
        raise BridgeError("claim_secret does not match this pairing claim")


def pairing_code_matches(task: dict, pairing_code: str) -> bool:
    stored = task["pairing_code_hash"] or ""
    salt, _, expected = stored.partition("$")
    return bool(expected) and hmac.compare_digest(hash_secret(salt, pairing_code), expected)


def reject_wrong_pairing_code(connection: sqlite3.Connection, task: dict,
                              worker_id: str, timestamp: str) -> None:
    """Count a wrong pairing code, then raise. Only reached after the claim
    secret matched, so a caller without the secret cannot burn attempts.
    Commits before raising: open_db would otherwise roll the count back."""
    cursor = connection.execute(
        """UPDATE tasks SET pairing_code_attempts = pairing_code_attempts + 1, updated_at = ?
           WHERE id = ? AND status = 'claimed' AND worker_id = ?""",
        (timestamp, task["id"], worker_id),
    )
    if cursor.rowcount != 1:
        reject_completion(connection, task["id"], worker_id)
    attempts = connection.execute(
        "SELECT pairing_code_attempts FROM tasks WHERE id = ?", (task["id"],)).fetchone()[0]
    if attempts >= PAIRING_CODE_MAX_ATTEMPTS:
        connection.execute(
            """UPDATE tasks SET status = 'failed', checks_passed = 0,
                   error = 'pairing_code attempt limit reached', claim_secret_hash = NULL,
                   updated_at = ?
               WHERE id = ?""",
            (timestamp, task["id"]),
        )
        connection.commit()
        log_event("failed", task, worker=worker_id, error="pairing_code attempt limit reached")
        raise BridgeError(
            "pairing_code does not match this pairing job; attempt limit reached, "
            "pairing job failed — post a new pairing job")
    connection.commit()
    remaining = PAIRING_CODE_MAX_ATTEMPTS - attempts
    raise BridgeError(
        f"pairing_code does not match this pairing job; {remaining} "
        f"{'attempt' if remaining == 1 else 'attempts'} remaining")


def parse_pairing_summary(summary: str) -> dict:
    """Strictly validate a device-pairing completion summary; returns the device record."""
    try:
        payload = json.loads(summary)
    except (json.JSONDecodeError, TypeError) as err:
        raise BridgeError("device-pairing summary must be a JSON object") from err
    if not isinstance(payload, dict):
        raise BridgeError("device-pairing summary must be a JSON object")
    unknown = set(payload) - {"device_id", "name", "token_hash", "capabilities", "pairing_code"}
    if unknown:
        raise BridgeError(f"device-pairing summary has unknown fields: {', '.join(sorted(unknown))}")
    device_id = require_device_id(payload.get("device_id", ""))
    token_hash = payload.get("token_hash", "")
    if not isinstance(token_hash, str) or not TOKEN_HASH_PATTERN.fullmatch(token_hash):
        raise BridgeError("token_hash must be 64 lowercase hex characters (sha256)")
    name = payload.get("name", "")
    if not isinstance(name, str) or len(name) > 128:
        raise BridgeError("name must be a string of at most 128 characters")
    capabilities = payload.get("capabilities", [])
    if (not isinstance(capabilities, list) or len(capabilities) > 64
            or any(not isinstance(item, str) or not item or len(item) > 64 for item in capabilities)):
        raise BridgeError("capabilities must be a list of at most 64 short strings")
    pairing_code = payload.get("pairing_code", "")
    if not isinstance(pairing_code, str):
        raise BridgeError("pairing_code must be a string")
    return {"device_id": device_id, "name": name, "token_hash": token_hash,
            "capabilities": capabilities, "pairing_code": pairing_code}


def register_device(connection: sqlite3.Connection, device: dict, timestamp: str) -> None:
    """Register a NEW device only. Pairing must never take over or un-revoke an
    existing device_id; an admin deletes the old record first to re-pair."""
    try:
        connection.execute(
            """INSERT INTO devices (device_id, name, token_hash, capabilities, paired_at, last_seen_at, revoked)
               VALUES (?, ?, ?, ?, ?, ?, 0)""",
            (device["device_id"], device["name"], device["token_hash"],
             json.dumps(device["capabilities"]), timestamp, timestamp),
        )
    except sqlite3.IntegrityError as err:
        raise BridgeError(
            f"device {device['device_id']} already exists; an admin must delete it before re-pairing") from err


def row_to_device(row: sqlite3.Row) -> dict:
    device = dict(row)
    device["capabilities"] = json.loads(device["capabilities"])
    device["revoked"] = bool(device["revoked"])
    return device


def list_devices() -> list[dict]:
    """Paired devices for the admin; token hashes are never exposed."""
    with open_db() as connection:
        rows = connection.execute(
            """SELECT device_id, name, capabilities, paired_at, last_seen_at, revoked
               FROM devices ORDER BY device_id""").fetchall()
    return [row_to_device(row) for row in rows]


def revoke_device(device_id: str) -> dict:
    device_id = require_device_id(device_id)
    with open_db() as connection:
        cursor = connection.execute("UPDATE devices SET revoked = 1 WHERE device_id = ?", (device_id,))
        if cursor.rowcount != 1:
            raise BridgeError(f"device {device_id} not found")
        row = connection.execute(
            """SELECT device_id, name, capabilities, paired_at, last_seen_at, revoked
               FROM devices WHERE device_id = ?""", (device_id,)).fetchone()
    log_event("device-revoked", {"id": 0}, device=device_id)
    return row_to_device(row)


def delete_device(device_id: str) -> dict:
    """Remove a device record entirely; this is the admin re-pair path."""
    device_id = require_device_id(device_id)
    with open_db() as connection:
        row = connection.execute(
            """SELECT device_id, name, capabilities, paired_at, last_seen_at, revoked
               FROM devices WHERE device_id = ?""", (device_id,)).fetchone()
        if row is None:
            raise BridgeError(f"device {device_id} not found")
        connection.execute("DELETE FROM devices WHERE device_id = ?", (device_id,))
    log_event("device-deleted", {"id": 0}, device=device_id)
    return row_to_device(row)


def find_device_by_token_hash(token_hash: str) -> dict | None:
    with open_db() as connection:
        row = connection.execute(
            "SELECT * FROM devices WHERE token_hash = ? AND revoked = 0", (token_hash,)).fetchone()
    return row_to_device(row) if row else None


def touch_device(device_id: str) -> None:
    """Record activity, at most one write per minute per device (pollers are chatty)."""
    with open_db() as connection:
        connection.execute(
            """UPDATE devices SET last_seen_at = ?
               WHERE device_id = ? AND (last_seen_at IS NULL OR last_seen_at <= ?)""",
            (now_iso(), device_id, age_cutoff(60)))


def cancel_task(task_id: int, reason: str = "") -> dict:
    task_id = require_task_id(task_id)
    reason = optional_text("reason", reason)
    timestamp = now_iso()
    with open_db() as connection:
        cursor = connection.execute(
            """UPDATE tasks SET status = 'canceled', cancel_reason = ?, updated_at = ?
               WHERE id = ? AND status IN ('pending', 'claimed')""",
            (reason, timestamp, task_id),
        )
        if cursor.rowcount != 1:
            task = load_task(connection, task_id)
            raise BridgeError(f"task {task_id} is {task['status']} and cannot be canceled")
        task = load_task(connection, task_id)
    log_event("canceled", task, repo=task["repo"], reason=reason)
    return task


def webhook_url() -> str:
    return os.environ.get("MCP_AGENT_BRIDGE_WEBHOOK_URL", "").strip()


def is_http_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def deliver_webhook(task: dict) -> str:
    url = webhook_url()
    if not url:
        return "disabled"
    if not is_http_url(url):
        return "invalid_url"
    payload = {
        "id": task["id"],
        "title": task["title"],
        "repo": task["repo"],
        "kind": task["kind"],
        "target": task["target"],
        "status": task["status"],
        "worker_id": task["worker_id"],
        "summary": task["summary"],
        "checks_passed": task["checks_passed"],
        "error": task["error"],
    }
    headers = {"Content-Type": "application/json"}
    token = os.environ.get("MCP_AGENT_BRIDGE_WEBHOOK_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=WEBHOOK_TIMEOUT_SECONDS) as response:
            if 200 <= response.status < 300:
                return "delivered"
            return f"failed: HTTP {response.status}"
    except urllib.error.HTTPError as err:
        return f"failed: HTTP {err.code}"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return "failed"
