# Architecture: SpaceMolt MAS (Group AI26-EA)

```
                    run_mas.py  (init DB, check workers, start coordinator)
                           |
                           v
 +-----------------------------------------------------------------+
 | COORDINATOR  agents/coordinator.py  (own process)               |
 | observe -> ping workers -> planner -> task JSON -> A2A -> result|
 +-----+-------------------+---------------------+-----------------+
       |asks               |A2A task (JSON)      |A2A task (JSON)
       v                   v                     v
 +-----------+   +-------------------+   +-------------------+
 | PLANNER   |   | MINING WORKER     |   | TRADING WORKER    |
 | planner.py|   | mining_worker.py  |   | trading_worker.py |
 | LLM +     |   | own process :9999 |   | own process :9998 |
 | fallback  |   +---------+---------+   +---------+---------+
 +-----+-----+             |  MCP calls            |  MCP calls
       |LLM                v                       v
       v            +--------------------------------------+
 +-----------+      | agents/mcp_client.py (MCPClient)     |
 | Groq      |      | login, call_tool, status, mine, sell |
 | + budget  |      +------------------+-------------------+
 +-----------+                         v
                      SpaceMolt MCP v2 server (the real game = source of truth)

 Shared by all processes:
   memory/db.py     -> logs/mas_memory.sqlite3  (tasks, observations, outcomes, missions)
   scripts/evidence -> logs/events.jsonl        (sanitized events)
   scripts/budget   -> logs/budget.sqlite3      (LLM requests/tokens)
   scripts/runtime  -> logs/runtime.sqlite3     (assessed hours)
```

## One cycle (per pilot)
1. Coordinator reads fresh game status over MCP, saves it in `observations`.
2. It pings both workers (A2A agent card).
3. Planner (LLM) picks mine / sell / travel / abort; plain-code safety checks can override it.
4. Coordinator creates a mission + task JSON and saves it in SQLite.
5. Task goes to the worker over A2A. Worker checks memory (no replay), calls MCP, checks the result in the game, saves outcome.
6. Coordinator logs the result, closes the mission, sleeps (LLM limit 2 requests/minute).

## Failure handling
- Worker down: logged, cycle skipped, tried again next cycle.
- Stale observation: re-observe before sending.
- Expired MCP session: automatic re-login.
- Timeout: read-only calls retried (backoff); state-changing calls are never blindly retried.
- Restart: completed tasks return the saved result; an interrupted sell is NOT repeated.
