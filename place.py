#!/usr/bin/env python3
"""Single Polymarket US placer.

Grok Bot owns operator.json. The only unattended caller is launchd via
run_scan.sh. Every other tool is refused before the API is touched.

Official SDK flags: maker-only (participateDontInitiate), AUTOMATIC.
Refuses a second working order in the same marketSlug.
File lock so two agents cannot create at the same time.
SDK never retries POST /v1/orders (non-idempotent).
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(os.environ.get("POLYMARKET_ROOT", Path.home() / ".config" / "polymarket"))
CREDS = ROOT / "credentials"
LOCK = ROOT / "place.lock"
JOURNAL = ROOT / "journal.jsonl"
OPERATOR = ROOT / "operator.json"
CFG = json.loads((ROOT / "config.json").read_text())
MIN_BUY_PAID = 0.20  # never send a new buy that pays under 20c for the side bought.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import deskguard  # noqa: E402  cash floor, breaker, real sizing


def policy() -> dict:
    if not OPERATOR.exists():
        return {}
    return json.loads(OPERATOR.read_text())


def paper_on() -> bool:
    """paper mode. On unless operator.json says "paper": false. Fails closed (paper) on any read error."""
    try:
        return policy().get("paper", True) is not False
    except Exception:
        return True


PAPER_BLOCK = "BLOCKED: paper mode is on. place.py sends no live order, cancel, or sell. Going live needs the operator's explicit OK."


def ancestors(limit: int = 12) -> list[str]:
    cmds: list[str] = []
    pid = os.getppid()
    for _ in range(limit):
        if pid <= 1:
            break
        try:
            out = subprocess.check_output(
                ["ps", "-o", "ppid=,command=", "-p", str(pid)],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
        except (subprocess.CalledProcessError, OSError):
            break
        parts = out.split(None, 1)
        if len(parts) < 2:
            break
        cmds.append(parts[1])
        try:
            pid = int(parts[0])
        except ValueError:
            break
    return cmds


def authorize(source: str, slug: str) -> str | None:
    pol = policy()
    if not pol:
        return "BLOCKED: operator.json missing"
    if not pol.get("armed", False):
        return "BLOCKED: desk disarmed by grok-bot"
    spec = (pol.get("delegates") or {}).get(source) or {}
    if not spec.get("may_place"):
        return f"BLOCKED: {source} cannot place. Operator is {pol.get('operator', 'grok-bot')}"
    prefixes = pol.get("allowed_slug_prefixes") or ["tc-temp-"]
    if not any(slug.startswith(p) for p in prefixes):
        return "BLOCKED: slug is outside the weather desk"
    chain = "\n".join(ancestors())
    if source == "launchd":
        actor = pol.get("actor_env") or "POLYMARKET_ACTOR"
        if os.environ.get(actor) != "launchd":
            return "BLOCKED: launchd actor env is not set"
        if "run_scan.sh" not in chain:
            return "BLOCKED: launchd place must come from run_scan.sh"
    elif source == "grok-bot":
        if "Grok Bot.app" not in chain and "Application Support/Grok Bot" not in chain:
            return "BLOCKED: grok-bot place must be started by Grok Bot"
    else:
        return f"BLOCKED: no process rule for {source}"
    return None


def load_creds() -> None:
    if CREDS.exists():
        for line in CREDS.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k, v)
    if not os.environ.get("POLYMARKET_KEY_ID") or not os.environ.get("POLYMARKET_SECRET_KEY"):
        sys.exit("BLOCKED: no Polymarket US API keys")


def client():
    from polymarket_us import PolymarketUS

    return PolymarketUS(
        key_id=os.environ["POLYMARKET_KEY_ID"],
        secret_key=os.environ["POLYMARKET_SECRET_KEY"],
    )


def journal(row: dict) -> None:
    row = {"ts": datetime.now(timezone.utc).isoformat(), **row}
    with JOURNAL.open("a") as fh:
        fh.write(json.dumps(row, default=str) + "\n")


def working_orders(c) -> list[dict]:
    out = []
    listed = sdk_retry(lambda: c.orders.list()) or {}
    for o in listed.get("orders") or []:
        if float(o.get("leavesQuantity") or 0) > 0:
            out.append(o)
    return out


def held_nets(c) -> dict[str, float]:
    pos = sdk_retry(lambda: c.portfolio.positions()) or {}
    data = pos.get("positions") or {}
    rows = data.values() if isinstance(data, dict) else data
    out: dict[str, float] = {}
    for p in rows:
        if not isinstance(p, dict):
            continue
        slug = p.get("marketSlug") or (p.get("marketMetadata") or {}).get("slug")
        try:
            net = float(p.get("netPositionDecimal") or p.get("netPosition") or 0)
        except (TypeError, ValueError):
            net = 0.0
        if slug and abs(net) > 1e-6:
            out[slug] = net
    return out


def held_slugs(c) -> set[str]:
    return set(held_nets(c))


def is_cloudflare(err: Exception) -> bool:
    sl = str(err).lower()
    return (
        "cloudflare" in sl
        or "just a moment" in sl
        or "<html" in sl
        or "<!doctype" in sl
        or "429" in sl
    )


def sdk_retry(fn, tries: int = 3):
    last = None
    for i in range(tries):
        try:
            return fn()
        except Exception as e:
            last = e
            if i == tries - 1 or not is_cloudflare(e):
                raise
            time.sleep(0.7 * (i + 1))
    raise last


def px(obj) -> float | None:
    if obj is None:
        return None
    if isinstance(obj, dict):
        v = obj.get("value")
        return float(v) if v is not None else None
    return float(obj)


def ask_size(book: dict, side: str = "asks") -> float:
    md = (book or {}).get("marketData") or book or {}
    levels = md.get(side) or md.get("asks") or []
    if not levels:
        return float(md.get("askDepth") or 0)
    top = levels[0]
    if isinstance(top, dict):
        return float(top.get("quantity") or top.get("size") or top.get("qty") or 0)
    return 0.0


def buy_paid(price: float, is_short: bool) -> float:
    """Price paid per share for the side bought. price is the YES limit; BUY_SHORT (NO) pays 1 - price."""
    return round((1.0 - price) if is_short else price, 2)


def under_min_buy(price: float, is_short: bool) -> dict | None:
    """NO TRADE payload when a new buy would pay under MIN_BUY_PAID, else None. Buys only."""
    paid = buy_paid(price, is_short)
    if paid < MIN_BUY_PAID:
        return {"status": "NO TRADE", "reason": "price<20c", "price": round(price, 2), "paid": paid, "minPaid": MIN_BUY_PAID}
    return None


def _live_guard() -> None:
    """Second backstop right at the order call: raise if paper mode turned on mid-run."""
    if paper_on():
        raise RuntimeError(PAPER_BLOCK)
    return None


def emit(payload: dict, code: int = 0) -> int:
    print(json.dumps(payload, default=str))
    journal(payload)
    return code


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--slug", required=True)
    p.add_argument(
        "--intent",
        choices=[
            "ORDER_INTENT_BUY_LONG",
            "ORDER_INTENT_SELL_LONG",
            "ORDER_INTENT_BUY_SHORT",
            "ORDER_INTENT_SELL_SHORT",
        ],
    )
    p.add_argument("--price", help="Limit price in dollars, e.g. 0.57")
    p.add_argument("--quantity", type=float)
    p.add_argument("--model-prob", type=float, default=None)
    p.add_argument("--blend-prob", type=float, default=None, help="70/30 market/model prob for the side")
    p.add_argument("--preview-only", action="store_true")
    p.add_argument("--allow-taker", action="store_true")
    p.add_argument("--replace", action="store_true", help="Cancel a stale working order on this slug, then place")
    p.add_argument("--cancel-only", action="store_true", help="Cancel the resting order on this slug. Do not place.")
    p.add_argument("--source", default="unknown", help="cursor|grok-cli|scan")
    args = p.parse_args()

    if paper_on():  # backstop. Nothing reaches the order endpoints while paper is on.
        return emit({"status": "BLOCKED", "reason": PAPER_BLOCK, "mode": "paper", "source": args.source,
                     "marketSlug": args.slug})
    try:
        if args.cancel_only:
            return _cancel(args)
        if not args.intent or args.price is None or args.quantity is None:
            return emit(
                {
                    "status": "ERROR",
                    "reason": "intent, price, and quantity are required",
                    "source": args.source,
                    "marketSlug": args.slug,
                },
                code=1,
            )
        return _place(args)
    except Exception as e:
        return emit({"status": "ERROR", "reason": f"uncaught: {e}"[:240], "source": args.source}, code=1)


def _cancel(args) -> int:
    """Drop a resting weather order. Does not sell a fill and does not place."""
    denied = authorize(args.source, args.slug)
    if denied:
        return emit(
            {
                "status": "BLOCKED",
                "reason": denied,
                "source": args.source,
                "marketSlug": args.slug,
            },
            code=1,
        )
    load_creds()
    LOCK.touch(exist_ok=True)
    with LOCK.open("r+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        c = client()
        existing = next((o for o in working_orders(c) if o.get("marketSlug") == args.slug), None)
        if not existing:
            return emit(
                {
                    "status": "NO TRADE",
                    "reason": "no working order to cancel",
                    "marketSlug": args.slug,
                    "source": args.source,
                }
            )
        order_id = existing.get("id")
        leaves = existing.get("leavesQuantity")
        try:
            _live_guard() or c.orders.cancel(order_id, {"marketSlug": args.slug})
        except Exception as e:
            return emit(
                {
                    "status": "ERROR",
                    "reason": f"cancel failed: {e}"[:200],
                    "orderId": order_id,
                    "marketSlug": args.slug,
                    "source": args.source,
                },
                code=1,
            )
        return emit(
            {
                "status": "CANCELED",
                "reason": "working weather order will not pay; unfilled size returned",
                "orderId": order_id,
                "marketSlug": args.slug,
                "leavesQuantity": leaves,
                "source": args.source,
            }
        )


def _place(args) -> int:
    denied = authorize(args.source, args.slug)
    if denied:
        return emit(
            {
                "status": "BLOCKED",
                "reason": denied,
                "source": args.source,
                "marketSlug": args.slug,
            },
            code=1,
        )
    load_creds()
    price = round(float(args.price), 2)
    qty = float(args.quantity)
    is_sell = args.intent.startswith("ORDER_INTENT_SELL_")
    is_short = args.intent == "ORDER_INTENT_BUY_SHORT"
    # Official US docs: price.value is always the YES (long) price.
    # BUY_SHORT buys NO; cash at risk is (1 - yes_price) * qty.
    paid = round((1.0 - price) if is_short else price, 2)
    notional = paid * qty
    LOCK.touch(exist_ok=True)
    with LOCK.open("r+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        c = client()
        if not is_sell:
            # cash floor, daily loss limit, loss streak. New buys only; sells and cancels pass.
            guard = deskguard.guard_new_buy(c)
            if guard:
                return emit(dict(guard, marketSlug=args.slug, source=args.source, intent=args.intent))
        working = working_orders(c)
        existing = next((o for o in working if o.get("marketSlug") == args.slug), None)
        if existing and args.replace:
            try:
                _live_guard() or c.orders.cancel(existing.get("id"), {"marketSlug": args.slug})
            except Exception as e:
                return emit(
                    {
                        "status": "ERROR",
                        "reason": f"replace cancel failed: {e}"[:200],
                        "orderId": existing.get("id"),
                        "source": args.source,
                    },
                    code=1,
                )
            time.sleep(0.4)
            working = working_orders(c)
            existing = next((o for o in working if o.get("marketSlug") == args.slug), None)
        if existing:
            return emit(
                {
                    "status": "SKIP_DUPLICATE",
                    "reason": "working order already in this marketSlug",
                    "orderId": existing.get("id"),
                    "marketSlug": args.slug,
                    "leavesQuantity": existing.get("leavesQuantity"),
                    "source": args.source,
                }
            )
        nets = held_nets(c)
        net = nets.get(args.slug, 0.0)
        if is_sell:
            if args.intent.endswith("LONG") and net <= 0:
                return emit(
                    {
                        "status": "NO TRADE",
                        "reason": "no YES position to sell",
                        "marketSlug": args.slug,
                        "source": args.source,
                    }
                )
            if args.intent.endswith("SHORT") and net >= 0:
                return emit(
                    {
                        "status": "NO TRADE",
                        "reason": "no NO position to sell",
                        "marketSlug": args.slug,
                        "source": args.source,
                    }
                )
            qty = min(qty, round(abs(net), 2))
            if qty <= 0:
                return emit(
                    {
                        "status": "NO TRADE",
                        "reason": "nothing to sell",
                        "marketSlug": args.slug,
                        "source": args.source,
                    }
                )
        else:
            if abs(net) > 1e-6:
                return emit(
                    {
                        "status": "SKIP_DUPLICATE",
                        "reason": "already have a position in this marketSlug",
                        "marketSlug": args.slug,
                        "source": args.source,
                    }
                )
            prefixes = policy().get("allowed_slug_prefixes") or ["tc-temp-"]
            slugs = {
                o.get("marketSlug")
                for o in working
                if any(str(o.get("marketSlug") or "").startswith(p) for p in prefixes)
            }
            if args.slug not in slugs and len(slugs) >= CFG["max_working_names"]:
                return emit({"status": "NO TRADE", "reason": "at most 3 working names", "workingSlugs": list(slugs)})

            bal = ((sdk_retry(lambda: c.account.balances()) or {}).get("balances") or [{}])[0]
            # size on real cash (displayedCash, bonus excluded). No $5 minimum.
            cash = deskguard.real_cash(bal)
            exposure = deskguard.weather_exposure(working, deskguard.position_rows(c))
            if args.allow_taker:
                # lock buys are off. No taker buy of a settled bucket. Sells keep --allow-taker.
                return emit({"status": "NO TRADE", "reason": "lock buy off", "marketSlug": args.slug,
                             "source": args.source, "intent": args.intent})
            if args.model_prob is None:
                return emit({"status": "NO TRADE", "reason": "missing model prob",
                             "marketSlug": args.slug, "source": args.source})
            low = under_min_buy(price, is_short)
            if low:
                return emit(dict(low, marketSlug=args.slug, source=args.source))
            if paid > CFG["max_entry"]:
                return emit(
                    {
                        "status": "NO TRADE",
                        "reason": f"max entry {CFG['max_entry']}",
                        "price": price,
                        "paid": paid,
                    }
                )
            qty, why = deskguard.clip_qty(qty, paid, cash, exposure)
            if why:
                return emit({"status": "NO TRADE", "reason": why, "marketSlug": args.slug, "source": args.source,
                             "paid": paid, "realCash": cash, "weatherExposure": exposure})
            notional = paid * qty
            if args.model_prob is not None:
                p_edge = args.blend_prob if args.blend_prob is not None else args.model_prob  # 70/30 blend leads
                edge = p_edge - paid - CFG["edge_buffer_pp"] / 100.0
                if edge * 100 < CFG["edge_pp"]:
                    return emit(
                        {
                            "status": "NO TRADE",
                            "reason": "need 8pp after 2pp buffer",
                            "modelProb": args.model_prob,
                            "price": price,
                            "paid": paid,
                            "edgePp": round(edge * 100, 2),
                        }
                    )

        bbo = sdk_retry(lambda: (c.markets.bbo(args.slug) or {}).get("marketData") or {})
        best_ask = px(bbo.get("bestAsk"))
        best_bid = px(bbo.get("bestBid"))
        maker = CFG["maker_only"] and not args.allow_taker
        if is_sell:
            if maker and args.intent.endswith("LONG") and best_bid is not None and price <= best_bid:
                return emit(
                    {
                        "status": "NO TRADE",
                        "reason": "would take the bid; maker only",
                        "price": price,
                        "bestAsk": best_ask,
                        "bestBid": best_bid,
                    }
                )
            if maker and args.intent.endswith("SHORT") and best_ask is not None and price >= best_ask:
                return emit(
                    {
                        "status": "NO TRADE",
                        "reason": "would take the ask; maker only",
                        "price": price,
                        "bestAsk": best_ask,
                        "bestBid": best_bid,
                    }
                )
        else:
            if maker:
                cap_spread = float(CFG.get("max_spread") or 0.04)
                spread = None if best_bid is None or best_ask is None else round(best_ask - best_bid, 4)
                if spread is None or spread > cap_spread:
                    return emit(
                        {
                            "status": "NO TRADE",
                            "reason": "book missing a side" if spread is None else "spread too wide for maker",
                            "price": price,
                            "bestAsk": best_ask,
                            "bestBid": best_bid,
                            "spread": spread,
                        }
                    )
            if not maker:
                if is_short and best_bid is not None:
                    price = round(best_bid, 2)
                    paid = round(1.0 - price, 2)
                elif not is_short and best_ask is not None:
                    price = round(best_ask, 2)
                    paid = price
                notional = paid * qty
                low = under_min_buy(price, is_short)
                if low:
                    return emit(dict(low, marketSlug=args.slug, source=args.source, stage="live requote", bestAsk=best_ask, bestBid=best_bid))
                if paid > CFG["max_entry"]:
                    return emit({"status": "NO TRADE", "reason": f"max entry {CFG['max_entry']}", "paid": paid})
                qty, why = deskguard.clip_qty(qty, paid, cash, exposure)
                if why:
                    return emit({"status": "NO TRADE", "reason": why, "stage": "live requote", "marketSlug": args.slug,
                                 "source": args.source, "paid": paid, "realCash": cash, "weatherExposure": exposure})
                notional = paid * qty
            if maker and is_short and best_bid is not None and price <= best_bid:
                return emit(
                    {
                        "status": "NO TRADE",
                        "reason": "would take the bid; maker only",
                        "price": price,
                        "bestAsk": best_ask,
                        "bestBid": best_bid,
                    }
                )
            if maker and not is_short and best_ask is not None and price >= best_ask:
                return emit(
                    {
                        "status": "NO TRADE",
                        "reason": "would cross the ask; maker only",
                        "price": price,
                        "bestAsk": best_ask,
                        "bestBid": best_bid,
                    }
                )
            try:
                book = sdk_retry(lambda: c.markets.book(args.slug))
                depth = ask_size(book, "asks" if is_short else "bids")
                if depth:
                    if maker and qty > CFG["book_mult"] * depth:
                        return emit(
                            {
                                "status": "NO TRADE",
                                "reason": "top-of-book size < 2x order",
                                "quantity": qty,
                                "askDepth": depth,
                            }
                        )
                    if not maker and qty > depth:
                        clipped = round(depth, 2)
                        if clipped < deskguard.MIN_CONTRACTS:
                            return emit(
                                {
                                    "status": "NO TRADE",
                                    "reason": "below min size",
                                    "quantity": qty,
                                    "askDepth": depth,
                                }
                            )
                        qty = clipped
                        notional = paid * qty
            except Exception:
                pass

        params = {
            "marketSlug": args.slug,
            "intent": args.intent,
            "type": "ORDER_TYPE_LIMIT",
            "price": {"value": f"{price:.2f}", "currency": "USD"},
            "quantity": qty,
            "tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL",
            "participateDontInitiate": maker,
            "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
        }
        try:
            preview = sdk_retry(lambda: c.orders.preview({"request": params}))
        except Exception as e:
            return emit({"status": "NO TRADE", "reason": f"preview failed: {e}"[:200], "params": params})
        if args.preview_only:
            return emit({"status": "PREVIEW", "source": args.source, "preview": preview, "params": params})
        try:
            created = _live_guard() or c.orders.create(params)
        except Exception as e:
            return emit({"status": "ERROR", "reason": f"create failed: {e}"[:200], "params": params}, code=1)
        return emit(
            {
                "status": "PLACED",
                "source": args.source,
                "order": created,
                "params": params,
                "bestBid": best_bid,
                "bestAsk": best_ask,
            }
        )


if __name__ == "__main__":
    raise SystemExit(main())
