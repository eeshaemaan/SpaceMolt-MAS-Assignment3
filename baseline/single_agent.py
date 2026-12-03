"""BASELINE: one simple script. NO A2A, NO LLM, NO SQLite memory, ONE process.
Loop (same deterministic safety checks as the MAS):
    get_status -> safety (fuel, cargo) -> undock/travel to mine site -> mine -> travel to exchange -> dock
    -> create_sell_order (price = best_buy + markup, capped by best_sell, >= min base value) -> verify
Logs to logs/baseline_events.jsonl and prints a summary (ore mined, credits, time) for the report.
WARNING: this plays the real game and raises that pilot's public counters.
Run it on a PRACTICE pilot (not on the two assessed pilots), then compare results in your report.
Run:  python -m baseline.single_agent --pilot YOUR_PRACTICE_PILOT --iterations 10
"""
import argparse
import asyncio
import time

from dotenv import load_dotenv
load_dotenv()

from agents.config import load_config
from agents.mcp_client import (MCPClient, MCPError, compute_sell_price, parse_market_row, parse_mine_result,
                               parse_order_id, summarize_state)
from scripts.evidence import record

LOG = "logs/baseline_events.jsonl"
MINE_SITE, DOCK_POI, DOCK_ID, ORE = "commerce_fields", "grand_exchange", "grand_exchange_station", "copper_ore"
MIN_PRICE = {"copper_ore": 10, "iron_ore": 8, "default": 5}


def log(event, **data):
    record(event, agent="baseline", data=data, path=LOG)


async def one_iteration(mcp, pilot, i, config, sold_keys):
    """One full mine-and-sell trip. Returns (ore_mined, credits_gained)."""
    gp, safety = config["gameplay"], config.get("safety", {})
    pricing = config.get("pricing", {}) or {}
    markup = int(pricing.get("markup", 0))
    min_price = {**MIN_PRICE, **(pricing.get("min_price", {}) or {})}
    site, dock_poi, dock_id = gp.get("mine_target_id") or MINE_SITE, gp.get("dock_poi_id") or DOCK_POI, gp.get("dock_id") or DOCK_ID

    before = summarize_state(await mcp.get_status(pilot))
    # ---- same deterministic safety checks as the MAS ----
    if before["fuel"] is not None and before["fuel"] < safety.get("min_fuel", 0):
        log("baseline.abort", iteration=i, reason=f"fuel {before['fuel']:g} below min_fuel")
        return 0, 0
    if before["cargo_used"] is not None and before["cargo_used"] >= safety.get("max_cargo", 10 ** 9):
        log("baseline.cargo_full", iteration=i, cargo=before["cargo_used"])

    # ---- mine (skipped when the hold is already full) ----
    mined, item = 0, None
    if not (before["cargo_used"] is not None and before["cargo_used"] >= safety.get("max_cargo", 10 ** 9)):
        try:
            await mcp.travel_and_wait(pilot, site)
        except MCPError as e:
            log("baseline.error", iteration=i, step="travel_to_site", error=str(e)[:200], recovery="try to mine anyway")
        try:
            text = await mcp.mine(pilot, gp["mine_quantity"], target_id=site)
            info = parse_mine_result(text)
            mined, item = info["quantity"], info["item_id"]
            log("baseline.mine", iteration=i, ore_gained=mined, depleted=info["depleted"])
        except MCPError as e:
            log("baseline.error", iteration=i, step="mine", code=e.code, error=str(e)[:200],
                recovery="continue and sell what is in the hold" if e.code == "no_resources" else "skip mining")

    after_mine = summarize_state(await mcp.get_status(pilot))
    carried = int(after_mine["ore"] or 0)
    if carried < 1:                                   # never sell what we do not have
        log("baseline.nothing_to_sell", iteration=i)
        return mined, 0
    item = item or next((k for k in after_mine["cargo"] if "ore" in k), None) or ORE

    # ---- go to the exchange and dock ----
    try:
        await mcp.travel_and_wait(pilot, dock_poi)
    except MCPError as e:
        log("baseline.error", iteration=i, step="travel_to_station", error=str(e)[:200], recovery="try dock anyway")
    await mcp.dock(pilot, dock_id)
    docked = summarize_state(await mcp.get_status(pilot))

    # ---- deterministic price + in-process duplicate guard + create_sell_order ----
    row = None
    try:
        row = parse_market_row(await mcp.view_market(pilot), item)
    except MCPError as e:
        log("baseline.error", iteration=i, step="view_market", error=str(e)[:200], recovery="use min price")
    floor = int(min_price.get(item, min_price["default"]))
    price = compute_sell_price(row["best_buy"], row["best_sell"], floor, markup) if row else floor
    key = (item, carried, price, i)                    # one sale per iteration per cargo; never re-sell the same cargo
    if key in sold_keys:
        log("baseline.duplicate_prevented", iteration=i, key=str(key))
        return mined, 0
    sold_keys.add(key)
    credits_before = docked["credits"]
    try:
        answer = await mcp.create_sell_order(pilot, item, carried, price)
    except MCPError as e:
        log("baseline.error", iteration=i, step="create_sell_order", error=str(e)[:300], unknown_outcome=e.unknown_outcome)
        if e.unknown_outcome or e.rate_limited:
            return mined, 0                            # never retry a mutating call whose outcome is unknown
        try:                                           # fallback: instant sell (only if the order was REJECTED)
            answer = await mcp.sell(pilot, item, carried)
            log("baseline.instant_sell", iteration=i, answer=answer[:200])
        except MCPError as e2:
            log("baseline.error", iteration=i, step="instant_sell", error=str(e2)[:300])
            return mined, 0
    final = summarize_state(await mcp.get_status(pilot))
    gained = None if (credits_before is None or final["credits"] is None) else final["credits"] - credits_before
    log("baseline.sell", iteration=i, item=item, quantity=carried, price_each=price, order_id=parse_order_id(answer),
        credits_gained=gained, cargo_after=final["cargo_used"])
    return mined, int(max(0, gained or 0))


async def main(pilot, iterations, config):
    mcp = MCPClient(config["mcp_url"], agent="baseline", log_path=LOG)
    mcp.preload_passwords([pilot])
    mined_total = earned_total = errors = 0
    started = time.time()
    sold_keys = set()
    try:
        for i in range(1, iterations + 1):
            try:
                mined, earned = await one_iteration(mcp, pilot, i, config, sold_keys)
                mined_total += mined
                earned_total += earned
            except (MCPError, ValueError) as e:
                errors += 1
                log("baseline.error", iteration=i, step="iteration", error=str(e)[:300])
            await asyncio.sleep(5)                     # small pause between trips (server rate limit)
    finally:
        await mcp.aclose()
    elapsed = time.time() - started
    log("baseline.summary", iterations=iterations, ore_mined=mined_total, credits_earned=earned_total, errors=errors,
        elapsed_seconds=round(elapsed, 1), credits_per_hour=round(earned_total / elapsed * 3600, 1) if elapsed else 0)
    print(f"[baseline] iterations={iterations} ore_mined={mined_total} credits_earned={earned_total} "
          f"errors={errors} elapsed={elapsed:.0f}s")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--pilot", required=True)
    p.add_argument("--iterations", type=int, default=10)
    p.add_argument("--config", default=None)
    a = p.parse_args()
    asyncio.run(main(a.pilot, a.iterations, load_config(a.config)))
