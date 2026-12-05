"""BRI-8: ranking, same-hour retry window, skip-decision log + dedupe, no double entry.
Run: venv/bin/python tests/test_bri8_entry.py (offline)."""
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gatebot import blocklist, config, executor, halt, ranking, strategy
from gatebot.store import Store

tmp = tempfile.mkdtemp()
blocklist.BLOCK_PATH = os.path.join(tmp, "blocked.json")
halt.HALT_FILE = os.path.join(tmp, "HALT")
halt.read_halt.__globals__["HALT_FILE"] = halt.HALT_FILE
cfg = config.load_config()
params = config.load_params(cfg)
# hard caps / risk limits untouched
caps = cfg["caps"]
assert caps.max_leverage == 20 and caps.min_leverage == 10
assert caps.risk_min == 0.03 and caps.risk_max == 0.05
assert caps.daily_loss_limit_pct == 0.15 and caps.stop_vs_liq_safety == 0.8
assert cfg["risk"]["max_open_positions"] == 5
assert cfg["execution"]["max_signal_deviation_atr"] == 0.5
assert cfg["execution"]["signal_max_age_minutes"] == 60
assert cfg["execution"]["ranking"]["enabled"] is True
assert ranking.signal_max_age_minutes(cfg, "1h") == 60
assert ranking.signal_max_age_minutes({"execution": {"signal_max_age_minutes": "interval"}}, "1h") == 60

# ---- rank_signals order: BTC aligned, then tighter stop, then higher volume ----
keys = ranking.ranking_cfg(cfg)["keys"]
sigs = [
    {"contract": "WIDE_USDT", "side": "short", "entry": 100, "stop": 108, "quote_vol_24h": 9e9},   # 8%, aligned, huge vol
    {"contract": "THIN_USDT", "side": "short", "entry": 100, "stop": 104, "quote_vol_24h": 1e6},   # 4%, aligned, thin
    {"contract": "FAT_USDT", "side": "short", "entry": 100, "stop": 104, "quote_vol_24h": 5e9},    # 4%, aligned, fat
    {"contract": "LONG_USDT", "side": "long", "entry": 100, "stop": 96, "quote_vol_24h": 9e9},     # 4%, NOT aligned
]
ranked = ranking.rank_signals(sigs, btc_tr="down", keys=keys, enabled=True)
order = [s["contract"] for s, _, _ in ranked]
assert order == ["FAT_USDT", "THIN_USDT", "WIDE_USDT", "LONG_USDT"], order
# same stop: higher volume wins (FAT > THIN); WIDE is wider so after the 4% shorts; long is against BTC
assert [r for _, _, r in ranked] == [1, 2, 3, 4]
# disabled: input order preserved, ranks still 1..n
plain = ranking.rank_signals(sigs, btc_tr="down", keys=keys, enabled=False)
assert [s["contract"] for s, _, _ in plain] == [s["contract"] for s in sigs]

# reason codes
assert ranking.reason_code("skip (liquidation): stop 8.31% away needs <= 8x") == "stop_too_wide_liq_safety"
assert ranking.reason_code("skip: smallest size meeting 3% risk (1 contracts) risks 2.47") == "min_size_risk_cap"
assert ranking.reason_code("skip: contract max leverage 5x < min 10x") == "contract_max_leverage_lt_10x"
assert ranking.reason_code("skip: no margin budget left") == "margin_cap"
assert ranking.reason_code("entered this bar already") == "entered_this_bar"
assert ranking.reason_code("failed_breakout") == "failed_breakout"

# signals_latest must not carry the previous bar past the next close
SH = timezone(timedelta(hours=8))
bar_open = datetime(2026, 12, 5, 18, 0, tzinfo=SH).timestamp()
bar_close = bar_open + 3600  # 19:00
latest = {"ts": bar_close + 10 * 60, "params": params,
          "signals": [{"contract": "INJ_USDT", "bar_ts": bar_open, "bar_close_ts": bar_close}]}
assert ranking.latest_covers_current_bar(latest, params, now=bar_close + 47 * 60)  # 19:47, still this bar
assert not ranking.latest_covers_current_bar(latest, params, now=bar_close + 60 * 60)  # 20:00, next bar
assert not ranking.latest_covers_current_bar(latest, params, now=bar_close + 62 * 60)

# ---- Fake exchange + run_trade integration ----
CI = {"order_price_round": "0.0001", "quanto_multiplier": "1", "maintenance_rate": "0.005", "leverage_max": "50",
      "order_size_min": 1, "status": "trading", "in_delisting": False, "is_pre_market": False, "contract_type": ""}


def rising_candles(n=80, start=1.0, step=0.01, t0=1_000_000):
    out = []
    for i in range(n):
        px = start + i * step
        out.append({"t": t0 + i * 3600, "o": px, "h": px + 0.005, "l": px - 0.002, "c": px + 0.004, "v": 1})
    return out


class FakeGate:
    live, has_keys = True, True

    def __init__(self, last="1.0"):
        self.orders, self.price, self.last, self.pos = [], [], last, []
        self.cs = {}
        self.btc_candles = rising_candles()  # EMA20 > EMA50 -> uptrend

    def account(self): return {"total": "1000", "available": "1000", "unrealised_pnl": "0"}
    def positions(self): return self.pos
    def price_orders(self, *a, **k): return []
    def contracts(self): return self.cs
    def contract(self, n):
        return self.cs.setdefault(n, dict(CI, name=n))
    def ticker(self, n): return {"last": self.last, "volume_24h_quote": "1000000"}
    def candles(self, contract, interval="1h", limit=200):
        if contract == "BTC_USDT":
            return list(self.btc_candles)
        raise RuntimeError("no candles")
    def set_dual_leverage(self, c, l): return []
    def place_order(self, o):
        self.orders.append(o)
        return {"id": len(self.orders), "size": o["size"], "left": 0, "fill_price": self.last}
    def place_price_order(self, o):
        self.price.append(o)
        return {"id": 100 + len(self.price)}


def sig(contract, side="long", entry=1.0, stop_pct=0.03, vol=1e7, now=None, age_min=10):
    now = now if now is not None else time.time()
    close = now - age_min * 60
    stop = entry * (1 - stop_pct) if side == "long" else entry * (1 + stop_pct)
    tp = entry * (1 + 2.5 * stop_pct) if side == "long" else entry * (1 - 2.5 * stop_pct)
    level = entry * (0.99 if side == "long" else 1.01)
    return {"contract": contract, "side": side, "entry": entry, "stop": stop, "tp": tp,
            "signal_price": entry, "atr": entry * stop_pct / 2, "breakout_level": level,
            "bar_close_ts": close, "bar_ts": close - 3600, "bar_time": close - 3600,
            "interval": "1h", "quote_vol_24h": vol, "reason": "t", "tags": []}


def latest_of(*signals, now=None):
    return {"params": params, "candidates": [
        {"contract": s["contract"], "quote_vol_24h": s.get("quote_vol_24h"), "tags": []} for s in signals
    ], "signals": list(signals)}


# ranking in run_trade: 1 slot, four plan-ok signals; BTC is up so the aligned LONG with tight stop + high vol wins
g = FakeGate(last="1.0")
now = time.time()
s_long_fat = sig("AAA_USDT", "long", stop_pct=0.03, vol=8e9, now=now)     # aligned, tight, fat
s_long_thin = sig("BBB_USDT", "long", stop_pct=0.03, vol=1e6, now=now)    # aligned, tight, thin
s_long_wide = sig("CCC_USDT", "long", stop_pct=0.06, vol=9e9, now=now)    # aligned, wider
s_short = sig("DDD_USDT", "short", stop_pct=0.03, vol=9e9, now=now)       # against BTC
store = Store(os.path.join(tmp, "rank.db"))
out = executor.run_trade(g, store, cfg, params, live=True, max_signals=1, now=now,
                         latest=latest_of(s_short, s_long_wide, s_long_thin, s_long_fat, now=now))
opened = [e for e in out["entries"] if e["status"] == "open"]
assert len(opened) == 1 and opened[0]["contract"] == "AAA_USDT", [e["contract"] + e["status"] for e in out["entries"]]
assert out["btc_trend"] == "up"
# the other three are lost_on_ranking (there was a free slot, they lost the sort)
lost = {e["contract"]: e for e in out["entries"] if e.get("reason_code") == "lost_on_ranking"}
assert set(lost) == {"BBB_USDT", "CCC_USDT", "DDD_USDT"}
# ranks logged (AAA is rank 1)
assert opened[0]["rank"] == 1
assert lost["BBB_USDT"]["rank"] == 2  # same stop, lower volume

# ranking disabled: scan order, first plan-ok in the list is taken (s_short first)
cfg_off = {**cfg, "execution": {**cfg["execution"], "ranking": {**cfg["execution"]["ranking"], "enabled": False}}}
g = FakeGate(last="1.0")
store = Store(os.path.join(tmp, "rankoff.db"))
out = executor.run_trade(g, store, cfg_off, params, live=True, max_signals=1, now=now,
                         latest=latest_of(s_short, s_long_fat, now=now))
opened = [e for e in out["entries"] if e["status"] == "open"]
assert len(opened) == 1 and opened[0]["contract"] == "DDD_USDT", opened

# ---- same-hour retry: slots full at :05, a slot frees at :47, valid same-bar signal enters ----
bar_close = now - 47 * 60  # we are at :47 relative to the close
s_wait = sig("EEE_USDT", "long", stop_pct=0.03, vol=5e9, now=now, age_min=47)
s_wait["bar_close_ts"] = bar_close
s_wait["bar_ts"] = bar_close - 3600
def held_n(n, margin="10"):
    names = ["XRP_USDT", "BTC_USDT", "WLFI_USDT", "ETH_USDT", "SOL_USDT"]
    return [{"contract": names[i], "size": -5, "margin": str(margin), "mode": "dual_short",
             "mark_price": "1", "entry_price": "1", "leverage": "10"} for i in range(n)]


held = held_n(5)  # 5/5 slots
g = FakeGate(last="1.0")
g.pos = list(held)  # 5/5 slots
store = Store(os.path.join(tmp, "retry.db"))
t_05 = bar_close + 5 * 60
s_at_05 = dict(s_wait)
s_at_05["bar_close_ts"] = bar_close
s_at_05["bar_ts"] = bar_close - 3600
out = executor.run_trade(g, store, cfg, params, live=True, now=t_05,
                         latest=latest_of(s_at_05, now=t_05))
assert not g.orders
assert any(e.get("reason_code") == "slots_full" and e["contract"] == "EEE_USDT" for e in out["entries"]), out["entries"]
n_dec = len(store.decisions_since(0))
# slot frees at :47 (one position closed); same bar, still inside the 60-min window
g.pos = held[:4]
out = executor.run_trade(g, store, cfg, params, live=True, now=bar_close + 47 * 60,
                         latest=latest_of(s_at_05, now=bar_close + 47 * 60))
assert len(g.orders) == 1 and g.orders[0]["contract"] == "EEE_USDT", g.orders
assert any(e["status"] == "open" and e["contract"] == "EEE_USDT" for e in out["entries"])

# nothing enters after the next bar close
g2 = FakeGate(last="1.0")
g2.pos = held[:4]  # a free slot, but the bar is over
store2 = Store(os.path.join(tmp, "retry_late.db"))
out = executor.run_trade(g2, store2, cfg, params, live=True, now=bar_close + 60 * 60,
                         latest=latest_of(s_at_05, now=bar_close + 60 * 60))
assert not g2.orders
assert any(e.get("reason_code") == "signal_stale_age" and e["contract"] == "EEE_USDT" for e in out["entries"]), out["entries"]

# ---- dedupe: the same signal/bar/reason is stored once, even if the routine runs again ----
g = FakeGate(last="1.0")
g.pos = list(held)
store = Store(os.path.join(tmp, "dedupe.db"))
s = sig("FFF_USDT", "long", now=now, age_min=10)
executor.run_trade(g, store, cfg, params, live=True, now=now, latest=latest_of(s, now=now))
executor.run_trade(g, store, cfg, params, live=True, now=now + 15 * 60, latest=latest_of(s, now=now))
rows = store.query("SELECT * FROM signal_decisions WHERE contract='FFF_USDT'")
assert len(rows) == 1 and rows[0]["reason"] == "slots_full", rows
# a *different* reason on a later run is a new row (slot frees but price left the breakout)
g.pos = held[:4]
s_fail = dict(s)
s_fail["breakout_level"] = 1.05  # last 1.0 is under
executor.run_trade(g, store, cfg, params, live=True, now=now + 20 * 60, latest=latest_of(s_fail, now=now))
rows = store.query("SELECT reason FROM signal_decisions WHERE contract='FFF_USDT' ORDER BY id")
assert [r["reason"] for r in rows] == ["slots_full", "failed_breakout"], rows

# ---- no double entry on the same bar ----
g = FakeGate(last="1.0")
store = Store(os.path.join(tmp, "once.db"))
s = sig("GGG_USDT", "long", now=now, age_min=10)
out = executor.run_trade(g, store, cfg, params, live=True, now=now, latest=latest_of(s, now=now))
assert sum(1 for e in out["entries"] if e["status"] == "open") == 1
n_orders = len(g.orders)
out = executor.run_trade(g, store, cfg, params, live=True, now=now + 10 * 60, latest=latest_of(s, now=now))
assert len(g.orders) == n_orders  # no second order
assert any(e.get("reason_code") == "entered_this_bar" for e in out["entries"]), out["entries"]

# ---- HALT is logged as day_loss_halt (and does not place) ----
halt.write_halt("daily loss test", "daily_loss")
g = FakeGate(last="1.0")
store = Store(os.path.join(tmp, "halt.db"))
s = sig("HHH_USDT", "long", now=now, age_min=10)
out = executor.run_trade(g, store, cfg, params, live=True, now=now, latest=latest_of(s, now=now))
assert not g.orders
assert any(e.get("reason_code") == "day_loss_halt" for e in out["entries"])
halt.clear_halt()

# ---- already_held is logged, not silently dropped ----
g = FakeGate(last="1.0")
g.pos = [{"contract": "GGG_USDT", "size": 2, "margin": "10", "mode": "dual_long", "mark_price": "1",
          "entry_price": "1", "leverage": "10"}]
store = Store(os.path.join(tmp, "held.db"))
s = sig("GGG_USDT", "long", now=now, age_min=10)
out = executor.run_trade(g, store, cfg, params, live=True, now=now, latest=latest_of(s, now=now))
assert not g.orders
assert any(e.get("reason_code") == "already_held" for e in out["entries"])

# failed_breakout / stale_price still apply inside the 60-min window
g = FakeGate(last="0.98")  # under a long breakout of 0.99
store = Store(os.path.join(tmp, "fb.db"))
s = sig("III_USDT", "long", now=now, age_min=20)
out = executor.run_trade(g, store, cfg, params, live=True, now=now, latest=latest_of(s, now=now))
assert not g.orders
assert any(e.get("reason_code") == "failed_breakout" for e in out["entries"])


# ---- five slots (BRI-9): 6 plan-ok signals, none held → 5 entries, 1 lost_on_ranking ----
g = FakeGate(last="1.0")
store = Store(os.path.join(tmp, "five_slots.db"))
now = time.time()
sigs6 = [sig(f"S{i}_USDT", "long", stop_pct=0.03, vol=(6 - i) * 1e9, now=now) for i in range(6)]
out = executor.run_trade(g, store, cfg, params, live=True, now=now, latest=latest_of(*sigs6, now=now))
opened = [e for e in out["entries"] if e["status"] == "open"]
assert len(opened) == 5, opened
assert [e["contract"] for e in opened] == [f"S{i}_USDT" for i in range(5)], [e["contract"] for e in opened]
lost = [e for e in out["entries"] if e.get("reason_code") == "lost_on_ranking"]
assert len(lost) == 1 and lost[0]["contract"] == "S5_USDT", lost
assert all(e.get("rank") == i + 1 for i, e in enumerate(opened))
# 5 already held → a sixth signal is slots_full, no order
g = FakeGate(last="1.0")
g.pos = held_n(5)
store = Store(os.path.join(tmp, "five_full.db"))
s6 = sig("S6_USDT", "long", now=now, age_min=10)
out = executor.run_trade(g, store, cfg, params, live=True, now=now, latest=latest_of(s6, now=now))
assert not g.orders
assert any(e.get("reason_code") == "slots_full" and e["contract"] == "S6_USDT" for e in out["entries"]), out["entries"]
# 4 held + 2 plan-ok → one enters, one leftover
g = FakeGate(last="1.0")
g.pos = held_n(4)
store = Store(os.path.join(tmp, "five_one_free.db"))
a = sig("NEW1_USDT", "long", stop_pct=0.03, vol=9e9, now=now)
b = sig("NEW2_USDT", "long", stop_pct=0.03, vol=1e6, now=now)
out = executor.run_trade(g, store, cfg, params, live=True, now=now, latest=latest_of(a, b, now=now))
opened = [e for e in out["entries"] if e["status"] == "open"]
assert len(opened) == 1 and opened[0]["contract"] == "NEW1_USDT", opened
assert any(e.get("reason_code") == "lost_on_ranking" and e["contract"] == "NEW2_USDT" for e in out["entries"])

print("BRI-8 entry tests passed")
