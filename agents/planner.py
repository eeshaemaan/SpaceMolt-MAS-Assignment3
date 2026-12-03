"""LLM planner (Groq). The LLM is used ONLY for three things:
    plan()           -> next strategic action  {"action": "mine|sell|travel|abort", ...}
    assess_market()  -> how aggressive the sell price markup should be (0..3 cr above the best bid)
    plan_recovery()  -> what to do after failures {"action": "retry|wait|abort", "wait_cycles": 0..5}

Guarantees (all plain code, the LLM can never skip them):
- Every LLM call: scripts.budget.reserve() BEFORE (refuses at 300 requests / 250k tokens / 2 per rolling
  60s) and scripts.budget.complete() AFTER (success or failure). Usage is also written to SQLite (llm_usage).
- No key / no budget / HTTP error / invalid answer  ->  deterministic fallback rule.
- Safety overrides run AFTER the LLM:
    * never plan a sell if the cargo holds no ore
    * never plan mine/travel if fuel < min_fuel
    * never plan mine if the cargo is full
- Every decision is logged as an `llm.plan` event (rationale included) or `plan.fallback` / `plan.override`.
"""
import asyncio
import json
import os
import re

from memory import db
from scripts.budget import complete, reserve
from scripts.evidence import record

MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-20b")
ACTIONS = ("mine", "sell", "travel", "abort")
RECOVERY_ACTIONS = ("retry", "wait", "abort")


# ---------------------------------------------------------------------------
# deterministic parts
# ---------------------------------------------------------------------------
def fallback_plan(game_state, constraints, why):
    """Simple rule: low fuel -> abort; enough ore -> sell; otherwise mine."""
    fuel, ore = game_state.get("fuel"), game_state.get("ore")
    if fuel is not None and fuel < constraints.get("min_fuel", 0):
        return {"action": "abort", "reason": f"fallback ({why}): fuel {fuel} below min_fuel", "source": "fallback"}
    if ore is not None and ore >= max(1, constraints.get("sell_threshold_ore", 10)):
        return {"action": "sell", "reason": f"fallback ({why}): ore {ore:g} >= threshold", "source": "fallback"}
    return {"action": "mine", "reason": f"fallback ({why}): not enough ore yet", "source": "fallback"}


def safety_check(plan, game_state, constraints):
    """Deterministic validation of ANY plan (LLM or fallback). Returns an overriding plan or None."""
    ore, fuel, cargo_used = game_state.get("ore"), game_state.get("fuel"), game_state.get("cargo_used")
    min_fuel = constraints.get("min_fuel", 0)
    action = plan["action"]
    if action in ("mine", "travel") and fuel is not None and fuel < min_fuel:
        return {"action": "abort", "reason": f"safety: fuel {fuel:g} below min_fuel {min_fuel}, will not {action}",
                "source": "safety"}
    if action == "sell" and (ore is None or ore < 1):
        if fuel is not None and fuel < min_fuel:
            return {"action": "abort", "reason": "safety: nothing to sell and fuel too low to mine", "source": "safety"}
        return {"action": "mine", "reason": "safety: cargo holds no ore, nothing to sell -> mine", "source": "safety"}
    if action == "mine" and cargo_used is not None and cargo_used >= constraints.get("max_cargo", 10 ** 9):
        return {"action": "sell" if (ore or 0) >= 1 else "abort", "reason": "safety: cargo full", "source": "safety"}
    # NOTE: an unreachable worker is NOT handled here: the coordinator does a deterministic ping/backoff and a
    # recovery plan (plan_recovery) so a missing worker is never silently turned into "abort".
    return None


# kept under the old name too (earlier code imported _safety_check)
_safety_check = safety_check


def fallback_recovery(context, why):
    failures = int(context.get("consecutive_failures", 0))
    err = str(context.get("last_error", "")).lower()
    if "unsafe" in err or "fuel" in err:
        return {"action": "abort", "wait_cycles": 0, "reason": f"fallback ({why}): safety-related failure", "source": "fallback"}
    if failures >= 3:
        return {"action": "wait", "wait_cycles": min(failures, 5),
                "reason": f"fallback ({why}): {failures} failures in a row, back off", "source": "fallback"}
    return {"action": "retry", "wait_cycles": 0, "reason": f"fallback ({why}): retry after re-observing", "source": "fallback"}


def validate_recovery(rec):
    rec["wait_cycles"] = max(0, min(5, int(rec.get("wait_cycles", 0) or 0)))
    if rec["action"] == "retry":
        rec["wait_cycles"] = 0
    return rec


# ---------------------------------------------------------------------------
# LLM plumbing
# ---------------------------------------------------------------------------
def _extract_json(text):
    text = re.sub(r"^```(?:json)?|```$", "", (text or "").strip(), flags=re.M).strip()
    match = re.search(r"\{.*\}", text, re.S)
    return json.loads(match.group(0)) if match else None


def _call_groq(prompt_messages):
    from groq import Groq  # imported here so the file still loads without the package/key
    client = Groq(api_key=os.environ["GROQ_API_KEY"])
    return client.chat.completions.create(model=MODEL, reasoning_effort="low", temperature=0.2,
                                          max_completion_tokens=500, messages=prompt_messages)


def _log_usage(mode, in_tok, out_tok, ok, decision, rationale, task_id):
    try:
        db.log_llm_usage("planner", mode, MODEL, in_tok, out_tok, ok, decision, rationale, task_id)
    except Exception:   # DB not initialised in a unit test: never let logging break planning
        pass


async def _ask_llm(mode, system, payload, task_id, check):
    """One budgeted LLM call. `check(parsed)` must return the validated result dict or raise ValueError.
    Returns (result_or_None, why_not)."""
    if not os.environ.get("GROQ_API_KEY"):
        return None, "no GROQ_API_KEY set"
    try:
        reservation = reserve(MODEL)  # raises RuntimeError if budget / rate limit is hit
    except RuntimeError as e:
        record("llm.skipped", agent="planner", task_id=task_id, data={"mode": mode, "reason": str(e)[:200]})
        return None, "budget or rate limit"
    messages = [{"role": "system", "content": system}, {"role": "user", "content": json.dumps(payload, default=str)}]
    try:
        response = await asyncio.wait_for(asyncio.to_thread(_call_groq, messages), timeout=45)
    except Exception as e:
        try:
            complete(reservation, 0, 0, ok=False)
        except Exception:
            pass
        _log_usage(mode, 0, 0, False, None, f"{type(e).__name__}", task_id)
        record("llm.error", agent="planner", task_id=task_id, data={"mode": mode, "error": f"{type(e).__name__}: {str(e)[:200]}"})
        return None, "LLM failed"
    use = response.usage
    in_tok, out_tok = getattr(use, "prompt_tokens", 0), getattr(use, "completion_tokens", 0)
    complete(reservation, in_tok, out_tok)
    try:
        parsed = _extract_json(response.choices[0].message.content or "")
        if not isinstance(parsed, dict):
            raise ValueError("LLM answer was not a JSON object")
        result = check(parsed)
    except Exception as e:
        _log_usage(mode, in_tok, out_tok, False, None, f"invalid answer: {e}", task_id)
        record("llm.error", agent="planner", task_id=task_id, data={"mode": mode, "error": f"invalid answer: {str(e)[:200]}"})
        return None, "LLM answer invalid"
    result["source"] = "llm"
    _log_usage(mode, in_tok, out_tok, True, result, result.get("reason"), task_id)
    record("llm.plan", agent="planner", task_id=task_id, data={
        "mode": mode, "model": MODEL, "decision": result, "rationale": result.get("reason"),
        "usage_in": in_tok, "usage_out": out_tok})
    return result, None


# ---------------------------------------------------------------------------
# 1) strategic plan
# ---------------------------------------------------------------------------
async def plan(game_state, constraints, task_id=None):
    def check(p):
        if p.get("action") not in ACTIONS:
            raise ValueError("unknown action")
        return {"action": p["action"], "reason": str(p.get("reason", ""))[:300]}

    system = ("You are the strategic coordinator of two space-mining pilots in the game SpaceMolt. "
              "Choose ONE next action for the pilot. Output ONLY a JSON object: "
              '{"action": "mine|sell|travel|abort", "reason": "<one short sentence>"}. '
              "mine = fly to the asteroid belt, mine ore, then sell it; sell = sell ore already in the cargo; "
              "abort = do nothing this cycle.")
    payload = {"mode": "plan", "pilot": game_state.get("pilot"), "credits": game_state.get("credits"),
               "ore_in_cargo": game_state.get("ore"), "cargo": game_state.get("cargo"), "fuel": game_state.get("fuel"),
               "docked": game_state.get("docked"), "workers_available": game_state.get("workers_up"),
               "rules": {"sell_when_ore_at_least": constraints.get("sell_threshold_ore"),
                         "min_fuel": constraints.get("min_fuel"), "max_cargo": constraints.get("max_cargo"),
                         "goal": "earn credits by mining ore then selling it"}}
    result, why = await _ask_llm("plan", system, payload, task_id, check)
    if result is None:
        result = fallback_plan(game_state, constraints, why)
        record("plan.fallback", agent="planner", task_id=task_id, data={"decision": result, "rationale": result["reason"]})
    override = safety_check(result, game_state, constraints)
    if override:
        record("plan.override", agent="planner", task_id=task_id,
               data={"proposed": result, "override": override, "rationale": override["reason"]})
        return override
    return result


# ---------------------------------------------------------------------------
# 2) market assessment (sell price markup; the final price stays deterministic code)
# ---------------------------------------------------------------------------
async def assess_market(market_row, item_id, min_price, default_markup, task_id=None):
    """market_row = {"best_buy","best_sell","buy_qty","sell_qty"} read while docked.
    Returns {"markup": int 0..3, "reason", "source"}. The coordinator/worker still clamps the final price."""
    def check(p):
        markup = int(p.get("markup"))
        if not 0 <= markup <= 3:
            raise ValueError("markup out of range")
        return {"markup": markup, "reason": str(p.get("reason", ""))[:300]}

    system = ("You assess an item market for a SpaceMolt trader. best_buy is the highest bid, best_sell the lowest ask. "
              "Choose how many credits (integer 0..3) to list ABOVE the best bid: 0 sells immediately to the bid, "
              "higher waits for better buyers. Output ONLY JSON: {\"markup\": 0, \"reason\": \"<short>\"}.")
    payload = {"mode": "market", "item_id": item_id, "market": market_row, "min_price": min_price}
    result, why = await _ask_llm("market", system, payload, task_id, check)
    if result is None:
        result = {"markup": int(default_markup), "reason": f"fallback ({why}): configured default markup",
                  "source": "fallback"}
        record("plan.fallback", agent="planner", task_id=task_id,
               data={"mode": "market", "decision": result, "rationale": result["reason"]})
    return result


# ---------------------------------------------------------------------------
# 3) recovery after failures / missing worker
# ---------------------------------------------------------------------------
async def plan_recovery(context, task_id=None):
    """context: {"pilot","consecutive_failures","last_error","worker_down", "state"}.
    Returns {"action": retry|wait|abort, "wait_cycles": 0..5, "reason", "source"}."""
    def check(p):
        if p.get("action") not in RECOVERY_ACTIONS:
            raise ValueError("unknown recovery action")
        return validate_recovery({"action": p["action"], "wait_cycles": p.get("wait_cycles", 0),
                                  "reason": str(p.get("reason", ""))[:300]})

    system = ("You are the recovery planner of a SpaceMolt multi-agent system. A task failed or a worker is down. "
              "Choose retry (try again next cycle), wait (skip N cycles, 1..5) or abort (stop this pilot). "
              'Output ONLY JSON: {"action": "retry|wait|abort", "wait_cycles": 0, "reason": "<short>"}.')
    payload = {"mode": "recovery", **{k: v for k, v in context.items() if k != "state"},
               "state": {k: context.get("state", {}).get(k) for k in ("credits", "fuel", "ore", "docked")}}
    result, why = await _ask_llm("recovery", system, payload, task_id, check)
    if result is None:
        result = validate_recovery(fallback_recovery(context, why))
        record("plan.fallback", agent="planner", task_id=task_id,
               data={"mode": "recovery", "decision": result, "rationale": result["reason"]})
    # deterministic guard: a safety-related failure is never retried, whatever the LLM says
    err = str(context.get("last_error", "")).lower()
    if result["action"] == "retry" and ("unsafe" in err or "fuel" in err):
        override = {"action": "abort", "wait_cycles": 0, "reason": "safety: fuel/unsafe failure is not retried",
                    "source": "safety"}
        record("plan.override", agent="planner", task_id=task_id,
               data={"proposed": result, "override": override, "rationale": override["reason"]})
        return override
    return result
