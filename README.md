# SpaceMolt Multi-Agent System (MAS) — Group AI26-EA

**Students:** Eesha Emaan & Ayesha Amer  
**Pilots:** `AI26-EA-A` & `AI26-EA-B` (Nebula Empire)  
**Game Server:** SpaceMolt MCP v2 (`https://game.spacemolt.com/mcp/v2`)

---

## Architecture Overview

This MAS separates strategic decision-making from execution across three cooperating processes communicating over the **Agent-to-Agent (A2A)** protocol (`HTTP + JSON-RPC`) and interacting with the live game via **MCP v2**:

- **Coordinator / Planner** ([`run_mas.py`](run_mas.py), [`agents/coordinator.py`](agents/coordinator.py), [`agents/planner.py`](agents/planner.py)): Observes each pilot's live status via MCP, checks worker AgentCards, queries Groq (`openai/gpt-oss-20b`) for action planning, market markup, and recovery, enforces deterministic safety overrides, and dispatches JSON tasks over A2A.
- **Mining Worker** ([`agents/mining_worker.py`](agents/mining_worker.py), port `9999`): Standalone A2A server handling undock, travel to `commerce_fields`, mining, return to `grand_exchange_station`, and guarded ore sales.
- **Trading Worker** ([`agents/trading_worker.py`](agents/trading_worker.py), port `9998`): Standalone A2A server handling `view_market`, deterministic price clamping (`compute_sell_price`), SQLite duplicate-sale protection, `create_sell_order` (with instant `sell` fallback), and travel.
- **Shared Persistence & Observability**:
  - [`memory/db.py`](memory/db.py) -> `logs/mas_memory.sqlite3` (WAL-mode tasks, observations, outcomes, missions, `sell_orders`, `llm_usage`)
  - [`scripts/budget.py`](scripts/budget.py) -> `logs/budget.sqlite3` (`300` requests / `250,000` tokens / `2` requests per 60s)
  - [`scripts/evidence.py`](scripts/evidence.py) -> `logs/events.jsonl` (append-only, secret-redacted JSONL logs)

For deeper design notes, see [`docs/architecture.md`](docs/architecture.md), [`docs/llm_vs_deterministic.md`](docs/llm_vs_deterministic.md), and [`docs/Report.md`](docs/Report.md).

---

## Setup (Windows PowerShell)

1. **Create and activate the virtual environment, then install dependencies:**
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   python -m pip install --upgrade pip
   python -m pip install -r requirements.txt
   ```

2. **Configure `.env` (local only — never commit or submit):**
   ```text
   GROQ_API_KEY=gsk_your_key_here
   GROQ_MODEL=openai/gpt-oss-20b
   ```

3. **Store pilot passwords (one-time setup):**
   Store passwords in Windows Credential Manager (vault `spacemolt-course-test`) via:
   ```powershell
   python examples\pilot_setup.py status --username AI26-EA-A
   python examples\pilot_setup.py status --username AI26-EA-B
   ```
   *(Alternatively, set `SPACEMOLT_PASSWORD_AI26_EA_A` and `SPACEMOLT_PASSWORD_AI26_EA_B` in the environment.)*

4. **Review `config.json`:**
   Copy `config.example.json` to `config.json` if needed and verify `pilots`, `gameplay`, `safety`, and `loop` settings.

---

## Running Offline Tests

All offline tests run without touching live SpaceMolt servers, `.env` secrets, or Groq quota:

```powershell
# Syntax check + budget, secret-redaction, and platform score smoke tests
python -m scripts.verify_local

# Full simulated end-to-end test (parsers, mining/trading workers, duplicate guard, planner, 2-worker A2A IPC)
python -m scripts.sim_test
```

---

## Running the Live 3-Process MAS

**Option A — Single command (spawns both workers + coordinator):**
```powershell
python run_mas.py --spawn
```

**Option B — Three separate terminals (recommended for live demo):**
- **Terminal 1:** `python -m agents.mining_worker`
- **Terminal 2:** `python -m agents.trading_worker`
- **Terminal 3:** `python run_mas.py`

Before and after an assessed run, track wall-clock time:
```powershell
python scripts\runtime.py start
python scripts\runtime.py stop
```

---

## Inspecting Logs, Budgets, and Baseline

- **LLM Budget Usage:** `python scripts/budget.py`
- **Assessed Runtime:** `python scripts/runtime.py status`
- **Platform Score Preview:** `python -m scripts.platform_score --earned 1046 --spent 0 --ore 25 --trades 1046 --exchange-sales 1046 --distance 97 --systems 2`
- **Single-Agent Baseline (practice pilot only):** `python -m baseline.single_agent --pilot AI26-EA-PRACTICE1 --iterations 5`
- **JSONL Audit Logs:** `logs/events.jsonl`, `logs/saved_events.jsonl`, and `logs/baseline_events.jsonl`
