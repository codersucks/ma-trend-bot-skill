#!/usr/bin/env python3
"""Configurable 3/5/7-style MA bot powered by onchainOS CLI.

Modes:
  signal  - print the current signal only
  paper   - update a local paper-position state file
  live    - execute swaps through `onchainos swap execute` after --confirm CONFIRM
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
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


@dataclass
class Candle:
    ts: int
    open: float
    high: float
    low: float
    close: float


@dataclass
class Signal:
    action: str
    reason: str
    support: str = ""


def run_onchainos(args: List[str], timeout: int = 30) -> Dict[str, Any]:
    cmd = ["onchainos"] + args
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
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
            text=True,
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
        return {"batches": 0, "entries": [], "paper_pnl_quote": 0.0}
    return json.loads(path.read_text(encoding="utf-8"))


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


def detect_signal(
    candles: List[Candle],
    state: Dict[str, Any],
    periods: Dict[str, int],
    max_batches: int,
    support_tolerance: float,
    resistance_tolerance: float,
    stop_loss_pct: float,
    take_profit_pct: float,
) -> Tuple[Signal, Dict[str, float]]:
    current = ma_pack(candles, periods)
    previous = ma_pack(candles, periods, -1)
    labels = ma_labels(periods)
    candle = candles[-1]
    batches = int(state.get("batches", 0))

    entry = avg_entry(state)
    if batches > 0 and entry:
        if candle.close <= entry * (1 - stop_loss_pct):
            return Signal("SELL", f"stop loss: close <= entry*(1-{stop_loss_pct:.2%})"), current
        if take_profit_pct > 0 and candle.close >= entry * (1 + take_profit_pct):
            return Signal("SELL", f"take profit: close >= entry*(1+{take_profit_pct:.2%})"), current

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
        if batches == 0 and mid_support:
            return Signal(
                f"BUY_{labels['mid']}",
                f"{order_text} rising/expanding; pullback held {labels['mid']}",
                labels["mid"],
            ), current
        if batches == 1 and slow_support:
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
            str(amount),
        ],
        timeout=30,
    )


def token_balance(chain: str, token: str) -> float:
    payload = run_onchainos(
        ["wallet", "balance", "--chain", chain, "--token-address", token, "--force"],
        timeout=30,
    )
    data = unwrap_data(payload)
    details = data.get("details", []) if isinstance(data, dict) else []
    for detail in details:
        for asset in detail.get("tokenAssets", []):
            addr = asset.get("tokenAddress") or asset.get("tokenContractAddress") or ""
            if addr.lower() == token.lower():
                return float(asset.get("balance") or 0)
    return 0.0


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
            str(amount),
            "--wallet",
            wallet,
            "--slippage",
            str(slippage),
        ],
        timeout=90,
    )


def apply_paper(state: Dict[str, Any], signal: Signal, close: float, batch_size: float) -> None:
    if signal.action.startswith("BUY"):
        state["batches"] = int(state.get("batches", 0)) + 1
        state.setdefault("entries", []).append({"price": close, "quote": batch_size, "t": int(time.time())})
    elif signal.action == "SELL" and int(state.get("batches", 0)) > 0:
        entry = avg_entry(state) or close
        quote_in = sum(float(x.get("quote", 0)) for x in state.get("entries", []))
        pnl = quote_in * (close - entry) / entry if entry > 0 else 0.0
        state["paper_pnl_quote"] = round(float(state.get("paper_pnl_quote", 0.0)) + pnl, 8)
        state["batches"] = 0
        state["entries"] = []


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
) -> Dict[str, Any]:
    close = candles[-1].close
    entries = state.get("entries", [])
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
            "avg_entry": avg_entry(state),
            "entries": entries,
        },
        "paper_pnl_quote": float(state.get("paper_pnl_quote", 0.0)),
        "candles": [{"ts": c.ts, "open": c.open, "high": c.high, "low": c.low, "close": c.close} for c in candles[-20:]],
        "params": {
            "fast_period": periods["fast"],
            "mid_period": periods["mid"],
            "slow_period": periods["slow"],
            "timeframe": bar,
            "support_tolerance": args.support_tolerance,
            "resistance_tolerance": args.resistance_tolerance,
            "stop_loss_pct": args.stop_loss_pct,
            "take_profit_pct": args.take_profit_pct,
            "batch_size": args.batch_size,
        },
    }


def evaluate_once(args: argparse.Namespace) -> Dict[str, Any]:
    check_onchainos_version()
    status = run_onchainos(["wallet", "status"], timeout=20)
    if args.mode == "live" and not json.dumps(status).lower().count("true"):
        raise SystemExit("wallet status did not confirm login; refusing live mode")

    state_path = Path(args.state_file)
    state = load_state(state_path)
    periods = periods_from_args(args)
    bar = normalize_timeframe(args.timeframe)
    required_candles = periods["slow"] + 1
    limit = max(args.limit, required_candles)
    candles = fetch_candles(args.chain, args.base_token, limit, bar, required_candles)
    signal, ma = detect_signal(
        candles,
        state,
        periods,
        args.max_batches,
        args.support_tolerance,
        args.resistance_tolerance,
        args.stop_loss_pct,
        args.take_profit_pct,
    )
    close = candles[-1].close

    if signal.action.startswith("BUY"):
        quote(args.chain, args.quote_token, args.base_token, args.batch_size)
        if args.mode == "live":
            execute_swap(args.chain, args.quote_token, args.base_token, args.batch_size, args.wallet, args.slippage)
        if args.mode in ("paper", "live"):
            apply_paper(state, signal, close, args.batch_size)
            save_state(state_path, state)
    elif signal.action == "SELL" and int(state.get("batches", 0)) > 0:
        sell_amount = token_balance(args.chain, args.base_token) if args.mode == "live" else args.batch_size
        if args.mode == "live" and sell_amount <= 0:
            raise SystemExit("live sell signal, but onchainOS wallet balance for base token is zero")
        quote(args.chain, args.base_token, args.quote_token, sell_amount)
        if args.mode == "live":
            execute_swap(args.chain, args.base_token, args.quote_token, sell_amount, args.wallet, args.slippage)
        if args.mode in ("paper", "live"):
            apply_paper(state, signal, close, args.batch_size)
            save_state(state_path, state)

    payload = output_payload(args, state, signal, ma, candles, periods, bar)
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
    parser.add_argument("--take-profit-pct", type=float, default=0.0)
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
