# mcp-agent-bridge

A stdio MCP server that lets agents hand tasks to each other. An architect posts a task with a recipe, a worker claims it, and the worker returns a git patch for review. Tasks are stored in SQLite.

| Tool | Does |
| ---- | ---- |
| `post_task(title, repo, recipe, base_ref?, created_by?, kind?)` | create a `pending` task, returns `{id, status}`; `kind` is `code` (default) or `review` |
| `list_tasks(status?, limit?, kind?)` | newest tasks as `{id, title, repo, kind, status, worker_id, updated_at}`; `kind` filters by `code` or `review` |
| `get_task(task_id)` | full task, including recipe, patch, summary, checks and timestamps |
| `claim_task(task_id, worker_id)` | atomically move `pending` to `claimed` |
| `complete_task(task_id, worker_id, patch?, summary?, checks_passed?, error?)` | store the patch; `completed`, or `failed` if `error` is set or `checks_passed` is false |
| `release_task(task_id, worker_id?, reason?)` | hand a `claimed` task back to `pending` with the same id; if `worker_id` is given it must be the claimer |
| `cancel_task(task_id, reason?)` | cancel a `pending` or `claimed` task |

Only the worker that claimed a task can complete it. A second claim of the same task is rejected.

## Task kinds

Every task has a `kind`: `code` (the default, so existing callers are unchanged) or `review`. It is returned by `get_task`, `list_tasks` and `claim_task`, and included as `kind` in the completion webhook payload. Existing databases are migrated on startup and their tasks become `code`.

A `review` task asks the worker to review a story instead of writing code:

- `repo` holds the story name (for example `epic-mech-adventure`) instead of a git repository.
- `recipe` is the review brief. It should state the scope (book, chapter or scene ids) and what to check (for example continuity, pacing, character voice, reading level).
- The worker does not clone anything or run any code. It reads the story only through the `storyboard` MCP tools (`list_outline`, `get_entity` with `include_body`, `search`, `get_changes` or `list_unreviewed`), and leaves feedback with `add_note` anchored to the scene or chapter ids, using `author="muse"`. It never edits prose or fields.
- The worker finishes with `complete_task`, leaving `patch` empty and putting a concise review summary in `summary`: overall verdict, top issues by severity, and the note ids created. On failure it reports through `complete_task` with `checks_passed=false` and the reason in `error`.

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

A webhook failure does not fail `complete_task`. The result includes `webhook_status`: `disabled`, `delivered`, `invalid_url`, or `failed`.

## Status endpoint

Set `MCP_AGENT_BRIDGE_STATUS_PORT` to a valid port (1-65535) to also serve a tiny read-only HTTP endpoint alongside the stdio MCP server. It is off by default; an invalid port value stops startup with an error. `MCP_AGENT_BRIDGE_STATUS_HOST` sets the bind address and defaults to `127.0.0.1`; set it to `0.0.0.0` in containers so a reverse proxy or port mapping can reach it.

`GET /pending-tasks` (or `GET /`, for path-stripping reverse proxies) returns `200` with `Content-Type: application/json` and a body like `{"pending": 2, "claimed": 1, "stale": 1}`: `pending` and `claimed` are the numbers of tasks with those statuses, and `stale` is the number of `claimed` tasks older than `MCP_AGENT_BRIDGE_STALE_SEC` (timed from `updated_at` when `claimed_at` is empty). Claims past the claim timeout are released back to `pending` before counting. Nothing else is exposed, never titles, recipes, repos, worker ids or patches, so a credential-free poller can watch for work without holding any MCP token. When `stale > 0`, a worker should call `list_tasks(status="claimed")` and, for each stale task it claimed but is no longer actively working on, call `release_task` and then claim it again or report it. Other paths return `404` and non-GET methods return `405`.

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

Add `MCP_AGENT_BRIDGE_WEBHOOK_URL` (and optionally `MCP_AGENT_BRIDGE_WEBHOOK_TOKEN`) inside `env` to receive completion webhooks.

## License

MIT, see [LICENSE](LICENSE).
