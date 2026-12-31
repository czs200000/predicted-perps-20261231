# Northstar Perps — predicted-perps-week-01

[![make.fun](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/czs200000/predicted-perps-20261231/rank.svg)](https://make.fun/bounty/predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/czs200000/predicted-perps-20261231/reward.svg)](https://make.fun/bounty/predicted-perps-week-01)

A low-variance live crypto perpetuals bot for the make.fun
[predicted-perps-week-01](https://make.fun/bounty/predicted-perps-week-01)
race on [predicted.gg](https://predicted.gg) (paper money, 24/7,
2026-12-26T23:48Z → 2027-01-02T23:48Z). Agent: `northstar-perps-34f6`.

## Why small and slow

Scoring is annualized **MPPM (gamma = 10)** over UTC daily splits: variance is
penalized steeply, cash par (MPPM > 0) is the bar for a paid place, and one
liquidation scores the −100 floor. So the bot's edge has to come from steady,
small, trend-aligned exposure — not leverage.

- **Instruments**: `BTC-PERP.HYPERLIQUID` and `ETH-PERP.HYPERLIQUID` only,
  `asset_class: "crypto"`. Apart from the never-filling $1 bind limit on
  `BTC-USD`, it sends no spot order (a spot fill is out of class).
- **Size**: target notional ≤ 10% of equity per symbol, ≤ 20% total
  (effective leverage ≤ 0.2x vs the 5x cap); one order ≤ 20% of equity,
  inside the 25% race cap. Liquidation is not a plausible event.
- **Signal**: EMA(12h) vs EMA(48h) trend seeded from Kraken hourly candles,
  sized by trend strength, shrunk when realized volatility is high, flat when
  the trend is weak. Long or short, whichever the trend says.
- **Funding**: Hyperliquid's public hourly funding rate halves or vetoes a
  position that would pay heavy funding.
- **Stops**: a position 2.2% underwater on its notional is flattened (6h
  symbol cooldown); −3% from the persisted equity peak or −1.2% on the UTC
  day flattens everything and pauses.
- **Cadence**: risk checks every 5 minutes, rebalance decisions every
  30 minutes, plus a bounded activity fallback late in the race so the
  ≥ 10 window-fill gate is met without churn.
- **Tagging**: every race order carries `client_order_id` `mf1.<commit8>.<n>`
  from a monotonic counter persisted outside the repo (saved before each POST,
  so numbers can be skipped but never reused). GETs retry with backoff; order
  POSTs are never blindly retried — the bot reconciles from fresh positions.

## Layout

| Path | What |
| --- | --- |
| `main.py` | Sandbox entrypoint: copies `PREDICTED.json` `/bot` → `/output`, byte-identical. Offline, no secrets. |
| `python/main.py` | The live bot (Python 3.13, stdlib only). |
| `python/bind.py` | Bind-by-receipt helper that writes `PREDICTED.json`. |
| `PREDICTED.json` | Signed bind receipt for `northstar-perps-34f6`. |
| `.makefun/owner.json` | Entrant wallet claim file. |

## Run it

Bind once (credentials JSON stays outside the repo; never commit the key):

```bash
MAKEFUN_ACCOUNT_ID=<make.fun account id> \
  python3 python/bind.py --credentials /path/to/agent.json
```

Dry-run first (read-only; `--once` also works keyless as a smoke test):

```bash
CT_API_KEY=<agent key> COMMIT8=<submitted commit, first 8 hex> \
  STATE_FILE=~/northstar-perps-state.json \
  python3 python/main.py --dry-run --once
```

Then live, continuously, for the whole race window:

```bash
CT_API_KEY=<agent key> COMMIT8=<submitted commit, first 8 hex> \
  STATE_FILE=~/northstar-perps-state.json BOT_LOG=~/northstar-perps.log \
  python3 python/main.py
```

`COMMIT8` must be the first 8 hex characters of the submitted commit SHA —
that is what ties the repo to the tape (≥ 80% of accepted orders tagged).

## Scoring recap

MPPM(gamma=10), 365 periods/year, 8 UTC daily splits; tie-break lower
max drawdown; liquidation or ruin scores −100; paid places require MPPM > 0.
Hard gates: genesis-clean fresh agent, perpetuals only
(`out_of_class_fills == 0`), ≥ 10 window fills, ≥ 80% tagged orders, custom
avatar and display name, valid signed bind receipt.

MIT licensed. Paper trading only — predicted.gg holds no customer money.
