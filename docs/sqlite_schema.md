# SQLite schema (file: logs/mas_memory.sqlite3, code: memory/db.py)

| Table | Columns | Purpose |
|---|---|---|
| tasks | task_id TEXT PK, mission_id, assignee, objective, constraints (JSON), status, result (JSON), created_at, updated_at | Every A2A task and its state. |
| observations | id INTEGER PK AUTOINCREMENT, timestamp, agent, game_state (JSON) | Game status snapshots seen by the coordinator. |
| outcomes | id INTEGER PK AUTOINCREMENT, task_id, mcp_action, server_confirmation, success (0/1), error, created_at | What the game answered for each action. |
| missions | mission_id TEXT PK, objective, status (open/completed/failed), completed_at | Goals and whether they finished. |

| sell_orders | pilot, item_id, quantity, price_each, order_id, created_at, task_id, status (pending/placed/settled), **UNIQUE(pilot,item_id,quantity,price_each)** | Duplicate-sale guard: a row is inserted BEFORE the game is called; an identical sale is refused. A settled row is archived (not deleted) so the same sale may happen again later. |
| sell_orders_archive | same columns + archived_at, archive_reason | Audit trail of released guard rows. |
| llm_usage | id, timestamp, agent, mode (plan/market/recovery), model, input_tokens, output_tokens, ok, decision, rationale, task_id | Every LLM request and its rationale. |

Functions: init_db, save_task, get_task, update_status, is_completed, log_observation, log_outcome,
create_mission, complete_mission. Extra helpers: list_tasks, find_successful_outcome (duplicate-sale check),
is_mission_completed, set_db_path, try_insert_sell_order (False = duplicate), get/update/release/list_sell_orders,
log_llm_usage, llm_usage_totals, pilot_tasks.
