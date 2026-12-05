#!/usr/bin/env python3
"""Weather-desk scanner for Polymarket US.

Model: NBM station text (NBS) calibrated to the NWS CLI high per station (cli_model.py),
blended 70% market mid / 30% model for edge and size. Falls back to the 173-member Open-Meteo ensemble
plus D0 HRRR / GFS-MOS / NWS NBM grid when the NBS feed or calibration is missing.
Settlement: NWS CLI at KNYC / KMDW / KMIA / KLAX / KSFO — not KLGA/KORD.

Research only. Writes buys and sells for Grok Bot. Does not place unless
--place is passed, and the order gate still has to allow that source.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(os.environ.get("POLYMARKET_ROOT", Path.home() / ".config" / "polymarket"))
CFG = json.loads((ROOT / "config.json").read_text())
CREDS = ROOT / "credentials"
PY = Path(os.environ.get("POLYMARKET_PYTHON", sys.executable))
PLACE = Path(__file__).resolve().parent / "place.py"
UA = "weather-desk/1.0 (local weather desk)"
sys.path.insert(0, str(Path(__file__).resolve().parent))
import deskguard  # noqa: E402  cash floor, breaker, real sizing
try:  # CLI-targeted NBM model. Falls back to the ensemble when it is missing.
    import cli_model  # noqa: E402
except Exception:  # pragma: no cover
    cli_model = None
BLEND_MARKET_W = float(CFG.get("blend_market_weight", 0.7))  # 70% market mid, 30% model
MODELS = CFG.get("models") or "ecmwf_ifs025,ecmwf_aifs025,ncep_gefs025,icon_seamless"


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


def is_cloudflare(err: Exception | bytes | str) -> bool:
    s = err.decode("utf-8", "ignore") if isinstance(err, (bytes, bytearray)) else str(err)
    sl = s.lower()
    return "cloudflare" in sl or "just a moment" in sl or "<html" in sl or "error 429" in sl or "1015" in sl


def get_json(url: str, timeout: int = 30) -> dict:
    last: Exception | None = None
    for i in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
            #  fix: parse first. A JSON body that merely contains "1015" (a pressure, a time)
            # was being treated as a Cloudflare page, which dropped the observed high for KNYC/KMDW.
            try:
                return json.loads(raw.decode())
            except ValueError:
                if is_cloudflare(raw):
                    raise RuntimeError("cloudflare html")
                raise
        except Exception as e:
            last = e
            if i == 2 or (not is_cloudflare(e) and "429" not in str(e)):
                break
            time.sleep(0.6 * (i + 1))
    raise last  # type: ignore[misc]


def sdk_retry(fn, tries: int = 3):
    last = None
    for i in range(tries):
        try:
            return fn()
        except Exception as e:
            last = e
            if i == tries - 1 or not (is_cloudflare(e) or "429" in str(e)):
                raise
            time.sleep(0.7 * (i + 1))
    raise last


def ensemble_maxes(lat: float, lon: float, day: str, tzname: str) -> list[float]:
    q = urllib.parse.urlencode(
        {
            "latitude": lat,
            "longitude": lon,
            "daily": "temperature_2m_max",
            "models": MODELS,
            "temperature_unit": "fahrenheit",
            "forecast_days": 4,
            "timezone": tzname,
            "cell_selection": "nearest",
        }
    )
    data = get_json(f"https://ensemble-api.open-meteo.com/v1/ensemble?{q}")
    daily = data.get("daily") or {}
    times = daily.get("time") or []
    if day not in times:
        return []
    idx = times.index(day)
    vals = []
    for key, series in daily.items():
        if "temperature_2m_max" not in key:
            continue
        try:
            vals.append(float(series[idx]))
        except (TypeError, ValueError, IndexError):
            continue
    return vals


def c_to_f(celsius: float) -> float:
    return float(celsius) * 9.0 / 5.0 + 32.0


def nws_round_f(temp_f: float) -> int:
    """Whole degrees Fahrenheit, with a half rounded up. That is the printed high."""
    return math.floor(float(temp_f) + 0.5)


def metar_precise_c(raw: str | None) -> float | None:
    """Tenths of a degree from the METAR T group. T01940033 is +19.4°C."""
    m = re.search(r"\bT([01])(\d{3})\d{4}\b", raw or "")
    if not m:
        return None
    sign = -1 if m.group(1) == "1" else 1
    return sign * int(m.group(2)) / 10.0


def celsius_reading(value, raw: str | None = None) -> tuple[float, bool] | None:
    """Return Celsius and whether it is precise. A whole degree is not precise."""
    precise = metar_precise_c(raw)
    if precise is not None:
        return precise, True
    if value is None:
        return None
    try:
        celsius = float(value)
    except (TypeError, ValueError):
        return None
    return celsius, abs(celsius - round(celsius)) > 1e-6


def observed_max_f(readings: list[tuple[float, bool]]) -> float | None:
    """Highest Fahrenheit the reports have already proved.

    A precise reading is used as reported. A whole-degree Celsius reading only
    proves the bottom of its rounding bin, N - 0.5°C. Treating a rounded 20°C
    as exactly 68°F marks a 67°F high as already past the bucket.
    """
    best = None
    for celsius, precise in readings:
        fval = c_to_f(celsius if precise else celsius - 0.5)
        best = fval if best is None else max(best, fval)
    return best


def nws_observed_max(station: str, tzname: str, day: str) -> float | None:
    tz = ZoneInfo(tzname)
    readings: list[tuple[float, bool]] = []
    try:
        data = get_json(f"https://api.weather.gov/stations/{station}/observations?limit=80")
        for feat in data.get("features") or []:
            props = feat.get("properties") or {}
            ts = props.get("timestamp")
            if not ts:
                continue
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(tz)
            if dt.date().isoformat() != day:
                continue
            got = celsius_reading((props.get("temperature") or {}).get("value"), props.get("rawMessage"))
            if got:
                readings.append(got)
    except Exception:
        pass
    try:
        metars = get_json(f"https://aviationweather.gov/api/data/metar?ids={station}&hours=36&format=json")
        rows = metars if isinstance(metars, list) else []
        for row in rows:
            ts = row.get("reportTime") or row.get("receiptTime")
            if not ts:
                continue
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(tz)
            if dt.date().isoformat() != day:
                continue
            raw = row.get("rawOb") or row.get("rawMETAR") or ""
            got = celsius_reading(row.get("temp"), raw)
            if got:
                readings.append(got)
    except Exception:
        pass
    return observed_max_f(readings)


def nws_forecast_max(lat: float, lon: float, day: str, tzname: str) -> float | None:
    try:
        points = get_json(f"https://api.weather.gov/points/{lat},{lon}")
        fc_url = (points.get("properties") or {}).get("forecast")
        if not fc_url:
            return None
        periods = (get_json(fc_url).get("properties") or {}).get("periods") or []
    except Exception:
        return None
    tz = ZoneInfo(tzname)
    for p in periods:
        if not p.get("isDaytime"):
            continue
        start = p.get("startTime")
        if not start:
            continue
        local = datetime.fromisoformat(start).astimezone(tz).date().isoformat()
        if local != day:
            continue
        t = p.get("temperature")
        if t is None:
            return None
        t = float(t)
        if (p.get("temperatureUnit") or "F").upper() == "C":
            t = t * 9 / 5 + 32
        return t
    return None


def hrrr_max(lat: float, lon: float, day: str, tzname: str) -> float | None:
    model = CFG.get("hrrr_model") or "gfs_hrrr"
    q = urllib.parse.urlencode(
        {
            "latitude": lat,
            "longitude": lon,
            "daily": "temperature_2m_max",
            "models": model,
            "temperature_unit": "fahrenheit",
            "forecast_days": 3,
            "timezone": tzname,
            "cell_selection": "nearest",
        }
    )
    try:
        data = get_json(f"https://api.open-meteo.com/v1/forecast?{q}")
    except Exception:
        return None
    times = (data.get("daily") or {}).get("time") or []
    vals = (data.get("daily") or {}).get("temperature_2m_max") or []
    if day not in times:
        return None
    try:
        return float(vals[times.index(day)])
    except (TypeError, ValueError, IndexError):
        return None


def mos_daytime_max(station: str, day: str) -> float | None:
    """GFS/NAM MOS 12h max ending 00Z the next day ≈ local daytime high."""
    nxt = (datetime.fromisoformat(day) + timedelta(days=1)).strftime("%Y-%m-%d")
    for model in ("GFS", "NAM", "MEX"):
        try:
            data = get_json(f"https://mesonet.agron.iastate.edu/api/1/mos.json?station={station}&model={model}")
        except Exception:
            continue
        for row in data.get("data") or []:
            ft = str(row.get("ftime") or "")
            nx = row.get("n_x")
            if nx is None or not ft.startswith(nxt) or "00:00" not in ft:
                continue
            try:
                return float(nx)
            except (TypeError, ValueError):
                continue
    return None


def nbm_grid_max(lat: float, lon: float, day: str, tzname: str) -> float | None:
    try:
        points = get_json(f"https://api.weather.gov/points/{lat},{lon}")
        grid = (points.get("properties") or {}).get("forecastGridData")
        if not grid:
            return None
        props = (get_json(grid).get("properties") or {}).get("maxTemperature") or {}
    except Exception:
        return None
    tz = ZoneInfo(tzname)
    for item in props.get("values") or []:
        vt = str(item.get("validTime") or "")
        start = vt.split("/")[0]
        if not start or item.get("value") is None:
            continue
        try:
            local = datetime.fromisoformat(start.replace("Z", "+00:00")).astimezone(tz).date().isoformat()
        except ValueError:
            continue
        if local != day:
            continue
        return float(item["value"]) * 9 / 5 + 32
    return None


def log_obs(station: str, day: str, obs: float | None) -> None:
    if obs is None:
        return
    path = ROOT / "logs" / "cli_obs.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(
            json.dumps(
                {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "station": station,
                    "day": day,
                    "obsMaxF": round(obs, 2),
                }
            )
            + "\n"
        )


def city_date_key(slug: str | None) -> str | None:
    m = re.search(r"tc-temp-([a-z]+)high-(\d{4}-\d{2}-\d{2})", slug or "")
    if not m:
        return None
    return f"{m.group(1)}|{m.group(2)}"


def parse_bucket(slug: str) -> tuple[float | None, float | None]:
    s = slug.lower()
    m = re.search(r"gte(\d+)lt(\d+)f$", s)
    if m:
        return float(m.group(1)), float(m.group(2))
    m = re.search(r"-lt(\d+)f$", s)
    if m:
        return None, float(m.group(1))
    m = re.search(r"gte(\d+)f$", s)
    if m:
        return float(m.group(1)), None
    return None, None


def in_bucket(temp: float, lo: float | None, hi: float | None) -> bool:
    t = nws_round_f(temp)
    if lo is not None and t < lo:
        return False
    # Two-sided "gteXXltYY" buckets include the top degree (e.g. 68 to 69); one-sided "ltYY" keeps hi exclusive.
    if hi is not None and (t > hi if lo is not None else t >= hi):
        return False
    return True


def px(obj) -> float | None:
    if isinstance(obj, dict) and obj.get("value") is not None:
        return float(obj["value"])
    return None


def kelly_qty(p: float, paid: float, cash: float, exposure: float = 0.0) -> tuple[float, str | None]:
    """quarter-Kelly on real cash, capped at 6% and $25, 15% total weather exposure, no $5 minimum."""
    return deskguard.bet_qty(p, paid, cash, exposure)


# Polymarket US taker fee, Theta x contracts x YES price x (1 - YES price).
# This account's maker rebate is $0 after the October 19, 2026 tier change.
# fee rate raised to 0.095 (Polymarket US change of Nov 14).
TAKER_THETA = 0.095
MIN_BUY_PAID = 0.20  # every buy path pays at least 20c for the side bought.


def taker_fee(yes_px: float) -> float:
    return TAKER_THETA * yes_px * (1.0 - yes_px)


def covers_cost(received: float, paid: float) -> bool:
    """True when the cash from the exit is at least the price paid for that side."""
    return round(received, 4) + 1e-9 >= round(paid, 4)


def below_bid(prob: float, bid: float, buf: float) -> bool:
    """True when prob is more than buf below the bid, in cents."""
    return round(prob + buf, 4) < round(bid, 4)


def propose_exits(held: list[dict], rows: list[dict]) -> list[dict]:
    """Research-only sell list. Grok Bot is the process that sends these.

    Sell a weather position only when that side will not pay and the exit
    still returns at least the average price paid. A maker exit has no taker
    fee. A taker exit is used only after the observation has killed the side,
    and only when the bid minus the taker fee still covers the cost. A sale
    below cost is left on. Winners are left to settle. BTC is ignored.
    """
    by_slug = {r.get("slug"): r for r in rows if r.get("slug")}
    buf = float(CFG.get("edge_buffer_pp") or 2) / 100.0
    exits: list[dict] = []
    for pos in held:
        slug = pos.get("slug") or ""
        net = float(pos.get("net") or 0)
        paid = pos.get("paid")
        if not slug.startswith("tc-temp-") or abs(net) < 1e-6 or paid is None:
            continue
        row = by_slug.get(slug) or {}
        bid = row.get("bestBid")
        ask = row.get("bestAsk")
        model = row.get("modelYes")
        obs = row.get("obsMaxF")
        lo, hi = parse_bucket(slug)
        lock = bucket_lock(obs, lo, hi) if CFG.get("lock_taker", True) else None
        qty = round(abs(net), 2)
        if net > 0:
            dead_lock = lock == "NO"
            dead_model = model is not None and bid is not None and below_bid(model, bid, buf)
            if not dead_lock and not dead_model:
                continue
            maker_px = ask if ask is not None and bid is not None and ask > bid else None
            if maker_px is None and bid is not None:
                maker_px = round(bid + 0.01, 2)
            if maker_px is not None and bid is not None and bid < maker_px < 1 and covers_cost(maker_px, paid):
                exits.append(
                    {
                        "slug": slug,
                        "intent": "ORDER_INTENT_SELL_LONG",
                        "price": maker_px,
                        "quantity": qty,
                        "reason": "YES will not pay, and the maker sale covers the price paid",
                    }
                )
                continue
            if dead_lock and bid is not None and covers_cost(bid - taker_fee(bid), paid):
                exits.append(
                    {
                        "slug": slug,
                        "intent": "ORDER_INTENT_SELL_LONG",
                        "price": bid,
                        "quantity": qty,
                        "allowTaker": True,
                        "reason": "observation killed this YES, and the bid after the taker fee covers the price paid",
                    }
                )
        else:
            dead_lock = lock == "YES"
            dead_model = (
                model is not None and ask is not None and below_bid(1 - model, 1 - ask, buf)
            )
            if not dead_lock and not dead_model:
                continue
            yes_px = bid if bid is not None and ask is not None and bid < ask else None
            if yes_px is None and ask is not None:
                yes_px = round(ask - 0.01, 2)
            if yes_px is not None and ask is not None and 0 < yes_px < ask and covers_cost(1 - yes_px, paid):
                exits.append(
                    {
                        "slug": slug,
                        "intent": "ORDER_INTENT_SELL_SHORT",
                        "price": yes_px,
                        "quantity": qty,
                        "reason": "NO will not pay, and the maker sale covers the price paid",
                    }
                )
                continue
            if dead_lock and ask is not None and covers_cost((1 - ask) - taker_fee(ask), paid):
                exits.append(
                    {
                        "slug": slug,
                        "intent": "ORDER_INTENT_SELL_SHORT",
                        "price": ask,
                        "quantity": qty,
                        "allowTaker": True,
                        "reason": "observation killed this NO, and the bid after the taker fee covers the price paid",
                    }
                )
    return exits


def working_buy_dead(intent: str, row: dict, buf: float) -> str | None:
    """Why a resting weather buy will not pay, or None if it should stay."""
    model = row.get("modelYes")
    bid = row.get("bestBid")
    ask = row.get("bestAsk")
    obs = row.get("obsMaxF")
    lo, hi = parse_bucket(row.get("slug") or "")
    lock = bucket_lock(obs, lo, hi) if CFG.get("lock_taker", True) else None
    if intent == "ORDER_INTENT_BUY_SHORT":
        if lock == "YES":
            return "observation already locked YES against this working NO order"
        if model is not None and ask is not None and below_bid(1 - model, 1 - ask, buf):
            return "ensemble no longer supports this working NO order"
        return None
    if intent == "ORDER_INTENT_BUY_LONG":
        if lock == "NO":
            return "observation already above this working YES order"
        if model is not None and bid is not None and below_bid(model, bid, buf):
            return "ensemble no longer supports this working YES order"
        return None
    return None


def propose_cancels(orders: list[dict], rows: list[dict]) -> list[dict]:
    """Cancel unfilled weather buys that will not pay.

    Canceling the resting size returns the reserved cash. It does not sell
    a fill. BTC orders and resting sells are left alone. A slug the scan
    did not price this run is left alone.
    """
    by_slug = {r.get("slug"): r for r in rows if r.get("slug")}
    buf = float(CFG.get("edge_buffer_pp") or 2) / 100.0
    cancels: list[dict] = []
    for order in orders:
        slug = order.get("marketSlug") or ""
        intent = order.get("intent") or ""
        if not slug.startswith("tc-temp-"):
            continue
        if intent not in ("ORDER_INTENT_BUY_LONG", "ORDER_INTENT_BUY_SHORT"):
            continue
        try:
            leaves = float(order.get("leavesQuantity") or 0)
        except (TypeError, ValueError):
            leaves = 0.0
        if leaves <= 0:
            continue
        row = by_slug.get(slug)
        if not row:
            continue
        reason = working_buy_dead(intent, row, buf)
        if not reason:
            continue
        cancels.append(
            {
                "slug": slug,
                "orderId": order.get("id"),
                "intent": intent,
                "leavesQuantity": leaves,
                "reason": reason,
            }
        )
    return cancels


def bucket_lock(obs: float | None, lo: float | None, hi: float | None) -> str | None:
    """Once today's printed high makes a bucket impossible or certain."""
    if obs is None:
        return None
    t = nws_round_f(obs)
    # Two-sided "gteXXltYY" buckets include the top degree; one-sided "ltYY" keeps hi exclusive.
    if hi is not None and (t > hi if lo is not None else t >= hi):
        return "NO"
    if lo is not None and hi is None and t >= lo:
        return "YES"
    return None


def maker_yes_limit(bid: float | None, ask: float | None) -> float | None:
    if ask is None:
        return None
    cap = round(ask - 0.01, 2)
    if cap <= 0:
        return None
    if bid is not None:
        lim = round(min(cap, bid), 2)
        return lim if lim < ask else None
    return cap if cap < ask else None


def maker_short_yes_price(bid: float | None, ask: float | None) -> float | None:
    """BUY_SHORT price is the YES price. Maker must rest above the bid."""
    if ask is None:
        return None
    cap = round(ask - 0.01, 2)
    if bid is None:
        return cap if 0 < cap < ask else None
    lim = round(min(cap, bid + 0.01), 2)
    if lim <= bid or lim >= ask:
        return None
    return lim


def pick_event(events: list[dict], day: str) -> dict | None:
    compact = day.replace("-", "")
    md = day[5:]
    for ev in events:
        blob = f"{ev.get('slug') or ''} {ev.get('ticker') or ''} {ev.get('title') or ''}"
        if day in blob or compact in blob or md in blob:
            return ev
    return events[0] if events else None


def cli_forecast(station: str, day: str, obs: float | None) -> dict | None:
    """NBS forecast calibrated to the station's CLI high. None -> use the ensemble."""
    if cli_model is None or CFG.get("cli_model") is False:
        return None
    try:
        calib = cli_model.load_calib()
        refit_if_stale(calib)
        return cli_model.forecast(station, day, obs, calib)
    except Exception:
        return None


_REFIT_STARTED = False


def refit_if_stale(calib: dict) -> None:
    """Start a background refit (cli_model.py --fit) when the calibration is over 7 days old. Never blocks."""
    global _REFIT_STARTED
    if _REFIT_STARTED:
        return
    try:
        fitted = datetime.fromisoformat(calib["fitted"]) if calib.get("fitted") else None
    except Exception:
        fitted = None
    if fitted is not None and datetime.now(timezone.utc) - fitted < timedelta(days=7):
        return
    lock = cli_model.CALIB.with_suffix(".refit")
    try:
        if lock.exists() and time.time() - lock.stat().st_mtime < 3 * 3600:
            return
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(datetime.now(timezone.utc).isoformat())
        log = open(ROOT / "logs" / "cli_refit.log", "a")
        subprocess.Popen([sys.executable, str(Path(cli_model.__file__).resolve()), "--fit"], stdout=log, stderr=log,
                         stdin=subprocess.DEVNULL, start_new_session=True)
        _REFIT_STARTED = True
    except Exception:
        pass


def scan_city(c, key: str, spec: dict, day: str, working: set[str]) -> list[dict]:
    hits: list[dict] = []
    tzname = spec["tz"]
    today = datetime.now(ZoneInfo(tzname)).date().isoformat()
    try:
        members = ensemble_maxes(spec["lat"], spec["lon"], day, tzname)
    except Exception as e:
        return [{"status": "SKIP", "city": key, "day": day, "reason": f"ensemble {e}"[:160]}]
    bias = float(spec.get("bias_f") or 0)
    members = [t - bias for t in members]
    obs = nws_observed_max(spec["station"], tzname, day) if day == today else None
    if obs is not None:
        members = [max(t, obs) for t in members]
        log_obs(spec["station"], day, obs)
    hrrr = hrrr_max(spec["lat"], spec["lon"], day, tzname)
    mos = mos_daytime_max(spec["station"], day)
    nbm = nbm_grid_max(spec["lat"], spec["lon"], day, tzname)
    extra_w = int(CFG.get("d0_extra_weight") or 0)
    if extra_w > 0:
        if hrrr is not None:
            members.extend([hrrr - bias] * extra_w)
        if mos is not None:
            members.extend([mos - bias] * extra_w)
        if nbm is not None:
            members.extend([nbm - bias] * extra_w)
    nws = nws_forecast_max(spec["lat"], spec["lon"], day, tzname)
    if len(members) < 80:
        return [{"status": "SKIP", "city": key, "day": day, "reason": f"ensemble members={len(members)}"}]
    try:
        search = c.search.query({"query": spec["query"]})
    except Exception as e:
        return [{"status": "SKIP", "city": key, "day": day, "reason": f"search {e}"[:160]}]
    event = pick_event(search.get("events") or [], day)
    if event is None:
        return [{"status": "SKIP", "city": key, "day": day, "reason": "no event"}]
    mean = sum(members) / len(members)
    cli_fc = cli_forecast(spec["station"], day, obs)
    for mkt in event.get("markets") or []:
        slug = mkt.get("slug")
        if not slug:
            continue
        lo, hi = parse_bucket(slug)
        if lo is None and hi is None:
            continue
        model = sum(1 for t in members if in_bucket(t, lo, hi)) / len(members)
        model_src = "ens"
        if cli_fc is not None:
            blo, bhi = cli_model.bucket_of_slug(slug)
            if blo is not None or bhi is not None:
                model = cli_model.prob_bucket(cli_fc["mu"], cli_fc["sd"], blo, bhi, obs)
                model_src = "nbm-cli"
        try:
            time.sleep(0.25)
            bbo = sdk_retry(lambda: (c.markets.bbo(slug) or {}).get("marketData") or {})
        except Exception as e:
            hits.append({"status": "SKIP", "slug": slug, "reason": str(e)[:120]})
            continue
        ask = px(bbo.get("bestAsk"))
        bid = px(bbo.get("bestBid"))
        if ask is None:
            continue
        # the market leads. Edge and sizing use 0.7 x YES mid + 0.3 x model.
        mid0 = ((bid or 0.0) + ask) / 2.0
        blend = BLEND_MARKET_W * mid0 + (1 - BLEND_MARKET_W) * model
        yes_edge = blend - ask - CFG["edge_buffer_pp"] / 100.0
        no_edge = (1 - blend) - (1 - (bid or 0)) - CFG["edge_buffer_pp"] / 100.0
        row = {
            "city": key,
            "station": spec["station"],
            "slug": slug,
            "day": day,
            "members": len(members),
            "meanF": round(mean, 2),
            "obsMaxF": None if obs is None else round(obs, 2),
            "hrrrF": None if hrrr is None else round(hrrr, 1),
            "mosF": None if mos is None else round(mos, 1),
            "nbmF": None if nbm is None else round(nbm, 1),
            "nwsMaxF": None if nws is None else round(nws, 1),
            "modelYes": round(model, 4),
            "blendYes": round(blend, 4),
            "mid": round(mid0, 4),
            "modelSrc": model_src,
            "cliMuF": None if cli_fc is None else cli_fc["mu"],
            "sigmaF": None if cli_fc is None else cli_fc["sd"],
            "cliLead": None if cli_fc is None else cli_fc["lead"],
            "bestBid": bid,
            "bestAsk": ask,
            "working": slug in working,
        }
        mean_in = in_bucket(mean, lo, hi)
        nws_in = None if nws is None else in_bucket(nws, lo, hi)
        nbm_in = None if nbm is None else in_bucket(nbm, lo, hi)
        gate_in = nbm_in if nbm_in is not None else nws_in

        def gated(side: str, edge_pp: float) -> str | None:
            if CFG.get("nws_gate") and gate_in is not None:
                if side == "YES" and not gate_in:
                    return "nws/nbm max not in YES bucket"
                if side == "NO" and gate_in:
                    return "nws/nbm max is in bucket; do not fade official high"
            if mean_in and edge_pp < CFG.get("near_mean_edge_pp", 15):
                return f"mean bucket needs {CFG.get('near_mean_edge_pp', 15)}pp"
            return None

        yes_lim = maker_yes_limit(bid, ask)
        no_yes_px = maker_short_yes_price(bid, ask)
        # lock buys are off. A bucket the printed high has settled is never bought
        # (no taker exception). Cancels and sells still use the observation lock.
        spread = None if bid is None or ask is None else round(ask - bid, 4)
        row["spread"] = spread
        if spread is not None and spread > float(CFG.get("max_spread") or 0.04):
            row.update({"status": "NO TRADE", "yesEdgePp": round(yes_edge * 100, 2), "reason": "spread too wide for maker"})
            hits.append(row)
            continue
        mid = round(((bid or 0.0) + ask) / 2.0, 4)
        row["mid"] = mid
        if (
            yes_edge * 100 >= CFG["edge_pp"]
            and yes_lim is not None
            and MIN_BUY_PAID <= yes_lim <= CFG["max_entry"]
            and slug not in working
        ):
            reason = gated("YES", yes_edge * 100)
            if reason:
                row.update({"status": "NO TRADE", "yesEdgePp": round(yes_edge * 100, 2), "reason": reason})
                hits.append(row)
            else:
                row.update(
                    {
                        "status": "HIT",
                        "intent": "ORDER_INTENT_BUY_LONG",
                        "limit": yes_lim,
                        "paid": yes_lim,
                        "edgePp": round(yes_edge * 100, 2),
                        "side": "YES",
                        "modelProb": round(model, 4),
                        "blendProb": round(blend, 4),
                    }
                )
                hits.append(row)
        elif (
            no_edge * 100 >= CFG["edge_pp"]
            and no_yes_px is not None
            and MIN_BUY_PAID <= round(1 - no_yes_px, 2) <= CFG["max_entry"]
            and slug not in working
        ):
            reason = gated("NO", no_edge * 100)
            if reason:
                row.update({"status": "NO TRADE", "yesEdgePp": round(yes_edge * 100, 2), "reason": reason})
                hits.append(row)
            else:
                row.update(
                    {
                        "status": "HIT",
                        "intent": "ORDER_INTENT_BUY_SHORT",
                        "limit": no_yes_px,
                        "paid": round(1 - no_yes_px, 2),
                        "edgePp": round(no_edge * 100, 2),
                        "side": "NO",
                        "modelNo": round(1 - model, 4),
                        "modelProb": round(1 - model, 4),
                        "blendProb": round(1 - blend, 4),
                    }
                )
                hits.append(row)
        else:
            row["status"] = "NO TRADE"
            row["yesEdgePp"] = round(yes_edge * 100, 2)
            hits.append(row)
    return hits


def order_px(o: dict) -> float | None:
    return px(o.get("price"))


def requote_stale_locks(c, orders: list[dict], source: str) -> dict | None:
    """If a lock working order no longer takes the live bid/ask, replace it.

    lock buys are off, so taker re-quotes of settled buckets are off too.
    """
    return None
    for o in orders:
        slug = o.get("marketSlug") or ""
        if not slug.startswith("tc-temp-"):
            continue
        lo, hi = parse_bucket(slug)
        m = re.search(r"tc-temp-([a-z]+)high-(\d{4}-\d{2}-\d{2})", slug)
        if not m:
            continue
        code, day = m.group(1), m.group(2)
        alias = {"nyc": "nyc", "mdw": "chi", "mia": "mia", "lax": "lax", "sfo": "sfo"}
        spec = CFG["cities"].get(alias.get(code, code))
        if not spec or not day:
            continue
        today = datetime.now(ZoneInfo(spec["tz"])).date().isoformat()
        if day != today:
            continue
        obs = nws_observed_max(spec["station"], spec["tz"], day)
        lock = bucket_lock(obs, lo, hi) if CFG.get("lock_taker", True) else None
        if not lock:
            continue
        try:
            bbo = (c.markets.bbo(slug) or {}).get("marketData") or {}
        except Exception:
            continue
        bid, ask = px(bbo.get("bestBid")), px(bbo.get("bestAsk"))
        cur = order_px(o)
        intent = o.get("intent") or ""
        need = None
        if lock == "NO" and bid is not None and cur is not None and intent.endswith("SHORT") and cur > bid + 0.005:
            need = ("ORDER_INTENT_BUY_SHORT", bid, True)
        if lock == "YES" and ask is not None and cur is not None and intent.endswith("LONG") and cur < ask - 0.005:
            need = ("ORDER_INTENT_BUY_LONG", ask, True)
        if need is None:
            continue
        new_intent, new_px, taker = need
        paid = round((1.0 - new_px) if new_intent.endswith("SHORT") else new_px, 2)
        qty = float(o.get("leavesQuantity") or o.get("quantity") or 0)
        if qty <= 0 or paid <= 0:
            continue
        cmd = [
            str(PY),
            str(PLACE),
            "--source",
            source,
            "--replace",
            "--slug",
            slug,
            "--intent",
            new_intent,
            "--price",
            str(new_px),
            "--quantity",
            str(qty),
            "--model-prob",
            "1.0",
        ]
        if taker:
            cmd.append("--allow-taker")
        proc = subprocess.run(cmd, capture_output=True, text=True)
        try:
            return json.loads(proc.stdout.strip().splitlines()[-1])
        except Exception:
            return {"status": "ERROR", "stdout": proc.stdout[-400:], "stderr": proc.stderr[-400:], "slug": slug}
    return None


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--place", action="store_true", help="Legacy. Grok Bot places from inbox/latest.json via act.py")
    p.add_argument("--day", default=None, help="YYYY-MM-DD (default: today and tomorrow, city-local)")
    p.add_argument("--d0", action="store_true", help="Scan only city-local today (lock loop)")
    p.add_argument("--source", default="scan")
    args = p.parse_args()
    load_creds()
    c = client()
    open_orders = [o for o in (c.orders.list() or {}).get("orders") or [] if float(o.get("leavesQuantity") or 0) > 0]
    working = {o.get("marketSlug") for o in open_orders}
    pos = c.portfolio.positions() or {}
    data = pos.get("positions") or {}
    rows = list(data.values() if isinstance(data, dict) else data)
    held: list[dict] = []
    for p in rows:
        if not isinstance(p, dict):
            continue
        slug = p.get("marketSlug") or (p.get("marketMetadata") or {}).get("slug")
        try:
            net = float(p.get("netPositionDecimal") or p.get("netPosition") or 0)
        except (TypeError, ValueError):
            net = 0.0
        if slug and abs(net) > 1e-6:
            working.add(slug)
            paid = None
            raw = p.get("avgPx")
            if isinstance(raw, dict):
                raw = raw.get("value")
            try:
                paid = float(raw)
            except (TypeError, ValueError):
                paid = None
            if paid is None or paid <= 0 or paid >= 1:
                cost = p.get("cost")
                if isinstance(cost, dict):
                    cost = cost.get("value")
                try:
                    paid = float(cost) / abs(net)
                except (TypeError, ValueError, ZeroDivisionError):
                    paid = None
            if paid is not None and (paid <= 0 or paid >= 1):
                paid = None
            held.append({"slug": slug, "net": net, "paid": paid})
    bal = (c.account.balances() or {}).get("balances") or [{}]
    bal = bal[0] if bal else {}
    buying_power = float(bal.get("buyingPower") or 0)
    cash = deskguard.real_cash(bal)  # bonus never counts as cash for sizing
    exposure = deskguard.weather_exposure(open_orders, [r for r in rows if isinstance(r, dict)])
    all_rows: list[dict] = []
    for key, spec in CFG["cities"].items():
        tz = ZoneInfo(spec["tz"])
        today = datetime.now(tz).date()
        if args.day:
            days = [args.day]
        elif args.d0:
            days = [today.isoformat()]
        else:
            days = [today.isoformat(), (today + timedelta(days=1)).isoformat()]
        for day in days:
            all_rows.extend(scan_city(c, key, spec, day, working))
    occupied = {city_date_key(s) for s in working if city_date_key(s)} if CFG.get("one_per_city_date", True) else set()
    hits = [r for r in all_rows if r.get("status") == "HIT"]
    if occupied:
        filtered = []
        for h in hits:
            ck = city_date_key(h.get("slug"))
            if ck and ck in occupied:
                h["status"] = "NO TRADE"
                h["reason"] = "already in this city+date"
                continue
            filtered.append(h)
        hits = filtered
    for h in hits:
        paid = h.get("paid") or h["limit"]
        h["quantity"], why = kelly_qty(h.get("blendProb", h["modelProb"]), paid, cash, exposure)  # sized on the blend
        if h["quantity"] <= 0:
            h["status"] = "NO TRADE"
            h["reason"] = why or "below min size"
    hits = [h for h in hits if h.get("status") == "HIT"]
    hits.sort(key=lambda r: r.get("edgePp") or 0, reverse=True)
    misses = [r for r in all_rows if r.get("status") == "NO TRADE" and r.get("yesEdgePp") is not None]
    misses.sort(key=lambda r: abs(r.get("yesEdgePp") or 0), reverse=True)
    out = {
        "models": MODELS,
        "hrrr": CFG.get("hrrr_model"),
        "buyingPower": buying_power,
        "realCash": cash,
        "weatherExposure": exposure,
        "workingSlugs": sorted(s for s in working if s),
        "hits": hits,
        "nScanned": len(all_rows),
        "ts": datetime.now(timezone.utc).isoformat(),
        "exits": propose_exits(held, all_rows),
        "cancels": propose_cancels(open_orders, all_rows),
        "placer": "grok-bot",
        # every priced bucket, so paper_score.py can Brier-score model vs blend vs market.
        "priced": [
            {k: r.get(k) for k in ("slug", "city", "station", "day", "modelYes", "blendYes", "mid", "bestBid",
                                   "bestAsk", "meanF", "cliMuF", "sigmaF", "modelSrc", "cliLead", "obsMaxF")}
            for r in all_rows if r.get("slug") and r.get("modelYes") is not None
        ],
        "near": [
            {
                "slug": r.get("slug"),
                "city": r.get("city"),
                "day": r.get("day"),
                "meanF": r.get("meanF"),
                "nwsMaxF": r.get("nwsMaxF"),
                "modelYes": r.get("modelYes"),
                "bestAsk": r.get("bestAsk"),
                "bestBid": r.get("bestBid"),
                "yesEdgePp": r.get("yesEdgePp"),
                "reason": r.get("reason"),
            }
            for r in misses[:6]
        ],
    }
    if args.place:
        requote = requote_stale_locks(c, open_orders, args.source)
        if requote is not None:
            out["status"] = "REQUOTE"
            out["place"] = requote
            print(json.dumps(out, default=str))
            return 0
    if not hits:
        out["status"] = "NO TRADE"
        print(json.dumps(out, default=str))
        return 0
    best = hits[0]
    out["status"] = "HIT"
    out["best"] = best
    if args.place:
        if best.get("working"):
            out["place"] = {"status": "SKIP_DUPLICATE", "slug": best["slug"]}
        elif not best.get("quantity"):
            out["place"] = {"status": "NO TRADE", "reason": "no size"}
        else:
            cmd = [
                str(PY),
                str(PLACE),
                "--source",
                args.source,
                "--slug",
                best["slug"],
                "--intent",
                best["intent"],
                "--price",
                str(best["limit"]),
                "--quantity",
                str(best["quantity"]),
                "--model-prob",
                str(best["modelProb"]),
            ]
            if best.get("allowTaker"):
                cmd.append("--allow-taker")
            proc = subprocess.run(cmd, capture_output=True, text=True)
            try:
                out["place"] = json.loads(proc.stdout.strip().splitlines()[-1])
            except Exception:
                out["place"] = {"status": "ERROR", "stdout": proc.stdout[-500:], "stderr": proc.stderr[-500:]}
    print(json.dumps(out, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
