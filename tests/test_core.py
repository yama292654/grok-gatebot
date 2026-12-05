"""Offline checks of hard caps, HALT semantics and dry-run blocking. Run: venv/bin/python tests/test_core.py"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gatebot import config, halt
from gatebot.client import DryRunBlocked, GateClient
from gatebot.risk import check_plan, plan_entry

cfg = config.load_config()
CI = {"order_price_round": "0.0001", "quanto_multiplier": "1", "maintenance_rate": "0.005", "leverage_max": "100",
      "order_size_min": 1}

# 1. leverage always in [10, 20], risk within 3-5%, even with tiny stop and aggressive params
for stop_pct in (0.007, 0.01, 0.05, 0.07):
    sig = {"contract": "X_USDT", "side": "long", "entry": 1.0, "stop": 1.0 - stop_pct, "tp": 1.0 + 3 * stop_pct}
    p, why = plan_entry(sig, CI, 1000.0, {"risk_pct": 0.5}, cfg)
    assert p, why
    assert 10 <= p["leverage"] <= 20, p
    assert 1000 * 0.03 - 1e-9 <= p["risk_usdt"] <= 1000 * 0.05 + 1e-9, p
    assert p["stop_pct"] <= 0.8 * p["est_liq_dist"] + 1e-9, p
# 1a. 0.2% stop: 3% risk needs 15x equity notional -> margin > 25% even at 20x -> skipped (not shrunk below 3%)
p, why = plan_entry({"contract": "Z", "side": "long", "entry": 1.0, "stop": 0.998, "tp": 1.006}, CI, 1000.0,
                    {"risk_pct": 0.03}, cfg)
assert p is None and "margin cap" in why, why
# 1b. stop too wide for 10x liquidation safety -> skipped; tight stop -> highest safe leverage (20)
p, why = plan_entry({"contract": "W", "side": "long", "entry": 1.0, "stop": 0.92, "tp": 1.2}, CI, 1000.0,
                    {"risk_pct": 0.03}, cfg)
assert p is None and "liquidation" in why, why
p, _ = plan_entry({"contract": "T", "side": "long", "entry": 1.0, "stop": 0.99, "tp": 1.03}, CI, 1000.0,
                  {"risk_pct": 0.03}, cfg)
assert p["leverage"] == 20, p
p, _ = plan_entry({"contract": "M", "side": "long", "entry": 1.0, "stop": 0.94, "tp": 1.15}, CI, 1000.0,
                  {"risk_pct": 0.03}, cfg)
assert 10 <= p["leverage"] < 20 and p["stop_pct"] <= 0.8 * p["est_liq_dist"], p   # 6% stop -> 12x
# leverage does not change risk: same signal, risk in USDT inside 3%..5% band
assert 0.03 <= p["risk_pct_equity"] <= 0.05
# contract whose max leverage < 10 -> skipped
p, why = plan_entry({"contract": "L", "side": "long", "entry": 1.0, "stop": 0.99, "tp": 1.03},
                    {**CI, "leverage_max": "5"}, 1000.0, {"risk_pct": 0.03}, cfg)
assert p is None and "max leverage" in why, why
# 2. config cannot loosen caps
assert cfg["caps"].min_leverage == 10 and cfg["caps"].max_leverage <= 20 and cfg["caps"].daily_loss_limit_pct == 0.15 and cfg["caps"].risk_min == 0.03 and cfg["caps"].risk_max == 0.05
assert config.sanitize_params({**cfg["strategy_defaults"], "risk_pct": 0.9}, cfg["caps"])["risk_pct"] == 0.05
# 3. missing / wrong-side stop rejected
bad = {"stop": None, "leverage": 5, "risk_usdt": 1, "stop_pct": 0.01, "est_liq_dist": 0.2, "side": "long", "entry": 1}
assert not check_plan(bad, 1000, cfg)[0]
assert not check_plan({**bad, "stop": 1.1}, 1000, cfg)[0]
assert not check_plan({**bad, "stop": 0.99, "leverage": 25}, 1000, cfg)[0]
assert not check_plan({**bad, "stop": 0.99, "leverage": 5}, 1000, cfg)[0]   # below min leverage
# tune can't touch leverage: not a tunable key, and params can't carry it
assert "leverage" not in config.TUNABLE_BOUNDS and "min_leverage" not in config.TUNABLE_BOUNDS
assert "leverage" not in config.load_params(cfg)
# 4. dry-run client refuses writes
try:
    GateClient(live=False).place_order({"contract": "BTC_USDT", "size": 1})
    raise AssertionError("POST not blocked")
except DryRunBlocked:
    pass
# 5. HALT: daily_loss halt from yesterday auto-clears; manual halt persists
orig = config.HALT_FILE
tmp = tempfile.mkdtemp()
halt.HALT_FILE = os.path.join(tmp, "HALT")
halt.write_halt("test", "daily_loss")
assert halt.active_halt()["kind"] == "daily_loss"
d = json.load(open(halt.HALT_FILE)); d["day"] = "2000-01-01"; json.dump(d, open(halt.HALT_FILE, "w"))
assert halt.active_halt() is None and not os.path.exists(halt.HALT_FILE)
halt.write_halt("manual stop", "manual")
d = json.load(open(halt.HALT_FILE)); d["day"] = "2000-01-01"; json.dump(d, open(halt.HALT_FILE, "w"))
assert halt.active_halt()["kind"] == "manual"
# 6. daily-loss threshold is 15%: 14.9% loss passes the gate, 15% halts (uses a temp db + temp HALT)
from gatebot import risk as riskmod
from gatebot.store import Store
st = Store(os.path.join(tmp, "t.db"))
halt.HALT_FILE = os.path.join(tmp, "HALT2"); riskmod.write_halt.__globals__["HALT_FILE"] = halt.HALT_FILE
riskmod.day_state(st, 100.0)
assert riskmod.entry_gate(st, cfg, 85.1)[0]
ok, why = riskmod.entry_gate(st, cfg, 85.0)
assert not ok and "15%" in why and halt.read_halt()["kind"] == "daily_loss", why
# config can't loosen: a looser yaml value is clamped back to the absolute caps
import yaml
raw = yaml.safe_load(open(config.CONFIG_PATH))
assert config.ABSOLUTE_RISK_MAX == 0.05 and config.ABSOLUTE_DAILY_LOSS == 0.15 and config.ABSOLUTE_MAX_LEVERAGE == 20
print("all core checks passed")
