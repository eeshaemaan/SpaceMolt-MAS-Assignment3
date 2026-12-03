"""Offline SIMULATION of the SpaceMolt MCP server, shaped after the REAL answers you captured
(status text, in_transit errors, already_docked, no_resources, "Mined 1 ... 100% depleted",
create_sell_order text, 429). Used ONLY by scripts/sim_test.py to test the code without the real game.
It is NOT the game and must never be used for the assessed run.

install() patches MCPClient so no network is used. Game state lives in a JSON file (env FAKE_GAME_STATE)
so the coordinator and the two worker PROCESSES see the same world.
"""
import json
import os
import re
from pathlib import Path

from agents import mcp_client
from agents.mcp_client import MCPError

STATE_FILE = lambda: os.environ.get("FAKE_GAME_STATE", "logs/fake_game_state.json")  # noqa: E731

DEFAULT = {"credits": 250, "fuel": 130, "cargo": {}, "location": "grand_exchange", "docked": True,
           "transit_to": None, "transit_polls": 0, "deposit": 5, "deposit_total": 5, "calls": {}, "orders": [],
           "inject_429_on_status": 0, "market_buy": 12, "market_sell": None, "no_buyers": False,
           "reject_orders": False, "timeout_on_order": False, "refill_deposit": True}


def load():
    p = Path(STATE_FILE())
    if not p.exists():
        return dict(DEFAULT)
    return {**DEFAULT, **json.loads(p.read_text())}


def save(s):
    p = Path(STATE_FILE())
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(s))


def err(code, msg):
    return True, f"Error: {code}: {msg}", None


def status_text(s):
    used = sum(s["cargo"].values())
    lines = ["AI26-EA-A [nebula] | %dcr | Haven" % s["credits"],
             "Ship: Prospect (prospect) | Hull: 95/95 | Shield: 50/50 (+1/tick) | Armor: 4 | Speed: 1",
             "Fuel: %d/130 | Cargo: %d/110 | CPU: 4/13 | Power: 10/26" % (s["fuel"], used),
             "Personnel: crew 1 fit + 0 injured / 1 (minimum 1) | marines 0 fit + 0 injured / 0 | efficiency 100%"]
    if s["transit_to"]:
        lines.append("In transit: traveling to X (%s), arrives tick 2455726" % s["transit_to"])
    elif s["docked"]:
        lines.append("Docked at: grand_exchange_station")
    lines += ["Security: Maximum Security (empire capital)", "Connections: market_prime, traders_rest",
              "Resources (5):", "resource\trichness\tremaining\tsupports_power\tworkable",
              "Iron Ore\t75\t70\t1\tyes", "Copper Ore\t65\t10\t1\tyes", "",
              "Nearby players (2):", "name\tship\tfaction\tcombat\tstatus", "Bob\tProspect (prospect)\t\t\tdocked"]
    return "\n".join(lines)


def market_text(s):
    buy = "%dcr" % s["market_buy"] if s["market_buy"] else ""
    sell = "%dcr" % s["market_sell"] if s["market_sell"] else ""
    return ("Market summary at Grand Exchange Station (3 items):\n"
            "category\titem_id\titem_name\tbest_sell\tbest_buy\tspread\tsell_qty\tbuy_qty\n"
            "ammo\tantimatter_torpedoes\tAntimatter Torpedoes\t\t325cr\t\t0\t1,397\n"
            "ore\tcopper_ore\tCopper Ore\t%s\t%s\t\t0\t40\n"
            "ore\tiron_ore\tIron Ore\t\t9cr\t\t0\t12\n" % (sell, buy))


def handle(tool, args):
    """Returns (is_error, text, structured) like MCPClient._raw_call."""
    s = load()
    action = args.get("action")
    s["calls"][action] = s["calls"].get(action, 0) + 1
    out = _dispatch(s, tool, action, args)
    save(s)
    return out


def _dispatch(s, tool, action, args):
    if action == "get_status":
        if s["inject_429_on_status"] > 0:
            s["inject_429_on_status"] -= 1
            save(s)
            raise MCPError("HTTPStatusError: Client error '429 Too Many Requests'")
        if s["transit_to"]:                      # the trip needs a few polls before the ship arrives
            s["transit_polls"] -= 1
            text = status_text(s)
            if s["transit_polls"] <= 0:
                s["location"], s["transit_to"], s["docked"] = s["transit_to"], None, False
            return False, text, None
        return False, status_text(s), None
    if s["transit_to"]:
        return err("in_transit", "Your ship is mid-travel to X (~10s until arrival). Wait for the travel to complete, then resubmit this command.")
    if action == "travel":
        if s["docked"]:
            return err("docked", "You must undock before traveling.")
        if s["location"] == args["id"]:
            return err("already_at_poi", "You are already at that location")
        s["transit_to"], s["transit_polls"] = args["id"], 2
        return False, "In transit: traveling to X (%s), arrives tick 2455726" % args["id"], None
    if action == "undock":
        if not s["docked"]:
            return err("not_docked", "Not docked")
        s["docked"] = False
        return False, "Undocked from station.", None
    if action == "dock":
        if s["docked"]:
            return err("already_docked", "Already docked")
        if s["location"] != "grand_exchange":
            return err("no_station", "No station here")
        s["docked"] = True
        if s["refill_deposit"]:
            s["deposit"] = s["deposit_total"]                       # the belt regrows while we are away
        return False, "Docked at Grand Exchange Station.\n", None
    if action == "mine":
        if s["docked"] or s["location"] != "commerce_fields" or s["deposit"] <= 0:
            return err("no_resources", "Nothing to mine here")
        n = min(int(args.get("quantity", 1)), s["deposit"], 3)    # at most 3 ore per call
        s["deposit"] -= n
        s["cargo"]["copper_ore"] = s["cargo"].get("copper_ore", 0) + n
        pct = int(100 * (s["deposit_total"] - s["deposit"]) / s["deposit_total"])
        return False, "Mined %d Copper Ore.\nDeposit: %d units (%d%% depleted)\nXP: mining +1\n" % (n, s["deposit"], pct), None
    if action == "view_market":
        if not s["docked"]:
            return err("not_docked", "You must be docked at a station to perform this action.")
        return False, market_text(s), None
    if action == "create_sell_order":
        if not s["docked"]:
            return err("not_docked", "You must be docked at a station to perform this action.")
        if s["reject_orders"]:
            return err("invalid_order", "Order rejected")
        if s["timeout_on_order"]:
            s["timeout_on_order"] = False
            save(s)
            raise MCPError("TimeoutError: ")
        item, q, price = args["item_id"], int(args["quantity"]), int(args["price_each"])
        if s["cargo"].get(item, 0) < q:
            return err("insufficient_items", "not enough items")
        s["cargo"][item] -= q
        if s["cargo"][item] == 0:
            del s["cargo"][item]
        s["credits"] -= 1                                          # listing fee
        oid = "%032x" % (len(s["orders"]) + 1)
        s["orders"].append({"item": item, "q": q, "price": price, "oid": oid})
        if s["market_buy"] and price <= s["market_buy"]:           # matches a standing bid -> instant fill
            s["credits"] += q * price
        return False, "Sell order: %d Copper Ore (%s) at %dcr each (fee: 1cr). Order ID: %s." % (q, item, price, oid), None
    if action == "sell":
        item, q = args["id"], int(args["quantity"])
        if s["no_buyers"] or not s["market_buy"]:
            return False, "Sold 0 Copper Ore for 0cr. %d unsold (no buyers)." % q, None
        s["cargo"][item] -= q
        s["credits"] += q * s["market_buy"]
        return False, "Sold %d Copper Ore for %dcr." % (q, q * s["market_buy"]), None
    return err("unknown_action", 'unknown action "%s"' % action)


def install():
    """Patch MCPClient: no network, no passwords, no sleeping."""
    async def _ensure_session(self, username, task_id):
        return "0" * 32

    async def _raw_call(self, username, tool, args):
        return handle(tool, args)

    async def _reset(self, username):
        return None

    mcp_client.MCPClient._ensure_session = _ensure_session
    mcp_client.MCPClient._raw_call = _raw_call
    mcp_client.MCPClient._reset = _reset
    mcp_client.MCPClient.preload_passwords = lambda self, usernames: None
    mcp_client.RATE_LIMIT_SLEEP = 0.2
    _orig = mcp_client.MCPClient.__init__

    def _init(self, *a, **k):
        k["min_interval"] = 0.0
        _orig(self, *a, **k)
    mcp_client.MCPClient.__init__ = _init

    async def fast_wait(self, username, max_wait=45, task_id=None, poll=3):
        return await _orig_wait(self, username, max_wait=max_wait, task_id=task_id, poll=0.05)
    _orig_wait = mcp_client.MCPClient.wait_until_arrived
    mcp_client.MCPClient.wait_until_arrived = fast_wait
