#!/usr/bin/env python3
"""Score the paper desk.

Resolves paper buys in paper/ledger.csv against the NWS Daily Climate Report (CLI) high for the market's
station and day (the settlement source named in every tc-temp market's rules), via IEM's CLI archive.
Reports paper P&L after fees, hit rate, and Brier scores for the model, the 70/30 blend, and the market mid
on the same markets, plus the same Brier scores on every priced bucket in paper/forecasts.csv.
Prints the go-live gate (75 resolved paper trades, positive P&L after fees, and model Brier at least 0.01 better than the market). Read-only: no Polymarket keys, no orders. Never flips paper mode.
"""
from __future__ import annotations

import csv
import json
import re
import sys
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
PAPER = HERE / "paper"
LEDGER = PAPER / "ledger.csv"
FORECASTS = PAPER / "forecasts.csv"
OUT = PAPER / "score.json"
UA = "weather-desk/1.0 (paper score)"
CITY_STATION = {"nyc": "KNYC", "mdw": "KMDW", "chi": "KMDW", "mia": "KMIA", "lax": "KLAX", "sfo": "KSFO"}
GATE_MIN_TRADES = 75  # was 50
GATE_BRIER_MARGIN = 0.01  # model Brier must be at least this much lower than the market's
TAKER_FEE = 0.095


def slug_parts(slug: str):
    m = re.match(r"tc-temp-([a-z]+?)high-(\d{4}-\d{2}-\d{2})-(.+)$", slug or "")
    if not m:
        return None
    return CITY_STATION.get(m.group(1)), m.group(2), m.group(3)


def bucket(slug: str):
    s = (slug or "").lower()
    m = re.search(r"gte(\d+)lt(\d+)f$", s)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r"-lt(\d+)f$", s)
    if m:
        return None, int(m.group(1)) - 1
    m = re.search(r"gte(\d+)f$", s)
    if m:
        return int(m.group(1)), None
    return None, None


_CLI: dict[tuple[str, int], dict[str, int]] = {}


def cli_high(station: str, day: str) -> int | None:
    y = int(day[:4])
    if (station, y) not in _CLI:
        req = urllib.request.Request(f"https://mesonet.agron.iastate.edu/json/cli.py?station={station}&year={y}",
                                     headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(r.read())
        _CLI[(station, y)] = {x["valid"]: int(x["high"]) for x in data.get("results") or []
                              if isinstance(x.get("high"), (int, float))}
    return _CLI[(station, y)].get(day)


def yes_outcome(slug: str) -> int | None:
    parts = slug_parts(slug)
    if not parts or not parts[0]:
        return None
    station, day, _ = parts
    if date.fromisoformat(day) >= datetime.now(timezone.utc).date():  # CLI final the morning after
        return None
    h = cli_high(station, day)
    if h is None:
        return None
    lo, hi = bucket(slug)
    if lo is None and hi is None:
        return None
    return int((lo is None or h >= lo) and (hi is None or h <= hi))


def f(v):
    try:
        return None if v in (None, "") else float(v)
    except ValueError:
        return None


def brier(pairs):
    pairs = [(p, y) for p, y in pairs if p is not None]
    return None if not pairs else round(sum((p - y) ** 2 for p, y in pairs) / len(pairs), 4)


def score_trades() -> dict:
    rows = list(csv.DictReader(LEDGER.open())) if LEDGER.exists() else []
    buys = [r for r in rows if r.get("action") == "BUY"]
    resolved, open_ = [], []
    for r in buys:
        y_yes = yes_outcome(r["slug"])
        if y_yes is None:
            open_.append(r["slug"])
            continue
        is_no = (r.get("intent") or "").endswith("SHORT")
        won = (1 - y_yes) if is_no else y_yes
        paid, qty, fee = f(r["paid"]) or 0.0, f(r["quantity"]) or 0.0, f(r.get("fee")) or 0.0
        pnl = qty * ((1.0 - paid) if won else -paid) - fee
        side = lambda p: None if p is None else ((1 - p) if is_no else p)  # noqa: E731
        resolved.append({"slug": r["slug"], "side": "NO" if is_no else "YES", "paid": paid, "qty": qty,
                         "won": won, "pnl": round(pnl, 4), "fee": fee,
                         "pModel": side(f(r.get("modelYes"))), "pBlend": side(f(r.get("blendYes"))),
                         "pMid": side(f(r.get("marketMidYes")))})
    n = len(resolved)
    pnl = round(sum(x["pnl"] for x in resolved), 4)
    out = {
        "paperBuys": len(buys), "resolved": n, "open": len(open_),
        "pnlAfterFees": pnl,
        "costBasis": round(sum(x["paid"] * x["qty"] for x in resolved), 4),
        "hitRate": None if not n else round(sum(x["won"] for x in resolved) / n, 4),
        "brierModel": brier([(x["pModel"], x["won"]) for x in resolved]),
        "brierBlend": brier([(x["pBlend"], x["won"]) for x in resolved]),
        "brierMarket": brier([(x["pMid"], x["won"]) for x in resolved]),
        "trades": resolved[-20:],
    }
    return out


def score_forecasts(shadow_edges=(2, 4, 6, 8)) -> dict:
    """Brier on every priced bucket (one row per slug per act run). Also a shadow P&L at lower blend-edge bars,
    buying YES at the bid or NO at 1-ask (maker), held to settlement, fee 0. Shadow numbers are research only."""
    if not FORECASTS.exists():
        return {"rows": 0}
    seen, rows = set(), []
    for r in csv.DictReader(FORECASTS.open()):
        key = (r.get("slug"), r.get("researchTs"))
        if key in seen:
            continue
        seen.add(key)
        y = yes_outcome(r.get("slug"))
        if y is None:
            continue
        rows.append((r, y))
    res = {"rows": len(rows),
           "brierModel": brier([(f(r["modelYes"]), y) for r, y in rows]),
           "brierBlend": brier([(f(r["blendYes"]), y) for r, y in rows]),
           "brierMarket": brier([(f(r["mid"]), y) for r, y in rows])}
    by_src = {}
    for src in sorted({r.get("modelSrc") or "" for r, _ in rows}):
        rs = [(r, y) for r, y in rows if (r.get("modelSrc") or "") == src]
        by_src[src or "unknown"] = {"rows": len(rs), "brierModel": brier([(f(r["modelYes"]), y) for r, y in rs]),
                                    "brierMarket": brier([(f(r["mid"]), y) for r, y in rs])}
    res["bySource"] = by_src
    shadow = {}
    for e in shadow_edges:
        n = pnl = 0.0
        for r, y in rows:
            b, bid, ask = f(r["blendYes"]), f(r["bestBid"]), f(r["bestAsk"])
            if b is None or ask is None:
                continue
            bid = bid or 0.0
            if 0.20 <= bid <= 0.70 and (b - bid) * 100 - 2 >= e:
                n += 1; pnl += (1 - bid) if y else -bid
            elif 0.20 <= 1 - ask <= 0.70 and ((1 - b) - (1 - ask)) * 100 - 2 >= e:
                n += 1; pnl += ask if not y else -(1 - ask)
        shadow[f">={e}pp"] = {"trades1ct": int(n), "pnlPerContract": round(pnl, 4)}
    res["shadowBlendEdge"] = shadow
    return res


def main() -> int:
    t = score_trades()
    fc = score_forecasts()
    def _model_beats_market(model, market):
        if model is None or market is None:
            return None
        return model <= market - GATE_BRIER_MARGIN

    gate = {
        "minResolvedTrades": GATE_MIN_TRADES,
        "brierMargin": GATE_BRIER_MARGIN,
        "resolvedOk": t["resolved"] >= GATE_MIN_TRADES,
        "pnlOk": t["resolved"] > 0 and t["pnlAfterFees"] > 0,
        "brierOkTrades": _model_beats_market(t["brierModel"], t["brierMarket"]),
        "brierOkAllPriced": _model_beats_market(fc.get("brierModel"), fc.get("brierMarket")),
        "brierMetric": "model vs market, margin 0.01 (lower is better)",
    }
    gate["passed"] = bool(gate["resolvedOk"] and gate["pnlOk"] and gate["brierOkTrades"] and gate["brierOkAllPriced"])
    gate["note"] = "Passing does not switch anything. Going live needs the operator's explicit OK. Nothing goes live automatically."
    out = {"ts": datetime.now(timezone.utc).isoformat(), "trades": t, "forecasts": fc, "goLiveGate": gate}
    PAPER.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, indent=1, default=str))
    if "--json" in sys.argv:
        print(json.dumps(out, default=str))
    else:
        print(json.dumps({k: v for k, v in t.items() if k != "trades"}, default=str))
        print(json.dumps(fc, default=str))
        print(json.dumps(gate, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
