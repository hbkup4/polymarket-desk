#!/usr/bin/env python3
"""Desk guards.

1. Cash floor: no NEW buy while withdrawable cash (displayedCash, bonus
   excluded) is under CASH_FLOOR, or account value (buyingPower plus the
   mark value of open positions) is under ACCOUNT_FLOOR. buyingPower is
   currentBalance minus the collateral held behind short (NO) positions, so
   that collateral is not counted twice. Floors are CASH_FLOOR 9 and
   ACCOUNT_FLOOR 15. A live trip also auto-reverts to paper.
2. Breaker: no NEW buy for the rest of the CT day once realized tc-temp- P&L
   settled that day is at or below -DAILY_LOSS_LIMIT, or once a losing streak
   of MAX_LOSS_STREAK settled tc-temp- trades is reached by a loss that settled
   that day. A win resets the streak.
3. Real sizing: quarter-Kelly, capped at 3% of real cash (bonus excluded) and
   a hard $1.00 cost per order, no $5 minimum. Total open weather exposure
   (resting tc-temp- buys plus filled tc-temp- positions at cost) is capped at
   10% of real cash. Under one contract is skipped as "below min size".

Sells and cancels never go through these checks. Read-only: nothing here
places, cancels, or modifies an order. act.py owns the live auto-revert write
to operator.json; this module only computes the numbers.
"""
from __future__ import annotations

import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(os.environ.get("POLYMARKET_ROOT", Path.home() / ".config" / "polymarket"))
_CFG = json.loads((ROOT / "config.json").read_text())

CASH_FLOOR = 9.00
ACCOUNT_FLOOR = 15.00  # was 35.00. Kept 2026-12-05.
DAILY_LOSS_LIMIT = 2.00  # was 5.00
MAX_LOSS_STREAK = 2  # was 3
KELLY = float(_CFG.get("kelly", 0.25))
# 3% of real cash, never looser than that even if config is higher.
BET_FRAC = min(float(_CFG.get("cash_frac", 0.03)), 0.03)
MAX_BET = float(_CFG.get("max_notional", 25))
MAX_ORDER_COST = 1.00  # hard cap of $1.00 cost per order
EXPOSURE_FRAC = 0.10  # was 0.15
MIN_CONTRACTS = 1.0
LIVE_PNL_TRIP = 3.00  # auto-revert if live weather P&L since arming drops by this
WEATHER_PREFIX = "tc-temp-"
CT = ZoneInfo("America/Chicago")


def _num(v) -> float | None:
    if isinstance(v, dict):
        v = v.get("value")
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _ts(raw) -> datetime | None:
    if not raw:
        return None
    s = str(raw).replace("Z", "+00:00")
    if "." in s:  # API sends nanoseconds; fromisoformat takes at most 6 digits
        head, rest = s.split(".", 1)
        digits = "".join(ch for ch in rest if ch.isdigit())
        tz = rest[len(digits):]
        s = f"{head}.{digits[:6]}{tz}"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---------- balances and exposure ----------

def balance_row(c) -> dict:
    return ((c.account.balances() or {}).get("balances") or [{}])[0]


def position_rows(c) -> list[dict]:
    data = (c.portfolio.positions() or {}).get("positions") or {}
    rows = data.values() if isinstance(data, dict) else data
    return [p for p in rows if isinstance(p, dict)]


def real_cash(bal: dict) -> float:
    """Withdrawable cash, bonus excluded. displayedCash, else availableToWithdraw."""
    for key in ("displayedCash", "availableToWithdraw"):
        v = _num(bal.get(key))
        if v is not None:
            return v
    return 0.0


def account_value(bal: dict, positions: list[dict]) -> float:
    """buyingPower plus the mark value of open positions.

    currentBalance already includes the collateral held
    behind short positions (marginRequirement), and that collateral is also
    inside each short's cashValue mark, so currentBalance + marks counted it
    twice. buyingPower = currentBalance - marginRequirement. It includes the
    promo bonus, as the site's balance does; spendable cash for the cash floor
    and sizing is real_cash(), which excludes the bonus.
    """
    marks = sum(_num(p.get("cashValue")) or 0.0 for p in positions)
    free = _num(bal.get("buyingPower"))
    if free is None:
        free = (_num(bal.get("currentBalance")) or 0.0) - (_num(bal.get("marginRequirement")) or 0.0)
    return free + marks


def _slug(p: dict) -> str:
    return p.get("marketSlug") or (p.get("marketMetadata") or {}).get("slug") or ""


def order_paid(o: dict) -> float | None:
    """Price per contract for the side bought. Order price is the YES price; BUY_SHORT pays 1 - price."""
    yes = _num(o.get("price"))
    if yes is None:
        return None
    return (1.0 - yes) if (o.get("intent") or "").endswith("BUY_SHORT") else yes


def weather_exposure(orders: list[dict], positions: list[dict]) -> float:
    """Resting tc-temp- buys (leaves x paid) plus open tc-temp- positions at cost."""
    total = 0.0
    for o in orders or []:
        if not _slug(o).startswith(WEATHER_PREFIX):
            continue
        if not (o.get("intent") or "").startswith("ORDER_INTENT_BUY_"):
            continue
        leaves = _num(o.get("leavesQuantity")) or 0.0
        paid = order_paid(o)
        if leaves > 0 and paid is not None:
            total += leaves * paid
    for p in positions or []:
        if not _slug(p).startswith(WEATHER_PREFIX):
            continue
        net = _num(p.get("netPositionDecimal")) or _num(p.get("netPosition")) or 0.0
        if abs(net) > 1e-6:
            total += abs(_num(p.get("cost")) or 0.0)
    return round(total, 4)


# ---------- sizing ----------

def bet_dollars_cap(cash: float, exposure: float) -> tuple[float, float]:
    """(per-bet cap, exposure room left). also hard-capped at $1."""
    cap = max(0.0, min(BET_FRAC * cash, MAX_BET, MAX_ORDER_COST))
    room = EXPOSURE_FRAC * cash - exposure
    return cap, room


def bet_qty(p: float, paid: float, cash: float, exposure: float = 0.0) -> tuple[float, str | None]:
    """Quarter-Kelly contracts on real cash. Returns (qty, None) or (0, reason)."""
    if not paid or paid <= 0 or paid >= 1 or p is None or p <= paid:
        return 0.0, "no edge"
    b = (1 - paid) / paid
    k = (p * b - (1 - p)) / b
    if k <= 0:
        return 0.0, "no edge"
    cap, room = bet_dollars_cap(cash, exposure)
    if room <= 0.005:
        return 0.0, "exposure cap"
    dollars = min(KELLY * k * cash, cap, room)
    qty = math.floor(dollars / paid * 100 + 1e-9) / 100
    if qty < MIN_CONTRACTS:
        return 0.0, "below min size"
    return round(qty, 2), None


def clip_qty(qty: float, paid: float, cash: float, exposure: float) -> tuple[float, str | None]:
    """Shrink a requested buy to the per-bet cap and the exposure room. Never grows it."""
    if not paid or paid <= 0:
        return 0.0, "below min size"
    cap, room = bet_dollars_cap(cash, exposure)
    if room <= 0.005:
        return 0.0, "exposure cap"
    limit = min(cap, room)
    if qty * paid > limit + 1e-9:
        qty = math.floor(limit / paid * 100 + 1e-9) / 100
    if qty < MIN_CONTRACTS:
        return 0.0, "below min size"
    return round(qty, 2), None


# ---------- realized weather P&L from API activity ----------

def _activities(c, max_pages: int = 80) -> list[dict]:
    out: list[dict] = []
    cursor = None
    types = ["ACTIVITY_TYPE_TRADE", "ACTIVITY_TYPE_POSITION_RESOLUTION"]
    for _ in range(max_pages):
        params: dict = {"types": types, "limit": 100}
        if cursor:
            params["cursor"] = cursor
        page = c.portfolio.activities(params) or {}
        out.extend(page.get("activities") or [])
        cursor = page.get("nextCursor")
        if page.get("eof") or not cursor:
            return out
    raise RuntimeError("activity history too long to page")


def _our_leg(order: dict) -> tuple[str, str] | None:
    """(BUY|SELL, LONG|SHORT) for our order."""
    intent = order.get("intent") or ""
    for act in ("BUY", "SELL"):
        for side in ("LONG", "SHORT"):
            if intent == f"ORDER_INTENT_{act}_{side}":
                return act, side
    action = (order.get("action") or "").replace("ORDER_ACTION_", "")
    outcome = order.get("outcomeSide") or ""
    if action in ("BUY", "SELL") and outcome in ("OUTCOME_SIDE_YES", "OUTCOME_SIDE_NO"):
        return action, "LONG" if outcome.endswith("YES") else "SHORT"
    return None


def settled_weather(c) -> list[dict]:
    """One row per tc-temp- market that is now flat: realized P&L and when it closed."""
    events: dict[str, list[tuple[datetime, str, dict]]] = {}
    for a in _activities(c):
        tr = a.get("trade")
        if tr:
            slug = tr.get("marketSlug") or ""
            if not slug.startswith(WEATHER_PREFIX):
                continue
            ex = tr.get("aggressorExecution") if tr.get("isAggressor") else tr.get("passiveExecution")
            if not ex:
                continue
            when = _ts(ex.get("transactTime") or tr.get("createTime"))
            events.setdefault(slug, []).append((when, "fill", ex))
            continue
        res = a.get("positionResolution")
        if res:
            slug = res.get("marketSlug") or ""
            if slug.startswith(WEATHER_PREFIX):
                events.setdefault(slug, []).append((_ts(res.get("updateTime")), "res", res))
    rows = []
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    for slug, evs in events.items():
        evs.sort(key=lambda e: e[0] or epoch)
        cash = 0.0
        net = 0.0  # +YES contracts, -NO contracts
        closed = None
        for when, kind, body in evs:
            if kind == "fill":
                leg = _our_leg(body.get("order") or {})
                q = _num(body.get("lastShares")) or 0.0
                yes = _num(body.get("lastPx"))
                if leg is None or yes is None or q <= 0:
                    continue
                act, side = leg
                px = yes if side == "LONG" else 1.0 - yes
                cash += px * q if act == "SELL" else -px * q
                cash -= _num(body.get("commissionNotionalCollected")) or 0.0
                sign = 1.0 if side == "LONG" else -1.0
                net += sign * q if act == "BUY" else -sign * q
            else:
                before = body.get("beforePosition") or {}
                n = _num(before.get("netPositionDecimal")) or _num(before.get("netPosition")) or 0.0
                mkt = body.get("market") or {}
                y = None
                try:
                    y = float(json.loads(mkt.get("outcomePrices") or "[]")[0])
                except (ValueError, IndexError, TypeError):
                    for s in mkt.get("marketSides") or []:
                        if s.get("long"):
                            y = _num(s.get("price"))
                if y is None:
                    continue
                cash += n * y if n > 0 else abs(n) * (1.0 - y)
                net = 0.0
            if abs(net) < 0.005:
                closed = when
            else:
                closed = None
        if closed is not None:
            rows.append({"slug": slug, "pnl": round(cash, 4), "closed": closed})
    rows.sort(key=lambda r: r["closed"])
    return rows


def breaker(settled: list[dict], now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(CT).date()
    day_pnl = round(sum(r["pnl"] for r in settled if r["closed"].astimezone(CT).date() == today), 2)
    streak = 0
    last_loss = None
    for r in reversed(settled):
        if r["pnl"] > 0.005:
            break
        if r["pnl"] < -0.005:
            streak += 1
            last_loss = last_loss or r["closed"]
    reason = None
    if day_pnl <= -DAILY_LOSS_LIMIT:
        reason = "daily loss limit"
    elif streak >= MAX_LOSS_STREAK and last_loss and last_loss.astimezone(CT).date() == today:
        reason = "loss streak"
    return {
        "reason": reason,
        "dayPnl": day_pnl,
        "lossStreak": streak,
        "lastLossCt": last_loss.astimezone(CT).isoformat() if last_loss else None,
        "ctDay": today.isoformat(),
    }


# ---------- live P&L and floors (numbers only; act.py writes paper mode) ----------

def floors_state(bal: dict, positions: list[dict]) -> dict:
    """Cash and account-value floors. Does not place or cancel anything."""
    cash = real_cash(bal)
    value = round(account_value(bal, positions), 2)
    return {
        "tripped": cash < CASH_FLOOR or value < ACCOUNT_FLOOR,
        "realCash": round(cash, 2),
        "accountValue": value,
        "cashFloor": CASH_FLOOR,
        "accountFloor": ACCOUNT_FLOOR,
    }


def _position_unrealized(p: dict) -> float:
    """Mark minus cost for one open position. Prefers an API unrealized field."""
    for key in ("unrealizedPnl", "unrealizedPnL", "unrealized_pnl", "unrealizedProfit"):
        v = _num(p.get(key))
        if v is not None:
            return v
    mark = _num(p.get("cashValue")) or 0.0
    cost = abs(_num(p.get("cost")) or 0.0)
    return mark - cost


def weather_pnl(c) -> dict:
    """All-time realized tc-temp- P&L plus unrealized marks on open tc-temp- positions.

    BTC and any non-weather slug are excluded. Used as the live auto-revert
    level; act.py subtracts the baseline stored at arming.
    """
    settled = settled_weather(c)
    realized = sum(r["pnl"] for r in settled)
    unrealized = 0.0
    open_n = 0
    for p in position_rows(c):
        if not _slug(p).startswith(WEATHER_PREFIX):
            continue
        net = _num(p.get("netPositionDecimal")) or _num(p.get("netPosition")) or 0.0
        if abs(net) <= 1e-6:
            continue
        unrealized += _position_unrealized(p)
        open_n += 1
    total = round(realized + unrealized, 4)
    return {
        "realized": round(realized, 4),
        "unrealized": round(unrealized, 4),
        "total": total,
        "openWeather": open_n,
        "settledWeather": len(settled),
    }


def live_trip_state(c, baseline: float | None) -> dict:
    """Whether live weather P&L since arming has dropped by LIVE_PNL_TRIP or more,
    or the cash/account floors have tripped. Fails closed (tripped) on error.
    """
    try:
        bal = balance_row(c)
        positions = position_rows(c)
        floors = floors_state(bal, positions)
        pnl = weather_pnl(c)
        cur = pnl["total"]
        delta = None if baseline is None else round(cur - float(baseline), 4)
        reasons = []
        if floors["tripped"]:
            reasons.append("cash floor")
        if delta is not None and delta <= -LIVE_PNL_TRIP:
            reasons.append("live pnl trip")
        return {
            "tripped": bool(reasons),
            "reasons": reasons,
            "floors": floors,
            "pnl": pnl,
            "baseline": baseline,
            "delta": delta,
            "tripAmount": LIVE_PNL_TRIP,
        }
    except Exception as e:
        return {
            "tripped": True,
            "reasons": ["guard check failed"],
            "error": str(e)[:160],
            "floors": None,
            "pnl": None,
            "baseline": baseline,
            "delta": None,
            "tripAmount": LIVE_PNL_TRIP,
        }


# ---------- the one gate every new buy goes through ----------

def guard_new_buy(c) -> dict | None:
    """None if a new buy may go ahead, else a NO TRADE payload. Fails closed."""
    try:
        bal = balance_row(c)
        positions = position_rows(c)
        cash = real_cash(bal)
        value = round(account_value(bal, positions), 2)
        if cash < CASH_FLOOR or value < ACCOUNT_FLOOR:
            return {
                "status": "NO TRADE",
                "reason": "cash floor",
                "realCash": round(cash, 2),
                "accountValue": value,
                "cashFloor": CASH_FLOOR,
                "accountFloor": ACCOUNT_FLOOR,
            }
        br = breaker(settled_weather(c))
        if br["reason"]:
            return {"status": "NO TRADE", **br}
    except Exception as e:  # never buy on a guard we could not compute
        return {"status": "NO TRADE", "reason": "guard check failed", "error": str(e)[:160]}
    return None
