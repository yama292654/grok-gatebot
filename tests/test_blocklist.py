"""Forbidden contracts get blocklisted and skipped; a rejected order doesn't use up --max-entries.
Run: venv/bin/python tests/test_blocklist.py  (offline: fake Gate client, temp data files)"""
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gatebot import blocklist, config, executor, scanner
from gatebot.client import GateError
from gatebot.store import Store

tmp = tempfile.mkdtemp()
blocklist.BLOCK_PATH = os.path.join(tmp, "blocked_contracts.json")
cfg = config.load_config()
params = config.load_params(cfg)
CI = {"order_price_round": "0.0001", "quanto_multiplier": "1", "maintenance_rate": "0.005", "leverage_max": "50",
      "order_size_min": 1, "status": "trading", "in_delisting": False, "is_pre_market": False, "contract_type": ""}


class FakeGate:
    live, has_keys = True, True

    def __init__(self):
        self.orders, self.price = [], []
        self.cs = {n: dict(CI, name=n) for n in ("BAD_USDT", "GOOD_USDT", "GOOD2_USDT", "DELIST_USDT")}
        self.cs["DELIST_USDT"]["in_delisting"] = True

    def account(self): return {"total": "1000", "available": "1000", "unrealised_pnl": "0"}
    def positions(self): return []
    def price_orders(self, *a, **k): return []
    def contracts(self): return self.cs
    def contract(self, n): return self.cs.get(n)
    def ticker(self, n): return {"last": "1.0"}
    def set_dual_leverage(self, c, l): return []

    def place_order(self, o):
        if o["contract"] == "BAD_USDT":
            raise GateError(403, {"label": "RISK_CHECK_MARKET_FORBIDDEN",
                                  "message": "Risk management requirements prohibit operations."})
        self.orders.append(o)
        return {"id": len(self.orders), "size": o["size"], "left": 0, "fill_price": "1.0"}

    def place_price_order(self, o):
        self.price.append(o)
        return {"id": 100 + len(self.price)}

    def tickers(self):
        return [{"contract": n, "last": "1.0", "volume_24h_quote": "1e9", "change_percentage": str(30 - i)}
                for i, n in enumerate(self.cs)]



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

def sig(c):
    return _fresh({"contract": c, "side": "long", "entry": 1.0, "stop": 0.97, "tp": 1.06, "reason": "t", "tags": ["gainer"]})


g = FakeGate()
store = Store(os.path.join(tmp, "t.db"))
latest = {"params": params, "candidates": [], "signals": [sig("BAD_USDT"), sig("DELIST_USDT"), sig("GOOD_USDT"),
                                                            sig("GOOD2_USDT")]}
out = executor.run_trade(g, store, cfg, params, live=True, max_signals=1, latest=latest)
st = {e["contract"]: e["status"] for e in out["entries"]}
# BAD rejected -> blocked, run continued; DELIST pre-filtered; GOOD opened;
# max_entries=1 means GOOD2 is not taken (now logged as lost_on_ranking, not silently dropped)
assert st["BAD_USDT"] == "blocked" and st["DELIST_USDT"] == "skipped" and st["GOOD_USDT"] == "open", st
assert st.get("GOOD2_USDT") == "skipped"
assert len(g.orders) == 1 and g.orders[0]["contract"] == "GOOD_USDT"
assert len(g.price) == 3, g.price  # SL + TP1 + TP2 attached to GOOD (partial TP split)
b = blocklist.load()
assert b["BAD_USDT"]["label"] == "RISK_CHECK_MARKET_FORBIDDEN" and b["BAD_USDT"]["expires_ts"] > time.time() + 6 * 86400
assert open(os.path.join(tmp, "trades.jsonl")).read().count('"blocked"') == 1

# next run: BAD is skipped before any API call
g2 = FakeGate()
out = executor.run_trade(g2, Store(os.path.join(tmp, "t2.db")), cfg, params, live=True, max_signals=5, latest=latest)
st = {e["contract"]: (e["status"], e.get("reason", "")) for e in out["entries"]}
assert st["BAD_USDT"][0] == "skipped" and "not tradable" in st["BAD_USDT"][1], st
assert all(o["contract"] != "BAD_USDT" for o in g2.orders)

# scanner excludes blocklisted + in_delisting contracts
cands, _ = scanner.scan(g2, cfg)
names = {c["contract"] for c in cands}
assert "BAD_USDT" not in names and "DELIST_USDT" not in names and "GOOD_USDT" in names, names

# metadata pre-filter
assert not scanner.contract_tradable({**CI, "status": "delisted"})[0]
assert not scanner.contract_tradable({**CI, "is_pre_market": True})[0]
assert not scanner.contract_tradable({**CI, "launch_time": time.time() + 3600})[0]
assert scanner.contract_tradable(CI)[0]

# expiry
d = blocklist._read(); d["BAD_USDT"]["expires_ts"] = time.time() - 1; blocklist._write(d)
assert "BAD_USDT" not in blocklist.load()

# error classification
assert blocklist.is_block_error(GateError(403, {"label": "RISK_CHECK_MARKET_FORBIDDEN"}))
assert blocklist.is_block_error(GateError(400, {"label": "CONTRACT_IN_DELISTING"}))
assert not blocklist.is_block_error(GateError(400, {"label": "INSUFFICIENT_AVAILABLE"}))
assert not blocklist.is_block_error(GateError(401, {"label": "INVALID_KEY"}))
# fail closed: require_proxy with unreachable proxy -> no entries at all in live mode
g3 = FakeGate()
g3.net = {"proxy": "socks5h://127.0.0.1:1", "require_proxy": True, "host": "127.0.0.1", "port": 1}
g3.proxy_reachable = lambda: False
blocklist._write({})
out = executor.run_trade(g3, Store(os.path.join(tmp, "t3.db")), cfg, params, live=True, latest=latest)
assert not g3.orders and "fail closed" in out["gate"], out["gate"]
assert out["entries"] and all(e["status"] == "skipped" for e in out["entries"])
assert all(e.get("reason_code") == "proxy_unavailable" for e in out["entries"])
print("blocklist tests passed")
