"""HALT flag file: data/HALT exists => executor opens no new positions.
Content is JSON {reason, kind, day, timestamp}. kind=daily_loss halts auto-clear on the next Asia/Shanghai day;
any other kind (manual, risk) stays until removed with `halt --clear`."""
import json
import os

from .config import HALT_FILE, now_local, today_local


def read_halt():
    if not os.path.exists(HALT_FILE):
        return None
    try:
        with open(HALT_FILE) as f:
            return json.load(f)
    except (ValueError, OSError):
        return {"reason": "HALT file present (unparsed)", "kind": "manual"}


def write_halt(reason, kind="manual"):
    data = {"reason": reason, "kind": kind, "day": today_local(), "timestamp": now_local().isoformat()}
    tmp = HALT_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, HALT_FILE)
    return data


def clear_halt():
    if os.path.exists(HALT_FILE):
        os.remove(HALT_FILE)
        return True
    return False


def active_halt():
    """Return halt dict if active; auto-clears expired daily-loss halts."""
    h = read_halt()
    if h and h.get("kind") == "daily_loss" and h.get("day") != today_local():
        clear_halt()
        return None
    return h
