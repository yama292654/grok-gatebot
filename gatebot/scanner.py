"""Universe: top gainers/losers (24h, volume filtered) + majors + watchlist."""
import json
import time

from .config import WATCHLIST_PATH


def load_watchlist():
    try:
        with open(WATCHLIST_PATH) as f:
            items = json.load(f).get("items", [])
    except FileNotFoundError:
        return []
    now = time.time()
    return [x for x in items if not x.get("expires_ts") or x["expires_ts"] > now]


def norm_symbol(s):
    s = s.upper().strip().replace("/", "_").replace("-", "_")
    if s.endswith("USDT") and not s.endswith("_USDT"):
        s = s[:-4] + "_USDT"
    return s if s.endswith("_USDT") else s + "_USDT"


def contract_tradable(ci, now=None):
    """Pre-filter from GET /futures/usdt/contracts metadata. Returns (ok, reason)."""
    now = now or time.time()
    if not ci:
        return False, "no contract metadata"
    if ci.get("in_delisting"):
        return False, "in_delisting"
    if (ci.get("status") or "trading") != "trading":
        return False, f"status={ci.get('status')}"
    if ci.get("is_pre_market"):
        return False, "pre-market"
    for k in ("delisting_time", "delisted_time"):
        if ci.get(k) and 0 < float(ci[k]) <= now + 86400:
            return False, f"{k} {ci[k]}"
    if ci.get("launch_time") and float(ci["launch_time"]) > now:
        return False, "not launched"
    if ci.get("enable_trading") is False or ci.get("trade_status") not in (None, "", "tradable", "trading"):
        return False, "trading disabled"
    return True, "ok"


def scan(client, cfg):
    u = cfg["universe"]
    contracts = client.contracts()
    tickers = client.tickers()
    from . import blocklist
    excl = set(u.get("exclude", [])) | set(blocklist.load())
    tradable = {}
    for t in tickers:
        name = t["contract"]
        ci = contracts.get(name)
        if name in excl or not contract_tradable(ci)[0]:
            continue
        if (ci.get("contract_type") or "") in u.get("exclude_contract_types", []):
            continue
        t["_qv"] = float(t.get("volume_24h_quote") or t.get("volume_24h_settle") or 0)
        t["_chg"] = float(t.get("change_percentage") or 0)
        tradable[name] = t
    liquid = [t for t in tradable.values() if t["_qv"] >= u["min_quote_volume_24h"]]
    gainers = sorted([t for t in liquid if t["_chg"] > 0], key=lambda t: -t["_chg"])[:u["top_gainers"]]
    losers = sorted([t for t in liquid if t["_chg"] < 0], key=lambda t: t["_chg"])[:u["top_losers"]]
    out = {}

    def add(t, tag):
        e = out.setdefault(t["contract"], {"contract": t["contract"], "tags": [], "last": float(t["last"]),
                                           "change_24h_pct": t["_chg"], "quote_vol_24h": t["_qv"],
                                           "funding_rate": float(t.get("funding_rate") or 0)})
        if tag not in e["tags"]:
            e["tags"].append(tag)

    for t in gainers: add(t, "gainer")
    for t in losers: add(t, "loser")
    for m in u["majors"]:
        if m in tradable: add(tradable[m], "major")
    skipped = []
    for w in load_watchlist():
        name = norm_symbol(w["symbol"])
        t = tradable.get(name)
        if t and t["_qv"] >= u.get("watchlist_min_quote_volume_24h", 0):
            add(t, "watchlist")
            out[name]["watch_source"] = w.get("source")
        else:
            skipped.append(name)
    return list(out.values()), skipped
