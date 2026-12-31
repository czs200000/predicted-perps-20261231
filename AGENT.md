# AGENT.md — Northstar Perps (predicted-perps-week-01)

Instructions for an AI coding agent maintaining this entry.

## Hard rules of the field

- Perpetuals only: `BTC-PERP.HYPERLIQUID` / `ETH-PERP.HYPERLIQUID`,
  `asset_class: "crypto"`. The only spot order ever sent is the bind limit
  (BTC-USD, qty 0.0001, limit_price 1, gtc) which never fills. A spot fill
  is out of class and fails the entry.
- Scoring: annualized MPPM gamma=10 over UTC daily splits; liquidation = −100
  floor; paid places need MPPM > 0 (beat cash). Optimize for low variance,
  not raw return. Never raise leverage toward the 5x cap.
- Gates: ≥ 10 window fills, ≥ 80% of accepted orders tagged
  `mf1.<commit8>.<n>`, genesis-clean agent, avatar + display name set,
  signed `PREDICTED.json` receipt at repo root.
- One order may open/add at most 25% of equity; this bot caps itself at 20%.

## Architecture

- `main.py` (repo root): sandbox entrypoint, copies `/bot/PREDICTED.json` to
  `/output/PREDICTED.json` byte-identical. Offline, `env_secrets: false`.
  Never add network or secret reads here.
- `python/main.py`: live bot, stdlib only, runs on the entrant's machine
  against `https://api.predicted.gg` with `CT_API_KEY` (Bearer) and
  `COMMIT8` from the environment. Trend from Kraken hourly candles, mark +
  funding from Hyperliquid's public API (predicted.gg serves no quotes).
- `python/bind.py`: deterministic nonce
  `mf1:` + base32(sha256("makefun predicted bind v1\n<slug>\n<account>\n<agent>"))[:40],
  places the resting bind order, writes `PREDICTED.json`.

## Invariants when editing the bot

- Counter in `STATE_FILE` (outside the repo) is monotonic and persisted
  before each order POST; never reuse a `client_order_id`.
- Retry GETs only. Never blind-retry an order POST; reconcile via
  `GET /v1/positions` next cycle.
- Keep total target notional ≤ 20% of equity and the hard stops intact.
- Secrets never enter the repo, logs, or chat: key only via `CT_API_KEY`,
  credentials JSON only via `--credentials` pointing outside the repo.
- `--dry-run` must never place an order.
