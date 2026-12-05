"""Contracts this account cannot trade (e.g. Gate 403 RISK_CHECK_MARKET_FORBIDDEN). data/blocked_contracts.json:
{"BTC_USDT": {"reason": ..., "label": ..., "ts": epoch, "time": iso, "expires_ts": epoch}}. Entries expire (default 7d)."""
import json
import os
import time

from .config import DATA, now_local

BLOCK_PATH = os.path.join(DATA, "blocked_contracts.json")
DEFAULT_TTL_DAYS = 7
# Gate labels meaning "this account may not trade this market" (matched as substrings, upper-case)
BLOCK_LABEL_HINTS = ("FORBIDDEN", "RESTRICT", "PROHIBIT", "NOT_ALLOWED", "DISALLOW", "DELIST", "NOT_TRADABLE",
                     "MARKET_CLOSED", "CONTRACT_NOT_FOUND", "TRADING_DISABLED")


def _read():
    try:
        with open(BLOCK_PATH) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def load(now=None):
    now = now or time.time()
    d = _read()
    live = {k: v for k, v in d.items() if v.get("expires_ts", 0) > now}
    if len(live) != len(d):
        _write(live)
    return live


def _write(d):
    tmp = BLOCK_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, indent=2, ensure_ascii=False)
    os.replace(tmp, BLOCK_PATH)


def add(contract, reason, label=None, ttl_days=DEFAULT_TTL_DAYS):
    d = load()
    now = time.time()
    d[contract] = {"reason": reason, "label": label, "ts": now, "time": now_local().isoformat(),
                   "expires_ts": now + ttl_days * 86400}
    _write(d)
    return d[contract]


def is_blocked(contract):
    return contract in load()


def gate_label(err):
    body = getattr(err, "body", None)
    if isinstance(body, dict):
        return str(body.get("label") or "")
    return ""


def is_block_error(err):
    """True when a Gate error means the account cannot trade this contract (not a transient/sizing error)."""
    label = gate_label(err).upper()
    if label and any(h in label for h in BLOCK_LABEL_HINTS):
        return True
    return getattr(err, "status", None) == 403 and label not in ("INVALID_KEY", "INVALID_SIGNATURE", "FORBIDDEN_IP")
