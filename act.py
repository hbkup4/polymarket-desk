#!/usr/bin/env python3
"""Grok Bot's order sender.

Reads the research file written by the other tools. Cancels resting weather
buys that will not pay, sells a weather position only when the sale covers
what it cost, then buys at most one new weather name. Refuses a stale file.
place.py still rejects the order unless this process was started by Grok Bot.
"""
from __future__ import annotations

import csv
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(os.environ.get("POLYMARKET_ROOT", Path.home() / ".config" / "polymarket"))
PROPOSAL = ROOT / "inbox" / "latest.json"
PY = Path(os.environ.get("POLYMARKET_PYTHON", ROOT / ".venv" / "bin" / "python"))
PLACE = Path(__file__).resolve().parent / "place.py"
MAX_AGE_MIN = 25
MIN_BUY_PAID = 0.20  # skip any new buy that pays under 20c for the side bought.
MAX_BUY_PAID = 0.70  # the 70c max applies on every buy path too.
OPERATOR = ROOT / "operator.json"
PAPER_DIR = Path(__file__).resolve().parent / "paper"
LEDGER = PAPER_DIR / "ledger.csv"
LEDGER_FIELDS = [
    "ts", "researchTs", "action", "slug", "intent", "side", "limitYes", "paid", "quantity", "notional",
    "modelYes", "modelProb", "marketMidYes", "blendYes", "blendProb", "edgePp", "bestBid", "bestAsk",
    "fee", "guard", "note",
]


def _cfg() -> dict:
    try:
        return json.loads((ROOT / "config.json").read_text())
    except Exception:
        return {}


CFG = _cfg()
BLEND_MARKET_W = float(CFG.get("blend_market_weight", 0.7))  # 70% market mid, 30% model.
EDGE_PP = float(CFG.get("edge_pp", 8))
EDGE_BUFFER_PP = float(CFG.get("edge_buffer_pp", 2))
MAX_NAMES = int(CFG.get("max_working_names", 3))


def paper_on() -> bool:
    """paper mode. On unless operator.json says "paper": false. Fails closed (paper)."""
    try:
        return json.loads(OPERATOR.read_text()).get("paper", True) is not False
    except Exception:
        return True


def read_operator() -> dict:
    """Fail closed: missing file or bad JSON looks like paper mode with no other fields."""
    try:
        obj = json.loads(OPERATOR.read_text())
        if not isinstance(obj, dict):
            return {"paper": True}
        return obj
    except Exception:
        return {"paper": True}


def atomic_write_operator(obj: dict) -> None:
    """Replace operator.json in place. Same-directory temp + fsync + os.replace."""
    OPERATOR.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=OPERATOR.name + ".", suffix=".tmp", dir=str(OPERATOR.parent))
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(obj, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, OPERATOR)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def revert_to_paper(why: str) -> dict:
    """Write paper: true and a paper_note. Places nothing. Re-raises if the write fails."""
    obj = read_operator()
    obj["paper"] = True
    obj["paper_note"] = why
    obj["auto_reverted_at"] = datetime.now(timezone.utc).isoformat()
    atomic_write_operator(obj)
    return obj


def _live_client():
    """Read-only client for floor and P&L checks. Never used to place."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import place
    place.load_creds()
    return place.client()


def maybe_auto_revert() -> dict | None:
    """if live, flip to paper when floors trip or weather P&L since arming drops $3+.

    On the first live run with no baseline, store the current weather realized+marked
    total and do not treat that as a trip. Any failure (including a failed write) is
    reported as a trip so the live path places nothing.
    """
    if paper_on():
        return None
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import deskguard

        c = _live_client()
        pol = read_operator()
        baseline = pol.get("live_pnl_baseline")
        try:
            baseline = None if baseline is None else float(baseline)
        except (TypeError, ValueError):
            baseline = None
        if baseline is None:
            pnl = deskguard.weather_pnl(c)
            pol["live_pnl_baseline"] = pnl["total"]
            pol["live_armed_at"] = pol.get("live_armed_at") or datetime.now(timezone.utc).isoformat()
            # Keep paper false; this only records the starting level.
            if pol.get("paper") is False:
                atomic_write_operator(pol)
            baseline = pnl["total"]
        state = deskguard.live_trip_state(c, baseline)
        if not state.get("tripped"):
            return None
        reasons = ", ".join(state.get("reasons") or ["unknown"])
        floors = state.get("floors") or {}
        pnl = state.get("pnl") or {}
        why = (
            f"AUTO-REVERT {datetime.now(timezone.utc).date().isoformat()}: {reasons}. "
            f"weather realized+marked={pnl.get('total')} baseline={state.get('baseline')} "
            f"delta={state.get('delta')} trip=${state.get('tripAmount')}; "
            f"realCash={floors.get('realCash')} accountValue={floors.get('accountValue')} "
            f"(floors ${floors.get('cashFloor')}/${floors.get('accountFloor')}). "
            f"Desk wrote paper=true and placed nothing. Only the operator's explicit OK sets paper to false."
        )
        revert_to_paper(why)
        state["paper_note"] = why
        state["reverted"] = True
        return state
    except BaseException as e:  # includes SystemExit from missing keys; never print keys
        why = (
            f"AUTO-REVERT {datetime.now(timezone.utc).date().isoformat()}: live safety check failed "
            f"({type(e).__name__}). Desk placed nothing. Only the operator's explicit OK sets paper to false."
        )
        try:
            if not paper_on():
                revert_to_paper(why)
            reverted = True
        except Exception:
            reverted = False
        return {
            "tripped": True,
            "reasons": ["guard check failed"],
            "error": type(e).__name__,
            "paper_note": why,
            "reverted": reverted,
        }


PAPER = paper_on()


def yes_mid(h: dict) -> float | None:
    try:
        ask = float(h.get("bestAsk"))
        bid = float(h.get("bestBid") or 0.0)
    except (TypeError, ValueError):
        return None
    return (bid + ask) / 2.0


def blend_yes(h: dict) -> float | None:
    """final YES prob = 0.7 x market mid + 0.3 x model."""
    if h.get("blendYes") is not None:
        return float(h["blendYes"])
    mid = yes_mid(h)
    try:
        model = float(h.get("modelYes"))
    except (TypeError, ValueError):
        return None
    if mid is None:
        return None
    return BLEND_MARKET_W * mid + (1 - BLEND_MARKET_W) * model


def blend_side(h: dict) -> float | None:
    b = blend_yes(h)
    if b is None:
        return None
    return 1.0 - b if h.get("intent") == "ORDER_INTENT_BUY_SHORT" else b


def blend_edge_pp(h: dict) -> float | None:
    """Edge of the blended prob over the price paid, after the 2pp buffer, in points."""
    b, paid = blend_side(h), buy_paid(h)
    if b is None or paid is None:
        return None
    return (b - paid) * 100 - EDGE_BUFFER_PP


def _ledger_rows() -> list[dict]:
    if not LEDGER.exists():
        return []
    with LEDGER.open(newline="") as fh:
        return list(csv.DictReader(fh))


def paper_record(order: dict, action: str, h: dict | None, research_ts, guard=None, note: str = "") -> dict:
    """Write what act.py WOULD have sent. No subprocess, no SDK, no network."""
    h = h or {}
    PAPER_DIR.mkdir(parents=True, exist_ok=True)
    paid = buy_paid({"limit": order.get("price"), "intent": order.get("intent")}) if order.get("price") is not None else None
    qty = order.get("quantity")
    mid, by, bs = yes_mid(h), blend_yes(h), blend_side(h)
    row = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "researchTs": research_ts,
        "action": action,
        "slug": order.get("slug"),
        "intent": order.get("intent"),
        "side": h.get("side") or ("NO" if (order.get("intent") or "").endswith("SHORT") else "YES"),
        "limitYes": order.get("price"),
        "paid": paid,
        "quantity": qty,
        "notional": None if paid is None or qty is None else round(paid * float(qty), 4),
        "modelYes": h.get("modelYes"),
        "modelProb": h.get("modelProb") or order.get("modelProb"),
        "marketMidYes": None if mid is None else round(mid, 4),
        "blendYes": None if by is None else round(by, 4),
        "blendProb": None if bs is None else round(bs, 4),
        "edgePp": None if blend_edge_pp(h) is None else round(blend_edge_pp(h), 2),
        "bestBid": h.get("bestBid"),
        "bestAsk": h.get("bestAsk"),
        "fee": 0.0,  # maker-only buys pay no taker fee; rebate is $0 on this account
        "guard": "" if not guard else json.dumps(guard, default=str),
        "note": note,
    }
    new = not LEDGER.exists()
    with LEDGER.open("a", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=LEDGER_FIELDS)
        if new:
            w.writeheader()
        w.writerow(row)
    return {"status": "PAPER", "action": action, "slug": row["slug"], "intent": row["intent"], "side": row["side"],
            "limitYes": row["limitYes"], "paid": paid, "quantity": qty, "modelProb": row["modelProb"],
            "marketMidYes": row["marketMidYes"], "blendProb": row["blendProb"], "edgePp": row["edgePp"]}


def guard_check() -> dict | None:
    """same cash floor / daily loss limit / loss streak gate place.py applies. Fails closed."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import deskguard
        import place

        place.load_creds()
        return deskguard.guard_new_buy(place.client())
    except BaseException as e:  # includes SystemExit from missing keys; never print keys
        return {"status": "NO TRADE", "reason": "guard check failed", "error": type(e).__name__}


def load() -> dict:
    if not PROPOSAL.exists():
        raise SystemExit("BLOCKED: no research file. Wait for the next scan.")
    data = json.loads(PROPOSAL.read_text())
    raw = data.get("ts")
    if raw:
        stamp = datetime.fromisoformat(raw)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
    else:
        stamp = datetime.fromtimestamp(PROPOSAL.stat().st_mtime, timezone.utc)
    age = (datetime.now(timezone.utc) - stamp).total_seconds() / 60
    if age > MAX_AGE_MIN:
        raise SystemExit(f"BLOCKED: research file is {age:.0f}m old")
    return data


def send(order: dict) -> dict:
    if PAPER or paper_on():  # never reach place.py in paper mode
        raise RuntimeError("paper mode: live send refused")
    cmd = [
        str(PY),
        str(PLACE),
        "--source",
        "grok-bot",
        "--slug",
        order["slug"],
        "--intent",
        order["intent"],
        "--price",
        str(order["price"]),
        "--quantity",
        str(order["quantity"]),
    ]
    if order.get("modelProb") is not None:
        cmd.extend(["--model-prob", str(order["modelProb"])])
    if order.get("blendProb") is not None:
        cmd.extend(["--blend-prob", str(order["blendProb"])])
    if order.get("allowTaker"):
        cmd.append("--allow-taker")
    proc = subprocess.run(cmd, capture_output=True, text=True)
    line = (proc.stdout or "").strip().splitlines()
    try:
        out = json.loads(line[-1]) if line else {"status": "ERROR", "reason": (proc.stderr or "")[:200]}
    except json.JSONDecodeError:
        out = {"status": "ERROR", "reason": (proc.stdout or proc.stderr or "")[:200]}
    out["slug"] = order.get("slug")
    out["intent"] = order.get("intent")
    return out


def send_cancel(order: dict) -> dict:
    if PAPER or paper_on():  # never reach place.py in paper mode
        raise RuntimeError("paper mode: live cancel refused")
    cmd = [
        str(PY),
        str(PLACE),
        "--source",
        "grok-bot",
        "--cancel-only",
        "--slug",
        order["slug"],
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    line = (proc.stdout or "").strip().splitlines()
    try:
        out = json.loads(line[-1]) if line else {"status": "ERROR", "reason": (proc.stderr or "")[:200]}
    except json.JSONDecodeError:
        out = {"status": "ERROR", "reason": (proc.stdout or proc.stderr or "")[:200]}
    out["slug"] = order.get("slug")
    out["intent"] = "CANCEL"
    return out


def buy_paid(h: dict) -> float | None:
    """Price paid per share for the side bought, in dollars. limit is the YES price; BUY_SHORT pays 1 - limit."""
    try:
        limit = float(h.get("limit"))
    except (TypeError, ValueError):
        return None
    return round(1.0 - limit, 2) if h.get("intent") == "ORDER_INTENT_BUY_SHORT" else round(limit, 2)


def buy_skip(h: dict) -> str | None:
    """reason a new buy is skipped, or None. Cancels and sells are unaffected."""
    if h.get("allowTaker") or h.get("lock"):
        return "lock buy off"
    paid = buy_paid(h)
    if paid is None or paid < MIN_BUY_PAID:
        return "price<20c"
    if paid > MAX_BUY_PAID:
        return "price>70c"
    edge = blend_edge_pp(h)  # the 8pp test uses the 70/30 blend
    if edge is None or edge < EDGE_PP:
        return "blend edge<8pp"
    return None


def main() -> int:
    data = load()
    if PAPER or paper_on():
        return main_paper(data)
    # live path only. Auto-revert to paper on a floor trip or a $3
    # weather P&L drop since arming, and place nothing. A failed check also places nothing.
    trip = maybe_auto_revert()
    if trip or paper_on():
        result = {
            "status": "PAPER",
            "mode": "paper",
            "reason": "auto-revert",
            "researchTs": data.get("ts"),
            "sent": [],
            "paper": [],
        }
        if trip:
            result["autoRevert"] = {
                k: trip[k] for k in ("reasons", "delta", "baseline", "tripAmount", "reverted", "paper_note", "error")
                if k in trip
            }
            if trip.get("floors"):
                result["autoRevert"]["floors"] = trip["floors"]
            if trip.get("pnl"):
                result["autoRevert"]["pnl"] = trip["pnl"]
        print(json.dumps(result, default=str))
        return 0
    sent = []
    for cancel in data.get("cancels") or []:
        if cancel.get("slug"):
            sent.append(send_cancel(cancel))
    for exit_order in data.get("exits") or []:
        if exit_order.get("slug") and exit_order.get("intent"):
            sent.append(send(exit_order))
    hits, skipped = buy_candidates(data)
    bought = None
    if hits:
        best = hits[0]
        blocked = {e.get("slug") for e in (data.get("exits") or [])} | {c.get("slug") for c in (data.get("cancels") or [])}
        guard = guard_check() if best.get("slug") not in blocked else None
        if guard:
            skipped.append({"slug": best.get("slug"), "reason": guard.get("reason"),
                            **{k: v for k, v in guard.items() if k not in ("status", "reason")}})
        elif best.get("slug") not in blocked:
            bought = send(
                {
                    "slug": best["slug"],
                    "intent": best["intent"],
                    "price": best["limit"],
                    "quantity": best["quantity"],
                    "modelProb": best.get("modelProb"),
                    "blendProb": blend_side(best),
                }
            )
            sent.append(bought)
    result = {
        "status": "DONE" if sent else "NO TRADE",
        "mode": "live",
        "researchTs": data.get("ts"),
        "sent": sent,
    }
    if skipped:
        result["skipped"] = skipped
    print(json.dumps(result, default=str))
    return 0


def buy_candidates(data: dict) -> tuple[list[dict], list[dict]]:
    # Skip two-degree buckets (gteXXltYYf) for new buys until the parser fix is proven. Cancels and sells are unaffected.
    hits = [h for h in (data.get("hits") or []) if h.get("status") == "HIT" and h.get("quantity")
            and not re.search(r"gte\d+lt\d+f?$", h.get("slug") or "")]
    # Skip new buys that pay under 20c (1-15 record, -$39.92) or over 70c, lock buys (off since 2026-11-23),
    # and buys whose 70/30 blended edge is under 8pp after the 2pp buffer. Cancels and sells are unaffected.
    skipped = [{"slug": h.get("slug"), "reason": buy_skip(h), "paid": buy_paid(h)} for h in hits if buy_skip(h)]
    hits = [h for h in hits if not buy_skip(h)]
    return hits, skipped


FORECASTS = PAPER_DIR / "forecasts.csv"
FORECAST_FIELDS = ["researchTs", "slug", "city", "station", "day", "modelYes", "blendYes", "mid", "bestBid", "bestAsk",
                   "meanF", "cliMuF", "sigmaF", "modelSrc", "cliLead", "obsMaxF"]


def log_forecasts(data: dict) -> None:
    """One row per priced bucket per act.py run, for model / blend / market Brier scores."""
    rows = data.get("priced") or []
    if not rows:
        return
    PAPER_DIR.mkdir(parents=True, exist_ok=True)
    new = not FORECASTS.exists()
    with FORECASTS.open("a", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=FORECAST_FIELDS, extrasaction="ignore")
        if new:
            w.writeheader()
        for r in rows:
            w.writerow({"researchTs": data.get("ts"), **r})


def main_paper(data: dict) -> int:
    """paper mode. Same decisions as live, written to paper/ledger.csv. No order endpoint is called."""
    rts = data.get("ts")
    try:
        log_forecasts(data)
    except Exception:
        pass
    paper = []
    for cancel in data.get("cancels") or []:
        if cancel.get("slug"):
            paper.append(paper_record({"slug": cancel["slug"], "intent": "CANCEL"}, "CANCEL", None, rts,
                                      note="live order left alone (paper)"))
    for exit_order in data.get("exits") or []:
        if exit_order.get("slug") and exit_order.get("intent"):
            paper.append(paper_record(exit_order, "SELL", None, rts, note="live position left alone (paper)"))
    hits, skipped = buy_candidates(data)
    # One paper position per slug and per city+date, and at most MAX_NAMES open paper names, like live.
    rows = _ledger_rows()
    open_buys = [r for r in rows if r.get("action") == "BUY"]
    have = {r.get("slug") for r in open_buys}
    def cd(slug):
        m = re.match(r"(tc-temp-[a-z]+-\d{4}-\d{2}-\d{2})", slug or "")
        return m.group(1) if m else slug
    have_cd = {cd(s) for s in have}
    today = datetime.now(timezone.utc).date().isoformat()
    def still_open(r):
        m = re.search(r"(\d{4}-\d{2}-\d{2})", r.get("slug") or "")
        return bool(m) and m.group(1) >= today
    n_open = sum(1 for r in open_buys if still_open(r))
    fresh = []
    for h in hits:
        if h.get("slug") in have or cd(h.get("slug")) in have_cd:
            skipped.append({"slug": h.get("slug"), "reason": "paper position already held"})
            continue
        fresh.append(h)
    if fresh:
        best = fresh[0]
        if n_open >= MAX_NAMES:
            skipped.append({"slug": best.get("slug"), "reason": f"max {MAX_NAMES} names"})
        else:
            guard = guard_check()  # read-only balance/activity reads; logged, does not stop the paper trade
            paper.append(paper_record({"slug": best["slug"], "intent": best["intent"], "price": best["limit"],
                                       "quantity": best["quantity"], "modelProb": best.get("modelProb")},
                                      "BUY", best, rts, guard=guard,
                                      note="live guard would block" if guard else ""))
    result = {"status": "PAPER", "mode": "paper", "researchTs": rts, "sent": [], "paper": paper}
    if skipped:
        result["skipped"] = skipped
    print(json.dumps(result, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
