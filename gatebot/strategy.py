"""Trend-following: Donchian breakout + EMA trend filter + ATR stop. Shared by live signals and backtest."""
INTERVAL_SEC = {"5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400}


def ema(xs, n):
    out, k, e = [], 2 / (n + 1), None
    for x in xs:
        e = x if e is None else x * k + e * (1 - k)
        out.append(e)
    return out


def atr(c, n):
    trs = []
    for i, b in enumerate(c):
        pc = c[i - 1]["c"] if i else b["c"]
        trs.append(max(b["h"] - b["l"], abs(b["h"] - pc), abs(b["l"] - pc)))
    out, a = [], None
    for i, tr in enumerate(trs):  # Wilder smoothing
        a = tr if a is None else (a * (n - 1) + tr) / n
        out.append(a)
    return out


def rolling_prev(xs, n, fn):
    """out[i] = fn(xs[i-n:i]) (previous n bars, excluding i); None while warming up. O(len) via deque."""
    from collections import deque
    out, dq = [None] * len(xs), deque()
    better = (lambda a, b: a >= b) if fn is max else (lambda a, b: a <= b)
    for i in range(len(xs)):
        if i >= n:
            while dq and dq[0] < i - n:
                dq.popleft()
            out[i] = xs[dq[0]]
        while dq and better(xs[i], xs[dq[-1]]):
            dq.pop()
        dq.append(i)
    return out


def indicators(c, p):
    closes = [b["c"] for b in c]
    n = p["breakout_len"]
    return {"c": c, "ef": ema(closes, p["ema_fast"]), "es": ema(closes, p["ema_slow"]), "atr": atr(c, p["atr_len"]),
            "hh": rolling_prev([b["h"] for b in c], n, max), "ll": rolling_prev([b["l"] for b in c], n, min)}


def signal_at(ind, i, p):
    """Signal on CLOSED bar i. Returns dict or None."""
    c, n = ind["c"], p["breakout_len"]
    warm = max(p["ema_slow"], n, p["atr_len"]) + 1
    if i < warm:
        return None
    b, a = c[i], ind["atr"][i]
    if a <= 0 or a / b["c"] < p["min_atr_pct"]:
        return None
    hh, ll = ind["hh"][i], ind["ll"][i]
    ef, es = ind["ef"][i], ind["es"][i]
    stop_d = p["atr_stop_mult"] * a
    # Candle t is the BAR OPEN (see closed_candles: a bar is closed when t + INTERVAL_SEC <= now).
    bar_close_ts = b["t"] + INTERVAL_SEC[p.get("interval", "1h")]
    if b["c"] > hh and ef > es and b["c"] > es and (b["c"] - hh) <= p["max_chase_atr"] * a:
        return {"side": "long", "entry": b["c"], "stop": b["c"] - stop_d, "tp": b["c"] + p["rr"] * stop_d,
                "reason": f"close {b['c']:.6g} > {n}-bar high {hh:.6g}, EMA{p['ema_fast']}>EMA{p['ema_slow']}",
                "atr": a, "signal_price": b["c"], "breakout_level": hh,
                "bar_ts": b["t"], "bar_time": b["t"], "bar_close_ts": bar_close_ts,
                "interval": p.get("interval", "1h")}
    if b["c"] < ll and ef < es and b["c"] < es and (ll - b["c"]) <= p["max_chase_atr"] * a:
        return {"side": "short", "entry": b["c"], "stop": b["c"] + stop_d, "tp": b["c"] - p["rr"] * stop_d,
                "reason": f"close {b['c']:.6g} < {n}-bar low {ll:.6g}, EMA{p['ema_fast']}<EMA{p['ema_slow']}",
                "atr": a, "signal_price": b["c"], "breakout_level": ll,
                "bar_ts": b["t"], "bar_time": b["t"], "bar_close_ts": bar_close_ts,
                "interval": p.get("interval", "1h")}
    return None


def trend_state(ind, i):
    return "up" if ind["ef"][i] > ind["es"][i] else "down"


def closed_candles(c, interval, now_ts):
    """Drop the in-progress last candle."""
    sec = INTERVAL_SEC[interval]
    return [b for b in c if b["t"] + sec <= now_ts]


def backtest(c, p, fee=0.00075, slip=0.0005, start_ts=None, end_ts=None, max_stop_pct=None, partial=None):
    """Single-symbol sim. Entry at next bar open; stop checked before TP (conservative). Results in R.
    partial={"tp1_r", "fraction", "be_buffer"} mirrors live partial TP: `fraction` closes at tp1_r R, the stop for the
    rest moves to entry*(1 +/- be_buffer) from the NEXT bar on, rest exits at rr R / breakeven / max hold."""
    ind = indicators(c, p)
    trades, i, n = [], 0, len(c)
    while i < n - 1:
        s = signal_at(ind, i, p) if (start_ts is None or c[i]["t"] >= start_ts) and \
            (end_ts is None or c[i]["t"] < end_ts) else None
        if not s:
            i += 1
            continue
        side, d = s["side"], abs(s["entry"] - s["stop"])
        if max_stop_pct is not None and d / s["entry"] > max_stop_pct:  # live executor would skip it
            i += 1
            continue
        e = c[i + 1]["o"] * (1 + slip if side == "long" else 1 - slip)
        stop = e - d if side == "long" else e + d
        tp = e + p["rr"] * d if side == "long" else e - p["rr"] * d
        if partial and partial.get("fraction", 0) > 0:
            res = _sim_partial(c, i, n, side, e, d, stop, tp, p, partial, fee, slip)
            if res is None:
                break
            r, j = res
            trades.append({"t": c[i + 1]["t"], "side": side, "r": r, "bars": j - i, "partial": True})
            i = j + 1
            continue
        exit_px, j = None, i + 1
        while j < n:
            b = c[j]
            if side == "long":
                if b["l"] <= stop: exit_px = stop * (1 - slip); break
                if b["h"] >= tp: exit_px = tp; break
            else:
                if b["h"] >= stop: exit_px = stop * (1 + slip); break
                if b["l"] <= tp: exit_px = tp; break
            if j - (i + 1) >= p["max_hold_bars"]:
                exit_px = b["c"]; break
            j += 1
        if exit_px is None:
            break  # still open at end of data
        pnl = (exit_px - e) if side == "long" else (e - exit_px)
        r = (pnl - fee * (e + exit_px)) / d
        trades.append({"t": c[i + 1]["t"], "side": side, "r": r, "bars": j - i})
        i = j + 1
    return trades


def _sim_partial(c, i, n, side, e, d, stop, tp, p, pt, fee, slip):
    f = pt["fraction"]
    tp1 = e + pt["tp1_r"] * d if side == "long" else e - pt["tp1_r"] * d
    be = e * (1 + pt["be_buffer"]) if side == "long" else e * (1 - pt["be_buffer"])
    legs, cur_stop, hit1, j = [], stop, False, i + 1
    while j < n:
        b = c[j]
        lo_hit = b["l"] <= cur_stop if side == "long" else b["h"] >= cur_stop
        if lo_hit:  # stop first (conservative)
            px = cur_stop * (1 - slip) if side == "long" else cur_stop * (1 + slip)
            legs.append((1 - f if hit1 else 1.0, px)); break
        if not hit1 and (b["h"] >= tp1 if side == "long" else b["l"] <= tp1):
            hit1 = True
            legs.append((f, tp1))
            if (b["h"] >= tp if side == "long" else b["l"] <= tp):
                legs.append((1 - f, tp)); break
            cur_stop = be  # breakeven applies from the next bar
            j += 1
            continue
        if hit1 and (b["h"] >= tp if side == "long" else b["l"] <= tp):
            legs.append((1 - f, tp)); break
        if j - (i + 1) >= p["max_hold_bars"]:
            legs.append((1 - f if hit1 else 1.0, b["c"])); break
        j += 1
    if j >= n:
        return None  # still open at end of data
    r = 0.0
    for w, px in legs:
        pnl = (px - e) if side == "long" else (e - px)
        r += w * (pnl - fee * (e + px)) / d
    return r, j


def metrics(trades):
    if not trades:
        return {"n": 0, "win_rate": 0, "total_r": 0, "avg_r": 0, "pf": 0, "max_dd_r": 0, "score": -1e9}
    rs = [t["r"] for t in sorted(trades, key=lambda t: t["t"])]
    wins = [r for r in rs if r > 0]
    loss = -sum(r for r in rs if r <= 0)
    eq = peak = dd = 0
    for r in rs:
        eq += r; peak = max(peak, eq); dd = max(dd, peak - eq)
    total = sum(rs)
    return {"n": len(rs), "win_rate": len(wins) / len(rs), "total_r": total, "avg_r": total / len(rs),
            "pf": (sum(wins) / loss) if loss > 0 else float("inf"), "max_dd_r": dd,
            "score": total - 0.5 * dd}
