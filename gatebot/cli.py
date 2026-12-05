"""CLI: python -m gatebot <scan|trade|risk-check|report|decisions|tune|sources|watch|halt>"""
import argparse
import json
import os
import sys
import time

from .client import GateClient
from .config import SIGNALS_LATEST, SIGNAL_MAX_AGE_SEC, load_config, load_params, now_local
from .store import Store


def _dump(o):
    print(json.dumps(o, indent=2, ensure_ascii=False, default=str))


def _fmt_cands(cands):
    lines = [f"{'contract':<16}{'tags':<22}{'last':>14}{'24h%':>9}{'vol24h(M)':>11}{'trend':>7}{'signal':>8}"]
    for c in cands:
        lines.append(f"{c['contract']:<16}{','.join(c['tags']):<22}{c['last']:>14.6g}{c['change_24h_pct']:>9.2f}"
                     f"{c['quote_vol_24h'] / 1e6:>11.1f}{c.get('trend') or '-':>7}{c.get('signal') or '':>8}")
    return "\n".join(lines)


def cmd_scan(a, cfg, params, store):
    from .scanner import scan
    from .signals import generate_signals
    from .sources import refresh_all
    if a.refresh_sources:
        src = refresh_all(cfg)
        for k, v in src.items():
            if "error" in v:
                print(f"[source {k}] error: {v['error']}")
            elif k == "michill.ai":
                print(f"[source {k}] imported {[x['symbol'] for x in v['imported']]} (excluded {len(v['excluded'])})")
            else:
                print(f"[source {k}] {v['kind']}: {v['posts_in_window']} posts in window, tickers {v['tickers']}, "
                      f"imported {v['imported']}")
    client = GateClient(live=False)
    cands, skipped = scan(client, cfg)
    sigs = generate_signals(client, cands, params)
    for s in sigs:
        store.signal(s, params)
    payload = {"ts": time.time(), "time": now_local().isoformat(), "params": params, "candidates": cands,
               "signals": sigs, "watchlist_skipped": skipped}
    tmp = SIGNALS_LATEST + ".tmp"
    with open(tmp, "w") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False, default=str)
    os.replace(tmp, SIGNALS_LATEST)
    if a.json:
        return _dump(payload)
    print(f"scan @ {payload['time']}  ({len(cands)} candidates, {len(sigs)} signals) -> {SIGNALS_LATEST}")
    print(_fmt_cands(cands))
    if skipped:
        print("watchlist not tradable on Gate / too illiquid:", ", ".join(skipped))
    for s in sigs:
        print(f"SIGNAL {s['contract']} {s['side'].upper()} entry~{s['entry']:.6g} stop {s['stop']:.6g} "
              f"tp {s['tp']:.6g} | {s['reason']}")


def _load_signals(max_age, params=None, now=None):
    """Use signals_latest when it is recent *and* belongs to the latest closed bar.
    A file from the previous bar must not be reused after the next close (even if < 20 min old),
    so a mid-hour retry still sees the current bar, and a :02 run does not inherit yesterday's bar."""
    try:
        with open(SIGNALS_LATEST) as f:
            d = json.load(f)
    except (FileNotFoundError, ValueError):
        return None, "missing"
    now = time.time() if now is None else now
    age = now - d.get("ts", 0)
    if age > max_age:
        return None, f"stale ({age / 60:.1f} min old)"
    if params is not None:
        from .ranking import latest_covers_current_bar
        if not latest_covers_current_bar(d, params, now):
            return None, "wrong bar (file is from a previous closed bar); ignoring it and computing fresh signals"
    return d, f"{age / 60:.1f} min old"


def cmd_trade(a, cfg, params, store):
    from .executor import run_trade
    live = bool(a.live)
    client = GateClient(live=live)
    if live and not client.has_keys:
        sys.exit("live trading needs GATE_API_KEY/GATE_API_SECRET")
    latest, why = _load_signals(SIGNAL_MAX_AGE_SEC, params=params)
    if latest is None:
        print(f"[trade] signals_latest.json {why}; ignoring it and computing fresh signals")
    else:
        print(f"[trade] using signals_latest.json ({why})")
    out = run_trade(client, store, cfg, params, live=live, equity_override=a.equity, max_signals=a.max_entries,
                    latest=latest)
    if a.json:
        return _dump(out)
    print(f"mode={out['mode']} equity={out['equity']:.4f} gate: {out['gate']}")
    if out.get("equity_note"):
        print(out["equity_note"])
    print(f"{len(out['candidates'])} candidates, {len(out['signals'])} signals")
    for s in out["signals"]:
        print(f"  SIGNAL {s['contract']} {s['side']} entry~{s['entry']:.6g} stop {s['stop']:.6g} tp {s['tp']:.6g}")
    for x in out["actions"]:
        print("  MANAGE", json.dumps(x, default=str))
    for e in out["entries"]:
        p = e.get("plan")
        if p:
            print(f"  {e['status'].upper()} {p['contract']} {p['side']} size={p['size']} lev={p['leverage']}x "
                  f"entry~{p['entry']:.6g} SL {p['stop']:.6g} ({p['stop_pct']:.2%}) TP {p['tp']:.6g} "
                  f"risk={p['risk_usdt']:.4f}USDT ({p['risk_pct_equity']:.2%}) margin={p['margin']:.2f} "
                  f"notional={p['notional']:.2f}")
            if e["status"] == "dry_run" and a.show_payloads:
                _dump(e["payloads"])
        else:
            print(f"  {e['status'].upper()} {e['contract']}: {e.get('reason') or e.get('error')}")
        if e.get("status") == "blocked":
            print(f"  BLOCKED {e['contract']}: {e['reason']} -> data/blocked_contracts.json; continuing")


def cmd_risk(a, cfg, params, store):
    from .risk import risk_check
    client = GateClient(live=bool(a.act))
    if not client.has_keys:
        sys.exit("risk-check needs GATE_API_KEY/GATE_API_SECRET")
    r = risk_check(client, store, cfg, act=bool(a.act))
    if a.json:
        return _dump(r)
    print(f"equity={r['equity']:.4f} avail={r['available']:.4f} upnl={r['unrealised_pnl']:.4f} "
          f"start_of_day={r['start_of_day_equity']:.4f} day_loss={r['daily_loss_pct']:.2%} "
          f"halted={r['halted']} mode={r['position_mode']} margin_used={r['total_margin']:.4f}")
    print("HALT file:", r["halt_file"] or "none")
    for p in r["positions"]:
        ld = f"{p['liq_dist_pct']:.2%}" if p["liq_dist_pct"] is not None else "-"
        print(f"  {p['contract']} {p['side']} size={p['size']} lev={p['leverage']} entry={p['entry']} "
              f"mark={p['mark']} liq={p['liq']} liq_dist={ld} upnl={p['upnl']:.4f} stop={'yes' if p['has_stop'] else 'NO'}")
    for x in r["alerts"]:
        print("  ALERT", x)
    for x in r.get("notices") or []:
        print("  NOTICE", x)
    if r.get("lifecycle"):
        print("  LIFECYCLE", json.dumps(r["lifecycle"], default=str))
    for x in r["actions"]:
        print("  ACTION", json.dumps(x, default=str))
    if not r["alerts"]:
        print("OK: no alerts")
    sys.exit(2 if r["alerts"] else 0)


def cmd_report(a, cfg, params, store):
    from .reviewer import report
    if a.week and not a.from_:
        from datetime import timedelta
        d = now_local().date()
        a.from_, a.to = str(d - timedelta(days=d.weekday())), str(d)
    r = report(GateClient(live=False), store, cfg, a.from_, a.to)
    if a.json:
        return _dump(r)
    wr = f"{r['win_rate']:.1%}" if r["win_rate"] is not None else "n/a"
    se = f"{r['start_equity']:.4f}" if r["start_equity"] is not None else "n/a"
    ee = f"{r['end_equity']:.4f}" if r["end_equity"] is not None else "n/a"
    print(f"Report {r['period']}\n  realized PnL: {r['realized_pnl']:.4f} USDT  breakdown {r['pnl_breakdown']}\n"
          f"  trades: {r['trade_count']}  wins: {r['wins']}  win rate: {wr}\n"
          f"  equity start: {se}  end: {ee}  transfers: {r['transfers']:.4f}\n"
          f"  max drawdown: {r['max_drawdown']:.4f} USDT ({r['max_drawdown_pct']:.2%})\n"
          f"  signals logged: {r['signals_logged']}  local orders: {r['local_orders']}  halt days: {r['halt_days']}")
    if r.get("partial_tp"):
        pt = r["partial_tp"]
        print(f"  partial TP: tp1 filled {pt['tp1_filled']}  stops moved to breakeven {pt['breakeven_stop']}"
              f"  tp1 placement failures {pt['tp1_failed']}")
    for c, d in sorted(r["per_contract"].items(), key=lambda kv: kv[1]["pnl"]):
        print(f"    {c}: n={d['n']} pnl={d['pnl']:.4f} wins={d['wins']}")
    for e in r["errors"]:
        print("  API error:", e)


def cmd_decisions(a, cfg, params, store):
    """Summarize skip / non-entry reasons for the last N hours (Asia/Shanghai)."""
    from collections import Counter
    from datetime import timedelta
    from .ranking import reason_code
    hours = float(a.hours or 24)
    since = time.time() - hours * 3600
    rows = store.decisions_since(since)
    counts = Counter(r["reason"] for r in rows)
    start = now_local() - timedelta(hours=hours)
    out = {"from": start.isoformat(), "to": now_local().isoformat(), "hours": hours,
           "n": len(rows), "by_reason": dict(counts.most_common()), "rows": rows}
    if a.json:
        return _dump(out)
    print(f"signal decisions last {hours:g}h ({out['from']} -> {out['to']}, Asia/Shanghai): {len(rows)} unique skips")
    if not rows:
        print("  (none)")
        return
    width = max(len(k) for k in counts) if counts else 10
    for reason, n in counts.most_common():
        print(f"  {reason:<{width}}  {n}")
    print("  --- recent ---")
    for r in rows[-15:]:
        from datetime import datetime
        from .config import TZ
        ts = datetime.fromtimestamp(r["ts"], TZ).strftime("%Y-%m-%d %H:%M:%S")
        rank = f" rank={r['rank']}" if r.get("rank") is not None else ""
        print(f"  {ts}  {r['contract']:16s} {r.get('side') or '':5s}  {r['reason']}{rank}")


def cmd_tune(a, cfg, params, store):

    from .reviewer import tune
    r = tune(GateClient(live=False), store, cfg, params, dry_run=a.dry_run)
    if a.json:
        return _dump(r)
    cm, cand = r["current"]["metrics"], r["candidate"]
    f = lambda m: (f"n={m['n']} win={m['win_rate']:.1%} totalR={m['total_r']:.2f} avgR={m['avg_r']:.3f} "
                   f"PF={m['pf']:.2f} maxDD_R={m['max_dd_r']:.2f} score={m['score']:.2f}") if m and m["n"] else "no trades"
    print(f"tune @ {r['time']}  universe={r['universe']} contracts, window={r['window_days']}d")
    print("  current  :", f(cm))
    if r["current"]["prior_window"]:
        print("  current (prior window):", f(r["current"]["prior_window"]))
    print("  candidate:", f(cand["metrics"]) if cand else "none")
    for k, (o, n) in r["changes"].items():
        print(f"    {k}: {o} -> {n}")
    print("  result:", "ADOPTED -> data/params.json" if r["adopted"] else "kept current", "|", r["note"])


def cmd_sources(a, cfg, params, store):
    from .sources import refresh_all
    _dump(refresh_all(cfg))


def cmd_watch(a, cfg, params, store):
    from . import sources
    if a.action == "add":
        d = sources.add_manual(a.symbol, a.source or "manual", a.note or "", a.ttl_hours)
    elif a.action == "remove":
        d = sources.remove(a.symbol)
    else:
        d = sources._load()
    _dump(d)


def cmd_egress(a, cfg, params, store):
    """Read-only: egress IP/country through the configured proxy + one signed GET to Gate."""
    from .client import GateClient, GateError, redact
    c = GateClient(live=False)
    net = c.net
    print(f"proxy: {redact(net['proxy']) or 'none (direct)'}  require_proxy: {net['require_proxy']}  "
          f"source: {'env GATE_PROXY' if 'GATE_PROXY' in os.environ else 'config.yaml network.proxy'}")
    ok = True
    if net["proxy"]:
        r = c.proxy_reachable()
        print(f"proxy TCP {net['host']}:{net['port']}: {'reachable' if r else 'UNREACHABLE'}")
        ok &= r
    try:
        info = c.egress_info()
        print(f"egress IP: {info.get('ip')}  country: {info.get('country')}  region: {info.get('region')}  "
              f"city: {info.get('city')}  org: {info.get('org')}")
    except Exception as e:
        ok = False
        print(f"egress IP lookup failed: {type(e).__name__}: {str(e)[:200]}")
    if not c.has_keys:
        print("Gate auth: skipped (GATE_API_KEY/GATE_API_SECRET not set)")
        ok = False
    else:
        try:
            acct = c.account()
            print(f"Gate auth: OK (signed GET /futures/usdt/accounts) position_mode={acct.get('position_mode')} "
                  f"total={acct.get('total')}")
        except GateError as e:
            ok = False
            detail = e.body.get("label") if isinstance(e.body, dict) else ("network error" if e.status == 0 else "")
            print(f"Gate auth: FAILED HTTP {e.status} {detail}")
        except Exception as e:
            ok = False
            print(f"Gate auth: FAILED {type(e).__name__}: {str(e)[:200]}")
    sys.exit(0 if ok else 1)


def cmd_unblock_all(a, cfg, params, store):
    from . import blocklist
    d = blocklist._read()
    blocklist._write({})
    store.event("unblock_all", contracts=sorted(d))
    print(f"cleared {len(d)} blocked contract(s): {', '.join(sorted(d)) or '-'} -> data/blocked_contracts.json is empty")


def cmd_halt(a, cfg, params, store):
    from .halt import active_halt, clear_halt, write_halt
    if a.clear:
        print("cleared" if clear_halt() else "no HALT file")
    elif a.reason:
        _dump(write_halt(a.reason, "manual"))
    else:
        _dump(active_halt() or {"halt": None})


def main(argv=None):
    ap = argparse.ArgumentParser(prog="gatebot")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan"); s.add_argument("--json", action="store_true")
    s.add_argument("--refresh-sources", action="store_true", help="pull michill.ai etc into watchlist first")
    t = sub.add_parser("trade"); g = t.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true"); g.add_argument("--live", action="store_true")
    t.add_argument("--equity", type=float, help="dry-run only: simulate this equity (USDT)")
    t.add_argument("--max-entries", type=int); t.add_argument("--json", action="store_true")
    t.add_argument("--show-payloads", action="store_true")
    r = sub.add_parser("risk-check"); r.add_argument("--act", action="store_true",
                                                     help="actually reduce/close/attach stops (else report only)")
    r.add_argument("--json", action="store_true")
    rp = sub.add_parser("report"); rp.add_argument("--from", dest="from_", help="YYYY-MM-DD (default today)")
    dec = sub.add_parser("decisions", help="summarize why signals were not taken (last N hours)"); dec.add_argument("--hours", type=float, default=24); dec.add_argument("--json", action="store_true")
    rp.add_argument("--to", help="YYYY-MM-DD inclusive (default = --from)"); rp.add_argument("--json", action="store_true")
    rp.add_argument("--week", action="store_true", help="this week: Monday..today (Asia/Shanghai)")
    tu = sub.add_parser("tune"); tu.add_argument("--dry-run", action="store_true"); tu.add_argument("--json", action="store_true")
    sub.add_parser("sources")
    w = sub.add_parser("watch"); w.add_argument("action", choices=["add", "remove", "list"])
    w.add_argument("symbol", nargs="?"); w.add_argument("--source"); w.add_argument("--note")
    w.add_argument("--ttl-hours", type=float, default=72)
    sub.add_parser("egress-check", help="read-only: egress IP/country via configured proxy + signed Gate GET")
    sub.add_parser("unblock-all", help="clear data/blocked_contracts.json")
    h = sub.add_parser("halt"); h.add_argument("--reason"); h.add_argument("--clear", action="store_true")
    a = ap.parse_args(argv)
    cfg = load_config()
    params = load_params(cfg)
    store = Store()
    {"scan": cmd_scan, "trade": cmd_trade, "risk-check": cmd_risk, "report": cmd_report, "decisions": cmd_decisions,
     "tune": cmd_tune,
     "sources": cmd_sources, "watch": cmd_watch, "halt": cmd_halt, "egress-check": cmd_egress,
     "unblock-all": cmd_unblock_all}[a.cmd](a, cfg, params, store)


if __name__ == "__main__":
    main()
