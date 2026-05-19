---
name: ma-357-trend-bot
description: >
  Configurable 3/5/7-style moving-average DEX spot trading bot skill. Use when
  the user asks for 3h/5h/7h or configurable fast/mid/slow MA strategies,
  三五七小时均线, 日线均线版本, MA fast > mid > slow pullback buys, MA fast < mid <
  slow rebound-failure sells, hourly/daily trend-following, batch entries at the
  middle/slow MA support, or wants to run/backtest a 3-5-7 MA bot. Must use
  onchainOS as the primary market-data source and trade execution tool; do not
  trigger for generic DCA, smart-money tracking, meme sniping, or grid bots.
version: "1.0.0"
updated: 2026-05-18
---

# Configurable MA 3/5/7 Trend Bot

> DEX spot only. Long-only. onchainOS is the source of truth for candles, prices, quotes, wallet state, and live swaps.

## Trigger Gate

Use this skill for:
- "3/5/7小时均线", "三条均线 3时 > 5时 > 7时", "严格 3/5/7"
- "把 3/5/7 改成可配置", "周期改成小时或日线", "fast/mid/slow MA"
- "价格回调到5时/7时均线分批买入"
- "3时 < 5时 < 7时，反弹不过5时线卖出"
- "用 onchainOS 跑 3/5/7 均线机器人"

Do not use this skill for:
- Generic fixed-time DCA, smart-money signals, meme launch sniping, leaderboard sniping, grid trading
- Unrelated indicators where fast/mid/slow moving averages are not the core rule

## Core Rules

Load [references/strategy_rules.md](references/strategy_rules.md) when implementing or changing the strategy.

Defaults are `fast=3`, `mid=5`, `slow=7`, `timeframe=hour`. Users may override the three MA periods and choose hourly or daily candles. Preserve `fast < mid < slow`.

Entry is allowed only when all are true:
1. Use closed `1H` or `1D` candles from `onchainos market kline`.
2. `fast MA > mid MA > slow MA`.
3. The fast, mid, and slow MAs are all rising.
4. The fast-mid and mid-slow spreads are widening.
5. Price pulls back to the mid or slow MA and closes back above that support.
6. Buy in batches: first support at mid MA, second support at slow MA. Never exceed configured max batches.

Exit is allowed when any hard risk exit fires, or when all signal-exit conditions are true:
1. `fast MA < mid MA < slow MA`.
2. Price rebounds near the mid MA but closes below it.
3. The averages converge, then fast/mid MAs turn down.

## Required onchainOS Calls

Before any signal or trade, verify:

```bash
onchainos --version
onchainos wallet status
onchainos market kline --chain <chain> --address <token> --bar <1H|1D> --limit 20
onchainos swap quote --chain <chain> --from <quote_token> --to <base_token> --readable-amount <amount>
```

For live buys/sells, use only:

```bash
onchainos swap execute --chain <chain> --from <from_token> --to <to_token> --readable-amount <amount> --wallet <wallet> --slippage <pct>
```

Never use external market APIs as primary data. If onchainOS fails, stop and report the failure; do not infer a signal from another source.

## Execution Workflow

1. Ask for chain, base token address, quote token address, wallet address, per-batch size, max batches, mode (`paper` default), MA periods, and timeframe if not provided.
2. Run the required onchainOS checks.
3. For paper/backtest/signal-only mode, run `scripts/ma_trend_bot.py` and show the latest signal table.
4. If the user asks for a dashboard, visual status page, 前端页面, 可视化, or monitoring UI, run the script with `--dashboard`; it serves `assets/dashboard.html` plus `/api/state`.
5. For live mode, require an explicit Chinese or English confirmation that includes the word `CONFIRM` and the maximum exposure.
6. Keep output compact:

```text
<SYMBOL> <1H|1D> close: <price>
MA<fast>=<...> MA<mid>=<...> MA<slow>=<...>
Signal: BUY_MA<mid> | BUY_MA<slow> | SELL | HOLD
Reason: <one short sentence>
Position: <n>/<max_batches> batches
Mode: paper | live
```

## Standard Examples

Example 1:
- User input: `用 3/5/7 小时均线看 SOL，先模拟交易`
- Action: run `scripts/ma_trend_bot.py --mode paper --timeframe hour --fast-period 3 --mid-period 5 --slow-period 7 ...`
- Expected output shape:

```text
So111111 1H close: 83.94289907
MA3=84.72035833 MA5=84.66319677 MA7=84.68122608
Signal: HOLD
Reason: strict 3/5/7 conditions not met
Position: 0/2 batches
Paper PnL: +0.000000 quote
Mode: paper
```

Example 2:
- User input: `改成 2/4/6 日线`
- Action: run `scripts/ma_trend_bot.py --timeframe day --fast-period 2 --mid-period 4 --slow-period 6 ...`
- Expected output shape:

```text
So111111 1D close: 86.4302612
MA2=86.44279916 MA4=88.75752091 MA6=89.87957612
Signal: HOLD
Reason: strict 2/4/6 conditions not met
Position: 0/2 batches
Paper PnL: +0.000000 quote
Mode: signal
```

## Script

Use `scripts/ma_trend_bot.py` for deterministic candle parsing, MA calculation, signal detection, paper state, and optional live swap execution. Prefer editing that script over recreating logic in the conversation.

Example paper run:

```bash
python3 scripts/ma_trend_bot.py \
  --mode paper \
  --chain solana \
  --base-token <TOKEN_ADDRESS> \
  --quote-token <QUOTE_TOKEN_ADDRESS> \
  --wallet <WALLET_ADDRESS> \
  --batch-size 10 \
  --max-batches 2 \
  --fast-period 3 \
  --mid-period 5 \
  --slow-period 7 \
  --timeframe hour
```

Example dashboard run:

```bash
python3 scripts/ma_trend_bot.py \
  --dashboard \
  --mode paper \
  --chain solana \
  --base-token <TOKEN_ADDRESS> \
  --quote-token <QUOTE_TOKEN_ADDRESS> \
  --wallet <WALLET_ADDRESS> \
  --batch-size 10 \
  --max-batches 2 \
  --timeframe hour \
  --host 127.0.0.1 \
  --port 3577 \
  --loop-sec 60
```

Dashboard output:
- `http://127.0.0.1:3577/` shows close, configured MA lines, timeframe, signal, reason, batch position, paper PnL, candles, and recent events.
- `http://127.0.0.1:3577/api/state` returns the same state as JSON for automation checks.

## Safety Defaults

- Default mode is paper.
- Max batches default to 2.
- Use closed candles only.
- Use quote checks before live trades.
- Stop live trading if onchainOS wallet status is not logged in, candles are malformed, fewer than `slow_period + 1` closed candles are available, or the latest quote fails.
- Never claim profitability. Report signals as rule outputs, not advice.
