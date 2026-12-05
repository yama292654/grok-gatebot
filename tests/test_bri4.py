"""BRI-4: entry execution (limit IOC, fill-anchored stop, real-liq check), isolated liq_warn remediation,
trade_state for every entry + closed-position sync, postmortem webhook (signing, dedupe, never raises).
Offline: fake Gate client, temp store/HALT/blocklist, fake HTTP opener. Run: venv/bin/python tests/test_bri4.py"""
import importlib.util
import json
import os
import sys
import tempfile
import time
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gatebot import blocklist, config, executor, halt, postmortem, risk
from gatebot.client import GateError
from gatebot.store import Store

tmp = tempfile.mkdtemp()
blocklist.BLOCK_PATH = os.path.join(tmp, "blocked.json")
halt.HALT_FILE = os.path.join(tmp, "HALT")
halt.read_halt.__globals__["HALT_FILE"] = halt.HALT_FILE
cfg = config.load_config()
params = config.load_params(cfg)
SECRET = os.path.join(tmp, "pm.secret")
open(SECRET, "w").write("test-secret-123\n")
cfg["postmortem"] = {**cfg["postmortem"], "url": "https://example.invalid/hook", "secret_file": SECRET}
caps = cfg["caps"]

# ---------------- config ----------------
assert cfg["execution"]["entry_type"] == "limit_ioc" and cfg["execution"]["stop_anchor"] == "fill"
assert caps.max_leverage == 20 and caps.min_leverage == 10 and caps.risk_min == 0.03 and caps.risk_max == 0.05
assert caps.daily_loss_limit_pct == 0.15 and caps.stop_vs_liq_safety == 0.8   # hard caps untouched

CI = {"order_price_round": "0.0001", "quanto_multiplier": "1", "maintenance_rate": "0.005", "leverage_max": "50",
      "order_size_min": 1, "status": "trading", "in_delisting": False, "is_pre_market": False, "contract_type": ""}


class FakeGate:
    live, has_keys = True, True

    def __init__(self, fill_px="1.0", liq=None, fill=None):
        self.orders, self.price, self.cancelled, self.margin_calls, self.pos = [], [], [], [], []
        self.fill_px, self.liq, self.fill = fill_px, liq, fill
        self.closes, self.open_price = [], []
        self.cs = {n: dict(CI, name=n) for n in ("AAA_USDT", "BBB_USDT")}

    def account(self): return {"total": "1000", "available": "1000", "unrealised_pnl": "0"}
    def positions(self): return self.pos
    def price_orders(self, *a, **k): return self.open_price
    def contracts(self): return self.cs
    def contract(self, n): return self.cs.get(n)
    def ticker(self, n): return {"last": "1.0"}
    def set_dual_leverage(self, c, l): return []
    def cancel_price_order(self, i): self.cancelled.append(str(i))
    def position_close_history(self, *a, **k): return self.closes
    def update_dual_margin(self, c, side, change): self.margin_calls.append((c, side, change)); return {}

    def place_order(self, o):
        self.orders.append(o)
        if o.get("reduce_only"):
            return {"id": 700 + len(self.orders), "size": o["size"], "left": 0}
        sz = self.fill if self.fill is not None else o["size"]
        if self.liq is not None:  # after the fill Gate reports the real position + liq price
            side = "long" if o["size"] > 0 else "short"
            self.pos = [{"contract": o["contract"], "size": sz, "mode": f"dual_{side}", "liq_price": str(self.liq),
                         "mark_price": self.fill_px, "entry_price": self.fill_px, "open_time": time.time()}]
        return {"id": 900 + len(self.orders), "size": sz, "left": 0, "fill_price": self.fill_px}

    def place_price_order(self, o):
        self.price.append(o)
        return {"id": 100 + len(self.price)}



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

def sig(c="AAA_USDT", side="long"):
    if side == "long":
        return _fresh({"contract": c, "side": "long", "entry": 1.0, "stop": 0.97, "tp": 1.075, "reason": "t", "tags": []})
    return _fresh({"contract": c, "side": "short", "entry": 1.0, "stop": 1.03, "tp": 0.925, "reason": "t", "tags": []})


def run(g, store, sigs, live=True):
    latest = {"params": params, "candidates": [], "signals": sigs}
    return executor.run_trade(g, store, cfg, params, live=live, max_signals=1, latest=latest)


os.environ["GATEBOT_POSTMORTEM_DISABLE"] = "1"  # nothing below may reach a real URL

# ================= 1. entry execution =================
# limit IOC price cap: last * (1 +/- max_slippage_pct), rounded so it never exceeds the cap
plan = {"contract": "AAA_USDT", "size": 10, "side": "long", "tick": "0.0001"}
o = executor.entry_order(plan, cfg, 1.0)
assert o["tif"] == "ioc" and o["price"] == "1.004", o
o = executor.entry_order({**plan, "size": -10, "side": "short"}, cfg, 1.0)
assert o["price"] == "0.996", o
# fill-anchored stop keeps the planned distance, rounded toward the fill
assert executor.fill_anchored_stop("long", 1.006, 0.03, "0.0001") == 0.976
assert executor.fill_anchored_stop("short", 24.389, 1.078, "0.001") == 25.467   # VVV case: not 25.683
assert executor.fill_anchored_stop("long", 1.00005, 0.03, "0.0001") == 0.9701    # up = toward fill (risk <= plan)
# real-liq check
assert executor.liq_safe_stop("long", 1.0, 0.97, 0.95, 0.8, "0.0001") == (0.97, "ok")          # 3% <= 0.8*5%
assert executor.liq_safe_stop("long", 1.0, 0.97, 0.965, 0.8, "0.0001") == (0.972, "tightened")  # 0.8*3.5% = 2.8%
assert executor.liq_safe_stop("short", 1.0, 1.03, 1.035, 0.8, "0.0001") == (1.028, "tightened")
assert executor.liq_safe_stop("long", 1.0, 0.97, 0.99, 0.8, "0.0001")[1] == "unsafe"           # only 0.8% left
assert executor.liq_safe_stop("long", 1.0, 0.97, 0, 0.8, "0.0001") == (0.97, "unknown")

# live entry, slipped fill, liq fine -> stop at fill - planned distance, TPs from that stop
g = FakeGate(fill_px="1.006", liq=0.95)
store = Store(os.path.join(tmp, "e1.db"))
e = run(g, store, [sig()])["entries"][0]
assert e["status"] == "open" and e["stop_liq_check"] == "ok" and e["stop"] == 0.976, e
assert g.orders[0]["price"] == "1.004" and g.orders[0]["tif"] == "ioc"    # limit IOC entry
assert float(g.price[0]["trigger"]["price"]) == 0.976
row = store.query("SELECT * FROM orders WHERE mode='live'")[-1]
assert row["stop"] == 0.976 and row["risk_usdt"] <= 1000 * caps.risk_max
# liq closer than planned (high maintenance tier) -> stop tightened to 80% of real liq distance
g = FakeGate(fill_px="1.0", liq=0.965)
store = Store(os.path.join(tmp, "e2.db"))
e = run(g, store, [sig()])["entries"][0]
assert e["stop_liq_check"] == "tightened" and e["stop"] == 0.972, e
assert float(g.price[0]["trigger"]["price"]) == 0.972
assert float(g.price[1]["trigger"]["price"]) == 1.028                       # TP1 = fill + 1R (R = 0.028)
assert float(g.price[2]["trigger"]["price"]) == 1.07                        # TP2 = fill + 2.5R
assert store.query("SELECT COUNT(*) n FROM events WHERE kind='stop_tightened_liq'")[0]["n"] == 1
# liq right next to the fill -> clean exit, no TP orders
g = FakeGate(fill_px="1.0", liq=0.99)
store = Store(os.path.join(tmp, "e3.db"))
e = run(g, store, [sig()])["entries"][0]
assert e["status"] == "closed_liq_unsafe", e
assert len(g.orders) == 2 and g.orders[1]["reduce_only"] and g.orders[1]["auto_size"] == "close_long"
assert g.orders[1]["text"] == "t-gb-liqx" and not g.price
# "entered this bar already" still blocks re-entry after the row is synced to closed
store.db.execute("UPDATE orders SET status='closed'"); store.db.commit()
g2 = FakeGate()
e = run(g2, store, [sig()])["entries"][0]
assert e["status"] == "skipped" and "entered this bar" in e["reason"]

# ================= 2. liq_warn / stop protection =================
def pos(side="long", mark=1.0, liq=0.97, size=10, contract="AAA_USDT"):
    return {"contract": contract, "size": size if side == "long" else -size, "mode": f"dual_{side}",
            "mark_price": str(mark), "liq_price": str(liq), "entry_price": "1.0", "leverage": "20", "margin": "0.5",
            "unrealised_pnl": "0", "open_time": 1}


def stop(px, side="long", oid=555, contract="AAA_USDT"):
    return {"id": oid, "initial": {"contract": contract, "size": 0, "auto_size": f"close_{side}"},
            "order_type": f"close-{side}-position", "trigger": {"price": str(px), "rule": 2 if side == "long" else 1}}


gap = cfg["risk"]["liq_stop_gap_pct"]
assert executor.stop_protection(pos(liq=0.97), [stop(0.98)], gap)["status"] == "ok"            # 1% before liq
assert executor.stop_protection(pos(liq=0.97), [stop(0.973)], gap)["status"] == "too_close_to_liq"
assert executor.stop_protection(pos(liq=0.97), [stop(0.96)], gap)["status"] == "beyond_liq"
assert executor.stop_protection(pos(liq=0.97), [stop(0.96), stop(0.985, oid=556)], gap)["stop_px"] == 0.985
assert executor.stop_protection(pos("short", liq=1.03), [stop(1.02, "short")], gap)["status"] == "ok"
assert executor.stop_protection(pos(), [], gap)["status"] == "no_stop"


def rc(g, store):
    return risk.risk_check(g, store, cfg, act=True)


# VVV pattern: 2.7% from liq but the stop fires first -> NO orders at all (old code halved it 5 times)
g = FakeGate()
g.pos, g.open_price = [pos(mark=1.0, liq=0.973)], [stop(0.985)]
store = Store(os.path.join(tmp, "r1.db"))
for _ in range(3):
    r = rc(g, store)
    assert not r["alerts"] and r["notices"] and not r["actions"], r
assert not g.orders and not g.price and not g.cancelled
# stop beyond liq -> one tighten (new stop first, then cancel old), idempotent next run once protected
g = FakeGate()
g.pos, g.open_price = [pos(mark=1.0, liq=0.96)], [stop(0.95)]
store = Store(os.path.join(tmp, "r2.db"))
r = rc(g, store)
a = [x for x in r["actions"] if x.get("action", "").startswith("liq_")][0]
assert a["action"] == "liq_tighten_stop" and a["new_stop"] == 0.98, a          # midway mark/liq
assert float(g.price[0]["trigger"]["price"]) == 0.98 and g.cancelled == ["555"] and not g.orders
g.open_price = [stop(0.98, oid=101)]
r = rc(g, store)
assert not [x for x in r["actions"] if x.get("action", "").startswith("liq_")] and len(g.price) == 1
# still unsafe on a later run inside the cooldown -> exactly one clean close (no chopping)
g.open_price = [stop(0.95, oid=777)]
r = rc(g, store)
a = [x for x in r["actions"] if x.get("action", "").startswith("liq_")][0]
assert a["action"] == "liq_close" and len(g.orders) == 1 and g.orders[0]["auto_size"] == "close_long"
assert g.orders[0]["text"] == "t-gb-cl" and not any(o.get("text") == "t-gb-rd" for o in g.orders)
# mark already within 2*gap of liq -> close straight away
g = FakeGate()
g.pos, g.open_price = [pos(mark=1.0, liq=0.995)], [stop(0.99)]
r = rc(g, Store(os.path.join(tmp, "r3.db")))
assert [x for x in r["actions"] if x.get("action") == "liq_close"] and len(g.orders) == 1
# optional add-margin step (flag) uses the dual margin endpoint within budget, no orders
cfg_m = {**cfg, "risk": {**cfg["risk"], "liq_add_margin": True}}
g = FakeGate()
g.pos, g.open_price = [pos(mark=1.0, liq=0.96)], [stop(0.95)]
r = risk.risk_check(g, Store(os.path.join(tmp, "r4.db")), cfg_m, act=True)
a = [x for x in r["actions"] if x.get("action", "").startswith("liq_")][0]
assert a["action"] == "liq_add_margin" and g.margin_calls and g.margin_calls[0][:2] == ("AAA_USDT", "long")
assert abs(g.margin_calls[0][2] - (0.96 - 0.945) * 10 * 1.1) < 1e-6 and not g.orders and not g.price
# without a stop the existing emergency stop still applies (no reduce either)
g = FakeGate()
g.pos, g.open_price = [pos(mark=1.0, liq=0.975)], []
r = rc(g, Store(os.path.join(tmp, "r5.db")))
assert [x for x in r["actions"] if x.get("action") == "attach_stop"] and not g.orders

# ================= 3. trade_state for all entries + closed sync =================
g = FakeGate(fill=1)
store = Store(os.path.join(tmp, "s1.db"))
run(g, store, [sig()])
st = store.trade_states_open()
assert len(st) == 1 and st[0]["tp1_size"] == 0 and st[0]["filled"] == 1
# position gone -> orders row + trade_state closed, once
res = postmortem.sync_local_state(store, [])
assert res["orders_closed"] == ["AAA_USDT"] and res["states_closed"] == ["AAA_USDT"]
assert store.query("SELECT status FROM orders WHERE mode='live'")[0]["status"] == "closed"
assert not store.trade_states_open()
assert postmortem.sync_local_state(store, []) == {"orders_closed": [], "states_closed": [], "states_adopted": []}
# old row + reopened position later -> old row closed; open row without state -> adopted
store = Store(os.path.join(tmp, "s2.db"))
p0 = {"contract": "AAA_USDT", "side": "long", "size": 5, "leverage": 10, "entry": 1.0, "stop": 0.97, "tp": 1.07,
      "risk_usdt": 0.15}
store.order("live", p0, "open", gate_id=1, sl_id=11, tp_id=12)
store.db.execute("UPDATE orders SET ts=ts-10000"); store.db.commit()
res = postmortem.sync_local_state(store, [{"contract": "AAA_USDT", "size": 5, "mode": "dual_long",
                                           "open_time": time.time()}])
assert res["orders_closed"] == ["AAA_USDT"] and not res["states_adopted"]
store.order("live", {**p0, "contract": "BBB_USDT"}, "open", gate_id=2, sl_id=21, tp_id=22)
res = postmortem.sync_local_state(store, [{"contract": "BBB_USDT", "size": 5, "mode": "dual_long", "open_time": 1}])
assert res["states_adopted"] == ["BBB_USDT"]
ad = store.trade_states_open()[0]
assert ad["tp1_size"] == 0 and ad["sl_id"] == "21" and ad["tp2_id"] == "22"

# ================= 4. postmortem webhook =================
spec = importlib.util.spec_from_file_location("zr", os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "bin", "zero_ai_runner.py"))
Z = importlib.util.module_from_spec(spec); spec.loader.exec_module(Z)
body = {"a": "中文", "n": 1.5, "x": [1, None]}
assert postmortem.encode_body(body) == Z.encode_webhook_body(body)
assert postmortem.stripe_signature("s3cr3t", b"abc", "1700000000") == Z.stripe_signature("s3cr3t", b"abc", "1700000000")


class Resp:
    status = 200
    def __enter__(self): return self
    def __exit__(self, *a): return False


class Opener:
    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    def __call__(self, req, timeout=None):
        self.calls.append(req)
        if self.fail:
            f = self.fail.pop(0) if isinstance(self.fail, list) else self.fail
            if f:
                raise f
        return Resp()


CLOSE = {"contract": "AAA_USDT", "side": "long", "pnl": "-0.5", "pnl_pnl": "-0.48", "pnl_fee": "-0.02",
         "pnl_fund": "0", "long_price": "1.0", "short_price": "0.97", "accum_size": "10", "max_size": "10",
         "first_open_time": time.time() - 3600, "time": time.time() - 60, "text": "ao-101", "leverage": "20"}
g = FakeGate()
g.closes = [CLOSE]
store = Store(os.path.join(tmp, "p1.db"))
store.order("live", {**p0, "size": 10}, "open", gate_id=1, sl_id=101, tp_id=102)
store.db.execute("UPDATE orders SET ts=?", (CLOSE["first_open_time"] + 1,)); store.db.commit()
op = Opener()
res = postmortem.after_run(g, store, cfg, [], live=True, opener=op)
assert len(op.calls) == 1 and res["postmortem"]["sent"] == [postmortem.close_key(CLOSE)], res
req = op.calls[0]
sent = json.loads(req.data)
assert req.full_url == "https://example.invalid/hook" and req.get_method() == "POST"
hdr = req.get_header("X-gate-signature")
t = hdr.split(",")[0][2:]
assert hdr == Z.stripe_signature("test-secret-123", req.data, t)           # secret rstripped like the runner
assert sent["exit_reason"] == "stop_loss_triggered" and sent["source"] == "gatebot" and sent["pnl_usdt"] == "-0.5"
assert sent["dedupe_key"] == postmortem.close_key(CLOSE) and "Asia/Shanghai" in sent["close_time_sh"]
assert res["sync"]["orders_closed"] == ["AAA_USDT"]
# dedupe: later runs (risk-check every 5 min, trade-live) never post it again
for _ in range(3):
    postmortem.after_run(g, store, cfg, [], live=True, opener=op)
assert len(op.calls) == 1
# external close (no local rows), refused once -> retried next run, then sent once
EXT = {**CLOSE, "contract": "BBB_USDT", "text": "app", "time": time.time() - 30}
g.closes = [CLOSE, EXT]
op2 = Opener(fail=[urllib.error.URLError(ConnectionRefusedError(111, "refused")), None])
r1 = postmortem.send_postmortems(g, store, cfg, opener=op2)
assert r1 == {"retry": [postmortem.close_key(EXT)]}, r1
r2 = postmortem.send_postmortems(g, store, cfg, opener=op2)
assert r2 == {"sent": [postmortem.close_key(EXT)]} and len(op2.calls) == 2
assert json.loads(op2.calls[1].data)["exit_reason"] == "manual_app" and json.loads(op2.calls[1].data)["source"] == "external"
assert postmortem.send_postmortems(g, store, cfg, opener=op2) == {} and len(op2.calls) == 2
# 4xx -> failed, not retried; timeout -> unknown, not retried (avoid double post)
g.closes = [{**CLOSE, "contract": "X1_USDT"}, {**CLOSE, "contract": "X2_USDT"}]
op3 = Opener(fail=[urllib.error.HTTPError("u", 401, "no", {}, None), urllib.error.URLError(TimeoutError("timed out"))])
r = postmortem.send_postmortems(g, store, cfg, opener=op3)
assert set(r) == {"failed", "unknown"}
assert postmortem.send_postmortems(g, store, cfg, opener=op3) == {} and len(op3.calls) == 2
# errors never raise: missing secret, broken history call, broken store
g.closes = [{**CLOSE, "contract": "X3_USDT"}]
bad = {**cfg, "postmortem": {**cfg["postmortem"], "secret_file": os.path.join(tmp, "missing")}}
r = postmortem.send_postmortems(g, store, bad, opener=Opener())
assert r == {"retry": [postmortem.close_key(g.closes[0])]}
g.position_close_history = lambda *a, **k: (_ for _ in ()).throw(GateError(500, "boom"))
assert "error" in postmortem.send_postmortems(g, store, cfg, opener=Opener())
assert "sync_error" in postmortem.after_run(g, None, cfg, [], live=True, opener=Opener())
# seeding marks history handled without posting
g = FakeGate(); g.closes = [{**CLOSE, "contract": "OLD_USDT"}]
store = Store(os.path.join(tmp, "p2.db"))
assert len(postmortem.seed_existing(g, store, cfg)) == 1
op = Opener()
assert postmortem.send_postmortems(g, store, cfg, opener=op) == {} and not op.calls
# risk-check --act and trade --live both run the lifecycle hook (here with posting disabled by env)
g = FakeGate(); g.closes = [CLOSE]
r = rc(g, Store(os.path.join(tmp, "p3.db")))
assert r["lifecycle"]["postmortem"] == {"skipped": "GATEBOT_POSTMORTEM_DISABLE=1"}
assert "lifecycle" in run(FakeGate(), Store(os.path.join(tmp, "p4.db")), [])
assert "lifecycle" not in run(FakeGate(), Store(os.path.join(tmp, "p5.db")), [], live=False)
assert "lifecycle" not in risk.risk_check(FakeGate(), Store(os.path.join(tmp, "p6.db")), cfg, act=False)
print("BRI-4 tests passed")
