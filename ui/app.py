"""
SENSEX Auto-Trader Web Dashboard
=================================
Flask API + static frontend for monitoring and controlling the bot.

Endpoints
---------
GET  /                          → dashboard HTML
GET  /api/status                → bot state, active trade summary, config
GET  /api/trades                → all trades (OPEN + CLOSED)
GET  /api/trades/active         → active OPEN trade only
GET  /api/orders                → order_actions log
GET  /api/candles               → live candle + indicator state
GET  /api/pnl                   → realised P&L timeseries
POST /api/bot/start             → start bot subprocess
POST /api/bot/stop              → stop bot subprocess
GET  /api/env                   → current .env settings (non-secret)
POST /api/env                   → update .env settings
GET  /api/zerodha/positions     → live Zerodha positions
GET  /api/zerodha/orders        → live Zerodha open orders
POST /api/zerodha/import        → import an open position into trades.db
POST /api/auth/login            → automated login (user_id+password+totp), starts bot, returns profile
POST /api/auth/logout           → clears token, stops bot
GET  /api/auth/profile          → returns kite.profile() for the logged-in user
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Force UTF-8 output on Windows so any Unicode in error messages or
# Zerodha API responses never triggers a cp1252 codec crash.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from flask import Flask, Response, jsonify, render_template, request

# ── Path setup ────────────────────────────────────────────────────────────────
# ui/ is one level below the project root; add root to sys.path so we can
# import persistence, config, etc. directly.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import sqlite3

from dotenv import dotenv_values

ENV_FILE = ROOT / ".env"
DB_FILE_DEFAULT = ROOT / "trades.db"


def _set_env_key(key: str, value: str) -> None:
    """Write / update a single key=value in .env without an atomic rename.

    python-dotenv's set_key() uses os.rename(tmp → .env) which raises
    [WinError 5] Access Denied on Windows when another process (e.g. the bot)
    holds a read handle on .env.  We avoid that by reading the file, patching
    the relevant line in-memory, and writing straight back with open(..., 'w').
    """
    path = ENV_FILE
    lines: list[str] = []
    if path.exists():
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)

    # Replace the existing line for this key, or append if not found.
    prefix = f"{key}="
    replaced = False
    safe_val = value.replace("\\", "\\\\")  # escape backslashes
    new_line = f"{key}={safe_val}\n"
    for i, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith(prefix) and not stripped.startswith("#"):
            lines[i] = new_line
            replaced = True
            break
    if not replaced:
        lines.append(new_line)

    path.write_text("".join(lines), encoding="utf-8")

app = Flask(__name__, template_folder="templates")

# Force UTF-8 for Jinja2 template loading so Unicode characters in HTML
# (tick marks, arrows, etc.) never cause a codec crash on Windows.
app.config["TEMPLATES_AUTO_RELOAD"] = True
# Disable Jinja2's template bytecode cache so template file changes on disk
# are reflected immediately without restarting the server.
app.jinja_env.auto_reload = True

# Tell Flask/Werkzeug to always use UTF-8 when encoding response bodies.
# Without this, on Windows the default charmap (cp1252) is used and any
# Unicode character in an error message or template will raise UnicodeEncodeError.
app.config["JSON_AS_ASCII"] = False

import jinja2 as _jinja2
app.jinja_loader = _jinja2.FileSystemLoader(
    str(Path(__file__).parent / "templates"), encoding="utf-8"
)


# ── Access control ────────────────────────────────────────────────────────────
# The dashboard can switch TRADING_MODE to LIVE, change QUANTITY and start the
# bot, so it is bound to loopback only and every state-changing request must
# carry the per-process token.  Pages get the token through the
# _dashboard_auth.html include, which adds it to same-origin fetch() calls.
# A cross-site page cannot set the custom header without a CORS preflight
# (which is never granted), and the Host check defeats DNS rebinding.
import hmac as _hmac
import secrets as _secrets

DASHBOARD_HOST = os.getenv("DASHBOARD_HOST", "127.0.0.1")
DASHBOARD_TOKEN = os.getenv("DASHBOARD_TOKEN") or _secrets.token_urlsafe(32)
_TOKEN_HEADER = "X-Dashboard-Token"
_ALLOWED_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}
_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _request_hostname() -> str:
    host = (request.host or "").lower()
    if host.startswith("["):                     # IPv6 literal, e.g. [::1]:5000
        return host.split("]", 1)[0] + "]"
    return host.rsplit(":", 1)[0] if ":" in host else host


@app.before_request
def _require_local_and_token():
    if _request_hostname() not in _ALLOWED_HOSTS:
        return jsonify({"ok": False, "error": "forbidden host"}), 403
    if request.method in _MUTATING_METHODS:
        supplied = request.headers.get(_TOKEN_HEADER, "")
        if not supplied or not _hmac.compare_digest(supplied, DASHBOARD_TOKEN):
            return jsonify({"ok": False, "error": "missing or invalid dashboard token"}), 403
    return None


@app.context_processor
def _inject_dashboard_token():
    return {"dashboard_token": DASHBOARD_TOKEN, "dashboard_token_header": _TOKEN_HEADER}


@app.after_request
def _force_utf8(response):
    """Ensure every response is sent as UTF-8 and never cached by the browser.
    Without no-cache headers the browser serves the old HTML page from disk
    cache even after the server-side template has been updated."""
    ct = response.content_type or ""
    if "text/" in ct and "charset" not in ct:
        response.content_type = ct.rstrip(";").strip() + "; charset=utf-8"
    # Prevent browser from caching HTML pages so template changes are instant.
    if "text/html" in ct:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


@app.errorhandler(Exception)
def _handle_unhandled(exc):
    """Convert any unhandled exception to a plain UTF-8 HTML page.
    Prevents Werkzeug's debugger HTML (which contains Unicode) from being
    written through the cp1252 console stream on Windows."""
    import traceback as _tb
    safe_msg = str(exc).encode("ascii", errors="xmlcharrefreplace").decode("ascii")
    html = (
        "<h3>Internal Server Error</h3>"
        f"<p>{safe_msg}</p>"
        "<pre style='font-size:11px;color:#666'>"
        + _tb.format_exc().encode("ascii", errors="replace").decode("ascii")
        + "</pre>"
        "<a href='/'>Back to Dashboard</a>"
    )
    return Response(html, status=500, mimetype="text/html; charset=utf-8")

# ── Token Status Caching for UI Login ──────────────────────────────────────────
_token_status_cache = {
    "is_valid": None,  # True, False, or None
    "last_check": 0.0,
    "login_url": None,
    "api_key_configured": False
}

# ── Session-level authentication gate ─────────────────────────────────────────
# Tracks whether the user has explicitly logged in during THIS server process
# lifetime.  A valid token in .env alone is NOT enough — the user must perform
# an explicit login action (OAuth callback, submit token, or auto-login) to set
# this flag.  This prevents page-refresh auto-login, which is a security issue:
# anyone opening the URL would land straight in the dashboard without consent.
_session_authenticated: bool = False

def _check_token_validity_cached():
    import time
    from config import settings
    
    now = time.time()
    # Check validity every 60 seconds (or if never checked)
    if _token_status_cache["is_valid"] is None or (now - _token_status_cache["last_check"] > 60.0):
        _token_status_cache["api_key_configured"] = bool(settings.KITE_API_KEY)
        _token_status_cache["last_check"] = now
        
        if not settings.KITE_API_KEY:
            _token_status_cache["is_valid"] = False
            _token_status_cache["login_url"] = None
            return _token_status_cache
            
        # Call profile() to check token validity
        try:
            from broker.kite_client import get_kite
            kite = get_kite()
            if settings.KITE_ACCESS_TOKEN:
                kite.profile()
                _token_status_cache["is_valid"] = True
            else:
                _token_status_cache["is_valid"] = False
        except Exception:
            _token_status_cache["is_valid"] = False
            
        # Build the Kite login URL
        try:
            from broker.authentication import generate_login_url
            _token_status_cache["login_url"] = generate_login_url()
        except Exception:
            _token_status_cache["login_url"] = f"https://kite.trade/connect/login?api_key={settings.KITE_API_KEY}&v=3"
            
    return _token_status_cache


# ── Bot subprocess management ─────────────────────────────────────────────────

from utils.process_control import (
    is_paused, kill_tree, pause_bot, resume_bot, stop_bot_processes, wait_until_released,
)
from utils.process_lock import acquire_process_lock, is_lock_held

_bot_proc: subprocess.Popen | None = None
_bot_lock = threading.Lock()
_BOT_LOG = ROOT / "bot.log"
_BOT_PID_FILE = ROOT / ".bot.pid"


def _start_bot_proc(auto: bool = False) -> bool:
    """
    Launch main.py as a subprocess. Returns True if started, False if already
    running — or, for automatic starts (watchdog, login), while a manual Stop
    has paused the bot.
    """
    global _bot_proc
    if auto and is_paused():
        return False
    if _is_bot_running():
        return False
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "main.py")],
        cwd=str(ROOT),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    with _bot_lock:
        _bot_proc = proc
    _write_pid(proc.pid)
    return True


# ── Watchdog shared state (exposed via /api/watchdog/status) ──────────────────
_watchdog_state: dict = {
    "last_cycle": None,          # ISO timestamp of last watchdog cycle
    "last_action": None,         # human-readable last action taken
    "stale_lock_cleared": 0,     # cumulative count of stale lock removals
    "auto_logins": 0,            # cumulative count of morning auto-logins
    "zombie_kills": 0,           # cumulative count of zombie bot kills
    "restarts": 0,               # cumulative count of auto-restarts
    "last_log_age_s": None,      # seconds since last log line was written
    "bot_running": False,
}

_MARKET_OPEN_HOUR  = 9
_MARKET_OPEN_MIN   = 0    # start trying auto-login at 09:00
_MARKET_CLOSE_HOUR = 15
_MARKET_CLOSE_MIN  = 35   # after 15:35 stop the bot automatically
_LOG_STALE_SECS    = 300  # treat bot as zombie if log is silent for 5 min


def _log_last_modified_age() -> float | None:
    """Return seconds since bot.log was last written to, or None if absent."""
    try:
        import time as _t
        return _t.time() - _BOT_LOG.stat().st_mtime
    except Exception:
        return None


def _clean_stale_bot_lock() -> bool:
    """
    If .bot.lock exists but the PID inside is no longer alive, delete the
    lock file so subsequent is_lock_held("bot") calls return False.
    Returns True if a stale lock was removed.
    """
    from utils.process_lock import lock_path
    lp = lock_path("bot")
    if not lp.exists():
        return False
    if is_lock_held("bot"):
        return False   # genuinely held — don't touch it
    # Lock file exists but no live process holds it — stale
    try:
        lp.unlink(missing_ok=True)
        return True
    except Exception:
        return False


def _try_morning_auto_login() -> bool:
    """
    Attempt an automated Zerodha login using credentials stored in .env.
    Only called when the token is stale and we're inside the pre-market window.
    Returns True if a fresh access token was obtained.
    """
    import time as _t
    from dotenv import dotenv_values as _dv, load_dotenv as _ld
    env = _dv(ENV_FILE)
    user_id     = env.get("KITE_USER_ID") or env.get("KITE_USERNAME", "")
    password    = env.get("KITE_PASSWORD", "")
    totp_secret = env.get("KITE_TOTP_SECRET", "")
    api_key     = env.get("KITE_API_KEY", "")
    api_secret  = env.get("KITE_API_SECRET", "")
    if not all([user_id, password, totp_secret, api_key, api_secret]):
        return False
    try:
        from broker.auto_auth import login_and_get_access_token
        access_token = login_and_get_access_token(
            api_key, api_secret, user_id, password, totp_secret
        )
        if not access_token:
            return False
        # Persist using our WinError-5-safe writer
        _set_env_key("KITE_ACCESS_TOKEN", access_token)
        _set_env_key("KITE_TOKEN_DATE", str(__import__("datetime").date.today()))
        os.environ["KITE_ACCESS_TOKEN"] = access_token

        from config import settings
        _ld(dotenv_path=ENV_FILE, override=True)
        settings.KITE_ACCESS_TOKEN = access_token
        settings.KITE_TOKEN_DATE   = str(__import__("datetime").date.today())

        # Reset KiteConnect singleton
        import broker.kite_client as _kc
        _kc._kite = None

        # Invalidate token status cache so next poll re-validates
        global _token_status_cache, _session_authenticated
        _token_status_cache["is_valid"]   = True
        _token_status_cache["last_check"] = 0.0
        _session_authenticated = True  # auto-login counts as an explicit session login
        return True
    except Exception as exc:
        import logging as _log
        _log.getLogger(__name__).warning("Watchdog auto-login failed: %s", exc)
        return False


def _ist_now():
    """Return current time as a timezone-aware IST datetime."""
    try:
        from utils.time_utils import IST
        return __import__("datetime").datetime.now(IST)
    except Exception:
        from datetime import datetime, timezone, timedelta
        return datetime.now(timezone(timedelta(hours=5, minutes=30)))


def _watchdog() -> None:
    """
    Self-healing background thread — runs every 30 s.

    Each cycle performs (in order):
      1. Clean stale .bot.lock left behind by a crashed bot process.
      2. Morning auto-login (09:00–09:20 IST): if credentials are in .env and
         the token is stale, obtain a fresh Zerodha access token automatically.
      3. Zombie detection: bot lock is held but bot.log hasn't moved in
         LOG_STALE_SECS (5 min) during market hours → kill + restart.
      4. Auto-start: token is valid and bot is not running → start bot.
      5. Post-session cleanup (after 15:35 IST): stop the bot if it's still
         running after market close.
    """
    import time
    import logging as _log
    _logger = _log.getLogger(__name__)

    time.sleep(5)  # give Flask a moment to finish starting

    while True:
        try:
            import datetime as _dt
            now_ist = _ist_now()
            now_h   = now_ist.hour
            now_m   = now_ist.minute

            _watchdog_state["last_cycle"]  = now_ist.isoformat()
            _watchdog_state["bot_running"] = _is_bot_running()

            # ── 1. Stale lock cleanup ─────────────────────────────────────────
            if _clean_stale_bot_lock():
                _watchdog_state["stale_lock_cleared"] += 1
                _watchdog_state["last_action"] = f"Stale .bot.lock removed at {now_ist.strftime('%H:%M:%S')}"
                _logger.warning("WATCHDOG: Removed stale .bot.lock (crashed bot)")
                _watchdog_state["bot_running"] = False

            # ── 2. Morning auto-login ─────────────────────────────────────────
            # Window: 09:00–09:20 IST, only when token is stale and not paused.
            in_morning_window = (
                (now_h == _MARKET_OPEN_HOUR and now_m < 20)
            )
            tok = _check_token_validity_cached()
            if in_morning_window and not tok.get("is_valid") and not is_paused():
                _logger.info("WATCHDOG: Token stale in morning window — attempting auto-login...")
                if _try_morning_auto_login():
                    _watchdog_state["auto_logins"] += 1
                    _watchdog_state["last_action"] = f"Auto-login succeeded at {now_ist.strftime('%H:%M:%S')}"
                    _logger.info("WATCHDOG: Morning auto-login succeeded.")
                    tok = _check_token_validity_cached()
                else:
                    _watchdog_state["last_action"] = f"Auto-login failed at {now_ist.strftime('%H:%M:%S')}"
                    _logger.warning("WATCHDOG: Morning auto-login failed — manual login required.")

            # ── 3. Zombie bot detection ───────────────────────────────────────
            # Only check during market hours (09:15–15:35 IST).
            in_market_hours = (
                (now_h > 9 or (now_h == 9 and now_m >= 15))
                and (now_h < 15 or (now_h == 15 and now_m <= 35))
            )
            log_age = _log_last_modified_age()
            _watchdog_state["last_log_age_s"] = round(log_age, 1) if log_age is not None else None

            if (
                in_market_hours
                and _watchdog_state["bot_running"]
                and log_age is not None
                and log_age > _LOG_STALE_SECS
                and not is_paused()
            ):
                _logger.warning(
                    "WATCHDOG: Bot appears to be a zombie (lock held, log silent %ds). Killing...",
                    int(log_age),
                )
                _stop_bot()
                _watchdog_state["zombie_kills"] += 1
                _watchdog_state["last_action"] = (
                    f"Zombie bot killed at {now_ist.strftime('%H:%M:%S')} "
                    f"(log silent {int(log_age)}s)"
                )
                _watchdog_state["bot_running"] = False
                time.sleep(3)  # let the process tree die before restarting

            # ── 4. Auto-start ─────────────────────────────────────────────────
            tok = _check_token_validity_cached()
            if tok.get("is_valid") and not is_paused() and not _watchdog_state["bot_running"]:
                started = _start_bot_proc(auto=True)
                if started:
                    _watchdog_state["restarts"] += 1
                    _watchdog_state["last_action"] = f"Bot (re)started at {now_ist.strftime('%H:%M:%S')}"
                    _watchdog_state["bot_running"] = True
                    _logger.info("WATCHDOG: Bot started/restarted.")

            # ── 5. Post-session cleanup ───────────────────────────────────────
            # After 15:35 IST, stop the bot if it's still running.
            after_close = (
                now_h > _MARKET_CLOSE_HOUR
                or (now_h == _MARKET_CLOSE_HOUR and now_m >= _MARKET_CLOSE_MIN)
            )
            if after_close and _watchdog_state["bot_running"]:
                _logger.info("WATCHDOG: Market closed — stopping bot.")
                _stop_bot()
                _watchdog_state["last_action"] = f"Post-session bot stop at {now_ist.strftime('%H:%M:%S')}"
                _watchdog_state["bot_running"] = False

        except Exception as exc:
            import logging as _log2
            _log2.getLogger(__name__).exception("WATCHDOG: unhandled error: %s", exc)

        time.sleep(30)


def _read_log_tail(n: int = 50, idx: str | None = None) -> list[str]:
    """
    Read the last n lines of bot.log directly from disk.

    The bot runs every index in one process and writes one log.  Lines emitted
    for a specific index carry a `[INDEX] ` tag right after the logger name.
    With `idx` set, lines tagged for a *different* index are dropped; untagged
    (global) lines are kept for every index.
    """
    if not _BOT_LOG.exists():
        return []
    try:
        # Only the file tail is needed — avoid loading the whole (multi-MB) log.
        with open(_BOT_LOG, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 600_000))
            raw = f.read().decode("utf-8", errors="replace")
        lines = [l.rstrip() for l in raw.splitlines()]
        if idx:
            others = tuple(f" | [{o}] " for o in _INDICES if o != idx.upper())
            lines = [l for l in lines if not any(t in l for t in others)]
        return lines[-n:]
    except Exception:
        return []


def _write_pid(pid: int) -> None:
    try:
        _BOT_PID_FILE.write_text(str(pid))
    except Exception:
        pass


def _read_pid() -> int | None:
    try:
        return int(_BOT_PID_FILE.read_text().strip())
    except Exception:
        return None


def _clear_pid() -> None:
    try:
        _BOT_PID_FILE.unlink(missing_ok=True)
    except Exception:
        pass


def _pid_is_alive(pid: int) -> bool:
    """Return True if the process with the given PID is still running."""
    try:
        import psutil
        p = psutil.Process(pid)
        return p.is_running() and p.status() != "zombie"
    except Exception:
        pass
    # Fallback without psutil: send signal 0 (Unix) or use tasklist (Windows)
    try:
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x0400, False, pid)  # PROCESS_QUERY_INFORMATION
        if handle:
            import ctypes.wintypes
            code = ctypes.wintypes.DWORD()
            ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            ctypes.windll.kernel32.CloseHandle(handle)
            return code.value == 259  # STILL_ACTIVE
    except Exception:
        pass
    return False


def _is_bot_running() -> bool:
    """Check the bot's process lock, then the in-memory handle, then the PID file."""
    global _bot_proc
    # The bot lock is held by main.py however it was started (UI, launcher, terminal)
    if is_lock_held("bot"):
        return True
    # In-memory handle (same Flask process lifecycle)
    with _bot_lock:
        if _bot_proc is not None:
            _bot_proc.poll()
            if _bot_proc.returncode is None:
                return True
    # PID file (survives Flask restarts)
    pid = _read_pid()
    if pid and _pid_is_alive(pid):
        return True
    # PID file is stale — clean it up
    if pid:
        _clear_pid()
    return False


def _stop_bot() -> bool:
    """Kill the bot's whole process tree (venv launcher + interpreter). Returns True if killed."""
    global _bot_proc
    killed = False
    with _bot_lock:
        if _bot_proc is not None:
            _bot_proc.poll()
            if _bot_proc.returncode is None:
                killed |= kill_tree(_bot_proc.pid)
            _bot_proc = None
    # Also the lock holder + PID file, for bots started by an earlier dashboard,
    # the launcher, or a terminal
    pid = _read_pid()
    if pid and _pid_is_alive(pid):
        killed |= kill_tree(pid)
    killed |= stop_bot_processes()
    _clear_pid()
    wait_until_released("bot")
    return killed


def _db_path() -> str:
    env = dotenv_values(ENV_FILE)
    return str(ROOT / env.get("DB_PATH", "trades.db"))


def _conn():
    db = _db_path()
    if not Path(db).exists():
        return None
    con = sqlite3.connect(db, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con


# ── Per-index (underlying) selection ──────────────────────────────────────────
# The dashboard has one left-nav entry per index.  Every data endpoint accepts
# ?underlying=SENSEX|NIFTY|BANKNIFTY|FINNIFTY.  Trades carry no underlying
# column, but option_symbol always starts with the index name (same convention
# as persistence.models.fetch_active_trade), so we filter on that prefix.

_INDICES = ("SENSEX", "NIFTY", "BANKNIFTY", "FINNIFTY")
# Option exchange segment per index (SENSEX options trade on BSE F&O).
_OPT_EXCHANGE = {"SENSEX": "BFO", "NIFTY": "NFO", "BANKNIFTY": "NFO", "FINNIFTY": "NFO"}


def _req_idx() -> str:
    """Resolve the requested index; falls back to .env UNDERLYING, then SENSEX."""
    raw = (request.args.get("underlying") or "").strip().upper()
    if raw == "FINIFTY":
        raw = "FINNIFTY"
    if raw in _INDICES:
        return raw
    env_u = str(dotenv_values(ENV_FILE).get("UNDERLYING") or "SENSEX").strip().strip("'\"").upper()
    return env_u if env_u in _INDICES else "SENSEX"


def _sym_like(idx: str) -> str:
    return f"{idx}%"


def _opt_exch_for_symbol(symbol: str) -> str:
    """Exchange segment for an option tradingsymbol (SENSEX* -> BFO, else NFO)."""
    s = (symbol or "").upper()
    for name in ("BANKNIFTY", "FINNIFTY", "NIFTY", "SENSEX"):
        if s.startswith(name):
            return _OPT_EXCHANGE[name]
    return "BFO"


# ── API: status ───────────────────────────────────────────────────────────────

@app.get("/api/status")
def api_status():
    env = dotenv_values(ENV_FILE)

    bot_running = _is_bot_running()

    idx = _req_idx()
    active_trade = None
    con = _conn()
    if con:
        row = con.execute(
            "SELECT * FROM trades WHERE status='OPEN' AND option_symbol LIKE ? "
            "ORDER BY created_at DESC LIMIT 1",
            (_sym_like(idx),),
        ).fetchone()
        if row:
            active_dict = dict(row)
            # Auto-reconcile with Zerodha in LIVE mode if position is already closed at broker
            if env.get("TRADING_MODE") == "LIVE":
                try:
                    kite = _get_kite_safe()
                    if kite:
                        positions = kite.positions().get("net", [])
                        matching = next((p for p in positions if p.get("tradingsymbol") == active_dict["option_symbol"]), None)
                        actual_qty = int(matching.get("quantity", 0)) if matching else 0
                        if actual_qty == 0:
                            # Position is closed at broker — auto close in DB
                            exit_price = float(active_dict.get("entry_price", 0.0))
                            try:
                                orders = kite.orders()
                                sells = [
                                    o for o in orders
                                    if o.get("tradingsymbol") == active_dict["option_symbol"]
                                    and o.get("transaction_type") == "SELL"
                                    and o.get("status") == "COMPLETE"
                                ]
                                if sells:
                                    exit_price = float(sells[-1].get("average_price", exit_price))
                            except Exception:
                                pass
                            pnl = (exit_price - float(active_dict.get("entry_price", 0.0))) * int(active_dict.get("quantity", 20))
                            now_str = datetime.now(timezone.utc).isoformat()
                            con.execute(
                                "UPDATE trades SET status='CLOSED', exit_price=?, exit_time=?, realized_pnl=?, "
                                "updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE trade_id=?",
                                (exit_price, now_str, pnl, active_dict["trade_id"]),
                            )
                            con.commit()
                            active_dict = None
                except Exception:
                    pass
            active_trade = active_dict
        con.close()

    # Overlay live trailing values (highest_ltp / stop / target) from the bot's
    # per-index state file; the DB copy is only written on stop moves.
    if active_trade:
        _merge_live_trade_state(active_trade, idx)

    # Get cached token status for UI login modal
    tok_status = _check_token_validity_cached()
    # Apply session gate — same rule as /api/auth/token-status
    _effective_token_valid = tok_status["is_valid"] and _session_authenticated

    # Regime — read last REGIME_CLASSIFIED event from log tail
    regime_label = None
    regime_atr_mult = None
    regime_min_pct = None
    try:
        import re as _re
        log_lines = _read_log_tail(200)
        for line in reversed(log_lines):
            if "REGIME_CLASSIFIED" in line:
                m = _re.search(r'regime=(\w+)', line)
                if m:
                    regime_label = m.group(1)
                ma = _re.search(r'atr_mult=([\d.]+)', line)
                if ma:
                    regime_atr_mult = ma.group(1)
                mp = _re.search(r'min_pct=([\d.]+)', line)
                if mp:
                    regime_min_pct = mp.group(1)
                break
    except Exception:
        pass

    return jsonify({
        "underlying": idx,
        "bot_running": bot_running,
        "bot_paused": is_paused(),
        "trading_mode": env.get("TRADING_MODE", "PAPER"),
        "active_trade": active_trade,
        "server_time": datetime.now(timezone.utc).isoformat(),
        "token_valid": _effective_token_valid,
        "api_key_configured": tok_status["api_key_configured"],
        "login_url": tok_status["login_url"],
        "config": {
            "underlying": env.get("UNDERLYING", "SENSEX"),
            "quantity": env.get("QUANTITY", "20"),
            "initial_sl": env.get("INITIAL_SL_POINTS", "30"),
            "break_even": env.get("BREAK_EVEN_TRIGGER_POINTS", "30"),
            "trail_step": env.get("TRAIL_STEP_POINTS", "10"),
            "force_exit": env.get("FORCE_EXIT_TIME", "15:15"),
            "expiry": env.get("CONFIGURED_EXPIRY", ""),
        },
        "ai": {
            "regime": regime_label,
            "regime_atr_mult": regime_atr_mult,
            "regime_min_pct": regime_min_pct,
            "regime_classifier_on": env.get("ENABLE_REGIME_CLASSIFIER", "false").strip("'\"").lower() == "true",
            "regime_use_ai": env.get("REGIME_USE_AI", "false").strip("'\"").lower() == "true",
            "profit_lock_atr_mult": env.get("PROFIT_LOCK_ATR_MULT", "0.0"),
            "profit_lock_min_pct": env.get("PROFIT_LOCK_MIN_PCT", "0.0"),
            "smart_entry_ema_gap": env.get("SMART_ENTRY_MIN_EMA_GAP_PTS", "0"),
            "smart_entry_gap_widening": env.get("SMART_ENTRY_REQUIRE_EMA_GAP_WIDENING", "false").strip("'\"").lower() == "true",
            "smart_entry_body_ratio": env.get("SMART_ENTRY_MIN_BODY_ATR_RATIO", "0"),
            "smart_entry_slope": env.get("SMART_ENTRY_REQUIRE_EMA_SLOPE", "false").strip("'\"").lower() == "true",
            "smart_entry_cooldown": env.get("SMART_ENTRY_COOLDOWN_CANDLES", "0"),
            "option_feed_ok": None,  # populated by bot state file if available
        },
        "log_tail": _read_log_tail(50, idx),
    })


# ── API: trades ───────────────────────────────────────────────────────────────

@app.get("/api/trades")
def api_trades():
    con = _conn()
    if not con:
        return jsonify([])
    rows = con.execute(
        "SELECT * FROM trades WHERE option_symbol LIKE ? ORDER BY created_at DESC LIMIT 200",
        (_sym_like(_req_idx()),),
    ).fetchall()
    con.close()
    return jsonify([dict(r) for r in rows])


@app.get("/api/trades/active")
def api_active_trade():
    con = _conn()
    if not con:
        return jsonify(None)
    row = con.execute(
        "SELECT * FROM trades WHERE status='OPEN' AND option_symbol LIKE ? "
        "ORDER BY created_at DESC LIMIT 1",
        (_sym_like(_req_idx()),),
    ).fetchone()
    con.close()
    return jsonify(dict(row) if row else None)


# ── API: order actions ────────────────────────────────────────────────────────

@app.get("/api/orders")
def api_orders():
    con = _conn()
    if not con:
        return jsonify([])
    rows = con.execute(
        "SELECT * FROM order_actions WHERE trade_id IN "
        "(SELECT trade_id FROM trades WHERE option_symbol LIKE ?) "
        "ORDER BY created_at DESC LIMIT 300",
        (_sym_like(_req_idx()),),
    ).fetchall()
    con.close()
    return jsonify([dict(r) for r in rows])


# ── API: candle state (written by bot process to a JSON file) ─────────────────

_STATE_FILE = ROOT / ".bot_state.json"


def _idx_from_symbol(symbol: str | None) -> str:
    """Index an option tradingsymbol belongs to (BANKNIFTY/FINNIFTY before NIFTY)."""
    s = (symbol or "").upper()
    for name in ("BANKNIFTY", "FINNIFTY", "NIFTY", "SENSEX"):
        if s.startswith(name):
            return name
    return "SENSEX"


def _merge_live_trade_state(trade: dict, idx: str) -> dict | None:
    """
    Merge the bot's live active_trade block for `idx` into `trade`.
    Reads the per-index state file — the shared .bot_state.json top level only
    mirrors whichever index wrote last, so it must not be used with several
    indices running.  highest_ltp only ratchets up: the larger of DB / live wins.
    Returns the per-index state (or None).
    """
    st = _read_state(idx)
    if not st:
        return None
    at = st.get("active_trade")
    if at and (at.get("symbol") in (None, trade.get("option_symbol"))):
        if at.get("current_stop") is not None:
            trade["current_stop"] = at["current_stop"]
        if at.get("highest_ltp") is not None:
            trade["highest_ltp"] = max(float(at["highest_ltp"]),
                                       float(trade.get("highest_ltp") or 0))
        if at.get("target") is not None:
            trade["target_reference"] = at["target"]
        for k in ("break_even_activated", "trail_steps_completed", "be_points",
                  "index_target", "index_stop"):
            if at.get(k) is not None:
                trade[k] = at[k]
    return st


def _read_state(idx: str) -> dict | None:
    """
    Latest bot state for one index.  Prefers the per-index file the bot writes
    (.bot_state_<idx>.json); falls back to the instruments map / top level of
    the shared .bot_state.json (which only mirrors the last-writing index).
    """
    per_inst = ROOT / f".bot_state_{idx.lower()}.json"
    try:
        with open(per_inst, "r") as f:
            return json.load(f)
    except Exception:
        pass
    try:
        with open(_STATE_FILE, "r") as f:
            data = json.load(f)
    except Exception:
        return None
    inst = (data.get("instruments") or {}).get(idx)
    if isinstance(inst, dict):
        return inst
    if data.get("underlying", "SENSEX") == idx:
        return data
    return None


def _enabled_indices() -> list[str]:
    """Indices the bot will run — mirrors config.settings.get_enabled_underlyings()."""
    env = dotenv_values(ENV_FILE)

    def _v(k: str, d: str = "") -> str:
        return str(env.get(k) if env.get(k) is not None else d).strip().strip("'\"")

    raw = _v("ACTIVE_UNDERLYINGS") or _v("UNDERLYINGS")
    if raw.strip():
        items = [s.strip().upper().replace("FINIFTY", "FINNIFTY") for s in raw.split(",") if s.strip()]
        return [i for i in items if i in _INDICES]
    flags = {
        "SENSEX": _v("ENABLE_SENSEX", "true"), "NIFTY": _v("ENABLE_NIFTY", "false"),
        "FINNIFTY": _v("ENABLE_FINNIFTY", "false"), "BANKNIFTY": _v("ENABLE_BANKNIFTY", "false"),
    }
    on = [k for k, v in flags.items() if v.lower() in ("1", "true", "yes", "on")]
    return on or [_req_idx()]


@app.get("/api/instruments")
def api_instruments():
    """Left-nav summary: per-index LTP, bot state, feed freshness, open position."""
    now = datetime.now(timezone.utc)
    con = _conn()
    enabled = set(_enabled_indices())
    out = []
    for idx in _INDICES:
        st = _read_state(idx) or {}
        age = None
        try:
            ts = datetime.fromisoformat(st["updated_at"])
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            age = (now - ts).total_seconds()
        except Exception:
            pass
        open_n = 0
        if con:
            try:
                open_n = con.execute(
                    "SELECT COUNT(*) FROM trades WHERE status='OPEN' AND option_symbol LIKE ?",
                    (_sym_like(idx),),
                ).fetchone()[0]
            except Exception:
                pass
        out.append({
            "underlying": idx,
            "ltp": st.get("ltp"),
            "bot_state": st.get("bot_state"),
            "updated_at": st.get("updated_at"),
            "age_sec": age,
            "has_state": bool(st),
            "enabled": idx in enabled,
            "open_trades": open_n,
        })
    if con:
        con.close()
    return jsonify(out)


@app.get("/api/positions/open")
def api_positions_open():
    """
    ALL open trades across every index (not filtered by the selected tab), each
    merged with its own index's live trailing state and a live option LTP.
    Option quotes are fetched in one batched Kite call.
    """
    con = _conn()
    if not con:
        return jsonify([])
    try:
        rows = con.execute(
            "SELECT * FROM trades WHERE status='OPEN' ORDER BY created_at ASC"
        ).fetchall()
    finally:
        con.close()
    trades = [dict(r) for r in rows]

    for t in trades:
        idx = _idx_from_symbol(t.get("option_symbol"))
        t["underlying"] = idx
        t["spot_ltp"] = None
        t["option_ltp"] = None
        st = _merge_live_trade_state(t, idx)
        if st:
            t["spot_ltp"] = st.get("ltp")
            t["bot_state"] = st.get("bot_state")
            t["state_updated_at"] = st.get("updated_at")

    keys = {
        f"{_opt_exch_for_symbol(t['option_symbol'])}:{t['option_symbol']}": t
        for t in trades if t.get("option_symbol")
    }
    if keys:
        kite = _get_kite_safe()
        if kite:
            try:
                q = kite.quote(list(keys))
                for k, t in keys.items():
                    v = q.get(k, {}).get("last_price")
                    if v is not None:
                        t["option_ltp"] = float(v)
            except Exception as exc:
                for t in trades:
                    t["quote_error"] = str(exc)
    return jsonify(trades)


_OPT_EXCHANGE_FALLBACK = "NFO"


@app.get("/api/position/ltp")
def api_position_ltp():
    """Return live LTP for the currently open option position directly from Zerodha."""
    idx = _req_idx()
    con = _conn()
    if not con:
        return jsonify({"ltp": None, "symbol": None})
    row = con.execute(
        "SELECT option_symbol, instrument_token FROM trades WHERE status='OPEN' "
        "AND option_symbol LIKE ? ORDER BY created_at DESC LIMIT 1",
        (_sym_like(idx),),
    ).fetchone()
    con.close()
    if not row:
        return jsonify({"ltp": None, "symbol": None})
    symbol = row["option_symbol"]
    kite = _get_kite_safe()
    if not kite:
        return jsonify({"ltp": None, "symbol": symbol})
    try:
        exch = _OPT_EXCHANGE.get(idx, _OPT_EXCHANGE_FALLBACK)
        q = kite.quote([f"{exch}:{symbol}"])
        ltp = q.get(f"{exch}:{symbol}", {}).get("last_price")
        return jsonify({"ltp": ltp, "symbol": symbol})
    except Exception as exc:
        return jsonify({"ltp": None, "symbol": symbol, "error": str(exc)})


@app.get("/api/ltp")
def api_ltp():
    """Lightweight endpoint: returns only the selected index's LTP and timestamp.
    Polled every second by the UI for real-time price display."""
    data = _read_state(_req_idx())
    if not data:
        return jsonify({"ltp": None, "updated_at": None})
    return jsonify({"ltp": data.get("ltp"), "updated_at": data.get("updated_at")})


@app.get("/api/candles")
def api_candles():
    """Return the last N completed 5m and 15m candles plus current indicators."""
    data = _read_state(_req_idx())
    if not data:
        return jsonify({"candles_5m": [], "candles_15m": [], "ltp": None, "signals": []})
    return jsonify(data)


# ── API: historical chart data ────────────────────────────────────────────────

@app.get("/api/chart")
def api_chart():
    """
    Return OHLCV candles from Zerodha historical API for charting.

    Query params:
      interval  : minute | 5minute | 15minute | 60minute | day  (default: 5minute)
      from_date : YYYY-MM-DD  (default: today)
      to_date   : YYYY-MM-DD  (default: today)

    Returns JSON array of {t, o, h, l, c, v} sorted oldest-first.
    """
    from datetime import date as _date, timedelta as _td
    interval  = request.args.get("interval",  "5minute")
    from_str  = request.args.get("from_date", str(_date.today()))
    to_str    = request.args.get("to_date",   str(_date.today()))

    _VALID_INTERVALS = {"minute", "3minute", "5minute", "10minute", "15minute",
                        "30minute", "60minute", "day", "week", "month"}
    if interval not in _VALID_INTERVALS:
        return jsonify({"error": f"Invalid interval '{interval}'"}), 400

    try:
        from_dt = datetime.strptime(from_str, "%Y-%m-%d")
        to_dt   = datetime.strptime(to_str,   "%Y-%m-%d").replace(hour=23, minute=59, second=59)
    except ValueError:
        return jsonify({"error": "Invalid date format — use YYYY-MM-DD"}), 400

    kite = _get_kite_safe()
    if not kite:
        return jsonify({"error": "Not authenticated"}), 401

    # Zerodha per-request candle limits (conservative, well inside their caps):
    #   intraday  → 60 days per call
    #   day/week/month → 400 days per call  (avoids the 2000-candle hard limit)
    from datetime import timedelta as _td
    _CHUNK_DAYS = {
        "minute": 3, "3minute": 7, "5minute": 30, "10minute": 30,
        "15minute": 30, "30minute": 60, "60minute": 60,
        "day": 400, "week": 400, "month": 400,
    }
    chunk = _td(days=_CHUNK_DAYS.get(interval, 60))

    try:
        from market.historical_data import get_spot_token
        spot_tok = get_spot_token(_req_idx())
        records = []
        cur_from = from_dt
        while cur_from < to_dt:
            cur_to = min(cur_from + chunk, to_dt)
            batch = kite.historical_data(
                instrument_token=spot_tok,
                from_date=cur_from.strftime("%Y-%m-%d %H:%M:%S"),
                to_date=cur_to.strftime("%Y-%m-%d %H:%M:%S"),
                interval=interval,
            )
            records.extend(batch)
            cur_from = cur_to + _td(seconds=1)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    # Intraday intervals: filter to market hours only (09:15–15:30 IST)
    _INTRADAY = {"minute", "3minute", "5minute", "10minute", "15minute", "30minute", "60minute"}
    is_intraday = interval in _INTRADAY

    from utils.time_utils import IST

    candles = []
    for r in records:
        ts = r["date"]
        if hasattr(ts, "hour"):
            # Zerodha may return naive (treated as IST) or UTC-aware datetimes.
            # Always convert to IST before comparing hours/minutes.
            if ts.tzinfo is None:
                ts = IST.localize(ts)          # naive → IST
            else:
                ts = ts.astimezone(IST)        # UTC-aware (or any tz) → IST

            if is_intraday:
                h, m = ts.hour, ts.minute
                # Drop pre-market (before 09:15) and post-market (after 15:30) IST
                if (h, m) < (9, 15) or (h, m) > (15, 30):
                    continue

        t = ts.isoformat() if hasattr(ts, "isoformat") else str(ts)
        candles.append({
            "t": t,
            "o": float(r["open"]),
            "h": float(r["high"]),
            "l": float(r["low"]),
            "c": float(r["close"]),
            "v": int(r.get("volume") or 0),
        })
    return jsonify(candles)


# ── API: chart signal markers (entry / SL / T1 / T2) ────────────────────────

@app.get("/api/chart/signals")
def api_chart_signals():
    """
    Return today's trades as chart signal markers with SL, T1, T2 levels.

    Query params:
      date : YYYY-MM-DD  (default: today IST)

    Each row:
      { time, direction, strategy, entry, sl, t1, t2, status, exit_price, exit_time }
    """
    from datetime import date as _date
    day = request.args.get("date", str(_date.today()))
    con = _conn()
    if not con:
        return jsonify([])
    try:
        rows = con.execute(
            "SELECT strategy_type, entry_time, entry_price, current_stop, "
            "target_reference, sl_points, target_points, status, "
            "exit_price, exit_time, exit_reason, "
            "sensex_entry, sensex_sl, sensex_t1, sensex_t2 "
            "FROM trades "
            "WHERE entry_time LIKE ? AND option_symbol LIKE ? "
            "ORDER BY entry_time ASC LIMIT 100",
            (f"{day}%", _sym_like(_req_idx())),
        ).fetchall()
    finally:
        con.close()

    result = []
    for r in rows:
        r = dict(r)
        entry = r.get("entry_price") or 0
        sl = r.get("current_stop")
        t1 = r.get("target_reference")
        tgt_pts = r.get("target_points") or 0
        t2 = round(entry + 2 * tgt_pts, 2) if entry and tgt_pts else None
        stype = r.get("strategy_type") or ""
        direction = "CE" if stype.upper().startswith("CE") else "PE"
        parts = stype.split("_", 1)
        label = parts[1] if len(parts) > 1 else stype
        # SENSEX index-level prices (populated for new trades; None for old rows)
        sx_entry = r.get("sensex_entry")
        sx_sl    = r.get("sensex_sl")
        sx_t1    = r.get("sensex_t1")
        sx_t2    = r.get("sensex_t2")
        result.append({
            "time":         r.get("entry_time"),
            "direction":    direction,
            "strategy":     label,
            "entry":        entry,
            "sl":           round(sl, 2) if sl is not None else None,
            "t1":           round(t1, 2) if t1 is not None else None,
            "t2":           t2,
            "status":       r.get("status"),
            "exit_price":   r.get("exit_price"),
            "exit_time":    r.get("exit_time"),
            "exit_reason":  r.get("exit_reason"),
            # SENSEX index-level — use these for chart markers on index candle chart
            "sensex_entry": round(sx_entry, 2) if sx_entry is not None else None,
            "sensex_sl":    round(sx_sl,    2) if sx_sl    is not None else None,
            "sensex_t1":    round(sx_t1,    2) if sx_t1    is not None else None,
            "sensex_t2":    round(sx_t2,    2) if sx_t2    is not None else None,
        })
    return jsonify(result)


# ── API: pnl timeseries (for chart) ──────────────────────────────────────────

@app.get("/api/pnl")
def api_pnl():
    con = _conn()
    if not con:
        return jsonify([])
    rows = con.execute(
        "SELECT exit_time, realized_pnl, strategy_type, option_symbol "
        "FROM trades WHERE status='CLOSED' AND exit_time IS NOT NULL "
        "AND option_symbol LIKE ? "
        "ORDER BY exit_time ASC LIMIT 200",
        (_sym_like(_req_idx()),),
    ).fetchall()
    con.close()
    return jsonify([dict(r) for r in rows])


# ── API: Fair Value Gap + CPR ─────────────────────────────────────────────────

@app.get("/api/fvg")
def api_fvg():
    """
    Return daily FVGs (bullish + bearish) and CPR for the current session.
    Fetches the last ~30 days of daily candles for the selected index
    (?underlying=) via Zerodha historical API.
    Returns: { cpr, fvg_bullish: [...], fvg_bearish: [...], prev_ohlc, error? }
    """
    try:
        kite = _get_kite_safe()
        if not kite:
            return jsonify({"error": "Kite not authenticated"}), 200

        from datetime import timedelta
        from utils.time_utils import IST, today_ist
        from market.historical_data import get_spot_token
        today = today_ist()
        start = today - timedelta(days=30)
        candles = kite.historical_data(get_spot_token(_req_idx()), start, today, "day")

        # Filter for completed sessions prior to today so CPR, pivot levels,
        # and daily FVGs are never calculated from today's in-progress candle.
        completed = []
        for c in candles:
            d = c.get("date")
            ts = IST.localize(d) if getattr(d, "tzinfo", None) is None and hasattr(d, "tzinfo") else d
            c_date = ts.date() if hasattr(ts, "date") else str(ts)[:10]
            if isinstance(c_date, str):
                if c_date < str(today):
                    completed.append(c)
            else:
                if c_date < today:
                    completed.append(c)

        if len(completed) < 3:
            return jsonify({"error": "Insufficient daily candle data"}), 200

        # Use yesterday (last completed session) as the base for CPR
        prev = completed[-1]
        H, L, C = prev["high"], prev["low"], prev["close"]
        # CPR + pivot levels use the SAME prior-day H/L/C as the bot: rebuilt from the session's
        # 1-minute candles (fetch_previous_day_hl), because Kite's DAILY bar for the NSE indices
        # can carry a bad close/high.  The FVG scan below keeps using the daily candles.
        try:
            _pd = prev["date"].date() if hasattr(prev["date"], "date") else prev["date"]
            mins = kite.historical_data(
                get_spot_token(_req_idx()), f"{_pd} 09:00:00", f"{_pd} 16:00:00", interval="minute")
            if mins:
                H = max(float(m["high"]) for m in mins)
                L = min(float(m["low"]) for m in mins)
                C = float(mins[-1]["close"])
        except Exception:
            pass   # keep the daily bar
        P  = (H + L + C) / 3
        BC = (H + L) / 2
        TC = 2 * P - BC
        top    = max(TC, BC)
        bottom = min(TC, BC)
        width  = round(top - bottom, 2)

        # CPR width classification — thresholds scale with the index level
        # (equivalent to 150 / 400 pts at SENSEX ~80,000).
        if width < C * 0.0019:
            cpr_tag = "NARROW"
            cpr_hint = "Trending day expected"
        elif width < C * 0.005:
            cpr_tag = "MEDIUM"
            cpr_hint = "Moderate range — watch CPR test"
        else:
            cpr_tag = "WIDE"
            cpr_hint = "Choppy / sideways day expected"

        # Close vs CPR
        if C < bottom:
            cpr_bias = "BEARISH"
        elif C > top:
            cpr_bias = "BULLISH"
        else:
            cpr_bias = "NEUTRAL"

        # FVG scan — 3-candle pattern on completed daily sessions
        fvg_bullish = []   # low[i] > high[i-2]
        fvg_bearish = []   # high[i] < low[i-2]
        for i in range(2, len(completed)):
            d0, d1, d2 = completed[i-2], completed[i-1], completed[i]
            d0_dt = d0.get("date")
            d2_dt = d2.get("date")
            d0_str = str(d0_dt.date()) if hasattr(d0_dt, "date") else str(d0_dt)[:10]
            d2_str = str(d2_dt.date()) if hasattr(d2_dt, "date") else str(d2_dt)[:10]
            # Bullish FVG
            if d2["low"] > d0["high"]:
                gap = round(d2["low"] - d0["high"], 2)
                mid = round((d2["low"] + d0["high"]) / 2, 2)
                fvg_bullish.append({
                    "date_from": d0_str,
                    "date_to":   d2_str,
                    "top":       round(d2["low"], 2),
                    "bottom":    round(d0["high"], 2),
                    "mid":       mid,
                    "gap":       gap,
                    # Is current price inside, above or below?
                })
            # Bearish FVG
            if d2["high"] < d0["low"]:
                gap = round(d0["low"] - d2["high"], 2)
                mid = round((d0["low"] + d2["high"]) / 2, 2)
                fvg_bearish.append({
                    "date_from": d0_str,
                    "date_to":   d2_str,
                    "top":       round(d0["low"], 2),
                    "bottom":    round(d2["high"], 2),
                    "mid":       mid,
                    "gap":       gap,
                })

        # Keep only the most recent 3 of each type (most relevant)
        fvg_bullish = fvg_bullish[-3:]
        fvg_bearish = fvg_bearish[-3:]

        # Overall directional bias combining CPR + FVG
        bull_fvg_nearby = any(
            f["bottom"] <= C <= f["top"] or C > f["bottom"]
            for f in fvg_bullish
        )
        bear_fvg_nearby = any(
            f["bottom"] <= C <= f["top"] or C < f["top"]
            for f in fvg_bearish
        )

        if cpr_bias == "BULLISH" or (cpr_bias == "NEUTRAL" and bull_fvg_nearby and not bear_fvg_nearby):
            overall = "BULLISH"
        elif cpr_bias == "BEARISH" or (cpr_bias == "NEUTRAL" and bear_fvg_nearby and not bull_fvg_nearby):
            overall = "BEARISH"
        else:
            overall = "NEUTRAL"

        # Compute full pivot levels (R1/R2/R3/S1/S2/S3) using the same
        # formula the bot uses so the sidebar shows them before the bot starts.
        env = dotenv_values(ENV_FILE)
        pivot_formula = env.get("PIVOT_FORMULA", "FIBONACCI").upper()
        rng = H - L
        if pivot_formula == "TRADITIONAL":
            r1 = 2 * P - L
            r2 = P + rng
            r3 = H + 2 * (P - L)
            s1 = 2 * P - H
            s2 = P - rng
            s3 = L - 2 * (H - P)
        else:  # FIBONACCI (default)
            r1 = P + 0.382 * rng
            r2 = P + 0.618 * rng
            r3 = P + 1.000 * rng
            s1 = P - 0.382 * rng
            s2 = P - 0.618 * rng
            s3 = P - 1.000 * rng

        prev_dt = prev.get("date")
        prev_date_str = str(prev_dt.date()) if hasattr(prev_dt, "date") else str(prev_dt)[:10]

        return jsonify({
            "underlying": _req_idx(),
            "prev_ohlc": {
                "date":  prev_date_str,
                "high":  round(H, 2),
                "low":   round(L, 2),
                "close": round(C, 2),
            },
            "cpr": {
                "tc":     round(top, 2),
                "pivot":  round(P, 2),
                "bc":     round(bottom, 2),
                "width":  width,
                "tag":    cpr_tag,
                "hint":   cpr_hint,
                "bias":   cpr_bias,
            },
            "pivot_levels": {
                "pivot": round(P,  2),
                "r1":    round(r1, 2),
                "r2":    round(r2, 2),
                "r3":    round(r3, 2),
                "s1":    round(s1, 2),
                "s2":    round(s2, 2),
                "s3":    round(s3, 2),
                "prev_high":  round(H, 2),
                "prev_low":   round(L, 2),
                "prev_close": round(C, 2),
                "formula":    pivot_formula,
            },
            "fvg_bullish": fvg_bullish,
            "fvg_bearish": fvg_bearish,
            "overall_bias": overall,
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 200


# ── API: shadow / paper trade results ────────────────────────────────────────

@app.get("/api/shadow/trades")
def api_shadow_trades():
    """
    Return PAPER/SHADOW trades with full risk detail.
    Only rows whose entry_order_id starts with 'PAPER_' are true simulated trades.

    Query params:
      date : YYYY-MM-DD — filter by entry date (IST).  Omit for all dates.
    """
    date_filter = request.args.get("date", "").strip() or None
    con = _conn()
    if not con:
        return jsonify([])
    try:
        if date_filter:
            rows = con.execute(
                "SELECT * FROM trades "
                "WHERE entry_order_id LIKE 'PAPER_%' AND entry_time LIKE ? "
                "ORDER BY created_at DESC LIMIT 500",
                (f"{date_filter}%",),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT * FROM trades "
                "WHERE entry_order_id LIKE 'PAPER_%' "
                "ORDER BY created_at DESC LIMIT 500",
            ).fetchall()
    finally:
        con.close()
    return jsonify([dict(r) for r in rows])


@app.get("/api/shadow/trades/<trade_id>")
def api_shadow_trade_detail(trade_id: str):
    """Return a single PAPER/SHADOW trade by trade_id."""
    con = _conn()
    if not con:
        return jsonify(None), 404
    row = con.execute(
        "SELECT * FROM trades WHERE trade_id=? AND entry_order_id LIKE 'PAPER_%'",
        (trade_id,),
    ).fetchone()
    con.close()
    return jsonify(dict(row) if row else None), (200 if row else 404)


@app.get("/api/shadow/dates")
def api_shadow_dates():
    """Return distinct entry dates (YYYY-MM-DD) for PAPER/SHADOW trades, newest first."""
    con = _conn()
    if not con:
        return jsonify([])
    rows = con.execute(
        "SELECT DISTINCT substr(entry_time,1,10) AS d FROM trades "
        "WHERE entry_order_id LIKE 'PAPER_%' AND entry_time IS NOT NULL "
        "ORDER BY d DESC"
    ).fetchall()
    con.close()
    return jsonify([r["d"] for r in rows if r["d"]])


@app.get("/api/shadow/active")
def api_shadow_active():
    """
    Return the currently OPEN shadow/paper trade merged with live bot state.

    Combines:
      - DB row (entry price, SL pts, TSL pts, target pts, current_stop, highest_ltp)
      - .bot_state.json (live SENSEX LTP, bot_state machine state)
      - Zerodha REST quote for the active option symbol (live option LTP)

    The frontend polls this every 2 s to drive the live order tracker panel.
    """
    con = _conn()
    if not con:
        return jsonify(None)
    row = con.execute(
        "SELECT * FROM trades "
        "WHERE entry_order_id LIKE 'PAPER_%' AND status='OPEN' "
        "ORDER BY created_at DESC LIMIT 1"
    ).fetchone()
    con.close()
    if not row:
        return jsonify(None)

    trade = dict(row)

    # Merge live state from the trade's own index (per-index state file)
    ltp = None
    bot_state = None
    try:
        st = _merge_live_trade_state(trade, _idx_from_symbol(trade.get("option_symbol")))
        if st:
            ltp = st.get("ltp")
            bot_state = st.get("bot_state")
            trade["updated_at"] = st.get("updated_at")
    except Exception:
        pass

    trade["live_ltp"]  = ltp
    trade["bot_state"] = bot_state

    # Fetch live option LTP from Zerodha REST so the shadow P&L reflects the
    # actual option premium rather than the SENSEX spot price.
    # Only attempted when symbol is available; silently skipped on any error.
    option_symbol = trade.get("option_symbol")
    trade["option_ltp"] = None
    if option_symbol:
        try:
            kite = _get_kite_safe()
            if kite:
                _ex = _opt_exch_for_symbol(option_symbol)
                q = kite.quote([f"{_ex}:{option_symbol}"])
                opt_ltp = q.get(f"{_ex}:{option_symbol}", {}).get("last_price")
                if opt_ltp is not None:
                    trade["option_ltp"] = float(opt_ltp)
        except Exception:
            pass

    # Expose the break-even trigger points so the UI can compute TSL steps
    # correctly.  be_points is not stored in the DB — derive it from the .env
    # BREAK_EVEN_TRIGGER_POINTS setting (global for all trades).
    try:
        env_path = Path(__file__).resolve().parent.parent / ".env"
        _env = {k: v for k, v in (
            line.strip().split("=", 1)
            for line in env_path.read_text().splitlines()
            if "=" in line and not line.strip().startswith("#")
        )}
        trade["be_points"] = float(_env.get("BREAK_EVEN_TRIGGER_POINTS", 30))
    except Exception:
        trade["be_points"] = 30.0

    return jsonify(trade)


@app.get("/shadow")
def shadow_results_page():
    return render_template("shadow_results.html")

# ── API: LIVE bot orders (incl. rejected) ─────────────────────────────────────

_LIVE_TRADE_SQL = (
    "trade_mode='LIVE' AND (entry_order_id IS NULL OR entry_order_id NOT LIKE 'PAPER_%')"
)


@app.get("/api/live/trades")
def api_live_trades():
    """LIVE trades with ATR / SL / BE / TSL / Target detail.  Query: date=YYYY-MM-DD."""
    date_filter = request.args.get("date", "").strip() or None
    con = _conn()
    if not con:
        return jsonify([])
    try:
        if date_filter:
            rows = con.execute(
                f"SELECT * FROM trades WHERE {_LIVE_TRADE_SQL} AND entry_time LIKE ? "
                "ORDER BY created_at DESC LIMIT 500",
                (f"{date_filter}%",),
            ).fetchall()
        else:
            rows = con.execute(
                f"SELECT * FROM trades WHERE {_LIVE_TRADE_SQL} "
                "ORDER BY created_at DESC LIMIT 500"
            ).fetchall()
    finally:
        con.close()
    return jsonify([dict(r) for r in rows])


@app.get("/api/live/dates")
def api_live_dates():
    """Distinct dates having LIVE trades or LIVE order events (incl. rejected), newest first."""
    con = _conn()
    if not con:
        return jsonify([])
    try:
        dates = {
            r["d"] for r in con.execute(
                f"SELECT DISTINCT substr(entry_time,1,10) AS d FROM trades "
                f"WHERE {_LIVE_TRADE_SQL} AND entry_time IS NOT NULL"
            ).fetchall() if r["d"]
        }
        try:
            dates |= {
                r["d"] for r in con.execute(
                    "SELECT DISTINCT substr(ts,1,10) AS d FROM live_order_events"
                ).fetchall() if r["d"]
            }
        except sqlite3.OperationalError:
            pass   # events table not created yet (bot not started since upgrade)
    finally:
        con.close()
    return jsonify(sorted(dates, reverse=True))


@app.get("/api/live/events")
def api_live_events():
    """
    LIVE order-event history (ENTRY_SENT / ENTRY_REJECTED / ENTRY_FILLED / SL_PLACED /
    SL_MODIFIED / BREAK_EVEN / EXIT_FILLED ...), newest first.
    Query: date=YYYY-MM-DD, trade_id=..., type=ENTRY_REJECTED
    """
    date_filter = request.args.get("date", "").strip() or None
    trade_id    = request.args.get("trade_id", "").strip() or None
    ev_type     = request.args.get("type", "").strip() or None
    con = _conn()
    if not con:
        return jsonify([])
    where, params = [], []
    if date_filter:
        where.append("ts LIKE ?"); params.append(f"{date_filter}%")
    if trade_id:
        where.append("trade_id = ?"); params.append(trade_id)
    if ev_type:
        where.append("event_type = ?"); params.append(ev_type)
    sql = "SELECT * FROM live_order_events"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT 2000"
    try:
        rows = con.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        return jsonify([])
    finally:
        con.close()
    out = []
    for r in rows:
        d = dict(r)
        if d.get("extra"):
            try:
                d["extra"] = json.loads(d["extra"])
            except Exception:
                pass
        out.append(d)
    return jsonify(out)


@app.get("/api/live/active")
def api_live_active():
    """Currently OPEN LIVE trade merged with live bot state (stop, high, BE, trail, target)."""
    con = _conn()
    if not con:
        return jsonify(None)
    try:
        row = con.execute(
            f"SELECT * FROM trades WHERE {_LIVE_TRADE_SQL} AND status='OPEN' "
            "ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
    finally:
        con.close()
    if not row:
        return jsonify(None)

    trade = dict(row)
    ltp = bot_state = None
    try:
        st = _merge_live_trade_state(trade, _idx_from_symbol(trade.get("option_symbol")))
        if st:
            ltp = st.get("ltp")
            bot_state = st.get("bot_state")
            trade["updated_at"] = st.get("updated_at")
    except Exception:
        pass
    trade["live_ltp"] = ltp
    trade["bot_state"] = bot_state

    trade["option_ltp"] = None
    sym = trade.get("option_symbol")
    if sym:
        try:
            kite = _get_kite_safe()
            if kite:
                _ex = _opt_exch_for_symbol(sym)
                q = kite.quote([f"{_ex}:{sym}"])
                v = q.get(f"{_ex}:{sym}", {}).get("last_price")
                if v is not None:
                    trade["option_ltp"] = float(v)
        except Exception:
            pass
    return jsonify(trade)


@app.get("/live")
def live_results_page():
    return render_template("live_results.html")




# ── API: bot control ──────────────────────────────────────────────────────────

@app.post("/api/bot/start")
def api_bot_start():
    resume_bot()   # explicit Start lifts a manual-Stop pause
    if _is_bot_running():
        return jsonify({"ok": False, "error": "Bot already running"}), 400
    _start_bot_proc()
    pid = _read_pid()
    return jsonify({"ok": True, "pid": pid})


@app.post("/api/bot/stop")
def api_bot_stop():
    # Pause first so the watchdog / launcher can't restart it mid-stop; only
    # Start lifts the pause.
    pause_bot("dashboard Stop")
    if not _is_bot_running():
        return jsonify({"ok": False, "paused": True, "error": "Bot is not running"}), 400
    killed = _stop_bot()
    still_running = _is_bot_running()
    return jsonify({"ok": killed and not still_running, "paused": True,
                    "still_running": still_running})


@app.get("/api/watchdog/status")
def api_watchdog_status():
    """Return the current state of the self-healing watchdog thread."""
    return jsonify({
        **_watchdog_state,
        "bot_running":      _is_bot_running(),
        "bot_paused":       is_paused(),
        "log_stale_secs":   _LOG_STALE_SECS,
        "zombie_threshold": _LOG_STALE_SECS,
    })


# ── API: env config ───────────────────────────────────────────────────────────

# Keys that are safe to expose to the UI (exclude secrets)
_SAFE_KEYS = {
    "TRADING_MODE", "ENABLE_LIVE_TRADING", "UNDERLYING", "QUANTITY",
    "ENABLE_SENSEX", "ENABLE_NIFTY", "ENABLE_FINNIFTY", "ENABLE_BANKNIFTY", "ACTIVE_UNDERLYINGS",
    "NUM_LOTS", "INDEX_LOT_SIZES", "LOT_SIZES",
    "LOT_SIZE_SENSEX", "LOT_SIZE_NIFTY", "LOT_SIZE_FINNIFTY", "LOT_SIZE_BANKNIFTY",
    "SENSEX_LOT_SIZE", "NIFTY_LOT_SIZE", "FINNIFTY_LOT_SIZE", "BANKNIFTY_LOT_SIZE",
    "INITIAL_SL_POINTS", "BREAK_EVEN_TRIGGER_POINTS", "TRAIL_STEP_POINTS",
    "INITIAL_TARGET_OFFSET_POINTS", "TARGET_TRAIL_STEP_POINTS",
    "FORCE_EXIT_TIME", "NO_NEW_ENTRY_AFTER", "TIMEZONE",
    "EXPIRY_MODE", "CONFIGURED_EXPIRY", "DB_PATH", "LOG_LEVEL",
    "KITE_TOTP_SECRET", "KITE_USER_ID", "KITE_USERNAME",
    "ENABLE_EMA_STRATEGY",
    "EMA_QUANTITY", "EMA_TARGET_RR", "EMA_NO_NEW_ENTRY_AFTER", "EMA_COOLDOWN_CANDLES",
    "EMA_SCAN_START", "EMA_RSI_PERIOD", "EMA_RSI_CE_MIN", "EMA_RSI_PE_MAX", "EMA_PULLBACK_TOL_PTS",
    "EMA_SKIP_SMART_FILTERS", "EMA_OPTION_EMA_CHECK", "EMA_MAX_SLIPPAGE_PCT",
    "EXPIRY_DAY_ROLLOVER_TIME",
    "EMA_SWING_LENGTH", "EMA_SWING_BUFFER_ATR", "EMA_SL_MIN_ATR", "EMA_SL_MAX_ATR",
    "EMA_SL_FALLBACK_ATR", "EMA_OPTION_DELTA", "EMA_EXPIRY_DELTA", "EMA_MAX_SL_PCT",
    "EMA_EXPIRY_MAX_SL_PCT", "EMA_HARD_SL_CUSHION", "EMA_MAX_RISK_RUPEES",
    "EMA_BE_TRIGGER_R", "EMA_BE_BUFFER_PTS", "EMA_TRAIL_ATR_MULT", "EMA_TRAIL_EMA9_EXIT", "EMA_PREMIUM_GIVEBACK_PCT",
    "EMA_TIME_STOP_BARS", "EMA_TIME_STOP_MIN_R", "EMA_MIN_ROOM_R", "EMA_COLLAPSE_CLOSES",
    "EMA_PROFIT_LOCK", "EMA_MAX_TRADES_PER_DAY", "EMA_MAX_CONSEC_LOSSES",
    "EMA_EXPIRY_NO_ENTRY_AFTER",
    "ENABLE_ORB_STRATEGY",
    "ENABLE_MOMENTUM_PHASE", "MOMENTUM_MIN_BODY_PTS",
    "MOMENTUM_WINDOW_START", "MOMENTUM_WINDOW_END",
    # Order Block strategy
    "ENABLE_OB_STRATEGY", "OB_SWING_LENGTH", "OB_MAX_ATR_MULT",
    "OB_ATR_PERIOD", "OB_MAX_BLOCKS", "OB_INVALIDATION",
    # TRB strategy
    "ENABLE_TRB_STRATEGY", "TRB_CANDLE_START_TIME", "TRB_CANDLE_DURATION_MINS",
    "TRB_MIN_BODY_RATIO", "TRB_BUFFER_ATR_MULT",
    # VWAP Retest strategy
    "ENABLE_VWAP_STRATEGY", "ENABLE_CE_VWAP", "ENABLE_PE_VWAP", "VWAP_RETEST_LOOKBACK", "VWAP_MIN_BOUNCE_PTS",
    "VWAP_MAX_SUBMERGED_CANDLES", "ENABLE_VWAP_LEVEL_FILTER", "VWAP_LEVEL_MIN_ROOM_ATR",
    "VWAP_LEVEL_USE_PIVOTS", "VWAP_LEVEL_USE_DAY_EXTREMES",
    # Pivot Levels + EMA filter
    "ENABLE_PIVOT_LEVELS", "PIVOT_ZONE_BUFFER", "PIVOT_COUNTER_TREND_BLOCK", "PIVOT_BREAKOUT_CONFIRM",
    "ENABLE_PIVOT_STRATEGY", "PIVOT_SUSTAIN_CANDLES", "PIVOT_SL_MODE", "PIVOT_SL_ATR_MULT",
    "PIVOT_SL_BUFFER_ATR", "PIVOT_MIN_ROOM_R", "PIVOT_BE_TRIGGER_R", "PIVOT_BE_BUFFER_PTS",
    "PIVOT_T1_LOCK_PCT", "PIVOT_TRAIL_ATR_MULT", "PIVOT_HARD_SL_CUSHION", "PIVOT_MAX_TRADES_PER_DAY",
    # PDHL Breakout strategy
    "ENABLE_PDHL_STRATEGY", "PDHL_BUFFER_PTS",
    # NATR Trailing Stop strategy
    "ENABLE_NATR_STRATEGY", "NATR_PERIOD", "NATR_MULT",
    # ATR Copilot strategy
    "ENABLE_ATR_COPILOT_STRATEGY", "ATR_COPILOT_PERIOD", "ATR_COPILOT_EMA_PERIOD",
    "ATR_COPILOT_BAND_MULT", "ATR_COPILOT_MIN_RR", "ATR_COPILOT_LONG_MIN_RR",
    # Smart Entry filters
    "SMART_ENTRY_MIN_BODY_ATR_RATIO", "SMART_ENTRY_REQUIRE_EMA_SLOPE",
    "SMART_ENTRY_COOLDOWN_CANDLES", "SMART_ENTRY_MIN_EMA_GAP_PTS",
    "SMART_ENTRY_REQUIRE_EMA_GAP_WIDENING", "SMART_ENTRY_REQUIRE_15M_TREND",
    "SMART_ENTRY_SQUEEZE_BYPASS", "SMART_ENTRY_SQUEEZE_CANDLES",
    "SMART_ENTRY_SQUEEZE_BODY_ATR_RATIO",
    # Spot ATR risk (Mode C/D)
    "USE_SPOT_ATR_RISK", "SPOT_ATR_PERIOD", "SPOT_ATR_SL_MULT",
    "SPOT_ATR_TARGET_RR", "SPOT_ATR_TRAIL_RR",
    # Expiry Iron Fly strategy
    "ENABLE_EXPIRY_FLY", "FLY_ENTRY_TIME", "FLY_EXIT_TIME", "FLY_WING_POINTS",
    "FLY_STOP_PCT", "FLY_QUANTITY", "FLY_MIN_CREDIT", "FLY_EXTRA_SLIPPAGE_PTS",
    # Smart exit
    "ENABLE_SMART_EXIT", "ENABLE_REVERSAL_EXIT", "ENABLE_EMA_COLLAPSE_EXIT",
    "ENABLE_PROFIT_LOCK_EXIT", "ENABLE_TIME_DECAY_EXIT", "ENABLE_DAILY_LOSS_LIMIT",
    "PROFIT_LOCK_MULTIPLIER", "TIME_DECAY_EXIT_AFTER",
    "TIME_DECAY_MIN_PNL_PTS", "DAILY_LOSS_LIMIT_RUPEES",
}

_EDITABLE_KEYS = {
    "TRADING_MODE", "QUANTITY", "ENABLE_SENSEX", "ENABLE_NIFTY", "ENABLE_FINNIFTY", "ENABLE_BANKNIFTY", "ACTIVE_UNDERLYINGS",
    "NUM_LOTS", "INDEX_LOT_SIZES", "LOT_SIZES",
    "LOT_SIZE_SENSEX", "LOT_SIZE_NIFTY", "LOT_SIZE_FINNIFTY", "LOT_SIZE_BANKNIFTY",
    "SENSEX_LOT_SIZE", "NIFTY_LOT_SIZE", "FINNIFTY_LOT_SIZE", "BANKNIFTY_LOT_SIZE",
    "INITIAL_SL_POINTS", "BREAK_EVEN_TRIGGER_POINTS",
    "TRAIL_STEP_POINTS", "INITIAL_TARGET_OFFSET_POINTS", "FORCE_EXIT_TIME",
    "NO_NEW_ENTRY_AFTER", "CONFIGURED_EXPIRY", "EXPIRY_MODE", "LOG_LEVEL",
    "ENABLE_LIVE_TRADING", "KITE_TOTP_SECRET",
    "ENABLE_EMA_STRATEGY",
    "EMA_QUANTITY", "EMA_TARGET_RR", "EMA_NO_NEW_ENTRY_AFTER", "EMA_COOLDOWN_CANDLES",
    "EMA_SCAN_START", "EMA_RSI_PERIOD", "EMA_RSI_CE_MIN", "EMA_RSI_PE_MAX", "EMA_PULLBACK_TOL_PTS",
    "EMA_SKIP_SMART_FILTERS", "EMA_OPTION_EMA_CHECK", "EMA_MAX_SLIPPAGE_PCT",
    "EXPIRY_DAY_ROLLOVER_TIME",
    "EMA_SWING_LENGTH", "EMA_SWING_BUFFER_ATR", "EMA_SL_MIN_ATR", "EMA_SL_MAX_ATR",
    "EMA_SL_FALLBACK_ATR", "EMA_OPTION_DELTA", "EMA_EXPIRY_DELTA", "EMA_MAX_SL_PCT",
    "EMA_EXPIRY_MAX_SL_PCT", "EMA_HARD_SL_CUSHION", "EMA_MAX_RISK_RUPEES",
    "EMA_BE_TRIGGER_R", "EMA_BE_BUFFER_PTS", "EMA_TRAIL_ATR_MULT", "EMA_TRAIL_EMA9_EXIT", "EMA_PREMIUM_GIVEBACK_PCT",
    "EMA_TIME_STOP_BARS", "EMA_TIME_STOP_MIN_R", "EMA_MIN_ROOM_R", "EMA_COLLAPSE_CLOSES",
    "EMA_PROFIT_LOCK", "EMA_MAX_TRADES_PER_DAY", "EMA_MAX_CONSEC_LOSSES",
    "EMA_EXPIRY_NO_ENTRY_AFTER",
    "ENABLE_ORB_STRATEGY",
    "ENABLE_MOMENTUM_PHASE", "MOMENTUM_MIN_BODY_PTS",
    "MOMENTUM_WINDOW_START", "MOMENTUM_WINDOW_END",
    # Order Block strategy
    "ENABLE_OB_STRATEGY", "OB_SWING_LENGTH", "OB_MAX_ATR_MULT",
    "OB_ATR_PERIOD", "OB_MAX_BLOCKS", "OB_INVALIDATION",
    # TRB strategy
    "ENABLE_TRB_STRATEGY", "TRB_CANDLE_START_TIME", "TRB_CANDLE_DURATION_MINS",
    "TRB_MIN_BODY_RATIO", "TRB_BUFFER_ATR_MULT",
    # VWAP Retest strategy
    "ENABLE_VWAP_STRATEGY", "ENABLE_CE_VWAP", "ENABLE_PE_VWAP", "VWAP_RETEST_LOOKBACK", "VWAP_MIN_BOUNCE_PTS",
    "VWAP_MAX_SUBMERGED_CANDLES", "ENABLE_VWAP_LEVEL_FILTER", "VWAP_LEVEL_MIN_ROOM_ATR",
    "VWAP_LEVEL_USE_PIVOTS", "VWAP_LEVEL_USE_DAY_EXTREMES",
    # Pivot Levels + EMA filter
    "ENABLE_PIVOT_LEVELS", "PIVOT_ZONE_BUFFER", "PIVOT_COUNTER_TREND_BLOCK", "PIVOT_BREAKOUT_CONFIRM",
    "ENABLE_PIVOT_STRATEGY", "PIVOT_SUSTAIN_CANDLES", "PIVOT_SL_MODE", "PIVOT_SL_ATR_MULT",
    "PIVOT_SL_BUFFER_ATR", "PIVOT_MIN_ROOM_R", "PIVOT_BE_TRIGGER_R", "PIVOT_BE_BUFFER_PTS",
    "PIVOT_T1_LOCK_PCT", "PIVOT_TRAIL_ATR_MULT", "PIVOT_HARD_SL_CUSHION", "PIVOT_MAX_TRADES_PER_DAY",
    # PDHL Breakout strategy
    "ENABLE_PDHL_STRATEGY", "PDHL_BUFFER_PTS",
    # NATR Trailing Stop strategy
    "ENABLE_NATR_STRATEGY", "NATR_PERIOD", "NATR_MULT",
    # ATR Copilot strategy
    "ENABLE_ATR_COPILOT_STRATEGY", "ATR_COPILOT_PERIOD", "ATR_COPILOT_EMA_PERIOD",
    "ATR_COPILOT_BAND_MULT", "ATR_COPILOT_MIN_RR", "ATR_COPILOT_LONG_MIN_RR",
    # Smart Entry filters
    "SMART_ENTRY_MIN_BODY_ATR_RATIO", "SMART_ENTRY_REQUIRE_EMA_SLOPE",
    "SMART_ENTRY_COOLDOWN_CANDLES", "SMART_ENTRY_MIN_EMA_GAP_PTS",
    "SMART_ENTRY_REQUIRE_EMA_GAP_WIDENING", "SMART_ENTRY_REQUIRE_15M_TREND",
    "SMART_ENTRY_SQUEEZE_BYPASS", "SMART_ENTRY_SQUEEZE_CANDLES",
    "SMART_ENTRY_SQUEEZE_BODY_ATR_RATIO",
    # Spot ATR risk (Mode C/D)
    "USE_SPOT_ATR_RISK", "SPOT_ATR_PERIOD", "SPOT_ATR_SL_MULT",
    "SPOT_ATR_TARGET_RR", "SPOT_ATR_TRAIL_RR",
    # Expiry Iron Fly strategy
    "ENABLE_EXPIRY_FLY", "FLY_ENTRY_TIME", "FLY_EXIT_TIME", "FLY_WING_POINTS",
    "FLY_STOP_PCT", "FLY_QUANTITY", "FLY_MIN_CREDIT", "FLY_EXTRA_SLIPPAGE_PTS",
    # Smart exit
    "ENABLE_SMART_EXIT", "ENABLE_REVERSAL_EXIT", "ENABLE_EMA_COLLAPSE_EXIT",
    "ENABLE_PROFIT_LOCK_EXIT", "ENABLE_TIME_DECAY_EXIT", "ENABLE_DAILY_LOSS_LIMIT",
    "PROFIT_LOCK_MULTIPLIER", "TIME_DECAY_EXIT_AFTER",
    "TIME_DECAY_MIN_PNL_PTS", "DAILY_LOSS_LIMIT_RUPEES",
}


@app.get("/api/env")
def api_env_get():
    env = dotenv_values(ENV_FILE)
    result = {k: v for k, v in env.items() if k in _SAFE_KEYS}
    # Add a safe flag so the UI knows the password is stored (without exposing it)
    result["KITE_PASSWORD_SET"] = bool(env.get("KITE_PASSWORD", "").strip())
    return jsonify(result)


@app.post("/api/env")
def api_env_post():
    try:
        from config import settings
        from dotenv import load_dotenv
        data: dict = request.get_json(force=True) or {}
        updated = {}
        for key, value in data.items():
            if key not in _EDITABLE_KEYS:
                continue
            _set_env_key(key, str(value))
            os.environ[key] = str(value)
            updated[key] = value

        # Reload settings in memory so the Flask process immediately picks them up
        load_dotenv(dotenv_path=ENV_FILE, override=True)
        # Manually sync key attributes to settings module
        for key, val in updated.items():
            if hasattr(settings, key):
                orig_type = type(getattr(settings, key))
                try:
                    if orig_type is bool:
                        cast_val = str(val).lower() in ("true", "1", "yes")
                    elif orig_type is int:
                        cast_val = int(val)
                    elif orig_type is float:
                        cast_val = float(val)
                    else:
                        cast_val = str(val)
                    setattr(settings, key, cast_val)
                except Exception:
                    pass
        return jsonify({"ok": True, "updated": updated})
    except Exception as exc:
        import traceback
        return jsonify({"ok": False, "error": str(exc), "detail": traceback.format_exc()}), 500


# ── API: live Zerodha positions + orders ──────────────────────────────────────

def _get_kite_safe():
    """Return an authenticated KiteConnect instance, or None on failure."""
    try:
        from broker.kite_client import get_kite
        return get_kite()
    except Exception:
        return None


@app.get("/api/zerodha/positions")
def api_zerodha_positions():
    """Fetch live day positions directly from Zerodha."""
    kite = _get_kite_safe()
    if not kite:
        return jsonify({"error": "Kite client unavailable — check API key/token"}), 503
    try:
        day = kite.positions().get("day", [])
        # Enrich with computed fields
        for p in day:
            p["pnl"] = p.get("pnl", 0)
            p["unrealised"] = p.get("unrealised", 0)
        return jsonify(day)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.get("/api/zerodha/orders")
def api_zerodha_orders():
    """Fetch today's orders from Zerodha."""
    kite = _get_kite_safe()
    if not kite:
        return jsonify({"error": "Kite client unavailable"}), 503
    try:
        orders = kite.orders()
        return jsonify(orders)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.post("/api/zerodha/import")
def api_zerodha_import():
    """
    Import an existing open Zerodha position into trades.db so the bot
    can take over trailing stop management on next start.

    Body JSON:
    {
        "tradingsymbol": "SENSEX2691075100CE",
        "entry_price":   294.25,
        "highest_ltp":   310.00,   // optional, defaults to entry_price
        "sl_points":     30,       // optional, from .env
        "be_points":     30,       // optional, from .env
        "trail_points":  10,       // optional, from .env
        "target_pts":    50        // optional, from .env
    }
    """
    import uuid as _uuid
    from dotenv import dotenv_values as _dv
    from utils.price_utils import round_to_tick as _rtt
    from persistence.models import init_db as _init, upsert_trade as _upsert, fetch_active_trade as _fat
    from broker.instrument_repository import find_instrument, load_instruments
    from utils.time_utils import IST as _IST

    data: dict = request.get_json(force=True) or {}
    symbol = data.get("tradingsymbol", "").strip()
    if not symbol:
        return jsonify({"ok": False, "error": "tradingsymbol is required"}), 400

    # Check no active trade exists
    _init()
    active = _fat()
    if active:
        return jsonify({
            "ok": False,
            "error": f"Active trade already exists: {active['trade_id']} ({active['option_symbol']}). "
                     "Close it first."
        }), 409

    # Fetch position from Zerodha to verify qty
    kite = _get_kite_safe()
    if not kite:
        return jsonify({"ok": False, "error": "Kite client unavailable"}), 503

    try:
        positions = kite.positions().get("day", [])
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Could not fetch positions: {exc}"}), 500

    pos = next((p for p in positions if p["tradingsymbol"] == symbol), None)
    if not pos:
        return jsonify({"ok": False, "error": f"'{symbol}' not found in today's positions"}), 404

    qty = int(pos.get("quantity", 0))
    if qty <= 0:
        return jsonify({"ok": False, "error": f"'{symbol}' has qty={qty} — nothing to import"}), 400

    ltp_now = float(pos.get("last_price", 0))

    # Strategy type from symbol suffix
    strategy_type = "CE" if symbol.endswith("CE") else "PE"

    # Risk params — body overrides .env
    env = dotenv_values(ENV_FILE)
    entry_price  = float(data.get("entry_price",  pos.get("average_price", ltp_now)))
    highest_ltp  = float(data.get("highest_ltp",  max(ltp_now, entry_price)))
    sl_points    = float(data.get("sl_points",    env.get("INITIAL_SL_POINTS", 30)))
    be_points    = float(data.get("be_points",    env.get("BREAK_EVEN_TRIGGER_POINTS", 30)))
    trail_points = float(data.get("trail_points", env.get("TRAIL_STEP_POINTS", 10)))
    target_pts   = float(data.get("target_pts",   env.get("INITIAL_TARGET_OFFSET_POINTS", 50)))

    # Compute current stop based on highest_ltp
    current_stop = _rtt(entry_price - sl_points)
    target_ref   = entry_price + target_pts
    if highest_ltp >= entry_price + be_points:
        above_be     = highest_ltp - (entry_price + be_points)
        steps        = int(above_be // trail_points)
        current_stop = _rtt(entry_price + steps * trail_points)
        target_ref   = (entry_price + target_pts) + steps * trail_points

    # Look up instrument token
    try:
        load_instruments()
        instrument = find_instrument(symbol)
        token = int(instrument["instrument_token"]) if instrument else 0
    except Exception:
        token = 0

    if token == 0:
        return jsonify({"ok": False, "error": f"Instrument token not found for '{symbol}'"}), 404

    # Write to DB
    now_str  = datetime.now(timezone.utc).isoformat()
    trade_id = f"TRADE_{strategy_type}_IMPORTED_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{_uuid.uuid4().hex[:6]}"
    _upsert({
        "trade_id":         trade_id,
        "strategy_type":    strategy_type,
        "signal_timestamp": now_str,
        "option_symbol":    symbol,
        "instrument_token": token,
        "quantity":         qty,
        "entry_order_id":   "IMPORTED",
        "entry_price":      entry_price,
        "entry_time":       now_str,
        "stop_order_id":    None,
        "current_stop":     current_stop,
        "highest_ltp":      highest_ltp,
        "target_reference": target_ref,
        "status":           "OPEN",
    })

    return jsonify({
        "ok":           True,
        "trade_id":     trade_id,
        "symbol":       symbol,
        "qty":          qty,
        "entry_price":  entry_price,
        "current_stop": current_stop,
        "highest_ltp":  highest_ltp,
        "target_ref":   target_ref,
        "message":      "Position imported. Set TRADING_MODE=LIVE and start the bot to activate."
    })


# ── Root ──────────────────────────────────────────────────────────────────────

@app.route("/favicon.ico")
def favicon():
    # Gracefully handle browser favicon requests without 404 logging
    return "", 204


def _handle_request_token(request_token: str):
    """
    Shared logic: exchange a Zerodha request_token for an access_token,
    save it to .env, sync settings, and reset the token cache.
    Returns (access_token, None) on success or (None, error_str) on failure.
    """
    try:
        from broker.authentication import complete_login
        access_token = complete_login(request_token)

        _set_env_key("KITE_ACCESS_TOKEN", access_token)
        os.environ["KITE_ACCESS_TOKEN"] = access_token

        from config import settings
        from dotenv import load_dotenv
        load_dotenv(dotenv_path=ENV_FILE, override=True)
        settings.KITE_ACCESS_TOKEN = access_token

        # Reset the KiteConnect singleton so the next call to get_kite()
        # creates a fresh instance with the new access token.
        # Without this, get_kite() returns the old stale instance and
        # profile() continues to fail → banner never hides.
        import broker.kite_client as _kc
        _kc._kite = None

        global _token_status_cache, _session_authenticated
        _token_status_cache["is_valid"] = True
        _token_status_cache["last_check"] = 0.0  # force re-validation on next poll
        _session_authenticated = True  # explicit login action performed

        return access_token, None
    except Exception as exc:
        return None, str(exc)


@app.get("/")
def index():
    """Dashboard. Also handles Zerodha OAuth redirect when redirect URL = http://127.0.0.1:5000"""
    result = _handle_oauth_return()
    if result is not None:
        return result
    return render_template("index.html")


# ── Catch-all OAuth callback routes ──────────────────────────────────────────
# Zerodha will redirect to whichever URL is registered in the Kite developer
# console.  We register handlers for every common variant so the app works
# regardless of which one you have configured.

def _handle_oauth_return():
    """Shared handler for any route that receives a Zerodha OAuth callback."""
    from flask import redirect as _redirect

    request_token = request.args.get("request_token")
    status        = request.args.get("status", "")

    if status and status != "success":
        html = (
            f"<h3>Zerodha Login Failed</h3><p>Status: {status}</p>"
            "<a href='/'>Back to Dashboard</a>"
        )
        return Response(html, status=400, mimetype="text/html; charset=utf-8")

    if not request_token:
        # No token — this is a normal page visit, not a callback
        return None  # signal: not a callback

    _, err = _handle_request_token(request_token)
    if err:
        # Encode err as ASCII-safe so Windows cp1252 never chokes on
        # Unicode characters that Zerodha may embed in error messages.
        safe_err = err.encode("ascii", errors="xmlcharrefreplace").decode("ascii")
        html = (
            f"<h3>Authentication Error</h3><p>{safe_err}</p>"
            "<a href='/'>Back to Dashboard</a>"
        )
        return Response(html, status=400, mimetype="text/html; charset=utf-8")

    # Auto-start bot (skipped while a manual Stop has paused it)
    try:
        _start_bot_proc(auto=True)
    except Exception:
        pass

    return _redirect("/")


@app.get("/callback")
def kite_callback():
    """Zerodha OAuth callback — configure Redirect URL as http://127.0.0.1:5000/callback"""
    result = _handle_oauth_return()
    if result is None:
        from flask import redirect as _redirect
        return _redirect("/")
    return result


@app.get("/auth")
def kite_auth():
    """Alt callback path — configure Redirect URL as http://127.0.0.1:5000/auth"""
    result = _handle_oauth_return()
    if result is None:
        from flask import redirect as _redirect
        return _redirect("/")
    return result


@app.get("/strategies")
def strategies_page():
    return render_template("strategies.html")


@app.post("/api/auth/submit")
def api_auth_submit():
    import urllib.parse
    data = request.get_json(force=True) or {}
    token_or_url = data.get("token_or_url", "").strip()
    if not token_or_url:
        return jsonify({"ok": False, "error": "No token or URL provided"}), 400

    # Extract request_token if they pasted the full redirect URL
    if "request_token=" in token_or_url:
        parsed = urllib.parse.urlparse(token_or_url)
        params = urllib.parse.parse_qs(parsed.query)
        request_token = params.get("request_token", [None])[0]
    else:
        request_token = token_or_url

    if not request_token:
        return jsonify({"ok": False, "error": "Could not parse request_token from input"}), 400

    access_token, err = _handle_request_token(request_token)
    if err:
        return jsonify({"ok": False, "error": err}), 400
    return jsonify({"ok": True, "access_token": access_token})


@app.get("/api/auth/token-status")
def api_auth_token_status():
    """
    Lightweight endpoint the UI polls on page load and after login.

    Security gate: returns token_valid=True ONLY when:
      1. The Zerodha access token is valid (kite.profile() succeeds), AND
      2. The user has explicitly logged in during this server session
         (_session_authenticated is True).

    This prevents page-refresh auto-login: a valid token persisted in .env
    from a previous session will NOT bypass the login screen.
    """
    global _session_authenticated
    tok = _check_token_validity_cached()
    # If not session-authenticated, always report as not logged in so the
    # UI shows the login screen — regardless of what's in .env.
    effective_valid = tok["is_valid"] and _session_authenticated
    return jsonify({
        "token_valid": effective_valid,
        "api_key_configured": tok["api_key_configured"],
        "login_url": tok["login_url"],
    })


@app.get("/api/auth/login-url")
def api_auth_login_url():
    """
    Always returns a FRESH Kite Connect login URL.
    Never cached — Zerodha's sess_id is single-use and expires quickly.
    """
    from config import settings
    if not settings.KITE_API_KEY:
        return jsonify({"ok": False, "error": "KITE_API_KEY not configured in .env"}), 400
    try:
        from broker.authentication import generate_login_url
        url = generate_login_url()
        return jsonify({"ok": True, "login_url": url})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.post("/api/auth/finish")
def api_auth_finish():
    """
    Complete the Zerodha OAuth handshake by replaying /connect/finish
    server-side using the browser's Zerodha session cookies.

    The browser sends:
      { "sess_id": "...", "kite_cookies": {"kf_session": "...", ...} }

    We hit https://kite.zerodha.com/connect/finish?api_key=...&sess_id=...
    with those cookies (simulating the authenticated browser) to get the
    redirect URL containing request_token, then exchange it for access_token.
    """
    import urllib.parse as _up
    import requests as _req
    from config import settings
    from dotenv import load_dotenv

    data = request.get_json(force=True) or {}
    sess_id      = data.get("sess_id", "").strip()
    kite_cookies = data.get("kite_cookies", {})

    if not sess_id:
        return jsonify({"ok": False, "error": "sess_id is required"}), 400

    api_key    = settings.KITE_API_KEY
    api_secret = settings.KITE_API_SECRET
    if not api_key or not api_secret:
        return jsonify({"ok": False, "error": "KITE_API_KEY / KITE_API_SECRET not set in .env"}), 400

    finish_url = f"https://kite.zerodha.com/connect/finish?api_key={api_key}&sess_id={sess_id}"

    sess = _req.Session()
    sess.headers.update({
        "User-Agent": request.headers.get("User-Agent", "Mozilla/5.0"),
        "Referer": "https://kite.zerodha.com/",
        "Accept": "text/html,application/xhtml+xml,*/*",
    })

    # Plant the browser's Zerodha cookies into our requests session
    for name, value in kite_cookies.items():
        sess.cookies.set(name, value, domain=".zerodha.com")

    try:
        r = sess.get(finish_url, allow_redirects=False, timeout=15)
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Network error: {exc}"}), 500

    redirect_loc = r.headers.get("Location", "")

    if not redirect_loc:
        body = r.text[:400] if r.text else "(empty)"
        return jsonify({
            "ok": False,
            "error": f"Zerodha did not redirect (HTTP {r.status_code}). "
                     f"The sess_id may be expired — try logging in again. Response: {body}"
        }), 400

    parsed     = _up.urlparse(redirect_loc)
    params     = _up.parse_qs(parsed.query)

    if params.get("error") or params.get("error_type"):
        msg = params.get("message", params.get("error", ["Unknown error"]))[0]
        return jsonify({"ok": False, "error": f"Zerodha error: {msg}"}), 400

    tokens = params.get("request_token")
    if not tokens:
        return jsonify({
            "ok": False,
            "error": f"No request_token in redirect: {redirect_loc[:200]}"
        }), 400

    request_token = tokens[0]

    # Exchange request_token → access_token
    access_token, err = _handle_request_token(request_token)
    if err:
        return jsonify({"ok": False, "error": err}), 400

    # Fetch profile
    profile = {}
    try:
        from broker.kite_client import get_kite
        kite = get_kite()
        profile = kite.profile()
    except Exception:
        pass

    # Auto-start bot (skipped while a manual Stop has paused it)
    try:
        _start_bot_proc(auto=True)
    except Exception:
        pass

    return jsonify({"ok": True, "profile": profile})


@app.post("/api/auth/login")
def api_auth_login():
    """
    Automated login endpoint.

    Accepts JSON: {user_id, password, totp?}
    - user_id   : required
    - password  : required (falls back to KITE_PASSWORD in .env if blank)
    - totp      : optional — if omitted, auto-generated from KITE_TOTP_SECRET in .env
                  If Zerodha returns a CAPTCHA/2FA error, the response sets
                  need_totp=true so the UI can prompt the user for their live code.
    """
    from config import settings
    from dotenv import load_dotenv

    data     = request.get_json(force=True) or {}
    user_id  = data.get("user_id",  "").strip()
    password = data.get("password", "").strip()
    totp     = data.get("totp",     "").strip()

    # Fall back to .env values if the UI sent empty strings
    env_vals = dotenv_values(ENV_FILE)
    if not user_id:
        user_id = env_vals.get("KITE_USER_ID", "") or env_vals.get("KITE_USERNAME", "")
    if not password:
        password = env_vals.get("KITE_PASSWORD", "")
    if not totp:
        totp = env_vals.get("KITE_TOTP_SECRET", "")

    if not user_id:
        return jsonify({"ok": False, "error": "Zerodha User ID is required"}), 400
    if not password:
        return jsonify({"ok": False, "error": "Password is required (set KITE_PASSWORD in .env or enter it above)"}), 400

    api_key    = settings.KITE_API_KEY
    api_secret = settings.KITE_API_SECRET
    if not api_key or not api_secret:
        return jsonify({"ok": False, "error": "KITE_API_KEY / KITE_API_SECRET not configured in .env"}), 400

    try:
        from broker.auto_auth import login_and_get_access_token
        access_token = login_and_get_access_token(api_key, api_secret, user_id, password, totp)
    except Exception as exc:
        err_str = str(exc)
        # Detect CAPTCHA / 2FA challenges — tell the UI to show the TOTP input
        low = err_str.lower()
        if any(kw in low for kw in ("captcha", "twofa", "2fa", "totp", "invalid twofa")):
            return jsonify({"ok": False, "error": err_str, "need_totp": True}), 401
        return jsonify({"ok": False, "error": err_str}), 401

    # Persist the new access token
    _set_env_key("KITE_ACCESS_TOKEN", access_token)
    os.environ["KITE_ACCESS_TOKEN"] = access_token
    load_dotenv(dotenv_path=ENV_FILE, override=True)
    settings.KITE_ACCESS_TOKEN = access_token

    # Reset KiteConnect singleton so it picks up the new token
    import broker.kite_client as _kc
    _kc._kite = None

    # Reset token cache so status is re-validated on next poll
    global _token_status_cache, _session_authenticated
    _token_status_cache["is_valid"]   = True
    _token_status_cache["last_check"] = 0.0
    _session_authenticated = True  # explicit login action performed

    # Fetch profile for the UI
    profile = {}
    try:
        from broker.kite_client import get_kite
        kite = get_kite()
        profile = kite.profile()
    except Exception:
        pass

    # Auto-start the bot (skipped while a manual Stop has paused it)
    try:
        _start_bot_proc(auto=True)
    except Exception:
        pass

    return jsonify({"ok": True, "profile": profile})


@app.post("/api/auth/logout")
def api_auth_logout():
    """
    Logout: stops the bot, clears KITE_ACCESS_TOKEN from .env,
    and resets the KiteConnect singleton + token cache.
    """
    # Stop bot first
    _stop_bot()

    # Clear access token from .env and memory
    _set_env_key("KITE_ACCESS_TOKEN", "")
    os.environ["KITE_ACCESS_TOKEN"] = ""

    from config import settings
    from dotenv import load_dotenv
    load_dotenv(dotenv_path=ENV_FILE, override=True)
    settings.KITE_ACCESS_TOKEN = ""

    # Reset KiteConnect singleton
    import broker.kite_client as _kc
    _kc._kite = None

    # Force token re-check → will return invalid
    global _token_status_cache, _session_authenticated
    _token_status_cache["is_valid"]   = False
    _token_status_cache["last_check"] = 0.0
    _session_authenticated = False  # user explicitly logged out — require re-login

    return jsonify({"ok": True})


@app.get("/api/auth/profile")
def api_auth_profile():
    """Return the authenticated user's Zerodha profile."""
    try:
        from broker.kite_client import get_kite
        kite = get_kite()
        profile = kite.profile()
        return jsonify({"ok": True, "profile": profile})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 401


# ── Watchdog: auto-start bot when token is valid ─────────────────────────────
# Not under pytest: importing this module in tests must never launch a real bot.
if "pytest" not in sys.modules:
    _wd = threading.Thread(target=_watchdog, daemon=True, name="bot-watchdog")
    _wd.start()

# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    # One dashboard at a time (two would run two watchdogs); the lock also
    # lets stop_bot.bat find this process.
    if not acquire_process_lock("dashboard"):
        print("[FATAL] Another dashboard is already running. Exiting.", flush=True)
        sys.exit(1)
    # Loopback only by default — the dashboard can switch the bot to LIVE.
    app.run(host=DASHBOARD_HOST, port=5000, debug=False)
