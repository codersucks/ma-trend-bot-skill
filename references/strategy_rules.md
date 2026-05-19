# Configurable 3/5/7-Style MA Rules

## Indicators

Use closed candles only. The timeframe may be hourly (`1H`) or daily (`1D`). Defaults are:

- `fast_period = 3`
- `mid_period = 5`
- `slow_period = 7`
- `timeframe = 1H`

Users may override the periods, but they must satisfy `fast_period < mid_period < slow_period`.

Calculate simple moving averages over closed candle closes:

- `fast MA`: average of last `fast_period` closes
- `mid MA`: average of last `mid_period` closes
- `slow MA`: average of last `slow_period` closes

For slope and spread checks, calculate the same values one closed candle earlier.

## Bullish Setup

`bull_order = fast_MA > mid_MA > slow_MA`

`rising = fast_MA_now > fast_MA_prev and mid_MA_now > mid_MA_prev and slow_MA_now > slow_MA_prev`

`expanding_up = (fast_MA_now - mid_MA_now) > (fast_MA_prev - mid_MA_prev) and (mid_MA_now - slow_MA_now) > (mid_MA_prev - slow_MA_prev)`

Support touch:

- Mid MA support: candle low <= `mid_MA * (1 + support_tolerance)` and close >= `mid_MA`
- Slow MA support: candle low <= `slow_MA * (1 + support_tolerance)` and close >= `slow_MA`

Entry priority:

1. If no position batches and mid MA support holds, signal `BUY_MA<mid_period>`.
2. If one batch exists and slow MA support holds, signal `BUY_MA<slow_period>`.
3. If both supports qualify, prefer the smaller next batch needed to respect max exposure.

## Bearish Exit

`bear_order = fast_MA < mid_MA < slow_MA`

`rebound_failed = candle high >= mid_MA * (1 - resistance_tolerance) and close < mid_MA`

`converging_then_down = abs(fast_MA_now - mid_MA_now) < abs(fast_MA_prev - mid_MA_prev) and fast_MA_now < fast_MA_prev and mid_MA_now <= mid_MA_prev`

Signal `SELL` only when all three are true.

## Risk Exits

These are protective exits and may trigger before the MA sell setup:

- Stop loss: current close <= weighted average entry * `(1 - stop_loss_pct)`
- Take profit optional: current close >= weighted average entry * `(1 + take_profit_pct)` if configured
- Max exposure: never buy if current batches >= max batches

## onchainOS Requirements

The bot must source candles with:

```bash
onchainos market kline --chain <chain> --address <base_token> --bar <1H|1D> --limit <limit>
```

The bot must check execution with:

```bash
onchainos swap quote --chain <chain> --from <from_token> --to <to_token> --readable-amount <amount>
```

Live execution must use:

```bash
onchainos swap execute --chain <chain> --from <from_token> --to <to_token> --readable-amount <amount> --wallet <wallet> --slippage <pct>
```

No non-onchainOS market data should be used for primary signal decisions.
