# Grok Bot profiles and routines

These are templates for running gatebot with a team of specialized Grok Bots.
They describe two compatible operating modes. **Do not run both at once** for
live trading, or entries and risk actions can double-fire.

## Mode A — scheduled Grok Bot routines (polling)

Each specialist bot wakes on a cron-like schedule, runs the matching CLI on the
box, and reports only when there is something to say. This is the simpler setup
and does not require webhook URLs.

| bot | suggested routine | suggested schedule (Asia/Shanghai) | command / notes |
|---|---|---|---|
| 风控监察员 (risk monitor) | `risk-check` | every 5 min (`*/5 * * * *`) | `bin/risk-check --act`; stay quiet when clear; notify the owner on exit 2 |
| 行情分析员 (signal analyst) | `scan` | every 15 min (`*/15 * * * *`) | `bin/scan`; report only *new* signals versus a last-reported list |
| 交易执行员 (executor) | `trade` | every 15 min, staggered after scan | `bin/trade-live` (or `bin/trade-dry` while testing); often a dry-run precheck first |
| 复盘记账员 (reporting / weekly tuning) | `daily-report` | every day shortly after midnight, e.g. 00:05 | `bin/report --from <yesterday> --to <yesterday>` (a late-evening run that defaults to *today* will miss the rest of the session if you instead want a full-day report at 22:00) |
| 复盘记账员 | `weekly-tune` | every Monday ~09:00 | `bin/tune` may write `data/params.json` if the backtest wins. After a tune, `risk_pct` must still be in **0.03–0.05**; revert and alert the coordinator if it is not. |
| 额度管理员 (usage budget) | `quota-check` | every day ~09:00 and ~21:00 | project weekly AI usage; exclude one-off setup spikes from the projection |
| Brian (coordinator) | — | event-driven, not on a polling loop | woken only on **code/command errors** or a **hard HALT** (daily loss cap or manual pause). Routine fills, rejects, and normal risk reductions go to the owner, not the coordinator. |

Hard caps the bots must respect: leverage **10–20x**, daily loss **15%** of
start-of-day equity, per-trade risk **3%–5%**. The code already enforces these;
prompts should not quote older, looser, or tighter figures as if they were live.

## Mode B — zero-AI box scheduler + webhook wakeups

`bin/zero_ai_runner.py` runs the CLIs on the box and POSTs a signed webhook to a
bot only when something actually happened (new signals, fills, rejects, manage
actions, alerts, or errors). Missing webhook config is not fatal: events are
logged instead.

Do this only when `data/webhooks.json` is filled in (see `webhooks.example.json`)
and you are ready to start `ZERO_AI_LIVE=1 bin/start-scheduler.sh`. Order:

1. Pause the three polling routines (`scan`, `trade`, `risk-check`).
2. Start the daemon.
3. Add the webhook-triggered routines below.

Schedules built into the runner (Asia/Shanghai):

- `risk`: every 5 minutes (`bin/risk-check --act`)
- `pipeline`: every hour at :01 (`bin/scan` then `bin/trade-live`)
- `manage`: :16 / :31 / :46, only when open positions are known or suspected
  (intra-bar partial-TP breakeven, trend-flip / max-hold exits, orphan trigger cleanup)

A safe test that does not place orders and does not POST webhooks:

```
python3 bin/zero_ai_runner.py --dry-test
```

To stop the daemon: `bin/stop-scheduler.sh`.

### 风控监察员 — webhook routine `risk-alert`

Fires when the runner POSTs to the `risk` endpoint. Suggested prompt:

```
You were just woken by the zero-AI scheduler for a risk event. The request body
is a summary of `bin/risk-check --act --json` (job=risk, including exit_code,
alerts, actions, equity, daily_loss_pct, halted).

Quickly verify (you may re-run bin/risk-check; do not reduce the same alert
twice). Then tell the owner, in short sentences, what happened, what was
already done (reduce / attach stop / write HALT), current equity, and the day's
loss. Stay silent when everything is normal or there is no new action.

Notify the coordinator only on a command/code error, or a hard HALT (daily
loss at the 15% cap, or a manual pause). Everyday reductions and warnings go
only to the owner.
Do not resume the every-5-minute polling routine yourself.
```

### 行情分析员 — webhook routine `scan-signal`

```
You were just woken by the zero-AI scheduler. The request body is job=scan and
contains new_signals (signals not reported before) or an error.

If there are new signals: briefly report each contract, side, entry / stop /
take-profit, and the rationale. Do not send an empty report. Do not place
orders.
If the command failed: forward the full error to the coordinator, and tell the
owner once.
Do not resume the every-15-minute polling routine yourself. Signals are in
data/signals_latest.json.
```

### 交易执行员 — webhook routine `trade-event`

```
You were just woken by the zero-AI scheduler. The request body is job=trade
and contains events (fills / rejects / position management) or an error. The
scheduler only wakes you on a real event or an error; a no-op precheck does not.

Verify against data/trades.jsonl and a read-only bin/risk-check before
reporting. Write briefly: fills/rejects/manage actions, prices, whether the
stop and take-profit are attached, the day's loss versus the 15% line, and
current positions. If you cannot verify, say so; do not invent numbers.

Everyday fills, rejects, and routine management go only to the owner.
Notify the coordinator only on a code/command error, or a hard HALT.
Do not resume the every-15-minute polling routine yourself (that would
double-run with the zero-AI scheduler). The live entry point is bin/trade-live.
```

### 复盘记账员 — keep both scheduled routines

1. **`daily-report`** — prefer **00:05 Asia/Shanghai** and report the *previous*
   calendar day, not the default "today":

```
Produce yesterday's (Asia/Shanghai calendar day, 00:00–24:00) Gate.io USDT
perpetual futures trading report.

In the repo run:
  bin/report --from <yesterday YYYY-MM-DD> --to <yesterday YYYY-MM-DD>
(Do not use the default "today"; a 00:05 run with the default is almost empty.)

Take from the output: realized PnL (USDT, and as % of start-of-day equity),
win rate, trade count, max drawdown, equity change. List deposits/withdrawals
(transfers/dnw) separately; they are not trading profit. Keep dry-run and live
results in separate lists, and label dry-run clearly.

Rules: read-only. Never place or close orders, and never edit config.yaml,
data/params.json, or any risk setting. Numbers come only from the command
output. On an error, tell the coordinator, and add one sentence in the report
explaining why the day is missing data.

Output: a short daily note to the owner. Send one even when there were zero
trades (0 fills, equity change).
```

2. **`weekly-tune`** — keep Monday ~09:00, and keep the prompt aligned with the
   live caps: leverage 10–20x, daily loss **15%**, per-trade risk **3%–5%**.
   After a tune, check that `data/params.json` `risk_pct` is still in **0.03–0.05**;
   if not, restore the previous value and notify the coordinator.

### 额度管理员 — keep `quota-check` at 09:00 and 21:00

- When projecting usage to the weekly reset, **exclude one-off setup or chat
  spikes**. Use a recent settled window (last 12–24 hours, or the week minus
  the single highest day), not a naive `used% / elapsed × 168h`.
- After a zero-AI cutover, **do not try to resume or re-throttle the paused
  `scan` / `trade` / `risk-check` AI polling routines**.
- If usage is still too high, ask the coordinator (and tell the owner) to slow
  the **box daemon**: keep scan+entries hourly; manage-trade no slower than
  every 60 minutes while positions are open; risk-check last, no slower than
  every 15 minutes, and do not stop it while positions are open.
- Talk to the owner only on downshifts, restores, or if the settled projection
  says the week may be exhausted within 48 hours.

## Starting and stopping the daemon

Only after the three polling routines are paused and `data/webhooks.json` is filled:

```
ZERO_AI_LIVE=1 bin/start-scheduler.sh
bin/stop-scheduler.sh
python3 bin/zero_ai_runner.py --dry-test
```
