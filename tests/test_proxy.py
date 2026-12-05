"""Proxy config parsing + fail-closed writes. Run: venv/bin/python tests/test_proxy.py (offline)"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gatebot.client import GateClient, ProxyUnavailable, redact, resolve_network

# empty / missing -> direct, unchanged behaviour
assert resolve_network({}, {}) == {"proxy": None, "require_proxy": False, "host": None, "port": None}
assert resolve_network({"proxy": ""}, {})["proxy"] is None
assert resolve_network(None, {})["proxy"] is None
# config values
n = resolve_network({"proxy": "socks5h://127.0.0.1:1080", "require_proxy": True}, {})
assert n == {"proxy": "socks5h://127.0.0.1:1080", "require_proxy": True, "host": "127.0.0.1", "port": 1080}, n
n = resolve_network({"proxy": "http://user:pw@10.0.0.5:8888"}, {})
assert n["host"] == "10.0.0.5" and n["port"] == 8888 and n["proxy"].startswith("http://")
assert resolve_network({"proxy": "SOCKS5://localhost:9050"}, {})["proxy"] == "socks5://localhost:9050"
# env override (both directions)
assert resolve_network({"proxy": ""}, {"GATE_PROXY": "socks5h://127.0.0.1:1081"})["port"] == 1081
assert resolve_network({"proxy": "socks5h://127.0.0.1:1080"}, {"GATE_PROXY": ""})["proxy"] is None
assert resolve_network({}, {"GATE_REQUIRE_PROXY": "1"})["require_proxy"] is True
assert resolve_network({"require_proxy": True}, {"GATE_REQUIRE_PROXY": "false"})["require_proxy"] is False
# bad values rejected
for bad in ("127.0.0.1:1080", "ftp://1.2.3.4:21", "socks5h://127.0.0.1"):
    try:
        resolve_network({"proxy": bad}, {})
        raise AssertionError(f"accepted {bad}")
    except ValueError:
        pass
# redaction
assert redact("http://user:secret@1.2.3.4:8888") == "http://***@1.2.3.4:8888"
assert "secret" not in redact("socks5h://u:secret@h:1")

# session wiring
c = GateClient(network={"proxy": "socks5h://127.0.0.1:1"})
assert c.s.proxies == {"http": "socks5h://127.0.0.1:1", "https": "socks5h://127.0.0.1:1"} and c.s.trust_env is False
d = GateClient(network={})
assert not d.s.proxies and d.s.trust_env is True

# fail closed: require_proxy + unreachable proxy -> live POST refused before any network call to Gate
c = GateClient(live=True, network={"proxy": "socks5h://127.0.0.1:1", "require_proxy": True})
try:
    c.place_order({"contract": "BTC_USDT", "size": 1})
    raise AssertionError("not refused")
except ProxyUnavailable as e:
    assert "unreachable" in str(e)
c = GateClient(live=True, network={"proxy": "", "require_proxy": True})
try:
    c.place_order({"contract": "BTC_USDT", "size": 1})
    raise AssertionError("not refused")
except ProxyUnavailable as e:
    assert "no proxy" in str(e)
# require_proxy false + dry client still blocked by dry-run guard (unchanged)
from gatebot.client import DryRunBlocked
try:
    GateClient(live=False, network={}).place_order({"contract": "BTC_USDT", "size": 1})
    raise AssertionError
except DryRunBlocked:
    pass
print("proxy tests passed")
