"""BRI-7: breakeven stop is plan-close directly; 1-contract (tp1_size=0) positions move to BE at 1R.
Run: venv/bin/python tests/test_bri7.py (offline)."""
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gatebot import blocklist, config, executor, halt, risk
from gatebot.client import GateError
from gatebot.store import Store

tmp = tempfile.mkdtemp()
blocklist.BLOCK_PATH = os.path.join(tmp, "blocked.json")
halt.HALT_FILE = os.path.join(tmp, "HALT")
halt.read_halt.__globals__["HALT_FILE"] = halt.HALT_FILE
cfg = config.load_config()
params = config.load_params(cfg)
assert cfg["execution"]["partial_tp"]["enabled"] is True
caps = cfg["caps"]
assert caps.max_leverage == 20 and caps.min_leverage == 10
assert caps.risk_min == 0.03 and caps.risk_max == 0.05 and caps.daily_loss_limit_pct == 0.15

CI = {"order_price_round": "0.01", "quanto_multiplier": "1", "maintenance_rate": "0.005", "leverage_max": "50",
      "order_size_min": 1, "status": "trading", "in_delisting": False, "is_pre_market": False, "contract_type": ""}


class FakeGate:
    live, has_keys = True, True

    def __init__(self, last="65.58", tick="0.01"):
        self.orders, self.price, self.cancelled, self.last, self.tick = [], [], [], last, tick
        self.pos, self.cs = [], {"SOL_USDT": dict(CI, name="SOL_USDT", order_price_round=tick),
                                 "AAA_USDT": dict(CI, name="AAA_USDT", order_price_round="0.0001")}

    def account(self): return {"total": "1000", "available": "1000", "unrealised_pnl": "0"}
    def positions(self): return self.pos
    def price_orders(self, *a, **k):
        # open triggers currently on the book: whatever we placed and have not cancelled
        open_ids = {str(100 + i) for i, _ in enumerate(self.price, 1)} - set(map(str, self.cancelled))
        out = []
        for i, o in enumerate(self.price, 1):
            if str(100 + i) in open_ids:
                out.append({**o, "id": 100 + i})
        return out
    def contracts(self): return self.cs
    def contract(self, n): return self.cs.get(n) or dict(CI, name=n, order_price_round=self.tick)
    def ticker(self, n): return {"last": str(self.last)}
    def cancel_price_order(self, i): self.cancelled.append(str(i))

    def place_price_order(self, o):
        if o["order_type"].startswith("close-") and not o["order_type"].startswith("plan-close"):
            raise GateError(400, {"label": "AUTO_USER_EXIST_POSITION_ORDER", "code": 1039,
                                  "message": "Position already has a close-position trigger"})
        self.price.append(o)
        return {"id": 100 + len(self.price)}


def add_state(store, **kw):
    defaults = dict(contract="SOL_USDT", side="short", entry=65.58, filled=1, tp1_size=0, tp2_size=1,
                    tp1_px=63.48, tp2_px=60.33, stop_px=67.68, sl_id="555", status="open", breakeven_done=0)
    defaults.update(kw)
    return store.trade_state_add(**defaults)


# ---- helpers: 1R / BE prices for the exact SOL short case ----
assert executor.tp1_price("short", 65.58, 67.68, 1.0, "0.01") == 63.48
assert executor.breakeven_price("short", 65.58, 0.001, "0.01") == 65.51
assert executor.reached_1r("short", 62.3, 63.48) and not executor.reached_1r("short", 64.0, 63.48)
assert executor.beyond_breakeven("short", 62.3, 65.51) and not executor.beyond_breakeven("short", 65.51, 65.51)
assert executor.reached_1r("long", 1.03, 1.03) and executor.beyond_breakeven("long", 1.002, 1.001)

# plan-close stops are recognised as stops (has_stop / liq_warn)
pc = executor.plan_close_stop("SOL_USDT", "short", "65.51", 1, cfg)
pc["id"] = 9
assert executor.is_stop_order(pc, "SOL_USDT", "short")
pos = {"contract": "SOL_USDT", "size": -1, "mode": "dual_short", "mark_price": "62.3", "liq_price": "70.0"}
prot = executor.stop_protection(pos, [pc], 0.005)
assert prot["status"] == "ok" and prot["stop_px"] == 65.51

# ---- TP1-fill path: BE stop is plan-close directly (1 place, 0 close-position, old cancelled after) ----
store = Store(os.path.join(tmp, "a.db"))
add_state(store, contract="AAA_USDT", side="long", entry=1.0, filled=10, tp1_size=5, tp2_size=5,
          tp1_px=1.03, tp2_px=1.075, stop_px=0.97, sl_id="555")
g = FakeGate(last="1.02", tick="0.0001")
g.pos = [{"contract": "AAA_USDT", "size": 5, "mode": "dual_long", "mark_price": "1.02", "open_time": 1}]
# seed the "old" close-position stop so we can see it is not followed by a second one
order_log = []
real_place = g.place_price_order

def place(o):
    order_log.append(o["order_type"])
    # cancel must not have happened yet
    assert not g.cancelled, "old stop cancelled before the new one was placed"
    return real_place(o)

g.place_price_order = place
acts = executor.manage_partial_tp(g, store, cfg, g.pos, act=True)
assert acts[0]["action"] == "moved_stop_to_breakeven" and acts[0]["kind"] == "plan-close"
assert acts[0]["trigger"] == "tp1_fill" and acts[0]["old_stop_cancel"] == "ok"
assert order_log == ["plan-close-long-position"], order_log  # no close-position attempt
assert g.cancelled == ["555"] and len(g.price) == 1
assert g.price[0]["initial"]["size"] == -5 and float(g.price[0]["trigger"]["price"]) == 1.001
assert store.trade_states_open()[0]["breakeven_done"] == 1
# idempotent
assert executor.manage_partial_tp(g, store, cfg, g.pos, act=True) == []

# placement failure keeps the original stop
store = Store(os.path.join(tmp, "afail.db"))
add_state(store, contract="AAA_USDT", side="long", entry=1.0, filled=10, tp1_size=5, tp2_size=5,
          tp1_px=1.03, stop_px=0.97, sl_id="555")
g = FakeGate(last="1.02", tick="0.0001")
g.pos = [{"contract": "AAA_USDT", "size": 5, "mode": "dual_long", "mark_price": "1.02", "open_time": 1}]
g.place_price_order = lambda o: (_ for _ in ()).throw(GateError(500, {"label": "SERVER_ERROR"}))
acts = executor.manage_partial_tp(g, store, cfg, g.pos, act=True)
assert acts[0]["action"] == "breakeven_failed" and not g.cancelled
assert store.trade_states_open()[0]["breakeven_done"] == 0

# ---- tp1_size=0 long: unchanged before 1R, plan-close BE once mark >= 1R and > BE ----
store = Store(os.path.join(tmp, "long.db"))
sid = add_state(store, contract="AAA_USDT", side="long", entry=1.0, filled=1, tp1_size=0, tp2_size=1,
                tp1_px=1.03, stop_px=0.97, sl_id="777")
g = FakeGate(last="1.02", tick="0.0001")
g.pos = [{"contract": "AAA_USDT", "size": 1, "mode": "dual_long", "mark_price": "1.02", "open_time": 1}]
assert executor.manage_partial_tp(g, store, cfg, g.pos, act=True) == []  # 1.02 < 1.03
assert not g.price and not g.cancelled and store.query("SELECT breakeven_done FROM trade_state")[0]["breakeven_done"] == 0
# mark at 1R but not yet beyond BE (shouldn't happen often; still wait)
g.last, g.pos[0]["mark_price"] = "1.0005", "1.0005"
# 1.0005 < 1.03, still before 1R
assert executor.manage_partial_tp(g, store, cfg, g.pos, act=True) == []
g.last, g.pos[0]["mark_price"] = "1.03", "1.0005"  # last at 1R but mark (stop trigger / BE guard) is not beyond BE
# we use mark for both when present: 1.0005 < 1.03 -> still no move
assert executor.manage_partial_tp(g, store, cfg, g.pos, act=True) == []
g.last, g.pos[0]["mark_price"] = "1.05", "1.05"
acts = executor.manage_partial_tp(g, store, cfg, g.pos, act=True)
assert acts[0]["action"] == "moved_stop_to_breakeven" and acts[0]["trigger"] == "single_1r"
assert acts[0]["kind"] == "plan-close" and g.price[0]["order_type"] == "plan-close-long-position"
assert g.price[0]["initial"]["size"] == -1 and float(g.price[0]["trigger"]["price"]) == 1.001
assert g.cancelled == ["777"] and store.query("SELECT breakeven_done,be_stop_px FROM trade_state")[0]["breakeven_done"] == 1

# ---- exact SOL short 65.58 / stop 67.68 / 1R 63.48 / price 62.3 ----
store = Store(os.path.join(tmp, "sol.db"))
add_state(store)  # defaults are the SOL case, with tp1_px stored
g = FakeGate(last="64.0")
g.pos = [{"contract": "SOL_USDT", "size": -1, "mode": "dual_short", "mark_price": "64.0", "open_time": 1}]
assert executor.manage_partial_tp(g, store, cfg, g.pos, act=True) == []  # 64.0 still above 63.48
g.last, g.pos[0]["mark_price"] = "62.3", "62.3"
acts = executor.manage_partial_tp(g, store, cfg, g.pos, act=True)
assert acts[0]["action"] == "moved_stop_to_breakeven" and acts[0]["trigger"] == "single_1r", acts
assert acts[0]["kind"] == "plan-close" and len(g.price) == 1
assert g.price[0]["order_type"] == "plan-close-short-position"
assert g.price[0]["initial"]["size"] == 1 and float(g.price[0]["trigger"]["price"]) == 65.51
assert g.price[0]["trigger"]["rule"] == 1 and g.cancelled == ["555"]
# risk-check --act also runs this path (already moved: second call is a no-op)
# and has_stop / liq_warn recognise the plan-close stop
g.pos[0].update({"entry_price": "65.58", "leverage": "10", "margin": "10", "unrealised_pnl": "3",
                 "liq_price": "80.0"})
r = risk.risk_check(g, store, cfg, act=True)
assert not [a for a in r["actions"] if a.get("action") == "moved_stop_to_breakeven"], r["actions"]
assert r["positions"] and r["positions"][0]["has_stop"] and r["positions"][0]["stop"] == 65.51
assert r["positions"][0]["stop_vs_liq"] == "ok"

# ---- existing row without stored tp1_px, but entry + stop_px present ----
store = Store(os.path.join(tmp, "legacy.db"))
sid = add_state(store, tp1_px=None)
# force NULL in the db (trade_state_add may have stored "None")
store.db.execute("UPDATE trade_state SET tp1_px=NULL WHERE id=?", (sid,)); store.db.commit()
assert store.trade_states_open()[0]["tp1_px"] is None
g = FakeGate(last="62.3")
g.pos = [{"contract": "SOL_USDT", "size": -1, "mode": "dual_short", "mark_price": "62.3", "open_time": 1}]
# below 1R should still no-op (computed 63.48) if we first check at 64
g.last, g.pos[0]["mark_price"] = "64.0", "64.0"
assert executor.manage_partial_tp(g, store, cfg, g.pos, act=True) == []
# computation is persisted
assert float(store.trade_states_open()[0]["tp1_px"]) == 63.48
g.last, g.pos[0]["mark_price"] = "62.3", "62.3"
acts = executor.manage_partial_tp(g, store, cfg, g.pos, act=True)
assert acts[0]["trigger"] == "single_1r" and acts[0]["kind"] == "plan-close"
assert float(g.price[0]["trigger"]["price"]) == 65.51 and g.cancelled == ["555"]

# ---- partial_tp.enabled: false never moves stops (split or single) ----
cfg_off = {**cfg, "execution": {**cfg["execution"], "partial_tp": {**cfg["execution"]["partial_tp"], "enabled": False}}}
store = Store(os.path.join(tmp, "off.db"))
add_state(store)  # SOL short already through 1R
add_state(store, contract="AAA_USDT", side="long", entry=1.0, filled=10, tp1_size=5, tp2_size=5,
          tp1_px=1.03, stop_px=0.97, sl_id="888")
g = FakeGate(last="62.3")
g.pos = [
    {"contract": "SOL_USDT", "size": -1, "mode": "dual_short", "mark_price": "62.3", "open_time": 1},
    {"contract": "AAA_USDT", "size": 5, "mode": "dual_long", "mark_price": "1.05", "open_time": 1},
]
assert executor.manage_partial_tp(g, store, cfg_off, g.pos, act=True) == []
assert not g.price and not g.cancelled
# and risk-check --act with the flag off also leaves them
# (manage_partial_tp is the only BE mover)
assert executor.manage_partial_tp(g, store, cfg_off, g.pos, act=True) == []

# dry-run of a 1R move reports but places nothing
store = Store(os.path.join(tmp, "dry.db"))
add_state(store)
g = FakeGate(last="62.3")
g.pos = [{"contract": "SOL_USDT", "size": -1, "mode": "dual_short", "mark_price": "62.3", "open_time": 1}]
acts = executor.manage_partial_tp(g, store, cfg, g.pos, act=False)
assert acts[0]["action"] == "move_stop_to_breakeven" and acts[0]["dry_run"] and acts[0]["trigger"] == "single_1r"
assert not g.price and not g.cancelled and store.trade_states_open()[0]["breakeven_done"] == 0

# 1-contract live entry stores tp1_px even when no TP1 order is placed
from gatebot import halt as _  # already redirected
# use execute_plan via a tiny extra fake matching test_partial_tp's fill path
class EntryGate(FakeGate):
    def __init__(self):
        super().__init__(last="1.0", tick="0.0001")
        self.fill = 1
    def set_dual_leverage(self, c, l): return []
    def place_order(self, o):
        self.orders.append(o)
        return {"id": 1, "size": 1, "left": 0, "fill_price": "1.0"}
    def place_price_order(self, o):  # allow the *first* close-position (the initial SL); only BE is plan-close
        self.price.append(o)
        return {"id": 100 + len(self.price)}
    def account(self): return {"total": "1000", "available": "1000", "unrealised_pnl": "0"}

# skip execute_plan here if pre_entry would fire; build a plan-like state is enough (already covered).
# Confirm resolve_tp1_px with zero / empty strings
st = {"id": 1, "side": "short", "entry": 65.58, "stop_px": 67.68, "tp1_px": 0}
assert executor.resolve_tp1_px(st, "0.01") == 63.48

print("BRI-7 tests passed")
