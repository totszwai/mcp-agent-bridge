"""MCP tools for the agent task bridge."""

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import store

SERVER_NAME = "agent-bridge"


def build_server() -> MCPServer:
    store.connect().close()  # create the database and migrate before the first tool call
    mcp = MCPServer(SERVER_NAME)

    @mcp.tool()
    def post_task(title: str, repo: str, recipe: str, base_ref: str = "", created_by: str = "") -> dict:
        """Create a pending task. title, repo and recipe are required. Returns {"id", "status"}."""
        return call_store(store.post_task, title, repo, recipe, base_ref, created_by)

    @mcp.tool()
    def list_tasks(status: str = "", limit: int = 20) -> list[dict]:
        """List tasks, newest first. status filters by pending, claimed, completed, failed or canceled.
        Each item is {id, title, repo, status, worker_id, updated_at}. limit is 1 to 100."""
        return call_store(store.list_tasks, status, limit)

    @mcp.tool()
    def get_task(task_id: int) -> dict:
        """Return the full task, including recipe, patch, summary, checks_passed, error and timestamps."""
        return call_store(store.get_task, task_id)

    @mcp.tool()
    def claim_task(task_id: int, worker_id: str) -> dict:
        """Claim a pending task for worker_id. Fails if the task is not pending, so only one worker can claim it.
        If the worker hits an unresolvable error, blocker, or refusal while working on a claimed task, it should stop
        immediately and report it via complete_task with checks_passed=False and error set, instead of leaving the task claimed."""
        return call_store(store.claim_task, task_id, worker_id)

    @mcp.tool()
    def complete_task(task_id: int, worker_id: str, patch: str = "", summary: str = "",
                      checks_passed: bool = True, error: str = "") -> dict:
        """Finish a claimed task. worker_id must be the worker that claimed it. Stores the git patch and summary.
        The task becomes failed when error is non-empty or checks_passed is false, otherwise completed.
        Returns the task plus webhook_status (disabled, delivered, invalid_url, or failed).
        On any unresolvable error, blocker, or refusal, stop immediately and call complete_task with checks_passed=False
        and the exact reason in error, rather than retrying or abandoning the task in claimed state."""
        return call_store(store.complete_task, task_id, worker_id, patch, summary, checks_passed, error)

    @mcp.tool()
    def release_task(task_id: int, worker_id: str = "", reason: str = "") -> dict:
        """Hand a claimed task back to pending with the same id, clearing worker_id and claimed_at.
        Only claimed tasks can be released; if worker_id is given it must be the worker that claimed it.
        Workers that give up on a task they can't finish should prefer complete_task with error;
        release_task is for handing a task back untouched so another attempt can claim it.
        When the status endpoint reports stale > 0, check your claimed tasks and release any you are no longer working on."""
        return call_store(store.release_task, task_id, worker_id, reason)

    @mcp.tool()
    def cancel_task(task_id: int, reason: str = "") -> dict:
        """Cancel a pending or claimed task."""
        return call_store(store.cancel_task, task_id, reason)

    return mcp


def call_store(operation, *args):
    try:
        return operation(*args)
    except store.BridgeError as err:
        raise ToolError(str(err)) from err
