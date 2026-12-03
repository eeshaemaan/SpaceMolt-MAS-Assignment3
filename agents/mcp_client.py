"""MCPClient: talks to the SpaceMolt MCP v2 server (the REAL game).

WHY ONE LONG-LIVED CONNECTION PER PILOT:
  The MCP Python SDK sends an HTTP DELETE ("terminate session") when a `streamable_http_client`
  block exits. SpaceMolt then drops the game session, so a session_id obtained on a connection
  that was already closed is "session_invalid". Each pilot therefore gets ONE connection that stays
  open (owned by a background task); login and all later calls travel over that same connection.

Rules:
- The game `session_id` (from login) is also passed in the tool arguments (tool schema says so).
- 30s timeout on every call.
- READ-ONLY calls (get_status, view_market) are retried with exponential backoff (reconnect + re-login).
- STATE-CHANGING calls (mine, sell, create_sell_order, travel, dock) are NEVER retried after a
  timeout/network error (the game may already have acted -> a retry could double-sell). They are
  repeated exactly once, only when the server clearly says session_invalid (request was NOT executed).
- HTTP 429 / rate limit: read-only calls sleep 10s and retry WITHOUT dropping the session;
  mutating calls raise MCPError(rate_limited=True, unknown_outcome=False) so the caller decides.
- Every call is logged with scripts.evidence.record(); password and session_id are never logged.
"""
import asyncio
import getpass
import json
import logging
import os
import re
import time

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from scripts.evidence import record

# The MCP transport prints "Session termination failed: 429" on close. It is harmless noise.
logging.getLogger("mcp").setLevel(logging.ERROR)

KEYRING_VAULT = "spacemolt-course-test"  # same vault name as examples/pilot_setup.py
AUTH_TOOL = "spacemolt_auth"
RATE_LIMIT_SLEEP = 10  # seconds to wait after HTTP 429
MAX_RATE_RETRIES = 5   # extra tries for 429s (they do not use up the normal `attempts`)


class MCPError(Exception):
    """Raised when the server (or network) did not give a usable success answer.

    unknown_outcome : True  = request may have reached the game (never blindly retry a mutating call)
    rate_limited    : True  = server answered 429 / rate limit (request was refused, not executed)
    code            : server error code if the answer looked like "Error: <code>: ..." (e.g. in_transit)
    """

    def __init__(self, message, unknown_outcome=False, rate_limited=False, code=None):
        super().__init__(message)
        self.unknown_outcome = unknown_outcome
        self.rate_limited = rate_limited
        self.code = code


def get_password(username):
    """Password order: Windows keyring -> env var SPACEMOLT_PASSWORD_<NAME> -> hidden prompt."""
    try:
        import keyring
        pw = keyring.get_password(KEYRING_VAULT, username)
        if pw:
            return pw
    except Exception:
        pass
    env_name = "SPACEMOLT_PASSWORD_" + re.sub(r"[^A-Za-z0-9]", "_", username).upper()
    if os.environ.get(env_name):
        return os.environ[env_name]
    return getpass.getpass(f"Password for pilot {username} (hidden): ")


def _looks_expired(text):
    t = (text or "").lower()
    return "session_invalid" in t or "session has expired" in t or "session expired" in t or "not logged in" in t \
        or "unauthorized" in t or "please login" in t


def _looks_rate_limited(text):
    t = (text or "").lower()
    return "429" in t or "too many requests" in t or "rate_limit" in t or "rate limit" in t or "rate-limit" in t


def parse_error_code(text):
    """'Error: in_transit: Your ship ...' -> 'in_transit' (or None)."""
    m = re.search(r"Error:\s*([a-z][a-z0-9_]+)\s*:", text or "")
    return m.group(1) if m else None


def _unwrap_exception_group(e):
    """MCP SDK errors often arrive wrapped in ExceptionGroup/TaskGroup. Return the real inner error."""
    exceptions = getattr(e, "exceptions", None)
    while exceptions:
        e = exceptions[0]
        exceptions = getattr(e, "exceptions", None)
    return e


def extract_session_id(structured, text):
    """Find the session id in a login answer. Tries structured content, JSON text, then a regex.
    The real v2 server answers with TEXT containing:  Session ID: <32 hex chars>"""
    candidates = []
    if isinstance(structured, dict):
        candidates.append(structured)
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            candidates.append(parsed)
    except (ValueError, TypeError):
        pass
    for data in candidates:
        sid = data.get("session_id") or data.get("sessionId")
        if not sid and isinstance(data.get("session"), dict):
            sid = data["session"].get("id") or data["session"].get("session_id")
        if not sid:
            sid = _find_key(data, {"session_id", "sessionid"})
        if sid:
            return str(sid)
    m = re.search(r"Session ID:\s*([0-9a-fA-F]{32})", text or "")
    if m:
        return m.group(1)
    m = re.search(r"session[_ ]?id\W{0,5}([A-Za-z0-9_\-\.]{8,})", text or "", re.I)
    return m.group(1) if m else None


def _find_key(obj, names, depth=0):
    """Search nested dict/list for the first value whose key is in `names`."""
    if depth > 8:
        return None
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in names and v not in (None, ""):
                return v
        for v in obj.values():
            found = _find_key(v, names, depth + 1)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_key(v, names, depth + 1)
            if found is not None:
                return found
    return None


# ---------------------------------------------------------------------------
# Text parsers for the real SpaceMolt answers (all pure functions, easy to unit test)
# ---------------------------------------------------------------------------
def normalize_item_id(name):
    """'Copper Ore' -> 'copper_ore'."""
    return re.sub(r"[^a-z0-9]+", "_", (name or "").strip().lower()).strip("_")


def _num(s):
    return float(str(s).replace(",", ""))


# lines such as "Copper Ore (copper_ore): 3", "copper_ore: 3", "- Copper Ore x3", "Copper Ore\t3"
_ITEM_LINE = re.compile(
    r"^\s*(?:[-*•]\s*)?(?P<name>[A-Za-z][A-Za-z0-9 _'\-\.]*?)"
    r"(?:\s*\((?P<id>[a-z0-9_]+)\))?\s*(?:[:=]|\s[x×]\s?|\t)\s*(?P<qty>\d[\d,]*)\s*$")
_CARGO_HEADER = re.compile(r"^\s*(?:Cargo(?:\s+(?:hold|contents|items))?)\s*(?:\(\d+\))?\s*:?\s*$", re.I)
_QTY_HEADERS = ("quantity", "qty", "count", "amount")
_ID_HEADERS = ("item_id", "id")
_NAME_HEADERS = ("item_name", "name", "item")


def _parse_cargo_items(lines):
    """Collect 'item -> quantity' from a Cargo section (header line alone, items until blank line).
    The Cargo: N/M summary and the 'Resources' table (what is minable at the POI) are NEVER read here."""
    items = {}
    in_cargo, columns = False, None
    for line in lines:
        if not in_cargo:
            if _CARGO_HEADER.match(line):
                in_cargo, columns = True, None
            continue
        if not line.strip():
            in_cargo = False
            continue
        if "\t" in line:
            cells = [c.strip() for c in line.split("\t")]
            lowered = [c.lower() for c in cells]
            if any(h in lowered for h in _QTY_HEADERS):          # table header row
                columns = {"qty": next((i for i, c in enumerate(lowered) if c in _QTY_HEADERS), None),
                           "id": next((i for i, c in enumerate(lowered) if c in _ID_HEADERS), None),
                           "name": next((i for i, c in enumerate(lowered) if c in _NAME_HEADERS), None)}
                continue
            if columns and columns["qty"] is not None and columns["qty"] < len(cells):
                try:
                    qty = _num(cells[columns["qty"]])
                except ValueError:
                    continue
                key = None
                if columns["id"] is not None and columns["id"] < len(cells):
                    key = cells[columns["id"]]
                if not key and columns["name"] is not None and columns["name"] < len(cells):
                    key = normalize_item_id(cells[columns["name"]])
                if key:
                    items[key] = items.get(key, 0) + qty
                continue
        m = _ITEM_LINE.match(line)
        if m:
            key = m.group("id") or normalize_item_id(m.group("name"))
            items[key] = items.get(key, 0) + _num(m.group("qty"))
        elif re.match(r"^[A-Z][A-Za-z ]*(?:\(\d+\))?:", line):   # a new section starts
            in_cargo = False
    return items


def summarize_state(text):
    """Parse SpaceMolt status TEXT into a dict.

    Real example (get_status):
        AI26-EA-PRACTICE1 [nebula] | 250cr | Haven
        Ship: Prospect (prospect) | Hull: 95/95 | Shield: 50/50 (+1/tick) | Armor: 4 | Speed: 1
        Fuel: 130/130 | Cargo: 0/110 | CPU: 4/13 | Power: 10/26
        Docked at: grand_exchange_station            <- or: In transit: traveling to X (id), arrives tick N
        Resources (5):  ...table of what can be MINED here (NOT cargo!)

    `ore` is derived ONLY from the cargo: item lines of a Cargo section if the server prints any,
    otherwise the `Cargo: used/max` number (these pilots only ever carry ore). The Resources table is ignored.
    """
    result = {"credits": None, "fuel": None, "ore": None, "cargo": {}, "cargo_used": None, "cargo_max": None,
              "docked": False, "docked_at": None, "in_transit": False, "in_transit_to": None,
              "poi_id": None, "system": None, "ore_source": None}
    if not text:
        return result
    first = text.strip().splitlines()[0] if text.strip() else ""
    m = re.search(r"\|\s*([\d,]+)\s*cr\b", first) or re.search(r"\|\s*([\d,]+)\s*cr\b", text)
    if m:
        result["credits"] = _num(m.group(1))
    m = re.match(r"^\S+\s+\[[^\]]*\]\s*\|[^|]*\|\s*(.+?)\s*$", first)
    if m:
        result["system"] = m.group(1)
    m = re.search(r"Fuel:\s*([\d,]+)\s*/\s*([\d,]+)", text)
    if m:
        result["fuel"] = _num(m.group(1))
    m = re.search(r"Cargo:\s*([\d,]+)\s*/\s*([\d,]+)", text)
    if m:
        result["cargo_used"], result["cargo_max"] = _num(m.group(1)), _num(m.group(2))
    m = re.search(r"^\s*Docked at:\s*(\S+)", text, re.M)
    if m:
        result["docked"], result["docked_at"] = True, m.group(1)
    m = re.search(r"^\s*In transit:\s*(?:traveling to\s*)?(.*)$", text, re.M | re.I)
    if m or re.search(r"\bin_transit\b", text):
        result["in_transit"] = True
        if m:
            idm = re.search(r"\(([a-z0-9_]+)\)", m.group(1))
            result["in_transit_to"] = idm.group(1) if idm else None
    m = re.search(r"^\s*(?:Current POI|Location|Position):\s*(.+)$", text, re.M)
    if m:
        idm = re.search(r"\(([a-z0-9_]+)\)", m.group(1))
        result["poi_id"] = idm.group(1) if idm else m.group(1).strip().split()[0]

    items = _parse_cargo_items(text.splitlines())
    result["cargo"] = items
    if items:
        result["ore"] = sum(q for k, q in items.items() if "ore" in k.lower()) or sum(items.values())
        result["ore_source"] = "cargo_items"
    elif result["cargo_used"] is not None:
        result["ore"] = result["cargo_used"]
        result["ore_source"] = "cargo_line"
    else:
        result["ore"] = 0
        result["ore_source"] = "unknown"
    return result


def parse_mine_result(text):
    """'Mined 1 Copper Ore.\\nDeposit: 5 units (100% depleted)' -> dict."""
    out = {"quantity": 0, "item_name": None, "item_id": None, "deposit_units": None, "depleted_pct": None,
           "depleted": False}
    m = re.search(r"Mined\s+(\d[\d,]*)\s+(.+?)\s*\.?\s*(?:\n|$)", text or "")
    if m:
        out["quantity"] = int(_num(m.group(1)))
        out["item_name"] = m.group(2).strip().rstrip(".")
        out["item_id"] = normalize_item_id(out["item_name"])
    m = re.search(r"Deposit:\s*([\d,]+)\s*units?", text or "")
    if m:
        out["deposit_units"] = int(_num(m.group(1)))
    m = re.search(r"\((\d+)%\s*depleted\)", text or "")
    if m:
        out["depleted_pct"] = int(m.group(1))
        out["depleted"] = out["depleted_pct"] >= 100
    return out


def parse_order_id(text):
    m = re.search(r"(?:Order ID:\s*|CONSOLIDATED into existing order\s+)([A-Za-z0-9\-]+)", text or "", re.I)
    return m.group(1) if m else None


def parse_instant_sale(text):
    """'Sold 0 Copper Ore for 0cr. 1 unsold (no buyers).' -> (sold, credits, unsold)."""
    sold = credits = unsold = 0
    m = re.search(r"Sold\s+(\d[\d,]*)\s+.+?\s+for\s+([\d,]+)\s*cr", text or "")
    if m:
        sold, credits = int(_num(m.group(1))), int(_num(m.group(2)))
    m = re.search(r"(\d[\d,]*)\s+unsold", text or "")
    if m:
        unsold = int(_num(m.group(1)))
    return sold, credits, unsold


def parse_market_row(text, item_id):
    """Find one item in a `view_market` table. Returns dict(best_sell, best_buy, sell_qty, buy_qty) or None.
    best_buy = highest BID (what buyers pay us), best_sell = lowest ASK (what sellers want)."""
    cols = None
    for line in (text or "").splitlines():
        if "\t" not in line:
            continue
        cells = [c.strip() for c in line.split("\t")]
        if "item_id" in cells and "best_buy" in cells:
            cols = {name: cells.index(name) for name in ("item_id", "best_sell", "best_buy", "sell_qty", "buy_qty")
                    if name in cells}
            continue
        if cols and cols.get("item_id") is not None and len(cells) > cols["item_id"] \
                and cells[cols["item_id"]] == item_id:
            def val(name):
                i = cols.get(name)
                if i is None or i >= len(cells) or not cells[i]:
                    return None
                digits = re.sub(r"[^\d.]", "", cells[i])
                return int(float(digits)) if digits else None
            return {"best_sell": val("best_sell"), "best_buy": val("best_buy"),
                    "sell_qty": val("sell_qty"), "buy_qty": val("buy_qty")}
    return None


def compute_sell_price(best_buy, best_sell, min_price, markup=0):
    """DETERMINISTIC price rule (no LLM):
         reference = best_buy (highest bid) if there is one, else best_sell (lowest ask), else nothing
         price     = reference + markup
         price     = min(price, best_sell)   if an ask exists (never list above the cheapest seller)
         price     = max(price, min_price)   (never below the item's minimum base value)
    markup=0 matches the best bid (fills immediately); markup=1 lists 1cr above it (may wait for a new buyer)."""
    min_price = max(1, int(min_price or 1))
    reference = best_buy if best_buy else best_sell
    if not reference:
        return min_price
    price = int(reference) + int(markup)
    if best_sell:
        price = min(price, int(best_sell))
    return max(min_price, price)


class _Connection:
    """One long-lived MCP connection. A background task owns the `async with` blocks
    (they must be entered and exited by the same task) and keeps the connection open."""

    def __init__(self, url):
        self.url = url
        self.session = None
        self.error = None
        self._ready = asyncio.Event()
        self._stop = asyncio.Event()
        self._task = None

    @property
    def alive(self):
        return self.session is not None and self._task is not None and not self._task.done()

    async def open(self, timeout):
        self._task = asyncio.create_task(self._run())
        try:
            await asyncio.wait_for(self._ready.wait(), timeout)
        except asyncio.TimeoutError:
            await self.close()
            raise MCPError("could not open MCP connection (timeout)")
        if self.session is None:
            raise MCPError(f"could not open MCP connection: {self.error}",
                           rate_limited=_looks_rate_limited(self.error))

    async def _run(self):
        try:
            async with streamable_http_client(self.url) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    self.session = session
                    self._ready.set()
                    await self._stop.wait()   # stay open until close() is called
        except BaseException as e:            # noqa: BLE001 (we must also catch TaskGroup errors)
            inner = _unwrap_exception_group(e)
            self.error = f"{type(inner).__name__}: {inner}"
            if isinstance(e, asyncio.CancelledError):
                raise
        finally:
            self.session = None
            self._ready.set()

    async def close(self):
        self._stop.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self._task), 5)
            except BaseException:             # noqa: BLE001
                self._task.cancel()


class MCPClient:
    def __init__(self, mcp_url, agent="mcp", timeout=30, attempts=3, log_path="logs/events.jsonl",
                 min_interval=0.7):
        self.mcp_url = mcp_url
        self.agent = agent
        self.timeout = timeout
        self.attempts = attempts
        self.log_path = log_path
        self.min_interval = min_interval   # polite gap between calls of one pilot (the server rate-limits)
        self._conns = {}      # username -> _Connection (one connection per pilot)
        self._sessions = {}   # username -> session_id (kept only in memory, never logged)
        self._passwords = {}  # username -> password (kept only in memory, never logged)
        self._locks = {}      # username -> asyncio.Lock (no two logins at the same time)
        self._last_call = {}  # username -> monotonic time of the last request

    def preload_passwords(self, usernames):
        """Ask for passwords at startup (so no prompt appears in the middle of a task)."""
        for u in usernames:
            self._passwords[u] = get_password(u)

    # ---------- low level ----------
    def _log(self, event, task_id, data):
        record(event, agent=self.agent, task_id=task_id, data=data, path=self.log_path)

    def _lock(self, username):
        return self._locks.setdefault(username, asyncio.Lock())

    async def _throttle(self, username):
        gap = self.min_interval - (time.monotonic() - self._last_call.get(username, 0.0))
        if gap > 0:
            await asyncio.sleep(gap)
        self._last_call[username] = time.monotonic()

    async def _reset(self, username):
        """Throw away this pilot's connection and session (next call reconnects and logs in again)."""
        self._sessions.pop(username, None)
        conn = self._conns.pop(username, None)
        if conn:
            await conn.close()

    async def _connection(self, username):
        conn = self._conns.get(username)
        if conn is None or not conn.alive:
            self._sessions.pop(username, None)   # a new connection needs a new login
            conn = _Connection(self.mcp_url)
            await conn.open(self.timeout)
            self._conns[username] = conn
        return conn

    async def _raw_call(self, username, tool, args):
        """One MCP request over the pilot's open connection. Returns (is_error, text, structured)."""
        conn = await self._connection(username)
        await self._throttle(username)
        try:
            result = await asyncio.wait_for(conn.session.call_tool(tool, args), timeout=self.timeout)
        except BaseException as e:                # noqa: BLE001
            if isinstance(e, asyncio.CancelledError):
                raise
            inner = _unwrap_exception_group(e)
            raise MCPError(f"{type(inner).__name__}: {inner}") from e
        text = "\n".join(c.text for c in (result.content or []) if getattr(c, "text", None))
        structured = getattr(result, "structured_content", None)
        if not text and structured:
            text = json.dumps(structured, ensure_ascii=False)
        is_error = bool(getattr(result, "is_error", False))
        try:  # some games answer normally but put {"error": ...} in the JSON
            parsed = json.loads(text)
            if isinstance(parsed, dict) and (parsed.get("error") or parsed.get("success") is False):
                is_error = True
        except (ValueError, TypeError):
            pass
        return is_error, text, structured

    @staticmethod
    def _sanitize(args):
        return {k: v for k, v in args.items() if k not in ("password", "session_id")}

    # ---------- auth ----------
    async def login(self, username, password=None, task_id=None):
        """Login with spacemolt_auth(action=login) on this pilot's connection.
        Returns session_id (kept in memory only). The old session_id is NOT sent."""
        async with self._lock(username):
            return await self._login_locked(username, password, task_id)

    async def _login_locked(self, username, password, task_id):
        password = password or self._passwords.get(username) or get_password(username)
        self._passwords[username] = password
        args = {"action": "login", "username": username, "password": password}
        self._log("mcp.call", task_id, {"tool": AUTH_TOOL, "args": self._sanitize(args), "pilot": username})
        try:
            is_error, text, structured = await self._raw_call(username, AUTH_TOOL, args)
        except MCPError as e:
            self._log("mcp.error", task_id, {"tool": AUTH_TOOL, "error": str(e)[:300]})
            raise MCPError(f"login failed: {e}", rate_limited=e.rate_limited or _looks_rate_limited(str(e)))
        if is_error:
            self._log("mcp.error", task_id, {"tool": AUTH_TOOL, "error": text[:300]})
            raise MCPError(f"login rejected: {text[:200]}", rate_limited=_looks_rate_limited(text),
                           code=parse_error_code(text))
        sid = extract_session_id(structured, text)
        if not sid:
            raise MCPError("login answered but no session_id was found in the server response")
        self._sessions[username] = sid
        self._log("mcp.result", task_id, {"tool": AUTH_TOOL, "pilot": username, "confirmation": "login ok"})
        return sid

    async def _ensure_session(self, username, task_id):
        async with self._lock(username):
            conn = self._conns.get(username)
            if conn is None or not conn.alive or username not in self._sessions:
                if conn is not None and not conn.alive:
                    self._conns.pop(username, None)
                await self._connection(username)
                await self._login_locked(username, None, task_id)
            return self._sessions[username]

    async def aclose(self):
        """Close all connections (clean shutdown). Safe to call more than once."""
        for u in list(self._conns):
            try:
                await self._reset(u)
            except BaseException as e:            # noqa: BLE001
                if isinstance(e, asyncio.CancelledError):
                    raise

    # ---------- generic call ----------
    async def call_tool(self, tool_name, args, username=None, task_id=None, mutating=False):
        """Call any MCP tool. Logs in first if needed and adds session_id automatically.
        Returns the answer text. Raises MCPError on failure."""
        if username is None:
            raise ValueError("username is required to find the right session")
        relogged = False
        last_error = None
        attempt, rate_retries = 0, 0
        while attempt < self.attempts:
            attempt += 1
            try:
                sid = await self._ensure_session(username, task_id)   # re-reads the newest session every attempt
            except MCPError as e:
                if e.rate_limited and rate_retries < MAX_RATE_RETRIES:   # login got 429: wait, keep trying
                    rate_retries, attempt = rate_retries + 1, attempt - 1
                    self._log("mcp.recovery", task_id, {"action": f"login rate-limited, sleeping {RATE_LIMIT_SLEEP}s"})
                    await asyncio.sleep(RATE_LIMIT_SLEEP)
                    continue
                raise
            full_args = dict(args, session_id=sid)
            self._log("mcp.call", task_id, {"tool": tool_name, "args": self._sanitize(args), "pilot": username,
                                            "attempt": attempt, "mutating": mutating})
            try:
                is_error, text, _ = await self._raw_call(username, tool_name, full_args)
            except MCPError as e:                       # timeout, dropped connection, SDK error, HTTP 429
                last_error = str(e)
                self._log("mcp.error", task_id, {"tool": tool_name, "error": last_error[:300], "attempt": attempt})
                if _looks_rate_limited(last_error):     # refused by the server: keep the session, just slow down
                    if mutating:
                        raise MCPError(f"{tool_name} refused: rate limited (HTTP 429)", rate_limited=True)
                    if rate_retries < MAX_RATE_RETRIES:
                        rate_retries, attempt = rate_retries + 1, attempt - 1
                        self._log("mcp.recovery", task_id, {"action": f"rate limited, sleeping {RATE_LIMIT_SLEEP}s"})
                        await asyncio.sleep(RATE_LIMIT_SLEEP)
                        continue
                    raise MCPError(f"{tool_name} rate limited after {rate_retries} waits", rate_limited=True)
                await self._reset(username)             # connection is suspect: reconnect + login next time
                if _looks_expired(last_error) and not relogged:
                    relogged = True                     # server said session_invalid -> it did NOT run the request
                    self._log("mcp.recovery", task_id, {"action": "session_invalid -> reconnect and re-login", "pilot": username})
                    continue
                if mutating:                            # never retry: the game may have already acted
                    raise MCPError(f"{tool_name} failed and the outcome is UNKNOWN: {last_error}", unknown_outcome=True)
                if attempt < self.attempts:
                    delay = 2 ** (attempt - 1)          # 1s, 2s
                    self._log("mcp.recovery", task_id, {"action": f"reconnect and retry in {delay}s"})
                    await asyncio.sleep(delay)
                    continue
                raise MCPError(f"{tool_name} failed after {self.attempts} attempts: {last_error}")
            if is_error and _looks_expired(text) and not relogged:
                relogged = True                         # exactly one re-login + retry
                self._log("mcp.recovery", task_id, {"action": "session_invalid -> reconnect and re-login", "pilot": username})
                await self._reset(username)
                continue
            if is_error and _looks_rate_limited(text):
                if mutating:
                    raise MCPError(f"{tool_name} refused: rate limited: {text[:200]}", rate_limited=True,
                                   code=parse_error_code(text))
                if rate_retries < MAX_RATE_RETRIES:
                    rate_retries, attempt = rate_retries + 1, attempt - 1
                    self._log("mcp.recovery", task_id, {"action": f"rate limited, sleeping {RATE_LIMIT_SLEEP}s"})
                    await asyncio.sleep(RATE_LIMIT_SLEEP)
                    continue
            if is_error:
                self._log("mcp.error", task_id, {"tool": tool_name, "error": text[:300]})
                raise MCPError(f"{tool_name} rejected by server: {text[:300]}", code=parse_error_code(text),
                               rate_limited=_looks_rate_limited(text))
            self._log("mcp.result", task_id, {"tool": tool_name, "pilot": username, "confirmation": text[:500]})
            return text
        raise MCPError(f"{tool_name} failed: {last_error}")

    # ---------- gameplay helpers ----------
    async def get_status(self, username, task_id=None):
        try:
            return await self.call_tool("spacemolt", {"action": "get_status"}, username, task_id)
        except Exception as e:
            if "not_authenticated" in str(e) or "login" in str(e).lower():
                self._log("mcp.recovery", task_id, {"action": "session expired, re-logging in", "pilot": username})
                self._sessions.pop(username, None)  # discard stale session before re-login
                await self.login(username, task_id=task_id)
                return await self.call_tool("spacemolt", {"action": "get_status"}, username, task_id)
            raise

    async def view_market(self, username, station_id=None, task_id=None):
        """Only works while docked (server answers not_docked otherwise)."""
        args = {"action": "view_market"}
        if station_id:
            args["station_id"] = station_id
        return await self.call_tool("spacemolt_market", args, username, task_id)

    async def mine(self, username, quantity, target_id=None, task_id=None):
        """Mine at the current POI. Needs id=<poi_id> (e.g. commerce_fields) on the real server.
        A deposit that is almost empty may give fewer ore than asked ("Mined 1 ... 100% depleted"): still a success."""
        quantity = self._positive_int(quantity, "quantity")
        args = {"action": "mine", "quantity": quantity}
        if target_id:
            args["id"] = target_id
        text = await self.call_tool("spacemolt", args, username, task_id, mutating=True)
        info = parse_mine_result(text)
        if info["depleted"]:
            self._log("mine.depleted", task_id, {"pilot": username, "poi": target_id, "mined": info["quantity"],
                                                 "deposit_units": info["deposit_units"],
                                                 "note": "deposit 100% depleted; counted as success"})
        return text

    async def sell(self, username, item_id, quantity, price_each=None, task_id=None):
        """INSTANT sell to existing buy orders. Returns 'Sold 0 ... unsold (no buyers)' when nobody buys:
        that is NOT a success. Use create_sell_order() first; this is only a fallback."""
        args = {"action": "sell", "id": item_id, "quantity": self._positive_int(quantity, "quantity")}
        if price_each is not None:
            args["price_each"] = price_each
        args["auto_list"] = True
        return await self.call_tool("spacemolt", args, username, task_id, mutating=True)

    async def create_sell_order(self, username, item_id, quantity, price_each, task_id=None):
        """Place a real sell order on the exchange (docked). Answer example:
        'Sell order: 1 Copper Ore (copper_ore) at 10cr each (fee: 1cr). Order ID: d3c10a...'
        mutating=True -> never retried after a timeout (outcome unknown), only once after session_invalid."""
        if not item_id or not isinstance(item_id, str):
            raise ValueError("item_id is required")
        args = {
            "action": "create_sell_order",
            "item_id": item_id,
            "quantity": self._positive_int(quantity, "quantity"),
            "price_each": self._positive_int(price_each, "price_each"),
        }
        return await self.call_tool("spacemolt_market", args, username, task_id, mutating=True)

    async def travel(self, username, target_id, task_id=None):
        """Send the travel command ONLY (no waiting). Answer: 'In transit: traveling to X (id), arrives tick N'.
        While in transit every other action fails with in_transit; use travel_and_wait()."""
        if not target_id:
            raise ValueError("travel needs a target id")
        return await self.call_tool("spacemolt", {"action": "travel", "id": target_id},
                                    username, task_id, mutating=True)

    @staticmethod
    def is_at(state, target_id):
        """STRICT 'am I already there?' check on a summarize_state() dict:
        never in transit AND (docked at the target / at a station of that POI / Current POI equals target)."""
        if state.get("in_transit") or not target_id:
            return False
        docked_at = state.get("docked_at")
        if docked_at and (docked_at == target_id or docked_at.startswith(target_id + "_")
                          or target_id.startswith(docked_at + "_")):
            return True
        return bool(state.get("poi_id")) and state["poi_id"] == target_id

    async def travel_and_wait(self, username, target_id, task_id=None, max_wait=45):
        """Travel to target_id and wait until the ship arrived. Returns the final status text.
        Handles: already there, currently docked (undocks first), already in transit, travel timeout."""
        if not target_id:
            raise ValueError("travel_and_wait needs a target id")
        status = await self.get_status(username, task_id=task_id)
        state = summarize_state(status)
        if state["in_transit"]:                                   # finish the running trip first
            status = await self.wait_until_arrived(username, max_wait=max_wait, task_id=task_id)
            state = summarize_state(status)
        if self.is_at(state, target_id):
            self._log("mcp.recovery", task_id, {"action": f"already at {target_id}, no travel needed"})
            return status
        if state["docked"]:
            await self.undock(username, task_id=task_id)
        for attempt in (1, 2):
            try:
                await self.travel(username, target_id, task_id=task_id)
                break
            except MCPError as e:
                msg = str(e).lower()
                if e.unknown_outcome or "timeout" in msg:         # travel may have started: look at the status
                    self._log("mcp.recovery", task_id, {"action": "travel outcome unknown, checking status"})
                    break
                if e.code == "in_transit" and attempt == 1:       # still flying from before: wait, then re-send
                    await self.wait_until_arrived(username, max_wait=max_wait, task_id=task_id)
                    continue
                if "already" in msg and "dock" not in msg:        # e.g. already_at_poi: nothing to do
                    self._log("mcp.recovery", task_id, {"action": f"server says already at {target_id}"})
                    return await self.get_status(username, task_id=task_id)
                raise
        return await self.wait_until_arrived(username, max_wait=max_wait, task_id=task_id)

    async def wait_until_arrived(self, username, max_wait=45, task_id=None, poll=3):
        """Poll status every `poll` seconds until 'In transit' is gone. Returns final status text.
        On HTTP 429 sleep 10s and keep polling (never rethrow while time is left)."""
        deadline = time.monotonic() + max_wait
        while True:
            pause = poll
            try:
                status = await self.get_status(username, task_id=task_id)
                if not summarize_state(status)["in_transit"]:
                    return status
            except MCPError as e:
                if e.rate_limited or _looks_rate_limited(str(e)):
                    pause = RATE_LIMIT_SLEEP
                    self._log("mcp.recovery", task_id, {"action": "429 while waiting for arrival, sleeping 10s"})
            if time.monotonic() + pause > deadline:
                raise MCPError(f"ship did not arrive within {max_wait}s")
            await asyncio.sleep(pause)

    async def dock(self, username, target_id=None, task_id=None):
        """Dock. `already_docked` is tolerated (returns a text instead of raising)."""
        args = {"action": "dock"}
        if target_id:
            args["id"] = target_id
        try:
            return await self.call_tool("spacemolt", args, username, task_id, mutating=True)
        except MCPError as e:
            if e.code == "already_docked" or "already docked" in str(e).lower() or "already_docked" in str(e):
                self._log("mcp.recovery", task_id, {"action": "already_docked tolerated"})
                return "Already docked."
            raise

    async def undock(self, username, task_id=None):
        """Undock. `not_docked` is tolerated."""
        try:
            return await self.call_tool("spacemolt", {"action": "undock"}, username, task_id, mutating=True)
        except MCPError as e:
            if e.code == "not_docked" or "not_docked" in str(e) or "not docked" in str(e).lower():
                self._log("mcp.recovery", task_id, {"action": "not docked, undock skipped"})
                return "Not docked."
            raise

    @staticmethod
    def _positive_int(value, name):
        try:
            n = int(value)
        except (TypeError, ValueError):
            raise ValueError(f"{name} must be a whole number")
        if n < 1:
            raise ValueError(f"{name} must be at least 1")
        return n
