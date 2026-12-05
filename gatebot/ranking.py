"""Entry ranking and skip-reason codes for trade runs (BRI-8). Pure helpers + one optional API call."""
from __future__ import annotations

import time

from .strategy import INTERVAL_SEC, closed_candles, indicators, trend_state

DEFAULT_RANKING_KEYS = (
    {"field": "btc_aligned", "order": "desc"},
    {"field": "stop_pct", "order": "asc"},
    {"field": "quote_vol_24h", "order": "desc"},
)

# plan_entry / pre_entry / run_trade skip strings -> stable reason codes
_REASON_PREFIXES = (
    ("skip (liquidation)", "stop_too_wide_liq_safety"),
    ("skip: contract max leverage", "contract_max_leverage_lt_10x"),
    ("skip: smallest size", "min_size_risk_cap"),
    ("skip: margin cap", "margin_cap"),
    ("skip: no margin budget", "margin_cap"),
    ("wider than max_stop_pct", "stop_wider_than_max_stop_pct"),
    ("stop/tp on wrong side", "stop_tp_wrong_side"),
    ("entered this bar already", "entered_this_bar"),
    ("not tradable", "not_tradable"),
    ("3 contracts rejected", "account_forbidden"),
    ("HALT", "day_loss_halt"),
    ("halted today", "day_loss_halt"),
    ("daily loss", "day_loss_halt"),
    ("equity ", "equity_below_min"),
    ("no entries: require_proxy", "proxy_unavailable"),
)


def reason_code(reason: str | None) -> str:
    if not reason:
        return "unknown"
    if reason in (
        "signal_stale_age", "signal_stale_price", "failed_breakout", "signal_metadata_missing",
        "no_last_price", "slots_full", "already_held", "lost_on_ranking", "day_loss_halt",
        "entered_this_bar", "not_tradable", "min_size_risk_cap", "margin_cap",
        "stop_too_wide_liq_safety", "contract_max_leverage_lt_10x", "stop_wider_than_max_stop_pct",
        "stop_tp_wrong_side", "proxy_unavailable", "equity_below_min", "account_forbidden",
    ):
        return reason
    for prefix, code in _REASON_PREFIXES:
        if prefix in reason:
            return code
    return "other"


def signal_max_age_minutes(cfg, interval="1h") -> float:
    """Freshness window. Default / 'interval' = one bar (60 for 1h). Numeric values are minutes."""
    ex = (cfg or {}).get("execution") or {}
    raw = ex.get("signal_max_age_minutes", "interval")
    if raw is None or raw == "interval":
        return INTERVAL_SEC.get(interval, 3600) / 60.0
    return float(raw)


def ranking_cfg(cfg) -> dict:
    raw = ((cfg or {}).get("execution") or {}).get("ranking") or {}
    keys = raw.get("keys") or list(DEFAULT_RANKING_KEYS)
    out_keys = []
    for k in keys:
        if isinstance(k, str):
            out_keys.append({"field": k, "order": "desc" if k in ("btc_aligned", "quote_vol_24h") else "asc"})
        else:
            out_keys.append({"field": k["field"], "order": k.get("order") or (
                "desc" if k["field"] in ("btc_aligned", "quote_vol_24h") else "asc")})
    return {"enabled": bool(raw.get("enabled", True)), "keys": out_keys}


def stop_pct_of(sig) -> float | None:
    entry, stop = sig.get("entry"), sig.get("stop")
    try:
        entry, stop = float(entry), float(stop)
    except (TypeError, ValueError):
        return None
    if entry <= 0:
        return None
    return abs(entry - stop) / entry


def btc_trend(client, params, now=None):
    """'up' if BTC 1h EMA20 > EMA50 on the latest closed bar, else 'down'. None if data is missing."""
    now = time.time() if now is None else now
    interval = params.get("interval", "1h")
    try:
        raw = client.candles("BTC_USDT", interval, max(params.get("ema_slow", 50) * 3, 200))
        c = closed_candles(raw, interval, now)
    except Exception:
        return None
    if not c or len(c) < (params.get("ema_slow", 50) + 2):
        return None
    try:
        return trend_state(indicators(c, params), len(c) - 1)
    except Exception:
        return None


def is_btc_aligned(sig, trend) -> bool | None:
    if trend not in ("up", "down"):
        return None
    side = sig.get("side")
    if side == "long":
        return trend == "up"
    if side == "short":
        return trend == "down"
    return None


def features(sig, btc_tr=None, volume=None) -> dict:
    vol = volume
    if vol is None:
        vol = sig.get("quote_vol_24h")
    try:
        vol = float(vol) if vol is not None else 0.0
    except (TypeError, ValueError):
        vol = 0.0
    aligned = is_btc_aligned(sig, btc_tr)
    return {
        "btc_aligned": bool(aligned) if aligned is not None else False,
        "btc_trend": btc_tr,
        "stop_pct": stop_pct_of(sig),
        "quote_vol_24h": vol,
    }


def _sort_key(feat, keys):
    parts = []
    for k in keys:
        field, order = k["field"], k["order"]
        val = feat.get(field)
        if val is None:
            # missing sorts last whether asc or desc
            parts.append((1, 0))
            continue
        if isinstance(val, bool):
            num = 1.0 if val else 0.0
        else:
            num = float(val)
        parts.append((0, -num if order == "desc" else num))
    return tuple(parts)


def rank_signals(sigs, *, btc_tr=None, volumes=None, keys=None, enabled=True):
    """Return a new list of (sig, features, rank_1based). Rank 1 is best.
    If enabled is False, preserve input order but still attach features and 1..n ranks."""
    keys = keys or list(DEFAULT_RANKING_KEYS)
    volumes = volumes or {}
    decorated = []
    for i, s in enumerate(sigs):
        feat = features(s, btc_tr, volumes.get(s.get("contract"), s.get("quote_vol_24h")))
        decorated.append((s, feat, i))
    if enabled:
        decorated.sort(key=lambda x: (_sort_key(x[1], keys), x[2]))
    return [(s, feat, rank) for rank, (s, feat, _) in enumerate(decorated, 1)]


def latest_covers_current_bar(latest, params, now=None) -> bool:
    """True if signals_latest belongs to the latest *closed* bar (so a mid-hour retry still sees it).
    A file from the previous bar must not be reused after the next close, even if it is < 20 min old."""
    if not latest:
        return False
    now = time.time() if now is None else now
    interval = (latest.get("params") or params or {}).get("interval") or params.get("interval", "1h")
    sec = INTERVAL_SEC.get(interval, 3600)
    current_close = (int(now) // sec) * sec  # start of the in-progress bar = close of the latest closed bar
    sigs = latest.get("signals") or []
    if sigs:
        closes = []
        for s in sigs:
            if s.get("bar_close_ts") is not None:
                closes.append(float(s["bar_close_ts"]))
            elif s.get("bar_ts") is not None and not isinstance(s.get("bar_ts"), str):
                closes.append(float(s["bar_ts"]) + sec)
        if closes:
            # accept if the newest signal bar closed at the current hour boundary
            return max(closes) == current_close
    # no signals (or no bar metadata): use the file timestamp if present
    ts = latest.get("ts")
    return ts is not None and float(ts) >= current_close
