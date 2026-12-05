"""BRI-6 pre-entry signal checks: breakout still valid, |last-signal| vs ATR, closed-bar freshness.
Run: venv/bin/python tests/test_pre_entry.py (offline)."""
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gatebot import blocklist, config, executor, halt, strategy
from gatebot.store import Store

tmp = tempfile.mkdtemp()
blocklist.BLOCK_PATH = os.path.join(tmp, "blocked.json")
halt.HALT_FILE = os.path.join(tmp, "HALT")
halt.read_halt.__globals__["HALT_FILE"] = halt.HALT_FILE
cfg = config.load_config()
params = config.load_params(cfg)
assert cfg["execution"]["max_signal_deviation_atr"] == 0.5
assert cfg["execution"]["signal_max_age_minutes"] == 60
cfg_15 = {**cfg, "execution": {**cfg["execution"], "signal_max_age_minutes": 15}}
# hard caps untouched
caps = cfg["caps"]
assert caps.max_leverage == 20 and caps.min_leverage == 10
assert caps.risk_min == 0.03 and caps.risk_max == 0.05
assert caps.daily_loss_limit_pct == 0.15 and caps.stop_vs_liq_safety == 0.8

SH = timezone(timedelta(hours=8))
BAR_OPEN = datetime(2026, 12, 2, 22, 0, tzinfo=SH).timestamp()   # 1796220000
BAR_CLOSE = datetime(2026, 12, 2, 23, 0, tzinfo=SH).timestamp()  # 1796223600
T_2305 = datetime(2026, 12, 2, 23, 5, tzinfo=SH).timestamp()
T_2337 = datetime(2026, 12, 2, 23, 37, tzinfo=SH).timestamp()    # live SENT entry
assert BAR_CLOSE - BAR_OPEN == 3600
assert strategy.INTERVAL_SEC["1h"] == 3600
assert executor.bar_close_ts({"bar_ts": BAR_OPEN, "interval": "1h"}) == BAR_CLOSE
assert executor.bar_close_ts({"bar_time": BAR_OPEN, "interval": "1h"}) == BAR_CLOSE
assert executor.bar_close_ts({"bar_close_ts": 42}) == 42

# SENT_USDT 2026-12-02: 22:00-23:00 1h close 0.02768 broke 20-bar high 0.02739; stop = close - 2*ATR
SENT = {
    "contract": "SENT_USDT", "side": "long", "entry": 0.02768, "signal_price": 0.02768,
    "stop": 0.026589, "tp": 0.030409, "atr": (0.02768 - 0.026589) / 2,
    "breakout_level": 0.02739, "bar_ts": BAR_OPEN, "bar_time": BAR_OPEN, "bar_close_ts": BAR_CLOSE,
    "interval": "1h",
    "reason": "close 0.02768 > 20-bar high 0.02739, EMA20>EMA50",
}
assert abs(SENT["atr"] - 0.0005455) < 1e-9
# reason-only fallback still finds the level (old signals_latest without breakout_level)
assert executor.breakout_level_of({"side": "long", "reason": SENT["reason"]}) == 0.02739

# ---- exact SENT case ----
# 23:05 (still inside the 15-min window), last already back under the breakout: failed_breakout
# (deviation is also > 0.5 ATR, but breakout is checked first after age)
ok, why, det = executor.pre_entry_check(SENT, 0.02688, cfg, now=T_2305)
assert not ok and why == "failed_breakout", (why, det)
assert det["last"] == 0.02688 and det["breakout_level"] == 0.02739

# 23:37 is 37 minutes after the close: under the 60-min (one bar) window this is still fresh.
# If last is still on the breakout it passes age; if last has slipped under the level it's failed_breakout.
ok, why, det = executor.pre_entry_check(SENT, 0.02768, cfg, now=T_2337)
assert ok and why == "ok", (why, det)
ok, why, det = executor.pre_entry_check(SENT, 0.02688, cfg, now=T_2337)
assert not ok and why == "failed_breakout", (why, det)
# the same 37-minute-old bar is stale when the window is set back to 15 minutes
ok, why, det = executor.pre_entry_check(SENT, 0.02768, cfg_15, now=T_2337)
assert not ok and why == "signal_stale_age" and abs(det["age_minutes"] - 37) < 1e-9, (why, det)
ok, why, _ = executor.pre_entry_check(SENT, 0.02688, cfg_15, now=T_2337)
assert not ok and why == "signal_stale_age"  # age is checked before price

# ---- deviation > 0.5*ATR, favourable and adverse (still on the breakout side, still fresh) ----
# long: signal 1.0, atr 0.02, 0.5*ATR = 0.01, breakout 0.98 so last can move ± without failing breakout first
DEV = {"side": "long", "entry": 1.0, "signal_price": 1.0, "atr": 0.02, "breakout_level": 0.98,
       "bar_close_ts": T_2305 - 60, "interval": "1h"}
ok, why, det = executor.pre_entry_check(DEV, 1.015, cfg, now=T_2305)  # favourable chase
assert not ok and why == "signal_stale_price" and abs(det["deviation_atr"] - 0.75) < 1e-12, (why, det)
ok, why, det = executor.pre_entry_check(DEV, 0.985, cfg, now=T_2305)  # adverse, still >= 0.98
assert not ok and why == "signal_stale_price" and abs(det["deviation_atr"] - 0.75) < 1e-12, (why, det)
# exactly 0.5 ATR is allowed; just inside the band passes
ok, why, _ = executor.pre_entry_check(DEV, 1.01, cfg, now=T_2305)
assert ok and why == "ok"
ok, why, _ = executor.pre_entry_check(DEV, 0.99, cfg, now=T_2305)
assert ok and why == "ok"

# ---- valid fresh breakout passes all 3 ----
ok, why, det = executor.pre_entry_check(
    {**SENT, "bar_close_ts": T_2305 - 120, "bar_ts": T_2305 - 120 - 3600}, 0.02770, cfg, now=T_2305)
assert ok and why == "ok" and det["last"] == 0.02770, (why, det)
# last exactly at the breakout level still counts as on the breakout side
# (SENT's close was 0.53 ATR above hh, so last=hh would also fail the deviation cap; use a tighter setup)
edge = {"side": "long", "entry": 1.0, "signal_price": 1.0, "atr": 0.02, "breakout_level": 1.0,
        "bar_close_ts": T_2305 - 120, "interval": "1h"}
ok, why, _ = executor.pre_entry_check(edge, 1.0, cfg, now=T_2305)
assert ok and why == "ok"
ok, why, _ = executor.pre_entry_check(edge, 0.999999, cfg, now=T_2305)
assert not ok and why == "failed_breakout"

# ---- short breakout equivalent ----
SHORT = {"side": "short", "entry": 1.0, "signal_price": 1.0, "atr": 0.02, "breakout_level": 1.02,  # 20-bar low
         "bar_close_ts": T_2305 - 60, "interval": "1h",
         "reason": "close 1.0 < 20-bar low 1.02, EMA20<EMA50"}
ok, why, _ = executor.pre_entry_check(SHORT, 0.995, cfg, now=T_2305)
assert ok and why == "ok"
ok, why, det = executor.pre_entry_check(SHORT, 1.025, cfg, now=T_2305)  # rallied back above ll
assert not ok and why == "failed_breakout" and det["breakout_level"] == 1.02
ok, why, det = executor.pre_entry_check(SHORT, 0.985, cfg, now=T_2305)  # favourable (deeper), 0.75 ATR
assert not ok and why == "signal_stale_price"
ok, why, det = executor.pre_entry_check(SHORT, 1.015, cfg, now=T_2305)  # adverse, still <= 1.02
assert not ok and why == "signal_stale_price"
# stale age for a short, last still on the right side (past one full bar)
ok, why, _ = executor.pre_entry_check(SHORT, 0.995, cfg, now=SHORT["bar_close_ts"] + 60 * 60)
assert not ok and why == "signal_stale_age"
ok, why, _ = executor.pre_entry_check(SHORT, 0.995, cfg_15, now=T_2305 + 20 * 60)
assert not ok and why == "signal_stale_age"
# reason fallback for a short
assert executor.breakout_level_of({"side": "short", "reason": SHORT["reason"]}) == 1.02

# 15-min window (legacy): exactly 15:00 is stale (>=); just inside still passes
ok, why, _ = executor.pre_entry_check(DEV, 1.0, cfg_15, now=DEV["bar_close_ts"] + 15 * 60 - 0.001)
assert ok and why == "ok"
ok, why, _ = executor.pre_entry_check(DEV, 1.0, cfg_15, now=DEV["bar_close_ts"] + 15 * 60)
assert not ok and why == "signal_stale_age"
# default 60-min window: still fresh at 47 minutes (a :47 retry); stale at the next bar close
ok, why, _ = executor.pre_entry_check(DEV, 1.0, cfg, now=DEV["bar_close_ts"] + 47 * 60)
assert ok and why == "ok"
ok, why, _ = executor.pre_entry_check(DEV, 1.0, cfg, now=DEV["bar_close_ts"] + 60 * 60)
assert not ok and why == "signal_stale_age"

# ---- signal_at / closed_candles expose the fields; t is bar OPEN ----
p = dict(params)
p["min_atr_pct"] = 0.0
p["max_chase_atr"] = 10.0
bars = []
t0 = 1_000_000
for i in range(80):
    px = 1.0 + i * 0.001
    bars.append({"t": t0 + i * 3600, "o": px, "h": px + 0.002, "l": px - 0.001, "c": px + 0.001, "v": 1})
bars[-1] = {**bars[-1], "h": bars[-1]["c"] + 0.01, "c": bars[-2]["h"] + 0.005}
# 10 min into the next (still open) bar: closed_candles must drop it
now = bars[-1]["t"] + 3600 + 600
closed = strategy.closed_candles(bars + [{"t": bars[-1]["t"] + 3600, "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}],
                                 "1h", now)
assert closed[-1]["t"] == bars[-1]["t"]
ind = strategy.indicators(closed, p)
sig = strategy.signal_at(ind, len(closed) - 1, p)
assert sig is not None and sig["side"] == "long", sig
assert "breakout_level" in sig and sig["signal_price"] == sig["entry"] == closed[-1]["c"]
assert sig["bar_ts"] == closed[-1]["t"] and sig["bar_close_ts"] == closed[-1]["t"] + 3600
assert sig["atr"] > 0

# ---- execute_plan / run_trade: skip does not fill, consume a slot, or mark the bar entered ----
CI = {"order_price_round": "0.0001", "quanto_multiplier": "1", "maintenance_rate": "0.005", "leverage_max": "50",
      "order_size_min": 1, "status": "trading", "in_delisting": False, "is_pre_market": False, "contract_type": ""}


class FakeGate:
    live, has_keys = True, True

    def __init__(self, last="0.02688"):
        self.orders, self.price, self.last = [], [], last
        self.cs = {"SENT_USDT": dict(CI, name="SENT_USDT"), "AAA_USDT": dict(CI, name="AAA_USDT"),
                   "BBB_USDT": dict(CI, name="BBB_USDT")}

    def account(self): return {"total": "1000", "available": "1000", "unrealised_pnl": "0"}
    def positions(self): return []
    def price_orders(self, *a, **k): return []
    def contracts(self): return self.cs
    def contract(self, n): return self.cs.get(n)
    def ticker(self, n): return {"last": self.last}
    def set_dual_leverage(self, c, l): return []
    def place_order(self, o):
        self.orders.append(o)
        return {"id": 1, "size": o["size"], "left": 0, "fill_price": self.last}
    def place_price_order(self, o):
        self.price.append(o)
        return {"id": 100 + len(self.price)}


def live_sig(c, side="long", last_px=1.0, now=None):
    now = now or time.time()
    entry = last_px
    if side == "long":
        s = {"contract": c, "side": "long", "entry": entry, "stop": entry * 0.97, "tp": entry * 1.075,
             "reason": "t", "tags": [], "signal_price": entry, "atr": entry * 0.015,
             "breakout_level": entry * 0.99, "bar_close_ts": now - 60, "bar_ts": now - 3660,
             "bar_time": now - 3660, "interval": "1h"}
    else:
        s = {"contract": c, "side": "short", "entry": entry, "stop": entry * 1.03, "tp": entry * 0.925,
             "reason": "t", "tags": [], "signal_price": entry, "atr": entry * 0.015,
             "breakout_level": entry * 1.01, "bar_close_ts": now - 60, "bar_ts": now - 3660,
             "bar_time": now - 3660, "interval": "1h"}
    return s


# SENT through execute_plan at 23:05 / 23:37, and dry-run too
store = Store(os.path.join(tmp, "e.db"))
plan, why = __import__("gatebot.risk", fromlist=["plan_entry"]).plan_entry(
    SENT, CI, 1000.0, params, cfg, 0.0)
assert plan, why
g = FakeGate(last="0.02688")
res = executor.execute_plan(g, store, cfg, plan, 1000.0, live=True, now=T_2305)
assert res["status"] == "skipped" and res["reason"] == "failed_breakout" and not g.orders, res
# 23:37 / last already under the breakout: failed_breakout (age no longer fires at 37 min)
res = executor.execute_plan(g, store, cfg, plan, 1000.0, live=False, now=T_2337)
assert res["status"] == "skipped" and res["reason"] == "failed_breakout" and not g.orders, res
res = executor.execute_plan(g, store, cfg, plan, 1000.0, live=False, now=BAR_CLOSE + 60 * 60)
assert res["status"] == "skipped" and res["reason"] == "signal_stale_age" and not g.orders, res

# run_trade: a failed_breakout skip does not consume --max-entries or mark the bar; a second signal can fill;
# a later retry of the skipped contract is allowed
now = time.time()
g = FakeGate(last="1.0")
# ticker is global on this fake: use 1.0, first signal is SENT-like long that failed breakout at last=1.0 < 1.05
s_fail = live_sig("SENT_USDT", last_px=1.0, now=now)
s_fail["breakout_level"] = 1.05  # last 1.0 is below
s_ok = live_sig("AAA_USDT", last_px=1.0, now=now)
store = Store(os.path.join(tmp, "r.db"))
out = executor.run_trade(g, store, cfg, params, live=True, max_signals=1, now=now,
                         latest={"params": params, "candidates": [], "signals": [s_fail, s_ok]})
st = {e["contract"]: e["status"] for e in out["entries"]}
assert st == {"SENT_USDT": "skipped", "AAA_USDT": "open"}, st
assert out["entries"][0]["reason"] == "failed_breakout"
assert len(g.orders) == 1 and g.orders[0]["contract"] == "AAA_USDT"
# SENT was logged as skipped, not as an entry for this bar — retry is allowed
g2 = FakeGate(last="1.06")  # now back above the breakout
s_fail2 = dict(s_fail)
store2 = Store(os.path.join(tmp, "r2.db"))
# reuse the first store so the skipped row is visible
out = executor.run_trade(g2, store, cfg, params, live=True, max_signals=1, now=now,
                         latest={"params": params, "candidates": [], "signals": [s_fail2]})
# SENT still not marked entered (status skipped isn't in the bar lock). last 1.06 >= 1.05, deviation
# |1.06-1.0|=0.06, atr=0.015, 0.5*atr=0.0075 -> stale price. Use a pass-through last.
g3 = FakeGate(last="1.051")
s_retry = live_sig("SENT_USDT", last_px=1.051, now=now)
s_retry["breakout_level"] = 1.05  # last still on the breakout side, deviation 0
out = executor.run_trade(g3, store, cfg, params, live=True, max_signals=1, now=now,
                         latest={"params": params, "candidates": [], "signals": [s_retry]})
assert out["entries"][0]["status"] == "open" and out["entries"][0]["contract"] == "SENT_USDT", out["entries"]
assert not any(r["status"] in ("open", "closed", "sl_failed_flattened", "closed_liq_unsafe")
               and r["contract"] == "SENT_USDT"
               for r in store.query("SELECT status,contract FROM orders WHERE mode='live' AND ts<?", (now,)))
# skipped rows exist but do not count as entered
sk = store.query("SELECT status,contract FROM orders WHERE contract='SENT_USDT' AND status='skipped'")
assert len(sk) >= 1

print("pre-entry signal checks passed")
