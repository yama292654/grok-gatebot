"""Analyst: turn candidates into signals using closed candles. Read-only."""
import time
from concurrent.futures import ThreadPoolExecutor

from .strategy import closed_candles, indicators, signal_at, trend_state


def _fetch(client, contract, params, n=300):
    need = max(params["ema_slow"] * 3, params["breakout_len"] + 50, 200)
    c = client.candles(contract, params["interval"], max(n, need))
    return closed_candles(c, params["interval"], time.time())


def signal_for(client, contract, params):
    c = _fetch(client, contract, params)
    if len(c) < params["ema_slow"] + 5:
        return None, None
    ind = indicators(c, params)
    i = len(c) - 1
    s = signal_at(ind, i, params)
    tr = trend_state(ind, i)
    if s:
        s["contract"] = contract
        s["bar_ts"] = s.get("bar_ts", c[i]["t"])
        s["bar_time"] = s["bar_ts"]  # alias; epoch seconds of BAR OPEN
        if "bar_close_ts" not in s:
            from .strategy import INTERVAL_SEC
            s["bar_close_ts"] = s["bar_ts"] + INTERVAL_SEC[params.get("interval", "1h")]
    return s, tr


def trend_now(client, contract, params):
    try:
        return signal_for(client, contract, params)[1]
    except Exception:
        return None


def generate_signals(client, candidates, params):
    from . import blocklist
    blocked = blocklist.load()
    candidates = [c for c in candidates if c["contract"] not in blocked]
    def work(cand):
        try:
            s, tr = signal_for(client, cand["contract"], params)
        except Exception as e:
            cand["error"] = str(e)
            return None
        cand["trend"] = tr
        if s:
            s["tags"] = cand["tags"]
            cand["signal"] = s["side"]
        return s
    with ThreadPoolExecutor(max_workers=6) as ex:
        sigs = [s for s in ex.map(work, candidates) if s]
    # strongest breakout first: distance beyond level relative to ATR is capped, so rank by majors then vol
    order = {c["contract"]: (("major" not in c["tags"]), -c["quote_vol_24h"]) for c in candidates}
    return sorted(sigs, key=lambda s: order[s["contract"]])
