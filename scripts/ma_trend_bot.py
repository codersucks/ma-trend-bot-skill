#!/usr/bin/env python3
"""Configurable 3/5/7-style MA bot powered by onchainOS CLI.

Modes:
  signal  - print the current signal only
  paper   - update a local paper-position state file
  live    - execute swaps through `onchainos swap execute` after --confirm CONFIRM
"""

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from decimal import Decimal, ROUND_DOWN
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


SOL_NATIVE = "So11111111111111111111111111111111111111112"
PROJECT_DIR = Path(__file__).resolve().parents[1]
DASHBOARD_HTML = PROJECT_DIR / "assets" / "dashboard.html"
DASHBOARD_STATE: Dict[str, Any] = {
    "ok": False,
    "updated_at": None,
    "error": "not started",
    "events": [],
}
STATE_LOCK = threading.Lock()


class Candle:
    def __init__(self, ts: int, open: float, high: float, low: float, close: float):
        self.ts = ts
        self.open = open
        self.high = high
        self.low = low
        self.close = close


class Signal:
    def __init__(self, action: str, reason: str, support: str = ""):
        self.action = action
        self.reason = reason
        self.support = support


def run_onchainos(args: List[str], timeout: int = 30) -> Dict[str, Any]:
    cmd = ["onchainos"] + args
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"onchainOS timeout: {' '.join(cmd)}") from exc

    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"onchainOS failed: {' '.join(cmd)} :: {msg}")

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"onchainOS returned non-JSON for {' '.join(cmd)}") from exc

    if isinstance(data, dict) and data.get("ok") is False:
        raise RuntimeError(f"onchainOS error: {data.get('error') or data}")
    return data


def check_onchainos_version() -> None:
    try:
        proc = subprocess.run(
            ["onchainos", "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=10,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("onchainOS version check timed out") from exc
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout).strip() or "onchainOS version check failed")


def unwrap_data(payload: Dict[str, Any]) -> Any:
    return payload.get("data", payload)


def parse_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_candle_item(item: Any) -> Optional[Candle]:
    if isinstance(item, dict):
        if str(item.get("confirm", "1")) == "0":
            return None
        ts_raw = item.get("ts") or item.get("time") or item.get("timestamp") or item.get("t") or 0
        close = parse_float(item.get("close") or item.get("c"))
        high = parse_float(item.get("high") or item.get("h"))
        low = parse_float(item.get("low") or item.get("l"))
        open_ = parse_float(item.get("open") or item.get("o"))
    elif isinstance(item, list) and len(item) >= 5:
        ts_raw, open_, high, low, close = item[:5]
        open_, high, low, close = map(parse_float, (open_, high, low, close))
    else:
        return None

    if close is None or high is None or low is None:
        return None
    if open_ is None:
        open_ = close
    try:
        ts = int(float(ts_raw))
    except (TypeError, ValueError):
        ts = 0
    return Candle(ts=ts, open=open_, high=high, low=low, close=close)


def extract_candles(payload: Dict[str, Any]) -> List[Candle]:
    data = unwrap_data(payload)
    candidates: Any = data
    if isinstance(data, dict):
        for key in ("candles", "kline", "klines", "list", "items", "data"):
            if key in data:
                candidates = data[key]
                break

    if not isinstance(candidates, list):
        raise RuntimeError("Could not find a candle list in onchainOS kline response")

    candles = [c for c in (parse_candle_item(x) for x in candidates) if c is not None]
    candles.sort(key=lambda c: c.ts)
    return candles


def normalize_timeframe(value: str) -> str:
    aliases = {
        "hour": "1H",
        "hours": "1H",
        "h": "1H",
        "1h": "1H",
        "1H": "1H",
        "day": "1D",
        "days": "1D",
        "d": "1D",
        "1d": "1D",
        "1D": "1D",
    }
    try:
        return aliases[value]
    except KeyError as exc:
        raise ValueError("--timeframe must be hour or day") from exc


def periods_from_args(args: argparse.Namespace) -> Dict[str, int]:
    periods = {
        "fast": args.fast_period,
        "mid": args.mid_period,
        "slow": args.slow_period,
    }
    if any(v <= 0 for v in periods.values()):
        raise ValueError("MA periods must be positive integers")
    if not periods["fast"] < periods["mid"] < periods["slow"]:
        raise ValueError("MA periods must satisfy fast < mid < slow")
    return periods


def ma_labels(periods: Dict[str, int]) -> Dict[str, str]:
    return {key: f"MA{value}" for key, value in periods.items()}


def sma(values: List[float], period: int) -> float:
    if len(values) < period:
        raise ValueError(f"Need {period} values")
    return sum(values[-period:]) / period


def ma_pack(candles: List[Candle], periods: Dict[str, int], offset: int = 0) -> Dict[str, float]:
    closes = [c.close for c in candles]
    if offset:
        closes = closes[:offset]
    return {key: sma(closes, period) for key, period in periods.items()}


def load_state(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {"batches": 0, "entries": [], "history": [], "paper_pnl_quote": 0.0}
    state = json.loads(path.read_text(encoding="utf-8"))
    state.setdefault("batches", 0)
    state.setdefault("entries", [])
    state.setdefault("history", [])
    state.setdefault("paper_pnl_quote", 0.0)
    return state


def save_state(path: Path, state: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def avg_entry(state: Dict[str, Any]) -> Optional[float]:
    entries = state.get("entries", [])
    if not entries:
        return None
    qty = sum(float(x.get("quote", 0)) for x in entries)
    if qty <= 0:
        return None
    return sum(float(x.get("price", 0)) * float(x.get("quote", 0)) for x in entries) / qty


def position_base_amount(state: Dict[str, Any]) -> float:
    amount = 0.0
    for entry in state.get("entries", []):
        base_amount = entry.get("base_amount")
        if base_amount is not None:
            amount += float(base_amount)
            continue
        price = float(entry.get("price", 0) or 0)
        quote_amount = float(entry.get("quote", 0) or 0)
        if price > 0 and quote_amount > 0:
            amount += quote_amount / price
    return amount


def update_peak_price(state: Dict[str, Any], close: float) -> None:
    if int(state.get("batches", 0)) <= 0:
        state.pop("peak_price", None)
        return
    entry = avg_entry(state) or close
    prev_peak = float(state.get("peak_price") or 0)
    state["peak_price"] = max(prev_peak, close, entry)


def record_history(state: Dict[str, Any], item: Dict[str, Any]) -> None:
    history = state.setdefault("history", [])
    history.insert(0, item)
    del history[80:]


def visible_history(state: Dict[str, Any]) -> List[Dict[str, Any]]:
    history = list(state.get("history", []))
    if history:
        return history[:80]
    fallback = []
    for entry in reversed(state.get("entries", [])):
        fallback.append({
            "t": int(entry.get("t") or 0),
            "side": "BUY",
            "price": float(entry.get("price") or 0),
            "quote": float(entry.get("quote") or 0),
            "reason": "open batch",
        })
    return fallback


def detect_signal(
    candles: List[Candle],
    state: Dict[str, Any],
    periods: Dict[str, int],
    max_batches: int,
    support_tolerance: float,
    resistance_tolerance: float,
    stop_loss_pct: float,
    take_profit_pct: float,
    loss_pause_pct: float,
    drawdown_alert_pct: float,
    trailing_profit_pct: float,
    trailing_drop_pct: float,
    min_ma_spread_pct: float,
    require_second_batch_new_candle: bool,
    second_batch_min_extra_drop_pct: float,
) -> Tuple[Signal, Dict[str, float]]:
    current = ma_pack(candles, periods)
    previous = ma_pack(candles, periods, -1)
    labels = ma_labels(periods)
    candle = candles[-1]
    batches = int(state.get("batches", 0))

    entry = avg_entry(state)
    drawdown_pct = 0.0
    if batches > 0 and entry:
        drawdown_pct = max((entry - candle.close) / entry, 0.0)
        peak_price = float(state.get("peak_price") or candle.close)
        if trailing_profit_pct > 0 and trailing_drop_pct > 0:
            if peak_price >= entry * (1 + trailing_profit_pct) and candle.close <= peak_price * (1 - trailing_drop_pct):
                return Signal(
                    "SELL",
                    f"trailing take profit: peak +{(peak_price/entry-1):.2%}, pullback {(1-candle.close/peak_price):.2%}",
                ), current
        if stop_loss_pct > 0 and candle.close <= entry * (1 - stop_loss_pct):
            return Signal("SELL", f"stop loss: close <= entry*(1-{stop_loss_pct:.2%})"), current
        if take_profit_pct > 0 and candle.close >= entry * (1 + take_profit_pct):
            return Signal("SELL", f"take profit: close >= entry*(1+{take_profit_pct:.2%})"), current
        if drawdown_alert_pct > 0 and drawdown_pct >= drawdown_alert_pct:
            return Signal("HOLD", f"manual review: unrealized drawdown {drawdown_pct:.2%} >= {drawdown_alert_pct:.2%}"), current
        if loss_pause_pct > 0 and drawdown_pct >= loss_pause_pct:
            return Signal("HOLD", f"buy paused: unrealized drawdown {drawdown_pct:.2%} >= {loss_pause_pct:.2%}"), current

    bull_order = current["fast"] > current["mid"] > current["slow"]
    rising = all(current[k] > previous[k] for k in ("fast", "mid", "slow"))
    expanding = (
        current["fast"] - current["mid"] > previous["fast"] - previous["mid"]
        and current["mid"] - current["slow"] > previous["mid"] - previous["slow"]
    )
    mid_support = candle.low <= current["mid"] * (1 + support_tolerance) and candle.close >= current["mid"]
    slow_support = candle.low <= current["slow"] * (1 + support_tolerance) and candle.close >= current["slow"]

    if batches < max_batches and bull_order and rising and expanding:
        order_text = f"{labels['fast']}>{labels['mid']}>{labels['slow']}"
        spread_pct = (current["fast"] - current["slow"]) / candle.close if candle.close > 0 else 0.0
        if min_ma_spread_pct > 0 and spread_pct < min_ma_spread_pct:
            return Signal(
                "HOLD",
                f"buy skipped: MA spread {spread_pct:.2%} < {min_ma_spread_pct:.2%}",
            ), current
        if batches == 0 and mid_support:
            return Signal(
                f"BUY_{labels['mid']}",
                f"{order_text} rising/expanding; pullback held {labels['mid']}",
                labels["mid"],
            ), current
        if batches == 1 and slow_support:
            entries = state.get("entries", [])
            last_candle_ts = entries[-1].get("candle_ts") if entries else None
            same_candle = last_candle_ts is not None and int(last_candle_ts) == int(candle.ts)
            deep_same_candle = candle.low <= current["slow"] * (1 - second_batch_min_extra_drop_pct)
            if require_second_batch_new_candle and same_candle and not deep_same_candle:
                return Signal(
                    "HOLD",
                    f"second batch skipped: waiting for a new closed candle or deeper {labels['slow']} pullback",
                ), current
            return Signal(
                f"BUY_{labels['slow']}",
                f"{order_text} rising/expanding; second batch held {labels['slow']}",
                labels["slow"],
            ), current

    bear_order = current["fast"] < current["mid"] < current["slow"]
    rebound_failed = candle.high >= current["mid"] * (1 - resistance_tolerance) and candle.close < current["mid"]
    converging_down = (
        abs(current["fast"] - current["mid"]) < abs(previous["fast"] - previous["mid"])
        and current["fast"] < previous["fast"]
        and current["mid"] <= previous["mid"]
    )
    if batches > 0 and bear_order and rebound_failed and converging_down:
        return Signal(
            "SELL",
            f"{labels['fast']}<{labels['mid']}<{labels['slow']}; rebound failed at {labels['mid']} and averages turned down",
        ), current

    return Signal("HOLD", f"strict {periods['fast']}/{periods['mid']}/{periods['slow']} conditions not met"), current


def fetch_candles(chain: str, token: str, limit: int, bar: str, required: int) -> List[Candle]:
    payload = run_onchainos(
        ["market", "kline", "--chain", chain, "--address", token, "--bar", bar, "--limit", str(limit)],
        timeout=30,
    )
    candles = extract_candles(payload)
    if len(candles) < required:
        raise RuntimeError(f"Need at least {required} closed {bar} candles, got {len(candles)}")
    return candles


def quote(chain: str, from_token: str, to_token: str, amount: float) -> Dict[str, Any]:
    return run_onchainos(
        [
            "swap",
            "quote",
            "--chain",
            chain,
            "--from",
            from_token,
            "--to",
            to_token,
            "--readable-amount",
            readable_amount(amount),
        ],
        timeout=30,
    )


def readable_amount(amount: float, decimals: int = 9) -> str:
    value = Decimal(str(amount)).quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_DOWN)
    text = format(value, "f").rstrip("0").rstrip(".")
    return text or "0"


def first_quote_item(payload: Dict[str, Any]) -> Dict[str, Any]:
    data = unwrap_data(payload)
    if isinstance(data, list) and data:
        return data[0] if isinstance(data[0], dict) else {}
    if isinstance(data, dict):
        for key in ("quote", "route", "result"):
            value = data.get(key)
            if isinstance(value, dict):
                return value
        return data
    return {}


def decimal_amount(raw: Any, decimals: Any) -> Optional[float]:
    try:
        return float(Decimal(str(raw)) / (Decimal(10) ** int(decimals)))
    except Exception:
        return None


def fill_from_quote(payload: Dict[str, Any], side: str, fallback_price: float, fallback_amount: float) -> Dict[str, Any]:
    item = first_quote_item(payload)
    from_token = item.get("fromToken", {}) if isinstance(item.get("fromToken"), dict) else {}
    to_token = item.get("toToken", {}) if isinstance(item.get("toToken"), dict) else {}
    from_amount = decimal_amount(item.get("fromTokenAmount"), from_token.get("decimal"))
    to_amount = decimal_amount(item.get("toTokenAmount"), to_token.get("decimal"))
    fill: Dict[str, Any] = {"quote_payload": compact_trade_meta(item)}

    if side == "BUY":
        quote_amount = from_amount if from_amount and from_amount > 0 else fallback_amount
        base_amount = to_amount if to_amount and to_amount > 0 else (quote_amount / fallback_price if fallback_price > 0 else 0.0)
    else:
        base_amount = from_amount if from_amount and from_amount > 0 else fallback_amount
        quote_amount = to_amount if to_amount and to_amount > 0 else (base_amount * fallback_price if fallback_price > 0 else 0.0)

    fill["quote"] = quote_amount
    fill["base_amount"] = base_amount
    fill["price"] = quote_amount / base_amount if base_amount > 0 else fallback_price
    fill["price_impact_pct"] = parse_float(item.get("priceImpactPercent"))
    fill["trade_fee"] = parse_float(item.get("tradeFee"))
    return fill


def compact_trade_meta(item: Dict[str, Any]) -> Dict[str, Any]:
    keys = ("priceImpactPercent", "tradeFee", "router", "swapMode", "estimateGasFee")
    return {key: item.get(key) for key in keys if item.get(key) is not None}


def quote_cost_pct(payload: Dict[str, Any], quote_amount: float) -> float:
    item = first_quote_item(payload)
    impact_pct = abs(parse_float(item.get("priceImpactPercent")) or 0.0) / 100.0
    fee = parse_float(item.get("tradeFee")) or 0.0
    to_token = item.get("toToken", {}) if isinstance(item.get("toToken"), dict) else {}
    to_unit = parse_float(to_token.get("tokenUnitPrice")) or 0.0
    fee_pct = (fee * to_unit / quote_amount) if quote_amount > 0 and to_unit > 0 else 0.0
    return impact_pct + fee_pct


def attach_execution_meta(fill: Dict[str, Any], result: Dict[str, Any]) -> None:
    tx_id = find_first_value(result, ("txHash", "hash", "orderId", "uopHash"))
    if tx_id:
        fill["tx"] = tx_id


def find_first_value(value: Any, keys: Tuple[str, ...]) -> Optional[str]:
    if isinstance(value, dict):
        for key in keys:
            if value.get(key):
                return str(value.get(key))
        for child in value.values():
            found = find_first_value(child, keys)
            if found:
                return found
    elif isinstance(value, list):
        for child in value:
            found = find_first_value(child, keys)
            if found:
                return found
    return None


def token_balance(chain: str, token: str) -> float:
    solana_native_aliases = {
        "so11111111111111111111111111111111111111112",
        "11111111111111111111111111111111",
    }
    target = (token or "").lower()
    if target in solana_native_aliases and chain.lower() in ("solana", "sol", "501"):
        return token_balance(chain, "")
    cmd = ["wallet", "balance", "--chain", chain]
    if token:
        cmd += ["--token-address", token]
    cmd.append("--force")
    payload = run_onchainos(cmd, timeout=30)
    data = unwrap_data(payload)
    details = data.get("details", []) if isinstance(data, dict) else []
    for detail in details:
        for asset in detail.get("tokenAssets", []):
            addr = asset.get("tokenAddress") or asset.get("tokenContractAddress") or ""
            if target and addr.lower() == target:
                return float(asset.get("balance") or 0)
            if not target and not addr:
                return float(asset.get("balance") or 0)
    return 0.0


def buy_balance_check(args: argparse.Namespace) -> Tuple[bool, str]:
    quote_bal = token_balance(args.chain, args.quote_token)
    if quote_bal < args.batch_size:
        return False, f"insufficient quote balance: {quote_bal:.6g} < {args.batch_size:.6g}"
    if args.min_native_balance > 0:
        native_bal = token_balance(args.chain, "")
        if native_bal < args.min_native_balance:
            return False, f"insufficient native gas balance: {native_bal:.6g} < {args.min_native_balance:.6g}"
    return True, "OK"


def wallet_balances(args: argparse.Namespace) -> Dict[str, Any]:
    result = {
        "quote_symbol": "USDT" if args.quote_token == "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB" else "QUOTE",
        "quote_balance": None,
        "native_symbol": "SOL" if args.chain.lower() in ("solana", "sol", "501") else "NATIVE",
        "native_balance": None,
        "error": "",
    }
    errors = []
    try:
        result["quote_balance"] = token_balance(args.chain, args.quote_token)
    except Exception as exc:
        errors.append("quote: %s" % exc)
    try:
        result["native_balance"] = token_balance(args.chain, "")
    except Exception as exc:
        errors.append("native: %s" % exc)
    if errors:
        result["error"] = "; ".join(errors)
    return result


def execute_swap(chain: str, from_token: str, to_token: str, amount: float, wallet: str, slippage: float) -> Dict[str, Any]:
    return run_onchainos(
        [
            "swap",
            "execute",
            "--chain",
            chain,
            "--from",
            from_token,
            "--to",
            to_token,
            "--readable-amount",
            readable_amount(amount),
            "--wallet",
            wallet,
            "--slippage",
            str(slippage),
        ],
        timeout=90,
    )


def apply_paper(
    state: Dict[str, Any],
    signal: Signal,
    close: float,
    batch_size: float,
    candle_ts: int = 0,
    fill: Optional[Dict[str, Any]] = None,
) -> None:
    fill = fill or {}
    if signal.action.startswith("BUY"):
        state["batches"] = int(state.get("batches", 0)) + 1
        price = float(fill.get("price") or close)
        quote_amount = float(fill.get("quote") or batch_size)
        base_amount = float(fill.get("base_amount") or (quote_amount / price if price > 0 else 0.0))
        item = {
            "price": price,
            "signal_price": close,
            "quote": quote_amount,
            "base_amount": base_amount,
            "t": int(time.time()),
            "candle_ts": int(candle_ts or 0),
            "reason": signal.reason,
        }
        for key in ("price_impact_pct", "trade_fee", "tx", "quote_payload"):
            if key in fill:
                item[key] = fill[key]
        state.setdefault("entries", []).append(item)
        history_item = {
            "t": item["t"],
            "side": "BUY",
            "signal": signal.action,
            "price": price,
            "signal_price": close,
            "quote": quote_amount,
            "base_amount": base_amount,
            "candle_ts": int(candle_ts or 0),
            "reason": signal.reason,
        }
        for key in ("price_impact_pct", "trade_fee", "tx"):
            if key in fill:
                history_item[key] = fill[key]
        record_history(state, history_item)
        update_peak_price(state, price)
    elif signal.action == "SELL" and int(state.get("batches", 0)) > 0:
        entry = avg_entry(state) or close
        quote_in = sum(float(x.get("quote", 0)) for x in state.get("entries", []))
        base_out = float(fill.get("base_amount") or position_base_amount(state))
        quote_out = float(fill.get("quote") or (base_out * close if base_out > 0 else quote_in * close / entry if entry > 0 else 0.0))
        price = float(fill.get("price") or (quote_out / base_out if base_out > 0 else close))
        pnl = quote_out - quote_in
        pnl_pct = pnl / quote_in if quote_in > 0 else 0.0
        entries = list(state.get("entries", []))
        history_item = {
            "t": int(time.time()),
            "side": "SELL",
            "signal": signal.action,
            "price": price,
            "signal_price": close,
            "quote": quote_in,
            "quote_out": quote_out,
            "base_amount": base_out,
            "pnl_quote": pnl,
            "pnl_pct": pnl_pct,
            "reason": signal.reason,
            "entries": entries,
        }
        for key in ("price_impact_pct", "trade_fee", "tx"):
            if key in fill:
                history_item[key] = fill[key]
        record_history(state, history_item)
        state["paper_pnl_quote"] = round(float(state.get("paper_pnl_quote", 0.0)) + pnl, 8)
        state["batches"] = 0
        state["entries"] = []
        state.pop("peak_price", None)


def record_event(message: str) -> None:
    with STATE_LOCK:
        events = DASHBOARD_STATE.setdefault("events", [])
        events.insert(0, {"t": int(time.time()), "message": message})
        del events[80:]


def output_payload(
    args: argparse.Namespace,
    state: Dict[str, Any],
    signal: Signal,
    ma: Dict[str, float],
    candles: List[Candle],
    periods: Dict[str, int],
    bar: str,
    balances: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    close = candles[-1].close
    entries = state.get("entries", [])
    entry = avg_entry(state)
    drawdown_pct = max((entry - close) / entry, 0.0) if entry else 0.0
    return {
        "ok": True,
        "updated_at": int(time.time()),
        "mode": args.mode,
        "chain": args.chain,
        "base_token": args.base_token,
        "quote_token": args.quote_token,
        "timeframe": bar,
        "close": close,
        "ma": ma,
        "ma_labels": ma_labels(periods),
        "signal": signal.action,
        "reason": signal.reason,
        "support": signal.support,
        "position": {
            "batches": int(state.get("batches", 0)),
            "max_batches": args.max_batches,
            "avg_entry": entry,
            "peak_price": state.get("peak_price"),
            "drawdown_pct": drawdown_pct,
            "buy_paused": bool(args.loss_pause_pct > 0 and drawdown_pct >= args.loss_pause_pct),
            "entries": entries,
        },
        "paper_pnl_quote": float(state.get("paper_pnl_quote", 0.0)),
        "wallet": balances or {},
        "history": visible_history(state),
        "candles": [{"ts": c.ts, "open": c.open, "high": c.high, "low": c.low, "close": c.close} for c in candles[-20:]],
        "params": {
            "fast_period": periods["fast"],
            "mid_period": periods["mid"],
            "slow_period": periods["slow"],
            "timeframe": bar,
            "support_tolerance": args.support_tolerance,
            "resistance_tolerance": args.resistance_tolerance,
            "stop_loss_pct": args.stop_loss_pct,
            "auto_stop_loss": bool(args.stop_loss_pct > 0),
            "loss_pause_pct": args.loss_pause_pct,
            "drawdown_alert_pct": args.drawdown_alert_pct,
            "trailing_profit_pct": args.trailing_profit_pct,
            "trailing_drop_pct": args.trailing_drop_pct,
            "min_native_balance": args.min_native_balance,
            "take_profit_pct": args.take_profit_pct,
            "batch_size": args.batch_size,
            "min_ma_spread_pct": args.min_ma_spread_pct,
            "min_expected_edge_pct": args.min_expected_edge_pct,
            "max_quote_cost_pct": args.max_quote_cost_pct,
            "require_second_batch_new_candle": args.require_second_batch_new_candle,
            "second_batch_min_extra_drop_pct": args.second_batch_min_extra_drop_pct,
        },
    }


def evaluate_once(args: argparse.Namespace) -> Dict[str, Any]:
    check_onchainos_version()
    status = run_onchainos(["wallet", "status"], timeout=20)
    if args.mode == "live" and not json.dumps(status).lower().count("true"):
        raise RuntimeError("wallet status did not confirm login; refusing live mode")

    state_path = Path(args.state_file)
    state = load_state(state_path)
    periods = periods_from_args(args)
    bar = normalize_timeframe(args.timeframe)
    required_candles = periods["slow"] + 1
    limit = max(args.limit, required_candles)
    candles = fetch_candles(args.chain, args.base_token, limit, bar, required_candles)
    close = candles[-1].close
    update_peak_price(state, close)
    save_state(state_path, state)
    balances = wallet_balances(args)
    signal, ma = detect_signal(
        candles,
        state,
        periods,
        args.max_batches,
        args.support_tolerance,
        args.resistance_tolerance,
        args.stop_loss_pct,
        args.take_profit_pct,
        args.loss_pause_pct,
        args.drawdown_alert_pct,
        args.trailing_profit_pct,
        args.trailing_drop_pct,
        args.min_ma_spread_pct,
        args.require_second_batch_new_candle,
        args.second_batch_min_extra_drop_pct,
    )

    if signal.action.startswith("BUY"):
        ok, reason = buy_balance_check(args)
        if not ok:
            signal = Signal("HOLD", f"buy skipped: {reason}")
            payload = output_payload(args, state, signal, ma, candles, periods, bar, balances)
            record_event(f"{signal.action}: {signal.reason}")
            return payload
        quote_result = quote(args.chain, args.quote_token, args.base_token, args.batch_size)
        cost_pct = quote_cost_pct(quote_result, args.batch_size)
        expected_profit_pct = min(
            pct for pct in (args.take_profit_pct, args.trailing_profit_pct) if pct and pct > 0
        ) if (args.take_profit_pct > 0 or args.trailing_profit_pct > 0) else 0.0
        expected_edge_pct = expected_profit_pct - cost_pct
        if args.max_quote_cost_pct > 0 and cost_pct > args.max_quote_cost_pct:
            signal = Signal("HOLD", f"buy skipped: quote cost {cost_pct:.2%} > {args.max_quote_cost_pct:.2%}")
            payload = output_payload(args, state, signal, ma, candles, periods, bar, balances)
            record_event(f"{signal.action}: {signal.reason}")
            return payload
        if args.min_expected_edge_pct > 0 and expected_profit_pct > 0 and expected_edge_pct < args.min_expected_edge_pct:
            signal = Signal("HOLD", f"buy skipped: expected edge {expected_edge_pct:.2%} < {args.min_expected_edge_pct:.2%}")
            payload = output_payload(args, state, signal, ma, candles, periods, bar, balances)
            record_event(f"{signal.action}: {signal.reason}")
            return payload
        fill = fill_from_quote(quote_result, "BUY", close, args.batch_size)
        if args.mode == "live":
            execute_result = execute_swap(args.chain, args.quote_token, args.base_token, args.batch_size, args.wallet, args.slippage)
            attach_execution_meta(fill, execute_result)
        if args.mode in ("paper", "live"):
            apply_paper(state, signal, close, args.batch_size, candles[-1].ts, fill)
            save_state(state_path, state)
    elif signal.action == "SELL" and int(state.get("batches", 0)) > 0:
        sell_amount = position_base_amount(state) if args.mode == "live" else args.batch_size
        if args.mode == "live" and sell_amount <= 0:
            raise RuntimeError("live sell signal, but tracked strategy base position is zero")
        if args.mode == "live":
            wallet_base_amount = token_balance(args.chain, args.base_token)
            sell_amount = min(sell_amount, wallet_base_amount)
            if sell_amount <= 0:
                raise RuntimeError("live sell signal, but onchainOS wallet balance for base token is zero")
        quote_result = quote(args.chain, args.base_token, args.quote_token, sell_amount)
        fill = fill_from_quote(quote_result, "SELL", close, sell_amount)
        if args.mode == "live":
            execute_result = execute_swap(args.chain, args.base_token, args.quote_token, sell_amount, args.wallet, args.slippage)
            attach_execution_meta(fill, execute_result)
        if args.mode in ("paper", "live"):
            apply_paper(state, signal, close, args.batch_size, candles[-1].ts, fill)
            save_state(state_path, state)

    payload = output_payload(args, state, signal, ma, candles, periods, bar, balances)
    record_event(f"{signal.action}: {signal.reason}")
    return payload


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path in ("/", "/dashboard"):
            html = DASHBOARD_HTML.read_bytes()
            self._send(200, "text/html; charset=utf-8", html)
            return
        if self.path == "/api/state":
            with STATE_LOCK:
                body = json.dumps(DASHBOARD_STATE, ensure_ascii=False).encode("utf-8")
            self._send(200, "application/json; charset=utf-8", body)
            return
        self._send(404, "text/plain; charset=utf-8", b"not found")


def update_dashboard_state(payload: Dict[str, Any]) -> None:
    with STATE_LOCK:
        events = DASHBOARD_STATE.get("events", [])
        DASHBOARD_STATE.clear()
        DASHBOARD_STATE.update(payload)
        DASHBOARD_STATE["events"] = events


def run_dashboard(args: argparse.Namespace) -> int:
    if not DASHBOARD_HTML.exists():
        raise SystemExit(f"missing dashboard asset: {DASHBOARD_HTML}")
    server = HTTPServer((args.host, args.port), DashboardHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print(f"Dashboard: http://{args.host}:{args.port}")
    while True:
        try:
            payload = evaluate_once(args)
            update_dashboard_state(payload)
            print(f"{time.strftime('%H:%M:%S')} {payload['signal']} close={payload['close']:.10g}")
        except Exception as exc:
            record_event(f"ERROR: {exc}")
            with STATE_LOCK:
                DASHBOARD_STATE.update({"ok": False, "updated_at": int(time.time()), "error": str(exc)})
            print(f"ERROR: {exc}", file=sys.stderr)
        time.sleep(args.loop_sec)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Configurable 3/5/7-style MA bot using onchainOS")
    parser.add_argument("--mode", choices=["signal", "paper", "live"], default="paper")
    parser.add_argument("--chain", required=True)
    parser.add_argument("--base-token", required=True, help="Token being bought/sold")
    parser.add_argument("--quote-token", required=True, help="Funding token, e.g. USDC/USDT/SOL token address")
    parser.add_argument("--wallet", required=True)
    parser.add_argument("--batch-size", type=float, required=True, help="Human-readable quote-token amount per batch")
    parser.add_argument("--max-batches", type=int, default=2)
    parser.add_argument("--state-file", default=".ma_trend_state.json")
    parser.add_argument("--fast-period", type=int, default=3, help="Fast MA period, default 3")
    parser.add_argument("--mid-period", type=int, default=5, help="Middle/support MA period, default 5")
    parser.add_argument("--slow-period", type=int, default=7, help="Slow/deeper-support MA period, default 7")
    parser.add_argument("--timeframe", default="hour", help="Candle timeframe: hour/1H or day/1D")
    parser.add_argument("--support-tolerance", type=float, default=0.004)
    parser.add_argument("--resistance-tolerance", type=float, default=0.003)
    parser.add_argument("--stop-loss-pct", type=float, default=0.08)
    parser.add_argument("--loss-pause-pct", type=float, default=0.0, help="Pause new buys when unrealized drawdown reaches this level; does not sell")
    parser.add_argument("--drawdown-alert-pct", type=float, default=0.0, help="Emit manual-review HOLD reason when drawdown reaches this level; does not sell")
    parser.add_argument("--take-profit-pct", type=float, default=0.0)
    parser.add_argument("--trailing-profit-pct", type=float, default=0.0, help="Activate trailing take profit after this unrealized gain")
    parser.add_argument("--trailing-drop-pct", type=float, default=0.0, help="Sell when price drops this much from peak after trailing activation")
    parser.add_argument("--min-native-balance", type=float, default=0.0, help="Minimum native token balance required before a buy")
    parser.add_argument("--min-ma-spread-pct", type=float, default=0.003, help="Skip new buys when fast-slow MA spread is below this share of price")
    parser.add_argument("--min-expected-edge-pct", type=float, default=0.008, help="Skip buys when target/trailing profit minus quote cost is below this level")
    parser.add_argument("--max-quote-cost-pct", type=float, default=0.01, help="Skip buys when estimated price impact plus fee exceeds this level")
    parser.add_argument("--require-second-batch-new-candle", dest="require_second_batch_new_candle", action="store_true", default=True)
    parser.add_argument("--allow-same-candle-second-batch", dest="require_second_batch_new_candle", action="store_false")
    parser.add_argument("--second-batch-min-extra-drop-pct", type=float, default=0.002, help="Allow same-candle second batch only after this extra drop below slow MA")
    parser.add_argument("--slippage", type=float, default=1.0)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--confirm", default="")
    parser.add_argument("--dashboard", action="store_true", help="Serve the visual dashboard and keep polling")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3577)
    parser.add_argument("--loop-sec", type=int, default=60)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.mode == "live" and args.confirm != "CONFIRM":
        raise SystemExit("live mode requires --confirm CONFIRM")

    if args.dashboard:
        return run_dashboard(args)

    payload = evaluate_once(args)
    labels = payload["ma_labels"]
    ma_text = " ".join(f"{labels[key]}={payload['ma'][key]:.10g}" for key in ("fast", "mid", "slow"))
    print(f"{args.base_token[:8]} {payload['timeframe']} close: {payload['close']:.10g}")
    print(ma_text)
    print(f"Signal: {payload['signal']}")
    print(f"Reason: {payload['reason']}")
    print(f"Position: {payload['position']['batches']}/{args.max_batches} batches")
    print(f"Paper PnL: {payload['paper_pnl_quote']:+.6f} quote")
    print(f"Mode: {args.mode}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
