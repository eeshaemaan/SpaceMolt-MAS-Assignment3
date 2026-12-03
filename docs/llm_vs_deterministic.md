# LLM vs deterministic code

**LLM (`agents/planner.py`, via Groq `openai/gpt-oss-20b`):**
- Strategic planning (`plan()`): choose the next action (`mine` / `sell` / `travel` / `abort`) from credits, ore, cargo, fuel, and worker availability.
- Market assessment (`assess_market()`): choose an integer sell-price markup (`0..3` credits above `best_buy`) when docked.
- Recovery planning (`plan_recovery()`): decide `retry`, `wait` (`1..5` cycles), or `abort` after repeated failures or unreachable workers.
- Short rationale for every decision (written to SQLite `llm_usage` and `events.jsonl`).

**Deterministic Python (no LLM):**
- Parameter validation (quantity >= 1, item_id present, pilot is configured).
- Safety checks (`safety_check()`): low fuel, full cargo, nothing to sell, worker down, and refusing retries on fuel/unsafe errors (they override the LLM).
- Sell-price calculation (`compute_sell_price()`): clamps `best_buy + markup` against `best_sell` and configured `min_price` floors.
- Duplicate checks: `is_completed(task_id)`, `find_successful_outcome(mission_id, action)`, and SQLite `sell_orders` unique reservation (`try_insert_sell_order`).
- Idempotency after restart; session re-login; timeouts and retry rules (`mutating=True` non-retry policy).
- Budget limits (`scripts/budget.py`) and fallback rules (`fallback_plan()`, `fallback_recovery()`) when the LLM fails or hits the rolling rate limit:
  low fuel -> abort; ore >= threshold -> sell; else mine.
- Confirming results by comparing game status before and after the action.
