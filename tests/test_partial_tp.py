"""Partial take-profit: split sizes, TP1/breakeven prices, live order placement, breakeven-move idempotency,
backtest + report merging. Run: venv/bin/python tests/test_partial_tp.py (offline, fake Gate, temp store)."""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gatebot import blocklist, config, executor, halt, reviewer, strategy
from gatebot.client import GateError
from gatebot.store import Store

tmp = tempfile.mkdtemp()
blocklist.BLOCK_PATH = os.path.join(tmp, "blocked.json")
halt.HALT_FILE = os.path.join(tmp, "HALT")  # never read/write the real data/HALT
halt.read_halt.__globals__["HALT_FILE"] = halt.HALT_FILE
cfg = config.load_config()
params = config.load_params(cfg)
assert cfg["execution"]["partial_tp"] == {"enabled": True, "tp1_r": 1.0, "tp1_fraction": 0.5,
                                          "breakeven_buffer_pct": 0.1}

# ---- split sizes ----
sp = executor.split_sizes
assert sp(1) == (0, 1)            # size 1: single TP
assert sp(2) == (1, 1)
assert sp(3) == (1, 2)            # floor(size/2) for TP1, remainder to TP2
assert sp(14) == (7, 7) and sp(15) == (7, 8) and sp(-13) == (6, 7)
assert sp(3, size_min=2) == (0, 3)  # a part below contract min size -> single TP
assert sp(4, size_min=2) == (2, 2)

# ---- prices ----
assert executor.tp1_price("long", 100.0, 97.0, 1.0, "0.01") == 103.0
assert executor.tp1_price("short", 100.0, 103.0, 1.0, "0.01") == 97.0
assert executor.tp1_price("long", 1.0, 0.9701, 1.0, "0.001") == 1.03   # rounded away from entry (never < 1R)
assert executor.tp1_price("short", 1.0, 1.0299, 1.0, "0.001") == 0.97
assert executor.breakeven_price("long", 100.0, 0.001, "0.01") == 100.1
assert executor.breakeven_price("short", 100.0, 0.001, "0.01") == 99.9
assert executor.breakeven_price("long", 0.12345, 0.001, "0.0001") == 0.1236   # up for long
assert executor.breakeven_price("short", 0.12345, 0.001, "0.0001") == 0.1233  # down for short
assert executor.tp1_price("short", 0.118, 0.1258, 1.0, "0.0001") == 0.1102   # float noise must not drop a tick
assert executor.tp1_price("long", 0.1, 0.09, 1.0, "0.0001") == 0.11
st = {"filled": 14, "tp1_size": 7}
assert not executor.tp1_has_filled(st, 14) and executor.tp1_has_filled(st, 7) and executor.tp1_has_filled(st, 5)
assert not executor.tp1_has_filled(st, 0)


CI = {"order_price_round": "0.0001", "quanto_multiplier": "1", "maintenance_rate": "0.005", "leverage_max": "50",
      "order_size_min": 1, "status": "trading", "in_delisting": False, "is_pre_market": False, "contract_type": ""}


class FakeGate:
    live, has_keys = True, True

    def __init__(self, fill=None):
        self.orders, self.price, self.cancelled, self.pos, self.last = [], [], [], [], 1.0
        self.fill = fill
        self.reject_close_position_stop = False
        self.cs = {n: dict(CI, name=n) for n in ("AAA_USDT", "BBB_USDT")}

    def account(self): return {"total": "1000", "available": "1000", "unrealised_pnl": "0"}
    def positions(self): return self.pos
    def price_orders(self, *a, **k): return []
    def contracts(self): return self.cs
    def contract(self, n): return self.cs.get(n)
    def ticker(self, n): return {"last": str(self.last)}
    def set_dual_leverage(self, c, l): return []
    def cancel_price_order(self, i): self.cancelled.append(i)

    def place_order(self, o):
        self.orders.append(o)
        sz = self.fill if self.fill is not None else o["size"]
        return {"id": 900 + len(self.orders), "size": sz, "left": 0, "fill_price": "1.0"}

    def place_price_order(self, o):
        if self.reject_close_position_stop and o["order_type"].startswith("close-"):
            raise GateError(400, {"label": "DUPLICATE", "message": "position stop exists"})
        self.price.append(o)
        return {"id": 100 + len(self.price)}


def run(g, store, sigs):
    latest = {"params": params, "candidates": [], "signals": sigs}
    return executor.run_trade(g, store, cfg, params, live=True, max_signals=1, latest=latest)



def _fresh(s, now=None):
    """Attach pre-entry metadata so a synthetic signal passes the 3 BRI-6 checks at `now` (last == entry)."""
    import time as _t
    now = now if now is not None else _t.time()
    s = dict(s)
    s.setdefault("signal_price", s["entry"])
    s.setdefault("atr", abs(s["entry"] - s["stop"]) / 2.0)
    s.setdefault("breakout_level", s["entry"] * (0.99 if s["side"] == "long" else 1.01))
    s.setdefault("bar_close_ts", now - 60)
    s.setdefault("bar_ts", s["bar_close_ts"] - 3600)
    s.setdefault("bar_time", s["bar_ts"])
    s.setdefault("interval", "1h")
    return s

def sig(c, side="long"):
    if side == "long":
        return _fresh({"contract": c, "side": "long", "entry": 1.0, "stop": 0.97, "tp": 1.075, "reason": "t", "tags": []})
    return _fresh({"contract": c, "side": "short", "entry": 1.0, "stop": 1.03, "tp": 0.925, "reason": "t", "tags": []})


# ---- live entry, long: SL (full close-position) + TP1 half + TP2 remainder ----
g = FakeGate()
store = Store(os.path.join(tmp, "a.db"))
out = run(g, store, [sig("AAA_USDT")])
assert out["entries"], out["gate"]
e = out["entries"][0]
assert e["status"] == "open", e
n = abs(g.orders[0]["size"])
assert n >= 2 and e["tp1_size"] == n // 2 and e["tp2_size"] == n - n // 2, (n, e)
sl, tp1, tp2 = g.price
assert sl["order_type"] == "close-long-position" and sl["initial"]["auto_size"] == "close_long"
assert sl["trigger"]["rule"] == 2 and float(sl["trigger"]["price"]) == 0.97
assert tp1["order_type"] == tp2["order_type"] == "plan-close-long-position"
assert tp1["initial"]["size"] == -(n // 2) and tp2["initial"]["size"] == -(n - n // 2)
assert tp1["initial"]["reduce_only"] and tp2["initial"]["reduce_only"]
assert float(tp1["trigger"]["price"]) == 1.03 and tp1["trigger"]["rule"] == 1  # entry + 1R
assert float(tp2["trigger"]["price"]) == 1.075
rows = store.trade_states_open()
assert len(rows) == 1 and rows[0]["tp1_id"] == "102" and rows[0]["tp2_id"] == "103" and rows[0]["sl_id"] == "101"
rec = [json.loads(l) for l in open(os.path.join(tmp, "trades.jsonl"))][-1]
assert rec["partial_tp"]["tp1_size"] == n // 2

# no TP1 fill yet -> nothing happens
g.pos = [{"contract": "AAA_USDT", "size": n, "mark_price": "1.01"}]
acts = executor.manage_partial_tp(g, store, cfg, g.pos, act=True)
assert not acts and len(g.price) == 3 and not g.cancelled
# TP1 filled but price already back below breakeven -> keep original stop, retry later
g.pos = [{"contract": "AAA_USDT", "size": n - n // 2, "mark_price": "1.0"}]
g.last = 1.0005
acts = executor.manage_partial_tp(g, store, cfg, g.pos, act=True)
assert acts[0]["action"] == "breakeven_wait" and len(g.price) == 3 and not g.cancelled
# dry-run (trade --dry-run) only reports
g.last = 1.02
g.pos[0]["mark_price"] = "1.02"
acts = executor.manage_partial_tp(g, store, cfg, g.pos, act=False)
assert acts[0]["action"] == "move_stop_to_breakeven" and acts[0]["dry_run"] and len(g.price) == 3
# live: plan-close BE stop placed BEFORE cancelling the old close-position stop (no close-position attempt)
n_price = len(g.price)
acts = executor.manage_partial_tp(g, store, cfg, g.pos, act=True)
assert acts[0]["action"] == "moved_stop_to_breakeven" and acts[0]["kind"] == "plan-close" and acts[0]["trigger"] == "tp1_fill", acts
assert len(g.price) == n_price + 1  # exactly one new trigger order
be = g.price[-1]
assert be["order_type"] == "plan-close-long-position" and be["initial"]["size"] == -(n - n // 2)
assert float(be["trigger"]["price"]) == 1.001 and be["trigger"]["rule"] == 2
assert not be["order_type"].startswith("close-") or be["order_type"].startswith("plan-close")
assert g.cancelled == ["101"]
# idempotent: second / third run does nothing
for _ in range(2):
    assert executor.manage_partial_tp(g, store, cfg, g.pos, act=True) == []
assert len(g.price) == 4 and g.cancelled == ["101"]
assert store.query("SELECT COUNT(*) n FROM events WHERE kind='tp1_filled'")[0]["n"] == 1
assert store.query("SELECT COUNT(*) n FROM events WHERE kind='breakeven_stop'")[0]["n"] == 1
lines = [json.loads(l)["status"] for l in open(os.path.join(tmp, "trades.jsonl"))]
assert lines.count("tp1_filled") == 1 and lines.count("breakeven_stop") == 1
# position closed later -> state closed, logged once
g.pos = []
executor.manage_partial_tp(g, store, cfg, [], act=True)
assert not store.trade_states_open()
assert executor.manage_partial_tp(g, store, cfg, [], act=True) == []

# ---- short entry: BE stop is plan-close directly (no close-position attempt) ----
g = FakeGate()
store = Store(os.path.join(tmp, "b.db"))
out = run(g, store, [sig("BBB_USDT", "short")])
n = abs(g.orders[0]["size"])
sl, tp1, tp2 = g.price
assert sl["order_type"] == "close-short-position" and sl["trigger"]["rule"] == 1
assert tp1["initial"]["size"] == n // 2 and tp2["initial"]["size"] == n - n // 2
assert float(tp1["trigger"]["price"]) == 0.97 and tp1["trigger"]["rule"] == 2
rem = n - n // 2
g.pos = [{"contract": "BBB_USDT", "size": -rem, "mark_price": "0.98"}]
g.last = 0.98
n_price = len(g.price)
acts = executor.manage_partial_tp(g, store, cfg, g.pos, act=True)
assert acts[0]["kind"] == "plan-close" and acts[0]["trigger"] == "tp1_fill", acts
assert len(g.price) == n_price + 1
assert not any(o["order_type"].startswith("close-") and not o["order_type"].startswith("plan-close")
               for o in g.price[3:])  # no extra close-position stop
be = g.price[-1]
assert be["order_type"] == "plan-close-short-position"
assert be["initial"]["size"] == rem and float(be["trigger"]["price"]) == 0.999 and be["trigger"]["rule"] == 1
assert g.cancelled == ["101"]

# ---- both stop types rejected -> old stop is kept, retried next run ----
g = FakeGate()
store = Store(os.path.join(tmp, "c.db"))
run(g, store, [sig("AAA_USDT")])
n = abs(g.orders[0]["size"])
g.pos = [{"contract": "AAA_USDT", "size": n - n // 2, "mark_price": "1.02"}]
g.last = 1.02
g.place_price_order = lambda o: (_ for _ in ()).throw(GateError(500, {"label": "SERVER_ERROR"}))
acts = executor.manage_partial_tp(g, store, cfg, g.pos, act=True)
assert acts[0]["action"] == "breakeven_failed" and not g.cancelled
assert store.trade_states_open()[0]["breakeven_done"] == 0

# ---- size 1 fill: single TP, trade_state still stores the 1R level; no BE move before price reaches it ----
g = FakeGate(fill=1)
store = Store(os.path.join(tmp, "d.db"))
run(g, store, [sig("AAA_USDT")])
assert len(g.price) == 2 and g.price[1]["initial"]["size"] == -1
st1 = store.trade_states_open()  # every live entry gets trade_state (tp1_size 0 = single TP)
assert len(st1) == 1 and st1[0]["tp1_size"] == 0 and st1[0]["filled"] == 1
assert st1[0]["tp1_px"] == 1.03  # fill 1.0 + 1R (stop 0.97)
g.pos = [{"contract": "AAA_USDT", "size": 1, "mark_price": "1.01", "open_time": 0}]  # past entry, not yet 1R
g.last = 1.01
assert executor.manage_partial_tp(g, store, cfg, g.pos, act=True) == [] and len(g.price) == 2 and not g.cancelled

# ---- positions without state (manual / pre-existing) are never touched ----
g = FakeGate()
store = Store(os.path.join(tmp, "e.db"))
g.pos = [{"contract": "BTC_USDT", "size": 4, "mark_price": "90000"}]
assert executor.manage_partial_tp(g, store, cfg, g.pos, act=True) == [] and not g.price and not g.cancelled

# ---- dry-run payloads show the split ----
g = FakeGate()
g.live = False
store = Store(os.path.join(tmp, "f.db"))
latest = {"params": params, "candidates": [], "signals": [sig("AAA_USDT")]}
out = executor.run_trade(g, store, cfg, params, live=False, max_signals=1, latest=latest)
e = out["entries"][0]
assert e["status"] == "dry_run" and "take_profit_1" in e["payloads"] and not g.orders and not g.price

# ---- backtest partial sim ----
def bar(t, o, h, l, c): return {"t": t, "o": o, "h": h, "l": l, "c": c, "v": 1}
pt = {"tp1_r": 1.0, "fraction": 0.5, "be_buffer": 0.0}
p = {"rr": 2.5, "max_hold_bars": 50}
cs = [bar(0, 100, 100, 100, 100), bar(1, 100, 100, 100, 100), bar(2, 100, 111, 100, 110), bar(3, 110, 110, 99, 100)]
r, j = strategy._sim_partial(cs, 0, len(cs), "long", 100.0, 10.0, 90.0, 125.0, p, pt, 0.0, 0.0)
assert abs(r - 0.5) < 1e-9 and j == 3  # +1R on half, breakeven on the rest
cs = [bar(0, 100, 100, 100, 100), bar(1, 100, 100, 100, 100), bar(2, 100, 100, 89, 90)]
r, _ = strategy._sim_partial(cs, 0, len(cs), "long", 100.0, 10.0, 90.0, 125.0, p, pt, 0.0, 0.0)
assert abs(r + 1.0) < 1e-9
cs = [bar(0, 100, 100, 100, 100), bar(1, 100, 100, 100, 100), bar(2, 100, 111, 100, 110), bar(3, 110, 126, 105, 120)]
r, _ = strategy._sim_partial(cs, 0, len(cs), "long", 100.0, 10.0, 90.0, 125.0, p, pt, 0.0, 0.0)
assert abs(r - 1.75) < 1e-9

# ---- report: partial close records of one position count as one trade ----
m = reviewer.merge_partial_closes([
    {"contract": "A", "side": "long", "first_open_time": 1, "time": 5, "pnl": "1.0"},
    {"contract": "A", "side": "long", "first_open_time": 1, "time": 9, "pnl": "-0.2"},
    {"contract": "B", "side": "short", "first_open_time": 2, "time": 6, "pnl": "-1"}])
assert len(m) == 2 and abs(float(m[0]["pnl"]) - 0.8) < 1e-9 and m[0]["partials"] == 2
# ---- TP2 / single TP re-anchored on the actual fill (BTC_USDT 2026-12-01 04:42 case) ----
plan = {"side": "short", "entry": 58074.8, "stop": 59218.3, "tp": 55216.3, "tick": "0.1", "rr": 2.5}
assert executor.fill_target_tp(plan, 58159.4) == 55512.1          # 58159.4 - 2.5*1058.9 = 55512.15 -> away from entry
assert executor.fill_target_tp({**plan, "rr": None}, 58159.4) == 55512.3  # legacy plan: rr derived from rounded signal tp (2.4998)
assert executor.fill_target_tp(plan, 59300.0) == 55216.3          # filled through the stop: signal TP kept
lplan = {"side": "long", "entry": 1.0, "stop": 0.97, "tp": 1.075, "tick": "0.0001", "rr": 2.5}
assert executor.fill_target_tp(lplan, 1.01) == 1.11               # 1.01 + 2.5*0.04


class SlipGate(FakeGate):
    def place_order(self, o):
        self.orders.append(o)
        return {"id": 1, "size": self.fill if self.fill is not None else o["size"], "left": 0, "fill_price": "1.006"}


g = SlipGate()
store = Store(os.path.join(tmp, "g.db"))
out = run(g, store, [sig("AAA_USDT")])
sl, tp1, tp2 = g.price
# BRI-4: stop re-anchored on the fill at the planned 0.03 distance; TP1/TP2 from fill and that stop
assert float(sl["trigger"]["price"]) == 0.976                      # 1.006 - 0.03
assert float(tp1["trigger"]["price"]) == 1.036                     # 1.006 + 1*0.03
assert float(tp2["trigger"]["price"]) == 1.081                     # 1.006 + 2.5*0.03 (not the signal's 1.075)
st0 = store.trade_states_open()[0]
assert st0["tp2_px"] == 1.081 and st0["entry"] == 1.006 and st0["stop_px"] == 0.976
rec = [json.loads(l) for l in open(os.path.join(tmp, "trades.jsonl"))][-1]
assert rec["tp"] == 1.081 and rec["entry"] == 1.006 and rec["stop"] == 0.976
g = SlipGate(fill=1)                                               # single-TP fallback uses the same fill-based TP
store = Store(os.path.join(tmp, "h.db"))
run(g, store, [sig("AAA_USDT")])
assert len(g.price) == 2 and float(g.price[1]["trigger"]["price"]) == 1.081 and g.price[1]["initial"]["size"] == -1

print("partial take-profit tests passed")
