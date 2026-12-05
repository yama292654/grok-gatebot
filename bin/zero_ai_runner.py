#!/usr/bin/env python3
"""Zero-AI scheduler for gate-trading.

Runs scan / trade / risk-check on the box and wakes a bot via webhook only when
something actually happened (new signals, fills, rejects, manage actions, alerts,
or errors). Missing webhook config is not fatal: events are logged instead.

SAFETY
------
Do not start the live daemon while the bots' AI polling routines are still
enabled — that would double-run live trading. start-scheduler.sh requires
ZERO_AI_LIVE=1. --dry-test never places orders and never POSTs webhooks.

Schedules (Asia/Shanghai)
-------------------------
- risk:     every 5 minutes (bin/risk-check --act, or without --act in --dry-test)
- pipeline: every hour at :01 (bin/scan then bin/trade-live / trade-dry in --dry-test)
- manage:   :16 / :31 / :46, only when open positions are known or suspected
            (trade-live does partial-TP breakeven, trend-flip / max-hold exits,
            and orphan trigger cleanup — these can happen intra-bar)

Exit / event rules
------------------
- risk-check already exits 2 on alerts, 0 when clear, nonzero on hard errors.
- scan / trade typically exit 0 even on no-op; we parse --json output instead.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import hmac
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin"
DATA = ROOT / "data"
LOG_DIR = ROOT / "logs"
LOG_FILE = LOG_DIR / "zero_ai.log"
LOCK_PATH = DATA / "zero_ai.lock"
PID_PATH = DATA / "zero_ai.pid"
STATE_PATH = DATA / "zero_ai_state.json"
DEDUPE_PATH = DATA / "zero_ai_dedupe.json"
WEBHOOKS_PATH = DATA / "webhooks.json"
LAST_REPORTED_PATH = Path(os.environ.get("GATE_LAST_REPORTED") or (ROOT / "data" / "last_reported.json"))
SHANGHAI = timezone(timedelta(hours=8))

DEFAULT_COOLDOWN_SEC = 1800
DEFAULT_TIMEOUT_SEC = 15
CMD_TIMEOUT_SEC = 240
# Conservative: if we have not seen a fresh risk snapshot, assume positions exist
# so we do not skip intra-bar management (partial TP / max hold).
POSITIONS_STALE_SEC = 20 * 60

# Trade JSON "actions" that are just bookkeeping or "try again later" — no webhook.
TRADE_ACTION_SILENT = {
    "leave_external",
    "breakeven_wait",
}
# Entry statuses that are not a fill, reject, or hard skip worth waking a bot for.
TRADE_ENTRY_SILENT = {
    "skipped",
}


def now_sh() -> datetime:
    return datetime.now(SHANGHAI)


def ts_iso(dt: datetime | None = None) -> str:
    return (dt or now_sh()).isoformat(timespec="seconds")


def ensure_dirs() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    DATA.mkdir(parents=True, exist_ok=True)


def log(msg: str, **extra: Any) -> None:
    ensure_dirs()
    line = f"{ts_iso()} {msg}"
    if extra:
        safe = {k: v for k, v in extra.items() if k.lower() not in {"authorization", "token", "secret", "bearer"}}
        line += " " + json.dumps(safe, ensure_ascii=False, default=str)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    print(line, flush=True)


def load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (ValueError, OSError) as e:
        log(f"WARN could not read {path}: {e}")
        return default


def save_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    tmp.replace(path)


def load_webhooks() -> dict[str, Any]:
    cfg = load_json(WEBHOOKS_PATH, {})
    if not cfg:
        return {"timeout_sec": DEFAULT_TIMEOUT_SEC, "dedupe_cooldown_sec": DEFAULT_COOLDOWN_SEC, "endpoints": {}}
    cfg.setdefault("timeout_sec", DEFAULT_TIMEOUT_SEC)
    cfg.setdefault("dedupe_cooldown_sec", DEFAULT_COOLDOWN_SEC)
    cfg.setdefault("endpoints", {})
    return cfg


def endpoint_for(job: str) -> dict[str, Any] | None:
    ep = (load_webhooks().get("endpoints") or {}).get(job) or {}
    url = (ep.get("url") or "").strip()
    if not url:
        return None
    return ep


def redact_headers(headers: dict[str, str] | None) -> dict[str, str]:
    out = {}
    for k, v in (headers or {}).items():
        lk = k.lower()
        if (
            lk in {"authorization", "x-api-key", "x-webhook-secret", "x-signature", "x-gate-signature"}
            or "token" in lk
            or "secret" in lk
            or "signature" in lk
        ):
            out[k] = "***REDACTED***"
        else:
            out[k] = v
    return out


def encode_webhook_body(body: dict[str, Any]) -> bytes:
    """Canonical JSON bytes used both for HMAC and as the HTTP POST body."""
    return json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")


def load_secret_file(path: str | Path) -> str:
    """Read a webhook signing secret. Trailing whitespace/newlines are stripped. Never log the value."""
    return Path(path).read_text(encoding="utf-8").rstrip()


def stripe_signature(secret: str, body_bytes: bytes, ts: str) -> str:
    """Stripe-style header value: t=<unix>,v1=<hex hmac-sha256 of b'{ts}.' + body_bytes>."""
    digest = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + body_bytes, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


def prepare_webhook(ep: dict[str, Any], body: dict[str, Any], now_ts: float | None = None) -> tuple[str, dict[str, str], bytes]:
    """Build url, headers, and exact body_bytes to POST. Signs when secret_file is set."""
    url = (ep.get("url") or "").strip()
    headers = dict(ep.get("headers") or {})
    headers["Content-Type"] = "application/json"
    body_bytes = encode_webhook_body(body)
    secret_file = (ep.get("secret_file") or "").strip()
    if secret_file:
        sig_header = (ep.get("signature_header") or "").strip() or "X-Gate-Signature"
        secret = load_secret_file(secret_file)
        ts = str(int(now_ts if now_ts is not None else time.time()))
        headers[sig_header] = stripe_signature(secret, body_bytes, ts)
    return url, headers, body_bytes


# ---------------------------------------------------------------------------
# Event detection (pure; unit-tested)
# ---------------------------------------------------------------------------

def signal_key(sig: dict[str, Any]) -> tuple[str, str, str]:
    return (
        str(sig.get("contract") or ""),
        str(sig.get("side") or ""),
        str(sig.get("bar_time") or ""),
    )


def load_reported_keys(path: Path = LAST_REPORTED_PATH) -> set[tuple[str, str, str]]:
    data = load_json(path, {})
    keys: set[tuple[str, str, str]] = set()
    for item in data.get("reported") or []:
        keys.add(signal_key(item))
    return keys


def new_signals_from_scan(payload: dict[str, Any], reported: set[tuple[str, str, str]]) -> list[dict[str, Any]]:
    out = []
    for sig in payload.get("signals") or []:
        if signal_key(sig) not in reported:
            out.append(sig)
    return out


def append_reported(new_sigs: list[dict[str, Any]], path: Path = LAST_REPORTED_PATH, reported_at: str | None = None) -> int:
    """Record newly notified signals so later scans stay quiet. Returns added count."""
    if not new_sigs:
        return 0
    data = load_json(path, {"reported": []})
    items = data.setdefault("reported", [])
    have = {signal_key(x) for x in items}
    added = 0
    stamp = reported_at or now_sh().strftime("%Y-%m-%d %H:%M")
    for sig in new_sigs:
        k = signal_key(sig)
        if k in have:
            continue
        items.append({
            "contract": sig.get("contract"),
            "side": sig.get("side"),
            "bar_time": sig.get("bar_time"),
            "reported_at": stamp,
        })
        have.add(k)
        added += 1
    if added:
        path.parent.mkdir(parents=True, exist_ok=True)
        save_json(path, data)
    return added


def classify_trade(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Return notable trade events (fills, rejects, manage actions). No-op prechecks yield []."""
    events: list[dict[str, Any]] = []
    for e in payload.get("entries") or []:
        status = str(e.get("status") or "")
        if status in TRADE_ENTRY_SILENT or not status:
            continue
        events.append({
            "kind": "entry",
            "status": status,
            "contract": e.get("contract") or (e.get("plan") or {}).get("contract"),
            "reason": e.get("reason") or e.get("error"),
            "detail": e,
        })
    for a in payload.get("actions") or []:
        action = str(a.get("action") or "")
        if action in TRADE_ACTION_SILENT or not action:
            continue
        events.append({
            "kind": "action",
            "status": action,
            "contract": a.get("contract"),
            "reason": a.get("reason") or a.get("error"),
            "detail": a,
        })
    return events


def risk_should_post(exit_code: int, payload: dict[str, Any] | None, last: dict[str, Any] | None,
                     now_ts: float, cooldown_sec: int) -> tuple[bool, str]:
    """Decide whether to webhook a risk-check result. last is a dedupe record."""
    alerts = list((payload or {}).get("alerts") or [])
    actions = list((payload or {}).get("actions") or [])
    halted = bool((payload or {}).get("halted")) or bool((payload or {}).get("halt_file"))
    fp = fingerprint({"exit": exit_code, "alerts": alerts, "actions": _action_fps(actions), "halted": halted})
    if exit_code == 0 and not alerts and not actions and not halted:
        return False, "clear"
    # Always post new actions, HALT, or a new alert fingerprint.
    if actions or halted or exit_code not in (0, 2):
        reason = "actions" if actions else ("halt" if halted else "error")
        return True, reason
    if exit_code == 2 or alerts:
        if last and last.get("fingerprint") == fp:
            age = now_ts - float(last.get("last_posted_ts") or 0)
            if age < cooldown_sec:
                return False, f"deduped:{int(age)}s"
        return True, "alert"
    return False, "silent"


def _action_fps(actions: list[Any]) -> list[Any]:
    out = []
    for a in actions:
        if isinstance(a, dict):
            out.append({k: a[k] for k in ("action", "contract", "ok") if k in a})
        else:
            out.append(str(a))
    return out


def fingerprint(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def extract_json(stdout: str) -> dict[str, Any] | None:
    """Parse a --json command: whole stdout, or the last JSON object if logs were prepended."""
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        pass
    # Fallback: last complete {...} block
    end = text.rfind("}")
    start = text.find("{")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        obj = json.loads(text[start:end + 1])
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Positions hint
# ---------------------------------------------------------------------------

def trade_state_open_count(db_path: Path | None = None) -> int | None:
    path = db_path or (DATA / "trading.db")
    if not path.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            n = con.execute("SELECT COUNT(*) FROM trade_state WHERE status='open'").fetchone()[0]
            return int(n)
        finally:
            con.close()
    except sqlite3.Error:
        return None


def has_open_positions(state: dict[str, Any], now_ts: float | None = None) -> bool:
    now_ts = now_ts or time.time()
    seen_at = float(state.get("positions_ts") or 0)
    if seen_at and (now_ts - seen_at) <= POSITIONS_STALE_SEC:
        return bool(state.get("has_open_positions"))
    n = trade_state_open_count()
    if n:
        return True
    # Stale or unknown: fail open (run manage) so we don't miss a TP1 fill / max-hold.
    return True


def positions_from_risk(payload: dict[str, Any] | None) -> tuple[bool, int]:
    if not payload:
        return False, 0
    pos = payload.get("positions") or []
    n = 0
    for p in pos:
        try:
            if int(p.get("size") or 0) != 0:
                n += 1
        except (TypeError, ValueError):
            n += 1
    return n > 0, n


# ---------------------------------------------------------------------------
# Commands, lock, webhooks
# ---------------------------------------------------------------------------

class LockHeld(Exception):
    pass


def acquire_lock(blocking: bool = True, timeout: float = 60.0):
    """Context-manager-like flock. Returns an open file object that must be closed to release."""
    ensure_dirs()
    fh = open(LOCK_PATH, "a+")
    if blocking:
        deadline = time.time() + timeout
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fh
            except BlockingIOError:
                if time.time() >= deadline:
                    fh.close()
                    raise LockHeld(f"zero_ai.lock held for >{timeout}s")
                time.sleep(0.2)
    else:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except BlockingIOError:
            fh.close()
            raise LockHeld("zero_ai.lock already held")


def run_bin(args: list[str], timeout: int = CMD_TIMEOUT_SEC) -> tuple[int, str, str]:
    env = os.environ.copy()
    # Never leak secrets into command logs; we only log argv.
    log("RUN", argv=args)
    try:
        p = subprocess.run(
            args,
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        return p.returncode, p.stdout or "", p.stderr or ""
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or "") if isinstance(e.stdout, str) else (e.stdout or b"").decode(errors="replace")
        err = (e.stderr or "") if isinstance(e.stderr, str) else (e.stderr or b"").decode(errors="replace")
        return 124, out, err + f"\nTIMEOUT after {timeout}s"


def post_webhook(job: str, body: dict[str, Any], dry: bool = False) -> str:
    ep = endpoint_for(job)
    if dry:
        log(f"DRY would POST webhook/{job}", configured=bool(ep), keys=list(body.keys()))
        return "dry"
    if not ep:
        log(f"NO WEBHOOK configured for {job}; logged only")
        return "logged"
    try:
        url, headers, body_bytes = prepare_webhook(ep, body)
    except OSError as e:
        log(f"POST webhook/{job} skipped: could not read secret_file ({type(e).__name__})")
        return "error:secret_file"
    timeout = float(load_webhooks().get("timeout_sec") or DEFAULT_TIMEOUT_SEC)
    req = urllib.request.Request(url, data=body_bytes, method="POST")
    for k, v in headers.items():
        req.add_header(k, v)
    log(f"POST webhook/{job}", url=_safe_url(url), headers=redact_headers(headers), bytes=len(body_bytes))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            log(f"POST webhook/{job} -> {status}")
            return f"ok:{status}"
    except urllib.error.HTTPError as e:
        log(f"POST webhook/{job} HTTP {e.code}: {e.reason}")
        return f"http:{e.code}"
    except Exception as e:
        log(f"POST webhook/{job} failed: {type(e).__name__}: {e}")
        return f"error:{type(e).__name__}"


def _safe_url(url: str) -> str:
    # Strip userinfo if present; keep host/path.
    try:
        from urllib.parse import urlsplit, urlunsplit
        p = urlsplit(url)
        netloc = p.hostname or ""
        if p.port:
            netloc += f":{p.port}"
        return urlunsplit((p.scheme, netloc, p.path, "", ""))
    except Exception:
        return url.split("?")[0]


def update_dedupe(job: str, fingerprint_val: str, posted: bool) -> None:
    data = load_json(DEDUPE_PATH, {})
    rec = data.get(job) or {}
    if posted:
        rec = {"fingerprint": fingerprint_val, "last_posted_ts": time.time(), "count": int(rec.get("count") or 0) + 1}
    else:
        rec["skipped_ts"] = time.time()
    data[job] = rec
    save_json(DEDUPE_PATH, data)


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------

def job_risk(dry: bool, record_last_reported: bool = False) -> dict[str, Any]:
    args = [str(BIN / "risk-check"), "--json"]
    if not dry:
        args.append("--act")
    rc, out, err = run_bin(args)
    payload = extract_json(out)
    has_pos, n_pos = positions_from_risk(payload)
    state = load_json(STATE_PATH, {})
    state.update({
        "has_open_positions": has_pos,
        "n_positions": n_pos,
        "positions_ts": time.time(),
        "last_risk_at": ts_iso(),
        "last_risk_exit": rc,
    })
    save_json(STATE_PATH, state)

    alerts = list((payload or {}).get("alerts") or [])
    actions = list((payload or {}).get("actions") or [])
    dedupe = (load_json(DEDUPE_PATH, {}).get("risk") or {})
    cooldown = int(load_webhooks().get("dedupe_cooldown_sec") or DEFAULT_COOLDOWN_SEC)
    should, why = risk_should_post(rc, payload, dedupe, time.time(), cooldown)
    fp = fingerprint({"exit": rc, "alerts": alerts, "actions": _action_fps(actions),
                      "halted": bool((payload or {}).get("halted"))})
    result = {
        "job": "risk",
        "ts": ts_iso(),
        "exit_code": rc,
        "dry": dry,
        "should_post": should,
        "reason": why,
        "n_positions": n_pos,
        "alerts": alerts,
        "actions": actions,
        "halted": bool((payload or {}).get("halted")),
        "halt_file": (payload or {}).get("halt_file"),
        "equity": (payload or {}).get("equity"),
        "daily_loss_pct": (payload or {}).get("daily_loss_pct"),
        "stderr_tail": (err or "")[-2000:],
        "parse_ok": payload is not None,
    }
    if rc not in (0, 2) and payload is None:
        result["stdout_tail"] = (out or "")[-4000:]
    if should:
        dest = post_webhook("risk", result, dry=dry)
        result["webhook"] = dest
        if not dry:
            update_dedupe("risk", fp, posted=True)
    else:
        result["webhook"] = why
        log(f"risk quiet ({why})", exit_code=rc, n_positions=n_pos)
    if err and rc not in (0, 2):
        log("risk stderr", tail=err[-500:])
    return result


def job_scan(dry: bool, persist_reported: bool) -> dict[str, Any]:
    rc, out, err = run_bin([str(BIN / "scan"), "--json"])  # wrapper already adds --refresh-sources
    payload = extract_json(out)
    if payload is None and rc == 0:
        # Wrapper writes signals_latest even if we failed to parse stdout.
        payload = load_json(DATA / "signals_latest.json", None)

    source_errors = []
    # Text fallback: source errors are printed even with --json sometimes before JSON.
    for line in (out or "").splitlines() + (err or "").splitlines():
        if "[source " in line and "error:" in line:
            source_errors.append(line.strip())

    reported = load_reported_keys()
    new_sigs = new_signals_from_scan(payload or {}, reported)
    hard_error = rc != 0 or payload is None
    should = bool(new_sigs) or hard_error or bool(source_errors)
    result = {
        "job": "scan",
        "ts": ts_iso(),
        "exit_code": rc,
        "dry": dry,
        "should_post": should,
        "reason": "error" if hard_error else ("source_error" if source_errors else ("new_signals" if new_sigs else "no_new")),
        "n_signals": len((payload or {}).get("signals") or []),
        "n_new": len(new_sigs),
        "new_signals": new_sigs,
        "source_errors": source_errors,
        "scan_time": (payload or {}).get("time"),
        "stderr_tail": (err or "")[-2000:],
        "parse_ok": payload is not None,
    }
    if hard_error:
        result["stdout_tail"] = (out or "")[-4000:]
    if should:
        dest = post_webhook("scan", result, dry=dry)
        result["webhook"] = dest
        if persist_reported and new_sigs and not hard_error:
            added = append_reported(new_sigs)
            result["reported_added"] = added
    else:
        result["webhook"] = "no_new"
        log("scan quiet (no new signals)", n_signals=result["n_signals"])
    return result


def job_trade(dry: bool) -> dict[str, Any]:
    cmd = BIN / ("trade-dry" if dry else "trade-live")
    rc, out, err = run_bin([str(cmd), "--json"])
    payload = extract_json(out)
    events = classify_trade(payload or {}) if payload else []
    hard_error = rc != 0 or payload is None
    should = bool(events) or hard_error
    # After a live/dry trade, refresh position hint from the payload if present.
    if payload is not None:
        # trade output doesn't always include positions; keep existing hint unless we can infer.
        pass
    result = {
        "job": "trade",
        "ts": ts_iso(),
        "exit_code": rc,
        "dry": dry,
        "mode": (payload or {}).get("mode"),
        "gate": (payload or {}).get("gate"),
        "equity": (payload or {}).get("equity"),
        "should_post": should,
        "reason": "error" if hard_error else ("events" if events else "noop"),
        "events": events,
        "n_events": len(events),
        "n_signals": len((payload or {}).get("signals") or []),
        "stderr_tail": (err or "")[-2000:],
        "parse_ok": payload is not None,
    }
    if hard_error:
        result["stdout_tail"] = (out or "")[-4000:]
    if should:
        dest = post_webhook("trade", result, dry=dry)
        result["webhook"] = dest
        if not dry:
            fp = fingerprint([{"k": e["kind"], "s": e["status"], "c": e.get("contract")} for e in events] + [rc])
            update_dedupe("trade", fp, posted=True)
    else:
        result["webhook"] = "noop"
        log("trade quiet (no-op precheck)", mode=result.get("mode"), gate=result.get("gate"))
    return result


def job_pipeline(dry: bool, persist_reported: bool) -> dict[str, Any]:
    scan_res = job_scan(dry=dry, persist_reported=persist_reported)
    trade_res = job_trade(dry=dry)
    return {"job": "pipeline", "ts": ts_iso(), "scan": scan_res, "trade": trade_res}


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------

def minute_stamp(dt: datetime | None = None) -> str:
    d = dt or now_sh()
    return d.strftime("%Y-%m-%d %H:%M")


def due_jobs(dt: datetime, state: dict[str, Any], force_manage: bool | None = None) -> list[str]:
    """Which jobs should run at this Shanghai local time (floored to the minute)."""
    stamp = minute_stamp(dt)
    jobs = []
    m = dt.minute
    if m % 5 == 0 and state.get("last_risk_minute") != stamp:
        jobs.append("risk")
    if m == 1 and state.get("last_pipeline_minute") != stamp:
        jobs.append("pipeline")
    if m in (16, 31, 46) and state.get("last_manage_minute") != stamp:
        if force_manage is True or (force_manage is None and has_open_positions(state)):
            jobs.append("manage")
        else:
            log("manage skipped (no open positions)", minute=stamp)
            # Mark the minute so we don't re-check every tick in this minute.
            state["last_manage_minute"] = stamp
    return jobs


def mark_ran(state: dict[str, Any], job: str, dt: datetime | None = None) -> None:
    stamp = minute_stamp(dt)
    if job == "risk":
        state["last_risk_minute"] = stamp
    elif job == "pipeline":
        state["last_pipeline_minute"] = stamp
    elif job == "manage":
        state["last_manage_minute"] = stamp
    state["updated"] = ts_iso(dt)
    save_json(STATE_PATH, state)


def run_due(dry: bool, persist_reported: bool, once_all: bool = False) -> list[dict[str, Any]]:
    state = load_json(STATE_PATH, {})
    dt = now_sh()
    jobs = ["risk", "pipeline"] if once_all else due_jobs(dt, state)
    # once_all is for --dry-test: run risk + pipeline (scan+trade-dry). No manage separately.
    results = []
    for job in jobs:
        log(f"START job={job}", dry=dry)
        try:
            if job == "risk":
                results.append(job_risk(dry=dry))
            elif job == "pipeline":
                results.append(job_pipeline(dry=dry, persist_reported=persist_reported))
            elif job == "manage":
                results.append(job_trade(dry=dry))
        except Exception as e:
            log(f"ERROR job={job}: {type(e).__name__}: {e}")
            if not dry:
                post_webhook("risk" if job == "risk" else "trade" if job in {"pipeline", "manage"} else job,
                             {"job": job, "ts": ts_iso(), "exit_code": 1, "should_post": True,
                              "reason": "runner_exception", "error": f"{type(e).__name__}: {e}"},
                             dry=dry)
            results.append({"job": job, "error": f"{type(e).__name__}: {e}"})
        if not once_all:
            mark_ran(state, job, dt)
            state = load_json(STATE_PATH, state)
        log(f"END job={job}")
    if not jobs:
        log("no jobs due", minute=minute_stamp(dt))
    return results


def write_pid() -> None:
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")


def clear_pid() -> None:
    try:
        if PID_PATH.exists() and PID_PATH.read_text().strip() == str(os.getpid()):
            PID_PATH.unlink()
    except OSError:
        pass


def daemon_loop(dry: bool = False) -> int:
    if not dry and os.environ.get("ZERO_AI_LIVE") != "1":
        log("REFUSING to start live daemon: set ZERO_AI_LIVE=1 only after AI polling routines are paused.")
        return 2
    write_pid()
    log("daemon started", pid=os.getpid(), dry=dry, live=os.environ.get("ZERO_AI_LIVE"))
    stopping = {"flag": False}

    def _stop(signum, _frame):
        log(f"daemon got signal {signum}, stopping")
        stopping["flag"] = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        while not stopping["flag"]:
            try:
                fh = acquire_lock(blocking=False)
            except LockHeld:
                log("tick skipped (lock held)")
                time.sleep(5)
                continue
            try:
                run_due(dry=dry, persist_reported=not dry, once_all=False)
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                fh.close()
            # Sleep to the next 10s boundary, staying responsive to SIGTERM.
            for _ in range(10):
                if stopping["flag"]:
                    break
                time.sleep(1)
    finally:
        clear_pid()
        log("daemon stopped")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Zero-AI gate-trading scheduler")
    p.add_argument("--daemon", action="store_true", help="run forever (requires ZERO_AI_LIVE=1 unless --dry-test)")
    p.add_argument("--once", action="store_true", help="run whatever is due this minute, then exit")
    p.add_argument("--dry-test", action="store_true",
                   help="safe one-shot: risk-check without --act, scan, trade-dry; never POST webhooks; "
                        "do not write last_reported.json")
    p.add_argument("--job", choices=["risk", "scan", "trade", "pipeline", "manage"],
                   help="run a single job then exit")
    p.add_argument("--live-trade", action="store_true",
                   help="with --job/--once, allow trade-live (still refused without ZERO_AI_LIVE=1)")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    ensure_dirs()
    args = parse_args(argv)
    dry = bool(args.dry_test) or (not args.live_trade and not args.daemon)
    # --once / --job default to dry unless --live-trade and ZERO_AI_LIVE=1.
    if args.live_trade or (args.daemon and not args.dry_test):
        if os.environ.get("ZERO_AI_LIVE") != "1":
            log("REFUSING live trade/daemon: ZERO_AI_LIVE is not 1. Use --dry-test, or set the env after pausing AI routines.")
            return 2
        dry = bool(args.dry_test)

    persist = (not dry) and (not args.dry_test)

    if args.daemon:
        return daemon_loop(dry=args.dry_test)

    try:
        fh = acquire_lock(blocking=True, timeout=60)
    except LockHeld as e:
        log(str(e))
        return 3

    try:
        if args.dry_test:
            log("DRY-TEST start (risk no --act, scan, trade-dry; no webhooks, no last_reported writes)")
            results = run_due(dry=True, persist_reported=False, once_all=True)
            log("DRY-TEST done", jobs=[r.get("job") for r in results])
            # Non-zero if a hard runner/command failure happened.
            bad = False
            for r in results:
                if r.get("error"):
                    bad = True
                if r.get("job") == "risk" and r.get("exit_code") not in (0, 2, None):
                    bad = True
                if r.get("job") == "pipeline":
                    if (r.get("scan") or {}).get("exit_code") not in (0, None):
                        bad = True
                    if (r.get("trade") or {}).get("exit_code") not in (0, None):
                        bad = True
            return 1 if bad else 0
        if args.job:
            if args.job == "risk":
                job_risk(dry=dry)
            elif args.job == "scan":
                job_scan(dry=dry, persist_reported=persist)
            elif args.job in {"trade", "manage"}:
                job_trade(dry=dry)
            elif args.job == "pipeline":
                job_pipeline(dry=dry, persist_reported=persist)
            return 0
        if args.once:
            run_due(dry=dry, persist_reported=persist, once_all=False)
            return 0
        parse_args(["-h"])
        return 2
    finally:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


if __name__ == "__main__":
    sys.exit(main())
