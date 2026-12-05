"""Position lifecycle bookkeeping + closed-position postmortem webhook.

after_run() is called by `risk-check --act` and `trade --live` (both hold data/orders.lock):
  1. sync_local_state: orders rows / trade_state rows whose position is gone (or was reopened later) -> 'closed';
     live 'open' orders rows whose position still exists but has no trade_state row get one (adopted).
  2. send_postmortems: every Gate position_close record (any close: stop, TP, liquidation, manual, external) is POSTed
     once to the postmortem webhook, Stripe-style signed exactly like bin/zero_ai_runner.py. Dedupe: trading.db
     table `postmortems` (key = contract|side|first_open_time|close time).
Nothing here may raise into the caller.
"""
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from .risk import pos_side

SHANGHAI = timezone(timedelta(hours=8))
REOPEN_SLACK = 120  # s: a position opened this long after a local row belongs to a newer entry
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resolve_pm(pm):
    """Merge config with env overrides. Never log url or secret values."""
    out = dict(pm or {})
    out["url"] = (os.environ.get("GATE_POSTMORTEM_URL") or out.get("url") or "").strip()
    sf = (os.environ.get("GATE_POSTMORTEM_SECRET_FILE") or out.get("secret_file") or "").strip()
    if sf and not os.path.isabs(sf):
        sf = os.path.join(REPO_ROOT, sf)
    out["secret_file"] = sf
    return out




def sh(ts):
    return datetime.fromtimestamp(float(ts), SHANGHAI).strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai") if ts else None


# ---- signing: byte-for-byte the same as zero_ai_runner.encode_webhook_body / stripe_signature ----
def encode_body(body):
    return json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")


def stripe_signature(secret, body_bytes, ts):
    digest = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + body_bytes, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


def load_secret(path):
    with open(path, encoding="utf-8") as f:
        return f.read().rstrip()


def post_signed(pm, body, opener=None, now_ts=None):
    """POST body to pm['url'] signed with pm['secret_file']. Returns (outcome, detail):
    sent | retry (not delivered: refused / DNS / 429 / 5xx) | failed (4xx) | unknown (timeout after sending)."""
    body_bytes = encode_body(body)
    ts = str(int(now_ts if now_ts is not None else time.time()))
    headers = {"Content-Type": "application/json"}
    headers[pm.get("signature_header") or "X-Gate-Signature"] = stripe_signature(load_secret(pm["secret_file"]),
                                                                                  body_bytes, ts)
    req = urllib.request.Request(pm["url"], data=body_bytes, method="POST")
    for k, v in headers.items():
        req.add_header(k, v)
    try:
        with (opener or urllib.request.urlopen)(req, timeout=float(pm.get("timeout_sec") or 10)) as resp:
            return "sent", str(getattr(resp, "status", 200))
    except urllib.error.HTTPError as e:
        return ("retry" if e.code == 429 or e.code >= 500 else "failed"), f"HTTP {e.code}"
    except urllib.error.URLError as e:
        r = getattr(e, "reason", None)
        if isinstance(r, (TimeoutError,)) or "timed out" in str(r):
            return "unknown", f"timeout: {r}"
        return "retry", f"{type(r).__name__ if r else 'URLError'}: {r}"
    except TimeoutError as e:
        return "unknown", f"timeout: {e}"
    except Exception as e:
        return "retry", f"{type(e).__name__}: {e}"


# ---- local state sync ----
def sync_local_state(store, positions):
    held = {(p["contract"], pos_side(p)): p for p in positions}
    out = {"orders_closed": [], "states_closed": [], "states_adopted": []}

    def gone(contract, side, ts):
        p = held.get((contract, side))
        return p is None or float(p.get("open_time") or 0) > float(ts) + REOPEN_SLACK

    for r in store.query("SELECT id,ts,contract,side FROM orders WHERE mode='live' AND status='open'"):
        if gone(r["contract"], r["side"], r["ts"]):
            store.set_order_status(r["id"], "closed")
            out["orders_closed"].append(r["contract"])
    for st in store.trade_states_open():
        if gone(st["contract"], st["side"], st["ts"]):
            store.trade_state_update(st["id"], status="closed", note=(st["note"] or "") + " synced_closed")
            out["states_closed"].append(st["contract"])
    have = {(st["contract"], st["side"]) for st in store.trade_states_open()}
    for r in store.query("SELECT * FROM orders WHERE mode='live' AND status='open' ORDER BY ts"):
        k = (r["contract"], r["side"])
        if k in held and k not in have:
            store.trade_state_add(ts=r["ts"], contract=r["contract"], side=r["side"], entry=r["entry"],
                                  filled=abs(int(r["size"])), tp1_size=0, tp2_size=abs(int(r["size"])),
                                  tp2_px=r["tp"], stop_px=r["stop"], sl_id=r["sl_order_id"], tp2_id=r["tp_order_id"],
                                  gate_order_id=r["gate_order_id"], note="adopted from orders (single TP)")
            have.add(k)
            out["states_adopted"].append(r["contract"])
    return out


# ---- postmortem payload ----
def close_key(c):
    return f"{c.get('contract')}|{c.get('side')}|{c.get('first_open_time')}|{c.get('time')}"


def classify_exit(c, local_ids, emergency_ids):
    text = str(c.get("text") or "")
    t = text.lower()
    if "liq" in t:
        return "liquidation"
    if t.startswith("ao-"):
        oid = text[3:]
        if oid in emergency_ids:
            return "emergency_stop_triggered"
        if oid in local_ids.get("stop", set()):
            return "stop_loss_triggered"
        if oid in local_ids.get("tp", set()):
            return "take_profit_triggered"
        return "trigger_order"
    if t.startswith("t-gb-rd"):
        return "gatebot_reduce"
    if t.startswith("t-gb-cl"):
        return "gatebot_close"
    if t.startswith("t-gb-liqx"):
        return "gatebot_liq_unsafe_exit"
    if t.startswith("t-gb"):
        return "gatebot_order"
    if t in ("app", "web", "ios", "android"):
        return f"manual_{t}"
    return text or "unknown"


def build_payload(store, c):
    contract, side = c.get("contract"), c.get("side")
    t_open, t_close = float(c.get("first_open_time") or 0), float(c.get("time") or 0)
    orders = store.query("SELECT id,ts,contract,side,size,leverage,entry,stop,tp,risk_usdt,status,gate_order_id,"
                         "sl_order_id,tp_order_id FROM orders WHERE mode='live' AND contract=? AND side=? AND ts>=? "
                         "AND ts<=?", (contract, side, t_open - 300, t_close + 60))
    states = store.query("SELECT * FROM trade_state WHERE contract=? AND side=? AND ts>=? AND ts<=?",
                         (contract, side, t_open - 300, t_close + 60))
    events = store.query("SELECT ts,kind,data FROM events WHERE contract=? AND ts>=? AND ts<=? AND kind NOT IN "
                         "('risk_check')", (contract, t_open - 300, t_close + 300))
    ids = {"stop": set(), "tp": set()}
    for o in orders:
        if o["sl_order_id"]: ids["stop"].add(str(o["sl_order_id"]))
        if o["tp_order_id"]: ids["tp"].add(str(o["tp_order_id"]))
    for s in states:
        for k in ("sl_id", "be_stop_id"):
            if s.get(k): ids["stop"].add(str(s[k]))
        for k in ("tp1_id", "tp2_id"):
            if s.get(k): ids["tp"].add(str(s[k]))
    emergency = set()
    for e in events:
        if e["kind"] == "emergency_stop":
            try:
                emergency.add(str(json.loads(e["data"])["res"]["id"]))
            except Exception:
                pass
    long_px, short_px = c.get("long_price"), c.get("short_price")
    entry, exit_ = (long_px, short_px) if side == "long" else (short_px, long_px)
    return {
        "event": "position_closed",
        "dedupe_key": close_key(c),
        "contract": contract, "side": side,
        "source": "gatebot" if (orders or states) else "external",
        "open_time_sh": sh(t_open), "close_time_sh": sh(t_close),
        "hold_seconds": int(t_close - t_open) if t_open and t_close else None,
        "leverage": c.get("leverage") or c.get("lever"),
        "size": c.get("accum_size"), "max_size": c.get("max_size"),
        "entry_fill": entry, "exit_fill": exit_,
        "pnl_usdt": c.get("pnl"),
        "pnl_breakdown": {"pnl": c.get("pnl_pnl"), "fee": c.get("pnl_fee"), "fund": c.get("pnl_fund")},
        "close_text": c.get("text"),
        "exit_reason": classify_exit(c, ids, emergency),
        "local_orders": orders, "trade_state": states,
        "local_events": [{"time_sh": sh(e["ts"]), "kind": e["kind"], "data": (e["data"] or "")[:600]} for e in events],
        "gate_record": c,
        "lessons_path": os.path.join(REPO_ROOT, "data", "lessons.jsonl"),
    }


def send_postmortems(client, store, cfg, opener=None, now=None):
    pm = resolve_pm(cfg.get("postmortem") or {})
    if not pm.get("enabled") or not pm.get("url"):
        return {"skipped": "postmortem disabled"}
    if os.environ.get("GATEBOT_POSTMORTEM_DISABLE") == "1" and opener is None:  # tests / manual runs
        return {"skipped": "GATEBOT_POSTMORTEM_DISABLE=1"}
    now = now or time.time()
    out = {"sent": [], "retry": [], "failed": [], "unknown": []}
    try:
        closes = client.position_close_history(now - float(pm.get("lookback_hours", 72)) * 3600, now)
    except Exception as e:
        return {"error": f"position_close: {e}"}
    max_attempts = int(pm.get("max_attempts", 5))
    for c in sorted(closes or [], key=lambda x: float(x.get("time") or 0)):
        key = close_key(c)
        rec = store.postmortem_get(key)
        if rec and (rec["status"] in ("sent", "seeded", "failed", "unknown") or rec["attempts"] >= max_attempts):
            continue
        attempts = (rec["attempts"] if rec else 0) + 1
        try:
            body = build_payload(store, c)
            outcome, detail = post_signed(pm, body, opener=opener)
        except Exception as e:  # secret missing, bad record, ... : never raise into risk-check / trade
            outcome, detail = "retry", f"{type(e).__name__}: {e}"
        status = outcome if outcome != "retry" or attempts < max_attempts else "failed"
        store.postmortem_put(key, contract=c.get("contract"), side=c.get("side"), close_ts=float(c.get("time") or 0),
                             status=status, attempts=attempts, http_status=detail if outcome == "sent" else None,
                             last_error=None if outcome == "sent" else detail,
                             posted_ts=time.time() if outcome == "sent" else None)
        store.event("postmortem_" + status, c.get("contract"), key=key, detail=detail)
        out.setdefault(status, []).append(key)
    return {k: v for k, v in out.items() if v}


def seed_existing(client, store, cfg, now=None):
    """Mark every close already in Gate's history as handled without posting (used once at deploy)."""
    pm = resolve_pm(cfg.get("postmortem") or {})
    now = now or time.time()
    seeded = []
    for c in client.position_close_history(now - float(pm.get("lookback_hours", 72)) * 3600, now) or []:
        if not store.postmortem_get(close_key(c)):
            store.postmortem_put(close_key(c), contract=c.get("contract"), side=c.get("side"),
                                 close_ts=float(c.get("time") or 0), status="seeded", attempts=0)
            seeded.append(close_key(c))
    return seeded


def after_run(client, store, cfg, positions, live=True, opener=None):
    if not live:
        return {"skipped": "not live"}
    res = {}
    try:
        res["sync"] = sync_local_state(store, positions)
    except Exception as e:
        res["sync_error"] = f"{type(e).__name__}: {e}"
    try:
        res["postmortem"] = send_postmortems(client, store, cfg, opener=opener)
    except Exception as e:
        res["postmortem_error"] = f"{type(e).__name__}: {e}"
    return res
