"""SQLite state + event log under data/."""
import json
import os
import sqlite3
import time

from .config import DATA

DB_PATH = os.path.join(DATA, "trading.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, ts REAL, kind TEXT, contract TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS signals (id INTEGER PRIMARY KEY, ts REAL, contract TEXT, side TEXT, entry REAL,
    stop REAL, tp REAL, reason TEXT, params TEXT);
CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY, ts REAL, mode TEXT, contract TEXT, side TEXT,
    size INTEGER, leverage INTEGER, entry REAL, stop REAL, tp REAL, risk_usdt REAL, status TEXT,
    gate_order_id TEXT, sl_order_id TEXT, tp_order_id TEXT, raw TEXT);
CREATE TABLE IF NOT EXISTS daily_state (day TEXT PRIMARY KEY, start_equity REAL, halted INTEGER DEFAULT 0,
    halt_reason TEXT, updated REAL);
CREATE TABLE IF NOT EXISTS equity (ts REAL, equity REAL, available REAL, upnl REAL);
CREATE TABLE IF NOT EXISTS trade_state (id INTEGER PRIMARY KEY, ts REAL, contract TEXT, side TEXT, entry REAL,
    filled INTEGER, tp1_size INTEGER, tp2_size INTEGER, tp1_px REAL, tp2_px REAL, stop_px REAL, sl_id TEXT,
    tp1_id TEXT, tp2_id TEXT, gate_order_id TEXT, breakeven_done INTEGER DEFAULT 0, be_stop_px REAL, be_stop_id TEXT,
    status TEXT DEFAULT 'open', note TEXT, updated REAL);
CREATE TABLE IF NOT EXISTS postmortems (key TEXT PRIMARY KEY, contract TEXT, side TEXT, close_ts REAL,
    status TEXT, attempts INTEGER DEFAULT 0, http_status TEXT, last_error TEXT, posted_ts REAL, updated REAL);
CREATE TABLE IF NOT EXISTS param_changes (id INTEGER PRIMARY KEY, ts REAL, old TEXT, new TEXT,
    old_score REAL, new_score REAL, adopted INTEGER, note TEXT);
CREATE TABLE IF NOT EXISTS signal_decisions (
    id INTEGER PRIMARY KEY, ts REAL, mode TEXT, contract TEXT, side TEXT, bar_ts REAL,
    signal_price REAL, last_price REAL, reason TEXT, rank INTEGER, score TEXT,
    UNIQUE(contract, side, bar_ts, reason)
);
"""
DECISIONS_JSONL = "signal_decisions.jsonl"


class Store:
    def __init__(self, path=DB_PATH):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.dir = os.path.dirname(path)

    def event(self, kind, contract=None, **data):
        self.db.execute("INSERT INTO events(ts,kind,contract,data) VALUES(?,?,?,?)",
                        (time.time(), kind, contract, json.dumps(data, default=str)))
        self.db.commit()

    def signal(self, s, params):
        self.db.execute("INSERT INTO signals(ts,contract,side,entry,stop,tp,reason,params) VALUES(?,?,?,?,?,?,?,?)",
                        (time.time(), s["contract"], s["side"], s["entry"], s["stop"], s["tp"], s["reason"],
                         json.dumps(params)))
        self.db.commit()

    def order(self, mode, plan, status, gate_id=None, sl_id=None, tp_id=None, raw=None):
        self.db.execute(
            "INSERT INTO orders(ts,mode,contract,side,size,leverage,entry,stop,tp,risk_usdt,status,gate_order_id,"
            "sl_order_id,tp_order_id,raw) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (time.time(), mode, plan["contract"], plan["side"], plan["size"], plan["leverage"], plan["entry"],
             plan["stop"], plan["tp"], plan["risk_usdt"], status, gate_id, sl_id, tp_id,
             json.dumps(raw, default=str) if raw is not None else None))
        self.db.commit()
        rec = {"ts": time.time(), "mode": mode, "status": status, "gate_order_id": gate_id, "sl_order_id": sl_id,
               "tp_order_id": tp_id, **{k: plan.get(k) for k in ("contract", "side", "size", "leverage", "entry",
                                                                  "stop", "tp", "risk_usdt", "notional", "margin")}}
        if plan.get("partial_tp"):
            rec["partial_tp"] = plan["partial_tp"]
        with open(os.path.join(self.dir, "trades.jsonl"), "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")

    # ---- partial take-profit trade state ----
    def trade_state_add(self, **kw):
        kw.setdefault("ts", time.time())
        kw["updated"] = time.time()
        cols = ",".join(kw)
        cur = self.db.execute(f"INSERT INTO trade_state({cols}) VALUES({','.join('?' * len(kw))})",
                              [str(v) if k.endswith("_id") and v is not None else v for k, v in kw.items()])
        self.db.commit()
        return cur.lastrowid

    def trade_state_update(self, row_id, **kw):
        kw["updated"] = time.time()
        sets = ",".join(f"{k}=?" for k in kw)
        self.db.execute(f"UPDATE trade_state SET {sets} WHERE id=?",
                        [str(v) if k.endswith("_id") and v is not None else v for k, v in kw.items()] + [row_id])
        self.db.commit()

    def trade_states_open(self):
        return self.query("SELECT * FROM trade_state WHERE status='open' ORDER BY ts")

    def trade_log(self, **rec):
        """Append a non-entry trade record (partial exits, stop moves, closes) to trades.jsonl."""
        rec = {"ts": time.time(), **rec}
        with open(os.path.join(self.dir, "trades.jsonl"), "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")

    def set_order_status(self, row_id, status):
        self.db.execute("UPDATE orders SET status=? WHERE id=?", (status, row_id))
        self.db.commit()

    # ---- postmortem webhook dedupe ----
    def postmortem_get(self, key):
        r = self.db.execute("SELECT * FROM postmortems WHERE key=?", (key,)).fetchone()
        return dict(r) if r else None

    def postmortem_put(self, key, **kw):
        kw["updated"] = time.time()
        if self.postmortem_get(key) is None:
            cols = ["key"] + list(kw)
            self.db.execute(f"INSERT INTO postmortems({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                            [key] + list(kw.values()))
        else:
            self.db.execute(f"UPDATE postmortems SET {','.join(f'{k}=?' for k in kw)} WHERE key=?",
                            list(kw.values()) + [key])
        self.db.commit()

    def get_day(self, day):
        r = self.db.execute("SELECT * FROM daily_state WHERE day=?", (day,)).fetchone()
        return dict(r) if r else None

    def init_day(self, day, start_equity):
        self.db.execute("INSERT OR IGNORE INTO daily_state(day,start_equity,halted,updated) VALUES(?,?,0,?)",
                        (day, start_equity, time.time()))
        self.db.commit()
        return self.get_day(day)

    def halt_day(self, day, reason):
        self.db.execute("UPDATE daily_state SET halted=1, halt_reason=?, updated=? WHERE day=?",
                        (reason, time.time(), day))
        self.db.commit()

    def equity_snapshot(self, eq, avail, upnl):
        self.db.execute("INSERT INTO equity VALUES(?,?,?,?)", (time.time(), eq, avail, upnl))
        self.db.commit()

    def param_change(self, old, new, old_score, new_score, adopted, note):
        self.db.execute("INSERT INTO param_changes(ts,old,new,old_score,new_score,adopted,note) VALUES(?,?,?,?,?,?,?)",
                        (time.time(), json.dumps(old), json.dumps(new), old_score, new_score, int(adopted), note))
        self.db.commit()
        with open(os.path.join(self.dir, "param_changes.jsonl"), "a") as f:
            f.write(json.dumps({"ts": time.time(), "adopted": adopted, "old_score": old_score,
                                "new_score": new_score, "old": old, "new": new, "note": note}) + "\n")

    def record_decision(self, *, mode, contract, side, reason, bar_ts=None, signal_price=None,
                        last_price=None, rank=None, score=None, ts=None):
        """Log a skip (or non-entry) once per (contract, side, bar_ts, reason). Returns True if new."""
        ts = time.time() if ts is None else ts
        score_s = json.dumps(score, default=str) if score is not None and not isinstance(score, str) else score
        try:
            self.db.execute(
                "INSERT INTO signal_decisions(ts,mode,contract,side,bar_ts,signal_price,last_price,reason,rank,score) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (ts, mode, contract, side, bar_ts, signal_price, last_price, reason, rank, score_s))
            self.db.commit()
        except sqlite3.IntegrityError:
            return False
        rec = {"ts": ts, "mode": mode, "contract": contract, "side": side, "bar_ts": bar_ts,
               "signal_price": signal_price, "last_price": last_price, "reason": reason,
               "rank": rank, "score": score if not isinstance(score, str) else None}
        if isinstance(score, str):
            try:
                rec["score"] = json.loads(score)
            except Exception:
                rec["score"] = score
        with open(os.path.join(self.dir, DECISIONS_JSONL), "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
        return True

    def decisions_since(self, since_ts):
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM signal_decisions WHERE ts>=? ORDER BY ts, id", (since_ts,))]

    def query(self, sql, args=()):
        return [dict(r) for r in self.db.execute(sql, args).fetchall()]
