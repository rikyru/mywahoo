"""FIT file parsing with fitdecode.

Extracts:
- session message  -> refined summary fields on the Workout row
- record messages  -> per-record streams (power/HR/cadence/speed/alt/GPS),
  stored gzip-compressed for the detail charts and the route map.

Also provides downsampling for charts and aggregated stats for the AI prompt.
"""
import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Optional

import fitdecode
import httpx
from sqlmodel import Session

from . import google_health
from .db import Workout, WorkoutStream, engine, pack_streams, unpack_streams

logger = logging.getLogger(__name__)

# FIT stores lat/long as "semicircles": degrees = semicircles * (180 / 2^31)
SEMICIRCLE_TO_DEG = 180.0 / 2 ** 31

# Free DEM lookup for ascent estimation when the FIT has no altitude data
# (e.g. Wahoo phone app without barometer). Public limits: 100 locations
# per request, 1 call/s, 1000 calls/day.
ELEVATION_API = "https://api.opentopodata.org/v1/srtm30m"
ELEVATION_MAX_POINTS = 400  # route samples sent to the DEM per workout
ASCENT_NOISE_M = 2.0  # hysteresis threshold: climbs smaller than this are noise


class FitParseError(Exception):
    pass


def _get(frame, *names):
    """Return the first available (non-None) field among names.
    'enhanced_*' variants take precedence over the 16-bit legacy fields."""
    for name in names:
        if frame.has_field(name):
            value = frame.get_value(name)
            if value is not None:
                return value
    return None


def parse_fit(path: str) -> tuple[dict, dict]:
    """Parse a FIT file. Returns (session_summary, streams).

    streams: {"t": [...], "power": [...], "hr": [...], "cadence": [...],
              "speed": [...], "alt": [...], "latlng": [[lat,lng], ...] | None}
    """
    session_data: dict = {}
    t, power, hr, cadence, speed, alt = [], [], [], [], [], []
    latlng: list = []
    start_ts: Optional[datetime] = None

    try:
        with fitdecode.FitReader(path) as fit:
            for frame in fit:
                if not isinstance(frame, fitdecode.FitDataMessage):
                    continue

                if frame.name == "record":
                    ts = _get(frame, "timestamp")
                    if ts is None:
                        continue
                    if start_ts is None:
                        start_ts = ts
                    t.append(int((ts - start_ts).total_seconds()))
                    power.append(_get(frame, "power"))
                    hr.append(_get(frame, "heart_rate"))
                    cadence.append(_get(frame, "cadence"))
                    speed.append(_get(frame, "enhanced_speed", "speed"))
                    alt.append(_get(frame, "enhanced_altitude", "altitude"))
                    lat = _get(frame, "position_lat")
                    lng = _get(frame, "position_long")
                    if lat is not None and lng is not None:
                        latlng.append([round(lat * SEMICIRCLE_TO_DEG, 6),
                                       round(lng * SEMICIRCLE_TO_DEG, 6)])
                    else:
                        latlng.append(None)

                elif frame.name == "session":
                    session_data = {
                        "sport": str(_get(frame, "sport") or ""),
                        "sub_sport": str(_get(frame, "sub_sport") or ""),
                        "start_time": _get(frame, "start_time"),
                        "total_elapsed_time": _get(frame, "total_elapsed_time"),
                        "total_timer_time": _get(frame, "total_timer_time"),
                        "total_distance": _get(frame, "total_distance"),
                        "total_ascent": _get(frame, "total_ascent"),
                        "avg_speed": _get(frame, "enhanced_avg_speed", "avg_speed"),
                        "max_speed": _get(frame, "enhanced_max_speed", "max_speed"),
                        "avg_heart_rate": _get(frame, "avg_heart_rate"),
                        "max_heart_rate": _get(frame, "max_heart_rate"),
                        "avg_power": _get(frame, "avg_power"),
                        "max_power": _get(frame, "max_power"),
                        "normalized_power": _get(frame, "normalized_power"),
                        "avg_cadence": _get(frame, "avg_cadence"),
                        "total_calories": _get(frame, "total_calories"),
                        "training_stress_score": _get(frame, "training_stress_score"),
                        "intensity_factor": _get(frame, "intensity_factor"),
                    }
    except (fitdecode.FitError, OSError, ValueError) as e:
        raise FitParseError(f"Cannot parse FIT file {path}: {e}") from e

    has_gps = any(p is not None for p in latlng)
    streams = {
        "t": t, "power": power, "hr": hr, "cadence": cadence,
        "speed": speed, "alt": alt, "latlng": latlng if has_gps else None,
    }
    return session_data, streams


def compute_normalized_power(power: list, t: list) -> Optional[float]:
    """Coggan NP: 30s rolling average of power, raised to 4th power, averaged,
    then 4th root. Computed only if the FIT didn't provide it."""
    samples = [(ti, p) for ti, p in zip(t, power) if p is not None]
    if len(samples) < 60:
        return None
    # Resample to 1s grid (simple forward fill) so the 30s window is uniform
    grid: list[float] = []
    idx = 0
    last = 0.0
    for sec in range(samples[0][0], samples[-1][0] + 1):
        while idx < len(samples) and samples[idx][0] <= sec:
            last = samples[idx][1]
            idx += 1
        grid.append(last)
    if len(grid) < 30:
        return None
    window_sum = sum(grid[:30])
    fourth_powers = [(window_sum / 30) ** 4]
    for i in range(30, len(grid)):
        window_sum += grid[i] - grid[i - 30]
        fourth_powers.append((window_sum / 30) ** 4)
    return round((sum(fourth_powers) / len(fourth_powers)) ** 0.25, 1)


def parse_laps(path: str) -> list:
    """Per-lap splits for a swim (or any lapped activity) from the FIT `lap`
    messages, with SWOLF/stroke per lap from the `length` messages when present
    (pool swims). Returns [] if the FIT has no usable laps."""
    laps_raw, lengths_raw = [], []
    try:
        with fitdecode.FitReader(path) as fit:
            for fr in fit:
                if not isinstance(fr, fitdecode.FitDataMessage):
                    continue
                if fr.name == "lap":
                    laps_raw.append({
                        "start_len": _get(fr, "first_length_index"),
                        "num_len": _get(fr, "num_active_lengths") or _get(fr, "num_lengths"),
                        "distance_m": _get(fr, "total_distance"),
                        "time_s": _get(fr, "total_timer_time") or _get(fr, "total_elapsed_time"),
                        "strokes": _get(fr, "total_strokes"),
                        "stroke": str(_get(fr, "swim_stroke") or "") or None,
                        "avg_hr": _get(fr, "avg_heart_rate"),
                        # bici (rulli/misuratore): watt, cadenza, velocità del giro
                        "max_hr": _get(fr, "max_heart_rate"),
                        "avg_power": _get(fr, "avg_power"),
                        "max_power": _get(fr, "max_power"),
                        "np": _get(fr, "normalized_power"),
                        "avg_cadence": _get(fr, "avg_cadence"),
                        "avg_speed": _get(fr, "enhanced_avg_speed", "avg_speed"),
                        "start": _get(fr, "start_time"),
                    })
                elif fr.name == "length":
                    lengths_raw.append({
                        "idx": _get(fr, "message_index"),
                        "type": str(_get(fr, "length_type") or ""),
                        "time_s": _get(fr, "total_timer_time") or _get(fr, "total_elapsed_time"),
                        "strokes": _get(fr, "total_strokes"),
                        "stroke": str(_get(fr, "swim_stroke") or "") or None,
                    })
    except (fitdecode.FitError, OSError, ValueError):
        return []

    len_by_idx = {l["idx"]: l for l in lengths_raw if l["idx"] is not None}
    out = []
    for lp in laps_raw:
        dist = lp["distance_m"] or 0
        tt = lp["time_s"] or 0
        if not dist and not lp["avg_power"]:   # lap di riposo/pausa (0 m, 0 W): salta
            continue
        swolf = None
        lap_lengths = []
        if lp["start_len"] is not None and lp["num_len"]:
            vals = []
            for k in range(int(lp["start_len"]), int(lp["start_len"]) + int(lp["num_len"])):
                l = len_by_idx.get(k)
                if not l or l["type"] != "active":
                    continue
                sw = (round(l["time_s"]) + int(l["strokes"])) \
                    if (l["time_s"] and l["strokes"] is not None) else None
                if sw is not None:
                    vals.append(sw)
                lap_lengths.append({
                    "time_s": round(l["time_s"], 1) if l["time_s"] else None,
                    "strokes": int(l["strokes"]) if l["strokes"] is not None else None,
                    "stroke": l.get("stroke"), "swolf": sw,
                })
            if vals:
                swolf = round(sum(vals) / len(vals))
        out.append({
            "i": len(out) + 1,
            "distance_m": round(dist),
            "time_s": round(tt, 1),
            "pace_100_s": round(tt / dist * 100) if dist else None,
            "strokes": int(lp["strokes"]) if lp["strokes"] is not None else None,
            "stroke": lp["stroke"],
            "avg_hr": round(lp["avg_hr"]) if lp["avg_hr"] else None,
            "swolf": swolf,
            "lengths": lap_lengths,
            "max_hr": round(lp["max_hr"]) if lp["max_hr"] else None,
            "avg_power": round(lp["avg_power"]) if lp["avg_power"] else None,
            "max_power": round(lp["max_power"]) if lp["max_power"] else None,
            "np": round(lp["np"]) if lp["np"] else None,
            "avg_cadence": round(lp["avg_cadence"]) if lp["avg_cadence"] else None,
            "speed_kmh": round(lp["avg_speed"] * 3.6, 1) if lp["avg_speed"] else None,
            # inizio del giro (UTC): serve a ricavare la FC del giro dal flusso
            "start": _utc_iso(lp["start"]),
        })
    return out


def _utc_iso(ts) -> Optional[str]:
    if not isinstance(ts, datetime):
        return None
    if ts.tzinfo:
        ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
    return ts.isoformat()


# Il sensore ottico in acqua arriva in ritardo: lo sforzo di una ripetuta breve
# si vede nei secondi DOPO la fine. Il "picco" guarda anche questa coda.
LAP_HR_TAIL_S = 20


def lap_hr(laps: list, streams: dict, start: datetime) -> list:
    """FC di ogni giro dal flusso (già "buono", es. Google per il nuoto):
    media nella finestra esatta del giro, picco nel giro + LAP_HR_TAIL_S, e per
    la pausa che segue la durata e la FC alla sua fine (quanto hai recuperato).
    `start` = inizio attività (UTC naive), a cui è riferito streams["t"]."""
    t, hr = streams.get("t") or [], streams.get("hr") or []
    if not t or not any(hr) or not laps or not all(l.get("start") for l in laps):
        return laps

    def window(a: float, b: float) -> list:
        return [h for ti, h in zip(t, hr) if h and a <= ti < b]

    out = []
    offs = [(datetime.fromisoformat(l["start"]) - start).total_seconds() for l in laps]
    for i, lp in enumerate(laps):
        a = offs[i]
        b = a + (lp.get("time_s") or 0)
        lp = dict(lp)
        inside = window(a, b)
        if inside:
            lp["avg_hr"] = round(sum(inside) / len(inside))
        tail = window(a, b + LAP_HR_TAIL_S)
        lp["peak_hr"] = max(tail) if tail else None
        nxt = offs[i + 1] if i + 1 < len(offs) else None
        if nxt is not None and nxt - b >= 5:
            lp["rest_s"] = round(nxt - b)
            end = window(nxt - 5, nxt)
            lp["rest_end_hr"] = round(sum(end) / len(end)) if end else None
        out.append(lp)
    return out


def parse_and_store(workout_id: int, path: str) -> None:
    """Parse the FIT and update the Workout row + WorkoutStream table."""
    session_data, streams = parse_fit(path)

    np_value = session_data.get("normalized_power")
    if np_value is None and any(p is not None for p in streams["power"]):
        np_value = compute_normalized_power(streams["power"], streams["t"])

    with Session(engine) as db:
        workout = db.get(Workout, workout_id)
        if workout is None:
            raise FitParseError(f"Workout {workout_id} not found in DB")

        # Refine summary with authoritative FIT session data (when present)
        def setif(attr, value, cast=float):
            if value is not None:
                try:
                    setattr(workout, attr, cast(value))
                except (TypeError, ValueError):
                    pass

        if session_data.get("sport"):
            workout.sport = session_data["sport"].replace("_", " ").title()
        if session_data.get("sub_sport"):
            workout.sub_sport = session_data["sub_sport"].replace("_", " ").title()
            # rulli/app virtuali: "Ciclismo indoor" (stessa famiglia bici)
            if google_health.is_indoor_bike(f"{workout.sport} {session_data['sub_sport']}"):
                workout.sport = google_health.INDOOR_BIKE_LABEL
        start = session_data.get("start_time")
        if isinstance(start, datetime):
            workout.start_date = start.astimezone(timezone.utc).replace(tzinfo=None) \
                if start.tzinfo else start
        setif("duration_s", session_data.get("total_elapsed_time"), int)
        setif("moving_s", session_data.get("total_timer_time"), int)
        setif("distance_m", session_data.get("total_distance"))
        setif("ascent_m", session_data.get("total_ascent"))
        setif("avg_speed_ms", session_data.get("avg_speed"))
        setif("max_speed_ms", session_data.get("max_speed"))
        setif("avg_hr", session_data.get("avg_heart_rate"))
        setif("max_hr", session_data.get("max_heart_rate"))
        setif("avg_power", session_data.get("avg_power"))
        setif("max_power", session_data.get("max_power"))
        setif("avg_cadence", session_data.get("avg_cadence"))
        setif("calories", session_data.get("total_calories"))
        setif("tss", session_data.get("training_stress_score"))
        setif("intensity_factor", session_data.get("intensity_factor"))
        if np_value is not None:
            workout.np_power = float(np_value)
        workout.has_fit = True
        workout.fit_path = path
        try:
            laps = parse_laps(path)
            workout.laps_json = json.dumps(laps) if laps else None
        except Exception:
            logger.warning("Lap parse failed for workout %s", workout_id)
        workout.updated_at = datetime.utcnow()
        db.add(workout)

        existing = db.get(WorkoutStream, workout_id)
        blob = pack_streams(streams)
        if existing:
            existing.data = blob
            existing.n_records = len(streams["t"])
            db.add(existing)
        else:
            db.add(WorkoutStream(workout_id=workout_id, data=blob,
                                 n_records=len(streams["t"])))
        db.commit()
    logger.info("Parsed FIT for workout %s: %s records, NP=%s",
                workout_id, len(streams["t"]), np_value)


# ---------------------------------------------------------------- ascent from DEM

def ascent_from_elevations(elevations: list[float], noise_m: float = ASCENT_NOISE_M) -> float:
    """Total ascent from a terrain elevation profile.

    Light smoothing (3-sample moving average), then positive gains accumulated
    with hysteresis: a climb only counts once it exceeds noise_m over the last
    reference point, so DEM noise on flat roads doesn't inflate the total.
    """
    if len(elevations) < 2:
        return 0.0
    smooth = [sum(elevations[max(0, i - 1):i + 2]) / len(elevations[max(0, i - 1):i + 2])
              for i in range(len(elevations))]
    ascent = 0.0
    ref = smooth[0]
    for e in smooth[1:]:
        if e >= ref + noise_m:
            ascent += e - ref
            ref = e
        elif e < ref:
            ref = e
    return round(ascent)


async def estimate_ascent_from_gps(latlng: list) -> Optional[float]:
    """Estimate total ascent by sampling the GPS track against a free DEM
    (OpenTopoData, SRTM 30m). Returns None when the route is too short or
    the elevation service is unavailable — callers just keep ascent as-is."""
    pts = [p for p in latlng or [] if p]
    if len(pts) < 10:
        return None
    step = max(len(pts) // ELEVATION_MAX_POINTS, 1)
    pts = pts[::step]

    elevations: list[float] = []
    async with httpx.AsyncClient(timeout=30) as client:
        for i in range(0, len(pts), 100):
            chunk = pts[i:i + 100]
            locations = "|".join(f"{lat},{lng}" for lat, lng in chunk)
            try:
                resp = await client.post(ELEVATION_API, json={"locations": locations})
            except httpx.HTTPError as e:
                logger.warning("Elevation API unreachable: %s", e)
                return None
            if resp.status_code != 200:
                logger.warning("Elevation API HTTP %s: %s", resp.status_code, resp.text[:200])
                return None
            batch = [r.get("elevation") for r in resp.json().get("results", [])]
            if any(e is None for e in batch):
                logger.warning("Elevation API returned gaps in the profile")
                return None
            elevations.extend(batch)
            if i + 100 < len(pts):
                await asyncio.sleep(1.1)  # public API: max 1 call/s
    return ascent_from_elevations(elevations)


async def enrich_ascent(workout_id: int) -> None:
    """Fill ascent_m from the DEM when the FIT had no altitude data.
    Best-effort: any failure leaves the workout untouched."""
    with Session(engine) as db:
        workout = db.get(Workout, workout_id)
    if workout is None or workout.ascent_m:
        return
    streams = load_streams(workout_id)
    if not streams or not streams.get("latlng"):
        return
    ascent = await estimate_ascent_from_gps(streams["latlng"])
    if ascent is None:
        return
    with Session(engine) as db:
        workout = db.get(Workout, workout_id)
        workout.ascent_m = float(ascent)
        workout.updated_at = datetime.utcnow()
        db.add(workout)
        db.commit()
    logger.info("Estimated ascent for workout %s from DEM: %sm", workout_id, ascent)


# ---------------------------------------------------------------- chart/AI helpers

def downsample(streams: dict, max_points: int = 500) -> dict:
    """Reduce streams to ~max_points by bucket-averaging (charts stay light)."""
    n = len(streams["t"])
    if n <= max_points:
        return streams
    step = n / max_points

    def avg_bucket(arr, i0, i1):
        vals = [v for v in arr[i0:i1] if v is not None]
        return round(sum(vals) / len(vals), 1) if vals else None

    out = {"t": [], "power": [], "hr": [], "cadence": [], "speed": [], "alt": [],
           "latlng": None}
    for b in range(max_points):
        i0, i1 = int(b * step), max(int((b + 1) * step), int(b * step) + 1)
        out["t"].append(streams["t"][min(i0, n - 1)])
        for key in ("power", "hr", "cadence", "speed", "alt"):
            out[key].append(avg_bucket(streams[key], i0, i1))
    if streams.get("latlng"):
        # Route map only needs the shape: take every k-th valid point
        pts = [p for p in streams["latlng"] if p]
        k = max(len(pts) // 1000, 1)
        out["latlng"] = pts[::k]
    return out


def ai_stats(streams: dict) -> dict:
    """Compact, aggregated view of the streams for the AI prompt (never the
    raw arrays — a 3h ride would be tens of thousands of samples).

    Produces per-decile averages and cardiac-drift indicators.
    """
    n = len(streams["t"])
    if n == 0:
        return {}

    def clean(key):
        return [(t, v) for t, v in zip(streams["t"], streams[key]) if v is not None]

    out: dict = {"n_records": n, "duration_s": streams["t"][-1] if streams["t"] else 0}

    for key, label in (("power", "potenza_w"), ("hr", "fc_bpm"),
                       ("cadence", "cadenza"), ("speed", "velocita_ms")):
        data = clean(key)
        if not data:
            continue
        vals = [v for _, v in data]
        deciles = []
        step = max(len(vals) // 10, 1)
        for i in range(0, len(vals), step):
            chunk = vals[i:i + step]
            deciles.append(round(sum(chunk) / len(chunk), 1))
        out[label] = {
            "media": round(sum(vals) / len(vals), 1),
            "max": round(max(vals), 1),
            "per_decimi_di_sessione": deciles[:10],
        }

    # Cardiac drift: HR/power ratio first half vs second half (aerobic decoupling).
    # A ratio increase > ~5% suggests fatigue/dehydration/heat stress.
    hr_data = clean("hr")
    pw_data = clean("power")
    if len(hr_data) > 60 and len(pw_data) > 60:
        half_t = streams["t"][-1] / 2

        def ratio(data_hr, data_pw, first: bool):
            hrs = [v for t, v in data_hr if (t < half_t) == first]
            pws = [v for t, v in data_pw if (t < half_t) == first and v > 0]
            if not hrs or not pws:
                return None
            return (sum(hrs) / len(hrs)) / (sum(pws) / len(pws))

        r1, r2 = ratio(hr_data, pw_data, True), ratio(hr_data, pw_data, False)
        # la deriva ha senso solo a sforzo costante: in una seduta a intervalli la
        # prima metà contiene il riscaldamento e la seconda i blocchi (VI = NP/media)
        pws = [v for _, v in pw_data]
        np_ = compute_normalized_power(pws, [t for t, _ in pw_data])
        avg = sum(pws) / len(pws) if pws else 0
        vi = round(np_ / avg, 2) if np_ and avg else None
        if vi:
            out["indice_variabilita"] = vi
        if r1 and r2 and (vi is None or vi <= STEADY_VI):
            out["drift_cardiaco_pct"] = round((r2 - r1) / r1 * 100, 1)
        elif r1 and r2:
            out["drift_cardiaco"] = (f"non applicabile: seduta a intervalli (VI {vi} > {STEADY_VI}), "
                                     "il confronto prima/seconda metà non misura la deriva")

    return out


STEADY_VI = 1.05      # oltre, la potenza è "a blocchi" e la deriva cardiaca non si legge


BLOCK_MIN_S = 300        # un blocco sotto i 5′ è troppo corto per leggere la deriva
HR_SETTLE_S = 120        # i primi 2′ di un blocco la FC sta ancora salendo: esclusi
STEADY_BLOCK_W = 0.05    # le due metà del blocco devono avere watt entro ±5%
FINAL_CUT_STEP_S = 30    # rilancio finale: si accorcia la finestra a passi di 30″
FINAL_CUT_MAX = 0.25     # ...fino a un quarto del blocco al massimo


def block_drift(laps: list, streams: dict, start: datetime, min_power: float = 0) -> dict:
    """Deriva cardiaca DENTRO ogni blocco di lavoro (giri ≥ 5′ con watt medi ≥
    min_power): rapporto FC/W della prima metà contro la seconda, dopo i primi 2′.
    È il disaccoppiamento che ha senso nelle sedute a intervalli.
    Se le due metà non hanno watt costanti per un rilancio finale (es. lo sprint
    negli ultimi minuti di un test da 20′), la finestra si accorcia dalla fine, a
    passi di 30″ e al massimo di un quarto del blocco, finché torna costante: la
    coda in volata non è deriva. Un test in progressione resta escluso.
    -> {i: {"deriva_pct", "fc_inizio", "fc_fine", "w_inizio", "w_fine", "esclusi_finali_s"}}."""
    t, pw, hr = streams.get("t") or [], streams.get("power") or [], streams.get("hr") or []
    out = {}
    for lp in laps:
        if not lp.get("start") or (lp.get("time_s") or 0) < BLOCK_MIN_S \
                or (lp.get("avg_power") or 0) < min_power:
            continue
        a0 = (datetime.fromisoformat(lp["start"]) - start).total_seconds()
        a, b_full = a0 + HR_SETTLE_S, a0 + lp["time_s"]
        pts = [(ti, h, p) for ti, h, p in zip(t, hr, pw) if h and p and a <= ti < b_full]
        max_cut = min(lp["time_s"] * FINAL_CUT_MAX, b_full - a - (BLOCK_MIN_S - HR_SETTLE_S))
        cut = 0
        while cut <= max_cut:
            b = b_full - cut
            mid = (a + b) / 2
            h1 = [(h, p) for ti, h, p in pts if ti < mid]
            h2 = [(h, p) for ti, h, p in pts if mid <= ti < b]
            if len(h1) < 20 or len(h2) < 20:
                break
            f1, f2 = (sum(h for h, _ in h1) / len(h1), sum(h for h, _ in h2) / len(h2))
            w1, w2 = (sum(p for _, p in h1) / len(h1), sum(p for _, p in h2) / len(h2))
            # col taglio la tolleranza si stringe: la volata deve uscire tutta, non
            # solo quanto basta a rientrare nel ±5% (la FC in ritardo darebbe deriva < 0)
            if abs(w2 / w1 - 1) <= (STEADY_BLOCK_W if cut == 0 else STEADY_BLOCK_W / 2):
                out[lp.get("i")] = {"deriva_pct": round(((f2 / w2) / (f1 / w1) - 1) * 100, 1),
                                    "fc_inizio": round(f1), "fc_fine": round(f2),
                                    "w_inizio": round(w1), "w_fine": round(w2),
                                    "esclusi_finali_s": int(cut)}
                break
            if w2 < w1:
                break                # watt in calo: tagliare la fine non aiuta
            cut += FINAL_CUT_STEP_S  # watt non costanti: prova senza la coda finale
    return out


def lap_peak_power(laps: list, streams: dict, start: datetime, skip_s: float = 10) -> dict:
    """Picco di potenza di ogni giro ignorando i primi `skip_s` secondi: lì c'è
    ancora la coda del blocco precedente (cambio giro / ERG che scende), non un
    rilancio. -> {i: watt}."""
    t, pw = streams.get("t") or [], streams.get("power") or []
    out = {}
    for lp in laps:
        if not lp.get("start"):
            continue
        a = (datetime.fromisoformat(lp["start"]) - start).total_seconds() + skip_s
        b = a - skip_s + (lp.get("time_s") or 0)
        vals = [p for ti, p in zip(t, pw) if p and a <= ti < b]
        if vals:
            out[lp.get("i")] = round(max(vals))
    return out


# 7 zone di potenza (Coggan) in % dell'FTP: limite inferiore, nome, colore
POWER_ZONES = [
    (0.00, "Z1 · Recupero attivo", "#8a97a9"),
    (0.56, "Z2 · Fondo", "#4c8dff"),
    (0.76, "Z3 · Medio", "#2a9d8f"),
    (0.91, "Z4 · Soglia", "#f59e0b"),
    (1.06, "Z5 · VO₂max", "#fb7185"),
    (1.21, "Z6 · Anaerobico", "#d62828"),
    (1.51, "Z7 · Neuromuscolare", "#9b2c8f"),
]


def power_zone_distribution(streams: dict, ftp: float) -> list[dict]:
    """Tempo in ciascuna zona di potenza (% FTP), come hr_zone_distribution.
    Lo zero (ruota libera) conta in Z1. Vuoto senza potenza misurata o FTP."""
    t = streams.get("t") or []
    pw = streams.get("power") or []
    if len(t) < 3 or len(pw) < len(t) or not ftp or not any(p for p in pw):
        return []
    lowers = [z[0] for z in POWER_ZONES]
    secs = [0.0] * len(POWER_ZONES)
    gaps = [t[i + 1] - t[i] for i in range(len(t) - 1)]
    median_gap = sorted(gaps)[len(gaps) // 2] if gaps else 1.0
    for i, p in enumerate(pw):
        frac = (p or 0) / ftp
        z = max(j for j, lo in enumerate(lowers) if frac >= lo)
        dur = gaps[i] if i < len(gaps) else median_gap
        if 0 < dur <= median_gap * 10:
            secs[z] += dur
    total = sum(secs)
    if total <= 0:
        return []
    out = []
    for j, (lo, label, color) in enumerate(POWER_ZONES):
        hi = lowers[j + 1] if j + 1 < len(lowers) else None
        out.append({"label": label, "color": color,
                    "lo_w": round(lo * ftp), "hi_w": round(hi * ftp) - 1 if hi else None,
                    "seconds": int(secs[j]), "pct": round(secs[j] / total * 100)})
    return out


# 5 heart-rate zones by % of heart-rate reserve (Karvonen), with Italian labels
HR_ZONES = [
    (0.00, "Z1 · Recupero", "#4c8dff"),
    (0.60, "Z2 · Fondo", "#2a9d8f"),
    (0.70, "Z3 · Medio", "#f59e0b"),
    (0.80, "Z4 · Soglia", "#fb7185"),
    (0.90, "Z5 · Massimale", "#d62828"),
]


def hr_zone_distribution(streams: dict, rest_hr: float, max_hr: float) -> list[dict]:
    """Time spent in each HR zone (by %HRR), as seconds + percentage. Each sample
    is weighted by its duration (gap to the next). Empty if no usable HR/anchors."""
    t = streams.get("t") or []
    hr = streams.get("hr") or []
    hrr = max_hr - rest_hr
    if len(t) < 3 or len(hr) < len(t) or hrr <= 0:
        return []
    lowers = [z[0] for z in HR_ZONES]
    secs = [0.0] * len(HR_ZONES)
    gaps = [t[i + 1] - t[i] for i in range(len(t) - 1)]
    median_gap = sorted(gaps)[len(gaps) // 2] if gaps else 1.0
    for i, h in enumerate(hr):
        if not h:
            continue
        frac = (h - rest_hr) / hrr
        z = 0
        for j, lo in enumerate(lowers):
            if frac >= lo:
                z = j
        dur = gaps[i] if i < len(gaps) else median_gap
        if 0 < dur <= median_gap * 10:    # ignore pauses/gaps that would skew the time
            secs[z] += dur
    total = sum(secs)
    if total <= 0:
        return []
    out = []
    for j, (lo, label, color) in enumerate(HR_ZONES):
        hi = lowers[j + 1] if j + 1 < len(lowers) else 1.0
        out.append({
            "label": label, "color": color,
            "lo_bpm": round(rest_hr + lo * hrr),
            "hi_bpm": round(rest_hr + hi * hrr) if j + 1 < len(HR_ZONES) else round(max_hr),
            "seconds": int(secs[j]),
            "pct": round(secs[j] / total * 100),
        })
    return out


def load_streams(workout_id: int) -> Optional[dict]:
    with Session(engine) as db:
        row = db.get(WorkoutStream, workout_id)
    return unpack_streams(row.data) if row else None
