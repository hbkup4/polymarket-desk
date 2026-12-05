#!/usr/bin/env python3
"""CLI-targeted daily-high model.

Polymarket US tc-temp markets settle on the NWS Climatological Report (Daily), the "CLI", for one station
(KNYC Central Park, KMDW Midway, KMIA, KLAX, KSFO), on the local-standard-time climate day.

Forecast: NWS National Blend of Models station text (NBS) from the Iowa Environmental Mesonet (IEM):
  raw = max(NBS TXN daytime max for the day, max hourly NBS temp inside the day)
  mu  = raw + trailing per-station bias (mean CLI high - raw over the last BIAS_DAYS settled days, same lead)
  sd  = sqrt(s0^2 + (k * NBS XND)^2), with s0 and k fit per station and lead on CLI history
P(bucket) = Normal(mu, sd) integrated over the whole-degree CLI values in the bucket, truncated below at the
observed high so far on the day itself. Pure standard library so it runs in the desk venv.
"""
from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

UA = "weather-desk/1.0 (local weather desk)"
CALIB = Path(__file__).resolve().parent / "paper" / "cli_calib.json"
BIAS_DAYS = 45
AVAIL_LAG = timedelta(minutes=80)  # NBS text is on IEM about 70-80 min after the cycle hour
STATIONS = {"KNYC": "America/New_York", "KMDW": "America/Chicago", "KMIA": "America/New_York",
            "KLAX": "America/Los_Angeles", "KSFO": "America/Los_Angeles"}


def lst_zone(tzname: str) -> timezone:
    """The CLI climate day is local STANDARD time all year."""
    std = datetime(2026, 1, 15, tzinfo=ZoneInfo(tzname)).utcoffset()
    return timezone(std)


def _get(url: str, timeout: int = 30) -> bytes:
    last = None
    for i in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1 + 2 * i)
    raise RuntimeError(f"fetch failed: {last}")


def _f(v):
    try:
        if v in (None, "", "M"):
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_utc(s: str) -> datetime:
    s = str(s).replace("T", " ").split(".")[0]
    return datetime.strptime(s[:16], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)


# ---------- NBS run -> per-day raw forecast ----------

def run_days(rows: list[dict], tzname: str) -> dict[str, dict]:
    """rows of ONE NBS run -> {local-standard day: {txn, xnd, hmax, hcount}}."""
    lst = lst_zone(tzname)
    out: dict[str, dict] = {}
    for r in rows:
        ft = parse_utc(r["ftime"])
        txn, xnd, tmp = _f(r.get("txn")), _f(r.get("xnd")), _f(r.get("tmp"))
        if txn is not None and ft.hour == 0:  # 00Z TXN = the daytime max of the local day that just ended
            d = (ft.astimezone(lst) - timedelta(hours=1)).date().isoformat()
            out.setdefault(d, {})["txn"] = txn
            out[d]["xnd"] = xnd
        if tmp is not None:
            d = ft.astimezone(lst).date().isoformat()
            e = out.setdefault(d, {})
            e["hmax"] = max(e.get("hmax", -999), tmp)
            e["hcount"] = e.get("hcount", 0) + 1
    return out


def raw_for(day_rec: dict) -> tuple[float | None, float | None]:
    if not day_rec:
        return None, None
    txn, hmax = day_rec.get("txn"), day_rec.get("hmax")
    if txn is None and (hmax is None or day_rec.get("hcount", 0) < 3):
        return None, None
    vals = [v for v in (txn, hmax) if v is not None and v > -900]
    xnd = day_rec.get("xnd")
    return max(vals), (xnd if xnd is not None else 2.0)


def lead_of(run_utc: datetime, day: str, tzname: str) -> str | None:
    avail = (run_utc + AVAIL_LAG).astimezone(lst_zone(tzname)).date()
    dd = (date.fromisoformat(day) - avail).days
    return {0: "D0", 1: "D1"}.get(dd)


# ---------- probability ----------

def _phi(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bucket_of_slug(slug: str) -> tuple[int | None, int | None]:
    """(lo, hi) inclusive whole degrees. lt45f = <=44; gte45lt46f = 45..46; gte70f = >=70."""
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


def prob_bucket(mu: float, sd: float, lo: int | None, hi: int | None, floor_obs: float | None = None) -> float:
    """P(lo <= CLI high <= hi) for a Normal(mu, sd) on whole degrees, truncated at the observed high so far."""
    sd = max(sd, 0.6)
    def cdf(x):
        return _phi((x - mu) / sd)
    a = -1e9 if lo is None else lo - 0.5
    b = 1e9 if hi is None else hi + 0.5
    if floor_obs is not None:
        f = math.floor(floor_obs + 0.5) - 0.5  # the printed high is at least the rounded observed high
        if b <= f:
            return 0.0
        a = max(a, f)
        denom = 1 - cdf(f)
        if denom < 1e-9:  # forecast is far below what was already observed
            return 1.0 if (lo is None or lo <= f + 0.5) else 0.0
        return max(0.0, min(1.0, (cdf(b) - cdf(a)) / denom))
    return max(0.0, min(1.0, cdf(b) - cdf(a)))


def load_calib() -> dict:
    try:
        return json.loads(CALIB.read_text())
    except Exception:
        return {}


# ---------- live ----------

_NBS_CACHE: dict[str, tuple[float, tuple]] = {}


def latest_nbs(station: str) -> tuple[datetime, list[dict]] | None:
    hit = _NBS_CACHE.get(station)
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    got = _latest_nbs(station)
    _NBS_CACHE[station] = (time.time(), got)
    return got


def _latest_nbs(station: str) -> tuple[datetime, list[dict]] | None:
    data = json.loads(_get(f"https://mesonet.agron.iastate.edu/api/1/mos.json?station={station}&model=NBS"))
    rows = data.get("data") or []
    if not rows:
        return None
    rt = parse_utc(rows[0].get("runtime_utc") or rows[0]["runtime"])
    return rt, rows


def forecast(station: str, day: str, obs_max: float | None = None, calib: dict | None = None) -> dict | None:
    """Live CLI forecast for station/day: {mu, sd, lead, runtime, raw, xnd, bias}. None if not usable."""
    tzname = STATIONS.get(station)
    calib = calib if calib is not None else load_calib()
    if not tzname or not calib.get(station):
        return None
    got = latest_nbs(station)
    if not got:
        return None
    rt, rows = got
    lead = lead_of(rt, day, tzname)
    if lead is None:
        return None
    raw, xnd = raw_for(run_days(rows, tzname).get(day, {}))
    if raw is None:
        return None
    p = (calib.get(station) or {}).get(lead)
    if not p:
        return None
    if datetime.now(timezone.utc) - rt > timedelta(hours=14):  # stale feed: fall back to the old model
        return None
    mu = raw + float(p.get("bias", 0.0))
    sd = math.sqrt(float(p["s0"]) ** 2 + (float(p["k"]) * float(xnd)) ** 2)
    return {"mu": round(mu, 2), "sd": round(sd, 2), "lead": lead, "runtime": rt.isoformat(), "raw": raw,
            "xnd": xnd, "bias": p.get("bias"), "obs": obs_max}


# ---------- history + fit ----------

ISSUE_ET = ((9, 5), (15, 5))  # the desk's run times, America/New_York


def nbs_history(station: str, start: date, end: date, cache_dir: Path | None = None) -> dict[datetime, list[dict]]:
    """IEM NBS archive -> {runtime: rows}. Monthly chunks."""
    runs: dict[datetime, list[dict]] = {}
    d = date(start.year, start.month, 1)
    while d < end:
        e = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
        path = cache_dir / f"nbs_{station}_{d}.csv" if cache_dir else None
        if path and path.exists() and path.stat().st_size > 100 and e < date.today() - timedelta(days=2):
            text = path.read_text()
        else:
            text = _get(f"https://mesonet.agron.iastate.edu/cgi-bin/request/mos.py?station={station}&model=NBS"
                        f"&sts={d}T00:00Z&ets={min(e, end + timedelta(days=1))}T00:00Z&format=csv", timeout=180).decode()
            if path:
                path.write_text(text)
        for r in csv.DictReader(io.StringIO(text)):
            try:
                runs.setdefault(parse_utc(r["runtime"]), []).append(r)
            except Exception:
                continue
        d = e
    return runs


def cli_history(station: str, years: list[int], cache_dir: Path | None = None) -> dict[str, int]:
    out: dict[str, int] = {}
    for y in years:
        path = cache_dir / f"cli_{station}_{y}.json" if cache_dir else None
        if path and path.exists() and y < date.today().year:
            data = json.loads(path.read_text())
        else:
            data = json.loads(_get(f"https://mesonet.agron.iastate.edu/json/cli.py?station={station}&year={y}"))
            if path:
                path.write_text(json.dumps(data))
        for r in data.get("results") or []:
            if isinstance(r.get("high"), (int, float)):
                out[r["valid"]] = int(r["high"])
    return out


def issued_samples(station: str, runs: dict[datetime, list[dict]], cli: dict[str, int]) -> list[dict]:
    """One sample per (day, lead, desk run time): the latest NBS run available at that time."""
    tzname = STATIONS[station]
    et = ZoneInfo("America/New_York")
    times = sorted(runs)
    if not times:
        return []
    cache: dict[datetime, dict] = {}
    out = []
    d = times[0].date() + timedelta(days=1)
    last = times[-1].date() + timedelta(days=1)
    import bisect
    while d <= last:
        for hh, mm in ISSUE_ET:
            t = datetime(d.year, d.month, d.day, hh, mm, tzinfo=et).astimezone(timezone.utc)
            i = bisect.bisect_right(times, t - AVAIL_LAG) - 1
            if i < 0:
                continue
            rt = times[i]
            if t - rt > timedelta(hours=12):
                continue
            if rt not in cache:
                cache[rt] = run_days(runs[rt], tzname)
            local = t.astimezone(lst_zone(tzname)).date()
            for lead, off in (("D0", 0), ("D1", 1)):
                day = (local + timedelta(days=off)).isoformat()
                raw, xnd = raw_for(cache[rt].get(day, {}))
                if raw is None or day not in cli:
                    continue
                out.append({"station": station, "day": day, "lead": lead, "slot": f"{hh:02d}:{mm:02d}",
                            "runtime": rt, "raw": raw, "xnd": xnd, "cli": cli[day], "issued": t})
        d += timedelta(days=1)
    return out


def trailing_bias(samples: list[dict], day: str, lead: str, slot: str | None = None, n: int = BIAS_DAYS) -> float:
    """Mean(CLI - raw) over the last n settled days before `day` (same lead). Days settle the next morning."""
    cutoff = date.fromisoformat(day) - timedelta(days=1 if lead == "D0" else 2)
    lo = cutoff - timedelta(days=n)
    errs = [s["cli"] - s["raw"] for s in samples if s["lead"] == lead and (slot is None or s["slot"] == slot)
            and lo < date.fromisoformat(s["day"]) <= cutoff]
    return sum(errs) / len(errs) if len(errs) >= 10 else 0.0


def nll(samples: list[dict], s0: float, k: float) -> float:
    tot = 0.0
    for s in samples:
        sd = math.sqrt(s0 * s0 + (k * s["xnd"]) ** 2)
        p = prob_bucket(s["raw"] + s["bias"], sd, s["cli"], s["cli"])
        tot -= math.log(max(p, 1e-6))
    return tot / max(1, len(samples))


def fit_station(samples: list[dict]) -> dict:
    out = {}
    for lead in ("D0", "D1"):
        ss = [s for s in samples if s["lead"] == lead]
        if len(ss) < 60:
            continue
        for s in ss:
            s["b_raw"] = trailing_bias(samples, s["day"], lead, s["slot"])
        # Shrink the trailing bias by whichever of 0 / 0.5 / 1 gives the lowest MAE (backtest: D0 -> 1, D1 -> 0 mostly).
        shrink = min((0.0, 0.5, 1.0), key=lambda f: sum(abs(s["cli"] - s["raw"] - f * s["b_raw"]) for s in ss))
        for s in ss:
            s["bias"] = shrink * s["b_raw"]
        best = None
        for s0 in [x / 10 for x in range(5, 61, 2)]:
            for k in [x / 10 for x in range(0, 21, 2)]:
                v = nll(ss, s0, k)
                if best is None or v < best[0]:
                    best = (v, s0, k)
        recent_day = max(s["day"] for s in ss)
        nxt = (date.fromisoformat(recent_day) + timedelta(days=1)).isoformat()
        out[lead] = {"s0": best[1], "k": best[2], "nll": round(best[0], 4), "n": len(ss), "shrink": shrink,
                     "bias": round(shrink * trailing_bias(samples, nxt, lead), 3), "through": recent_day}
    return out


def fit_all(days_back: int = 400, cache_dir: Path | None = None) -> dict:
    end = date.today()
    start = end - timedelta(days=days_back)
    calib = {"fitted": datetime.now(timezone.utc).isoformat(), "days_back": days_back, "bias_days": BIAS_DAYS}
    for st in STATIONS:
        runs = nbs_history(st, start, end, cache_dir)
        cli = cli_history(st, sorted({start.year, end.year} | set(range(start.year, end.year + 1))), cache_dir)
        calib[st] = fit_station(issued_samples(st, runs, cli))
    return calib


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--fit", action="store_true", help="Refit per-station bias and spread from IEM CLI + NBS history")
    ap.add_argument("--days", type=int, default=400)
    a = ap.parse_args()
    if a.fit:
        cal = fit_all(a.days)
        CALIB.parent.mkdir(parents=True, exist_ok=True)
        tmp = CALIB.with_suffix(".tmp")
        tmp.write_text(json.dumps(cal, indent=1))
        os.replace(tmp, CALIB)
        print(json.dumps(cal))
