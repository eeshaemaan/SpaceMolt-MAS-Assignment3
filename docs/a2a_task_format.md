# A2A task format

Sent by the coordinator as the text of an A2A message. The worker answers with the SAME JSON
(status and result filled in) as an A2A artifact.

```json
{
  "task_id": "uuid",
  "mission_id": "mission-string",
  "objective": "mine|sell|travel|status",
  "assignee": "mining|trading",
  "constraints": {"pilot": "AI26-EA-A", "item_id": "ore", "quantity": 5},
  "status": "pending|in_progress|completed|failed",
  "result": {},
  "created_at": "iso",
  "updated_at": "iso"
}
```

| Field | Meaning |
|---|---|
| task_id | Unique id of this task (uuid). Used for "already done?" checks. |
| mission_id | Groups tasks of one goal. Used for duplicate-sale prevention. |
| objective | mine and status go to mining; sell, travel, status go to trading. |
| assignee | Which worker must run it. A wrong worker rejects the task. |
| constraints | Free object. Always has `pilot`. mine: quantity, target_id. sell: item_id, quantity, dock_id. travel: target_id. |
| status | pending (created) -> in_progress (worker started) -> completed or failed. |
| result | Filled by the worker: success, mcp_action, server_response, ore_mined, credits_earned (and `error` if failed). |
| created_at / updated_at | ISO UTC timestamps. |
