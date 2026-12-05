"""External idea sources -> data/watchlist.json. Currently: michill.ai public dashboard JSON."""
import json
import os
import time

import requests

from .config import WATCHLIST_PATH


def _load():
    try:
        with open(WATCHLIST_PATH) as f:
            return json.load(f)
    except FileNotFoundError:
        return {"items": []}


def _save(d):
    tmp = WATCHLIST_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, WATCHLIST_PATH)


def upsert(items, source):
    """Replace this source's items; keep manual/other-source items. Drops expired ones."""
    d, now = _load(), time.time()
    keep = [x for x in d["items"] if x.get("source") != source and (not x.get("expires_ts") or x["expires_ts"] > now)]
    d["items"] = keep + items
    d["updated"] = now
    _save(d)
    return d


def add_manual(symbol, source="manual", note="", ttl_hours=72):
    d, now = _load(), time.time()
    sym = symbol.upper()
    d["items"] = [x for x in d["items"] if not (x["symbol"] == sym and x.get("source") == source)]
    d["items"].append({"symbol": sym, "source": source, "note": note, "added_ts": now,
                       "expires_ts": now + ttl_hours * 3600 if ttl_hours else None})
    _save(d)
    return d


def remove(symbol):
    d = _load()
    d["items"] = [x for x in d["items"] if x["symbol"] != symbol.upper()]
    _save(d)
    return d


def fetch_michill(cfg):
    sc = cfg["sources"]["michill"]
    r = requests.get(sc["url"], headers={"User-Agent": "Mozilla/5.0 gatebot"}, timeout=30)
    r.raise_for_status()
    d = r.json()
    blocked = {x["ticker"].upper() for s in sc["exclude_sections"] for x in d.get(s) or []}
    now, items, seen = time.time(), [], set()
    for sec in sc["sections"]:
        for x in d.get(sec) or []:
            t = x["ticker"].upper()
            stage = x.get("stageCode") or x.get("currentStageCode")
            if t in seen or t in blocked or stage not in sc["allowed_stages"]:
                continue
            seen.add(t)
            m = x.get("market") or {}
            items.append({"symbol": t, "source": "michill.ai", "section": sec, "stage": stage,
                          "direction_bias": x.get("directionCode"), "score": x.get("primaryOpportunityScore"),
                          "heat": x.get("heatScore"), "change_24h_pct": m.get("priceChangePercent"),
                          "funding": m.get("fundingRate"), "note": (x.get("why") or "")[:200],
                          "added_ts": now, "expires_ts": now + sc["ttl_hours"] * 3600})
    upsert(items, "michill.ai")
    return {"generatedAt": d.get("generatedAt"), "imported": items, "excluded": sorted(blocked)}


def refresh_all(cfg):
    out = {}
    if cfg.get("sources", {}).get("michill", {}).get("enabled"):
        try:
            out["michill.ai"] = fetch_michill(cfg)
        except Exception as e:
            out["michill.ai"] = {"error": str(e)}
    if cfg.get("sources", {}).get("telegram", {}).get("enabled"):
        try:
            for k, v in fetch_telegram(cfg).items():
                out[f"tg:{k}"] = v
        except Exception as e:
            out["telegram"] = {"error": str(e)}
    return out


# ---------------- Telegram (no login: public web preview / per-post embeds) ----------------
import html as _html
import re as _re
from concurrent.futures import ThreadPoolExecutor as _TPE
from datetime import datetime as _dt

from .config import DATA

TG_STATE = os.path.join(DATA, "tg_state.json")
_UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) gatebot"}
_MSG_TEXT = _re.compile(r'class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', _re.S)
_DATE = _re.compile(r'datetime="([^"]+)"')
_CASHTAG = _re.compile(r"\$([A-Za-z][A-Za-z0-9]{1,14})(?![A-Za-z0-9])")
_PAIR = _re.compile(r"(?<![A-Za-z0-9])([A-Za-z0-9]{2,15})\s?[/_-]?\s?USDT(?![A-Za-z0-9])", _re.I)
_BARE = _re.compile(r"(?<![A-Za-z0-9$])([A-Z][A-Z0-9]{2,11})(?![A-Za-z0-9])")
_EVM = _re.compile(r"0x[a-fA-F0-9]{40}")
_STOP = {"USD", "USDT", "USDC", "CEO", "ETF", "API", "DEX", "CEX", "ATH", "ATL", "TVL", "APY", "APR", "NFT", "KOL",
         "AMA", "FOMO", "FUD", "DYOR", "NFA", "IDO", "ICO", "TGE", "CA", "OI", "PNL", "ROI", "UTC", "GMT", "LONG",
         "SHORT", "BUY", "SELL", "TP", "SL", "THE", "AND", "FOR", "NOT", "YOU", "ALL", "NEW", "NOW", "OUT", "TOP",
         "HOT", "BIG", "LOW", "HIGH", "TODO", "WEB", "APP", "BSC", "ETH2", "SOL2", "MEXC", "OKX", "BINANCE", "GATE",
         "BYBIT", "BITGET", "UPBIT", "HTX", "X", "AI", "OK", "VIP", "DM", "TG", "PS", "USA", "SEC", "FED", "CPI"}


def _text(fragment):
    s = _re.sub(r"<br\s*/?>", "\n", fragment)
    return _html.unescape(_re.sub(r"<[^>]+>", " ", s)).strip()


def _ts(s):
    return _dt.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def extract_tickers(text, bases):
    """Return {BASE: how} for tickers that exist as Gate USDT perps. bases = set of base symbols."""
    found = {}
    for m in _CASHTAG.findall(text):
        found.setdefault(m.upper(), "cashtag")
    for m in _PAIR.findall(text):
        found.setdefault(m.upper(), "pair")
    for m in _BARE.findall(text):
        if m not in _STOP:
            found.setdefault(m, "bare")
    return {b: how for b, how in found.items() if b in bases and b not in _STOP}


def _get(url, timeout=15):
    r = requests.get(url, headers=_UA, timeout=timeout, allow_redirects=True)
    return r.url, r.text


def _channel_preview(name, since):
    """Public channels: https://t.me/s/<name>, paginated with ?before=. Returns (ok, posts)."""
    url, page = _get(f"https://t.me/s/{name}")
    if "/s/" not in url or "tgme_widget_message_wrap" not in page:
        return False, []
    posts, pages = [], 0
    while True:
        chunks = page.split('<div class="tgme_widget_message_wrap')[1:]
        oldest_id = None
        for ch in chunks:
            idm = _re.search(r'data-post="[^/]+/(\d+)"', ch)
            dm = _DATE.search(ch)
            if not (idm and dm):
                continue
            pid, ts = int(idm.group(1)), _ts(dm.group(1))
            oldest_id = pid if oldest_id is None else min(oldest_id, pid)
            tm = _MSG_TEXT.search(ch)
            if ts >= since and tm:
                posts.append({"id": pid, "ts": ts, "text": _text(tm.group(1))})
        pages += 1
        first_ts = min((_ts(d) for d in _DATE.findall(page)), default=0)
        if first_ts < since or oldest_id is None or pages >= 5:
            break
        _, page = _get(f"https://t.me/s/{name}?before={oldest_id}")
    return True, posts


def _embed(name, pid):
    """One post via embed widget (works for public groups too). Returns None if not found."""
    try:
        _, t = _get(f"https://t.me/{name}/{pid}?embed=1&mode=tme", timeout=10)
    except requests.RequestException:
        return {"id": pid, "error": True}
    if "Post not found" in t or "tgme_widget_message_error" in t:
        return None
    dm = _DATE.search(t)
    tm = _MSG_TEXT.search(t)
    return {"id": pid, "ts": _ts(dm.group(1)) if dm else 0, "text": _text(tm.group(1)) if tm else ""}


def _latest_id(name, start, window=6):
    """Find the newest existing post id >= start tolerating gaps (deleted posts / service msgs)."""
    def any_exists(i):
        with _TPE(window) as ex:
            res = [r for r in ex.map(lambda k: _embed(name, k), range(i, i + window)) if r and not r.get("error")]
        return max((r["id"] for r in res), default=None)
    lo = any_exists(start) or start
    step = 64
    while True:
        hit = any_exists(lo + step)
        if not hit:
            break
        lo, step = hit, step * 2
    hi = lo + step
    while hi - lo > window:
        mid = (lo + hi) // 2
        hit = any_exists(mid)
        if hit:
            lo = hit
        else:
            hi = mid
    tail = [r for r in (_embed(name, k) for k in range(lo, hi + window)) if r and not r.get("error")]
    return max((r["id"] for r in tail), default=lo)


def _group_posts(name, since, state, max_msgs):
    start = state.get(name, {}).get("last_id") or 1
    latest = _latest_id(name, start)
    posts, pid = [], latest
    with _TPE(8) as ex:
        while pid > 0 and len(posts) < max_msgs:
            batch = list(ex.map(lambda k: _embed(name, k), range(pid, max(0, pid - 16), -1)))
            got = [b for b in batch if b and not b.get("error")]
            posts += [b for b in got if b["ts"] >= since and b["text"]]
            if got and min(b["ts"] for b in got) < since:
                break
            pid -= 16
    state[name] = {"last_id": latest, "checked": time.time()}
    return latest, posts


def fetch_telegram(cfg, client=None):
    """Telegram channels/groups -> watchlist (source tg:<name>), no login."""
    from .client import GateClient
    tc = cfg["sources"]["telegram"]
    client = client or GateClient(live=False)
    bases = {n[:-5] for n, c in client.contracts().items() if n.endswith("_USDT")
             and (c.get("contract_type") or "") not in cfg["universe"].get("exclude_contract_types", [])}
    try:
        state = json.load(open(TG_STATE))
    except (FileNotFoundError, ValueError):
        state = {}
    for name, hint in (tc.get("start_ids") or {}).items():
        state.setdefault(name, {}).setdefault("last_id", hint)
    now = time.time()
    since = now - tc["lookback_hours"] * 3600
    report = {}
    for name in tc["channels"]:
        try:
            public, posts = _channel_preview(name, since)
            kind = "channel (public preview)"
            if not public:
                latest, posts = _group_posts(name, since, state, tc["max_group_msgs"])
                kind = f"group/no preview (embed scan, latest id {latest})"
        except Exception as e:
            report[name] = {"error": str(e)}
            continue
        counts, snippets, addrs = {}, {}, 0
        for p in posts:
            addrs += len(_EVM.findall(p["text"]))
            for b, how in extract_tickers(p["text"], bases).items():
                counts[b] = counts.get(b, 0) + 1
                snippets.setdefault(b, " ".join(p["text"].split())[:160])
        min_m = tc["min_mentions_channel"] if kind.startswith("channel") else tc["min_mentions_group"]
        items = [{"symbol": b, "source": f"tg:{name}", "mentions": n, "note": snippets[b],
                  "added_ts": now, "expires_ts": now + tc["ttl_hours"] * 3600}
                 for b, n in sorted(counts.items(), key=lambda kv: -kv[1]) if n >= min_m]
        upsert(items, f"tg:{name}")
        report[name] = {"kind": kind, "posts_in_window": len(posts), "tickers": counts,
                        "imported": [x["symbol"] for x in items], "evm_addresses_seen": addrs}
    with open(TG_STATE, "w") as f:
        json.dump(state, f, indent=2)
    return report
