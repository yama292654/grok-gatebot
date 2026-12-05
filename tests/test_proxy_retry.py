"""Proxy-down retry rules. Run: venv/bin/python tests/test_proxy_retry.py (offline, mocked session)"""
import os
import sys

import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gatebot.client import GateClient, GateError, request_not_sent

conn_refused = requests.exceptions.ConnectionError(
    MaxRetryError(None, "/x", NewConnectionError(None, "[Errno 111] Connection refused")))
read_timeout = requests.exceptions.ReadTimeout("read timed out")
disconnected = requests.exceptions.ConnectionError("RemoteDisconnected('Remote end closed connection')")

assert request_not_sent(conn_refused)
assert request_not_sent(requests.exceptions.ConnectTimeout("connect timeout"))
assert not request_not_sent(read_timeout)
assert not request_not_sent(disconnected)


class Resp:
    status_code, text = 200, '{"ok": true}'
    def json(self): return {"ok": True}


def client(errors, live=False):
    c = GateClient(live=live, network={"proxy": "socks5h://127.0.0.1:1080"})
    c.net["require_proxy"] = False
    calls, downs = [], []
    seq = list(errors)

    def fake(method, url, **kw):
        calls.append(method)
        if seq:
            raise seq.pop(0)
        return Resp()
    c.s.request = fake
    c._on_proxy_down = lambda m, p, e, n: downs.append(n)
    return c, calls, downs


# GET: proxy refused twice, then OK -> ensure-tunnel called twice, succeeds
c, calls, downs = client([conn_refused, conn_refused])
assert c.request("GET", "/futures/usdt/tickers") == {"ok": True} and downs == [1, 2] and len(calls) == 3
# GET: refused forever -> 3 proxy retries + normal retries, then GateError "not sent"
c, calls, downs = client([conn_refused] * 10)
try:
    c.request("GET", "/x"); raise AssertionError
except GateError as e:
    assert "not sent" in str(e) and downs == [1, 2, 3]
# POST: refused before send -> retried after tunnel recovers
c, calls, downs = client([conn_refused], live=True)
assert c.request("POST", "/futures/usdt/orders", body={"contract": "ETH_USDT", "size": 1}) == {"ok": True}
assert calls == ["POST", "POST"] and downs == [1]
# POST: read timeout after sending -> NEVER retried
c, calls, downs = client([read_timeout], live=True)
try:
    c.request("POST", "/futures/usdt/orders", body={"contract": "ETH_USDT", "size": 1}); raise AssertionError
except GateError as e:
    assert calls == ["POST"] and downs == [] and "sent/unknown" in str(e)
# POST: disconnect after sending -> never retried
c, calls, downs = client([disconnected], live=True)
try:
    c.request("DELETE", "/futures/usdt/orders/1"); raise AssertionError
except GateError:
    assert calls == ["DELETE"] and downs == []
# direct (no proxy): refused GET uses normal retries only, no ensure-tunnel
c, calls, downs = client([conn_refused] * 2)
c.net["proxy"] = None
assert c.request("GET", "/x") == {"ok": True} and downs == []
print("proxy retry tests passed")
