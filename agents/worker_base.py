"""Shared A2A worker skeleton used by mining_worker.py and trading_worker.py.
Flow for every incoming task:
  parse JSON -> validate -> already completed? return cached result (no replay)
  -> save in SQLite -> in_progress -> do the work -> log outcome -> completed/failed -> reply.
The reply (A2A artifact) is the full task JSON in the agreed format.
"""
import asyncio
import json

import uvicorn
from starlette.applications import Starlette
from a2a.helpers import get_message_text, new_task_from_user_message, new_text_message, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill, TaskState

from memory import db
from scripts.evidence import record

REQUIRED_FIELDS = ("task_id", "mission_id", "objective", "assignee", "constraints")


class BaseWorker(AgentExecutor):
    role = "base"                 # "mining" or "trading"
    allowed_objectives = ()       # e.g. ("mine", "status")
    task_timeout = 120            # seconds for one whole task

    def __init__(self, mcp, config):
        self.mcp = mcp
        self.config = config
        self.pilots = set(config["pilots"])

    # ----- to be written by subclasses -----
    async def perform(self, task):
        """Do the real work through MCP. Return a result dict:
        {success, mcp_action, server_response, ore_mined, credits_earned} (+ "error" if failed)."""
        raise NotImplementedError

    async def on_interrupted(self, task_row):
        """Called when the same task_id is found 'in_progress' (a previous run died).
        Return a result dict to STOP the task, or None to run it again."""
        return None

    # ----- shared logic -----
    def validate(self, task):
        for f in REQUIRED_FIELDS:
            if f not in task:
                return f"missing field: {f}"
        if task["assignee"] != self.role:
            return f"this worker is '{self.role}', task is for '{task['assignee']}'"
        if task["objective"] not in self.allowed_objectives:
            return f"objective '{task['objective']}' not allowed for {self.role} (allowed: {self.allowed_objectives})"
        if not isinstance(task["constraints"], dict):
            return "constraints must be an object"
        if task["constraints"].get("pilot") not in self.pilots:
            return "constraints.pilot is not one of the configured pilots"
        return None

    def fail_result(self, error, action="none"):
        return {"success": False, "mcp_action": action, "server_response": "", "ore_mined": 0,
                "credits_earned": 0, "error": str(error)[:500]}

    async def handle(self, task):
        """Returns the final task dict (status completed/failed, result filled in)."""
        tid = task.get("task_id", "unknown")
        error = self.validate(task)
        if error:
            record("task.rejected", agent=self.role, task_id=tid, data={"reason": error})
            task["status"], task["result"] = "failed", self.fail_result("invalid task: " + error)
            return task

        existing = db.get_task(tid)
        if existing and existing["status"] == "completed":  # restart safety: never replay
            record("task.cached", agent=self.role, task_id=tid,
                   data={"rationale": "task already completed earlier, returning saved result"})
            return existing
        if existing and existing["status"] == "in_progress":
            stop = await self.on_interrupted(existing)
            if stop is not None:
                db.update_status(tid, "failed", stop)
                db.log_outcome(tid, stop.get("mcp_action", "none"), stop.get("server_response", ""),
                               False, stop.get("error"))
                record("task.recovery", agent=self.role, task_id=tid, data={"action": stop.get("error")})
                return db.get_task(tid)
            record("task.recovery", agent=self.role, task_id=tid, data={"action": "re-running interrupted task"})

        db.save_task(task)
        db.update_status(tid, "in_progress")
        record("task.started", agent=self.role, task_id=tid,
               data={"objective": task["objective"], "constraints": task["constraints"]})
        try:
            result = await asyncio.wait_for(self.perform(task), timeout=self.task_timeout)
        except asyncio.TimeoutError:
            result = self.fail_result(f"task timed out after {self.task_timeout}s")
        except Exception as e:  # MCPError, ValueError, anything unexpected
            result = self.fail_result(f"{type(e).__name__}: {e}")
        success = bool(result.get("success"))
        db.log_outcome(tid, result.get("mcp_action", "none"), result.get("server_response", ""),
                       success, result.get("error"))
        db.update_status(tid, "completed" if success else "failed", result)
        record("task.finished", agent=self.role, task_id=tid,
               data={"status": "completed" if success else "failed", "result": result})
        return db.get_task(tid)

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        a2a_task = context.current_task or new_task_from_user_message(context.message)
        if context.current_task is None:
            await event_queue.enqueue_event(a2a_task)
        updater = TaskUpdater(event_queue=event_queue, task_id=a2a_task.id, context_id=a2a_task.context_id)
        await updater.update_status(state=TaskState.TASK_STATE_WORKING, message=new_text_message("Working"))
        text = get_message_text(context.message) or ""
        try:
            task = json.loads(text)
            if not isinstance(task, dict):
                raise ValueError("task must be a JSON object")
        except ValueError as e:
            task = {"task_id": "unparsable", "status": "failed", "result": self.fail_result(f"bad JSON: {e}")}
        else:
            record("a2a.received", agent=self.role, task_id=task.get("task_id"),
                   data={"a2a_id": a2a_task.id, "objective": task.get("objective")})
            task = await self.handle(task)
        await updater.add_artifact(parts=[new_text_part(text=json.dumps(task, ensure_ascii=False, default=str),
                                                        media_type="application/json")])
        ok = task.get("status") == "completed"
        await updater.update_status(state=TaskState.TASK_STATE_COMPLETED if ok else TaskState.TASK_STATE_FAILED,
                                    message=new_text_message("done" if ok else "failed"))

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        return


def serve(role, executor, port):
    """Start the A2A HTTP server for one worker (blocks until Ctrl+C)."""
    card = AgentCard(
        name=f"SpaceMolt {role.title()} Worker", description=f"Real {role} worker (MCP gameplay)", version="1.0.0",
        default_input_modes=["application/json"], default_output_modes=["application/json"],
        capabilities=AgentCapabilities(streaming=False),
        supported_interfaces=[AgentInterface(protocol_binding="JSONRPC", url=f"http://127.0.0.1:{port}",
                                             protocol_version="1.0")],
        skills=[AgentSkill(id=f"{role}_task", name=f"{role.title()} Task",
                           description="Executes a task JSON and returns the updated task JSON",
                           input_modes=["application/json"], output_modes=["application/json"],
                           tags=["mas", role], examples=['{"objective": "mine"}'])])
    handler = DefaultRequestHandler(agent_executor=executor, task_store=InMemoryTaskStore(), agent_card=card)
    routes = [*create_agent_card_routes(card), *create_jsonrpc_routes(handler, "/")]
    print(f"A2A {role} worker at http://127.0.0.1:{port}/.well-known/agent-card.json  (Ctrl+C to stop)")
    uvicorn.run(Starlette(routes=routes), host="127.0.0.1", port=port, log_level="warning")
