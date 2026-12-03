"""Entry point. Creates the DB, checks the workers, then runs the coordinator.
Normal use (3 terminals, recommended - best for the TA demo):
   terminal 1:  python -m agents.mining_worker
   terminal 2:  python -m agents.trading_worker
   terminal 3:  python run_mas.py
Or let this script start the workers for you:  python run_mas.py --spawn
(Passwords are read from Windows keyring / env SPACEMOLT_PASSWORD_<NAME> / .env; if missing you are asked.)
Before an ASSESSED run:  python scripts\runtime.py start      After:  python scripts\runtime.py stop
"""

import argparse
import asyncio
import os
import subprocess
import sys

# .env MUST be loaded before anything from agents.* is imported (planner reads GROQ_* at import time).
from dotenv import load_dotenv
load_dotenv()
print(f"[run_mas] GROQ_API_KEY set: {bool(os.environ.get('GROQ_API_KEY'))}")   # never print the key itself

import httpx
from a2a.client import A2ACardResolver

from agents.config import load_config
from agents.coordinator import Coordinator
from memory import db


async def worker_alive(url):
    try:
        async with httpx.AsyncClient(timeout=3.0) as http:
            await A2ACardResolver(httpx_client=http, base_url=url).get_agent_card()
        return True
    except Exception:
        return False


async def main(args):
    config = load_config(args.config)
    db.set_db_path(config.get("db_path", db.DB_PATH))
    db.init_db()
    print(f"[run_mas] database ready: {db.DB_PATH}")
    procs = []
    coordinator = None
    try:
        if args.spawn:
            for role in ("mining", "trading"):
                cmd = [sys.executable, "-m", f"agents.{role}_worker"] + (["--config", args.config] if args.config else [])
                procs.append(subprocess.Popen(cmd))
            await asyncio.sleep(6)
        for role in ("mining", "trading"):
            ok = await worker_alive(config["workers"][role]["url"])
            print(f"[run_mas] {role} worker: {'UP' if ok else 'NOT RUNNING'}")
            if not ok:
                print(f"   -> open another terminal, activate .venv and run:  python -m agents.{role}_worker")
        print("[run_mas] starting coordinator (Ctrl+C to stop)")
        coordinator = Coordinator(config)
        await coordinator.run()
    finally:
        if coordinator is not None:
            await coordinator.mcp.aclose()      # close every pilot's MCP connection cleanly
        for p in procs:
            p.terminate()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=None)
    ap.add_argument("--spawn", action="store_true", help="start both workers as subprocesses")
    try:
        asyncio.run(main(ap.parse_args()))
    except KeyboardInterrupt:
        print("\n[run_mas] stopped")
