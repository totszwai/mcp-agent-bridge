# mcp-agent-bridge

A stdio MCP server that lets agents hand tasks to each other. An architect posts a task with a recipe, a worker claims it, and the worker returns a git patch for review. Tasks are stored in SQLite.

| Tool | Does |
| ---- | ---- |
| `post_task(title, repo, recipe, base_ref?, created_by?)` | create a `pending` task, returns `{id, status}` |
| `list_tasks(status?, limit?)` | newest tasks as `{id, title, repo, status, worker_id, updated_at}` |
| `get_task(task_id)` | full task, including recipe, patch, summary, checks and timestamps |
| `claim_task(task_id, worker_id)` | atomically move `pending` to `claimed` |
| `complete_task(task_id, worker_id, patch?, summary?, checks_passed?, error?)` | store the patch; `completed`, or `failed` if `error` is set or `checks_passed` is false |
| `cancel_task(task_id, reason?)` | cancel a `pending` or `claimed` task |

Only the worker that claimed a task can complete it. A second claim of the same task is rejected.

## Install and run

Needs Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uvx --from git+https://github.com/totszwai/mcp-agent-bridge mcp-agent-bridge
```

`python -m agent_bridge` does the same. It speaks MCP over stdio.

## Settings

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `MCP_AGENT_BRIDGE_DB` | `~/.local/share/mcp-agent-bridge/bridge.db` | SQLite file; parent folders are created |
| `MCP_AGENT_BRIDGE_MAX_PATCH_BYTES` | `2097152` | largest patch `complete_task` accepts |
| `MCP_AGENT_BRIDGE_WEBHOOK_URL` | unset | optional `http` or `https` URL posted when a task completes or fails |
| `MCP_AGENT_BRIDGE_WEBHOOK_TOKEN` | unset | optional bearer token sent with the webhook |

A webhook failure does not fail `complete_task`. The result includes `webhook_status`: `disabled`, `delivered`, `invalid_url`, or `failed`.

## mcpserve example

Add this to `mcpserve`'s `config.toml` (swap `/data/bridge.db` for any writable path on your host):

```toml
[[mcp]]
name = "bridge"
command = "uvx"
args = ["--refresh-package", "mcp-agent-bridge", "--from", "git+https://github.com/totszwai/mcp-agent-bridge", "mcp-agent-bridge"]
env = { MCP_AGENT_BRIDGE_DB = "/data/bridge.db" }
enabled = true
```

Add `MCP_AGENT_BRIDGE_WEBHOOK_URL` (and optionally `MCP_AGENT_BRIDGE_WEBHOOK_TOKEN`) inside `env` to receive completion webhooks.

## License

MIT, see [LICENSE](LICENSE).
