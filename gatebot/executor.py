"""Executor: the ONLY component that places orders. Dry-run prints payloads; live sends them."""
import re
import time

from . import blocklist
from .client import GateError
from .risk import check_plan, entry_gate, equity_of, plan_entry, pos_side, round_tick
from .scanner import contract_tradable, scan
from . import ranking as ranking_mod
from .signals import generate_signals, trend_now
from .strategy import INTERVAL_SEC


def _text(cfg, tag):
    return f"{cfg['execution']['order_text_prefix']}-{tag}"[:30]


def _close_initial(contract, side, size=0):
    init = {"contract": contract, "size": size, "price": "0", "tif": "ioc", "reduce_only": True}
    if size == 0:
        init["auto_size"] = f"close_{side}"
    return init


def stop_order(contract, side, stop_px, cfg):
    return {"initial": _close_initial(contract, side),
            "trigger": {"strategy_type": 0, "price_type": cfg["execution"]["sl_price_type"], "price": stop_px,
                        "rule": 2 if side == "long" else 1},
            "order_type": f"close-{side}-position"}


def tp_order(contract, side, tp_px, size, cfg):
    # partial-close plan order for the filled size (long closes with negative size)
    return {"initial": _close_initial(contract, side, -size if side == "long" else size),
            "trigger": {"strategy_type": 0, "price_type": cfg["execution"]["tp_price_type"], "price": tp_px,
                        "rule": 1 if side == "long" else 2},
            "order_type": f"plan-close-{side}-position"}


# ---------------- partial take-profit ----------------
def ptp_cfg(cfg):
    p = (cfg.get("execution") or {}).get("partial_tp") or {}
    return {"enabled": bool(p.get("enabled", False)), "tp1_r": float(p.get("tp1_r", 1.0)),
            "fraction": float(p.get("tp1_fraction", 0.5)), "be_buffer": float(p.get("breakeven_buffer_pct", 0.1)) / 100}


def split_sizes(filled, fraction=0.5, size_min=1):
    """(tp1_size, tp2_size). tp1 = floor(filled*fraction); falls back to (0, filled) = single TP when either part
    would be below the contract minimum (e.g. 1 contract)."""
    filled = abs(int(filled))
    size_min = max(1, int(size_min or 1))
    tp1 = int(filled * fraction)
    tp2 = filled - tp1
    if tp1 < size_min or tp2 < size_min:
        return 0, filled
    return tp1, tp2


def tp1_price(side, entry, stop, r_mult, tick):
    """entry +/- r_mult * |entry - stop| rounded to tick (away from entry so it is never inside 1R)."""
    d = abs(entry - stop) * r_mult
    px = round(entry + d if side == "long" else entry - d, 12)  # strip float noise before directional rounding
    return float(round_tick(px, tick, "up" if side == "long" else "down"))


def fill_target_tp(plan, fill_px):
    """Strategy TP re-anchored on the actual fill: fill +/- rr * |fill - stop| (stop stays where the signal put it).
    rr comes from the plan (params rr); older plans without it derive rr from the signal's tp/entry/stop."""
    side, stop = plan["side"], float(plan["stop"])
    if (side == "long" and not fill_px > stop) or (side == "short" and not fill_px < stop):
        return float(plan["tp"])  # fill through the stop: keep the signal TP (stop will close it anyway)
    rr = plan.get("rr") or abs(plan["tp"] - plan["entry"]) / abs(plan["entry"] - stop)
    return tp1_price(side, fill_px, stop, rr, plan["tick"])


def breakeven_price(side, entry, buffer_frac, tick):
    """Stop just beyond entry on the profit side (covers fees): long entry*(1+b) rounded up, short rounded down."""
    px = round(entry * (1 + buffer_frac) if side == "long" else entry * (1 - buffer_frac), 12)
    return float(round_tick(px, tick, "up" if side == "long" else "down"))


def tp1_has_filled(state, pos_size_abs):
    """TP1 is considered filled once the position shrank by at least the TP1 size (and still exists)."""
    return 0 < pos_size_abs <= int(state["filled"]) - int(state["tp1_size"])


def plan_close_stop(contract, side, stop_px, size, cfg):
    """Fallback stop for a known remaining size (plan-close order type allows several per position)."""
    return {"initial": _close_initial(contract, side, -size if side == "long" else size),
            "trigger": {"strategy_type": 0, "price_type": cfg["execution"]["sl_price_type"], "price": stop_px,
                        "rule": 2 if side == "long" else 1},
            "order_type": f"plan-close-{side}-position"}


def fill_anchored_stop(side, fill_px, stop_d, tick):
    """Stop at the planned distance from the actual fill, rounded TOWARD the fill (risk never above plan)."""
    px = round(fill_px - stop_d if side == "long" else fill_px + stop_d, 12)
    return float(round_tick(px, tick, "up" if side == "long" else "down"))


def liq_safe_stop(side, fill_px, stop_px, liq_px, safety, tick, min_keep=0.5):
    """Check the stop against the position's REAL liquidation price after the fill.
    Returns (stop_px, status): ok | tightened | unsafe (tightening would keep < min_keep of the planned distance) |
    unknown (no liq price). Tightened stop = fill -/+ safety * |fill - liq|, rounded toward the fill."""
    if not liq_px or liq_px <= 0:
        return stop_px, "unknown"
    liq_d, stop_d = abs(fill_px - liq_px), abs(fill_px - stop_px)
    wrong_side = (side == "long" and liq_px >= fill_px) or (side == "short" and liq_px <= fill_px)
    if wrong_side:
        return stop_px, "unsafe"
    if stop_d <= safety * liq_d:
        return stop_px, "ok"
    new = fill_anchored_stop(side, fill_px, safety * liq_d, tick)
    if abs(fill_px - new) < min_keep * stop_d or new == fill_px:
        return new, "unsafe"
    return new, "tightened"


def _position_of(client, contract, side):
    try:
        for p in client.positions():
            if p["contract"] == contract and int(p.get("size") or 0) != 0 and pos_side(p) == side:
                return p
    except Exception:
        return None
    return None


# ---------------- pre-entry signal checks (BRI-6) ----------------
_HH_RE = re.compile(r"(\d+)-bar high ([0-9.]+)")
_LL_RE = re.compile(r"(\d+)-bar low ([0-9.]+)")


def bar_close_ts(meta, default_interval="1h"):
    """Epoch seconds when the signal's closed bar ended. Candle t / bar_ts / bar_time is the BAR OPEN."""
    if meta.get("bar_close_ts") is not None:
        return float(meta["bar_close_ts"])
    raw = meta.get("bar_ts", meta.get("bar_time"))
    if raw is None or isinstance(raw, str):
        return None
    interval = meta.get("interval") or default_interval
    sec = INTERVAL_SEC.get(interval)
    return float(raw) + sec if sec else None


def breakout_level_of(meta):
    if meta.get("breakout_level") is not None:
        return float(meta["breakout_level"])
    reason, side = meta.get("reason") or "", meta.get("side")
    m = _HH_RE.search(reason) if side == "long" else _LL_RE.search(reason) if side == "short" else None
    return float(m.group(2)) if m else None


def pre_entry_check(meta, last, cfg, now=None):
    """Verify a signal is still valid at the live last price. Entry filter only (no sizing / stop / cap changes).
    Check order: age, then breakout, then |last - signal_price| vs ATR.
    Returns (ok, reason, detail) where reason is ok | signal_stale_age | failed_breakout | signal_stale_price
    | signal_metadata_missing | no_last_price."""
    now = time.time() if now is None else now
    ex = cfg.get("execution") or {}
    interval = meta.get("interval") or "1h"
    age_min = ranking_mod.signal_max_age_minutes(cfg, interval)
    dev_k = float(ex.get("max_signal_deviation_atr", 0.5))
    close_ts = bar_close_ts(meta, interval)
    if close_ts is None:
        return False, "signal_metadata_missing", {"missing": "bar_close_ts"}
    age_sec = now - close_ts
    # Inclusive of the next bar close: at exactly bar_close + one interval the previous bar is stale.
    if age_sec >= age_min * 60:
        return False, "signal_stale_age", {"age_sec": age_sec, "bar_close_ts": close_ts,
                                           "max_minutes": age_min, "age_minutes": age_sec / 60}
    if last is None:
        return False, "no_last_price", {}
    last = float(last)
    side = meta["side"]
    level = breakout_level_of(meta)
    if level is None:
        return False, "signal_metadata_missing", {"missing": "breakout_level"}
    if side == "long" and last < level:
        return False, "failed_breakout", {"last": last, "breakout_level": level, "side": side}
    if side == "short" and last > level:
        return False, "failed_breakout", {"last": last, "breakout_level": level, "side": side}
    px = float(meta["signal_price"] if meta.get("signal_price") is not None else meta["entry"])
    atr = meta.get("atr")
    if atr is None or float(atr) <= 0:
        return False, "signal_metadata_missing", {"missing": "atr"}
    atr = float(atr)
    dev = abs(last - px)
    if dev > dev_k * atr + 1e-12:  # tolerate float noise at the exact 0.5 ATR boundary
        return False, "signal_stale_price", {"last": last, "signal_price": px, "atr": atr,
                                             "deviation": dev, "deviation_atr": dev / atr, "max_atr": dev_k}
    return True, "ok", {"last": last, "breakout_level": level, "age_sec": age_sec, "signal_price": px, "atr": atr}


def entry_order(plan, cfg, last):
    o = {"contract": plan["contract"], "size": plan["size"], "price": "0", "tif": "ioc", "text": _text(cfg, "in")}
    if cfg["execution"]["entry_type"] == "limit_ioc":
        slip = cfg["risk"]["max_slippage_pct"]
        px = last * (1 + slip) if plan["side"] == "long" else last * (1 - slip)
        o["price"] = round_tick(px, plan["tick"], "down" if plan["side"] == "long" else "up")
    return o


def execute_plan(client, store, cfg, plan, equity, live, now=None):
    ok, why = check_plan(plan, equity, cfg)  # re-assert hard caps right before sending
    if not ok:
        store.event("plan_rejected", plan["contract"], reason=why)
        return {"contract": plan["contract"], "status": "rejected", "reason": why}
    tk = client.ticker(plan["contract"])
    last = float(tk["last"]) if tk and tk.get("last") is not None else None
    chk_ok, chk_why, chk_detail = pre_entry_check(plan, last, cfg, now=now)
    if not chk_ok:
        store.event("pre_entry_skip", plan["contract"], reason=chk_why, **chk_detail)
        # status 'skipped' is NOT in the "entered this bar" set, so a later run in the same bar can retry
        # if price reclaims the breakout inside the freshness window. Does not consume a position slot.
        store.order("live" if live else "dry", plan, "skipped", raw={"reason": chk_why, **chk_detail})
        return {"contract": plan["contract"], "status": "skipped", "reason": chk_why, "detail": chk_detail}
    last = float(last)
    payloads = {
        "leverage": {"contract": plan["contract"], "leverage": plan["leverage"]},
        "entry": entry_order(plan, cfg, last),
        "stop_loss": stop_order(plan["contract"], plan["side"], round_tick(plan["stop"], plan["tick"]), cfg),
        "take_profit": tp_order(plan["contract"], plan["side"], round_tick(plan["tp"], plan["tick"]),
                                abs(plan["size"]), cfg),
    }
    ptp = ptp_cfg(cfg)
    ci = client.contract(plan["contract"]) or {}
    size_min = int(float(ci.get("order_size_min") or 1)) or 1
    if ptp["enabled"]:
        t1, t2 = split_sizes(abs(plan["size"]), ptp["fraction"], size_min)
        px1 = tp1_price(plan["side"], plan["entry"], plan["stop"], ptp["tp1_r"], plan["tick"])
        plan["partial_tp"] = {"tp1_size": t1, "tp2_size": t2, "tp1_px": px1}
        if t1:
            payloads["take_profit"] = tp_order(plan["contract"], plan["side"], round_tick(plan["tp"], plan["tick"]), t2, cfg)
            payloads["take_profit_1"] = tp_order(plan["contract"], plan["side"], round_tick(px1, plan["tick"]), t1, cfg)
        else:
            plan["partial_tp"]["note"] = "single TP (size too small to split); tp1_px is the 1R level for a breakeven move"
    if not live:
        store.order("dry", plan, "dry_run", raw=payloads)
        return {"contract": plan["contract"], "status": "dry_run", "payloads": payloads}
    side = plan["side"]
    try:
        client.set_dual_leverage(plan["contract"], plan["leverage"])
        res = client.place_order(payloads["entry"])
    except Exception as e:
        if isinstance(e, GateError) and blocklist.is_block_error(e):
            label = blocklist.gate_label(e) or f"HTTP {e.status}"
            blocklist.add(plan["contract"], f"entry rejected: {label}", label)
            store.event("contract_blocked", plan["contract"], label=label, status=e.status)
            store.order("live", plan, "blocked", raw={"error": str(e), "label": label})
            return {"contract": plan["contract"], "status": "blocked", "label": label,
                    "reason": f"Gate {label}: added to blocklist for {blocklist.DEFAULT_TTL_DAYS}d"}
        store.order("live", plan, "entry_failed", raw={"error": str(e)})
        return {"contract": plan["contract"], "status": "entry_failed", "error": str(e)}
    filled = abs(int(res.get("size", 0))) - abs(int(res.get("left", 0)))
    if filled <= 0:
        store.order("live", plan, "not_filled", gate_id=res.get("id"), raw=res)
        return {"contract": plan["contract"], "status": "not_filled"}
    fill_px = float(res.get("fill_price") or last)
    tick = plan["tick"]
    stop_d = abs(plan["entry"] - plan["stop"])
    stop_px = fill_anchored_stop(side, fill_px, stop_d, tick) \
        if cfg["execution"].get("stop_anchor", "fill") == "fill" else float(plan["stop"])
    pos = _position_of(client, plan["contract"], side)
    liq_px = float(pos.get("liq_price") or 0) if pos else 0.0
    stop_px, liq_status = liq_safe_stop(side, fill_px, stop_px, liq_px, cfg["caps"].stop_vs_liq_safety, tick)
    if liq_status == "unsafe":  # even a tightened stop can't sit inside liquidation safety: leave right away
        store.event("liq_unsafe_exit", plan["contract"], fill=fill_px, liq=liq_px, planned_stop=plan["stop"])
        try:
            client.place_order({**_close_initial(plan["contract"], side), "text": _text(cfg, "liqx")})
        except Exception as e2:
            store.event("CRITICAL_flatten_failed", plan["contract"], error=str(e2))
            try:  # still protect it
                client.place_price_order(stop_order(plan["contract"], side, round_tick(stop_px, tick), cfg))
            except Exception as e3:
                store.event("CRITICAL_no_stop", plan["contract"], error=str(e3))
        plan = {**plan, "entry": fill_px, "signal_entry": plan["entry"]}
        store.order("live", plan, "closed_liq_unsafe", gate_id=res.get("id"), raw=res)
        return {"contract": plan["contract"], "status": "closed_liq_unsafe", "fill_price": fill_px, "liq": liq_px}
    payloads["stop_loss"] = stop_order(plan["contract"], side, round_tick(stop_px, tick), cfg)
    try:
        sl = client.place_price_order(payloads["stop_loss"])
    except Exception as e:  # no stop => flatten immediately (hard rule)
        store.event("sl_failed_flatten", plan["contract"], error=str(e))
        try:
            client.place_order({**_close_initial(plan["contract"], side), "text": _text(cfg, "nosl")})
        except Exception as e2:
            store.event("CRITICAL_flatten_failed", plan["contract"], error=str(e2))
        store.order("live", plan, "sl_failed_flattened", gate_id=res.get("id"), raw=res)
        return {"contract": plan["contract"], "status": "sl_failed_flattened", "error": str(e)}
    tp_id = tp1_id = None
    if liq_status == "tightened":
        store.event("stop_tightened_liq", plan["contract"], fill=fill_px, liq=liq_px, stop=stop_px,
                    planned_stop=plan["stop"])
    t1, t2 = split_sizes(filled, ptp["fraction"], size_min) if ptp["enabled"] else (0, filled)
    tp_px = round_tick(fill_target_tp({**plan, "stop": stop_px}, fill_px), plan["tick"])
    px1 = tp1_price(side, fill_px, stop_px, ptp["tp1_r"], plan["tick"]) if ptp["enabled"] else None
    if t1 and not ((side == "long" and fill_px < px1 < float(tp_px)) or (side == "short" and float(tp_px) < px1 < fill_px)):
        t1, t2 = 0, filled  # TP1 would not sit between fill and TP2 (slippage / coarse tick): single TP
    if t1:
        try:
            tp1_id = client.place_price_order(tp_order(plan["contract"], side, round_tick(px1, plan["tick"]), t1, cfg)).get("id")
        except Exception as e:
            store.event("tp1_failed", plan["contract"], error=str(e))
            t1, t2 = 0, filled  # fall back to one TP for the full size
    try:
        tp_id = client.place_price_order(tp_order(plan["contract"], side, tp_px, t2, cfg)).get("id")
    except Exception as e:
        store.event("tp_failed", plan["contract"], error=str(e))
    mult = float(ci.get("quanto_multiplier") or 1)
    plan = {**plan, "entry": fill_px, "tp": float(tp_px), "stop": stop_px, "signal_entry": plan["entry"],
            "signal_tp": plan["tp"], "signal_stop": plan["stop"], "liq_at_entry": liq_px or None,
            "stop_liq_check": liq_status, "risk_usdt": filled * mult * abs(fill_px - stop_px),
            "planned_risk_usdt": plan["risk_usdt"]}
    if ptp["enabled"]:
        plan["partial_tp"] = {"tp1_size": t1, "tp2_size": t2, "tp1_px": px1}
    store.order("live", plan, "open", gate_id=res.get("id"), sl_id=sl.get("id"), tp_id=tp_id, raw=res)
    if True:  # every live entry gets a trade_state row (tp1_size 0 = single TP; tp1_px still stored for a 1R BE move)
        store.trade_state_add(contract=plan["contract"], side=side, entry=fill_px, filled=filled, tp1_size=t1,
                              tp2_size=t2, tp1_px=px1, tp2_px=float(tp_px), stop_px=stop_px, sl_id=sl.get("id"),
                              tp1_id=tp1_id, tp2_id=tp_id, gate_order_id=res.get("id"))
    return {"contract": plan["contract"], "status": "open", "filled": filled, "fill_price": fill_px,
            "stop": stop_px, "stop_liq_check": liq_status, "liq": liq_px or None,
            "sl_id": sl.get("id"), "tp_id": tp_id, "tp1_id": tp1_id, "tp1_size": t1, "tp2_size": t2}


def close_position(client, store, cfg, p, reason):
    side = pos_side(p)
    o = {**_close_initial(p["contract"], side), "text": _text(cfg, "cl")}
    if not client.live:
        return {"contract": p["contract"], "action": "close", "reason": reason, "dry_run": o}
    try:
        r = client.place_order(o)
        store.event("close", p["contract"], reason=reason, res=r)
        return {"contract": p["contract"], "action": "close", "reason": reason, "ok": True}
    except Exception as e:
        store.event("close_failed", p["contract"], reason=reason, error=str(e))
        return {"contract": p["contract"], "action": "close", "reason": reason, "error": str(e)}


def reduce_position(client, store, cfg, p, frac):
    side, size = pos_side(p), abs(int(p["size"]))
    n = max(1, int(size * frac))
    o = {"contract": p["contract"], "size": -n if side == "long" else n, "price": "0", "tif": "ioc",
         "reduce_only": True, "text": _text(cfg, "rd")}
    if not client.live:
        return {"contract": p["contract"], "action": "reduce", "dry_run": o}
    try:
        r = client.place_order(o)
        store.event("reduce", p["contract"], size=n, res=r)
        return {"contract": p["contract"], "action": "reduce", "size": n, "ok": True}
    except Exception as e:
        store.event("reduce_failed", p["contract"], error=str(e))
        return {"contract": p["contract"], "action": "reduce", "error": str(e)}


def attach_emergency_stop(client, store, cfg, p):
    side, mark = pos_side(p), float(p["mark_price"])
    liq = float(p.get("liq_price") or 0)
    dist = min(0.03, 0.5 * abs(mark - liq) / mark) if liq > 0 else 0.02
    px = mark * (1 - dist) if side == "long" else mark * (1 + dist)
    ci = client.contract(p["contract"])
    o = stop_order(p["contract"], side, round_tick(px, ci["order_price_round"]), cfg)
    if not client.live:
        return {"contract": p["contract"], "action": "attach_stop", "dry_run": o}
    try:
        r = client.place_price_order(o)
        store.event("emergency_stop", p["contract"], res=r)
        return {"contract": p["contract"], "action": "attach_stop", "ok": True, "price": o["trigger"]["price"]}
    except Exception as e:
        store.event("emergency_stop_failed", p["contract"], error=str(e))
        return close_position(client, store, cfg, p, "no_stop_and_attach_failed")


# ---------------- liquidation safety (isolated margin) ----------------
def is_stop_order(o, contract, side):
    return (o["initial"]["contract"] == contract and o.get("order_type", "").endswith(f"close-{side}-position") and
            ((side == "long" and o["trigger"]["rule"] == 2) or (side == "short" and o["trigger"]["rule"] == 1)))


def stop_protection(p, price_orders, gap_pct):
    """Does an existing stop trigger safely BEFORE liquidation? Uses the stop nearest to mark.
    status: no_stop | no_liq | ok | too_close_to_liq | beyond_liq. Pure (no API calls)."""
    side, mark = pos_side(p), float(p["mark_price"])
    liq = float(p.get("liq_price") or 0)
    size = abs(int(p["size"]))
    stops = [o for o in price_orders if is_stop_order(o, p["contract"], side) and
             (o["order_type"].startswith("close-") or abs(int(o["initial"].get("size") or 0)) >= size)]
    if not stops:
        return {"status": "no_stop", "stop_px": None, "stop_ids": [], "liq": liq}
    px = [float(o["trigger"]["price"]) for o in stops]
    best = max(px) if side == "long" else min(px)  # nearest to mark = first to trigger
    ids = [str(o["id"]) for o in stops]
    if liq <= 0:
        return {"status": "no_liq", "stop_px": best, "stop_ids": ids, "liq": liq}
    gap = (best - liq) / mark if side == "long" else (liq - best) / mark
    st = "ok" if gap >= gap_pct else ("too_close_to_liq" if gap > 0 else "beyond_liq")
    return {"status": st, "stop_px": best, "stop_ids": ids, "liq": liq, "stop_liq_gap_pct": gap}


def margin_needed(p, stop_px, gap_pct):
    """Isolated margin to add so liq moves to stop -/+ gap (liq shifts ~ change / (size * multiplier))."""
    side, mark, liq = pos_side(p), float(p["mark_price"]), float(p["liq_price"])
    mult = float(p.get("_multiplier") or 1)
    target = stop_px - gap_pct * mark if side == "long" else stop_px + gap_pct * mark
    shift = (liq - target) if side == "long" else (target - liq)
    return max(0.0, shift) * abs(int(p["size"])) * mult * 1.1  # 10% buffer for fees / mark drift


def remediate_liq(client, store, cfg, p, prot, equity=0.0, available=0.0, used_margin=0.0, now=None):
    """Isolated-margin fix when the stop would NOT fire safely before liquidation (never chops the size):
      1. (optional, risk.liq_add_margin) add isolated margin within the margin caps so liq moves past the stop;
      2. else tighten the stop to midway between mark and liq (new stop placed BEFORE old ones are cancelled);
      3. else, or if a previous remediation within the cooldown did not fix it, ONE clean close.
    Idempotent: a fixed position reads as protected next run; a second failure ends in a close."""
    rk = cfg["risk"]
    now = now or time.time()
    side, contract = pos_side(p), p["contract"]
    mark, liq = float(p["mark_price"]), float(p.get("liq_price") or 0)
    gap = float(rk.get("liq_stop_gap_pct", 0.005))
    cool = float(rk.get("liq_remediate_cooldown_min", 10)) * 60
    base = {"contract": contract, "side": side, "mark": mark, "liq": liq, "stop": prot.get("stop_px"),
            "stop_check": prot["status"]}
    recent = [e for e in store.query("SELECT ts,data FROM events WHERE kind='liq_remediate' AND contract=? AND ts>?",
                                     (contract, now - cool)) if f'"side": "{side}"' in (e["data"] or "")]
    if recent:
        r = close_position(client, store, cfg, p, f"liq_unsafe_after_remediation ({prot['status']})")
        store.event("liq_remediate", contract, side=side, step="close", prev=len(recent))
        return {**base, **r, "action": "liq_close"}
    ci = client.contract(contract) or {}
    tick = ci.get("order_price_round", "0.0001")
    if rk.get("liq_add_margin") and prot.get("stop_px"):
        need = margin_needed({**p, "_multiplier": ci.get("quanto_multiplier") or 1}, prot["stop_px"], gap)
        cap_pos = equity * rk["max_margin_per_trade_pct"] - float(p.get("margin") or 0)
        cap_tot = equity * rk["max_total_margin_pct"] - used_margin
        if 0 < need <= min(available * 0.5, cap_pos, cap_tot):
            if not client.live:
                return {**base, "action": "liq_add_margin", "dry_run": True, "change": round(need, 4)}
            try:
                client.update_dual_margin(contract, side, round(need, 4))
                store.event("liq_remediate", contract, side=side, step="add_margin", change=need)
                return {**base, "action": "liq_add_margin", "ok": True, "change": round(need, 4)}
            except Exception as e:
                store.event("liq_add_margin_failed", contract, side=side, error=str(e))
    if liq > 0 and abs(mark - liq) / mark >= 2 * gap:
        mid = (mark + liq) / 2
        new_px = round_tick(round(mid, 12), tick, "up" if side == "long" else "down")
        if not client.live:
            return {**base, "action": "liq_tighten_stop", "dry_run": True, "new_stop": float(new_px)}
        new_id = None
        try:
            new_id = client.place_price_order(stop_order(contract, side, new_px, cfg)).get("id")
        except Exception as e1:
            try:
                new_id = client.place_price_order(plan_close_stop(contract, side, new_px, abs(int(p["size"])), cfg)).get("id")
            except Exception as e2:
                store.event("liq_tighten_failed", contract, side=side, error=f"{e1} / {e2}")
        if new_id:
            for oid in prot.get("stop_ids") or []:
                if str(oid) != str(new_id):
                    try:
                        client.cancel_price_order(oid)
                    except Exception:
                        pass  # an extra, farther stop is harmless
            store.event("liq_remediate", contract, side=side, step="tighten_stop", new_stop=float(new_px), new_id=new_id)
            return {**base, "action": "liq_tighten_stop", "ok": True, "new_stop": float(new_px), "id": new_id}
    r = close_position(client, store, cfg, p, f"liq_unsafe ({prot['status']}), stop cannot be fixed")
    store.event("liq_remediate", contract, side=side, step="close")
    return {**base, **r, "action": "liq_close"}


def resolve_tp1_px(st, tick, r_mult=1.0, store=None):
    """1R trigger price. Prefer the stored tp1_px; otherwise compute from entry and stop_px and persist it."""
    raw = st.get("tp1_px")
    if raw not in (None, 0, "", "0"):
        return float(raw)
    entry, stop = float(st.get("entry") or 0), float(st.get("stop_px") or 0)
    if entry <= 0 or stop <= 0 or entry == stop:
        return None
    px = tp1_price(st["side"], entry, stop, r_mult, tick)
    if store is not None:
        store.trade_state_update(st["id"], tp1_px=px)
        st["tp1_px"] = px
    return px


def live_mark_and_last(client, p):
    """(mark, last). mark from the position; last from the ticker. Either may be None."""
    try:
        mark = float(p["mark_price"]) if p.get("mark_price") not in (None, "") else None
    except (TypeError, ValueError):
        mark = None
    try:
        tk = client.ticker(p["contract"])
        last = float(tk["last"]) if tk and tk.get("last") is not None else None
    except Exception:
        last = None
    return mark, last


def beyond_breakeven(side, px, be):
    if px is None:
        return False
    return px > be if side == "long" else px < be


def reached_1r(side, px, tp1_px):
    if px is None or tp1_px is None:
        return False
    return px >= tp1_px if side == "long" else px <= tp1_px


def place_breakeven_stop(client, store, cfg, st, size_abs, be, tick, trigger, act):
    """Place a plan-close BE stop for the remaining size FIRST, then cancel the old stop.
    Never uses close-position: Gate returns HTTP 400 / 1039 AUTO_USER_EXIST_POSITION_ORDER while the original
    close-position stop is still open."""
    side = st["side"]
    if not act:
        return {"contract": st["contract"], "action": "move_stop_to_breakeven", "dry_run": True,
                "stop": be, "old_stop_id": st["sl_id"], "trigger": trigger, "kind": "plan-close"}
    try:
        new_id = client.place_price_order(
            plan_close_stop(st["contract"], side, round_tick(be, tick), size_abs, cfg)).get("id")
    except Exception as e:
        store.event("be_stop_failed", st["contract"], error=str(e), trigger=trigger)
        return {"contract": st["contract"], "action": "breakeven_failed", "error": str(e),
                "note": "original stop kept", "trigger": trigger}
    cancel = "ok"
    if st["sl_id"] and str(st["sl_id"]) != str(new_id):
        try:
            client.cancel_price_order(st["sl_id"])
        except Exception as e:
            cancel = f"old stop cancel failed/absent: {e}"  # old stop further away; harmless if still there
    store.trade_state_update(st["id"], breakeven_done=1, be_stop_px=be, be_stop_id=new_id)
    store.event("breakeven_stop", st["contract"], stop=be, new_id=new_id, stop_kind="plan-close",
                old_id=st["sl_id"], cancel=cancel, trigger=trigger)
    store.trade_log(mode="live", status="breakeven_stop", contract=st["contract"], side=side, entry=st["entry"],
                    stop=be, sl_order_id=new_id, old_sl_order_id=st["sl_id"], remaining=size_abs, trigger=trigger)
    return {"contract": st["contract"], "action": "moved_stop_to_breakeven", "stop": be, "id": new_id,
            "kind": "plan-close", "old_stop_cancel": cancel, "trigger": trigger}


def manage_partial_tp(client, store, cfg, positions, act):
    """Move the stop to breakeven after TP1 fills, or after a single-contract position reaches 1R.
    Idempotent (breakeven_done flag). Places the new plan-close stop BEFORE cancelling the old one, so the position
    is never unprotected. Only rows in trade_state are touched (manual / pre-existing positions have none).
    Disabled entirely when execution.partial_tp.enabled is false."""
    actions = []
    ptp = ptp_cfg(cfg)
    if not ptp["enabled"]:
        return actions
    by_key = {(p["contract"], pos_side(p)): p for p in positions}
    for st in map(dict, store.trade_states_open()):
        key = (st["contract"], st["side"])
        p = by_key.get(key)
        if p is not None and float(p.get("open_time") or 0) > float(st["ts"]) + 120:
            p = None  # same contract/side was closed and reopened later: this state row's position is gone
        if p is None:
            if act:
                store.trade_state_update(st["id"], status="closed", note=(st["note"] or "") + " position_gone")
                store.trade_log(mode="live", status="position_closed", contract=st["contract"], side=st["side"],
                                entry=st["entry"], tp1_hit=bool(st["breakeven_done"] or "tp1_logged" in (st["note"] or "")))
            actions.append({"contract": st["contract"], "action": "partial_tp_state_closed", "dry_run": not act})
            continue
        if st["breakeven_done"]:
            continue
        size_abs = abs(int(p["size"]))
        side, entry = st["side"], float(st["entry"])
        ci = client.contract(st["contract"]) or {}
        tick = ci.get("order_price_round", "0.0001")
        mark, last = live_mark_and_last(client, p)
        # Stops trigger on mark (sl_price_type=1). Prefer mark for both the 1R trigger and the "beyond BE" guard;
        # fall back to last if mark is missing so we can still act, but never place a BE stop on the wrong side of mark.
        px = mark if mark is not None else last
        guard = mark if mark is not None else last
        be = breakeven_price(side, entry, ptp["be_buffer"], tick)
        trigger = None
        if int(st["tp1_size"] or 0) > 0:
            if not tp1_has_filled(st, size_abs):
                continue
            if "tp1_logged" not in (st["note"] or "") and act:
                store.trade_state_update(st["id"], note=(st["note"] or "") + " tp1_logged")
                store.event("tp1_filled", st["contract"], side=side, size=st["tp1_size"], px=st["tp1_px"])
                store.trade_log(mode="live", status="tp1_filled", contract=st["contract"], side=side,
                                size=-st["tp1_size"] if side == "long" else st["tp1_size"], exit_px=st["tp1_px"],
                                entry=entry, remaining=size_abs)
                st["note"] = (st["note"] or "") + " tp1_logged"
            trigger = "tp1_fill"
        else:
            tp1 = resolve_tp1_px(st, tick, ptp["tp1_r"], store=store if act else None)
            if not reached_1r(side, px, tp1):
                continue  # still before 1R: leave the original stop alone
            trigger = "single_1r"
        if not beyond_breakeven(side, guard, be):
            actions.append({"contract": st["contract"], "action": "breakeven_wait", "trigger": trigger,
                            "reason": f"{'mark' if mark is not None else 'last'} {guard} not beyond breakeven {be}; "
                                      f"keeping original stop, retry next run"})
            continue
        actions.append(place_breakeven_stop(client, store, cfg, st, size_abs, be, tick, trigger, act))
    return actions


def manage_positions(client, store, cfg, params, positions):
    """Exit on trend flip or max hold time; cancel orphan TP/SL orders."""
    actions = []
    hold_sec = params["max_hold_bars"] * INTERVAL_SEC[params["interval"]]
    held = {(p["contract"], pos_side(p)) for p in positions}
    for p in positions:
        side = pos_side(p)
        last = store.query("SELECT ts FROM orders WHERE contract=? AND side=? AND mode='live' AND status='open' "
                           "ORDER BY ts DESC LIMIT 1", (p["contract"], side))
        if not last and not cfg["execution"].get("manage_external_positions", False):
            actions.append({"contract": p["contract"], "action": "leave_external",
                            "reason": "position not opened by gatebot; strategy exits not applied"})
            continue
        tr = trend_now(client, p["contract"], params)
        if tr and ((side == "long" and tr == "down") or (side == "short" and tr == "up")):
            actions.append(close_position(client, store, cfg, p, f"trend flipped {tr}"))
        elif last and time.time() - last[0]["ts"] > hold_sec:
            actions.append(close_position(client, store, cfg, p, "max hold time"))
    try:
        for o in client.price_orders("open"):
            init = o["initial"]
            side = "long" if "long" in o.get("order_type", "") else "short"
            if (init["contract"], side) not in held and init.get("reduce_only"):
                if client.live:
                    client.cancel_price_order(o["id"])
                actions.append({"contract": init["contract"], "action": "cancel_orphan_trigger", "id": o["id"],
                                "dry_run": not client.live})
    except Exception as e:
        actions.append({"action": "orphan_cleanup_failed", "error": str(e)})
    return actions


def run_trade(client, store, cfg, params, live=False, equity_override=None, max_signals=None, latest=None, now=None):
    out = {"mode": "live" if live else "dry_run", "actions": [], "entries": []}
    positions = []
    if client.has_keys:
        acct = client.account()
        eq, avail, upnl = equity_of(acct)
        store.equity_snapshot(eq, avail, upnl)
        positions = [p for p in client.positions() if int(p.get("size") or 0) != 0]
    else:
        eq = 0.0
    if equity_override is not None and not live:
        out["equity_note"] = f"dry-run simulated equity {equity_override} (real {eq:.4f})"
        eq = float(equity_override)
    out["equity"] = eq
    ok, why = entry_gate(store, cfg, eq)
    out["gate"] = why
    out["actions"] = manage_partial_tp(client, store, cfg, positions, act=live) if client.has_keys else []
    out["actions"] += manage_positions(client, store, cfg, params, positions) if positions else []
    if live and client.has_keys:  # local state sync + closed-position postmortem webhook; never raises
        from . import postmortem
        out["lifecycle"] = postmortem.after_run(client, store, cfg, positions, live=True)
    if latest is not None and latest.get("params") == params:
        cands, sigs, skipped = latest["candidates"], latest["signals"], latest.get("watchlist_skipped", [])
    else:
        cands, skipped = scan(client, cfg)
        sigs = generate_signals(client, cands, params)
        for s in sigs:
            store.signal(s, params)
    out["candidates"], out["signals"], out["watchlist_skipped"] = cands, sigs, skipped
    now = time.time() if now is None else now
    vol_by = {c["contract"]: c.get("quote_vol_24h") for c in (cands or []) if c.get("contract")}
    def _bar_ts(s):
        raw = s.get("bar_ts")
        if isinstance(raw, (int, float)):
            return float(raw)
        raw = s.get("bar_time")
        if isinstance(raw, (int, float)):
            return float(raw)
        close = s.get("bar_close_ts")
        if close is not None:
            return float(close) - INTERVAL_SEC.get(s.get("interval") or params.get("interval", "1h"), 3600)
        return None
    def _last_of(s):
        try:
            tk = client.ticker(s["contract"])
            if tk and tk.get("last") is not None:
                return float(tk["last"])
        except Exception:
            pass
        return None
    def _skip(s, reason, last=None, rank=None, score=None):
        code = ranking_mod.reason_code(reason)
        store.record_decision(mode="live" if live else "dry", contract=s["contract"], side=s.get("side"),
                              reason=code, bar_ts=_bar_ts(s),
                              signal_price=s.get("signal_price", s.get("entry")), last_price=last,
                              rank=rank, score=score, ts=now)
        rec = {"contract": s["contract"], "status": "skipped", "reason": reason, "reason_code": code}
        if rank is not None:
            rec["rank"] = rank
        if score is not None:
            rec["score"] = score
        out["entries"].append(rec)
        return rec

    if not ok:
        for s in sigs:
            _skip(s, why, last=_last_of(s))
        return out
    net = getattr(client, "net", {}) or {}
    if live and net.get("require_proxy") and not (net.get("proxy") and client.proxy_reachable()):
        out["gate"] = "no entries: require_proxy=true and proxy missing/unreachable (fail closed)"
        store.event("proxy_unavailable", proxy=bool(net.get("proxy")))
        for s in sigs:
            _skip(s, out["gate"], last=_last_of(s))
        return out
    held = {p["contract"] for p in positions}
    used_margin = sum(float(p.get("margin") or 0) for p in positions)
    slots = cfg["risk"]["max_open_positions"] - len(positions)
    cap = slots if max_signals is None else min(slots, max_signals)
    blocked = blocklist.load()
    interval_sec = INTERVAL_SEC[params["interval"]]
    eligible = []  # (sig, last, plan) that passed sizing + pre_entry + not held / not already entered
    for s in sigs:
        last = _last_of(s)
        if s.get("quote_vol_24h") is None and s["contract"] in vol_by:
            s = {**s, "quote_vol_24h": vol_by[s["contract"]]}
        if s["contract"] in held:
            _skip(s, "already_held", last=last)
            continue
        tradable, tw = contract_tradable(client.contract(s["contract"]))
        if s["contract"] in blocked or not tradable:
            why_t = blocked.get(s["contract"], {}).get("reason") or tw
            _skip(s, f"not tradable: {why_t}", last=last)
            continue
        recent = store.query(
            "SELECT 1 FROM orders WHERE contract=? AND mode='live' AND status IN "
            "('open','closed','sl_failed_flattened','closed_liq_unsafe') AND ts>?",
            (s["contract"], now - interval_sec))
        if recent:  # one live entry per contract per signal bar (no re-entry after a quick stop-out)
            _skip(s, "entered this bar already", last=last)
            continue
        ci = client.contract(s["contract"])
        plan, reason = plan_entry(s, ci, eq, params, cfg, used_margin) if ci else (None, "not tradable: no contract info")
        if not plan:
            _skip(s, reason, last=last)
            continue
        # pre_entry (age / breakout / 0.5 ATR) runs inside execute_plan so skipped orders are stored the same way
        eligible.append((s, last, plan))

    rc = ranking_mod.ranking_cfg(cfg)
    btc_tr = ranking_mod.btc_trend(client, params, now=now) if (rc["enabled"] or eligible) else None
    ranked = ranking_mod.rank_signals(
        [s for s, _, _ in eligible], btc_tr=btc_tr,
        volumes={s["contract"]: s.get("quote_vol_24h", vol_by.get(s["contract"])) for s, _, _ in eligible},
        keys=rc["keys"], enabled=rc["enabled"] and cap >= 0)
    # map back to plans
    plan_of = {id(s): (s, last, plan) for s, last, plan in eligible}
    # rank_signals returns new list of sigs; identity may be same objects
    by_contract = {(s["contract"], s.get("side")): (s, last, plan) for s, last, plan in eligible}
    ranked_full = []
    for s, feat, rank in ranked:
        trip = plan_of.get(id(s)) or by_contract.get((s["contract"], s.get("side")))
        ranked_full.append((trip[0], trip[1], trip[2], feat, rank))
    out["btc_trend"] = btc_tr
    out["ranking"] = [{"contract": s["contract"], "side": s.get("side"), "rank": rank, "score": feat}
                      for s, last, plan, feat, rank in ranked_full]
    take_n = max(0, cap)
    n_entries = n_blocked_run = 0
    taken = 0
    leftovers = []
    if slots <= 0:
        for s, last, plan, feat, rank in ranked_full:
            _skip(s, "slots_full", last=last, rank=rank, score=feat)
        return out
    for s, last, plan, feat, rank in ranked_full:
        if taken >= take_n or n_blocked_run >= 3:
            leftovers.append((s, last, plan, feat, rank, "account_forbidden" if n_blocked_run >= 3 else None))
            continue
        # re-size with the latest used_margin after earlier fills
        ci = client.contract(s["contract"])
        plan, reason = plan_entry(s, ci, eq, params, cfg, used_margin) if ci else (None, "not tradable: no contract info")
        if not plan:
            _skip(s, reason, last=last, rank=rank, score=feat)
            continue
        res = execute_plan(client, store, cfg, plan, eq, live, now=now)
        res["plan"] = plan
        res["rank"] = rank
        res["score"] = feat
        if res.get("reason"):
            res["reason_code"] = ranking_mod.reason_code(res["reason"])
        out["entries"].append(res)
        if res["status"] in ("open", "dry_run"):  # rejected / blocked / unfilled don't consume a slot
            slots -= 1
            n_entries += 1
            taken += 1
            used_margin += plan["margin"]
        elif res["status"] == "blocked":
            n_blocked_run += 1
            store.record_decision(mode="live" if live else "dry", contract=s["contract"], side=s.get("side"),
                                  reason=ranking_mod.reason_code(res.get("reason") or "blocked"), bar_ts=_bar_ts(s),
                                  signal_price=s.get("signal_price", s.get("entry")), last_price=last,
                                  rank=rank, score=feat, ts=now)
        elif res["status"] == "skipped":
            # pre_entry raced (price moved); already stored as an order skip; record the decision too
            store.record_decision(mode="live" if live else "dry", contract=s["contract"], side=s.get("side"),
                                  reason=ranking_mod.reason_code(res.get("reason")), bar_ts=_bar_ts(s),
                                  signal_price=s.get("signal_price", s.get("entry")), last_price=last,
                                  rank=rank, score=feat, ts=now)
        # if skipped, try the next ranked signal for the same slot
    left_reason = "lost_on_ranking" if taken > 0 else "slots_full"
    if n_blocked_run >= 3:
        left_reason = "account_forbidden"
    for item in leftovers:
        s, last, plan, feat, rank, override = item
        _skip(s, override or left_reason, last=last, rank=rank, score=feat)
    # remaining ranked not in leftovers and not attempted only happen if we broke early — already handled
    return out
