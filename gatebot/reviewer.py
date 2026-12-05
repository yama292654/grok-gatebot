"""Reviewer: period report (Gate account book + position close history + local log) and weekly tuning."""
import json
import os
import random
import time
from datetime import datetime, timedelta

from .config import DATA, TUNE_LOG, TUNABLE_BOUNDS, TZ, now_local, sanitize_params, save_params
from .strategy import INTERVAL_SEC, backtest, closed_candles, metrics


def _day_bounds(from_s, to_s):
    today = now_local().date()
    f = datetime.strptime(from_s, "%Y-%m-%d").date() if from_s else today
    t = datetime.strptime(to_s, "%Y-%m-%d").date() if to_s else f
    start = datetime(f.year, f.month, f.day, tzinfo=TZ)
    end = datetime(t.year, t.month, t.day, tzinfo=TZ) + timedelta(days=1)
    return start, min(end, now_local()) if end > now_local() else end


def _paged(fn, start, end, cap=2000):
    rows, cur_end = [], int(end)
    while len(rows) < cap:
        batch = fn(start=int(start), end=cur_end, limit=100)
        if not batch:
            break
        rows += batch
        oldest = min(float(b.get("time", 0)) for b in batch)
        if len(batch) < 100 or oldest <= start:
            break
        cur_end = int(oldest) - 1
    return rows


def merge_partial_closes(closes):
    """One trade = one position lifecycle. If Gate ever lists partial closes (TP1) as separate records they share
    (contract, side, first_open_time): merge them, summing pnl, so trade_count / win rate count the trade once."""
    out = {}
    for c in closes:
        k = (c.get("contract"), c.get("side"), c.get("first_open_time") or c.get("time"))
        if k not in out:
            out[k] = dict(c)
            out[k]["partials"] = 1
        else:
            m = out[k]
            m["pnl"] = str(float(m.get("pnl") or 0) + float(c.get("pnl") or 0))
            m["partials"] += 1
            if float(c.get("time") or 0) > float(m.get("time") or 0):
                m["time"] = c.get("time")
    return list(out.values())


def report(client, store, cfg, from_s=None, to_s=None):
    start, end = _day_bounds(from_s, to_s)
    s_ts, e_ts = start.timestamp(), end.timestamp()
    out = {"period": f"{start:%Y-%m-%d %H:%M} -> {end:%Y-%m-%d %H:%M} (Asia/Shanghai)", "errors": []}
    closes, book = [], []
    if client.has_keys:
        try:
            closes = [c for c in _paged(client.position_close_history, s_ts, e_ts) if s_ts <= float(c["time"]) < e_ts]
        except Exception as e:
            out["errors"].append(f"position_close: {e}")
        try:
            book = [b for b in _paged(client.account_book, s_ts, e_ts) if s_ts <= float(b["time"]) < e_ts]
        except Exception as e:
            out["errors"].append(f"account_book: {e}")
    book.sort(key=lambda b: float(b["time"]))
    pnl_types = {"pnl", "fee", "fund", "refr", "bonus_offset", "point_fee", "point_refr"}
    by_type = {}
    for b in book:
        by_type[b["type"]] = by_type.get(b["type"], 0.0) + float(b["change"])
    realized = sum(v for k, v in by_type.items() if k in pnl_types)
    transfers = by_type.get("dnw", 0.0)
    vouchers = by_type.get("pv_dnw", 0.0)  # position-voucher credit at open / clawback at close (not trading PnL)
    # balance curve (realized) for drawdown; transfers removed from the curve
    if book:
        start_bal = float(book[0]["balance"]) - float(book[0]["change"])
        end_bal = float(book[-1]["balance"])
    else:
        snaps = store.query("SELECT equity FROM equity WHERE ts>=? AND ts<? ORDER BY ts", (s_ts, e_ts))
        start_bal = snaps[0]["equity"] if snaps else None
        end_bal = snaps[-1]["equity"] if snaps else None
        if start_bal is None and client.has_keys:
            try:
                a = client.account()
                start_bal = end_bal = float(a.get("total") or 0)
            except Exception as e:
                out["errors"].append(f"account: {e}")
    eq, peak, mdd, mdd_pct = (start_bal or 0.0), (start_bal or 0.0), 0.0, 0.0
    for b in book:
        if b["type"] in ("dnw", "pv_dnw"):
            continue
        eq += float(b["change"]); peak = max(peak, eq)
        if peak - eq > mdd:
            mdd = peak - eq; mdd_pct = mdd / peak if peak > 0 else 0
    # include local equity snapshots (unrealised) in drawdown
    snaps = store.query("SELECT equity FROM equity WHERE ts>=? AND ts<? ORDER BY ts", (s_ts, e_ts))
    pk = 0.0
    for s in snaps:
        pk = max(pk, s["equity"])
        if pk > 0 and (pk - s["equity"]) / pk > mdd_pct:
            mdd, mdd_pct = pk - s["equity"], (pk - s["equity"]) / pk
    closes = merge_partial_closes(closes)
    wins = [c for c in closes if float(c.get("pnl") or 0) > 0]
    per = {}
    for c in closes:
        d = per.setdefault(c["contract"], {"n": 0, "pnl": 0.0, "wins": 0})
        d["n"] += 1; d["pnl"] += float(c.get("pnl") or 0); d["wins"] += float(c.get("pnl") or 0) > 0
    local = store.query("SELECT mode,status,COUNT(*) n FROM orders WHERE ts>=? AND ts<? GROUP BY mode,status",
                        (s_ts, e_ts))
    sigs = store.query("SELECT COUNT(*) n FROM signals WHERE ts>=? AND ts<?", (s_ts, e_ts))[0]["n"]
    halts = store.query("SELECT day,halt_reason FROM daily_state WHERE halted=1 AND day>=? AND day<=?",
                        (start.strftime("%Y-%m-%d"), (end - timedelta(seconds=1)).strftime("%Y-%m-%d")))
    out.update({
        "trade_count": len(closes), "wins": len(wins), "win_rate": (len(wins) / len(closes)) if closes else None,
        "realized_pnl": round(realized, 6), "pnl_breakdown": {k: round(v, 6) for k, v in by_type.items()},
        "transfers": round(transfers, 6), "voucher_dnw": round(vouchers, 6), "start_equity": start_bal, "end_equity": end_bal,
        "max_drawdown": round(mdd, 6), "max_drawdown_pct": round(mdd_pct, 6), "per_contract": per,
        "local_orders": local, "signals_logged": sigs, "halt_days": halts,
        "partial_tp": {k: store.query("SELECT COUNT(*) n FROM events WHERE kind=? AND ts>=? AND ts<?",
                                      (k, s_ts, e_ts))[0]["n"] for k in ("tp1_filled", "breakeven_stop", "tp1_failed")},
    })
    os.makedirs(os.path.join(DATA, "reports"), exist_ok=True)
    with open(os.path.join(DATA, "reports", f"report_{start:%Y%m%d}_{end:%Y%m%d}.json"), "w") as f:
        json.dump(out, f, indent=2, default=str)
    return out


def _universe_for_tune(client, cfg, store, since):
    from .scanner import scan
    cands, _ = scan(client, cfg)
    names = {c["contract"] for c in cands}
    for r in store.query("SELECT DISTINCT contract FROM orders WHERE ts>=?", (since,)):
        names.add(r["contract"])
    return sorted(names)


def _score(data, p, cfg, start_ts, end_ts):
    bt, caps = cfg["backtest"], cfg["caps"]
    # mirror the executor: stops wider than what min leverage allows (liq safety, mm~0.5%) are skipped
    max_stop = min(cfg["risk"].get("max_stop_pct", 1), caps.stop_vs_liq_safety * (1 / caps.min_leverage - 0.005))
    ptp = (cfg.get("execution") or {}).get("partial_tp") or {}
    partial = {"tp1_r": float(ptp.get("tp1_r", 1.0)), "fraction": float(ptp.get("tp1_fraction", 0.5)),
               "be_buffer": float(ptp.get("breakeven_buffer_pct", 0.1)) / 100} if ptp.get("enabled") else None
    trades = []
    for c in data.values():
        trades += backtest(c, p, bt["taker_fee"], bt["slippage"], start_ts, end_ts, max_stop, partial)
    return metrics(trades)


def _neighbors(cur, n, caps):
    rnd = random.Random(int(time.time()) // 86400)
    keys = [k for k in TUNABLE_BOUNDS if k != "risk_pct"]
    out = []
    for _ in range(n):
        p = dict(cur)
        for k in rnd.sample(keys, rnd.randint(1, 3)):
            lo, hi = TUNABLE_BOUNDS[k]
            if isinstance(lo, int) and isinstance(hi, int):
                p[k] = int(min(hi, max(lo, round(p[k] * rnd.uniform(0.7, 1.4)))))
            else:
                p[k] = min(hi, max(lo, p[k] * rnd.uniform(0.75, 1.35)))
        out.append(sanitize_params(p, caps))
    return out


def tune(client, store, cfg, params, dry_run=False):
    tc, caps = cfg["tuning"], cfg["caps"]
    now = time.time()
    win = tc["window_days"] * 86400
    s_ts, prior_s = now - win, now - 2 * win
    sec = INTERVAL_SEC[params["interval"]]
    warm = 2 * TUNABLE_BOUNDS["ema_slow"][1] + TUNABLE_BOUNDS["max_hold_bars"][1]
    limit = min(2000, int(2 * win / sec) + warm)
    names = _universe_for_tune(client, cfg, store, s_ts)
    data = {}
    for n in names:
        try:
            data[n] = closed_candles(client.candles(n, params["interval"], limit), params["interval"], now)
        except Exception:
            pass
    cur = _score(data, params, cfg, s_ts, None)
    cur_prior = _score(data, params, cfg, prior_s, s_ts) if tc.get("check_prior_window") else None
    best, best_m = None, None
    for cand in _neighbors(params, tc["samples"], caps):
        m = _score(data, cand, cfg, s_ts, None)
        if m["n"] >= tc["min_trades"] and (best_m is None or m["score"] > best_m["score"]):
            best, best_m = cand, m
    adopted, note = False, ""
    thresh = cur["score"] + abs(cur["score"]) * tc["improve_margin"] if cur["n"] else -1e9
    if best is None:
        note = f"no candidate with >= {tc['min_trades']} trades"
    elif best_m["score"] <= thresh or (tc.get("require_positive_score") and best_m["score"] <= 0):
        note = f"best candidate score {best_m['score']:.2f} did not beat current {cur['score']:.2f} (+{tc['improve_margin']:.0%} margin)"
    else:
        prior = _score(data, best, cfg, prior_s, s_ts) if cur_prior else None
        if prior and prior["score"] < cur_prior["score"]:
            note = f"beat current on last window but worse on prior window ({prior['score']:.2f} < {cur_prior['score']:.2f})"
        else:
            adopted = True
            note = "adopted" + (" (dry-run, not written)" if dry_run else "")
    if best:
        best = {k: (round(v, 4) if isinstance(v, float) else v) for k, v in best.items()}
    changes = {k: (params[k], best[k]) for k in params if best and best.get(k) != params[k]}
    rec = {"ts": now, "time": now_local().isoformat(), "universe": len(data), "window_days": tc["window_days"],
           "current": {"params": params, "metrics": cur, "prior_window": cur_prior},
           "candidate": {"params": best, "metrics": best_m} if best else None,
           "changes": changes, "adopted": adopted and not dry_run, "dry_run": dry_run, "note": note}
    if adopted and not dry_run:
        save_params(best, caps)  # data/params.json only; config.yaml / hard caps never touched
    with open(TUNE_LOG, "a") as f:
        f.write(json.dumps(rec, default=str) + "\n")
    store.param_change(params, best, cur["score"], best_m["score"] if best_m else None, adopted and not dry_run, note)
    return rec
