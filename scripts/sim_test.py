"""Offline end-to-end test against the SIMULATED game (scripts/fake_game.py). No real game, no Groq, no passwords.
Run from the project root:   python -m scripts.sim_test
It runs in a temporary working folder so your real logs/ and SQLite files are not touched.
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TMP = Path(tempfile.mkdtemp(prefix="mas_sim_"))
os.chdir(TMP)                                    # logs/ and sqlite files go here
os.environ["FAKE_GAME_STATE"] = str(TMP / "game.json")
os.environ.pop("GROQ_API_KEY", None)
import dotenv                                              # noqa: E402
dotenv.load_dotenv = lambda *a, **k: False                 # tests must NEVER read your real .env / call real Groq

from agents import mcp_client, planner                      # noqa: E402
from agents.mcp_client import (MCPClient, compute_sell_price, parse_market_row, parse_mine_result,  # noqa: E402
                               summarize_state)
from memory import db                                       # noqa: E402
from scripts import fake_game                               # noqa: E402

fake_game.install()
db.set_db_path(str(TMP / "mas.sqlite3"))
db.init_db()
PASS = []


def ok(name):
    PASS.append(name)
    print(f"[PASS] {name}")


def reset_game(**over):
    fake_game.save({**fake_game.DEFAULT, **over})


def config(**extra):
    c = json.load(open(ROOT / "config.example.json"))
    c["pilots"] = ["AI26-EA-A"]
    c.update(extra)
    return c


def mk(role):
    from agents.mining_worker import MiningWorker
    from agents.trading_worker import TradingWorker
    c = config()
    mcp = MCPClient(c["mcp_url"], agent=role)
    return (MiningWorker if role == "mining" else TradingWorker)(mcp, c)


def task(role, objective, **constraints):
    import uuid
    return {"task_id": str(uuid.uuid4()), "mission_id": "m-" + uuid.uuid4().hex[:6], "objective": objective,
            "assignee": role, "constraints": {"pilot": "AI26-EA-A", **constraints}, "status": "pending", "result": {}}


# --------------------------------------------------------------------------------------------
def test_parsers():
    real = ("AI26-EA-PRACTICE1 [nebula] | 250cr | Haven\nShip: Prospect (prospect) | Hull: 95/95 | Shield: 50/50 (+1/tick) | Armor: 4 | Speed: 1\n"
            "Fuel: 128/130 | Cargo: 1/110 | CPU: 4/13 | Power: 10/26\nDocked at: grand_exchange_station\n"
            "Resources (5):\nresource\trichness\tremaining\tsupports_power\tworkable\nIron Ore\t75\t70\t1\tyes\nCopper Ore\t65\t10\t1\tyes\n")
    s = summarize_state(real)
    assert s["credits"] == 250 and s["fuel"] == 128 and s["docked"] and s["docked_at"] == "grand_exchange_station"
    assert s["ore"] == 1 and s["ore_source"] == "cargo_line", s          # NOT 80 from the Resources table
    assert summarize_state(real.replace("Cargo: 1/110", "Cargo: 0/110"))["ore"] == 0
    withitems = real + "\nCargo (2):\nCopper Ore (copper_ore): 3\nIron Ore: 2\n\nNearby players (1):\n"
    s = summarize_state(withitems)
    assert s["cargo"] == {"copper_ore": 3, "iron_ore": 2} and s["ore"] == 5, s
    tab = real + "\nCargo:\nitem_id\tname\tquantity\ncopper_ore\tCopper Ore\t4\n"
    assert summarize_state(tab)["cargo"] == {"copper_ore": 4}
    transit = real.replace("Docked at: grand_exchange_station", "In transit: traveling to Commerce Fields (commerce_fields), arrives tick 2455726")
    t = summarize_state(transit)
    assert t["in_transit"] and t["in_transit_to"] == "commerce_fields" and not t["docked"]
    assert mcp_client.MCPClient.is_at(s, "grand_exchange") and mcp_client.MCPClient.is_at(s, "grand_exchange_station")
    assert not mcp_client.MCPClient.is_at(s, "commerce_fields") and not mcp_client.MCPClient.is_at(t, "commerce_fields")
    m = parse_mine_result("Mined 1 Copper Ore.\nDeposit: 5 units (100% depleted)\nXP: mining +1, piloting +1\n")
    assert m["quantity"] == 1 and m["item_id"] == "copper_ore" and m["depleted"] and m["deposit_units"] == 5
    mk_text = fake_game.market_text({**fake_game.DEFAULT})
    assert parse_market_row(mk_text, "copper_ore") == {"best_sell": None, "best_buy": 12, "sell_qty": 0, "buy_qty": 40}
    assert parse_market_row(mk_text, "antimatter_torpedoes")["buy_qty"] == 1397
    assert compute_sell_price(12, None, 10, 1) == 13 and compute_sell_price(12, None, 10, 0) == 12
    assert compute_sell_price(5, None, 10, 1) == 10 and compute_sell_price(None, None, 10) == 10
    assert compute_sell_price(12, 12, 10, 1) == 12            # never above the cheapest seller
    assert mcp_client.extract_session_id(None, "Logged in.\nSession ID: " + "ab12" * 8 + "\nx") == "ab12" * 8
    assert mcp_client.parse_order_id("Sell order: 1 Copper Ore at 10cr each. Order ID: ord-123.") == "ord-123"
    assert mcp_client.parse_order_id("Sell order: 2 Copper Ore (copper_ore) at 10cr each. CONSOLIDATED into existing order abc123def.") == "abc123def"
    ok("parsers: ore from Cargo line (not Resources), cargo items, in-transit, mine result, market row, price rule, order id")


async def test_mining_pipeline():
    reset_game()
    w = mk("mining")
    t = task("mining", "mine", quantity=5, target_id="commerce_fields", dock_id="grand_exchange_station",
             sell_price=10)
    final = await w.handle(t)
    r = final["result"]
    assert final["status"] == "completed", r
    assert r["success"] and r["ore_mined"] == 5, r                  # two mine calls: 3 + 2
    assert r["order_id"] and r["credits_earned"] == 5 * 12 - 1 and r["price_each"] == 12, r
    g = fake_game.load()
    assert g["cargo"] == {} and g["docked"] and g["credits"] == 250 - 1 + 60, g
    assert g["calls"]["undock"] == 1 and g["calls"]["mine"] == 2 and g["calls"]["dock"] == 1
    assert db.list_sell_orders("AI26-EA-A")[0]["status"] == "settled"
    ok("mining worker: undock -> travel_and_wait -> mine x2 -> travel -> dock -> create_sell_order -> credits up")

    # second trip: same item/qty/price as before -> must be allowed again (previous sale settled)
    g["deposit"] = 5
    fake_game.save(g)
    final = await w.handle(task("mining", "mine", quantity=5, target_id="commerce_fields", sell_price=10))
    assert final["result"]["success"] and not final["result"]["sales"][0].get("duplicate_prevented"), final["result"]
    assert len(db.list_sell_orders("AI26-EA-A")) == 1
    ok("repeat trip with identical order key is allowed after the first sale settled (archived, not lost)")


async def test_tolerances():
    # no_resources: deposit empty -> structured failure, ship ends where it is, nothing sold
    reset_game(deposit=0)
    w = mk("mining")
    final = await w.handle(task("mining", "mine", quantity=5, target_id="commerce_fields"))
    assert final["status"] == "failed" and final["result"]["error_code"] == "no_resources", final["result"]
    ok("no_resources handled gracefully (structured failed result)")

    # already at the mine site + already docked at station + in_transit + 429 while waiting
    reset_game(location="commerce_fields", docked=False, inject_429_on_status=3)
    final = await w.handle(task("mining", "mine", quantity=4, target_id="commerce_fields"))
    assert final["status"] == "completed", final["result"]
    g = fake_game.load()
    assert g["calls"].get("travel", 0) == 2 and g["calls"].get("undock", 0) == 0, g["calls"]
    # (1st travel answered "already_at_poi" -> tolerated, 2nd = real trip to the station)
    ok("already-at-site (server says already_at_poi), 429 on status -> sleep+retry, no crash, task completes")

    reset_game()
    mcpc = MCPClient("x", agent="t")
    assert "Already docked" in await mcpc.dock("AI26-EA-A")
    reset_game(docked=False, location="grand_exchange")
    assert "Not docked" in await mcpc.undock("AI26-EA-A")
    reset_game()                                                      # docked at the station of that POI
    await mcpc.travel_and_wait("AI26-EA-A", "grand_exchange")         # already there: no travel call, no undock
    assert fake_game.load()["calls"].get("travel", 0) == 0 and fake_game.load()["calls"].get("undock", 0) == 0
    ok("already_docked / not_docked tolerated; strict already-there check skips travel")

    # fuel safety (deterministic)
    reset_game(fuel=5)
    final = await w.handle(task("mining", "mine", quantity=5, target_id="commerce_fields"))
    assert final["status"] == "failed" and "unsafe" in final["result"]["error"] and fake_game.load()["calls"].get("travel", 0) == 0
    ok("fuel < min_fuel: worker refuses, no game action taken")

    # invalid params
    final = await w.handle(task("mining", "mine", quantity=0))
    assert final["status"] == "failed" and "invalid task" in final["result"]["error"]
    final = await mk("trading").handle(task("trading", "sell", item_id="copper_ore", quantity="abc"))
    assert final["status"] == "failed"
    ok("invalid parameters rejected before any game call")


async def test_trading_and_guard():
    tw = mk("trading")
    reset_game(cargo={"copper_ore": 5})
    t1 = task("trading", "sell", item_id="copper_ore", quantity=5, sell_price=10)
    f1 = await tw.handle(t1)
    r1 = f1["result"]
    assert f1["status"] == "completed" and r1["order_id"] and r1["price_each"] == 12 and r1["sale_confirmed"], r1
    ok("trading worker: create_sell_order, price = best_buy rule, returns order_id")

    # same task replayed (A2A retry / restart): cached, game NOT called again
    n = fake_game.load()["calls"]["create_sell_order"]
    f1b = await tw.handle(dict(t1))
    assert f1b["status"] == "completed" and fake_game.load()["calls"]["create_sell_order"] == n
    ok("same task_id replay -> cached result, no second sale")

    # NEW task, same pilot/item/qty/price while an UNSETTLED row exists and ore is not in cargo -> blocked
    db.update_sell_order("AI26-EA-A", "copper_ore", 5, 12, status="placed")
    reset_game(cargo={})
    db_calls = fake_game.load()["calls"].get("create_sell_order", 0)
    f2 = await tw.handle(task("trading", "sell", item_id="copper_ore", quantity=5, sell_price=10))
    assert f2["result"].get("error_code") == "not_enough_cargo" or f2["result"].get("duplicate_prevented"), f2["result"]
    assert fake_game.load()["calls"].get("create_sell_order", 0) == db_calls
    ok("no ore in cargo -> sale refused before calling the game")

    # explicit duplicate: row exists (placed), cargo has ore again but only after it was released? -> evidence rule
    reset_game(cargo={"copper_ore": 5})
    db.update_sell_order("AI26-EA-A", "copper_ore", 5, 12, status="placed")
    assert db.try_insert_sell_order("AI26-EA-A", "copper_ore", 5, 12) is False
    ok("db.try_insert_sell_order returns False for an identical sale")

    # unknown outcome on timeout: never retried inside the call, row stays reserved
    reset_game(cargo={"copper_ore": 3}, timeout_on_order=True)
    f3 = await tw.handle(task("trading", "sell", item_id="copper_ore", quantity=3, sell_price=10))
    assert f3["status"] == "failed" and f3["result"]["error_code"] == "unknown_outcome", f3["result"]
    assert fake_game.load()["calls"]["create_sell_order"] == 1
    assert db.get_sell_order("AI26-EA-A", "copper_ore", 3, 12)["status"] == "pending"
    ok("timeout on create_sell_order -> NOT retried, outcome UNKNOWN reported, guard row kept")
    # next cycle: coordinator observes the ore is still in the cargo -> evidence -> new task may sell
    f4 = await tw.handle(task("trading", "sell", item_id="copper_ore", quantity=3, sell_price=10))
    assert f4["status"] == "completed" and f4["result"]["order_id"], f4["result"]
    ok("unknown-outcome row released only because the ore is provably still in the cargo")

    # server rejects create_sell_order -> instant-sell fallback; sold 0 is NOT success
    reset_game(cargo={"copper_ore": 2}, reject_orders=True)
    f5 = await tw.handle(task("trading", "sell", item_id="copper_ore", quantity=2, sell_price=10))
    assert f5["status"] == "completed" and f5["result"]["sold_via"] == "sell", f5["result"]
    reset_game(cargo={"copper_ore": 2}, reject_orders=True, no_buyers=True)
    f6 = await tw.handle(task("trading", "sell", item_id="copper_ore", quantity=2, sell_price=10))
    assert f6["status"] == "failed" and f6["result"]["error_code"] == "no_buyers", f6["result"]
    ok("fallback to instant sell only after rejection; 'Sold 0 ... no buyers' is a failure")


async def test_planner():
    c = {"min_fuel": 10, "max_cargo": 50, "sell_threshold_ore": 10}
    s = {"fuel": 100, "ore": 0, "cargo_used": 0, "workers_up": {"mining": True, "trading": True}}
    assert planner.safety_check({"action": "sell"}, s, c)["action"] == "mine"
    assert planner.safety_check({"action": "mine"}, {**s, "fuel": 3}, c)["action"] == "abort"
    assert planner.safety_check({"action": "mine"}, {**s, "cargo_used": 60, "ore": 60}, c)["action"] == "sell"
    r = await planner.plan({**s, "ore": 0}, c)
    assert r["action"] == "mine" and r["source"] == "fallback"

    # LLM path with a mocked Groq: budget reserve/complete + llm.plan event + safety override of a bad LLM choice
    os.environ["GROQ_API_KEY"] = "test-not-a-real-key"
    answers = ['{"action": "sell", "reason": "ore is valuable"}', '{"action": "mine", "reason": "ok"}',
               "this is not json"]

    def fake_groq(messages):
        text = answers.pop(0)
        return types.SimpleNamespace(usage=types.SimpleNamespace(prompt_tokens=100, completion_tokens=20),
                                     choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=text))])
    planner._call_groq = fake_groq
    import scripts.budget as budget
    r1 = await planner.plan({**s, "ore": 0}, c)               # LLM says sell with no ore -> safety override
    assert r1["action"] == "mine" and r1["source"] == "safety", r1
    used = budget.usage(budget.connection())
    assert used["requests"] == 1 and used["tokens"] == 120, used
    events = [json.loads(l) for l in open("logs/events.jsonl")]
    assert any(e["event"] == "llm.plan" and e["data"]["rationale"] for e in events)
    assert any(e["event"] == "plan.override" for e in events)
    ok("planner: budget reserve/complete, llm.plan with rationale, LLM 'sell' with empty cargo overridden to mine")
    r2 = await planner.plan({**s, "ore": 0}, c)               # 2nd call inside the 60s window -> allowed (cap is 2)
    assert r2["source"] == "llm"
    r3 = await planner.plan({**s, "ore": 0}, c)               # 3rd call inside 60s -> budget refuses -> fallback
    assert r3["source"] == "fallback" and "budget" in r3["reason"], r3
    ok("planner: 2 requests / rolling minute enforced, deterministic fallback when refused")
    rec = await planner.plan_recovery({"pilot": "A", "consecutive_failures": 3, "last_error": "unsafe: fuel 5", "state": {}})
    assert rec["action"] == "abort"
    os.environ.pop("GROQ_API_KEY")


async def test_e2e_a2a():
    """Real A2A: two worker PROCESSES + the real Coordinator, simulated game."""
    from agents.coordinator import Coordinator
    reset_game(cargo={"copper_ore": 5})          # cycle 1 -> sell (trading worker), cycles 2-3 -> mine (mining worker)
    c = config(db_path=str(TMP / "e2e.sqlite3"))
    c["workers"] = {"mining": {"url": "http://127.0.0.1:19999", "port": 19999},
                    "trading": {"url": "http://127.0.0.1:19998", "port": 19998}}
    c["loop"] = {"interval_seconds": 1, "max_observation_age_seconds": 90, "worker_timeout_seconds": 60, "max_cycles": 3}
    c["gameplay"]["sell_threshold_ore"] = 4
    cfg_path = TMP / "cfg.json"
    cfg_path.write_text(json.dumps(c))
    code = ("import scripts.fake_game as f; f.install(); import sys; "
            "from agents.%s_worker import main; main()")
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    procs = [subprocess.Popen([sys.executable, "-c", code % r, "--config", str(cfg_path)], env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) for r in ("mining", "trading")]
    try:
        coord = Coordinator(c)
        for _ in range(40):
            if await coord.ping("mining", 1) and await coord.ping("trading", 1):
                break
            await asyncio.sleep(0.5)
        else:
            raise AssertionError("workers did not start: " + b"".join(p.stderr.read(2000) for p in procs if p.poll() is not None).decode())
        db.set_db_path(c["db_path"])
        await coord.run()
        tasks = db.list_tasks("completed")
        assert len(tasks) == 3, [(t["objective"], t["status"], t["result"]) for t in db.list_tasks("failed")]
        assert {t["assignee"] for t in tasks} == {"mining", "trading"}, tasks
        t0 = json.loads(next(t for t in tasks if t["objective"] == "mine")["constraints"])
        assert {"pilot", "quantity", "target_id", "dock_id", "sell_price"} <= set(t0), t0
        assert t0["target_id"] == "commerce_fields" and t0["dock_id"] == "grand_exchange_station"
        g = fake_game.load()
        assert g["credits"] > 250, g
        events = [json.loads(l) for l in open("logs/events.jsonl")]
        names = {e["event"] for e in events}
        assert {"a2a.received", "a2a.response", "task.assigned", "task.result", "decision", "price.decision"} <= names, names
        raw = open("logs/events.jsonl").read()
        assert "0" * 32 not in raw and "password" not in raw.lower().replace('"password": "[redacted]"', "")
        ok(f"E2E over real A2A (2 worker processes): {len(tasks)} tasks completed, credits 250 -> {g['credits']:.0f}, secrets not logged")

        # worker down -> deterministic recovery, no crash, no task created
        procs[0].terminate()
        procs[0].wait()
        before = len(db.list_tasks("completed")) + len(db.list_tasks("failed")) + len(db.list_tasks("pending"))
        reset_game()
        coord2 = Coordinator({**c, "loop": {**c["loop"], "max_cycles": 1}})
        await coord2.run()
        after = len(db.list_tasks("completed")) + len(db.list_tasks("failed")) + len(db.list_tasks("pending"))
        events = [json.loads(l) for l in open("logs/events.jsonl")]
        assert after == before and any(e["event"] == "worker.unreachable" for e in events)
        assert any(e["event"] == "recovery" and "unreachable" in json.dumps(e["data"]) for e in events)
        ok("missing worker: A2A ping fails -> backoff -> recovery plan recorded, nothing sent, no crash")
    finally:
        for p in procs:
            p.terminate()


async def main():
    test_parsers()
    await test_mining_pipeline()
    await test_tolerances()
    await test_trading_and_guard()
    await test_planner()
    await test_e2e_a2a()
    print(f"\nSIM TEST PASS ({len(PASS)} checks)   [work folder: {TMP}]")


if __name__ == "__main__":
    asyncio.run(main())
