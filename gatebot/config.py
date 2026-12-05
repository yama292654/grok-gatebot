"""Config loading. Hard caps are clamped to absolute ceilings in code."""
import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
def _resolve_config_path():
    preferred = os.path.join(ROOT, "config.yaml")
    example = os.path.join(ROOT, "config.example.yaml")
    if os.path.isfile(preferred):
        return preferred
    return example


CONFIG_PATH = _resolve_config_path()
PARAMS_PATH = os.path.join(DATA, "params.json")
TUNE_LOG = os.path.join(DATA, "tune_log.jsonl")
WATCHLIST_PATH = os.path.join(DATA, "watchlist.json")
HALT_FILE = os.path.join(DATA, "HALT")  # exists => no new positions (JSON reason+timestamp)
SIGNALS_LATEST = os.path.join(DATA, "signals_latest.json")
SIGNAL_MAX_AGE_SEC = 20 * 60
TZ = timezone(timedelta(hours=8))       # Asia/Shanghai

# Absolute ceilings. Nothing (config, params, tuning) can exceed these.
ABSOLUTE_MAX_LEVERAGE = 20
ABSOLUTE_DAILY_LOSS = 0.15
ABSOLUTE_RISK_MIN = 0.03
ABSOLUTE_RISK_MAX = 0.05

# Bounds the tuner may search within (risk_pct is additionally clamped by caps).
TUNABLE_BOUNDS = {
    "ema_fast": (5, 50), "ema_slow": (20, 200), "breakout_len": (10, 60),
    "atr_len": (7, 30), "atr_stop_mult": (1.0, 4.0), "rr": (1.2, 5.0),
    "max_chase_atr": (0.3, 2.0), "min_atr_pct": (0.001, 0.02),
    "max_hold_bars": (12, 200), "risk_pct": (ABSOLUTE_RISK_MIN, ABSOLUTE_RISK_MAX),
}


@dataclass(frozen=True)
class HardCaps:
    max_leverage: int
    min_leverage: int
    daily_loss_limit_pct: float
    risk_min: float
    risk_max: float
    stop_vs_liq_safety: float
    require_stop_loss: bool = True

    def clamp_risk(self, r: float) -> float:
        return min(max(r, self.risk_min), self.risk_max)


def now_local() -> datetime:
    return datetime.now(TZ)


def today_local() -> str:
    return now_local().strftime("%Y-%m-%d")


def load_config() -> dict:
    with open(CONFIG_PATH) as f:
        cfg = yaml.safe_load(f)
    hc = cfg.get("hard_caps", {})
    cfg["caps"] = HardCaps(
        max_leverage=(mx := int(min(hc.get("max_leverage", 20), ABSOLUTE_MAX_LEVERAGE))),
        min_leverage=int(min(max(hc.get("min_leverage", 10), 1), mx)),
        daily_loss_limit_pct=float(min(hc.get("daily_loss_limit_pct", 0.15), ABSOLUTE_DAILY_LOSS)),
        risk_min=float(max(hc.get("risk_per_trade_min_pct", 0.03), ABSOLUTE_RISK_MIN)),
        risk_max=float(min(hc.get("risk_per_trade_max_pct", 0.05), ABSOLUTE_RISK_MAX)),
        stop_vs_liq_safety=float(min(hc.get("stop_vs_liq_safety", 0.8), 0.9)),
        require_stop_loss=True,  # not configurable
    )
    os.makedirs(DATA, exist_ok=True)
    return cfg


def sanitize_params(p: dict, caps: HardCaps) -> dict:
    out = dict(p)
    for k, (lo, hi) in TUNABLE_BOUNDS.items():
        if k in out:
            v = min(max(out[k], lo), hi)
            out[k] = int(round(v)) if isinstance(lo, int) and isinstance(hi, int) else float(v)
    if out["ema_fast"] >= out["ema_slow"]:
        out["ema_fast"] = max(5, out["ema_slow"] // 2)
    out["risk_pct"] = caps.clamp_risk(out.get("risk_pct", caps.risk_min))
    return out


def load_params(cfg: dict) -> dict:
    """config.yaml strategy_defaults overlaid by data/params.json (if present)."""
    p = dict(cfg["strategy_defaults"])
    if os.path.exists(PARAMS_PATH):
        with open(PARAMS_PATH) as f:
            p.update({k: v for k, v in json.load(f).items() if k in p})
    return sanitize_params(p, cfg["caps"])


def save_params(p: dict, caps: HardCaps) -> dict:
    p = sanitize_params(p, caps)
    tmp = PARAMS_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(p, f, indent=2)
    os.replace(tmp, PARAMS_PATH)
    return p
