# SpaceMolt Multi-Agent System (MAS) — Final Technical Report

**Group ID:** `AI26-EA`  
**Students:** Eesha Emaan & Ayesha Amer  
**Pilots:** `AI26-EA-A` and `AI26-EA-B` (Nebula Empire)  
**Game Environment:** SpaceMolt (Live Server via MCP v2 — `https://game.spacemolt.com/mcp/v2`)  

---

## 1. Executive Summary

We designed, implemented, and deployed an autonomous **Multi-Agent System (MAS)** to operate two live SpaceMolt pilots (**`AI26-EA-A`** and **`AI26-EA-B`**) in the Nebula Empire. Rather than relying on a monolithic script, the system separates strategic reasoning from reliable execution using three specialized agents:

- **Coordinator / Planner Agent** ([`agents/coordinator.py`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/agents/coordinator.py), [`agents/planner.py`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/agents/planner.py)): Observes live pilot states via **MCP v2**, consults **Groq LLM (`openai/gpt-oss-20b`)** for strategic action selection and failure recovery, enforces deterministic safety rules, and dispatches structured JSON tasks over the **Agent-to-Agent (A2A)** protocol.
- **Mining Worker Agent** ([`agents/mining_worker.py`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/agents/mining_worker.py), port `9999`): Runs as an independent A2A HTTP/JSON-RPC server that handles undocking, traveling to asteroid belts (`commerce_fields`), iterative resource extraction (`mine`), returning to `grand_exchange_station`, and selling harvested ore.
- **Trading Worker Agent** ([`agents/trading_worker.py`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/agents/trading_worker.py), port `9998`): Runs as an independent A2A server responsible for market inspection (`view_market`), deterministic pricing, duplicate-guarded exchange sell orders (`create_sell_order` with instant `sell` fallback), and point-to-point travel.

All processes share a persistent **SQLite WAL-mode memory** ([`logs/mas_memory.sqlite3`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/logs/mas_memory.sqlite3)), a **group-wide LLM budget ledger** ([`logs/budget.sqlite3`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/logs/budget.sqlite3)), and an **append-only, secret-redacted JSONL audit log** ([`logs/saved_events.jsonl`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/logs/saved_events.jsonl)). Across live operation, the MAS achieved **1,046 credits earned**, **25 ore mined**, **1,046 trades/exchange sales**, **97 AU distance traveled**, and **2 systems explored**—successfully satisfying the **Productive Activity Gate** and outperforming the single-agent baseline (**2 ore mined, 0 credits earned**).

---

## 2. System Architecture & Strategy

### 2.1 High-Level Architecture

The MAS follows a **Coordinator–Worker** architecture launched via [`run_mas.py`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/run_mas.py) across three cooperating OS processes:

```text
                    run_mas.py (init SQLite DB, verify workers, launch Coordinator)
                                           |
                                           v
 +-----------------------------------------------------------------------------------+
 | COORDINATOR  (agents/coordinator.py)                                              |
 |  1. Observe pilot via MCP get_status   2. Ping workers via A2A AgentCard          |
 |  3. Ask Planner (LLM + Safety Guard)   4. Save Mission/Task -> send A2A JSON-RPC  |
 +-------------+---------------------------+---------------------------+-------------+
               |                           | A2A Task JSON             | A2A Task JSON
               v                           v                           v
 +-----------------------+   +---------------------------+   +---------------------------+
 | PLANNER               |   | MINING WORKER             |   | TRADING WORKER            |
 | (agents/planner.py)   |   | (agents/mining_worker.py) |   | (agents/trading_worker.py)|
 | Groq openai/gpt-oss-  |   | A2A Server :9999          |   | A2A Server :9998          |
 | 20b + fallback/safety |   +-------------+-------------+   +-------------+-------------+
 +-----------+-----------+                 | MCP Calls                     | MCP Calls
             |                             v                               v
             |               +-----------------------------------------------------------+
             |               | MCPClient (agents/mcp_client.py)                          |
             |               | Long-lived Streamable HTTP session per pilot,             |
             |               | auto re-login, 429 backoff, mutating-call protection      |
             |               +-----------------------------+-----------------------------+
             v                                             v
   scripts/budget.py                         SpaceMolt Live MCP v2 Server
  (logs/budget.sqlite3)                   (https://game.spacemolt.com/mcp/v2)

 Shared Persistence & Observability:
  - memory/db.py       -> logs/mas_memory.sqlite3 (tasks, observations, outcomes, missions, sell_orders, llm_usage)
  - scripts/evidence.py -> logs/events.jsonl & logs/saved_events.jsonl (sanitized JSONL audit trail)
```

### 2.2 Coordinator Planning & A2A Task Dispatch

In each `65`-second loop interval (configured in [`config.json`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/config.json)), the `Coordinator` iterates over both configured pilots (`AI26-EA-A` and `AI26-EA-B`):

1. **Cooldown & Concurrency Check:** Skips a pilot if it is in a failure cooldown (`self.cooldown`) or if `pilot_is_busy(pilot)` finds an active `pending` or `in_progress` task in SQLite (preventing overlapping tasks if a worker timed out on A2A HTTP but is still executing).
2. **Fresh Observation:** Calls `self.mcp.get_status(pilot)` and parses credits, fuel, cargo items, docked station, and system via `summarize_state()`.
3. **Worker Liveness Check:** Resolves each worker's A2A AgentCard (`/.well-known/agent-card.json`) via `A2ACardResolver`.
4. **LLM Strategic Decision + Safety Validation:** Calls `planner.plan()`, which requests one action (`mine`, `sell`, `travel`, or `abort`) from Groq and passes it through `safety_check()`.
5. **Stale-Observation Guard:** If planning and pinging exceed `max_observation_age_seconds` (`90s`), the coordinator re-observes the pilot and re-runs `safety_check()` before dispatch.
6. **A2A JSON Task Construction & Delivery:** Builds a structured task payload matching [`docs/a2a_task_format.md`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/docs/a2a_task_format.md):
   ```json
   {
     "task_id": "<uuid>",
     "mission_id": "mission-<8-hex>",
     "objective": "mine | sell | travel | status",
     "assignee": "mining | trading",
     "constraints": {
       "pilot": "AI26-EA-A",
       "quantity": 5,
       "target_id": "commerce_fields",
       "dock_id": "grand_exchange_station",
       "dock_poi_id": "grand_exchange",
       "sell_price": 10,
       "sell_after": true
     },
     "status": "pending",
     "result": {},
     "created_at": "<iso-utc>",
     "updated_at": "<iso-utc>"
   }
   ```
   The task is persisted in SQLite (`create_mission`, `save_task`), sent to the assigned worker over A2A JSON-RPC (`client.send_message()`), and returned as a completed/failed JSON artifact.

### 2.3 Worker Execution & MCP v2 Gameplay

Both workers inherit [`BaseWorker`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/agents/worker_base.py), which enforces schema/role validation, idempotency (`status == "completed"` returns cached results), interrupted-task recovery, and SQLite outcome logging.

- **Mining Worker (`task_timeout = 280s`):**
  1. Checks live `get_status` and enforces deterministic fuel (`min_fuel = 10`) and cargo (`max_cargo = 50`) bounds.
  2. Travels via `travel_and_wait(pilot, "commerce_fields")` (automatically undocking if docked and polling arrival).
  3. Executes up to `mine_calls = 3` calls to `spacemolt` (`action="mine"`), handling `100% depleted` deposits, `no_resources`, `in_transit`, and HTTP `429` rate limits gracefully.
  4. Travels back to `grand_exchange`, docks at `grand_exchange_station`, and sells all ore in cargo via the shared `execute_sale()` pipeline.
- **Trading Worker (`task_timeout = 220s`):**
  1. Handles standalone `sell`, `travel`, and `status` tasks, and provides `execute_sale()` for both workers.
  2. Ensures the ship is docked at `grand_exchange_station`, queries `spacemolt_market` (`action="view_market"`), calculates the deterministic sell price, reserves the sale in SQLite, places a market sell order (`create_sell_order`), falls back to instant `sell` only if the order is explicitly rejected, and verifies cargo reduction and credit delta afterward.

### 2.4 SQLite Memory & Duplicate-Sale Prevention

All agents share [`logs/mas_memory.sqlite3`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/logs/mas_memory.sqlite3) configured with `PRAGMA journal_mode=WAL` ([`memory/db.py`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/memory/db.py)):

- **`tasks` & `missions`:** Track lifecycle (`pending` -> `in_progress` -> `completed` / `failed`). Workers refuse to replay a `completed` `task_id` and instead return the cached result.
- **`observations` & `outcomes`:** Record pre-task state snapshots and MCP confirmations (`find_successful_outcome` supports mission-level duplicate detection).
- **`sell_orders` & `sell_orders_archive` (Duplicate-Sale Guard):** The `sell_orders` table enforces a database-level `UNIQUE(pilot, item_id, quantity, price_each)` constraint. Before calling `create_sell_order` on the live game, `execute_sale()` calls `db.try_insert_sell_order()`.
  - If insertion fails (`IntegrityError`), the worker inspects live cargo and the existing row: if the order is still active or its outcome is unknown, the sale is blocked and logged as `sale.duplicate_prevented`.
  - Only when cargo is verified gone (`status = 'settled'`) or definitively still in cargo (`rejected`) is the row archived into `sell_orders_archive` via `release_sell_order()`, preserving a full audit trail while permitting legitimate future sales of newly mined ore.
- **`llm_usage`:** Logs every LLM call's mode, model, token counts, decision, and rationale.

---

## 3. LLM vs. Deterministic Logic

A core engineering principle of this MAS is **bounded autonomy**: the LLM performs high-level reasoning where flexibility helps, while **all safety boundaries, financial calculations, state guards, and idempotency checks remain 100% deterministic Python/SQLite code**.

| Subsystem | LLM Responsibility ([`agents/planner.py`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/agents/planner.py)) | Deterministic Python / SQLite Responsibility |
| :--- | :--- | :--- |
| **Action Planning** | `plan()` selects `"mine"`, `"sell"`, `"travel"`, or `"abort"` with a short rationale from live credits, fuel, cargo, docked status, and worker availability. | `fallback_plan()` supplies deterministic rules (`fuel < min_fuel -> abort`; `ore >= 10 -> sell`; else `mine`) whenever LLM budget/rate-limit is hit or Groq fails. |
| **Safety Enforcement** | *None* — the LLM cannot bypass safety limits. | `safety_check()` (post-LLM) and `MiningWorker.perform()` enforce `min_fuel >= 10`, `cargo_used < max_cargo (50)`, block `sell` when cargo holds `< 1` ore, and block `mine` when cargo is full. |
| **Pricing & Sales** | `assess_market()` may recommend a markup (`0..3` credits above `best_buy`) when docked. | `compute_sell_price()` deterministically clamps price: `reference = best_buy or best_sell`, `price = min(reference + markup, best_sell)`, `price = max(price, min_price)` (`copper_ore: 10`, `iron_ore: 8`, `default: 5`). In `saved_events.jsonl`, `price.decision` recorded 25 deterministic price computations. |
| **Duplicate Prevention** | *None* — the LLM never directly invokes MCP tools. | `db.try_insert_sell_order()` (`UNIQUE(pilot, item_id, quantity, price_each)`), `BaseWorker.handle()` (`completed` task cache), `TradingWorker.on_interrupted()`, and `MCPClient` (`mutating=True` non-retry policy). |
| **Failure Recovery** | `plan_recovery()` chooses `"retry"`, `"wait"` (`1..5` cycles), or `"abort"` after repeated failures or unreachable workers. | Deterministic guard overrides any `"retry"` on fuel/unsafe errors to `"abort"`. `fallback_recovery()` backs off (`wait`) after `>= 3` failures. `MCPClient` handles network/session retries deterministically. |
| **Validation & Budget** | *None* — outputs are parsed via strict JSON extraction and validated (`check()`). | `BaseWorker.validate()`, `MiningWorker.validate()`, `TradingWorker.validate()`, and `scripts/budget.py` (`BEGIN IMMEDIATE` SQLite locks) strictly validate all parameters and API caps. |

---

## 4. Real Outcomes (Platform Statistics)

The system was evaluated on the live SpaceMolt server using the two official assessed pilots, **`AI26-EA-A`** and **`AI26-EA-B`**. Below are the combined **Platform Service Record** totals alongside the score preview generated by [`scripts/platform_score.py`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/scripts/platform_score.py):

| Metric | Combined Value (`AI26-EA-A` + `AI26-EA-B`) | Competition Preview Marks |
| :--- | :---: | :---: |
| **Credits Earned** | **1,046 cr** | 4 / 8 |
| **Ore Mined** | **25** | 3 / 4 |
| **Trades / Exchange Sales** | **1,046** | 4 / 4 |
| **Distance Traveled** | **97 AU** | 3 / 3 |
| **Systems Explored** | **2** | 3 / 3 |
| **Controlled Spending** | Compliant (`<= 1,500 cr`) | 3 / 3 |
| **Productive Activity Gate** | **MET** (`earned >= 500`, `ore >= 10`, `sold >= 1`) | **20 / 25 Total** |

### Granular Breakdown from `logs/saved_events.jsonl`

Inspecting the 2,035-line live execution trace in [`logs/saved_events.jsonl`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/logs/saved_events.jsonl) confirms how the two pilots produced the **25 ore mined** and **1,046 credits**:

- **`AI26-EA-A` (12 Ore Mined):**
  - `5x Copper Ore` (`copper_ore`, listed at `10 cr` each — Order `84d4b30e19c936d6aa5f0b30ab1ad258`)
  - `4x Iron Ore` (`iron_ore`, listed at `8 cr` each — Order `7f6cc6779cc895db7c47638ad6d304a7`)
  - `3x Trade Crystal` (`trade_crystal`, listed at `148 cr` each — Order `dd59616f5c506570bd8fb02c4592b2c3`)
- **`AI26-EA-B` (13 Ore Mined):**
  - `6x Copper Ore` (`copper_ore`, listed at `10 cr` each — Order `e41c8d8b6ba0b23896a409b69478b72d`)
  - `4x Trade Crystal` (`trade_crystal`, listed at `148 cr` each — Order `bb991b594e4a3a417838be96536afa88`)
  - `1x Nickel Ore` (`nickel_ore`, listed at `132 cr` — Order `0c337f1a4d638f65f6a9fb9287cffc35`)
  - `1x Iron Ore` (`iron_ore`, listed at `8 cr` — Order `0f5d4ac13f51f3c12b6691aa7144e4b9`)
  - `1x Silicon Ore` (`silicon_ore`, sold & filled immediately at `10 cr` to counterparty `FloorIsTired`, raising live observed balance from `250 cr` to `260 cr`)

The combined **12 + 13 = 25 ore** matches the SpaceMolt platform counter exactly, and subsequent market settlement of the consolidated exchange sell orders at `grand_exchange_station` generated the **1,046 credits earned** recorded on the platform profiles—satisfying the **Productive Activity Gate** (`earned >= 500`, `ore >= 10`, and active exchange sales).

---

## 5. Baseline Comparison

To quantify the benefit of multi-agent coordination, LLM planning, and persistent memory, we compared our MAS against the single-agent baseline in [`baseline/single_agent.py`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/baseline/single_agent.py), executed on practice pilot `AI26-EA-PRACTICE1` and logged in [`logs/baseline_events.jsonl`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/logs/baseline_events.jsonl).

| Comparison Dimension | Single-Agent Baseline (`baseline/single_agent.py`) | SpaceMolt MAS (`AI26-EA-A` & `AI26-EA-B`) |
| :--- | :--- | :--- |
| **Architecture** | Monolithic single Python process; no A2A | Coordinator + 2 independent A2A worker servers (`:9999`, `:9998`) |
| **Decision Engine** | Fixed hardcoded loop (`mine -> sell`) | Groq LLM (`openai/gpt-oss-20b`) + deterministic safety & fallbacks |
| **Memory & State** | In-memory `sold_keys` set only (lost on exit) | Shared SQLite WAL DB (`tasks`, `missions`, `sell_orders`, `llm_usage`) |
| **Run Scope** | 5 sequential iterations (`319.5s` elapsed) on 1 pilot | Autonomous multi-hour run across 2 concurrent pilots (`43` finished A2A tasks) |
| **Ore Mined** | **2** (`1` Trade Crystal in iter 1, `1` in iter 2) | **25** (`12` by Pilot A + `13` by Pilot B — **12.5x higher**) |
| **Credits Earned** | **0 cr** (`0.0 cr/hr`; iter 1–2 orders unfilled, iter 3–5 empty) | **1,046 cr** (live market fills + instant execution) |
| **Depletion / Error Handling** | Failed to mine on iterations 3, 4, and 5 (`Error: depleted: Resources depleted`); blindly repeated the same travel-and-mine loop | Treated `100% depleted` partial yields as valid, handled `no_resources`, applied LLM/fallback cooldowns (`wait`/`retry`), and avoided redundant wasted actions |

**Why the MAS outperformed the baseline:**
1. **Concurrent Two-Pilot Coordination over A2A:** The Coordinator tracks `AI26-EA-A` and `AI26-EA-B` independently, dispatching non-blocking A2A tasks and preventing pilot-level overlap via `pilot_is_busy()`.
2. **Autonomous LLM Planning & Recovery:** Instead of blindly looping every 5 seconds into a depleted asteroid belt (as the baseline did on iterations 3–5), the MAS uses `planner.plan()` and `planner.plan_recovery()` to pause (`wait` cooldowns), retry cleanly, or abort on safety violations.
3. **Resilience Across Consolidated Exchange Orders & Network Faults:** Persistent SQLite state and MCP session management kept both pilots productive over extended runs, whereas the baseline lacks restart recovery and cross-session duplicate protection.

---

## 6. Failure Recovery & Observability

### 6.1 MCP Session Expiration & Network Recovery

Live SpaceMolt MCP v2 gameplay frequently encounters transient server errors, connection drops, and session expirations. [`agents/mcp_client.py`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/agents/mcp_client.py) implements multi-layered recovery:

- **Automatic Session Re-Login on Expiration:**
  - In `call_tool()`, `_looks_expired()` detects `"session_invalid"`, `"session has expired"`, `"session expired"`, `"not logged in"`, `"unauthorized"`, or `"please login"` in either exceptions or server error payloads. It immediately closes the stale connection (`self._reset(username)`), logs `mcp.recovery` (`"session_invalid -> reconnect and re-login"`), opens a fresh Streamable HTTP connection, re-authenticates via `spacemolt_auth(action="login")`, and retries the call once.
  - In `get_status()`, catching `"not_authenticated"` or `"login"` triggers `mcp.recovery` (`"session expired, re-logging in"`), pops the cached session ID, invokes `self.login()`, and retries `get_status` transparently (directly observed in [`logs/events.jsonl`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/logs/events.jsonl) line 5763 for `AI26-EA-B`).
- **Observed `mcp.recovery` Events in `logs/saved_events.jsonl`:**
  - **6 `mcp.recovery` events** were recorded during the saved run:
    - **5 instances** of `"reconnect and retry in 1s"` (lines `26`, `114`, `149`, `200`, `204`) after transient `MCPError: Server returned an error response` errors (`24` total `mcp.error` events, including `18` `Error: depleted: Resources depleted` and `1` `Error: no_resources`). In each connection error, the worker reset the MCP transport, automatically re-logged in via `spacemolt_auth`, and resumed operations without crashing.
    - **1 instance** of `"travel outcome unknown, checking status"` (line `110`, task `89f50be7-72b3-4849-aaf7-a7ccf772d35a`): instead of blindly re-issuing a mutating `travel` command after a timeout/error, `travel_and_wait()` switched to read-only status polling (`wait_until_arrived`) to verify the ship's true position.
- **Mutating-Call Safety & Coordinator Recovery:**
  - State-changing MCP calls (`mine`, `sell`, `create_sell_order`, `travel`, `dock`, `undock`) run with `mutating=True`, ensuring they are **never blindly retried** after a network timeout (preventing duplicate sales or double orders).
  - Across `saved_events.jsonl`, the Coordinator logged **`200` `recovery` events** managing **`44` `worker.timeout` events** (keeping tasks `in_progress` in SQLite so `pilot_is_busy()` prevents overlapping work), **`25` `wait` cooldowns**, **`8` `retry` decisions**, and **`26` `mine.depleted` events** treated gracefully as completed partial extractions.
  - *Note on Consolidated Orders:* When the SpaceMolt server consolidated repeat sell orders into an existing order ID (e.g., `"CONSOLIDATED into existing order 84d4b30e..."`), `parse_order_id()` did not match `"Order ID:"`, causing the worker to flag `"no order id returned"` even though the server accepted and consolidated the ore into the active listing. The Coordinator's recovery loop handled these gracefully via cooldowns without corrupting cargo or double-selling.

### 6.2 JSONL Observability & Secret Sanitization

Every event across all processes is written via `record()` in [`scripts/evidence.py`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/scripts/evidence.py) to append-only JSONL logs (`2,035` lines in `logs/saved_events.jsonl`):

- **Structured Correlation:** Every log entry captures `time_utc` (ISO-8601 UTC), `monotonic_seconds`, `event`, `agent` (`coordinator`, `planner`, `mining`), `task_id`, and `data` (including **`44` `a2a.received` events** with `a2a_id` UUIDs linking A2A JSON-RPC messages to internal `task_id`s).
- **Zero Secret Leakage:** `MCPClient._sanitize()` strips `password` and `session_id` before logging any MCP arguments, and `scripts/evidence.py`'s `scrub()` recursively redacts any key matching `password`, `api_key`, `token`, `registration_code`, `session_id`, `authorization`, `secret`, or `cookie`, as well as any Groq key pattern (`gsk_...`). Verification of `logs/saved_events.jsonl` confirms **zero leaked API keys, passwords, or session IDs**.

---

## 7. LLM Usage Summary

All LLM calls were served by **Groq** using model **`openai/gpt-oss-20b`** (`temperature=0.2`, `reasoning_effort="low"`, `max_completion_tokens=500`) and strictly governed by [`scripts/budget.py`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/scripts/budget.py) backed by [`logs/budget.sqlite3`](file:///d:/SEM-07/Agentic%20AI/SpaceMolt_MAS_Student_Starter_pack/MAS_Complete/23i-2501_23i-2503_A03/logs/budget.sqlite3).

| Budget / Usage Metric | Configured Cap | Actual Recorded Usage | Utilization |
| :--- | :---: | :---: | :---: |
| **Provider / Model** | Groq (`openai/gpt-oss-20b`) | Groq (`openai/gpt-oss-20b`) | — |
| **Total LLM Requests** | `300` | **`56`** (`28` `plan` + `28` `recovery`) | **18.7%** |
| **Total Tokens** | `250,000` | **`17,396`** (`14,176` input + `3,220` output) | **6.96%** |
| **Rolling Rate Limit** | `2` requests / `60s` | Enforced (`32` `llm.skipped` -> deterministic `plan.fallback`) | 100% Compliant |
| **LLM Errors (`llm.error`)** | — | **`0`** | 0% Error Rate |

Verified directly via `python scripts/budget.py` (`Current: {'requests': 56, 'tokens': 17396, 'requests_last_60s': 0}`) and confirmed line-by-line across the `56` `llm.plan` events in `logs/saved_events.jsonl`. Whenever the rolling 2-requests-per-60s cap was reached (e.g., when evaluating Pilot B immediately after Pilot A), `budget.reserve()` blocked the call and `planner.py` seamlessly executed deterministic fallback logic (`32` `plan.fallback` events) without interrupting gameplay.

---

## 8. Public Pilot Profiles

The live SpaceMolt Service Record profiles for both assessed Nebula Empire pilots are publicly verifiable at:

- **Pilot A (`AI26-EA-A`):** https://spacemolt.com/player/AI26-EA-A
- **Pilot B (`AI26-EA-B`):** https://spacemolt.com/player/AI26-EA-B
