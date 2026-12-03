"""Mining worker: A2A server (default port 9999) that runs the whole mine-and-sell trip through MCP.

Pipeline for objective "mine" (every step tolerates the real server's quirks):
  get_status -> (docked? undock) -> travel_and_wait(mine site)  [travel is async: in_transit errors otherwise]
  -> mine(quantity, id=<mine site>)        [no_resources / "100% depleted" handled]
  -> travel_and_wait(exchange POI) -> dock (already_docked is fine)
  -> create_sell_order (shared, guarded by SQLite, see trading_worker.execute_sale)
  -> verify cargo gone / credits -> structured result

Start:  python -m agents.mining_worker
"""
import argparse
import asyncio

from dotenv import load_dotenv
load_dotenv()

from agents.config import load_config
from agents.mcp_client import MCPClient, MCPError, parse_mine_result, summarize_state
from agents.trading_worker import DEFAULT_DOCK_ID, DEFAULT_DOCK_POI, execute_sale
from agents.worker_base import BaseWorker, serve
from memory import db
from scripts.evidence import record

DEFAULT_MINE_SITE = "commerce_fields"
DEFAULT_ORE = "copper_ore"


class MiningWorker(BaseWorker):
    role = "mining"
    allowed_objectives = ("mine", "status")
    task_timeout = 280       # 2 trips + mining + sale; the coordinator waits longer than this

    def validate(self, task):
        err = super().validate(task)
        if err:
            return err
        c = task["constraints"]
        if task["objective"] == "mine":
            try:
                q = int(c.get("quantity", self.config.get("gameplay", {}).get("mine_quantity", 5)))
            except (TypeError, ValueError):
                return "constraints.quantity must be a whole number"
            if q < 1:
                return "constraints.quantity must be >= 1"
            for key in ("target_id", "dock_id", "dock_poi_id"):
                if c.get(key) is not None and not isinstance(c[key], str):
                    return f"constraints.{key} must be a string"
            if c.get("sell_price") is not None:
                try:
                    if int(c["sell_price"]) < 1:
                        return "constraints.sell_price must be >= 1"
                except (TypeError, ValueError):
                    return "constraints.sell_price must be a whole number"
        return None

    # ------------------------------------------------------------------
    def _step(self, tid, step, **data):
        record("worker.step", agent=self.role, task_id=tid, data={"step": step, **data})

    async def _mine_here(self, pilot, quantity, site, tid, max_calls):
        """Call mine until `quantity` ore are in the hold, the deposit is empty, or max_calls is reached.
        Returns (mined, item_id, notes, last_response)."""
        mined, item_id, notes, response = 0, None, [], ""
        retried = set()
        calls = 0
        while mined < quantity and calls < max_calls:
            calls += 1
            try:
                response = await self.mcp.mine(pilot, quantity - mined, target_id=site, task_id=tid)
            except MCPError as e:
                code = e.code or ""
                if code == "no_resources" or "nothing to mine" in str(e).lower():
                    notes.append("no_resources: nothing to mine here")
                    self._step(tid, "mine", result="no_resources", recovery="stop mining, go sell what we have")
                    break
                if code == "in_transit" and "in_transit" not in retried:
                    retried.add("in_transit")
                    self._step(tid, "mine", result="in_transit", recovery="wait for arrival, retry once")
                    await self.mcp.wait_until_arrived(pilot, task_id=tid)
                    calls -= 1
                    continue
                if e.rate_limited and "rate" not in retried:
                    retried.add("rate")
                    self._step(tid, "mine", result="rate_limited", recovery="sleep 10s, retry once")
                    await asyncio.sleep(10)
                    calls -= 1
                    continue
                if "dock" in str(e).lower() and "undock" not in retried:
                    retried.add("undock")
                    self._step(tid, "mine", result="docked", recovery="undock, retry once")
                    await self.mcp.undock(pilot, task_id=tid)
                    calls -= 1
                    continue
                raise
            info = parse_mine_result(response)
            mined += info["quantity"]
            item_id = info["item_id"] or item_id
            self._step(tid, "mine", mined_now=info["quantity"], total=mined, item_id=item_id,
                       deposit_units=info["deposit_units"], depleted=info["depleted"])
            if info["quantity"] == 0:
                notes.append("mine answered with 0 ore")
                break
            if info["depleted"]:
                notes.append(f"deposit 100% depleted after {mined} ore (counted as success)")
                break
        return mined, item_id, notes, response

    async def perform(self, task):
        c, tid = task["constraints"], task["task_id"]
        pilot = c["pilot"]
        safety = self.config.get("safety", {})
        gameplay = self.config.get("gameplay", {})

        status_text = await self.mcp.get_status(pilot, task_id=tid)
        before = summarize_state(status_text)
        if task["objective"] == "status":
            return {"success": True, "mcp_action": "spacemolt/status", "server_response": status_text[:1000],
                    "ore_mined": 0, "credits_earned": 0}

        # ---- deterministic safety checks (never delegated to the LLM) ----
        if before["fuel"] is not None and before["fuel"] < safety.get("min_fuel", 0):
            return self.fail_result(f"unsafe: fuel {before['fuel']:g} below min_fuel {safety['min_fuel']}",
                                    "spacemolt/mine")
        if before["cargo_used"] is not None and before["cargo_used"] >= safety.get("max_cargo", 10 ** 9):
            return self.fail_result("cargo is full, sell first", "spacemolt/mine")

        site = c.get("target_id") or gameplay.get("mine_target_id") or DEFAULT_MINE_SITE
        quantity = int(c.get("quantity", gameplay.get("mine_quantity", 5)))
        if before["cargo_max"] is not None and before["cargo_used"] is not None:
            quantity = min(quantity, int(before["cargo_max"] - before["cargo_used"]))
            if quantity < 1:
                return self.fail_result("no free cargo space", "spacemolt/mine")
        dock_poi = c.get("dock_poi_id") or gameplay.get("dock_poi_id") or DEFAULT_DOCK_POI
        dock_id = c.get("dock_id") or gameplay.get("dock_id") or DEFAULT_DOCK_ID
        sell_after = bool(c.get("sell_after", True))
        steps = []
        result = {"success": False, "mcp_action": "spacemolt/mine", "server_response": "", "ore_mined": 0,
                  "credits_earned": 0, "mine_site": site, "steps": steps}

        # 1+2: go to the mining site (undocks automatically, tolerates "already there" and in_transit)
        steps.append("travel_to_site")
        try:
            await self.mcp.travel_and_wait(pilot, site, task_id=tid)
        except MCPError as e:
            if e.rate_limited:
                return {**result, "error": f"travel to {site} refused (rate limited): {e}", "error_code": "rate_limited"}
            # Unknown/other travel error (e.g. we are already at the site and the server words it oddly):
            # do not give up - mining tells us for sure ("no_resources" if we are in the wrong place).
            self._step(tid, "travel_to_site", error=str(e)[:200], recovery="try to mine anyway")
        else:
            self._step(tid, "arrived", site=site)

        # 3: mine
        steps.append("mine")
        mined, item_id, notes, mine_response = await self._mine_here(
            pilot, quantity, site, tid, int(gameplay.get("mine_calls", 3)))
        result["ore_mined"] = mined
        result["server_response"] = mine_response[:1000]
        if notes:
            result["notes"] = notes

        # what is in the hold now? (leftover ore from an earlier failed sale is sold too)
        after_mine = summarize_state(await self.mcp.get_status(pilot, task_id=tid))
        carried = after_mine["ore"] or 0
        if mined == 0 and carried < 1:
            error = notes[0] if notes else "mined nothing"
            return {**result, "error": error, "error_code": "no_resources"}
        if not sell_after:
            return {**result, "success": mined > 0, "cargo_after": after_mine["cargo_used"]}

        # 4: go to the exchange, dock, sell (shared guarded sale routine)
        steps.append("sell")
        item_id = item_id or next((k for k in after_mine["cargo"] if "ore" in k.lower()), None) \
            or gameplay.get("default_ore_item") or DEFAULT_ORE
        to_sell = {k: int(q) for k, q in after_mine["cargo"].items() if "ore" in k.lower() and q >= 1}
        if not to_sell:
            to_sell = {item_id: int(carried)}
        sale_constraints = {"dock_poi_id": dock_poi, "dock_id": dock_id, "sell_price": c.get("sell_price"),
                            "price_is_floor": c.get("price_is_floor", False), "markup": c.get("markup")}
        if sale_constraints["markup"] is None:
            del sale_constraints["markup"]
        sales, total_earned, all_ok, last_error = [], 0, True, None
        for item, qty in to_sell.items():
            sale = await execute_sale(self.mcp, self.config, pilot, item, qty, tid, sale_constraints, agent="mining")
            sales.append({k: sale.get(k) for k in ("success", "item_id", "quantity_sold", "price_each", "order_id",
                                                   "credits_before", "credits_after", "credits_delta",
                                                   "sale_confirmed", "duplicate_prevented", "error", "error_code")})
            total_earned += sale.get("credits_earned", 0) or 0
            if not sale["success"]:
                all_ok, last_error = False, sale.get("error")
            result["server_response"] = (sale.get("server_response") or result["server_response"])[:1000]
            result["order_id"] = sale.get("order_id") or result.get("order_id")
            result["mcp_action"] = sale.get("mcp_action", result["mcp_action"])
        result.update({"sales": sales, "credits_earned": total_earned, "item_id": item_id,
                       "success": bool(all_ok and (mined > 0 or sales)), "price_each": sales[-1].get("price_each")})
        if sales:
            result["credits_before"], result["credits_after"] = sales[0].get("credits_before"), sales[-1].get("credits_after")
        if not all_ok:
            result["error"] = f"mined {mined} ore but the sale failed: {last_error}"
            result["error_code"] = sales[-1].get("error_code") or "sale_failed"
        return result


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--config", default=None)
    p.add_argument("--port", type=int, default=None)
    args = p.parse_args()
    config = load_config(args.config)
    db.set_db_path(config.get("db_path", db.DB_PATH))
    db.init_db()
    mcp = MCPClient(config["mcp_url"], agent="mining")
    mcp.preload_passwords(config["pilots"])
    serve("mining", MiningWorker(mcp, config), args.port or config["workers"]["mining"]["port"])


if __name__ == "__main__":
    main()
