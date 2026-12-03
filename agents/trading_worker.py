"""Trading worker: A2A server (default port 9998) that sells ore / travels through MCP.

SELL PATH (used by this worker AND by the mining worker, via execute_sale()):
  1. read status, check the ore really is in the cargo
  2. make sure the ship is docked at the exchange station (travel + dock if needed; already_docked is fine)
  3. view_market (only works docked) -> DETERMINISTIC price: best_buy + markup, capped by best_sell, >= minimum base value
  4. DUPLICATE-SALE GUARD in SQLite (UNIQUE pilot+item_id+quantity+price) BEFORE the game is called
  5. spacemolt_market create_sell_order  (mutating: never retried after a timeout)
     fallback only if the server REJECTED it: instant `sell`; "Sold 0 ... unsold" is NOT a success
  6. re-read status: cargo must be gone, credits change is reported -> return order_id

The LLM is never involved here. Start:  python -m agents.trading_worker
"""
import argparse
import asyncio

from dotenv import load_dotenv
load_dotenv()

from agents.config import load_config
from agents.mcp_client import (MCPClient, MCPError, compute_sell_price, parse_instant_sale, parse_market_row,
                               parse_order_id, summarize_state)
from agents.worker_base import BaseWorker, serve
from memory import db
from scripts.evidence import record

DEFAULT_MIN_PRICE = {"copper_ore": 10, "iron_ore": 8, "default": 5}
DEFAULT_DOCK_POI = "grand_exchange"
DEFAULT_DOCK_ID = "grand_exchange_station"


def pricing_config(config):
    p = config.get("pricing", {}) or {}
    return {"markup": int(p.get("markup", 0)), "min_price": {**DEFAULT_MIN_PRICE, **(p.get("min_price", {}) or {})}}


def min_price_for(config, item_id):
    table = pricing_config(config)["min_price"]
    return int(table.get(item_id, table.get("default", 5)))


def ore_in_cargo(state, item_id):
    """How many `item_id` the status proves we carry. Item lines first, else the Cargo: N/M number
    (these pilots only carry ore). None = cannot tell."""
    if state["cargo"]:
        return state["cargo"].get(item_id, 0)
    return state["cargo_used"]


def _result(success, action, response="", **extra):
    base = {"success": bool(success), "mcp_action": action, "server_response": str(response)[:1000],
            "ore_mined": 0, "credits_earned": 0}
    base.update(extra)
    return base


async def ensure_docked(mcp, pilot, tid, dock_poi_id, dock_id):
    """Travel to the exchange POI (if needed) and dock. Tolerates already_docked / already there."""
    state = summarize_state(await mcp.get_status(pilot, task_id=tid))
    if state["docked"]:
        return state
    last_error = None
    for poi in dict.fromkeys([dock_poi_id or DEFAULT_DOCK_POI, dock_id or DEFAULT_DOCK_ID]):
        try:
            await mcp.travel_and_wait(pilot, poi, task_id=tid)
            last_error = None
            break
        except MCPError as e:
            last_error = e
            if e.unknown_outcome or e.rate_limited:
                raise
            record("worker.step", agent="trading", task_id=tid,
                   data={"step": "travel", "target": poi, "error": str(e)[:200], "recovery": "trying next id"})
    if last_error is not None:
        raise last_error
    try:
        await mcp.dock(pilot, dock_id or DEFAULT_DOCK_ID, task_id=tid)
    except MCPError as e:
        if e.unknown_outcome or e.rate_limited:
            raise
        await mcp.dock(pilot, None, task_id=tid)          # some servers want a plain `dock` without id
    return summarize_state(await mcp.get_status(pilot, task_id=tid))


async def execute_sale(mcp, config, pilot, item_id, quantity, tid, constraints, agent="trading"):
    """Full guarded sale of `quantity` x `item_id`. Returns a structured result dict (never raises MCPError)."""
    c = constraints
    action_key = f"spacemolt_market/create_sell_order:{item_id}:{quantity}"
    try:
        before_state = summarize_state(await mcp.get_status(pilot, task_id=tid))
        have = ore_in_cargo(before_state, item_id)
        if have is not None and have < quantity:
            return _result(False, action_key, error=f"only {have:g} x {item_id} in cargo, asked to sell {quantity}",
                           error_code="not_enough_cargo", item_id=item_id)

        state = await ensure_docked(mcp, pilot, tid, c.get("dock_poi_id"), c.get("dock_id"))
        credits_before = state["credits"] if state["credits"] is not None else before_state["credits"]

        # ---- task-level replay guard: this very task may already have placed an order (crash/restart) ----
        for prior in [r for r in db.list_sell_orders(pilot) if r.get("task_id") == tid]:
            if prior.get("order_id"):
                record("sale.duplicate_prevented", agent=agent, task_id=tid, data={"order_id": prior["order_id"]})
                return _result(True, action_key, "DUPLICATE PREVENTED: this task already placed the order",
                               order_id=prior["order_id"], item_id=item_id, quantity_sold=prior["quantity"],
                               price_each=prior["price_each"], duplicate_prevented=True)
            if state["cargo_used"] is not None and ore_in_cargo(state, item_id) is not None \
                    and ore_in_cargo(state, item_id) >= prior["quantity"]:
                db.release_sell_order(pilot, prior["item_id"], prior["quantity"], prior["price_each"],
                                      "same task replay; ore still in cargo, earlier order never happened")
            else:
                return _result(False, action_key, error="earlier attempt of this task has an unknown outcome",
                               error_code="unknown_outcome", item_id=item_id)

        # ---- deterministic price ----
        floor = min_price_for(config, item_id)
        if c.get("price_is_floor") and c.get("sell_price"):
            floor = max(floor, int(c["sell_price"]))
        markup = int(c.get("markup", pricing_config(config)["markup"]))
        row, price, price_source = None, None, "min_price"
        try:
            row = parse_market_row(await mcp.view_market(pilot, task_id=tid), item_id)
        except MCPError as e:
            record("worker.step", agent=agent, task_id=tid,
                   data={"step": "view_market", "error": str(e)[:200], "recovery": "using coordinator/min price"})
        if row and (row["best_buy"] or row["best_sell"]):
            price = compute_sell_price(row["best_buy"], row["best_sell"], floor, markup)
            price_source = f"market best_buy={row['best_buy']} best_sell={row['best_sell']} markup={markup}"
        else:
            price = int(c["sell_price"]) if c.get("sell_price") else floor
            price = max(price, floor)
            price_source = "coordinator sell_price" if c.get("sell_price") else "min_price"
        record("price.decision", agent=agent, task_id=tid,
               data={"item_id": item_id, "quantity": quantity, "price_each": price, "rule": price_source,
                     "rationale": "deterministic rule: best_buy+markup, capped by best_sell, never below min base value"})

        # ---- duplicate-sale guard (BEFORE calling the game) ----
        if not db.try_insert_sell_order(pilot, item_id, quantity, price, task_id=tid):
            old = db.get_sell_order(pilot, item_id, quantity, price) or {}
            current = summarize_state(await mcp.get_status(pilot, task_id=tid))
            still_there = ore_in_cargo(current, item_id)
            if old.get("task_id") == tid:
                # same task replayed after a crash
                if old.get("order_id"):
                    record("sale.duplicate_prevented", agent=agent, task_id=tid, data={"order_id": old["order_id"]})
                    return _result(True, action_key, "DUPLICATE PREVENTED: this task already placed the order",
                                   order_id=old["order_id"], item_id=item_id, quantity_sold=quantity,
                                   price_each=price, duplicate_prevented=True)
                if still_there is not None and still_there >= quantity:
                    db.release_sell_order(pilot, item_id, quantity, price, "same task replay; ore still in cargo")
                else:
                    return _result(False, action_key, error="earlier attempt of this task has an unknown outcome",
                                   error_code="unknown_outcome", item_id=item_id)
            elif old.get("status") == "settled" or (still_there is not None and still_there >= quantity):
                db.release_sell_order(pilot, item_id, quantity, price,
                                      "earlier identical sale settled" if old.get("status") == "settled"
                                      else "ore is back in cargo, earlier order did not take it")
            else:
                record("sale.duplicate_prevented", agent=agent, task_id=tid,
                       data={"earlier_task": old.get("task_id"), "order_id": old.get("order_id")})
                return _result(True, action_key, "DUPLICATE PREVENTED: identical sale already recorded for this pilot",
                               order_id=old.get("order_id"), item_id=item_id, quantity_sold=0, price_each=price,
                               duplicate_prevented=True)
            if not db.try_insert_sell_order(pilot, item_id, quantity, price, task_id=tid):
                return _result(True, action_key, "DUPLICATE PREVENTED (race)", item_id=item_id,
                               quantity_sold=0, price_each=price, duplicate_prevented=True)

        # ---- the real sale ----
        response, order_id, used = "", None, "create_sell_order"
        try:
            response = await mcp.create_sell_order(pilot, item_id, quantity, price, task_id=tid)
            order_id = parse_order_id(response)
        except MCPError as e:
            if e.unknown_outcome:
                # the game may have accepted the order: keep the row (blocks duplicates) and report
                return _result(False, action_key, error=f"create_sell_order outcome UNKNOWN: {e}",
                               error_code="unknown_outcome", item_id=item_id, price_each=price)
            if e.rate_limited:
                db.release_sell_order(pilot, item_id, quantity, price, "rate limited, order not placed")
                return _result(False, action_key, error="rate limited by server, order not placed; retry later",
                               error_code="rate_limited", item_id=item_id, price_each=price)
            record("worker.step", agent=agent, task_id=tid,
                   data={"step": "create_sell_order", "error": str(e)[:200],
                         "recovery": "server rejected the order -> fallback to instant sell"})
            used = "sell"
            try:
                response = await mcp.sell(pilot, item_id, quantity, task_id=tid)
            except MCPError as e2:
                if not e2.unknown_outcome:
                    db.release_sell_order(pilot, item_id, quantity, price, f"both sell paths rejected: {str(e2)[:100]}")
                return _result(False, action_key, error=f"create_sell_order rejected ({str(e)[:120]}); "
                               f"instant sell failed: {str(e2)[:160]}", error_code=e2.code or "sell_failed",
                               item_id=item_id, price_each=price)
            sold, _, unsold = parse_instant_sale(response)
            if sold < 1:
                db.release_sell_order(pilot, item_id, quantity, price, "instant sell sold 0 (no buyers)")
                return _result(False, f"spacemolt/sell:{item_id}:{quantity}", response,
                               error=f"instant sell sold 0, {unsold} unsold (no buyers); order was not placed",
                               error_code="no_buyers", item_id=item_id, price_each=price)
        if used == "create_sell_order" and not order_id:
            # server said OK but gave no id: keep the row, treat as placed-but-unverified
            record("worker.step", agent=agent, task_id=tid, data={"step": "create_sell_order", "warning": "no order id in answer"})
        db.update_sell_order(pilot, item_id, quantity, price, order_id=order_id, status="placed")

        # ---- verify ----
        after = summarize_state(await mcp.get_status(pilot, task_id=tid))
        credits_after = after["credits"]
        gone = None
        if before_state["cargo_used"] is not None and after["cargo_used"] is not None:
            gone = after["cargo_used"] <= before_state["cargo_used"] - quantity
        if gone:
            db.update_sell_order(pilot, item_id, quantity, price, status="settled")
        delta = None
        if credits_before is not None and credits_after is not None:
            delta = int(round(credits_after - credits_before))
            if delta <= 0 and used == "create_sell_order":      # an instantly matched order pays out a moment later
                await asyncio.sleep(4)
                again = summarize_state(await mcp.get_status(pilot, task_id=tid))
                if again["credits"] is not None:
                    credits_after = again["credits"]
                    delta = int(round(credits_after - credits_before))
        ok = (order_id is not None or used == "sell") and gone is not False
        result = _result(ok, f"spacemolt_market/create_sell_order:{item_id}:{quantity}" if used == "create_sell_order"
                         else f"spacemolt/sell:{item_id}:{quantity}", response,
                         order_id=order_id, item_id=item_id, quantity_sold=quantity, price_each=price,
                         price_rule=price_source, credits_before=None if credits_before is None else int(credits_before),
                         credits_after=None if credits_after is None else int(credits_after), credits_delta=delta, credits_earned=max(0, delta) if delta is not None else 0,
                         sale_confirmed=bool(delta and delta > 0), cargo_verified=gone, sold_via=used)
        if not ok:
            result["error"] = ("order accepted but cargo did not decrease; check the game state"
                               if order_id else "no order id returned")
        return result
    except MCPError as e:
        return _result(False, action_key, error=f"{type(e).__name__}: {e}", error_code=e.code or "mcp_error",
                       item_id=item_id)
    except ValueError as e:
        return _result(False, action_key, error=f"invalid params: {e}", error_code="invalid_params", item_id=item_id)


class TradingWorker(BaseWorker):
    role = "trading"
    allowed_objectives = ("sell", "travel", "status")
    task_timeout = 220

    def validate(self, task):
        err = super().validate(task)
        if err:
            return err
        c = task["constraints"]
        if task["objective"] == "sell":
            if not isinstance(c.get("item_id"), str) or not c["item_id"]:
                return "sell needs constraints.item_id (string)"
            try:
                if int(c.get("quantity", 0)) < 1:
                    return "sell needs constraints.quantity >= 1"
            except (TypeError, ValueError):
                return "constraints.quantity must be a whole number"
            if c.get("sell_price") is not None:
                try:
                    if int(c["sell_price"]) < 1:
                        return "constraints.sell_price must be >= 1"
                except (TypeError, ValueError):
                    return "constraints.sell_price must be a whole number"
        if task["objective"] == "travel" and not c.get("target_id"):
            return "travel needs constraints.target_id"
        return None

    async def on_interrupted(self, task_row):
        # A sell that died half-way: we do NOT know if the game already sold. Never guess, never re-sell blindly.
        # (A re-run of the SAME task is still safe because execute_sale() checks the SQLite guard first.)
        if task_row.get("objective") == "sell":
            c = task_row.get("constraints", {})
            rows = [r for r in db.list_sell_orders(c.get("pilot")) if r.get("task_id") == task_row["task_id"]]
            if rows and not rows[0].get("order_id"):
                return self.fail_result("interrupted earlier, outcome unknown; coordinator must observe and create a NEW task",
                                        "spacemolt_market/create_sell_order")
        return None

    async def perform(self, task):
        c, tid = task["constraints"], task["task_id"]
        pilot = c["pilot"]
        if task["objective"] == "status":
            text = await self.mcp.get_status(pilot, task_id=tid)
            return _result(True, "spacemolt/status", text)
        if task["objective"] == "travel":
            text = await self.mcp.travel_and_wait(pilot, c["target_id"], task_id=tid)
            return _result(True, f"spacemolt/travel:{c['target_id']}", text)
        return await execute_sale(self.mcp, self.config, pilot, c["item_id"], int(c["quantity"]), tid, c,
                                  agent="trading")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--config", default=None)
    p.add_argument("--port", type=int, default=None)
    args = p.parse_args()
    config = load_config(args.config)
    db.set_db_path(config.get("db_path", db.DB_PATH))
    db.init_db()
    mcp = MCPClient(config["mcp_url"], agent="trading")
    mcp.preload_passwords(config["pilots"])
    serve("trading", TradingWorker(mcp, config), args.port or config["workers"]["trading"]["port"])


if __name__ == "__main__":
    main()
