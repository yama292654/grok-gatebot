"""Risk manager: hard caps enforced here. Every entry plan must pass check_plan()."""
import math
import os
from decimal import Decimal, ROUND_DOWN, ROUND_UP, ROUND_HALF_UP

from .config import today_local
from .halt import active_halt, write_halt


def round_tick(px, tick, mode="nearest"):
    t = Decimal(str(tick))
    q = {"down": ROUND_DOWN, "up": ROUND_UP, "nearest": ROUND_HALF_UP}[mode]
    v = (Decimal(str(px)) / t).quantize(Decimal(1), rounding=q) * t
    return format(v.normalize(), "f")


def equity_of(acct):
    total = float(acct.get("total") or 0)
    upnl = float(acct.get("unrealised_pnl") or 0)
    return total + upnl, float(acct.get("available") or 0), upnl


def day_state(store, equity):
    """Start-of-day equity anchored at first observation each Asia/Shanghai day."""
    day = today_local()
    st = store.get_day(day) or store.init_day(day, equity)
    if st["start_equity"] <= 0 and equity > 0:  # funded mid-day: re-anchor
        store.db.execute("UPDATE daily_state SET start_equity=? WHERE day=?", (equity, day)); store.db.commit()
        st = store.get_day(day)
    return st


def daily_loss_pct(st, equity):
    se = st["start_equity"]
    return 0.0 if se <= 0 else max(0.0, (se - equity) / se)


def entry_gate(store, cfg, equity):
    """Return (ok, reason). Checks halt flag, kill file, daily loss cap, min equity."""
    caps = cfg["caps"]
    h = active_halt()
    if h:
        return False, f"HALT: {h.get('reason')} ({h.get('timestamp')})"
    st = day_state(store, equity)
    if st["halted"]:
        return False, f"halted today: {st['halt_reason']}"
    dl = daily_loss_pct(st, equity)
    if dl >= caps.daily_loss_limit_pct:
        why = f"daily loss {dl:.2%} >= {caps.daily_loss_limit_pct:.0%} of start-of-day equity {st['start_equity']:.2f}"
        store.halt_day(st["day"], why)
        write_halt(why, "daily_loss")
        store.event("halt", reason="daily_loss", loss_pct=dl)
        return False, why
    if equity < cfg["risk"]["min_equity_usdt"]:
        return False, f"equity {equity:.2f} < min {cfg['risk']['min_equity_usdt']}"
    return True, f"ok (day loss {dl:.2%})"


def plan_entry(sig, contract_info, equity, params, cfg, used_margin=0.0):
    """Size a position from a signal under the hard caps. Returns (plan, reason)."""
    caps, rk = cfg["caps"], cfg["risk"]
    tick = contract_info["order_price_round"]
    mult = float(contract_info["quanto_multiplier"])
    mm = float(contract_info.get("maintenance_rate") or 0.005)
    lev_cap = min(caps.max_leverage, int(float(contract_info.get("leverage_max") or caps.max_leverage)))
    side, entry = sig["side"], sig["entry"]
    stop = float(round_tick(sig["stop"], tick, "down" if side == "long" else "up"))
    tp = float(round_tick(sig["tp"], tick, "nearest"))
    if side == "long" and not (stop < entry < tp) or side == "short" and not (tp < entry < stop):
        return None, "stop/tp on wrong side of entry"
    stop_d = abs(entry - stop)
    stop_pct = stop_d / entry
    # leverage: highest in [min_leverage, max_leverage] (and contract max) whose liquidation distance keeps the
    # stop inside stop_vs_liq_safety: stop_pct <= safety * (1/lev - mm). Leverage changes margin only, not risk.
    lev_liq = math.floor(1 / (stop_pct / caps.stop_vs_liq_safety + mm))
    lev = min(lev_cap, lev_liq)
    if lev_cap < caps.min_leverage:
        return None, f"skip: contract max leverage {lev_cap}x < min {caps.min_leverage}x"
    if lev < caps.min_leverage:
        max_stop = caps.stop_vs_liq_safety * (1 / caps.min_leverage - mm)
        return None, (f"skip (liquidation): stop {stop_pct:.2%} away needs <= {lev_liq}x for "
                      f"{caps.stop_vs_liq_safety:.0%} liq safety; at min {caps.min_leverage}x max stop is {max_stop:.2%}")
    if stop_pct > rk.get("max_stop_pct", 1):
        return None, f"stop {stop_pct:.2%} wider than max_stop_pct {rk['max_stop_pct']:.0%}"
    risk_pct = caps.clamp_risk(params["risk_pct"])
    per_contract = stop_d * mult                      # USDT lost per contract if the stop fills
    min_risk, max_risk = equity * caps.risk_min, equity * caps.risk_max
    size_min = int(contract_info.get("order_size_min") or 1)
    size = math.floor(equity * risk_pct / per_contract)
    if size * per_contract < min_risk:                # rounding left risk under risk_min (3%): step up whole contracts
        size = math.ceil(min_risk / per_contract - 1e-9)
    size = max(size, size_min)
    if size * per_contract > max_risk * (1 + 1e-9):
        return None, (f"skip: smallest size meeting {caps.risk_min:.0%} risk ({size} contracts) risks "
                      f"{size * per_contract:.4f} USDT = {size * per_contract / equity:.2%} > {caps.risk_max:.0%} "
                      f"(1 contract = {per_contract / equity:.2%} of equity)")
    lev_max = lev
    margin_budget = min(equity * rk["max_margin_per_trade_pct"], equity * rk["max_total_margin_pct"] - used_margin)
    if margin_budget <= 0:
        return None, "skip: no margin budget left"
    notional = size * mult * entry
    if notional / lev_max > margin_budget:
        fit = math.floor(margin_budget * lev_max / (mult * entry))
        if fit * per_contract < min_risk or fit < size_min:
            return None, (f"skip: margin cap ({margin_budget:.2f} USDT at max {lev_max}x) allows {fit} contracts = "
                          f"{fit * per_contract / equity:.2%} risk < {caps.risk_min:.0%}")
        size = fit
        notional = size * mult * entry
    plan = {"contract": sig["contract"], "side": side, "size": size if side == "long" else -size,
            "leverage": lev, "entry": entry, "stop": stop, "tp": tp, "stop_pct": stop_pct,
            "risk_usdt": size * mult * stop_d, "risk_pct_equity": size * mult * stop_d / equity,
            "notional": notional, "margin": notional / lev, "est_liq_dist": 1 / lev - mm,
            "tick": tick, "rr": float(params["rr"]) if params.get("rr") else None}
    for k in ("breakout_level", "atr", "bar_ts", "bar_time", "bar_close_ts", "signal_price", "interval", "reason"):
        if sig.get(k) is not None:
            plan[k] = sig[k]
    plan.setdefault("interval", params.get("interval", "1h"))
    plan.setdefault("signal_price", entry)
    ok, why = check_plan(plan, equity, cfg)
    return (plan, "ok") if ok else (None, why)


def check_plan(plan, equity, cfg):
    """Final hard-cap assertion. Executor refuses anything failing this."""
    caps = cfg["caps"]
    if plan.get("stop") in (None, 0):
        return False, "missing stop loss"
    if not (caps.min_leverage <= plan["leverage"] <= caps.max_leverage):
        return False, f"leverage {plan['leverage']} outside {caps.min_leverage}..{caps.max_leverage}"
    if plan["risk_usdt"] > equity * caps.risk_max * (1 + 1e-9):
        return False, f"risk {plan['risk_usdt']:.4f} > {caps.risk_max:.0%} of equity"
    if plan["risk_usdt"] < equity * caps.risk_min * (1 - 1e-9):
        return False, f"risk {plan['risk_usdt']:.4f} < {caps.risk_min:.0%} of equity"
    if plan["stop_pct"] > caps.stop_vs_liq_safety * plan["est_liq_dist"]:
        return False, "stop beyond safe liquidation distance"
    if plan["side"] == "long" and plan["stop"] >= plan["entry"] or plan["side"] == "short" and plan["stop"] <= plan["entry"]:
        return False, "stop on wrong side"
    return True, "ok"


def pos_side(p):
    mode = p.get("mode", "")
    if mode == "dual_long": return "long"
    if mode == "dual_short": return "short"
    return "long" if int(p["size"]) > 0 else "short"


def risk_check(client, store, cfg, act=False):
    """Inspect account; return findings and (if act) reduce/close/attach-stop actions."""
    from . import executor
    caps, rk = cfg["caps"], cfg["risk"]
    acct = client.account()
    eq, avail, upnl = equity_of(acct)
    store.equity_snapshot(eq, avail, upnl)
    st = day_state(store, eq)
    dl = daily_loss_pct(st, eq)
    report = {"equity": eq, "available": avail, "unrealised_pnl": upnl, "start_of_day_equity": st["start_equity"],
              "daily_loss_pct": dl, "halted": bool(st["halted"]), "position_mode": acct.get("position_mode"),
              "positions": [], "alerts": [], "notices": [], "actions": []}
    active_halt()  # auto-clears yesterday's daily-loss halt
    if dl >= caps.daily_loss_limit_pct:
        why = f"daily loss {dl:.2%} >= {caps.daily_loss_limit_pct:.0%} of start-of-day equity {st['start_equity']:.2f}"
        if not st["halted"]:
            store.halt_day(st["day"], why)
        write_halt(why, "daily_loss")
        report["halted"] = True
        report["alerts"].append(f"DAILY LOSS {why}: new entries halted (HALT written)")
    report["halt_file"] = active_halt()
    positions = [p for p in client.positions() if int(p.get("size") or 0) != 0]
    if act:  # breakeven move after TP1 (idempotent; also run by trade --live)
        report["actions"] += executor.manage_partial_tp(client, store, cfg, positions, act=True)
    sl_orders = client.price_orders("open") if positions else []
    total_margin = 0.0
    total_margin_all = sum(float(p.get("margin") or 0) for p in positions)
    for p in positions:
        side = pos_side(p)
        mark, liq = float(p["mark_price"]), float(p.get("liq_price") or 0)
        lev = int(float(p.get("leverage") or 0))
        margin = float(p.get("margin") or 0)
        total_margin += margin
        liq_dist = abs(mark - liq) / mark if liq > 0 else None
        has_sl = any(executor.is_stop_order(o, p["contract"], side) for o in sl_orders)
        prot = executor.stop_protection(p, sl_orders, float(rk.get("liq_stop_gap_pct", 0.005)))
        info = {"contract": p["contract"], "side": side, "size": int(p["size"]), "leverage": lev,
                "entry": float(p["entry_price"]), "mark": mark, "liq": liq, "liq_dist_pct": liq_dist,
                "upnl": float(p.get("unrealised_pnl") or 0), "has_stop": has_sl, "stop": prot["stop_px"],
                "stop_vs_liq": prot["status"], "stop_liq_gap_pct": prot.get("stop_liq_gap_pct")}
        report["positions"].append(info)
        if lev > caps.max_leverage or lev == 0:
            report["alerts"].append(f"{p['contract']} leverage {lev or 'cross'} violates cap {caps.max_leverage}x")
            if act: report["actions"].append(executor.reduce_position(client, store, cfg, p, rk["reduce_fraction"]))
        if not has_sl:
            report["alerts"].append(f"{p['contract']} {side} has NO stop loss")
            if act: report["actions"].append(executor.attach_emergency_stop(client, store, cfg, p))
        # Isolated margin: reducing size does not move liq, so liq_warn never chops the position. What matters is
        # whether the stop fires safely before liquidation; only fix (margin / tighter stop / one close) if not.
        if has_sl and prot["status"] in ("too_close_to_liq", "beyond_liq"):
            report["alerts"].append(f"{p['contract']} stop {prot['stop_px']} does not protect: {prot['status']} "
                                    f"(liq {liq})")
            if act:
                report["actions"].append(executor.remediate_liq(client, store, cfg, p, prot, eq, avail, total_margin_all))
        elif liq_dist is not None and liq_dist < rk["liq_warn_pct"]:
            if has_sl:
                report["notices"].append(f"{p['contract']} {liq_dist:.2%} from liquidation; stop {prot['stop_px']} "
                                         f"triggers {prot.get('stop_liq_gap_pct', 0):.2%} before liq (no action)")
            else:
                report["alerts"].append(f"{p['contract']} only {liq_dist:.2%} from liquidation (no stop)")
    report["total_margin"] = total_margin
    if eq > 0 and total_margin / eq > rk["max_total_margin_pct"]:
        report["alerts"].append(f"margin usage {total_margin / eq:.0%} > {rk['max_total_margin_pct']:.0%}")
    if report["halted"] and rk.get("flatten_on_daily_limit") and act:
        for p in positions:
            report["actions"].append(executor.close_position(client, store, cfg, p, "daily_limit_flatten"))
    if act:  # local state sync (closed positions) + closed-position postmortem webhook; never raises
        from . import postmortem
        report["lifecycle"] = postmortem.after_run(client, store, cfg, positions, live=True)
    store.event("risk_check", alerts=report["alerts"], equity=eq, daily_loss=dl, act=act)
    return report
