"""Offline tests for the zero-AI runner: parsers, dedupe, lock, schedule."""
from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bin"))

def load_runner():
    path = ROOT / "bin" / "zero_ai_runner.py"
    spec = importlib.util.spec_from_file_location("zero_ai_runner", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


Z = load_runner()


class SignalDedupeTests(unittest.TestCase):
    def test_only_unreported_signals_count_as_new(self):
        reported = {("DOGE_USDT", "long", "2026-12-01 10:00")}
        payload = {"signals": [
            {"contract": "DOGE_USDT", "side": "long", "bar_time": "2026-12-01 10:00", "entry": 0.06},
            {"contract": "SOL_USDT", "side": "long", "bar_time": "2026-12-01 10:00", "entry": 73.6},
        ]}
        new = Z.new_signals_from_scan(payload, reported)
        self.assertEqual(len(new), 1)
        self.assertEqual(new[0]["contract"], "SOL_USDT")

    def test_append_reported_is_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "last_reported.json"
            sigs = [{"contract": "AAA_USDT", "side": "short", "bar_time": "2026-12-01 09:00"}]
            self.assertEqual(Z.append_reported(sigs, path=path, reported_at="t1"), 1)
            self.assertEqual(Z.append_reported(sigs, path=path, reported_at="t2"), 0)
            data = json.loads(path.read_text())
            self.assertEqual(len(data["reported"]), 1)


class TradeClassifyTests(unittest.TestCase):
    def test_noop_precheck_is_silent(self):
        payload = {
            "mode": "dry_run",
            "entries": [
                {"contract": "FOO_USDT", "status": "skipped", "reason": "entered this bar already"},
            ],
            "actions": [
                {"contract": "MMT_USDT", "action": "leave_external"},
                {"contract": "DOGE_USDT", "action": "breakeven_wait", "reason": "last not beyond BE"},
            ],
        }
        self.assertEqual(Z.classify_trade(payload), [])

    def test_fill_reject_and_manage_are_events(self):
        payload = {
            "entries": [
                {"contract": "SOL_USDT", "status": "open", "plan": {"side": "long"}},
                {"contract": "RE_USDT", "status": "entry_failed", "error": "403"},
                {"contract": "VANA_USDT", "status": "blocked", "reason": "RISK_CHECK"},
            ],
            "actions": [
                {"contract": "DOGE_USDT", "action": "move_stop_to_breakeven"},
                {"contract": "BTC_USDT", "action": "partial_tp_state_closed"},
                {"contract": "VVV_USDT", "action": "close", "reason": "trend flipped up"},
            ],
        }
        ev = Z.classify_trade(payload)
        kinds = {(e["kind"], e["status"], e["contract"]) for e in ev}
        self.assertIn(("entry", "open", "SOL_USDT"), kinds)
        self.assertIn(("entry", "entry_failed", "RE_USDT"), kinds)
        self.assertIn(("entry", "blocked", "VANA_USDT"), kinds)
        self.assertIn(("action", "move_stop_to_breakeven", "DOGE_USDT"), kinds)
        self.assertIn(("action", "partial_tp_state_closed", "BTC_USDT"), kinds)
        self.assertIn(("action", "close", "VVV_USDT"), kinds)
        self.assertEqual(len(ev), 6)


class RiskDedupeTests(unittest.TestCase):
    def test_clear_is_silent(self):
        should, why = Z.risk_should_post(0, {"alerts": [], "actions": []}, None, time.time(), 1800)
        self.assertFalse(should)
        self.assertEqual(why, "clear")

    def test_alert_posts_then_dedupes(self):
        payload = {"alerts": ["VVV_USDT only 2.7% from liquidation"], "actions": [], "halted": False}
        t0 = 1_000_000.0
        should, why = Z.risk_should_post(2, payload, None, t0, 1800)
        self.assertTrue(should)
        self.assertEqual(why, "alert")
        fp = Z.fingerprint({"exit": 2, "alerts": payload["alerts"], "actions": [], "halted": False})
        last = {"fingerprint": fp, "last_posted_ts": t0}
        should2, why2 = Z.risk_should_post(2, payload, last, t0 + 60, 1800)
        self.assertFalse(should2)
        self.assertTrue(why2.startswith("deduped:"))
        should3, why3 = Z.risk_should_post(2, payload, last, t0 + 1801, 1800)
        self.assertTrue(should3)
        self.assertEqual(why3, "alert")

    def test_new_action_always_posts(self):
        payload = {"alerts": ["near liq"], "actions": [{"action": "reduce", "contract": "VVV_USDT", "ok": True}],
                   "halted": False}
        fp = Z.fingerprint({"exit": 2, "alerts": ["near liq"], "actions": [], "halted": False})
        last = {"fingerprint": fp, "last_posted_ts": time.time()}
        should, why = Z.risk_should_post(2, payload, last, time.time(), 1800)
        self.assertTrue(should)
        self.assertEqual(why, "actions")

    def test_hard_error_posts(self):
        should, why = Z.risk_should_post(1, None, None, time.time(), 1800)
        self.assertTrue(should)
        self.assertEqual(why, "error")

    def test_halt_posts(self):
        should, why = Z.risk_should_post(2, {"alerts": ["DAILY LOSS"], "actions": [], "halted": True},
                                        None, time.time(), 1800)
        self.assertTrue(should)
        self.assertEqual(why, "halt")


class ExtractJsonTests(unittest.TestCase):
    def test_plain_object(self):
        self.assertEqual(Z.extract_json('{"a": 1}')["a"], 1)

    def test_prefixed_logs(self):
        text = "ensure-tunnel: ok\n{\n  \"equity\": 45.8\n}\n"
        self.assertEqual(Z.extract_json(text)["equity"], 45.8)

    def test_empty(self):
        self.assertIsNone(Z.extract_json(""))
        self.assertIsNone(Z.extract_json("not json at all"))


class ScheduleTests(unittest.TestCase):
    def test_due_jobs_at_key_minutes(self):
        from datetime import timezone, timedelta
        tz = timezone(timedelta(hours=8))
        def dt(h, m):
            return datetime(2026, 12, 1, h, m, tzinfo=tz)
        state = {"has_open_positions": True, "positions_ts": time.time()}
        self.assertIn("risk", Z.due_jobs(dt(11, 0), dict(state)))
        self.assertIn("pipeline", Z.due_jobs(dt(11, 1), dict(state)))
        self.assertNotIn("pipeline", Z.due_jobs(dt(11, 15), dict(state)))
        self.assertIn("manage", Z.due_jobs(dt(11, 16), dict(state), force_manage=True))
        self.assertIn("manage", Z.due_jobs(dt(11, 31), dict(state), force_manage=True))
        self.assertIn("manage", Z.due_jobs(dt(11, 46), dict(state), force_manage=True))
        # :15 is risk only, not manage (offset to :16 so we don't pile up on risk)
        jobs_15 = Z.due_jobs(dt(11, 15), dict(state), force_manage=True)
        self.assertIn("risk", jobs_15)
        self.assertNotIn("manage", jobs_15)
        # no manage when explicitly no positions
        skipped_state = dict(state)
        jobs = Z.due_jobs(dt(11, 16), skipped_state, force_manage=False)
        self.assertNotIn("manage", jobs)
        self.assertEqual(skipped_state.get("last_manage_minute"), "2026-12-01 11:16")
        # already-ran minute is not due again
        st = {"last_risk_minute": "2026-12-01 11:00"}
        self.assertNotIn("risk", Z.due_jobs(dt(11, 0), st))


class LockAndWebhookTests(unittest.TestCase):
    def test_nonblocking_lock_conflict(self):
        with tempfile.TemporaryDirectory() as td:
            old = Z.LOCK_PATH
            Z.LOCK_PATH = Path(td) / "zero_ai.lock"
            try:
                fh = Z.acquire_lock(blocking=False)
                with self.assertRaises(Z.LockHeld):
                    Z.acquire_lock(blocking=False)
                fh.close()
                # After release, a new acquire works
                fh2 = Z.acquire_lock(blocking=False)
                fh2.close()
            finally:
                Z.LOCK_PATH = old

    def test_missing_webhook_is_logged_not_crash(self):
        with tempfile.TemporaryDirectory() as td:
            old_w, old_log, old_data = Z.WEBHOOKS_PATH, Z.LOG_FILE, Z.LOG_DIR
            Z.WEBHOOKS_PATH = Path(td) / "missing.json"
            Z.LOG_DIR = Path(td)
            Z.LOG_FILE = Path(td) / "zero_ai.log"
            try:
                status = Z.post_webhook("risk", {"job": "risk", "ts": "t"}, dry=False)
                self.assertEqual(status, "logged")
                self.assertTrue(Z.LOG_FILE.exists())
                text = Z.LOG_FILE.read_text()
                self.assertIn("NO WEBHOOK configured for risk", text)
            finally:
                Z.WEBHOOKS_PATH, Z.LOG_FILE, Z.LOG_DIR = old_w, old_log, old_data

    def test_dry_webhook_never_posts(self):
        status = Z.post_webhook("trade", {"job": "trade"}, dry=True)
        self.assertEqual(status, "dry")


class PositionsHintTests(unittest.TestCase):
    def test_fresh_state_is_trusted(self):
        st = {"has_open_positions": False, "positions_ts": time.time()}
        self.assertFalse(Z.has_open_positions(st))
        st["has_open_positions"] = True
        self.assertTrue(Z.has_open_positions(st))

    def test_stale_or_missing_fails_open(self):
        st = {"has_open_positions": False, "positions_ts": time.time() - 3600}
        self.assertTrue(Z.has_open_positions(st, now_ts=time.time()))
        self.assertTrue(Z.has_open_positions({}))

    def test_positions_from_risk(self):
        has, n = Z.positions_from_risk({"positions": [
            {"contract": "A", "size": 0},
            {"contract": "B", "size": -20},
            {"contract": "C", "size": 1},
        ]})
        self.assertTrue(has)
        self.assertEqual(n, 2)
        has, n = Z.positions_from_risk({"positions": []})
        self.assertFalse(has)
        self.assertEqual(n, 0)

class StripeHmacTests(unittest.TestCase):
    def test_exact_digest_and_header_format(self):
        secret = "whsec_test_secret"
        body = {"job": "risk", "n": 1, "ok": True}
        body_bytes = Z.encode_webhook_body(body)
        # The bytes signed must be exactly these JSON bytes.
        self.assertEqual(body_bytes, json.dumps(body, ensure_ascii=False, default=str).encode("utf-8"))
        ts = "1700000000"
        expected_digest = hmac.new(
            secret.encode("utf-8"),
            f"{ts}.".encode("utf-8") + body_bytes,
            hashlib.sha256,
        ).hexdigest()
        header = Z.stripe_signature(secret, body_bytes, ts)
        self.assertEqual(header, f"t={ts},v1={expected_digest}")
        self.assertTrue(header.startswith("t=1700000000,v1="))
        self.assertEqual(len(expected_digest), 64)
        self.assertRegex(expected_digest, r"^[0-9a-f]{64}$")

    def test_prepare_webhook_uses_same_bytes_for_hmac_and_body(self):
        with tempfile.TemporaryDirectory() as td:
            secret_path = Path(td) / "job.secret"
            # trailing newline must be stripped before signing
            secret_path.write_text("whsec_test_secret\n", encoding="utf-8")
            ep = {
                "url": "https://example.invalid/hook",
                "headers": {"Authorization": "Bearer abc", "Content-Type": "text/plain"},
                "secret_file": str(secret_path),
                "signature_header": "X-Gate-Signature",
            }
            body = {"job": "scan", "n_new": 2}
            ts = 1_700_000_000
            url, headers, body_bytes = Z.prepare_webhook(ep, body, now_ts=ts)
            self.assertEqual(url, "https://example.invalid/hook")
            self.assertEqual(headers["Content-Type"], "application/json")
            self.assertEqual(body_bytes, Z.encode_webhook_body(body))
            expected = Z.stripe_signature("whsec_test_secret", body_bytes, "1700000000")
            self.assertEqual(headers["X-Gate-Signature"], expected)
            # load_secret_file strips trailing newline
            self.assertEqual(Z.load_secret_file(secret_path), "whsec_test_secret")

    def test_signature_header_is_redacted_in_logs(self):
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer abc",
            "X-Gate-Signature": "t=1700000000,v1=" + ("ab" * 32),
        }
        redacted = Z.redact_headers(headers)
        self.assertEqual(redacted["Content-Type"], "application/json")
        self.assertEqual(redacted["Authorization"], "***REDACTED***")
        self.assertEqual(redacted["X-Gate-Signature"], "***REDACTED***")
        # the actual signature must not leak into the redacted map
        self.assertNotIn("v1=", redacted["X-Gate-Signature"])

    def test_missing_secret_file_does_not_post(self):
        with tempfile.TemporaryDirectory() as td:
            old_w, old_log, old_logdir = Z.WEBHOOKS_PATH, Z.LOG_FILE, Z.LOG_DIR
            hooks = Path(td) / "webhooks.json"
            hooks.write_text(json.dumps({
                "endpoints": {
                    "risk": {
                        "url": "https://example.invalid/hook",
                        "secret_file": str(Path(td) / "missing.secret"),
                        "signature_header": "X-Gate-Signature",
                    }
                }
            }), encoding="utf-8")
            Z.WEBHOOKS_PATH = hooks
            Z.LOG_DIR = Path(td)
            Z.LOG_FILE = Path(td) / "zero_ai.log"
            try:
                status = Z.post_webhook("risk", {"job": "risk"}, dry=False)
                self.assertEqual(status, "error:secret_file")
                self.assertIn("secret_file", Z.LOG_FILE.read_text())
            finally:
                Z.WEBHOOKS_PATH, Z.LOG_FILE, Z.LOG_DIR = old_w, old_log, old_logdir

if __name__ == "__main__":
    unittest.main()
