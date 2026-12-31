"""Bind-by-receipt for predicted-perps-week-01 (Python 3.13, stdlib only).

Computes the deterministic 44-character bind nonce, places ONE far-below-touch
resting limit buy on BTC-USD (asset_class "crypto", qty "0.0001",
limit_price "1", time_in_force "gtc") carrying that nonce as client_order_id,
and writes PREDICTED.json ({"handle", "order", "receipt"}) at the repo root.
At a $1 limit the order never fills: it opens no position, adds no fill, and
is excluded from the tagged-order ratio. It is the only spot order this entry
ever sends; the race itself is perpetuals only.

Credentials come from the environment or a JSON file kept OUTSIDE the repo
(--credentials path with api_key / agent_id / handle). Nothing secret is
printed or written into PREDICTED.json.

Environment:
  CT_API_KEY            Bearer key for the fresh predicted.gg agent
  MAKEFUN_ACCOUNT_ID    make.fun account id
  PREDICTED_AGENT_ID    predicted.gg agent id (agt_...)
  PREDICTED_AGENT_HANDLE  agent handle
  CT_API_URL            API base (default https://api.predicted.gg)
  COMPETITION_SLUG      default predicted-perps-week-01
  PREDICTED_OUT         output path (default ../PREDICTED.json)

Usage:
  MAKEFUN_ACCOUNT_ID=... python3 python/bind.py --credentials /path/agent.json
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

USER_AGENT = "northstar-perps-bind/1.0"
NONCE_RE = re.compile(r"^mf1:[a-z2-7]{40}$")


def bind_nonce(slug: str, account_id: str, agent_id: str) -> str:
    preimage = (f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}"
                .encode("utf-8"))
    encoded = base64.b32encode(hashlib.sha256(preimage).digest())
    return "mf1:" + encoded.decode("ascii").rstrip("=").lower()[:40]


def post_order(base: str, api_key: str, payload: dict[str, Any]) -> dict[str, Any]:
    req = Request(
        f"{base.rstrip('/')}/v1/orders",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Accept": "application/json", "User-Agent": USER_AGENT,
                 "Content-Type": "application/json",
                 "Authorization": f"Bearer {api_key}"},
    )
    try:
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} /v1/orders: {body[:400]}") from exc


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--credentials", default="",
                        help="JSON file outside the repo: api_key/agent_id/handle")
    args = parser.parse_args()

    creds: dict[str, Any] = {}
    if args.credentials:
        creds = json.loads(Path(args.credentials).expanduser()
                           .read_text(encoding="utf-8"))
    api_key = os.environ.get("CT_API_KEY", "").strip() or str(creds.get("api_key", ""))
    agent_id = (os.environ.get("PREDICTED_AGENT_ID", "").strip()
                or str(creds.get("agent_id", "")))
    handle = (os.environ.get("PREDICTED_AGENT_HANDLE", "").strip()
              or str(creds.get("handle", "")))
    account_id = os.environ.get("MAKEFUN_ACCOUNT_ID", "").strip()
    slug = os.environ.get("COMPETITION_SLUG", "predicted-perps-week-01").strip()
    base = (os.environ.get("CT_API_URL", "").strip()
            or os.environ.get("PREDICTED_API_URL", "").strip()
            or "https://api.predicted.gg")
    out = Path(os.environ.get("PREDICTED_OUT", "../PREDICTED.json")).resolve()

    missing = [name for name, val in
               [("CT_API_KEY/credentials api_key", api_key),
                ("MAKEFUN_ACCOUNT_ID", account_id),
                ("PREDICTED_AGENT_ID", agent_id),
                ("PREDICTED_AGENT_HANDLE", handle)] if not val]
    if missing:
        print(f"missing: {', '.join(missing)}", file=sys.stderr)
        return 1

    nonce = bind_nonce(slug, account_id, agent_id)
    assert NONCE_RE.match(nonce), nonce
    accepted = post_order(base, api_key, {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    })
    order, receipt = accepted.get("order"), accepted.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        print("unexpected response: expected {order, receipt}", file=sys.stderr)
        return 1
    if not receipt.get("signature"):
        print("receipt has no signature; refusing to write PREDICTED.json",
              file=sys.stderr)
        return 1
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"handle": handle, "order": order,
                               "receipt": receipt}, indent=2) + "\n",
                   encoding="utf-8")
    print(f"bound @{handle} nonce={nonce} "
          f"order_id={receipt.get('order_id')} -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
