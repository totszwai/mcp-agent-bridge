# mcp-agent-bridge

A stdio MCP server that lets agents hand tasks to each other. An architect posts a task with a recipe, a worker claims it, and the worker returns a git patch for review. Tasks are stored in SQLite.

| Tool | Does |
| ---- | ---- |
| `post_task(title, repo?, recipe, base_ref?, created_by?, kind?, target?, pairing_code?)` | create a `pending` task, returns `{id, status}`; `kind` is `code` (default), `review`, `device` or `device-pairing`; `target` (device id) is required for `device` and rejected otherwise; `pairing_code` is required for `device-pairing` and rejected otherwise |
| `list_tasks(status?, limit?, kind?, target?)` | newest tasks as `{id, title, repo, kind, target, status, worker_id, updated_at, expires_at}` |
| `get_task(task_id)` | full task, including recipe, patch, summary, checks and timestamps |
| `claim_task(task_id, worker_id)` | atomically move `pending` to `claimed`; claiming a `device-pairing` job also returns a one-time `claim_secret` |
| `complete_task(task_id, worker_id, patch?, summary?, checks_passed?, error?, claim_secret?)` | store the patch; `completed`, or `failed` if `error` is set or `checks_passed` is false; `claim_secret` is required to complete a `device-pairing` job |
| `release_task(task_id, worker_id?, reason?)` | hand a `claimed` task back to `pending` with the same id; if `worker_id` is given it must be the claimer |
| `cancel_task(task_id, reason?)` | cancel a `pending` or `claimed` task |
| `list_devices()` | paired devices as `{device_id, name, capabilities, paired_at, last_seen_at, revoked}`; token hashes are never exposed (admin) |
| `revoke_device(device_id)` | revoke a paired device; its token stops working immediately and pairing cannot un-revoke it (admin) |
| `delete_device(device_id)` | delete a device record; the re-pair path, since pairing only creates new devices (admin) |

Only the worker that claimed a task can complete it. A second claim of the same task is rejected.

## Task kinds

Every task has a `kind`: `code` (the default, so existing callers are unchanged), `review`, `device` or `device-pairing`. Unknown kinds are rejected. It is returned by `get_task`, `list_tasks` and `claim_task`, and included as `kind` in the completion webhook payload. Existing databases are migrated on startup and their tasks become `code`.

A `review` task asks the worker to review a story instead of writing code:

- `repo` holds the story name (for example `epic-mech-adventure`) instead of a git repository.
- `recipe` is the review brief. It should state the scope (book, chapter or scene ids) and what to check (for example continuity, pacing, character voice, reading level).
- The worker does not clone anything or run any code. It reads the story only through the `storyboard` MCP tools (`list_outline`, `get_entity` with `include_body`, `search`, `get_changes` or `list_unreviewed`), and leaves feedback with `add_note` anchored to the scene or chapter ids, using `author="muse"`. It never edits prose or fields.
- The worker finishes with `complete_task`, leaving `patch` empty and putting a concise review summary in `summary`: overall verdict, top issues by severity, and the note ids created. On failure it reports through `complete_task` with `checks_passed=false` and the reason in `error`.

## Device tasks and pairing

`device` and `device-pairing` let a paired Android device (for example an
accessibility assistant such as android-agent-bridge) execute commands posted
by an agent. The device polls the bridge; the bridge never connects to it.

- A `device` task is a command for one paired device: `target` is the device
  id (required, `[a-z0-9-]{1,64}`), `repo` may be empty, and `recipe` is the
  command, for example `{"action": "install", "package": "com.example.app"}`.
  The action vocabulary is the device client's contract, not the bridge's;
  the bridge only routes by `target` and records the result.
- A `device-pairing` task pairs a new device. It needs no `target` or `repo`
  (pairing creates the identity), **expires 5 minutes after creation**
  (expired jobs are not listed as pending, cannot be claimed, and cannot be
  completed more than 120 seconds after expiry), and requires a
  `pairing_code`: 4-12 alphanumeric characters, 6 digits recommended. Only a
  salted hash of the code is stored; it is never returned by any tool and
  must not be put in `recipe`.

Pairing flow:

1. An admin posts `post_task(kind="device-pairing", title=..., recipe=...,
   pairing_code="123456")` and gives the code to the device user out-of-band.
2. The unpaired device, with no token, lists pending `device-pairing` jobs
   and claims one. The claim response — and only that response — contains a
   one-time `claim_secret`; a claimed pairing job is not readable
   anonymously. The device prompts its user to confirm pairing and type
   the code.
3. On confirm, the device generates its own token, keeps the raw token, and
   completes the job with `claim_secret` set and `summary` as JSON:
   `{"device_id": "lg-gpad", "name": "LG G Pad", "token_hash": "<sha256 hex of the token>", "capabilities": ["install", "launch", "close"], "pairing_code": "123456"}`.
   The bridge checks the claim secret, expiry, and code, validates the
   payload strictly (device id slug, 64 lowercase hex `token_hash`,
   capability strings, no extra fields), scrubs the typed code from the
   stored summary, and registers the device. Any failure rejects the
   completion and registers nothing; completing with `error` set (user
   declined) also registers nothing. Wrong pairing codes are counted
   (only once the claim secret has matched, so nobody else can burn the
   budget): the error says how many attempts remain, and after 5 wrong
   codes the pairing job is marked `failed`, its claim secret is cleared,
   and even the right code is then rejected — post a new pairing job.
   That keeps a 6-digit code from being brute-forced inside the window. Pairing only creates **new** devices:
   an existing `device_id` is rejected, so pairing can never take over or
   un-revoke a device.
4. The device then polls with `Authorization: Bearer <raw token>`. Only the
   hash is stored server-side. `revoke_device` kills a token immediately.
   To re-pair the same `device_id`, an admin first calls `delete_device`,
   then posts a new pairing job.

### Auth scopes

Enforcement is per request on the HTTP transport (below) and happens at
`tools/call`; the MCP handshake and `tools/list` stay open so an unpaired
device can pair. Three scopes:

| Caller | May |
| --- | --- |
| Admin bearer token (`MCP_AGENT_BRIDGE_ADMIN_TOKEN`), or stdio | everything |
| Device bearer token (sha256 matches a paired, non-revoked device) | `list_tasks(kind="device", target=<own id>)`; claim/get/complete `device` tasks targeted at itself, with `worker_id` equal to its device id |
| No/unknown token | list pending `device-pairing` jobs; get a pending pairing job; claim one (receiving its `claim_secret`) and complete it with that secret. Nothing else |

A device token can never post tasks or see code/review work, so a leaked
device token cannot make a device do anything; at worst it can steal or
fake-complete that device's own tasks, and it is revocable. Stdio callers are
admin because stdio is trusted local transport: whoever spawned the server
(for example an aggregator that already authenticated the HTTP caller) is
the boundary. The pairing code is what makes the 5-minute window safe on a
LAN: claiming a pairing job first is useless without the code the user
types on the real device, and an existing `device_id` cannot be taken over
or un-revoked through pairing. Still verify the result with `list_devices`
before posting device tasks, and keep the port on a trusted network.

### HTTP transport

Set `MCP_AGENT_BRIDGE_HTTP_PORT` to also serve streamable HTTP at `/mcp`
(stateless, JSON responses) alongside stdio, in the same process and
database. `MCP_AGENT_BRIDGE_HTTP_HOST` defaults to `127.0.0.1`; set `0.0.0.0`
in containers / for LAN devices. Set `MCP_AGENT_BRIDGE_ADMIN_TOKEN` or HTTP
admin access stays disabled (pairing and device tokens still work). Devices
poll this endpoint directly; an aggregator in front of stdio does not see
device tokens and cannot enforce these scopes.

## Install and run

Needs Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uvx --from https://github.com/totszwai/mcp-agent-bridge/archive/refs/heads/main.tar.gz mcp-agent-bridge
```

The tarball URL avoids a `uvx` / git object-format mismatch on SHA-256 repos.

`python -m agent_bridge` does the same. It speaks MCP over stdio.

## Settings

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `MCP_AGENT_BRIDGE_DB` | `~/.local/share/mcp-agent-bridge/bridge.db` | SQLite file; parent folders are created |
| `MCP_AGENT_BRIDGE_MAX_PATCH_BYTES` | `2097152` | largest patch `complete_task` accepts |
| `MCP_AGENT_BRIDGE_CLAIM_TIMEOUT_SEC` | `7200` | seconds a task may stay `claimed` before it goes back to `pending` (checked when tasks are listed, claimed, or counted); `0` or empty disables this |
| `MCP_AGENT_BRIDGE_STALE_SEC` | `900` | seconds after which a `claimed` task is counted as `stale` on the status endpoint (flag only, nothing is released); `0` or empty keeps `stale` at 0 |
| `MCP_AGENT_BRIDGE_WEBHOOK_URL` | unset | optional `http` or `https` URL posted when a task completes or fails |
| `MCP_AGENT_BRIDGE_WEBHOOK_TOKEN` | unset | optional bearer token sent with the webhook |
| `MCP_AGENT_BRIDGE_STATUS_PORT` | unset | port for the read-only status endpoint below; unset or empty disables it |
| `MCP_AGENT_BRIDGE_STATUS_HOST` | `127.0.0.1` | bind address for the status endpoint; use `0.0.0.0` in containers |
| `MCP_AGENT_BRIDGE_HTTP_PORT` | unset | port for the device-facing streamable HTTP MCP endpoint at `/mcp`; unset or empty disables it |
| `MCP_AGENT_BRIDGE_HTTP_HOST` | `127.0.0.1` | bind address for the HTTP endpoint; use `0.0.0.0` in containers / for LAN devices |
| `MCP_AGENT_BRIDGE_ADMIN_TOKEN` | unset | admin bearer token for the HTTP endpoint; unset disables HTTP admin access (pairing/device tokens still work) |

A webhook failure does not fail `complete_task`. The result includes `webhook_status`: `disabled`, `delivered`, `invalid_url`, or `failed`.

## Status endpoint

Set `MCP_AGENT_BRIDGE_STATUS_PORT` to a valid port (1-65535) to also serve a tiny read-only HTTP endpoint alongside the stdio MCP server. It is off by default; an invalid port value stops startup with an error. `MCP_AGENT_BRIDGE_STATUS_HOST` sets the bind address and defaults to `127.0.0.1`; set it to `0.0.0.0` in containers so a reverse proxy or port mapping can reach it.

`GET /pending-tasks` (or `GET /`, for path-stripping reverse proxies) returns `200` with `Content-Type: application/json` and a body like `{"pending": 2, "claimed": 1, "stale": 1, "device_pending": 0, "pairing_pending": 0}`: `pending`, `claimed` and `stale` count `code`/`review` tasks only, so device work never wakes a coding worker; `stale` is the number of those `claimed` tasks older than `MCP_AGENT_BRIDGE_STALE_SEC` (timed from `updated_at` when `claimed_at` is empty). `device_pending` counts pending `device` tasks and `pairing_pending` counts unexpired pending `device-pairing` jobs. Claims past the claim timeout are released back to `pending` before counting. Nothing else is exposed, never titles, recipes, repos, worker ids or patches, so a credential-free poller can watch for work without holding any MCP token. When `stale > 0`, a worker should call `list_tasks(status="claimed")` and, for each stale task it claimed but is no longer actively working on, call `release_task` and then claim it again or report it. Other paths return `404` and non-GET methods return `405`.

## mcpserve example

Add this to `mcpserve`'s `config.toml` (swap `/data/bridge.db` for any writable path on your host):

```toml
[[mcp]]
name = "bridge"
command = "uvx"
args = ["--refresh-package", "mcp-agent-bridge", "--from", "https://github.com/totszwai/mcp-agent-bridge/archive/refs/heads/main.tar.gz", "mcp-agent-bridge"]
env = { MCP_AGENT_BRIDGE_DB = "/data/bridge.db" }
enabled = true
```

Add `MCP_AGENT_BRIDGE_WEBHOOK_URL` (and optionally `MCP_AGENT_BRIDGE_WEBHOOK_TOKEN`) inside `env` to receive completion webhooks. For device pairing/polling, also add `MCP_AGENT_BRIDGE_HTTP_PORT`, `MCP_AGENT_BRIDGE_HTTP_HOST = "0.0.0.0"` and `MCP_AGENT_BRIDGE_ADMIN_TOKEN` inside `env`, and publish that port: devices talk to the bridge's own `/mcp` HTTP endpoint directly, not through the aggregator.

## License

MIT, see [LICENSE](LICENSE).
