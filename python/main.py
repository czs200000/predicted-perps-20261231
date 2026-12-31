"""Northstar Perps: a low-variance live bot for predicted-perps-week-01.

Runs continuously on the entrant's own machine against https://api.predicted.gg
(paper money). Stdlib only.

Why it is built this way
------------------------
Scoring is annualized MPPM with gamma=10 over UTC daily splits: the variance
penalty is steep, cash par (MPPM > 0) is the bar for a paid place, and one
liquidation scores the floor (-100). So this bot trades *small and slow*:

* BTC-PERP.HYPERLIQUID and ETH-PERP.HYPERLIQUID only, asset_class "crypto".
  Apart from the never-filling bind order it sends no spot order, ever.
* Total target notional <= 20% of equity (<= 10% per symbol), i.e. effective
  leverage <= 0.2x -- nowhere near the 5x cap or any liquidation price.
  One order is capped at 20% of equity, inside the 25% race cap.
* Trend following: EMA(12h) vs EMA(48h) seeded from Kraken hourly candles,
  sized by trend strength and scaled down when realized volatility is high.
  Weak trend means flat; cash is a position when MPPM punishes variance.
* Funding aware: Hyperliquid's public hourly funding rate shrinks or vetoes
  a position that would pay heavy funding (long into very positive funding,
  short into very negative funding).
* Hard stops: a position 2.2% underwater on its notional is flattened and
  that symbol cools down for 6h; a 3% equity drawdown from the persisted
  peak, or a 1.2% down UTC day, flattens everything and pauses.
* Slow: risk checks every 5 minutes, rebalance decisions every 30 minutes.
  An activity fallback makes small bounded adjustments late in the race so
  the >= 10 window-fill gate is met without churn for its own sake.

Order tagging: every race order carries client_order_id "mf1.<commit8>.<n>"
with <n> from a monotonic counter persisted in STATE_FILE *outside* the repo.
The counter is saved before each POST, so a crash can skip a number but can
never reuse one. GETs are retried with backoff; order POSTs are never blindly
retried -- after any POST outcome the next cycle reconciles from fresh
GET /v1/positions before trading again.

Environment (never commit the key):
  CT_API_KEY        Bearer key for the bound predicted.gg agent (required live)
  COMMIT8           First 8 hex chars of the submitted commit (RACE_COMMIT8 ok)
  CT_API_URL        API base (default https://api.predicted.gg; PREDICTED_API_URL ok)
  STATE_FILE        Counter/risk state path (default ~/.northstar-perps-state.json)
  BOT_LOG           Optional log file path (also printed to stdout)
  POLL_SEC          Risk-check interval seconds (default 300)
  REBALANCE_SEC     Rebalance interval seconds (default 1800)
  RACE_END          Race deadline ISO-8601 UTC (default 2027-01-02T23:48:00Z)

Usage:
  CT_API_KEY=... COMMIT8=<commit8> python3 python/main.py            # live loop
  CT_API_KEY=... COMMIT8=<commit8> python3 python/main.py --dry-run  # no orders
  python3 python/main.py --dry-run --once                            # keyless smoke test
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

USER_AGENT = "northstar-perps/1.0"
ASSET_CLASS = "crypto"
SYMBOLS = ("BTC-PERP.HYPERLIQUID", "ETH-PERP.HYPERLIQUID")
KRAKEN_PAIR = {"BTC-PERP.HYPERLIQUID": "XBTUSD", "ETH-PERP.HYPERLIQUID": "ETHUSD"}
HL_COIN = {"BTC-PERP.HYPERLIQUID": "BTC", "ETH-PERP.HYPERLIQUID": "ETH"}

MAX_SYMBOL_FRAC = 0.10        # target notional per symbol, share of equity
MAX_ORDER_FRAC = 0.20         # one order, share of equity (race cap is 0.25)
MIN_TRADE_FRAC = 0.006        # ignore dust rebalances below 0.6% of equity
TREND_DEADBAND = 0.0015       # EMA spread under 0.15% counts as no trend
TREND_FULL = 0.008            # EMA spread of 0.8% earns full size
STOP_ADVERSE = 0.022          # flatten a position 2.2% underwater on notional
FUNDING_SOFT = 0.00005        # hourly funding paid above this halves size
FUNDING_HARD = 0.00015        # hourly funding paid above this vetoes holding
PEAK_DRAWDOWN_LIMIT = 0.03
DAY_LOSS_LIMIT = 0.012
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Logger:
    def __init__(self, path: str) -> None:
        self.path = Path(path).expanduser() if path else None
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def __call__(self, msg: str) -> None:
        line = f"[{utcnow().isoformat(timespec='seconds')}] {msg}"
        print(line, flush=True)
        if self.path:
            try:
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError:
                pass  # stdout still has it; logging must never kill the bot


# --------------------------------------------------------------------------- #
# HTTP: GETs retry, POSTs do not
# --------------------------------------------------------------------------- #

def http_json(url: str, *, payload: Any = None, api_key: str = "",
              timeout: float = 20.0) -> Any:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = Request(url, data=data, headers=headers,
                  method="GET" if data is None else "POST")
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {url}: {body[:300]}") from exc


def get_with_retries(url: str, *, api_key: str = "", attempts: int = 3) -> Any:
    """Retry an idempotent GET (or a public read-only POST query) with backoff."""
    last: Exception | None = None
    for i in range(attempts):
        try:
            return http_json(url, api_key=api_key)
        except (RuntimeError, URLError, OSError, ValueError, HTTPException) as exc:
            last = exc
            if i + 1 < attempts:
                time.sleep(2.0 * (i + 1))
    raise RuntimeError(f"GET failed after {attempts} tries: {last}")


# --------------------------------------------------------------------------- #
# Public market data: Kraken candles for trend, Hyperliquid for mark+funding
# --------------------------------------------------------------------------- #

def ema(values: list[float], span: int) -> float:
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1.0 - k)
    return out


def trend_signal(symbol: str) -> tuple[float, float, float]:
    """Return (ema_spread, hourly_vol, last_close) from Kraken hourly candles."""
    pair = KRAKEN_PAIR[symbol]
    doc = get_with_retries(
        f"https://api.kraken.com/0/public/OHLC?pair={pair}&interval=60")
    result = doc.get("result") or {}
    rows = next((v for k, v in result.items() if k != "last"), [])
    closes = [float(r[4]) for r in rows if float(r[4]) > 0]
    if len(closes) < 60:
        raise RuntimeError(f"{symbol}: only {len(closes)} Kraken candles")
    closes = closes[-168:]  # one week of hours is plenty for EMA48
    spread = (ema(closes, 12) - ema(closes, 48)) / ema(closes, 48)
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
    recent = rets[-48:]
    mean = sum(recent) / len(recent)
    vol = math.sqrt(sum((r - mean) ** 2 for r in recent) / len(recent))
    return spread, vol, closes[-1]


def hyperliquid_marks() -> dict[str, tuple[float, float]]:
    """{symbol: (mark_price, hourly_funding)} from Hyperliquid's public API."""
    # metaAndAssetCtxs is a read-only query despite being a POST; retrying it
    # cannot place an order, so the retry loop is safe here (unlike /v1/orders).
    last: Exception | None = None
    for i in range(3):
        try:
            meta, ctxs = http_json("https://api.hyperliquid.xyz/info",
                                   payload={"type": "metaAndAssetCtxs"})
            break
        except (RuntimeError, URLError, OSError, ValueError, HTTPException) as exc:
            last = exc
            time.sleep(2.0 * (i + 1))
    else:
        raise RuntimeError(f"Hyperliquid marks failed: {last}")
    index = {a["name"]: i for i, a in enumerate(meta.get("universe", []))}
    out: dict[str, tuple[float, float]] = {}
    for symbol, coin in HL_COIN.items():
        if coin in index:
            ctx = ctxs[index[coin]]
            mark = float(ctx.get("markPx") or 0.0)
            funding = float(ctx.get("funding") or 0.0)
            if mark > 0:
                out[symbol] = (mark, funding)
    return out


# --------------------------------------------------------------------------- #
# Persistent state (outside the repo): order counter + risk memory
# --------------------------------------------------------------------------- #

class State:
    def __init__(self, path: Path, read_only: bool = False) -> None:
        self.path = path
        self.read_only = read_only  # dry-run never persists counter or risk state
        self.data: dict[str, Any] = {
            "seq": 0, "accepted_orders": 0, "peak_equity": 0.0,
            "day": "", "day_start_equity": 0.0,
            "cooldown_until": {}, "pause_until": 0.0, "last_rebalance": 0.0,
        }
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data.update(loaded)
            except (OSError, ValueError):
                pass  # a corrupt state file must not brick the bot

    def save(self) -> None:
        if self.read_only:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)  # atomic: a crash never leaves half a counter

    def next_seq(self) -> int:
        self.data["seq"] = int(self.data["seq"]) + 1
        self.save()  # persist BEFORE the POST: skip numbers, never reuse one
        return int(self.data["seq"])


# --------------------------------------------------------------------------- #
# Strategy
# --------------------------------------------------------------------------- #

def target_notional(symbol: str, equity: float, spread: float, vol: float,
                    funding: float, log: Logger) -> float:
    """Signed target notional for one symbol; 0 means flat."""
    if abs(spread) < TREND_DEADBAND:
        return 0.0
    strength = min(1.0, abs(spread) / TREND_FULL)
    size = equity * MAX_SYMBOL_FRAC * (0.4 + 0.6 * strength)
    # Volatility brake: hourly vol above ~0.6% shrinks size toward half.
    if vol > 0.006:
        size *= max(0.5, 0.006 / vol)
    direction = 1.0 if spread > 0 else -1.0
    # Funding the position would PAY each hour (positive funding: longs pay).
    paid = funding * direction
    if paid > FUNDING_HARD:
        log(f"{symbol}: funding {funding:+.6f}/h vetoes "
            f"{'long' if direction > 0 else 'short'}; target flat")
        return 0.0
    if paid > FUNDING_SOFT:
        size *= 0.5
        log(f"{symbol}: funding {funding:+.6f}/h halves size")
    return direction * size


class Bot:
    def __init__(self, args: argparse.Namespace) -> None:
        self.dry_run: bool = args.dry_run
        self.base = (os.environ.get("CT_API_URL", "").strip()
                     or os.environ.get("PREDICTED_API_URL", "").strip()
                     or "https://api.predicted.gg").rstrip("/")
        self.api_key = os.environ.get("CT_API_KEY", "").strip()
        self.commit8 = (os.environ.get("COMMIT8", "").strip()
                        or os.environ.get("RACE_COMMIT8", "").strip()).lower()
        self.poll_sec = max(30, int(os.environ.get("POLL_SEC", "300")))
        self.rebalance_sec = max(60, int(os.environ.get("REBALANCE_SEC", "1800")))
        race_end = os.environ.get("RACE_END", "2027-01-02T23:48:00Z").strip()
        self.race_end = datetime.fromisoformat(race_end.replace("Z", "+00:00"))
        state_path = Path(os.environ.get(
            "STATE_FILE", "~/.northstar-perps-state.json")).expanduser()
        self.state = State(state_path, read_only=self.dry_run)
        self.log = Logger(args.log_file or os.environ.get("BOT_LOG", ""))
        if not self.dry_run:
            if not self.api_key:
                raise SystemExit("CT_API_KEY is required for live trading")
            if not COMMIT8_RE.match(self.commit8):
                raise SystemExit("COMMIT8 must be the 8 hex chars of the "
                                 "submitted commit")
        elif self.commit8 and not COMMIT8_RE.match(self.commit8):
            raise SystemExit("COMMIT8 must be 8 hex chars when set")

    # -- account reads ------------------------------------------------------ #

    def account_and_positions(self) -> tuple[float, dict[str, dict[str, Any]]]:
        if not self.api_key:  # keyless dry-run smoke test on a flat $100k book
            return 100_000.0, {}
        account = get_with_retries(f"{self.base}/v1/account",
                                   api_key=self.api_key)
        equity = float(account.get("equity") or 0.0)
        if not math.isfinite(equity) or equity <= 0:
            raise RuntimeError("account equity unavailable or non-positive")
        doc = get_with_retries(f"{self.base}/v1/positions",
                               api_key=self.api_key)
        positions = {}
        for item in doc.get("items", []):
            if str(item.get("symbol")) in SYMBOLS:
                positions[str(item["symbol"])] = item
        return equity, positions

    # -- orders ------------------------------------------------------------- #

    def place(self, symbol: str, side: str, *, notional: float | None = None,
              qty_text: str | None = None, close: bool = False,
              equity: float, why: str) -> bool:
        """Place one tagged market order. Never retries the POST."""
        if notional is not None:
            cap = equity * MAX_ORDER_FRAC
            if notional > cap:
                notional = cap
            if notional < 50.0:
                self.log(f"{symbol}: skip {why}, notional ${notional:.2f} too small")
                return False
        seq = self.state.next_seq()
        client_id = f"mf1.{self.commit8 or 'dryrun00'}.{seq}"
        order: dict[str, Any] = {
            "client_order_id": client_id,
            "symbol": symbol,
            "asset_class": ASSET_CLASS,
            "side": side,
            "type": "market",
            "time_in_force": "gtc",
        }
        if close:
            order["position_effect"] = "close"
        if qty_text is not None:
            order["qty"] = qty_text
        else:
            order["notional"] = f"{notional:.2f}"
        desc = (f"{side} {symbol} "
                f"{'qty ' + qty_text if qty_text else '$' + format(notional, '.2f')}"
                f" id={client_id} ({why})")
        if self.dry_run:
            self.log(f"DRY-RUN would place {desc}")
            return True
        try:
            accepted = http_json(f"{self.base}/v1/orders", payload=order,
                                 api_key=self.api_key)
        except Exception as exc:  # refused or ambiguous: do NOT resend
            self.log(f"{symbol}: order not confirmed ({why}): {exc}; "
                     "will reconcile from positions next cycle")
            return False
        receipt = accepted.get("receipt") or {}
        placed = accepted.get("order") or {}
        self.state.data["accepted_orders"] = (
            int(self.state.data["accepted_orders"]) + 1)
        self.state.save()
        self.log(f"placed {desc} order={receipt.get('order_id') or placed.get('id')}"
                 f" status={placed.get('status', 'accepted')}")
        return True

    def flatten(self, symbol: str, pos: dict[str, Any], equity: float,
                why: str) -> bool:
        qty = float(pos.get("qty") or 0.0)
        if qty == 0:
            return False
        # Send the exact quantity text the API reported (minus its sign), so
        # a close lands precisely on flat with no float-repr surprises.
        qty_text = str(pos.get("qty")).lstrip("-")
        return self.place(symbol, "sell" if qty > 0 else "buy",
                          qty_text=qty_text, close=True,
                          equity=equity, why=why)

    # -- risk guards -------------------------------------------------------- #

    def risk_pause(self, equity: float) -> str:
        """Update peak/day memory; return a pause reason or ''."""
        data, now = self.state.data, utcnow()
        data["peak_equity"] = max(float(data["peak_equity"]), equity)
        today = now.date().isoformat()
        if data["day"] != today:
            data["day"], data["day_start_equity"] = today, equity
        self.state.save()
        if time.time() < float(data["pause_until"]):
            return "paused after earlier risk stop"
        peak = float(data["peak_equity"])
        if peak > 0 and equity < peak * (1.0 - PEAK_DRAWDOWN_LIMIT):
            data["pause_until"] = time.time() + 12 * 3600
            self.state.save()
            return f"equity {equity:.2f} is >3% below peak {peak:.2f}"
        day_start = float(data["day_start_equity"])
        if day_start > 0 and equity < day_start * (1.0 - DAY_LOSS_LIMIT):
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
            data["pause_until"] = midnight.timestamp() + 86400
            self.state.save()
            return f"down >1.2% on the UTC day ({day_start:.2f} -> {equity:.2f})"
        return ""

    def stop_checks(self, equity: float, positions: dict[str, dict[str, Any]],
                    marks: dict[str, tuple[float, float]]) -> set[str]:
        """Flatten stopped-out symbols; return symbols handled this cycle."""
        handled: set[str] = set()
        for symbol, pos in positions.items():
            qty = float(pos.get("qty") or 0.0)
            if qty == 0 or symbol not in marks:
                continue
            mark = marks[symbol][0]
            avg_cost = float(pos.get("avg_cost") or 0.0)
            adverse = (math.copysign(1.0, qty) * (mark / avg_cost - 1.0)
                       if avg_cost > 0 else 0.0)
            liq = float(pos.get("liquidation_price") or 0.0)
            near_liq = liq > 0 and abs(mark / liq - 1.0) < 0.25
            if adverse < -STOP_ADVERSE or near_liq:
                why = (f"hard stop: {adverse:+.2%} on notional"
                       if not near_liq else "mark within 25% of liquidation")
                if self.flatten(symbol, pos, equity, why):
                    self.state.data["cooldown_until"][symbol] = (
                        time.time() + 6 * 3600)
                    self.state.save()
                    handled.add(symbol)
        return handled

    # -- one cycle ---------------------------------------------------------- #

    def cycle(self) -> None:
        equity, positions = self.account_and_positions()
        marks = hyperliquid_marks()
        missing = [s for s in SYMBOLS if s not in marks]
        if missing:
            self.log(f"no Hyperliquid mark for {missing}; cycle skipped")
            return
        pause = self.risk_pause(equity)
        handled = self.stop_checks(equity, positions, marks)
        if pause:
            for symbol, pos in positions.items():
                if symbol not in handled:
                    self.flatten(symbol, pos, equity, f"risk pause: {pause}")
            self.log(f"risk pause ({pause}); flat and waiting")
            return
        now = time.time()
        if now - float(self.state.data["last_rebalance"]) < self.rebalance_sec \
                and not self.dry_run:
            return  # risk checks ran; strategy waits for its slow clock
        self.state.data["last_rebalance"] = now
        self.state.save()

        orders_this_cycle = 0
        targets: dict[str, float] = {}
        for symbol in SYMBOLS:
            if symbol in handled:
                continue
            mark, funding = marks[symbol]
            spread, vol, _close = trend_signal(symbol)
            cooldown = float(self.state.data["cooldown_until"].get(symbol, 0))
            target = (0.0 if now < cooldown else
                      target_notional(symbol, equity, spread, vol, funding,
                                      self.log))
            targets[symbol] = target
            pos = positions.get(symbol, {})
            qty = float(pos.get("qty") or 0.0)
            current = qty * mark
            self.log(f"{symbol}: mark={mark:.2f} funding={funding:+.6f}/h "
                     f"ema_spread={spread:+.3%} vol1h={vol:.3%} "
                     f"current=${current:,.0f} target=${target:,.0f} "
                     f"equity=${equity:,.0f}")
            if qty != 0 and (target == 0.0 or (target > 0) != (qty > 0)):
                # Flat target or a flip: close exactly first; a flip reopens
                # next cycle, so no order ever overshoots through flat.
                if self.flatten(symbol, pos, equity,
                                "target flat" if target == 0 else "trend flip"):
                    orders_this_cycle += 1
                continue
            delta = target - current
            if abs(delta) < equity * MIN_TRADE_FRAC:
                continue
            if self.place(symbol, "buy" if delta > 0 else "sell",
                          notional=abs(delta), equity=equity,
                          why=f"rebalance toward ${target:,.0f}"):
                orders_this_cycle += 1

        if orders_this_cycle == 0 and not handled:
            self.activity_fallback(equity, positions, marks, targets)

    def activity_fallback(self, equity: float,
                          positions: dict[str, dict[str, Any]],
                          marks: dict[str, tuple[float, float]],
                          targets: dict[str, float]) -> None:
        """Bounded small adjustments so the >=10-fill gate is safely met.

        Only late in the race and only while our accepted-order count is low.
        Adjustments alternate trim/add around the existing target, so exposure
        stays inside the same <=10%-per-symbol envelope.
        """
        accepted = int(self.state.data["accepted_orders"])
        hours_left = (self.race_end - utcnow()).total_seconds() / 3600.0
        need = (accepted < 6 and hours_left < 66) or \
               (accepted < 10 and hours_left < 48) or \
               (accepted < 14 and hours_left < 24)
        if not need or hours_left <= 0:
            return
        # Prefer adjusting the symbol with the larger open position; if flat
        # everywhere, probe 3% of equity in the stronger target's direction
        # (or long BTC if both targets are flat: a tiny, stop-protected probe).
        open_syms = [s for s in SYMBOLS
                     if float(positions.get(s, {}).get("qty") or 0.0) != 0]
        if open_syms:
            symbol = max(open_syms, key=lambda s: abs(
                float(positions[s]["qty"]) * marks[s][0]))
            qty = float(positions[symbol]["qty"])
            current = qty * marks[symbol][0]
            step = equity * 0.015
            # Alternate: trim toward flat on even counts, add back on odd.
            if accepted % 2 == 0 and abs(current) > step * 1.5:
                side = "sell" if qty > 0 else "buy"
                why = "activity fallback trim"
            elif abs(current) + step <= equity * MAX_SYMBOL_FRAC:
                side = "buy" if qty > 0 else "sell"
                why = "activity fallback add"
            else:
                side = "sell" if qty > 0 else "buy"
                why = "activity fallback trim"
            self.place(symbol, side, notional=step, equity=equity, why=why)
        else:
            symbol = max(SYMBOLS, key=lambda s: abs(targets.get(s, 0.0)))
            direction = 1.0 if targets.get(symbol, 0.0) >= 0 else -1.0
            self.place(symbol, "buy" if direction > 0 else "sell",
                       notional=equity * 0.03, equity=equity,
                       why="activity fallback probe (flat book, fills needed)")

    def run(self, once: bool) -> int:
        mode = "DRY-RUN" if self.dry_run else "LIVE"
        self.log(f"Northstar Perps {mode}: symbols={','.join(SYMBOLS)} "
                 f"commit8={self.commit8 or '(unset)'} poll={self.poll_sec}s "
                 f"rebalance={self.rebalance_sec}s "
                 f"accepted_so_far={self.state.data['accepted_orders']}")
        while True:
            try:
                self.cycle()
            except Exception as exc:  # one bad cycle never kills the loop
                self.log(f"cycle error (continuing): {exc}")
            if once:
                return 0
            time.sleep(self.poll_sec)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true",
                        help="compute and log orders without placing any")
    parser.add_argument("--once", action="store_true",
                        help="run a single cycle and exit")
    parser.add_argument("--log-file", default="",
                        help="also append log lines to this file")
    args = parser.parse_args()
    return Bot(args).run(once=args.once)


if __name__ == "__main__":
    raise SystemExit(main())
