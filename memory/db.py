"""SQLite memory for the MAS (tasks, observations, outcomes, missions, sell_orders, llm_usage).
Every agent process uses this same file, so memory survives restarts.
Default DB file: logs/mas_memory.sqlite3 (run all commands from the project root).
"""
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = "logs/mas_memory.sqlite3"


def set_db_path(path):
    """Change the DB file (used by tests or config)."""
    global DB_PATH
    DB_PATH = path


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def _connect():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH, timeout=30)  # wait if another process is writing
    db.row_factory = sqlite3.Row
    return db


def init_db():
    """Create the tables if they do not exist. Safe to call many times."""
    db = _connect()
    try:
        db.execute("PRAGMA journal_mode=WAL")  # lets several processes read/write
        db.executescript("""
        CREATE TABLE IF NOT EXISTS tasks(
            task_id TEXT PRIMARY KEY, mission_id TEXT, assignee TEXT, objective TEXT,
            constraints TEXT, status TEXT, result TEXT, created_at TEXT, updated_at TEXT);
        CREATE TABLE IF NOT EXISTS observations(
            id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT, agent TEXT, game_state TEXT);
        CREATE TABLE IF NOT EXISTS outcomes(
            id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, mcp_action TEXT,
            server_confirmation TEXT, success INTEGER, error TEXT, created_at TEXT);
        CREATE TABLE IF NOT EXISTS missions(
            mission_id TEXT PRIMARY KEY, objective TEXT, status TEXT, completed_at TEXT);
        CREATE TABLE IF NOT EXISTS sell_orders(
            pilot TEXT NOT NULL, item_id TEXT NOT NULL, quantity INTEGER NOT NULL, price_each INTEGER NOT NULL,
            order_id TEXT, created_at TEXT, task_id TEXT, status TEXT DEFAULT 'pending',
            UNIQUE(pilot, item_id, quantity, price_each));
        CREATE TABLE IF NOT EXISTS sell_orders_archive(
            pilot TEXT, item_id TEXT, quantity INTEGER, price_each INTEGER, order_id TEXT, created_at TEXT,
            task_id TEXT, status TEXT, archived_at TEXT, archive_reason TEXT);
        CREATE TABLE IF NOT EXISTS llm_usage(
            id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT, agent TEXT, mode TEXT, model TEXT,
            input_tokens INTEGER, output_tokens INTEGER, ok INTEGER, decision TEXT, rationale TEXT, task_id TEXT);
        """)
        db.commit()
    finally:
        db.close()


def save_task(task):
    """Insert a task dict. If the task_id already exists, keep the old row (never overwrite)."""
    now = now_iso()
    db = _connect()
    try:
        db.execute(
            "INSERT OR IGNORE INTO tasks VALUES(?,?,?,?,?,?,?,?,?)",
            (task["task_id"], task.get("mission_id"), task.get("assignee"), task.get("objective"),
             json.dumps(task.get("constraints", {})), task.get("status", "pending"),
             json.dumps(task.get("result", {})), task.get("created_at", now), task.get("updated_at", now)))
        db.commit()
    finally:
        db.close()


def get_task(task_id):
    """Return the task as a dict (constraints/result already parsed), or None."""
    db = _connect()
    try:
        row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    finally:
        db.close()
    if row is None:
        return None
    task = dict(row)
    task["constraints"] = json.loads(task["constraints"] or "{}")
    task["result"] = json.loads(task["result"] or "{}")
    return task


def update_status(task_id, status, result=None):
    """Change status (pending|in_progress|completed|failed) and optionally the result."""
    db = _connect()
    try:
        if result is None:
            db.execute("UPDATE tasks SET status=?, updated_at=? WHERE task_id=?", (status, now_iso(), task_id))
        else:
            db.execute("UPDATE tasks SET status=?, result=?, updated_at=? WHERE task_id=?",
                       (status, json.dumps(result, default=str), now_iso(), task_id))
        db.commit()
    finally:
        db.close()


def is_completed(task_id):
    task = get_task(task_id)
    return task is not None and task["status"] == "completed"


def list_tasks(status):
    """Extra helper: all tasks with a given status (used by the coordinator on restart)."""
    db = _connect()
    try:
        rows = db.execute("SELECT * FROM tasks WHERE status=? ORDER BY created_at", (status,)).fetchall()
    finally:
        db.close()
    return [dict(r) for r in rows]


def log_observation(agent, game_state):
    db = _connect()
    try:
        db.execute("INSERT INTO observations(timestamp, agent, game_state) VALUES(?,?,?)",
                   (now_iso(), agent, json.dumps(game_state, default=str)))
        db.commit()
    finally:
        db.close()


def log_outcome(task_id, mcp_action, server_confirmation, success, error=None):
    db = _connect()
    try:
        db.execute("INSERT INTO outcomes(task_id, mcp_action, server_confirmation, success, error, created_at) "
                   "VALUES(?,?,?,?,?,?)",
                   (task_id, mcp_action, str(server_confirmation)[:4000], 1 if success else 0,
                    None if error is None else str(error)[:1000], now_iso()))
        db.commit()
    finally:
        db.close()


def find_successful_outcome(mission_id, mcp_action):
    """Extra helper (duplicate-sale check): has this mission already had a successful
    outcome for this MCP action? Looks across ALL tasks of the mission."""
    db = _connect()
    try:
        row = db.execute(
            "SELECT o.* FROM outcomes o JOIN tasks t ON t.task_id=o.task_id "
            "WHERE t.mission_id=? AND o.mcp_action=? AND o.success=1 ORDER BY o.id LIMIT 1",
            (mission_id, mcp_action)).fetchone()
    finally:
        db.close()
    return dict(row) if row else None


def create_mission(mission_id, objective):
    db = _connect()
    try:
        db.execute("INSERT OR IGNORE INTO missions VALUES(?,?,?,NULL)", (mission_id, objective, "open"))
        db.commit()
    finally:
        db.close()


def complete_mission(mission_id, status="completed"):
    """Mark mission finished. status can be 'completed' or 'failed'."""
    db = _connect()
    try:
        db.execute("UPDATE missions SET status=?, completed_at=? WHERE mission_id=?",
                   (status, now_iso(), mission_id))
        db.commit()
    finally:
        db.close()


def is_mission_completed(mission_id):
    db = _connect()
    try:
        row = db.execute("SELECT status FROM missions WHERE mission_id=?", (mission_id,)).fetchone()
    finally:
        db.close()
    return bool(row) and row["status"] == "completed"


# ---------------------------------------------------------------------------
# Duplicate-sale guard (deterministic, runs BEFORE the game is called)
# ---------------------------------------------------------------------------
# A row in sell_orders means: "this pilot already started selling exactly this item/quantity/price".
# status: 'pending' (row reserved, game answer not known yet) -> 'placed' (order id received)
#        -> 'settled' (cargo verified gone). Only a 'settled' row (or evidence that the ore never left
#        the cargo) may be released so the same identical sale can happen again LATER in the run.
def try_insert_sell_order(pilot, item_id, quantity, price_each, order_id=None, task_id=None):
    """Reserve a sale. Returns True if inserted, False if an identical (pilot,item_id,quantity,price_each)
    row already exists (duplicate -> the caller must NOT call the game)."""
    db = _connect()
    try:
        db.execute(
            "INSERT INTO sell_orders(pilot,item_id,quantity,price_each,order_id,created_at,task_id,status) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (pilot, item_id, int(quantity), int(price_each), order_id, now_iso(), task_id,
             "placed" if order_id else "pending"))
        db.commit()
        return True
    except sqlite3.IntegrityError:
        return False
    finally:
        db.close()


def get_sell_order(pilot, item_id, quantity, price_each):
    db = _connect()
    try:
        row = db.execute("SELECT * FROM sell_orders WHERE pilot=? AND item_id=? AND quantity=? AND price_each=?",
                         (pilot, item_id, int(quantity), int(price_each))).fetchone()
    finally:
        db.close()
    return dict(row) if row else None


def update_sell_order(pilot, item_id, quantity, price_each, order_id=None, status=None):
    """Record the server's order id and/or the new status ('placed' | 'settled')."""
    db = _connect()
    try:
        if order_id is not None:
            db.execute("UPDATE sell_orders SET order_id=? WHERE pilot=? AND item_id=? AND quantity=? AND price_each=?",
                       (order_id, pilot, item_id, int(quantity), int(price_each)))
        if status is not None:
            db.execute("UPDATE sell_orders SET status=? WHERE pilot=? AND item_id=? AND quantity=? AND price_each=?",
                       (status, pilot, item_id, int(quantity), int(price_each)))
        db.commit()
    finally:
        db.close()


def release_sell_order(pilot, item_id, quantity, price_each, reason):
    """Move a row to sell_orders_archive (audit trail is kept) so the same sale may be attempted again.
    Only call this when the earlier sale is SETTLED, was definitively REJECTED by the server, or the
    ore is provably still in the cargo."""
    db = _connect()
    try:
        row = db.execute("SELECT * FROM sell_orders WHERE pilot=? AND item_id=? AND quantity=? AND price_each=?",
                         (pilot, item_id, int(quantity), int(price_each))).fetchone()
        if row is None:
            return False
        db.execute("INSERT INTO sell_orders_archive VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (row["pilot"], row["item_id"], row["quantity"], row["price_each"], row["order_id"],
                    row["created_at"], row["task_id"], row["status"], now_iso(), reason))
        db.execute("DELETE FROM sell_orders WHERE pilot=? AND item_id=? AND quantity=? AND price_each=?",
                   (pilot, item_id, int(quantity), int(price_each)))
        db.commit()
        return True
    finally:
        db.close()


def list_sell_orders(pilot=None):
    db = _connect()
    try:
        if pilot:
            rows = db.execute("SELECT * FROM sell_orders WHERE pilot=? ORDER BY created_at", (pilot,)).fetchall()
        else:
            rows = db.execute("SELECT * FROM sell_orders ORDER BY created_at").fetchall()
    finally:
        db.close()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# LLM usage (what the planner asked the LLM and what it answered)
# ---------------------------------------------------------------------------
def log_llm_usage(agent, mode, model, input_tokens, output_tokens, ok, decision=None, rationale=None, task_id=None):
    db = _connect()
    try:
        db.execute("INSERT INTO llm_usage(timestamp,agent,mode,model,input_tokens,output_tokens,ok,decision,rationale,task_id) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (now_iso(), agent, mode, model, int(input_tokens or 0), int(output_tokens or 0), 1 if ok else 0,
                    None if decision is None else json.dumps(decision, default=str),
                    None if rationale is None else str(rationale)[:500], task_id))
        db.commit()
    finally:
        db.close()


def llm_usage_totals():
    db = _connect()
    try:
        row = db.execute("SELECT COUNT(*) AS n, COALESCE(SUM(input_tokens+output_tokens),0) AS t FROM llm_usage").fetchone()
    finally:
        db.close()
    return {"requests": row["n"], "tokens": row["t"]}


def pilot_tasks(pilot, statuses=("pending", "in_progress")):
    """Tasks of one pilot (constraints.pilot) that are in one of the given statuses (newest first)."""
    db = _connect()
    try:
        marks = ",".join("?" for _ in statuses)
        rows = db.execute(f"SELECT * FROM tasks WHERE status IN ({marks}) ORDER BY created_at DESC",
                          tuple(statuses)).fetchall()
    finally:
        db.close()
    out = []
    for r in rows:
        t = dict(r)
        t["constraints"] = json.loads(t["constraints"] or "{}")
        t["result"] = json.loads(t["result"] or "{}")
        if t["constraints"].get("pilot") == pilot:
            out.append(t)
    return out


if __name__ == "__main__":
    # Self-test: uses a temporary file, not your real DB.
    import tempfile, uuid
    set_db_path(str(Path(tempfile.mkdtemp()) / "test.sqlite3"))
    init_db()
    tid = str(uuid.uuid4())
    save_task({"task_id": tid, "mission_id": "m-1", "assignee": "mining", "objective": "mine",
               "constraints": {"pilot": "AI26-EA-A", "quantity": 5}, "status": "pending"})
    assert get_task(tid)["constraints"]["quantity"] == 5
    assert not is_completed(tid)
    update_status(tid, "completed", {"success": True})
    assert is_completed(tid) and get_task(tid)["result"]["success"] is True
    log_outcome(tid, "sell", "ok", True)
    assert find_successful_outcome("m-1", "sell") is not None
    assert find_successful_outcome("m-1", "mine") is None
    create_mission("m-1", "mine"); complete_mission("m-1"); assert is_mission_completed("m-1")
    log_observation("coordinator", {"credits": 100})
    assert try_insert_sell_order("P", "copper_ore", 5, 10, task_id="t1") is True
    assert try_insert_sell_order("P", "copper_ore", 5, 10, task_id="t2") is False      # duplicate blocked
    assert try_insert_sell_order("P", "copper_ore", 5, 11) is True                      # other price = other sale
    assert try_insert_sell_order("Q", "copper_ore", 5, 10) is True                      # other pilot
    update_sell_order("P", "copper_ore", 5, 10, order_id="abc", status="settled")
    assert get_sell_order("P", "copper_ore", 5, 10)["order_id"] == "abc"
    assert release_sell_order("P", "copper_ore", 5, 10, "settled earlier")
    assert try_insert_sell_order("P", "copper_ore", 5, 10) is True                      # allowed again after release
    log_llm_usage("planner", "plan", "m", 10, 5, True, {"action": "mine"}, "because", tid)
    assert llm_usage_totals() == {"requests": 1, "tokens": 15}
    print("db.py self-test PASS")
