"""Signed Gate API v4 REST client. Non-GET calls are blocked unless live=True."""
import hashlib
import hmac
import json
import os
import time
from urllib.parse import urlencode

import requests

HOST = "https://api.gateio.ws"
PREFIX = "/api/v4"


class GateError(Exception):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {str(body)[:300]}")
        self.status, self.body = status, body


class DryRunBlocked(Exception):
    pass


class ProxyUnavailable(Exception):
    pass


PROXY_SCHEMES = ("socks5h", "socks5", "http", "https")


def redact(url):
    """Hide user:password in a proxy URL."""
    if not url or "@" not in url:
        return url
    scheme, rest = url.split("://", 1) if "://" in url else ("", url)
    return f"{scheme}://***@{rest.rsplit('@', 1)[1]}"


def resolve_network(network=None, env=None):
    """network: the config.yaml `network` dict. env: mapping (default os.environ).
    GATE_PROXY env overrides network.proxy (set GATE_PROXY="" to force direct).
    Returns {"proxy": url|None, "require_proxy": bool, "host": str|None, "port": int|None}."""
    network = network or {}
    env = os.environ if env is None else env
    raw = env["GATE_PROXY"] if "GATE_PROXY" in env else (network.get("proxy") or "")
    raw = (raw or "").strip()
    req = network.get("require_proxy", False)
    if "GATE_REQUIRE_PROXY" in env:
        req = env["GATE_REQUIRE_PROXY"].strip().lower() in ("1", "true", "yes")
    out = {"proxy": None, "require_proxy": bool(req), "host": None, "port": None}
    if not raw:
        return out
    if "://" not in raw:
        raise ValueError(f"proxy must include a scheme ({'/'.join(PROXY_SCHEMES)}): {redact(raw)}")
    scheme, rest = raw.split("://", 1)
    if scheme.lower() not in PROXY_SCHEMES:
        raise ValueError(f"unsupported proxy scheme {scheme!r}; use socks5h:// or http://")
    hostport = rest.rsplit("@", 1)[-1].split("/", 1)[0]
    if ":" not in hostport:
        raise ValueError(f"proxy needs host:port: {redact(raw)}")
    host, port = hostport.rsplit(":", 1)
    out.update(proxy=f"{scheme.lower()}://{rest}", host=host.strip("[]"), port=int(port))
    return out


def _load_network():
    try:
        import yaml
        from .config import CONFIG_PATH
        with open(CONFIG_PATH) as f:
            return (yaml.safe_load(f) or {}).get("network") or {}
    except FileNotFoundError:
        return {}


def request_not_sent(e):
    """True only when the error happened while opening the connection (TCP / SOCKS handshake to the proxy or
    host), i.e. no HTTP bytes were sent. Read timeouts / disconnects after sending are NOT safe to retry."""
    if isinstance(e, requests.exceptions.ConnectTimeout):
        return True
    if isinstance(e, (requests.exceptions.ReadTimeout, requests.exceptions.ChunkedEncodingError)):
        return False
    if isinstance(e, (requests.exceptions.ConnectionError, requests.exceptions.ProxyError)):
        try:
            from urllib3.exceptions import MaxRetryError, NewConnectionError
        except ImportError:
            return False
        r = e.args[0] if e.args else None
        reason = getattr(r, "reason", None) if isinstance(r, MaxRetryError) else r
        return isinstance(reason, NewConnectionError)
    return False


def tunnel_event(msg):
    try:
        from .config import DATA, now_local
        with open(os.path.join(DATA, "tunnel_events.log"), "a") as f:
            f.write(f"{now_local().strftime('%Y-%m-%d %H:%M:%S %z')} [{os.getpid()} client] {msg}\n")
    except OSError:
        pass


class GateClient:
    PROXY_RETRIES = 3          # ensure-tunnel waits up to ENSURE_WAIT s each -> ~30 s total
    ENSURE_WAIT = 10

    def __init__(self, live: bool = False, settle: str = "usdt", timeout: int = 15, network=None):
        self.key = os.environ.get("GATE_API_KEY", "")
        self.secret = os.environ.get("GATE_API_SECRET", "")
        self.live = live
        self.settle = settle
        self.timeout = timeout
        self.s = requests.Session()
        self.s.headers.update({"Accept": "application/json", "Content-Type": "application/json"})
        self.net = resolve_network(_load_network() if network is None else network)
        if self.net["proxy"]:
            self.s.proxies = {"http": self.net["proxy"], "https": self.net["proxy"]}
            self.s.trust_env = False  # never mix in HTTP(S)_PROXY env vars when an explicit proxy is set
        self._proxy_ok_until = 0.0
        self._contracts = None

    @property
    def has_keys(self) -> bool:
        return bool(self.key and self.secret)

    def _sign(self, method, path, query, body):
        t = str(int(time.time()))
        bh = hashlib.sha512(body.encode()).hexdigest()
        msg = f"{method}\n{PREFIX + path}\n{query}\n{bh}\n{t}"
        sig = hmac.new(self.secret.encode(), msg.encode(), hashlib.sha512).hexdigest()
        return {"KEY": self.key, "Timestamp": t, "SIGN": sig}

    def proxy_reachable(self, timeout=5):
        """TCP-connect to the proxy (cached 60s). True if no proxy is configured."""
        import socket
        if not self.net["proxy"]:
            return True
        if time.time() < self._proxy_ok_until:
            return True
        try:
            with socket.create_connection((self.net["host"], self.net["port"]), timeout=timeout):
                self._proxy_ok_until = time.time() + 60
                return True
        except OSError:
            return False

    def _on_proxy_down(self, method, path, err, n):
        """Log, then run bin/ensure-tunnel (restarts tunnel.sh if not running, waits for the port)."""
        import subprocess
        from .config import ROOT
        self._proxy_ok_until = 0.0
        tunnel_event(f"proxy {redact(self.net['proxy'])} connect failed before send ({method} {path}, try {n}/"
                     f"{self.PROXY_RETRIES}): {type(err).__name__}; running ensure-tunnel")
        env = dict(os.environ, CALLER="client", ENSURE_TUNNEL_WAIT=str(self.ENSURE_WAIT))
        try:
            rc = subprocess.run([os.path.join(ROOT, "bin", "ensure-tunnel")], env=env, timeout=self.ENSURE_WAIT + 40,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
        except (OSError, subprocess.TimeoutExpired):
            rc = -1
        if rc != 0:
            time.sleep(min(self.ENSURE_WAIT, 10))

    def _check_egress_for_write(self, method, path):
        if not self.net["require_proxy"]:
            return
        if not self.net["proxy"]:
            raise ProxyUnavailable(f"{method} {path} refused: network.require_proxy is true but no proxy is configured")
        if not self.proxy_reachable():
            raise ProxyUnavailable(f"{method} {path} refused: proxy {redact(self.net['proxy'])} unreachable "
                                   "(require_proxy=true, no direct fallback)")

    def request(self, method, path, params=None, body=None, private=False, retries=2):
        method = method.upper()
        if method != "GET" and not self.live:
            raise DryRunBlocked(f"{method} {path} blocked (client not live)")
        if method != "GET":
            self._check_egress_for_write(method, path)
        query = urlencode(params or {})
        body_s = json.dumps(body, separators=(",", ":")) if body is not None else ""
        url = HOST + PREFIX + path + ("?" + query if query else "")
        proxy_tries = 0
        attempt = 0
        while True:
            headers = self._sign(method, path, query, body_s) if private else {}
            try:
                r = self.s.request(method, url, data=body_s or None, headers=headers, timeout=self.timeout)
            except requests.RequestException as e:
                pre_send = request_not_sent(e)
                # Local tunnel down: wait for / restart it, then retry. Safe for writes only if nothing was sent.
                if self.net["proxy"] and pre_send and proxy_tries < self.PROXY_RETRIES and \
                        (method == "GET" or method in ("POST", "DELETE", "PUT")):
                    proxy_tries += 1
                    self._on_proxy_down(method, path, e, proxy_tries)
                    continue
                if method == "GET" and attempt < retries:
                    attempt += 1
                    time.sleep(attempt)
                    continue
                raise GateError(0, f"{'not sent' if pre_send else 'sent/unknown'}: {e!r}")
            if r.status_code == 429 or (r.status_code >= 500 and method == "GET"):
                if attempt < retries:
                    attempt += 1
                    time.sleep(attempt)
                    continue
            if r.status_code >= 400:
                try:
                    raise GateError(r.status_code, r.json())
                except ValueError:
                    raise GateError(r.status_code, r.text)
            return r.json() if r.text else None

    # ---- public ----
    def tickers(self):
        return self.request("GET", f"/futures/{self.settle}/tickers")

    def contracts(self, refresh=False):
        if self._contracts is None or refresh:
            self._contracts = {c["name"]: c for c in self.request("GET", f"/futures/{self.settle}/contracts")}
        return self._contracts

    def contract(self, name):
        return self.contracts().get(name)

    def candles(self, contract, interval="1h", limit=300):
        rows = self.request("GET", f"/futures/{self.settle}/candlesticks",
                            {"contract": contract, "interval": interval, "limit": min(limit, 2000)})
        return [{"t": int(r["t"]), "o": float(r["o"]), "h": float(r["h"]), "l": float(r["l"]),
                 "c": float(r["c"]), "v": float(r.get("v", 0))} for r in rows]

    def ticker(self, contract):
        rows = self.request("GET", f"/futures/{self.settle}/tickers", {"contract": contract})
        return rows[0] if rows else None

    # ---- private read ----
    def account(self):
        return self.request("GET", f"/futures/{self.settle}/accounts", private=True)

    def positions(self, holding=True):
        params = {"holding": "true"} if holding else None
        return self.request("GET", f"/futures/{self.settle}/positions", params, private=True)

    def open_orders(self, contract=None):
        p = {"status": "open"}
        if contract:
            p["contract"] = contract
        return self.request("GET", f"/futures/{self.settle}/orders", p, private=True)

    def price_orders(self, status="open", contract=None):
        p = {"status": status}
        if contract:
            p["contract"] = contract
        return self.request("GET", f"/futures/{self.settle}/price_orders", p, private=True)

    def position_close_history(self, start=None, end=None, limit=100):
        p = {"limit": limit}
        if start:
            p["from"] = int(start)
        if end:
            p["to"] = int(end)
        return self.request("GET", f"/futures/{self.settle}/position_close", p, private=True)

    def account_book(self, start=None, end=None, limit=100, type_=None):
        p = {"limit": limit}
        if start:
            p["from"] = int(start)
        if end:
            p["to"] = int(end)
        if type_:
            p["type"] = type_
        return self.request("GET", f"/futures/{self.settle}/account_book", p, private=True)

    # ---- private write (live only) ----
    def set_dual_leverage(self, contract, leverage):
        return self.request("POST", f"/futures/{self.settle}/dual_comp/positions/{contract}/leverage",
                            {"leverage": str(leverage)}, private=True)

    def update_dual_margin(self, contract, side, change):
        """Add (change>0) / remove isolated margin on a dual-mode position. side: long|short."""
        return self.request("POST", f"/futures/{self.settle}/dual_comp/positions/{contract}/margin",
                            {"change": str(change), "dual_side": f"dual_{side}"}, private=True)

    def place_order(self, order: dict):
        return self.request("POST", f"/futures/{self.settle}/orders", body=order, private=True)

    def place_price_order(self, order: dict):
        return self.request("POST", f"/futures/{self.settle}/price_orders", body=order, private=True)

    def cancel_price_order(self, order_id):
        return self.request("DELETE", f"/futures/{self.settle}/price_orders/{order_id}", private=True)

    # ---- diagnostics ----
    def egress_info(self, url="https://ipinfo.io/json"):
        r = self.s.get(url, timeout=self.timeout)
        r.raise_for_status()
        return r.json()
