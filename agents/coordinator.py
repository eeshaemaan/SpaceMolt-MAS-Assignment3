"""Coordinator / Planner: the manager. Each cycle, for each pilot:
  0. skip if the pilot is cooling down after failures, or a task of this pilot is still running
  1. FRESH observation (MCP status)       2. check both workers are alive (A2A agent card, with backoff)
  3. ask the planner (LLM + safety)       4. build the task JSON with the right constraints, save it in SQLite
  5. send it to the worker over A2A       6. read the result, log it, update memory
  7. after repeated failures / a missing worker: planner recovery plan (LLM with deterministic fallback)
  8. sleep (keeps us under 2 LLM requests per minute)

The LLM (planner.py) is used ONLY for: next action (plan), sell-price markup (market), recovery after failures.
Validation, stale-observation checks, timeouts and duplicate-sale prevention are plain code.

Start (after both workers are running):  python -m agents.coordinator   (or python run_mas.py)
"""
import argparse
import asyncio
import json
import time
import uuid
from datetime import datetime, timezone

from dotenv import load_dotenv
load_dotenv()

import httpx
from a2a.client import A2ACardResolver, ClientConfig, create_client
from a2a.helpers import get_message_text, new_text_message
from a2a.types import Role, SendMessageRequest

from agents import planner
from agents.config import load_config
from agents.mcp_client import MCPClient, MCPError, compute_sell_price, parse_market_row, summarize_state
from agents.trading_worker import DEFAULT_DOCK_ID, DEFAULT_DOCK_POI, min_price_for, pricing_config
from agents.mining_worker import DEFAULT_MINE_SITE, DEFAULT_ORE
from memory import db
from scripts.evidence import record

ACTION_TO_WORKER = {"mine": "mining", "sell": "trading", "travel": "trading"}
ROLES = ("mining", "trading")


class Coordinator:
    def __init__(self, config):
        self.cfg = config
        self.mcp = MCPClient(config["mcp_url"], agent="coordinator")
        loop = config["loop"]
        self.max_age = loop["max_observation_age_seconds"]
        self.worker_timeout = loop.get("worker_timeout_seconds", 300)
        self.failures = {}      # pilot -> consecutive failed cycles
        self.cooldown = {}      # pilot -> cycles still to skip
        self.last_item = {}     # pilot -> last ore item id seen in a result
        self.last_price = {}    # (pilot, item) -> last price_each that worked

    # ---------- observing ----------
    async def observe(self, pilot):
        """Fresh status from the game. Returns state dict with its own timestamp."""
        text = await self.mcp.get_status(pilot)
        state = summarize_state(text)
        state.update({"pilot": pilot, "observed_at": time.time()})
        db.log_observation("coordinator", {k: v for k, v in state.items() if k != "observed_at"} | {"raw": text[:1500]})
        record("observation", agent="coordinator", data={"pilot": pilot, "state": state})
        return state

    async def ping(self, role, attempts=3):
        """Is the worker alive? (fetch its A2A agent card). Deterministic backoff 1s, 2s between attempts."""
        for attempt in range(1, attempts + 1):
            try:
                async with httpx.AsyncClient(timeout=5.0) as http:
                    await A2ACardResolver(httpx_client=http, base_url=self.cfg["workers"][role]["url"]).get_agent_card()
                return True
            except Exception as e:
                record("worker.unreachable", agent="coordinator",
                       data={"worker": role, "attempt": attempt, "error": type(e).__name__})
                if attempt < attempts:
                    await asyncio.sleep(2 ** (attempt - 1))
        return False

    # ---------- A2A ----------
    async def send_task(self, role, task):
        """Send the task JSON to a worker process over A2A; return the task JSON it sends back."""
        url = self.cfg["workers"][role]["url"]
        async with httpx.AsyncClient(timeout=30.0) as http:
            card = await A2ACardResolver(httpx_client=http, base_url=url).get_agent_card()
        timeout = httpx.Timeout(self.worker_timeout, connect=10.0)
        async with httpx.AsyncClient(timeout=timeout) as a2a_http:
            client = await create_client(
                agent=card,
                client_config=ClientConfig(streaming=False, httpx_client=a2a_http),
            )
            message = new_text_message(json.dumps(task, ensure_ascii=False), role=Role.ROLE_USER)
            answer, a2a_id = None, None
            try:
                async for response in client.send_message(SendMessageRequest(message=message)):
                    if response.HasField("task"):
                        a2a_id = response.task.id
                        for artifact in response.task.artifacts:
                            text = "\n".join(p.text for p in artifact.parts if p.text)
                            if text:
                                answer = json.loads(text)
            finally:
                await client.close()
        record("a2a.response", agent="coordinator", task_id=task["task_id"],
               data={"a2a_id": a2a_id, "worker": role, "got_result": answer is not None})
        if answer is None:
            raise RuntimeError("worker returned no result artifact")
        return answer

    # ---------- helpers ----------
    def _gameplay(self):
        return self.cfg.get("gameplay", {})

    def _planner_constraints(self):
        return {**self.cfg.get("safety", {}), "sell_threshold_ore": self._gameplay().get("sell_threshold_ore", 10)}

    def price_hint(self, pilot, item_id):
        """Deterministic sell price the coordinator hands to the worker: last price that worked,
        never below the item's minimum base value. (The worker refines it with the live market.)"""
        floor = min_price_for(self.cfg, item_id)
        return max(floor, int(self.last_price.get((pilot, item_id), floor)))

    def ore_item(self, pilot, state):
        ores = {k: v for k, v in state["cargo"].items() if "ore" in k.lower() and v >= 1}
        if ores:
            return max(ores, key=ores.get), int(ores[max(ores, key=ores.get)])
        item = self.last_item.get(pilot) or self._gameplay().get("default_ore_item") or DEFAULT_ORE
        return item, int(state["ore"] or 0)

    async def market_price(self, pilot, item_id, state):
        """Only when the pilot is docked (view_market needs it): read the market, ask the planner for a
        markup (LLM with deterministic fallback), compute the price with the deterministic rule.
        Returns (sell_price, markup) or (price_hint, None) if the market cannot be read."""
        hint = self.price_hint(pilot, item_id)
        if not state.get("docked"):
            return hint, None
        try:
            row = parse_market_row(await self.mcp.view_market(pilot), item_id)
        except MCPError as e:
            record("recovery", agent="coordinator", data={"pilot": pilot, "action": f"market unreadable ({str(e)[:100]}), using price hint {hint}"})
            return hint, None
        if not row or not (row["best_buy"] or row["best_sell"]):
            return hint, None
        floor = min_price_for(self.cfg, item_id)
        verdict = await planner.assess_market(row, item_id, floor, pricing_config(self.cfg)["markup"])
        price = compute_sell_price(row["best_buy"], row["best_sell"], floor, verdict["markup"])
        record("market.assessed", agent="coordinator", data={"pilot": pilot, "item_id": item_id, "market": row,
                                                             "markup": verdict["markup"], "price": price,
                                                             "rationale": verdict.get("reason")})
        return price, verdict["markup"]

    def pilot_is_busy(self, pilot):
        """A task of this pilot may still be running in a worker (e.g. we timed out waiting for it).
        Never start an overlapping task. Tasks stuck longer than 2x the worker timeout are abandoned."""
        now = datetime.now(timezone.utc)
        busy = False
        for t in db.pilot_tasks(pilot, ("pending", "in_progress")):
            try:
                age = (now - datetime.fromisoformat(t["updated_at"])).total_seconds()
            except (TypeError, ValueError):
                age = 10 ** 9
            if age > 2 * self.worker_timeout:
                db.update_status(t["task_id"], "failed", {"success": False, "error": "abandoned: stuck, no result in time"})
                db.complete_mission(t["mission_id"], "failed")
                record("recovery", agent="coordinator", task_id=t["task_id"],
                       data={"pilot": pilot, "action": "stuck task marked failed (older than 2x worker timeout)"})
            else:
                busy = True
        return busy

    # ---------- one decision for one pilot ----------
    async def run_pilot_cycle(self, pilot):
        if self.cooldown.get(pilot, 0) > 0:
            self.cooldown[pilot] -= 1
            record("recovery", agent="coordinator", data={"pilot": pilot, "action": f"cooling down, {self.cooldown[pilot]} cycle(s) left"})
            return
        if self.pilot_is_busy(pilot):
            record("recovery", agent="coordinator", data={"pilot": pilot, "action": "a task of this pilot is still running, skipping cycle"})
            return

        state = await self.observe(pilot)
        workers_up = {r: await self.ping(r, attempts=1) for r in ROLES}
        pc = self._planner_constraints()
        decision = await planner.plan({**state, "workers_up": workers_up}, pc)
        record("decision", agent="coordinator", data={"pilot": pilot, "action": decision["action"],
                                                      "rationale": decision["reason"], "source": decision.get("source")})
        action = decision["action"]
        if action == "abort":
            return
        role = ACTION_TO_WORKER[action]

        # ---- missing worker: deterministic recovery ----
        if not workers_up[role]:
            workers_up[role] = await self.ping(role, attempts=3)           # backoff 1s, 2s
            if not workers_up[role]:
                await self.recover(pilot, state, f"{role} worker unreachable", worker_down=True)
                return

        # ---- stale observation: planning/pinging took too long -> look again, re-validate ----
        if time.time() - state["observed_at"] > self.max_age:
            record("observation.stale", agent="coordinator", data={"pilot": pilot, "action": "re-observing",
                                                                   "age_s": round(time.time() - state["observed_at"], 1)})
            state = await self.observe(pilot)
            override = planner.safety_check(decision, {**state, "workers_up": workers_up}, pc)
            if override:
                record("plan.override", agent="coordinator", data={"pilot": pilot, "proposed": decision, "override": override,
                                                                   "rationale": override["reason"]})
                if override["action"] == "abort":
                    return
                action, role = override["action"], ACTION_TO_WORKER[override["action"]]
                decision = override

        task = await self.build_task(action, role, pilot, state)
        if task is None:
            return
        db.create_mission(task["mission_id"], task["objective"])
        db.save_task(task)
        record("task.assigned", agent="coordinator", task_id=task["task_id"],
               data={"assignee": role, "objective": task["objective"], "constraints": task["constraints"],
                     "rationale": decision["reason"]})
        status, result = await self.deliver(task, role)
        await self.after_result(pilot, state, task, status, result)

    async def build_task(self, action, role, pilot, state):
        gp = self._gameplay()
        now = db.now_iso()
        constraints = {"pilot": pilot}
        if action == "mine":
            item = self.last_item.get(pilot) or gp.get("default_ore_item") or DEFAULT_ORE
            constraints.update({
                "quantity": int(gp.get("mine_quantity", 5)),
                "target_id": gp.get("mine_target_id") or DEFAULT_MINE_SITE,           # mining site (POI id)
                "dock_id": gp.get("dock_id") or DEFAULT_DOCK_ID,                      # station to dock at
                "dock_poi_id": gp.get("dock_poi_id") or DEFAULT_DOCK_POI,             # POI id to fly to
                "sell_price": self.price_hint(pilot, item),
                "sell_after": True})
        elif action == "sell":
            item, qty = self.ore_item(pilot, state)
            if qty < 1:
                record("recovery", agent="coordinator", data={"pilot": pilot, "action": "nothing to sell, skipping"})
                return None
            price, markup = await self.market_price(pilot, item, state)
            constraints.update({"item_id": item, "quantity": qty, "sell_price": price,
                                "dock_id": gp.get("dock_id") or DEFAULT_DOCK_ID,
                                "dock_poi_id": gp.get("dock_poi_id") or DEFAULT_DOCK_POI})
            if markup is not None:
                constraints["markup"] = markup
        elif action == "travel":
            if not gp.get("travel_target_id"):
                record("recovery", agent="coordinator", data={"pilot": pilot, "action": "no travel_target_id in config, skipping"})
                return None
            constraints["target_id"] = gp["travel_target_id"]
        return {"task_id": str(uuid.uuid4()), "mission_id": f"mission-{uuid.uuid4().hex[:8]}",
                "objective": action, "assignee": role, "constraints": constraints, "status": "pending",
                "result": {}, "created_at": now, "updated_at": now}

    async def deliver(self, task, role):
        """Send over A2A, wait at most worker_timeout_seconds. Returns (status, result)."""
        tid, mid = task["task_id"], task["mission_id"]
        try:
            answer = await asyncio.wait_for(self.send_task(role, task), timeout=self.worker_timeout)
            status, result = answer.get("status", "failed"), answer.get("result", {})
        except Exception as e:
            kind = "timeout" if isinstance(e, asyncio.TimeoutError) else type(e).__name__
            # Worker may still have finished: trust the shared database over our timeout.
            row = db.get_task(tid)
            if row and row["status"] in ("completed", "failed"):
                status, result = row["status"], row["result"]
                record("recovery", agent="coordinator", task_id=tid, data={"action": "A2A reply lost, read result from memory"})
            elif row and row["status"] == "in_progress":
                # still running in the worker: do NOT mark it failed and do NOT start another task (pilot_is_busy)
                status, result = "failed", {"success": False, "error": f"worker timeout after {self.worker_timeout}s; task still in_progress, waiting",
                                            "error_code": "worker_timeout"}
                record("worker.timeout", agent="coordinator", task_id=tid,
                       data={"timeout_s": self.worker_timeout, "action": "leave task in_progress, skip new tasks for this pilot until it ends"})
                db.log_outcome(tid, f"a2a/{role}", json.dumps(result), False, result["error"])
                return status, result
            else:
                status, result = "failed", {"success": False, "error": f"A2A failure: {kind}: {e}"[:300],
                                            "error_code": "a2a_failure"}
                record("recovery", agent="coordinator", task_id=tid, data={"action": "marked failed, will re-observe next cycle"})
        db.update_status(tid, status, result)
        db.log_outcome(tid, f"a2a/{role}", json.dumps(result, default=str), status == "completed", result.get("error"))
        db.complete_mission(mid, "completed" if status == "completed" else "failed")
        record("task.result", agent="coordinator", task_id=tid, data={"status": status, "result": result})
        return status, result

    async def after_result(self, pilot, state, task, status, result):
        """Update memory from the result; on repeated failures ask the planner for a recovery plan."""
        if result.get("item_id"):
            self.last_item[pilot] = result["item_id"]
            if result.get("price_each") and result.get("success"):
                self.last_price[(pilot, result["item_id"])] = int(result["price_each"])
        if status == "completed" and result.get("success", True):
            self.failures[pilot] = 0
            return
        self.failures[pilot] = self.failures.get(pilot, 0) + 1
        if self.failures[pilot] >= 2 or result.get("error_code") in ("worker_timeout", "a2a_failure"):
            await self.recover(pilot, state, str(result.get("error", "task failed")))

    async def recover(self, pilot, state, error, worker_down=False):
        """Deterministic recovery frame + planner (LLM, fallback rule) deciding retry / wait / abort."""
        context = {"pilot": pilot, "consecutive_failures": self.failures.get(pilot, 0) + (1 if worker_down else 0),
                   "last_error": error[:300], "worker_down": worker_down, "state": state}
        rec = await planner.plan_recovery(context)
        record("recovery", agent="coordinator", data={"pilot": pilot, "error": error[:200], "action": rec["action"],
                                                      "wait_cycles": rec["wait_cycles"], "rationale": rec["reason"],
                                                      "source": rec.get("source")})
        if rec["action"] == "wait":
            self.cooldown[pilot] = rec["wait_cycles"]
        elif rec["action"] == "abort":
            self.cooldown[pilot] = max(self.cooldown.get(pilot, 0), 5)   # long pause; a human should look at the logs
        # "retry": simply continue with a fresh observation next cycle

    # ---------- restart recovery + main loop ----------
    def recover_on_start(self):
        for t in db.list_tasks("pending"):  # created but never delivered before a crash
            db.update_status(t["task_id"], "failed", {"success": False, "error": "abandoned: coordinator restarted"})
            db.complete_mission(t["mission_id"], "failed")
            record("recovery", agent="coordinator", task_id=t["task_id"], data={"action": "abandoned pending task after restart"})
        # in_progress tasks may still be running in a live worker: pilot_is_busy() handles them by age

    async def run(self):
        db.set_db_path(self.cfg.get("db_path", db.DB_PATH))
        db.init_db()
        try:
            self.mcp.preload_passwords(self.cfg["pilots"])
            self.recover_on_start()
            cycle, max_cycles = 0, self.cfg["loop"].get("max_cycles", 0)
            while not max_cycles or cycle < max_cycles:
                cycle += 1
                started = time.time()
                for pilot in self.cfg["pilots"]:
                    try:
                        await self.run_pilot_cycle(pilot)
                    except MCPError as e:
                        record("cycle.error", agent="coordinator", data={"pilot": pilot, "error": str(e)[:300]})
                    except Exception as e:
                        record("cycle.error", agent="coordinator", data={"pilot": pilot, "error": f"{type(e).__name__}: {e}"[:300]})
                wait = max(1, self.cfg["loop"]["interval_seconds"] - (time.time() - started))
                if not max_cycles or cycle < max_cycles:
                    print(f"[coordinator] cycle {cycle} done, sleeping {wait:.0f}s (LLM limit: 2 requests/minute)")
                    await asyncio.sleep(wait)
        finally:
            await self.mcp.aclose()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--config", default=None)
    args = p.parse_args()
    asyncio.run(Coordinator(load_config(args.config)).run())


if __name__ == "__main__":
    main()
