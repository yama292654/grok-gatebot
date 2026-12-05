# gatebot

A trend-following trading bot for [Gate.io](https://www.gate.io/) USDT perpetual futures, plus a **Grok Bot** team design that keeps most of the work on a zero-AI scheduler so language-model usage stays low.

This repository is a scrubbed, public snapshot of that system: strategy code, CLIs, tests, and the multi-agent runbook. It does **not** include API keys, webhook URLs, account data, or trade history.

> **Not financial advice.** Futures trading, especially with 10–20× leverage, can wipe out an account quickly. The hard caps in this repo (stops, daily loss halt, liquidation-safety checks) reduce some operational mistakes; they do not make trading safe. Use dry-run first, start small, and never risk money you cannot afford to lose.

## What it does

The core strategy is a **1-hour Donchian breakout** with an **EMA20 / EMA50** trend filter:

- Enter on a 20-bar breakout in the direction of the EMA trend.
- Initial stop is **2× ATR**; the full take-profit target is **2.5R**.
- **Partial take-profit:** half the position at **1R** (TP1), the rest at **2.5R** (TP2). After TP1 fills, the stop moves to breakeven (entry ± 0.1%) as a `plan-close` trigger. One-contract positions still move the stop to breakeven once price reaches 1R.
- Stops are **liquidation-aware**: leverage is chosen in **10–20×** so the stop sits inside 80% of the estimated liquidation distance; after a fill the real Gate liquidation price is checked and the stop is tightened, or the position is closed, if it would not fire first.
- **Daily loss halt:** if the day's loss reaches **15%** of start-of-day equity, no new entries until the next Asia/Shanghai day.
- Risk per trade is clamped to **3–5%** of equity after contract rounding. At most **5** positions; total margin ≤ 70% of equity.
- Entries use IOC limits (0.4% cap) and isolated margin. The stop is re-anchored to the fill price.
- When more valid signals exist than free slots, they are **ranked** (BTC 1h EMA alignment, then tighter stop, then higher 24h volume). A signal stays eligible for **60 minutes** (until the next 1h close) so a freed slot can be reused in the same hour. `failed_breakout` and a 0.5 ATR deviation check still apply. Every skip is recorded once; `bin/decisions --hours 24` summarizes why orders were not placed.
- Optional **postmortem webhook:** on any live close (stop, TP, liquidation, manual, or external), `risk-check --act` and `trade --live` POST a signed payload, deduplicated in SQLite. The URL and signing secret come from environment variables or `config.yaml` placeholders — never from hardcoded values.

Universe: Gate USDT-perp gainers and losers, a majors list, plus optional public idea sources ([michill.ai](https://michill.ai) and public Telegram channel previews).

## Grok Bot architecture

The python on the box is deliberately **not** an LLM. Specialized Grok Bots wrap the CLIs and talk to the owner. Two compatible modes are documented in [`docs/proposed-profiles-and-routines.md`](docs/proposed-profiles-and-routines.md). **Do not run both live at once.**

**Mode A — scheduled routines.** Each bot wakes on a timer, runs `bin/scan`, `bin/trade`, `bin/risk-check`, or `bin/report`, and speaks only when there is a new signal, a fill/reject, a risk alert, or a daily/weekly report.

**Mode B — zero-AI scheduler.** `bin/zero_ai_runner.py` runs those same CLIs on a tighter box-side schedule and POSTs a signed webhook to a bot **only** on new signals, fills, rejects, manage actions, alerts, or errors. Idle cycles cost no model tokens. `bin/start-scheduler.sh` refuses to start unless `ZERO_AI_LIVE=1`, so it cannot be launched accidentally alongside still-active polling routines.

The suggested team:

| Bot | Role |
|---|---|
| 行情分析员 (signal analyst) | Runs or receives `bin/scan`. Reports new signals only. Never places orders. |
| 交易执行员 (executor) | Runs or receives `bin/trade-live`. Reports fills, rejects, and position management after verifying the local log. |
| 风控监察员 (risk monitor) | Runs `bin/risk-check --act` frequently. Attaches missing stops, enforces liquidation safety, writes a HALT at the daily loss cap. |
| 复盘记账员 (reporting & weekly tuning) | Daily `bin/report` and weekly `bin/tune` (params may change only inside the hard caps). |
| 额度管理员 (usage budget) | Twice-daily projection of AI usage; must not resume paused polling routines after a zero-AI cutover. |
| Brian (coordinator) | Woken **only** on code/command errors or a hard HALT. Routine fills, rejects, and normal risk reductions go to the owner, not the coordinator. |

```mermaid
flowchart TB
  subgraph box["Box (zero AI)"]
    sched["Scheduled Grok routines\nor bin/zero_ai_runner.py"]
    scan["bin/scan"]
    trade["bin/trade / trade-live"]
    risk["bin/risk-check --act"]
    report["bin/report"]
    tune["bin/tune"]
    sched --> scan
    sched --> trade
    sched --> risk
    sched --> report
    sched --> tune
  end

  scan -->|"new signals only"| analyst["行情分析员\nsignal analyst"]
  trade -->|"fills / rejects / manage / errors"| executor["交易执行员\nexecutor"]
  risk -->|"alerts / HALT"| monitor["风控监察员\nrisk monitor"]
  report --> books["复盘记账员\nreporting"]
  tune --> books
  budget["额度管理员\nusage budget"]

  analyst -->|"code errors / hard HALT only"| coord["Brian\ncoordinator"]
  executor -->|"code errors / hard HALT only"| coord
  monitor -->|"code errors / hard HALT only"| coord
  books -->|"tune/report failures"| coord
  budget -->|"usage emergency"| coord

  owner["Owner"]
  analyst --> owner
  executor --> owner
  monitor --> owner
  books --> owner
  budget --> owner
```

## Setup

Requirements: Python 3.11+ (the project's own tests run on 3.13), and a Gate.io futures API key with **contract trading** permission if you go live.

```bash
git clone <this-repo> && cd gatebot
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp config.example.yaml config.yaml
cp .env.example .env   # then edit: GATE_API_KEY, GATE_API_SECRET
# optional: mkdir -p data/secrets && chmod 700 data/secrets
```

`bin/*` wrappers prefer `./venv/bin/python`, or set `GATEBOT_PYTHON`. They flock so overlapping runs cannot place duplicate orders. `config.py` falls back to `config.example.yaml` if `config.yaml` is absent, so the test suite runs on a fresh checkout.

Credentials are **only** read from the environment (`GATE_API_KEY`, `GATE_API_SECRET`). They are never printed or written to the repo. Optional closed-position notifications use `GATE_POSTMORTEM_URL` and `GATE_POSTMORTEM_SECRET_FILE` (see `.env.example` and the `postmortem` block in the example config). If you use the zero-AI runner, copy `webhooks.example.json` to `data/webhooks.json` and fill in each bot's webhook URL there — do not commit that file.

An optional local SOCKS proxy is supported (`GATE_PROXY` or `network.proxy`). If the proxy is `socks5h://127.0.0.1:…` and the port is down, `bin/ensure-tunnel` can start a helper script you set in `ENSURE_TUNNEL_SCRIPT`. It never falls back to a direct connection when a proxy is required.

## Dry-run quickstart

These commands talk to Gate's public market data. They do **not** place orders. A dry-run still needs market access; signed account endpoints need keys.

```bash
# Build the universe and write data/signals_latest.json
bin/scan --json

# Size entries and print order payloads only
bin/trade --dry-run --json

# Read-only risk snapshot (omit --act)
bin/risk-check --json

# Offline unit tests (no network, no orders)
venv/bin/python tests/test_core.py
# or: for t in tests/test_*.py; do venv/bin/python "$t" || exit 1; done
```

Safe scheduler rehearsal (no live orders, no webhook POSTs):

```bash
python3 bin/zero_ai_runner.py --dry-test
```

To go live you would run `bin/trade-live` and `bin/risk-check --act`, usually from Mode A routines or the Mode B daemon (`ZERO_AI_LIVE=1 bin/start-scheduler.sh`). That step is on you. Confirm the account, leverage, and margin mode on Gate first.

## Commands

| command | what it does |
|---|---|
| `scan [--refresh-sources] [--json]` | Build the universe, compute signals on closed candles |
| `trade --dry-run \| --live` | Manage open positions, then size and (if `--live`) place entries |
| `risk-check [--act] [--json]` | Equity, daily loss, liquidation distance, missing stops; `--act` remediates and sends postmortems. Exit 2 on alerts |
| `report [--from DATE] [--to DATE] [--week] [--json]` | Realized PnL, win rate, drawdown. Default = today, Asia/Shanghai |
| `tune [--dry-run] [--json]` | Walk a neighbourhood of params on the last 7 days; adopt only if the candidate beats the current set and does not lose on the prior window |
| `decisions [--hours N]` | Why signals were skipped (one row per contract/side/bar/reason) |
| `halt [--reason …] \| --clear` | Manual HALT set / clear / show |
| `sources` / `watch …` | External idea sources and the manual watchlist |
| `egress-check` | Proxy / egress / signed account connectivity (read-only) |

Equivalent forms: `python -m gatebot <cmd> …` or the `bin/<cmd>` wrappers.

## Layout

```
gatebot/          # library: strategy, executor, risk, client, store, postmortem, ranking
bin/              # flock-protected CLIs, optional zero-AI runner and scheduler
tests/            # offline unit tests (fake Gate client, temp stores)
docs/             # Grok Bot profiles, routines, and webhook cutover
config.example.yaml
webhooks.example.json
```

Runtime files (`data/`, `logs/`, `.env`, `*.db`) are gitignored. `tune` may write `data/params.json`; the bot never writes `config.yaml`.

## Risk disclaimer

This project is provided under the MIT License, **as is**, for educational and operational research. It is not investment, trading, or financial advice. Perpetual futures are leveraged derivatives: you can lose more than you intend, be liquidated, and still owe fees and funding. Exchange APIs, networks, and this software can fail. A dry-run passing is not a guarantee that live trading will be profitable or even correctly configured for your account.

You are solely responsible for compliance with Gate.io's terms and with the laws that apply to you, for protecting your API keys, and for every order the bot places if you enable live mode.

## 中文摘要

这是一个面向 Gate.io USDT 永续合约的趋势跟踪交易系统：1 小时 Donchian 突破 + EMA20/50 过滤，2 倍 ATR 止损，1R / 2.5R 分批止盈，触发后把止损移到保本，并做强平安全检查和每日 15% 亏损熔断。信号多于空位时按 BTC 趋势对齐、止损宽度和成交量排序；同一根 1 小时 K 线内可以补开；每个未开的信号都会记下原因。

仓库里的 Python **不跑大模型**。真正省用量的办法是：用定时任务或盒内的零 AI 调度器执行 `bin/scan`、`bin/trade`、`bin/risk-check`、`bin/report`，只在出现新信号、成交/拒单、风控告警、报错或硬性 HALT 时，才叫醒对应的 Grok Bot（行情分析员、交易执行员、风控监察员、复盘记账员、额度管理员）。协调人 Brian 只在代码报错或硬性停机时介入。两种模式的职责和提示词模板见 `docs/proposed-profiles-and-routines.md`，**不要同时开着轮询任务和零 AI 守护进程做实盘**。

本仓库是经过清洗的公开副本，不含 API 密钥、webhook 地址、账户或成交记录。密钥只通过环境变量读取。

**风险提示：** 这不是投资建议。10–20 倍杠杆的合约交易可能很快亏光本金。请先用 `--dry-run` 熟悉流程，只用亏得起的钱，并自行承担实盘的全部风险与合规责任。
