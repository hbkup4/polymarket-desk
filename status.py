#!/usr/bin/env python3
"""Print live Polymarket US balances, working orders, and positions."""
from __future__ import annotations

import json
import os
from pathlib import Path

ROOT = Path(os.environ.get("POLYMARKET_ROOT", Path.home() / ".config" / "polymarket"))


def load_creds() -> None:
    creds = ROOT / "credentials"
    if creds.exists():
        for line in creds.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k, v)
    if not os.environ.get("POLYMARKET_KEY_ID") or not os.environ.get("POLYMARKET_SECRET_KEY"):
        raise SystemExit("BLOCKED: no Polymarket US API keys")


def main() -> None:
    load_creds()
    from polymarket_us import PolymarketUS

    c = PolymarketUS(
        key_id=os.environ["POLYMARKET_KEY_ID"],
        secret_key=os.environ["POLYMARKET_SECRET_KEY"],
    )
    orders = (c.orders.list() or {}).get("orders") or []
    working = [
        {
            "id": o.get("id"),
            "marketSlug": o.get("marketSlug"),
            "intent": o.get("intent"),
            "price": o.get("price"),
            "quantity": o.get("quantity"),
            "leavesQuantity": o.get("leavesQuantity"),
            "cumQuantity": o.get("cumQuantity"),
        }
        for o in orders
        if float(o.get("leavesQuantity") or 0) > 0
    ]
    pos = c.portfolio.positions()
    out = {
        "balances": c.account.balances(),
        "workingOrders": working,
        "workingSlugs": [w["marketSlug"] for w in working],
        "positions": pos,
    }
    print(json.dumps(out, default=str))


if __name__ == "__main__":
    main()
