"""Per-trade risk must land in [3%, 5%] of equity after contract rounding. Run: venv/bin/python tests/test_sizing.py"""
import math
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gatebot import config
from gatebot.risk import plan_entry

cfg = config.load_config()


def ci(mult, tick="0.0001", mm="0.005"):
    return {"order_price_round": tick, "quanto_multiplier": str(mult), "maintenance_rate": mm,
            "leverage_max": "50", "order_size_min": 1}


# 1. Round-up case: equity 47.7322, entry 0.1247, stop 0.1307 (4.8%), mult 10 -> 0.06 USDT/contract.
#    floor(0.03*47.7322/0.06)=23 -> 1.38 (2.89%) < 3% -> stepped up to 24 -> 1.44 (3.02%).
sig = {"contract": "MMT_USDT", "side": "short", "entry": 0.1247, "stop": 0.1307, "tp": 0.1097}
p, why = plan_entry(sig, ci(10), 47.7322, {"risk_pct": 0.03}, cfg)
assert p, why
assert p["size"] == -24, p["size"]
assert 0.03 <= p["risk_pct_equity"] <= 0.05, p["risk_pct_equity"]
assert 10 <= p["leverage"] <= 20

# 2. Sweep: every plan returned has risk within [3%, 5%], leverage in [10, 20], liq-safe stop.
rnd = random.Random(1)
n_ok = n_skip = 0
for _ in range(3000):
    eq = rnd.uniform(5, 5000)
    entry = 10 ** rnd.uniform(-4, 4.5)
    stop_pct = rnd.uniform(0.003, 0.099)
    side = rnd.choice(["long", "short"])
    stop = entry * (1 - stop_pct) if side == "long" else entry * (1 + stop_pct)
    tp = entry * (1 + 2 * stop_pct) if side == "long" else entry * (1 - 2 * stop_pct)
    mult = 10 ** rnd.randint(-4, 3)
    tick = f"{10 ** (round(math.log10(entry)) - 5):.10f}".rstrip("0")
    p, why = plan_entry({"contract": "X", "side": side, "entry": entry, "stop": stop, "tp": tp},
                        ci(mult, tick), eq, {"risk_pct": rnd.uniform(0.0, 0.2)}, cfg)
    if p:
        n_ok += 1
        assert 0.03 - 1e-9 <= p["risk_pct_equity"] <= 0.05 + 1e-9, (p, eq)
        assert 10 <= p["leverage"] <= 20
        assert p["stop_pct"] <= 0.8 * p["est_liq_dist"] + 1e-12
    else:
        n_skip += 1
        assert why.startswith("skip") or "stop" in why, why
assert n_ok > 300, n_ok

# 3. One contract alone risks > 5% -> skipped with clear reason (equity 100, 1 contract risks 6 USDT).
p, why = plan_entry({"contract": "BIG", "side": "long", "entry": 100.0, "stop": 94.0, "tp": 112.0},
                    ci(1, "0.01"), 100.0, {"risk_pct": 0.03}, cfg)
assert p is None and "> 5%" in why, why

# 4. Margin cap forcing risk under 3% -> skipped, not silently shrunk.
p, why = plan_entry({"contract": "TIGHT", "side": "long", "entry": 1.0, "stop": 0.9995, "tp": 1.002},
                    ci(1), 1000.0, {"risk_pct": 0.03}, cfg)
assert p is None and "margin cap" in why and "< 3%" in why, why

# 5. Params asking for 1% or 9% risk are clamped into [3%, 5%].
for r in (0.01, 0.09):
    p, _ = plan_entry(sig, ci(10), 47.7322, {"risk_pct": r}, cfg)
    assert 0.03 <= p["risk_pct_equity"] <= 0.05, (r, p["risk_pct_equity"])
print(f"sizing tests passed ({n_ok} plans in band, {n_skip} skipped)")
