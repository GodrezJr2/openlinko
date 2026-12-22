"""Read-only Datadog/New Relic-style vehicle observability analytics for OpenLinko.

Reads exclusively from local SQLite telemetry (`carlinko.db`) and `logger_state`.
Never makes outbound network calls or mutates car state.
"""
import csv
import io
import os
import statistics
import time

# Known byte offsets in the 79-byte CarLinko action:6 telemetry frame (Tiggo Cross CSH / Chery)
KNOWN_BYTES = {
    0: "Frame header (0x77)",
    2: "Doors bitmask (1=D 2=P 4=RD 8=RP)",
    3: "Lock state (0=locked, 1=unlocked)",
    4: "Trunk open",
    5: "HV / Ignition state (0=OFF 1=ACC 2=READY)",
    8: "Windows state (2b/win)",
    9: "Sunroof state",
    12: "12V voltage hi (×0.01 V)",
    13: "12V voltage lo (×0.01 V)",
    14: "Speed hi (÷16 km/h)",
    15: "Speed lo (÷16 km/h)",
    18: "Odometer hi (km)",
    19: "Odometer mid (km)",
    20: "Odometer lo (km)",
    21: "Fuel tank %",
    23: "A/C power flag",
    24: "A/C target temp (°C)",
    26: "Climate / ready aux flag",
    28: "HV traction battery SoC %",
    29: "Range hi (km)",
    30: "Range lo (km)",
    32: "Front-L seat heat",
    33: "Front-R seat heat",
    34: "Rear-L seat heat",
    36: "Rear-R seat heat",
    37: "Front-L seat vent",
    38: "Front-R seat vent",
    39: "Rear-L seat vent",
    41: "Rear-R seat vent",
    42: "Front defrost",
    44: "TPMS FL pressure raw",
    45: "TPMS FR pressure raw",
    46: "TPMS RL pressure raw",
    47: "TPMS RR pressure raw",
    48: "TPMS FL temp raw",
    49: "TPMS FR temp raw",
    50: "TPMS RL temp raw",
    51: "TPMS RR temp raw",
    53: "Fuel consumption (×0.1 L/100km)",
    54: "EV kWh/100km hi",
    55: "EV kWh/100km lo",
    56: "Plug charge mode (EV/PHEV)",
    57: "Plug charge state (EV/PHEV)",
    58: "Plug charge remain hi",
    59: "Plug charge remain lo",
    62: "HV charge / regen power hi (×0.1 kW)",
    63: "HV charge / regen power lo (×0.1 kW)",
    64: "Windshield heat",
    65: "Steering wheel heat",
    66: "Air purifier",
    68: "WLTC range hi (km)",
    69: "WLTC range lo (km)",
    70: "Headline fuel range hi (km)",
    71: "Headline fuel range lo (km)",
    75: "Indirect TPMS FL state",
    76: "Indirect TPMS FR state",
    77: "Indirect TPMS RL state",
    78: "Indirect TPMS RR state",
}

RANGE_SECONDS = {
    "15m": 900,
    "1h": 3600,
    "6h": 21600,
    "24h": 86400,
    "1d": 86400,
    "7d": 7 * 86400,
    "30d": 30 * 86400,
}

BUCKET_SECONDS = {
    "raw": 0,
    "1m": 60,
    "5m": 300,
    "1h": 3600,
}


def _opt_logger_state(S, conn):
    fn = getattr(S, "_logger_state", None)
    if fn:
        return fn(conn)
    out = {"stream_seen_ts": None, "last_change_ts": None}
    try:
        for k, v in conn.execute("SELECT k, v FROM logger_state").fetchall():
            if k == "stream_seen":
                out["stream_seen_ts"] = int(v)
            elif k == "last_change_ts":
                out["last_change_ts"] = int(v)
    except Exception:
        pass
    return out


def _opt_clean(S, data):
    fn = getattr(S, "_clean_hev_data", None)
    if fn:
        return fn(data)
    if not data:
        return []
    n = len(data)
    out = []
    for i, (ts, dt, d) in enumerate(data):
        bad_odo = (d.get("odometer") == 0)
        bad_fuel = d.get("fuel_pct") == 0 and any(
            j != i and abs(data[j][0] - ts) <= 120 and (data[j][2].get("fuel_pct") or 0) > 0
            for j in range(max(0, i - 3), min(n, i + 4))
        )
        if bad_odo or bad_fuel:
            d2 = dict(d)
            if bad_odo: d2["odometer"] = None
            if bad_fuel: d2["fuel_pct"] = None
            out.append((ts, dt, d2))
        else:
            out.append((ts, dt, d))
    return out


def _opt_hv_cycling(S, rows):
    fn = getattr(S, "_hv_cycling", None)
    if fn:
        return fn(rows)
    if not rows:
        return {"min": None, "max": None, "avg": None, "used_pct": 0, "regen_pct": 0, "used_kwh": 0.0}
    socs = [r[1] for r in rows]
    used = regen = 0
    for (t0, b0, _o0), (t1, b1, _o1) in zip(rows, rows[1:]):
        if t1 - t0 > getattr(S, "MAX_PAIR_GAP", 1800):
            continue
        delta = b1 - b0
        if abs(delta) <= getattr(S, "MAX_SOC_DROP", 25):
            if delta < 0: used += -delta
            elif delta > 0: regen += delta
    try:
        cap = float(S._creds().get("battery_kwh") or S.CAP_KWH)
    except Exception:
        cap = S.CAP_KWH
    return {"min": min(socs), "max": max(socs), "avg": round(sum(socs) / len(socs)),
            "used_pct": int(used), "regen_pct": int(regen), "used_kwh": round(used / 100.0 * cap, 2)}


def _opt_ev_stats(S, data):
    fn = getattr(S, "_hev_ev_stats", None)
    if fn:
        return fn(data)
    ev_s = ice_s = 0.0
    ice_kws = []
    for (t0, _dt0, d0), (t1, _dt1, d1) in zip(data, data[1:]):
        if d0.get("hv_state") != 2 and d1.get("hv_state") != 2:
            continue
        dt_s = t1 - t0
        if not (0 < dt_s <= 180):
            continue
        kw = d1.get("charge_power") or 0.0
        if kw > 0:
            ice_s += dt_s; ice_kws.append(kw)
        else:
            ev_s += dt_s
    tot = ev_s + ice_s
    if tot <= 0:
        return {"ev_ratio_pct": None, "ev_min": 0.0, "ice_min": 0.0, "ice_avg_kw": None, "ice_max_kw": None}
    return {"ev_ratio_pct": round(100.0 * ev_s / tot), "ev_min": round(ev_s / 60.0, 1),
            "ice_min": round(ice_s / 60.0, 1),
            "ice_avg_kw": round(sum(ice_kws) / len(ice_kws), 1) if ice_kws else None,
            "ice_max_kw": round(max(ice_kws), 1) if ice_kws else None}


def _opt_trips(S, cdata):
    fn = getattr(S, "_build_hev_trips", None)
    if fn:
        return fn(cdata, S._resync_skip(), getattr(S, "_tank_liters", lambda: 51.0)())
    return S.fold_outings(S.build_trips(cdata, S._resync_skip()))


def _opt_units(S):
    fn = getattr(S, "_units", None)
    if fn:
        return fn()
    return {"fuel": "kml", "tyre": getattr(S, "TYRE_UNIT", "psi"), "dist": "km", "temp": "c"}


def _opt_tank_l(S):
    fn = getattr(S, "_tank_liters", None)
    return fn() if fn else float(S._creds().get("tank_liters") or 51.0)


def _opt_read_only(S):
    fn = getattr(S, "_read_only", None)
    return bool(fn()) if fn else bool(S._creds().get("read_only", False))


def _load_telemetry(S):
    if S.DEMO or not os.path.exists(S.DB):
        return [], {"stream_seen_ts": None, "last_change_ts": None}
    conn = S.db_connect()
    try:
        rows = conn.execute(
            "SELECT ts, dt, online, raw FROM telemetry WHERE online=1 AND raw IS NOT NULL ORDER BY ts ASC"
        ).fetchall()
        lstate = _opt_logger_state(S, conn)
    finally:
        conn.close()
    data = [(ts, dt, S.decode_cached(raw)) for ts, dt, _onl, raw in rows]
    return data, lstate


def _resolve_window(rng, t0, t1, now=None):
    now = int(now or time.time())
    if t0 is not None and t1 is not None:
        lo, hi = max(0, int(t0) - 60), int(t1) + 60
        return lo, hi, "trip", max(1, hi - lo)
    key = str(rng or "24h").lower()
    if key not in RANGE_SECONDS:
        key = "24h"
    sec = RANGE_SECONDS[key]
    return now - sec, now + 60, ("24h" if key == "1d" else key), sec


def _resolve_bucket(bucket, span_s):
    b = str(bucket or "auto").lower()
    if b in BUCKET_SECONDS:
        return b, BUCKET_SECONDS[b]
    if span_s <= 3600:
        return "raw", 0
    if span_s <= 86400:
        return "1m", 60
    if span_s <= 7 * 86400:
        return "5m", 300
    return "1h", 3600


def _tpms_psi_temp(S, dec):
    tb = dec.get("tyre")
    if not tb or len(tb) < 8 or not any(x != 0xFF for x in tb[:4]):
        return None, None
    psi = [round(S._psi_raw(tb[i]), 1) if S._psi_raw(tb[i]) is not None else None for i in range(4)]
    tmp = [S.temp(tb[4 + i]) for i in range(4)]
    return psi, tmp


def _count_glitches(data):
    n = len(data)
    g = 0
    for i, (ts, _dt, d) in enumerate(data):
        if d.get("odometer") == 0:
            g += 1
        elif d.get("fuel_pct") == 0:
            for j in range(max(0, i - 3), min(n, i + 4)):
                if j != i and abs(data[j][0] - ts) <= 120 and (data[j][2].get("fuel_pct") or 0) > 0:
                    g += 1
                    break
    return g


def _parked_v12_slope_mv_hr(data):
    """Linear slope (mV/hr) across the longest continuous sleeping (hv_state==0, locked) span >= 4 h,
    skipping the first 30 min after ignition OFF so surface-charge settling isn't mistaken for drain."""
    runs = []
    cur = []
    last_on_ts = 0
    for ts, _dt, d in data:
        if d.get("hv_state") == 2:
            last_on_ts = ts
            if cur:
                runs.append(cur)
                cur = []
            continue
        if (d.get("hv_state") == 0 and not d.get("unlocked")
                and d.get("volt12") is not None and d.get("volt12") < 13.3
                and (ts - last_on_ts) >= 1800):
            if cur and ts - cur[-1][0] > 7200:
                runs.append(cur)
                cur = []
            cur.append((ts, d["volt12"]))
        elif d.get("unlocked"):
            continue
    if cur:
        runs.append(cur)
    best = None
    for r in runs:
        if len(r) < 3:
            continue
        span_h = (r[-1][0] - r[0][0]) / 3600.0
        if span_h >= 4.0 and (best is None or span_h > best[0]):
            best = (span_h, r)
    if not best:
        return None, None
    span_h, r = best
    t0 = r[0][0]
    xs = [(t - t0) / 3600.0 for t, _ in r]
    ys = [v for _, v in r]
    mx = sum(xs) / len(xs)
    my = sum(ys) / len(ys)
    den = sum((x - mx) ** 2 for x in xs)
    if den <= 0:
        return None, round(span_h, 1)
    slope_v_hr = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den
    return round(slope_v_hr * 1000.0, 1), round(span_h, 1)


def _thin_series(pts, max_pts=360):
    n = len(pts)
    if n <= max_pts:
        return pts
    keep = {0, n - 1}
    for i in range(1, n - 1):
        p0, p1, p2 = pts[i - 1], pts[i], pts[i + 1]
        if p1["gap"] or p2["gap"]:
            keep.add(i)
            continue
        s0, s1, s2 = p0.get("soc"), p1.get("soc"), p2.get("soc")
        if s0 is not None and s1 is not None and s2 is not None:
            if (s1 < s0 and s1 <= s2) or (s1 <= s0 and s1 < s2) or (s1 > s0 and s1 >= s2) or (s1 >= s0 and s1 > s2):
                keep.add(i)
                continue
        k0, k1, k2 = (p0.get("kw") or 0), (p1.get("kw") or 0), (p2.get("kw") or 0)
        if (k1 > 0) != (k0 > 0) or (k1 > 0 and k1 >= k0 and k1 >= k2):
            keep.add(i)
            continue
        if (p1.get("hv_state") != p0.get("hv_state")):
            keep.add(i)
    if len(keep) < max_pts:
        step = (n - 1) / float(max_pts - 1)
        for j in range(max_pts):
            keep.add(round(j * step))
    idxs = sorted(keep)
    if len(idxs) > max_pts:
        step = (len(idxs) - 1) / float(max_pts - 1)
        idxs = sorted({idxs[round(j * step)] for j in range(max_pts)})
    return [pts[i] for i in idxs]


def monitor_series(S, rng="24h", bucket="auto", t0=None, t1=None):
    """Unified multi-metric time-series + KPIs + speed histogram + trip picker list."""
    now = int(time.time())
    lo, hi, label, span_s = _resolve_window(rng, t0, t1, now)
    b_label, b_step = _resolve_bucket(bucket, span_s)
    data, lstate = _load_telemetry(S)
    cdata = _opt_clean(S, data)
    win = [(ts, dt, d) for ts, dt, d in cdata if lo <= ts <= hi]
    win_raw = [(ts, dt, d) for ts, dt, d in data if lo <= ts <= hi]

    fmt = "%d %b %H:%M" if span_s > 86400 else ("%H:%M:%S" if b_step == 0 else "%H:%M")

    # Carry forward last valid TPMS reading into window so pressure/temp curves never drop to blank
    last_psi, last_tmp = None, None
    for ts, _dt, d in cdata:
        if ts >= lo:
            break
        p, tm = _tpms_psi_temp(S, d)
        if p:
            last_psi, last_tmp = p, tm

    raw_pts = []
    prev_ts = None
    for ts, _dt, d in win:
        p, tm = _tpms_psi_temp(S, d)
        if p:
            last_psi, last_tmp = p, tm
        hvs = d.get("hv_state")
        kw = round(float(d.get("charge_power") or 0.0), 1) if hvs == 2 else 0.0
        spd = d.get("speed")
        raw_pts.append({
            "ts": ts,
            "t": time.strftime(fmt, time.localtime(ts)),
            "soc": d.get("battery"),
            "kw": kw,
            "hv_state": hvs,
            "speed": spd if spd is not None else 0.0,
            "v12": d.get("volt12"),
            "psi": list(last_psi) if last_psi else None,
            "temp": list(last_tmp) if last_tmp else None,
            "fuel": d.get("fuel_pct"),
            "rng": d.get("headline_range_km") if d.get("headline_range_km") is not None else d.get("range_km"),
            "odo": d.get("odometer"),
            "ac": 1 if d.get("ac_on") else 0,
            "n": 1,
            "gap": (prev_ts is not None and (ts - prev_ts) > S.MAX_PAIR_GAP),
        })
        prev_ts = ts

    if b_step > 0 and raw_pts:
        gap_lim = max(S.MAX_PAIR_GAP, b_step * 2)
        bfmt = "%d %b %H:%M" if span_s > 86400 else ("%H:00" if b_step >= 3600 else "%H:%M")
        buckets = {}
        order = []
        for p in raw_pts:
            bk = (p["ts"] // b_step) * b_step
            if bk not in buckets:
                buckets[bk] = []
                order.append(bk)
            buckets[bk].append(p)
        pts = []
        prev_bk = None
        for bk in order:
            arr = buckets[bk]
            socs = [x["soc"] for x in arr if x["soc"] is not None]
            kws = [x["kw"] for x in arr if x["kw"] > 0]
            spds = [x["speed"] for x in arr if x["speed"] is not None]
            v12s = [x["v12"] for x in arr if x["v12"] is not None]
            fuels = [x["fuel"] for x in arr if x["fuel"] is not None]
            rngs = [x["rng"] for x in arr if x["rng"] is not None]
            psis = [x["psi"] for x in arr if x["psi"]]
            tmps = [x["temp"] for x in arr if x["temp"]]
            psi_avg = None
            if psis:
                psi_avg = [
                    round(sum(r[i] for r in psis if r[i] is not None) / max(1, sum(1 for r in psis if r[i] is not None)), 1)
                    if any(r[i] is not None for r in psis) else None
                    for i in range(4)
                ]
            tmp_avg = None
            if tmps:
                tmp_avg = [
                    round(sum(r[i] for r in tmps if r[i] is not None) / max(1, sum(1 for r in tmps if r[i] is not None)), 1)
                    if any(r[i] is not None for r in tmps) else None
                    for i in range(4)
                ]
            hv_on = 2 if any(x["hv_state"] == 2 for x in arr) else (arr[-1]["hv_state"])
            pts.append({
                "ts": bk,
                "t": time.strftime(bfmt, time.localtime(bk)),
                "soc": round(sum(socs) / len(socs)) if socs else None,
                "soc_min": min(socs) if socs else None,
                "soc_max": max(socs) if socs else None,
                "kw": round(max(kws), 1) if (b_step <= 60 and kws) else (round(sum(kws) / len(kws), 1) if kws else 0.0),
                "kw_max": round(max(kws), 1) if kws else 0.0,
                "hv_state": hv_on,
                "speed": round(sum(spds) / len(spds), 1) if spds else 0.0,
                "speed_max": round(max(spds), 1) if spds else 0.0,
                "v12": round(sum(v12s) / len(v12s), 2) if v12s else None,
                "v12_min": round(min(v12s), 2) if v12s else None,
                "v12_max": round(max(v12s), 2) if v12s else None,
                "psi": psi_avg,
                "temp": tmp_avg,
                "fuel": fuels[-1] if fuels else None,
                "rng": rngs[-1] if rngs else None,
                "ac": 1 if any(x["ac"] for x in arr) else 0,
                "n": len(arr),
                "gap": (prev_bk is not None and (bk - prev_bk) > gap_lim),
            })
            prev_bk = bk
        pts = _thin_series(pts, 360)
    else:
        pts = _thin_series(raw_pts, 360)

    # Speed distribution histogram (ignition-ON time weighted, seconds)
    spd_bins = [
        {"id": "idle", "label": "Idle (0)", "sec": 0.0, "lo": 0, "hi": 0},
        {"id": "crawl", "label": "Crawl (1–15)", "sec": 0.0, "lo": 1, "hi": 15},
        {"id": "city", "label": "City (15–40)", "sec": 0.0, "lo": 15, "hi": 40},
        {"id": "suburban", "label": "Suburban (40–70)", "sec": 0.0, "lo": 40, "hi": 70},
        {"id": "highway", "label": "Highway (70+)", "sec": 0.0, "lo": 70, "hi": 999},
    ]
    mov_s = idl_s = 0.0
    for (a_ts, _, a_d), (b_ts, _, b_d) in zip(win, win[1:]):
        if a_d.get("hv_state") != 2 and b_d.get("hv_state") != 2:
            continue
        dt_s = b_ts - a_ts
        if not (0 < dt_s <= 180):
            continue
        sp = b_d.get("speed") or 0.0
        if sp <= 0:
            idl_s += dt_s
            spd_bins[0]["sec"] += dt_s
        else:
            mov_s += dt_s
            if sp < 15:
                spd_bins[1]["sec"] += dt_s
            elif sp < 40:
                spd_bins[2]["sec"] += dt_s
            elif sp < 70:
                spd_bins[3]["sec"] += dt_s
            else:
                spd_bins[4]["sec"] += dt_s
    tot_spd_s = mov_s + idl_s
    speed_hist = [{
        "id": b["id"], "label": b["label"],
        "min": round(b["sec"] / 60.0, 1),
        "pct": round(100.0 * b["sec"] / tot_spd_s, 1) if tot_spd_s > 0 else 0.0,
    } for b in spd_bins]

    # Window KPIs
    hv_rows = [(ts, d.get("battery"), d.get("odometer")) for ts, _, d in win if d.get("battery") is not None]
    hv = _opt_hv_cycling(S, hv_rows)
    evs = _opt_ev_stats(S, win)
    v12_all = [d.get("volt12") for _, _, d in win if d.get("volt12") is not None]
    v12_off = [d.get("volt12") for _, _, d in win if d.get("volt12") is not None and d.get("hv_state") == 0]
    slope_mv, slope_h = _parked_v12_slope_mv_hr(cdata)

    # Latest state & TPMS spread
    latest = cdata[-1] if cdata else None
    latest_d = latest[2] if latest else {}
    latest_ts = latest[0] if latest else None
    cur_psi, cur_tmp = None, None
    for _, _, d in reversed(cdata):
        p, tm = _tpms_psi_temp(S, d)
        if p:
            cur_psi, cur_tmp = p, tm
            break
    valid_psi = [x for x in (cur_psi or []) if x is not None]
    valid_tmp = [x for x in (cur_tmp or []) if x is not None]
    psi_spread = round(max(valid_psi) - min(valid_psi), 1) if len(valid_psi) >= 2 else None
    tmp_spread = round(max(valid_tmp) - min(valid_tmp), 1) if len(valid_tmp) >= 2 else None

    # Range burn factor in window
    odos = [d.get("odometer") for _, _, d in win if d.get("odometer") is not None]
    rngs = [d.get("headline_range_km") if d.get("headline_range_km") is not None else d.get("range_km")
            for _, _, d in win if (d.get("headline_range_km") or d.get("range_km")) is not None]
    win_km = (max(odos) - min(odos)) if len(odos) >= 2 and (max(odos) - min(odos)) <= 1500 else 0
    win_rng_drop = (rngs[0] - rngs[-1]) if len(rngs) >= 2 and rngs[0] > rngs[-1] else 0
    rng_burn = round(win_rng_drop / win_km, 2) if (win_km >= 1 and win_rng_drop > 0) else None

    seen_ts = lstate.get("stream_seen_ts")
    hb_age = int(now - seen_ts) if seen_ts else None
    hvs_now = latest_d.get("hv_state")
    kw_now = round(float(latest_d.get("charge_power") or 0.0), 1) if hvs_now == 2 else 0.0
    ready_now = bool(hvs_now == 2 and latest_ts and (now - latest_ts) < 180)
    spd_now = latest_d.get("speed") or 0.0
    if ready_now:
        state_lbl = ("Driving · Hybrid" if kw_now > 0 else "Driving · EV") if spd_now > 0 else (
            "Ready · Charging HV" if kw_now > 0 else "Ready · EV")
    else:
        state_lbl = "Parked · Live" if (hb_age is not None and hb_age < 120) else "Parked"

    # Trips for dropdown selector (newest first)
    trips = _opt_trips(S, cdata)[::-1][:20]
    trip_list = [{
        "start_ts": t["start_ts"], "end_ts": t["end_ts"],
        "label": f"{t['day']} {t['from']}–{t['to']} ({t['km']} km · {t['min']}m" +
                 (f" · {t['ev_pct']}% EV" if t.get("ev_pct") is not None else "") + ")",
        "km": t["km"], "min": t["min"], "ev_pct": t.get("ev_pct"),
    } for t in trips]

    kpis = {
        "state": state_lbl,
        "ready": ready_now,
        "power_kw": kw_now,
        "speed_now": spd_now,
        "soc_now": latest_d.get("battery"),
        "fuel_now": latest_d.get("fuel_pct"),
        "range_now": latest_d.get("headline_range_km") if latest_d.get("headline_range_km") is not None else latest_d.get("range_km"),
        "odo_now": latest_d.get("odometer"),
        "v12_now": latest_d.get("volt12"),
        "v12_min": round(min(v12_all), 2) if v12_all else None,
        "v12_rest_min": round(min(v12_off), 2) if v12_off else None,
        "v12_slope_mv_hr": slope_mv,
        "v12_slope_hours": slope_h,
        "ev_pct": evs["ev_ratio_pct"],
        "ev_min": evs["ev_min"],
        "ice_min": evs["ice_min"],
        "ice_avg_kw": evs["ice_avg_kw"],
        "ice_max_kw": evs["ice_max_kw"],
        "hv_min": hv["min"], "hv_avg": hv["avg"], "hv_max": hv["max"],
        "hv_used_pct": hv["used_pct"], "hv_regen_pct": hv["regen_pct"],
        "hv_used_kwh": hv["used_kwh"],
        "moving_min": round(mov_s / 60.0, 1),
        "idle_min": round(idl_s / 60.0, 1),
        "max_kmh": round(max((d.get("speed") or 0.0) for _, _, d in win), 1) if win else None,
        "win_km": int(win_km),
        "win_rng_drop": int(win_rng_drop),
        "range_burn_ratio": rng_burn,
        "tpms_psi": cur_psi,
        "tpms_temp": cur_tmp,
        "tpms_psi_spread": psi_spread,
        "tpms_temp_spread": tmp_spread,
        "stream_alive": bool(hb_age is not None and hb_age < 120),
        "heartbeat_age_s": hb_age,
        "samples_raw": len(win),
        "samples_plotted": len(pts),
        "glitches_filtered": _count_glitches(win_raw),
    }

    return {
        "range": label,
        "bucket": b_label,
        "from_ts": lo,
        "to_ts": hi,
        "vehicle": (S.VEHICLE.get("model") or "My car"),
        "units": _opt_units(S),
        "kpis": kpis,
        "points": pts,
        "speed_hist": speed_hist,
        "trips": trip_list,
    }


def monitor_cycles(S, rng="24h", t0=None, t1=None):
    """APM-trace-style HV charge & EV discharge cycle profiler."""
    now = int(time.time())
    lo, hi, label, _span_s = _resolve_window(rng, t0, t1, now)
    data, _ = _load_telemetry(S)
    cdata = _opt_clean(S, data)
    win = [(ts, dt, d) for ts, dt, d in cdata if lo <= ts <= hi and d.get("hv_state") == 2]
    try:
        cap_wh = float(S._creds().get("battery_kwh") or S.CAP_KWH) * 1000.0
    except Exception:
        cap_wh = 1830.0

    cycles = []
    cur = None
    for ts, dt, d in win:
        kw = float(d.get("charge_power") or 0.0)
        kind = "charge" if kw > 0 else "ev"
        if cur is not None:
            if kind != cur["kind"] or (ts - cur["rows"][-1][0]) > 180:
                cycles.append(cur)
                cur = None
        if cur is None:
            cur = {"kind": kind, "rows": [(ts, dt, d)]}
        else:
            cur["rows"].append((ts, dt, d))
    if cur is not None:
        cycles.append(cur)

    # Also compute Speed-Band vs Engine Charge Power table
    sp_bands = [
        {"label": "Stopped (0 km/h)", "n": 0, "kws": []},
        {"label": "Crawl (1–15 km/h)", "n": 0, "kws": []},
        {"label": "City (15–40 km/h)", "n": 0, "kws": []},
        {"label": "Suburban (40–70 km/h)", "n": 0, "kws": []},
        {"label": "Highway (70+ km/h)", "n": 0, "kws": []},
    ]
    for _ts, _dt, d in win:
        sp = d.get("speed") or 0.0
        kw = float(d.get("charge_power") or 0.0)
        idx = 0 if sp <= 0 else (1 if sp < 15 else (2 if sp < 40 else (3 if sp < 70 else 4)))
        sp_bands[idx]["n"] += 1
        if kw > 0:
            sp_bands[idx]["kws"].append(kw)

    out_cycles = []
    chg_durs, ev_durs = [], []
    stopped_chg = total_chg_frames = 0
    for idx, c in enumerate(cycles):
        rows = c["rows"]
        t_start, t_end = rows[0][0], rows[-1][0]
        # Extend end slightly to next frame's start if continuous, for true duration
        if idx + 1 < len(cycles):
            nxt_t = cycles[idx + 1]["rows"][0][0]
            if 0 < (nxt_t - t_end) <= 120:
                t_end = nxt_t
        dur_s = max(1, int(t_end - t_start))
        socs = [r[2].get("battery") for r in rows if r[2].get("battery") is not None]
        kws = [float(r[2].get("charge_power") or 0.0) for r in rows if (r[2].get("charge_power") or 0) > 0]
        spds = [float(r[2].get("speed") or 0.0) for r in rows]
        ac_on = sum(1 for r in rows if r[2].get("ac_on")) > len(rows) / 2.0
        soc0 = socs[0] if socs else None
        soc1 = socs[-1] if socs else None
        dsoc = (soc1 - soc0) if (soc0 is not None and soc1 is not None) else 0
        if c["kind"] == "charge":
            chg_durs.append(dur_s)
            total_chg_frames += len(rows)
            stopped_chg += sum(1 for r in rows if (r[2].get("speed") or 0.0) <= 0)
        else:
            ev_durs.append(dur_s)
        out_cycles.append({
            "id": idx + 1,
            "kind": c["kind"],
            "start_ts": t_start,
            "end_ts": t_end,
            "start_t": time.strftime("%H:%M:%S", time.localtime(t_start)),
            "end_t": time.strftime("%H:%M:%S", time.localtime(t_end)),
            "day": time.strftime("%d %b", time.localtime(t_start)),
            "dur_s": dur_s,
            "soc0": soc0,
            "soc1": soc1,
            "dsoc": dsoc,
            "wh": round(abs(dsoc) / 100.0 * cap_wh),
            "avg_kw": round(sum(kws) / len(kws), 1) if kws else 0.0,
            "max_kw": round(max(kws), 1) if kws else 0.0,
            "avg_spd": round(sum(spds) / len(spds), 1) if spds else 0.0,
            "max_spd": round(max(spds), 1) if spds else 0.0,
            "ac_on": ac_on,
            "frames": len(rows),
        })

    return {
        "range": label,
        "summary": {
            "charge_count": len(chg_durs),
            "ev_count": len(ev_durs),
            "median_charge_s": round(statistics.median(chg_durs)) if chg_durs else None,
            "median_ev_s": round(statistics.median(ev_durs)) if ev_durs else None,
            "stopped_charge_pct": round(100.0 * stopped_chg / total_chg_frames) if total_chg_frames else None,
        },
        "speed_power": [{
            "label": b["label"],
            "frames": b["n"],
            "charge_frames": len(b["kws"]),
            "charge_pct": round(100.0 * len(b["kws"]) / b["n"]) if b["n"] else 0,
            "avg_kw": round(sum(b["kws"]) / len(b["kws"]), 1) if b["kws"] else None,
            "max_kw": round(max(b["kws"]), 1) if b["kws"] else None,
        } for b in sp_bands],
        "cycles": out_cycles[::-1],  # newest first
    }


def _door_names(mask):
    names = []
    for bit, lbl in ((1, "Driver"), (2, "Passenger"), (4, "Rear-L"), (8, "Rear-R")):
        if mask & bit:
            names.append(lbl)
    return ", ".join(names)


def monitor_events(S, rng="24h", t0=None, t1=None, cat=None):
    """Datadog-style chronological state-transition Events Explorer."""
    now = int(time.time())
    lo, hi, label, _span_s = _resolve_window(rng, t0, t1, now)
    data, _ = _load_telemetry(S)
    win = [(ts, dt, d) for ts, dt, d in data if lo <= ts <= hi]
    events = []
    n = len(win)

    def add(ts, dt, category, sev, title, detail):
        events.append({
            "ts": ts, "dt": dt,
            "t": time.strftime("%d %b %H:%M:%S", time.localtime(ts)),
            "cat": category, "sev": sev, "title": title, "detail": detail,
        })

    open_since = {}  # key -> ts
    chg_start = None
    prev = None
    last_good_fuel = None
    for i, (ts, dt, d) in enumerate(win):
        # Detect wake-up zero glitch frame
        if d.get("odometer") == 0 or (
            d.get("fuel_pct") == 0 and any(
                j != i and abs(win[j][0] - ts) <= 120 and (win[j][2].get("fuel_pct") or 0) > 0
                for j in range(max(0, i - 3), min(n, i + 4))
            )
        ):
            add(ts, dt, "SYS", "info", "Wake-up zero glitch filtered",
                f"T-Box sent transient odo={d.get('odometer')} fuel={d.get('fuel_pct')}% on wake (12V {d.get('volt12')} V)")
            # still check lock transition on this frame
            if prev is not None and d.get("unlocked") != prev[2].get("unlocked"):
                v12 = d.get("volt12")
                add(ts, dt, "LOCK", "warn" if (v12 and v12 < 12.0) else "info",
                    "Car unlocked" if d.get("unlocked") else "Car locked",
                    f"12V {v12:.2f} V" if v12 else "")
            prev = (ts, dt, d)
            continue

        if d.get("fuel_pct") is not None:
            if last_good_fuel is not None:
                df = d["fuel_pct"] - last_good_fuel
                if df >= 10:
                    add(ts, dt, "FUEL", "ok", f"Refuel detected ({last_good_fuel}% → {d['fuel_pct']}%)",
                        f"~{round(df / 100.0 * _opt_tank_l(S), 1)} L added at {d.get('odometer')} km")
                elif df <= -1:
                    rng_now = d.get("headline_range_km") or d.get("range_km")
                    add(ts, dt, "FUEL", "info", f"Fuel dropped {last_good_fuel}% → {d['fuel_pct']}%",
                        f"Range {rng_now} km · Odo {d.get('odometer')} km")
            last_good_fuel = d["fuel_pct"]

        if prev is None:
            prev = (ts, dt, d)
            continue
        p_ts, _p_dt, pd = prev

        # Ignition READY / OFF
        if d.get("hv_state") != pd.get("hv_state"):
            if d.get("hv_state") == 2 and pd.get("hv_state") != 2:
                add(ts, dt, "IGN", "ok", "Ignition READY",
                    f"HV {d.get('battery')}% · 12V {d.get('volt12')} V · Odo {d.get('odometer')} km")
                open_since["ign"] = ts
            elif pd.get("hv_state") == 2 and d.get("hv_state") != 2:
                dur = f"{round((ts - open_since.pop('ign', ts)) / 60)} min · " if "ign" in open_since else ""
                add(ts, dt, "IGN", "info", "Ignition OFF",
                    f"{dur}HV {d.get('battery')}% · 12V {d.get('volt12')} V · Odo {d.get('odometer')} km")

        # Lock / Unlock
        if d.get("unlocked") != pd.get("unlocked"):
            v12 = d.get("volt12")
            add(ts, dt, "LOCK", "warn" if (v12 and v12 < 12.0) else "info",
                "Car unlocked" if d.get("unlocked") else "Car locked",
                f"12V {v12:.2f} V" if v12 else "")

        # A/C toggle
        if d.get("ac_on") != pd.get("ac_on"):
            add(ts, dt, "AC", "info", "A/C turned ON" if d.get("ac_on") else "A/C turned OFF",
                f"Target {d.get('ac_temp_c')}°C" if d.get("ac_temp_c") else "")

        # Trunk
        if d.get("trunk_open") != pd.get("trunk_open"):
            if d.get("trunk_open"):
                open_since["trunk"] = ts
                add(ts, dt, "BODY", "info", "Trunk opened", "")
            else:
                dur = ts - open_since.pop("trunk", ts)
                add(ts, dt, "BODY", "info", "Trunk closed", f"Open for {dur} s")

        # Doors
        if (d.get("doors") or 0) != (pd.get("doors") or 0):
            dn = _door_names(d.get("doors") or 0)
            if dn:
                add(ts, dt, "BODY", "info", f"Door open: {dn}", "")
            else:
                add(ts, dt, "BODY", "info", "All doors closed", "")

        # Windows
        if (d.get("windows") or 0) != (pd.get("windows") or 0):
            if d.get("windows"):
                open_since["win"] = ts
                add(ts, dt, "BODY", "info", "Window opened", f"mask 0x{d['windows']:02x}")
            else:
                dur = ts - open_since.pop("win", ts)
                add(ts, dt, "BODY", "info", "All windows closed", f"Open for {dur} s")

        # Engine charging cycle start / end
        kw = float(d.get("charge_power") or 0.0) if d.get("hv_state") == 2 else 0.0
        pkw = float(pd.get("charge_power") or 0.0) if pd.get("hv_state") == 2 else 0.0
        if kw > 0 and pkw == 0:
            chg_start = {"ts": ts, "soc0": d.get("battery"), "max_kw": kw}
        elif kw > 0 and chg_start is not None:
            chg_start["max_kw"] = max(chg_start["max_kw"], kw)
        elif kw == 0 and pkw > 0 and chg_start is not None:
            dur = ts - chg_start["ts"]
            add(ts, dt, "HYB", "ok", f"Engine charge cycle ({chg_start['soc0']}% → {d.get('battery')}%)",
                f"{dur} s · peak {chg_start['max_kw']:.1f} kW")
            chg_start = None

        # TPMS anomaly transition
        p_now, t_now = _tpms_psi_temp(S, d)
        p_prv, t_prv = _tpms_psi_temp(S, pd)
        if p_now and p_prv:
            vp = [x for x in p_now if x is not None]
            vp0 = [x for x in p_prv if x is not None]
            if len(vp) >= 2 and len(vp0) >= 2:
                sp1, sp0 = max(vp) - min(vp), max(vp0) - min(vp0)
                if sp1 > 3.0 and sp0 <= 3.0:
                    add(ts, dt, "TPMS", "warn", f"Tyre pressure spread {sp1:.1f} psi",
                        " / ".join(f"{x:.1f}" for x in vp))
            vt = [x for x in (t_now or []) if x is not None]
            vt0 = [x for x in (t_prv or []) if x is not None]
            if vt and vt0 and max(vt) >= 45 and max(vt0) < 45:
                add(ts, dt, "TPMS", "warn", f"Tyre temp reached {max(vt):.0f}°C",
                    " / ".join(f"{x:.0f}°C" for x in vt))

        prev = (ts, dt, d)

    if cat and str(cat).upper() != "ALL":
        want = str(cat).upper()
        events = [e for e in events if e["cat"] == want]

    return {
        "range": label,
        "count": len(events),
        "events": events[::-1][:250],  # newest first
    }


def monitor_monitors(S):
    """Evaluate all 9 local Datadog-style health monitors + Collector Pipeline SLA."""
    now = int(time.time())
    data, lstate = _load_telemetry(S)
    cdata = _opt_clean(S, data)
    latest = cdata[-1] if cdata else None
    latest_d = latest[2] if latest else {}

    # 7-day slices
    d7 = [(ts, dt, d) for ts, dt, d in cdata if now - ts <= 7 * 86400]
    d24 = [(ts, dt, d) for ts, dt, d in cdata if now - ts <= 86400]

    monitors = []

    # 1. 12V Resting Health (locked & sleeping, excludes unlock load dips)
    v12_off = [d.get("volt12") for _, _, d in d7
               if d.get("volt12") is not None and d.get("hv_state") == 0 and not d.get("unlocked")]
    if v12_off:
        mn = round(min(v12_off), 2)
        st = "alert" if mn < 12.0 else ("warn" if mn < 12.2 else "ok")
        monitors.append({"id": "v12_rest", "name": "12V Resting Battery", "cat": "12V", "status": st,
                         "value": f"{mn:.2f} V", "threshold": "warn < 12.2 V · alert < 12.0 V",
                         "detail": f"7d resting range {min(v12_off):.2f}–{max(v12_off):.2f} V ({len(v12_off)} samples)"})
    else:
        monitors.append({"id": "v12_rest", "name": "12V Resting Battery", "cat": "12V", "status": "nodata",
                         "value": "—", "threshold": "warn < 12.2 V · alert < 12.0 V", "detail": "No resting samples yet"})

    # 2. 12V Wake-Up Load Dip
    dips = [d.get("volt12") for _, _, d in d7 if d.get("volt12") is not None and d.get("hv_state") == 0 and d.get("unlocked")]
    if dips:
        dip = round(min(dips), 2)
        st = "alert" if dip < 11.4 else ("warn" if dip < 11.8 else "ok")
        monitors.append({"id": "v12_dip", "name": "12V Wake-Up Load Dip", "cat": "12V", "status": st,
                         "value": f"{dip:.2f} V", "threshold": "warn < 11.8 V · alert < 11.4 V",
                         "detail": "Lowest 12V reading while unlocking/waking over past 7d"})
    else:
        monitors.append({"id": "v12_dip", "name": "12V Wake-Up Load Dip", "cat": "12V", "status": "nodata",
                         "value": "—", "threshold": "warn < 11.8 V · alert < 11.4 V", "detail": "No unlock wake events in 7d"})

    # 3. 12V Parked Parasitic Drain
    slope_mv, slope_h = _parked_v12_slope_mv_hr(cdata)
    if slope_mv is not None:
        drain = max(0.0, -slope_mv)  # negative slope = draining
        st = "alert" if drain > 50 else ("warn" if drain > 25 else "ok")
        monitors.append({"id": "v12_drain", "name": "12V Parked Drain Rate", "cat": "12V", "status": st,
                         "value": f"{slope_mv:+.1f} mV/hr", "threshold": "warn > 25 mV/hr · alert > 50 mV/hr",
                         "detail": f"Measured over {slope_h:.1f} h parked span"})
    else:
        monitors.append({"id": "v12_drain", "name": "12V Parked Drain Rate", "cat": "12V", "status": "nodata",
                         "value": "—", "threshold": "warn > 25 mV/hr · alert > 50 mV/hr",
                         "detail": "Needs ≥ 4 h continuous parked span"})

    # Latest TPMS
    cur_psi, cur_tmp = None, None
    for _, _, d in reversed(cdata):
        p, tm = _tpms_psi_temp(S, d)
        if p:
            cur_psi, cur_tmp = p, tm
            break
    vpsi = [x for x in (cur_psi or []) if x is not None]
    vtmp = [x for x in (cur_tmp or []) if x is not None]

    # 4. Tyre Pressure Bounds
    if vpsi:
        lo_p, hi_p = min(vpsi), max(vpsi)
        st = "alert" if (lo_p < 28 or hi_p > 40) else ("warn" if (lo_p < 30 or hi_p > 38) else "ok")
        monitors.append({"id": "tpms_bounds", "name": "Tyre Pressure Bounds", "cat": "TPMS", "status": st,
                         "value": f"{lo_p:.1f}–{hi_p:.1f} psi", "threshold": "warn <30 or >38 · alert <28 or >40 psi",
                         "detail": " · ".join(f"{pos} {p:.1f}" for pos, p in zip(S.TPMS_POS, cur_psi) if p is not None)})
    else:
        monitors.append({"id": "tpms_bounds", "name": "Tyre Pressure Bounds", "cat": "TPMS", "status": "nodata",
                         "value": "—", "threshold": "30–38 psi", "detail": "No direct TPMS frames yet"})

    # 5. Tyre Pressure Spread (Slow Leak Detector)
    if len(vpsi) >= 2:
        sp = round(max(vpsi) - min(vpsi), 1)
        st = "alert" if sp > 5.0 else ("warn" if sp > 3.0 else "ok")
        monitors.append({"id": "tpms_spread", "name": "Tyre Slow-Leak Spread", "cat": "TPMS", "status": st,
                         "value": f"Δ {sp:.1f} psi", "threshold": "warn > 3.0 · alert > 5.0 psi",
                         "detail": "Max minus min pressure across all 4 wheels"})
    else:
        monitors.append({"id": "tpms_spread", "name": "Tyre Slow-Leak Spread", "cat": "TPMS", "status": "nodata",
                         "value": "—", "threshold": "warn > 3.0 psi", "detail": "Needs ≥ 2 wheels"})

    # 6. Tyre Thermal Anomaly
    if vtmp:
        hi_t = max(vtmp)
        dt_t = round(max(vtmp) - min(vtmp), 1) if len(vtmp) >= 2 else 0.0
        st = "alert" if hi_t > 60 else ("warn" if (hi_t > 50 or dt_t > 8) else "ok")
        monitors.append({"id": "tpms_temp", "name": "Tyre Thermal Watch", "cat": "TPMS", "status": st,
                         "value": f"{hi_t:.0f}°C (Δ{dt_t:.0f}°C)", "threshold": "warn > 50°C or Δ>8°C",
                         "detail": " · ".join(f"{pos} {t:.0f}°C" for pos, t in zip(S.TPMS_POS, cur_tmp) if t is not None)})
    else:
        monitors.append({"id": "tpms_temp", "name": "Tyre Thermal Watch", "cat": "TPMS", "status": "nodata",
                         "value": "—", "threshold": "warn > 50°C", "detail": "No TPMS temp yet"})

    # 7. HV SoC Floor Watch
    socs7 = [d.get("battery") for _, _, d in d7 if d.get("battery") is not None]
    if socs7:
        mn_s, mx_s = min(socs7), max(socs7)
        st = "alert" if mn_s < 25 else ("warn" if mn_s < 35 else "ok")
        monitors.append({"id": "hv_floor", "name": "HV Traction SoC Band", "cat": "HYB", "status": st,
                         "value": f"{mn_s}%–{mx_s}%", "threshold": "warn < 35% · alert < 25%",
                         "detail": f"Current {latest_d.get('battery')}% · 7d avg {round(sum(socs7)/len(socs7))}% ({len(socs7)} samples)"})
    else:
        monitors.append({"id": "hv_floor", "name": "HV Traction SoC Band", "cat": "HYB", "status": "nodata",
                         "value": "—", "threshold": "warn < 35%", "detail": "No HV samples yet"})

    # 8. Unattended Open (Door / Trunk / Window while Parked)
    if latest_d:
        open_items = []
        if latest_d.get("doors"):
            open_items.append("Door (" + _door_names(latest_d["doors"]) + ")")
        if latest_d.get("trunk_open"):
            open_items.append("Trunk")
        if latest_d.get("windows"):
            open_items.append("Window")
        parked_now = (latest_d.get("hv_state") != 2)
        if open_items and parked_now:
            st = "alert" if not latest_d.get("unlocked") else "warn"
            monitors.append({"id": "body_open", "name": "Unattended Open Check", "cat": "BODY", "status": st,
                             "value": ", ".join(open_items), "threshold": "All closed when parked",
                             "detail": "Locked" if not latest_d.get("unlocked") else "Unlocked & parked"})
        else:
            monitors.append({"id": "body_open", "name": "Unattended Open Check", "cat": "BODY", "status": "ok",
                             "value": "All closed", "threshold": "All closed when parked",
                             "detail": "Doors, trunk, and windows verified closed"})

    # 9. Stream Collector SLA
    seen_ts = lstate.get("stream_seen_ts")
    hb_age = int(now - seen_ts) if seen_ts else None
    if hb_age is not None:
        st = "alert" if hb_age > 180 else ("warn" if hb_age > 90 else "ok")
        monitors.append({"id": "stream_sla", "name": "Stream Collector SLA", "cat": "SYS", "status": st,
                         "value": f"{hb_age}s ago", "threshold": "warn > 90 s · alert > 180 s",
                         "detail": "Persistent CarLinko WS heartbeat healthy" if st == "ok" else "Heartbeat stale — check logger.py"})
    else:
        monitors.append({"id": "stream_sla", "name": "Stream Collector SLA", "cat": "SYS", "status": "warn",
                         "value": "No heartbeat", "threshold": "< 90 s",
                         "detail": "logger.py --stream not active (polling/manual only)"})

    # Collector Pipeline SLA stats
    db_kb = round(os.path.getsize(S.DB) / 1024.0, 1) if os.path.exists(S.DB) else 0.0
    drv_24 = sum(1 for _, _, d in d24 if d.get("hv_state") == 2)
    prk_24 = len(d24) - drv_24
    chg_ts = lstate.get("last_change_ts")
    creds = S._creds()
    pipeline = {
        "db_kb": db_kb,
        "total_rows": len(data),
        "rows_24h": len(d24),
        "driving_rows_24h": drv_24,
        "parked_rows_24h": prk_24,
        "glitches_total": _count_glitches(data),
        "stream_alive": bool(hb_age is not None and hb_age < 120),
        "heartbeat_age_s": hb_age,
        "last_change_age_s": int(now - chg_ts) if chg_ts else None,
        "read_only": _opt_read_only(S),
        "location_enabled": bool(creds.get("location")),
        "transport": str(creds.get("transport") or "stream"),
    }

    counts = {k: sum(1 for m in monitors if m["status"] == k) for k in ("ok", "warn", "alert", "nodata")}
    return {"counts": counts, "monitors": monitors, "pipeline": pipeline}


def monitor_bytes(S, rng="24h", t0=None, t1=None, byte_idx=None, width=1):
    """79-byte raw hex matrix + last-frame diff + single-byte/uint16 time-series plotter."""
    now = int(time.time())
    lo, hi, label, span_s = _resolve_window(rng, t0, t1, now)
    if S.DEMO or not os.path.exists(S.DB):
        return {"range": label, "length": 0, "bytes": [], "series": []}
    conn = S.db_connect()
    try:
        rows = conn.execute(
            "SELECT ts, dt, raw FROM telemetry WHERE online=1 AND raw IS NOT NULL AND ts >= ? AND ts <= ? ORDER BY ts ASC",
            (lo, hi),
        ).fetchall()
        if not rows:
            rows = conn.execute(
                "SELECT ts, dt, raw FROM telemetry WHERE online=1 AND raw IS NOT NULL ORDER BY ts DESC LIMIT 2"
            ).fetchall()[::-1]
    finally:
        conn.close()

    parsed = []
    for ts, dt, raw in rows:
        try:
            parsed.append((ts, dt, bytes.fromhex(raw)))
        except Exception:
            pass
    if not parsed:
        return {"range": label, "length": 0, "bytes": [], "series": []}

    nbytes = min(len(p[2]) for p in parsed)
    latest_ts, latest_dt, latest_b = parsed[-1]
    prev_b = parsed[-2][2] if len(parsed) >= 2 else latest_b

    grid = []
    for idx in range(nbytes):
        vals = [p[2][idx] for p in parsed]
        uniq = len(set(vals))
        grid.append({
            "idx": idx,
            "label": KNOWN_BYTES.get(idx, "Unknown / unmapped"),
            "known": idx in KNOWN_BYTES,
            "hex": f"{latest_b[idx]:02x}",
            "dec": latest_b[idx],
            "prev_hex": f"{prev_b[idx]:02x}",
            "changed_last": latest_b[idx] != prev_b[idx],
            "changed_win": uniq > 1,
            "min": min(vals),
            "max": max(vals),
            "uniq": uniq,
        })

    series = []
    sel = None
    if byte_idx is not None and 0 <= byte_idx < nbytes:
        w = 2 if (int(width or 1) == 2 and byte_idx + 1 < nbytes) else 1
        fmt = "%d %b %H:%M" if span_s > 86400 else "%H:%M:%S"
        prev_ts = None
        for ts, _dt, b in parsed:
            v = int.from_bytes(b[byte_idx:byte_idx + w], "big")
            hx = b[byte_idx:byte_idx + w].hex()
            series.append({
                "ts": ts,
                "t": time.strftime(fmt, time.localtime(ts)),
                "v": v,
                "hex": hx,
                "gap": (prev_ts is not None and (ts - prev_ts) > S.MAX_PAIR_GAP),
            })
            prev_ts = ts
        # Thin if > 360 points while preserving changes
        if len(series) > 360:
            keep = {0, len(series) - 1}
            for i in range(1, len(series) - 1):
                if series[i]["v"] != series[i - 1]["v"] or series[i]["gap"]:
                    keep.add(i)
            idxs = sorted(keep)
            if len(idxs) > 360:
                step = (len(idxs) - 1) / 359.0
                idxs = sorted({idxs[round(j * step)] for j in range(360)})
            series = [series[i] for i in idxs]
        sel = {
            "idx": byte_idx,
            "width": w,
            "label": KNOWN_BYTES.get(byte_idx, f"b[{byte_idx}] (unknown)"),
            "min": min(x["v"] for x in series) if series else None,
            "max": max(x["v"] for x in series) if series else None,
        }

    return {
        "range": label,
        "frames": len(parsed),
        "latest_ts": latest_ts,
        "latest_dt": latest_dt,
        "length": nbytes,
        "bytes": grid,
        "selected": sel,
        "series": series,
    }


def monitor_export(S, rng="24h", t0=None, t1=None, fmt="csv"):
    """Export decoded telemetry in the selected window as CSV or JSON (zero PII)."""
    now = int(time.time())
    lo, hi, label, _span_s = _resolve_window(rng, t0, t1, now)
    data, _ = _load_telemetry(S)
    cdata = _opt_clean(S, data)
    win = [(ts, dt, d) for ts, dt, d in cdata if lo <= ts <= hi]
    records = []
    for ts, dt, d in win:
        psi, tmp = _tpms_psi_temp(S, d)
        records.append({
            "ts": ts, "dt": dt,
            "hv_state": d.get("hv_state"),
            "hv_soc_pct": d.get("battery"),
            "charge_power_kw": round(float(d.get("charge_power") or 0.0), 1) if d.get("hv_state") == 2 else 0.0,
            "speed_kmh": d.get("speed"),
            "odometer_km": d.get("odometer"),
            "fuel_pct": d.get("fuel_pct"),
            "range_km": d.get("headline_range_km") if d.get("headline_range_km") is not None else d.get("range_km"),
            "volt12_v": d.get("volt12"),
            "ac_on": int(bool(d.get("ac_on"))),
            "unlocked": int(bool(d.get("unlocked"))),
            "tpms_fl_psi": psi[0] if psi else None,
            "tpms_fr_psi": psi[1] if psi else None,
            "tpms_rl_psi": psi[2] if psi else None,
            "tpms_rr_psi": psi[3] if psi else None,
            "tpms_fl_c": tmp[0] if tmp else None,
            "tpms_fr_c": tmp[1] if tmp else None,
            "tpms_rl_c": tmp[2] if tmp else None,
            "tpms_rr_c": tmp[3] if tmp else None,
        })
    if str(fmt).lower() == "json":
        import json
        return json.dumps({"range": label, "count": len(records), "records": records}, indent=2).encode(), "application/json", f"openlinko-{label}.json"
    buf = io.StringIO()
    cols = list(records[0].keys()) if records else ["ts", "dt", "hv_state", "hv_soc_pct", "charge_power_kw", "speed_kmh", "odometer_km", "fuel_pct", "range_km", "volt12_v"]
    w = csv.DictWriter(buf, fieldnames=cols)
    w.writeheader()
    w.writerows(records)
    return buf.getvalue().encode("utf-8"), "text/csv; charset=utf-8", f"openlinko-{label}.csv"
