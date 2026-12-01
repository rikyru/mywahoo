"""«Il tuo anno» (stile Wrapped): numeri e highlights di un anno solare.

Solo calcoli: i dati arrivano da main.py (attività, salite, pesate, prove a nuoto,
serie FTP, sedute del programma). Regole sui dati:
- le «attività» di solo riposo (sedute del piano segnate fatte) non contano;
- le uscite in bici con una potenza stimata fuori scala rispetto alla FTP reale
  (e-bike, quote GPS sbagliate) contano per km e ore ma non per i record;
- gli sport sono raggruppati per famiglia (Cycling/Ciclismo, Swimming/Nuoto…).
"""
from __future__ import annotations

import json
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from . import google_health

EVEREST_M = 8849
# un'uscita con un 20' stimato oltre questo multiplo del miglior 20' MISURATO
# dell'anno non è credibile per l'atleta (e-bike, quote del GPS sbagliate)
IMPLAUSIBLE_X = 1.25
MONTHS = ["Gen", "Feb", "Mar", "Apr", "Mag", "Giu", "Lug", "Ago", "Set", "Ott", "Nov", "Dic"]
MONTHS_LONG = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio",
               "agosto", "settembre", "ottobre", "novembre", "dicembre"]
WEEKDAYS = ["lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"]


def _tz():
    try:
        from zoneinfo import ZoneInfo
        from .config import settings
        return ZoneInfo(settings.timezone)
    except Exception:
        return None


def local_dt(w) -> datetime:
    """Ora locale di inizio: le attività importate sono in UTC, le manuali no."""
    dt = w.start_date
    tz = _tz()
    if tz is None or getattr(w, "manual", False):
        return dt
    return dt.replace(tzinfo=timezone.utc).astimezone(tz).replace(tzinfo=None)


def family(w) -> str:
    """bike | bike_indoor | swim | swim_ow | run | walk | strength | rest | other"""
    label = f"{w.sport or ''} {w.sub_sport or ''}"
    s = label.lower()
    if any(k in s for k in ("riposo", "rest day")) or (w.name or "").lower().startswith("riposo"):
        return "rest"
    fam = google_health._sport_family(label)
    if fam == "bike":
        return "bike_indoor" if (google_health.is_indoor_bike(label) or "virtual" in s) else "bike"
    if fam == "swim":
        return "swim_ow" if ("open" in s or "acque libere" in s) else "swim"
    if fam == "walk" and is_hike(w):
        return "hike"
    return fam or "other"


# una camminata con questo dislivello (e pendenza media) è un'escursione anche se
# l'orologio l'ha registrata come «Walking»
HIKE_MIN_ASCENT_M = 100
HIKE_MIN_M_PER_KM = 15


def is_hike(w) -> bool:
    s = f"{w.sport or ''} {w.sub_sport or ''} {w.name or ''}".lower()
    if any(k in s for k in ("hik", "escurs", "trek", "mountaineer")):
        return True
    km = (w.distance_m or 0) / 1000
    asc = w.ascent_m or 0
    return asc >= HIKE_MIN_ASCENT_M and km > 0 and asc / km >= HIKE_MIN_M_PER_KM


def _hours(w) -> float:
    return (w.moving_s or w.duration_s or 0) / 3600


def _wref(w) -> dict:
    d = local_dt(w)
    return {"id": w.id, "name": w.name or "", "date": d.date().isoformat(),
            "day": f"{d.day} {MONTHS_LONG[d.month - 1]}"}


def year_workouts(workouts: list, year: int) -> list:
    out = []
    for w in workouts:
        if local_dt(w).year != year or family(w) == "rest":
            continue
        if not (w.moving_s or w.duration_s or w.distance_m):
            continue                      # segnaposto vuoti
        out.append(w)
    return sorted(out, key=lambda w: w.start_date)


def implausible_ids(ws: list) -> set:
    """Uscite in bici il cui 20' STIMATO è fuori scala rispetto al miglior 20'
    misurato (rulli/misuratore) dell'anno."""
    ebikes = {w.id for w in ws if family(w) == "bike" and google_health.is_ebike(w.sub_sport)}
    real = [w.best20_w for w in ws if w.best20_w and w.avg_power
            and family(w) in ("bike", "bike_indoor")]
    if not real:
        return ebikes
    ref = max(real)
    return ebikes | {w.id for w in ws if family(w) == "bike" and not w.avg_power
                     and w.best20_w and w.best20_w > ref * IMPLAUSIBLE_X}


def _streaks(days: set[date]) -> int:
    best = cur = 0
    prev = None
    for d in sorted(days):
        cur = cur + 1 if prev and (d - prev).days == 1 else 1
        best, prev = max(best, cur), d
    return best


def _week_streak(weeks: set[tuple]) -> int:
    best = cur = 0
    prev = None
    for y, wk in sorted(weeks):
        monday = date.fromisocalendar(y, wk, 1)
        cur = cur + 1 if prev and (monday - prev).days == 7 else 1
        best, prev = max(best, cur), monday
    return best


def _totals(ws: list) -> dict:
    return {"n": len(ws), "hours": round(sum(_hours(w) for w in ws), 1),
            "km": round(sum(w.distance_m or 0 for w in ws) / 1000),
            "ascent_m": round(sum(w.ascent_m or 0 for w in ws))}


def compute(year: int, workouts: list, climbs: list, weighins: list[dict],
            swim_events: list[dict], ftp_series: list[dict], plan_sessions: list,
            today: date | None = None) -> dict:
    today = today or date.today()
    ws = year_workouts(workouts, year)
    prev = year_workouts(workouts, year - 1)
    bad = implausible_ids(ws)
    out: dict = {"year": year, "generated": today.isoformat(),
                 "partial": today.year == year, "totals": _totals(ws),
                 "prev": _totals(prev) if prev else None}
    if not ws:
        return out

    # ---- mesi
    months = [0.0] * 12
    for w in ws:
        months[local_dt(w).month - 1] += _hours(w)
    peak = max(range(12), key=lambda i: months[i])
    out["months"] = [{"m": MONTHS[i], "h": round(h, 1)} for i, h in enumerate(months)]
    out["peak_month"] = {"name": MONTHS_LONG[peak], "h": round(months[peak], 1),
                         "n": sum(1 for w in ws if local_dt(w).month == peak + 1)}
    first_half = sum(months[:6])
    second_half = sum(months[6:])
    out["growth"] = round(second_half / first_half, 1) if first_half >= 1 else None

    # ---- sport per ore
    fam_names = {"bike": "Bici", "bike_indoor": "Rulli", "swim": "Piscina",
                 "swim_ow": "Acque libere", "run": "Corsa", "walk": "Camminate",
                 "hike": "Escursioni",
                 "strength": "Corpo libero", "other": "Altro"}
    by_fam: dict = {}
    fam_names.update({"bike": "Bici", "swim": "Nuoto"})     # rulli e acque libere nel loro sport
    for w in ws:
        f = {"bike_indoor": "bike", "swim_ow": "swim"}.get(family(w), family(w))
        e = by_fam.setdefault(f, {"key": f, "label": fam_names.get(f, f), "n": 0,
                                  "hours": 0.0, "km": 0.0})
        e["n"] += 1
        e["hours"] += _hours(w)
        e["km"] += (w.distance_m or 0) / 1000
    sports = sorted(by_fam.values(), key=lambda e: -e["hours"])
    for e in sports:
        e["hours"], e["km"] = round(e["hours"], 1), round(e["km"], 1)
    out["sports"] = sports

    # ---- bici
    bikes = [w for w in ws if family(w) == "bike"]
    indoor = [w for w in ws if family(w) == "bike_indoor"]
    if bikes or indoor:
        allb = bikes + indoor
        longest = max(bikes or allb, key=lambda w: w.distance_m or 0)
        climbiest = max(bikes or allb, key=lambda w: w.ascent_m or 0)
        ok = [w for w in bikes if w.id not in bad and (w.max_speed_ms or 0) * 3.6 < 90]
        fastest = max(ok, key=lambda w: w.max_speed_ms or 0) if ok else None
        asc = sum(w.ascent_m or 0 for w in bikes)
        out["bike"] = {
            "n": len(bikes), "n_indoor": len(indoor),
            "km": round(sum(w.distance_m or 0 for w in bikes) / 1000),
            "km_indoor": round(sum(w.distance_m or 0 for w in indoor) / 1000),
            "hours": round(sum(_hours(w) for w in allb), 1),
            "ascent_m": round(asc), "everest": round(asc / EVEREST_M, 2),
            "longest": {**_wref(longest), "km": round(longest.distance_m / 1000, 1),
                        "ascent_m": round(longest.ascent_m or 0),
                        "hours": round(_hours(longest), 1)},
            "climbiest": {**_wref(climbiest), "ascent_m": round(climbiest.ascent_m or 0),
                          "km": round((climbiest.distance_m or 0) / 1000, 1)},
            "max_speed_kmh": round(fastest.max_speed_ms * 3.6, 1) if fastest else None,
            "max_speed_ride": _wref(fastest) if fastest else None,
            "excluded": [{**_wref(w), "ebike": google_health.is_ebike(w.sub_sport)}
                         for w in bikes if w.id in bad],
            "n_ebike": sum(1 for w in bikes if google_health.is_ebike(w.sub_sport)),
        }

    # ---- salite (solo uscite credibili)
    ids = {w.id for w in bikes}
    byid = {w.id: w for w in bikes}
    cs = [c for c in climbs if c.workout_id in ids and c.workout_id not in bad
          and c.kind == "climb"]
    if cs:
        unique = {(round(c.start_lat, 3), round(c.start_lng, 3),
                   round(c.top_lat, 3), round(c.top_lng, 3)) for c in cs}
        big = max(cs, key=lambda c: c.gain_m)
        vam_ok = [c for c in cs if c.gain_m >= 50]
        fast = max(vam_ok, key=lambda c: c.vam) if vam_ok else None

        def cref(c):
            return {**_wref(byid[c.workout_id]), "gain_m": round(c.gain_m),
                    "length_km": round(c.length_m / 1000, 1), "grade": round(c.avg_grade, 1),
                    "vam": c.vam, "minutes": round(c.time_s / 60),
                    "path": json.loads(c.path_json or "[]")}
        out["climbs"] = {"n": len(cs), "unique": len(unique),
                         "gain_m": round(sum(c.gain_m for c in cs)),
                         "biggest": cref(big), "fastest": cref(fast) if fast else None}

    # ---- motore: solo potenza misurata
    real = [w for w in ws if family(w) in ("bike", "bike_indoor") and w.avg_power]
    ftp_pts = [p for p in ftp_series if p["date"][:4] == str(year)]
    if real or ftp_pts:
        b20 = max(real, key=lambda w: w.best20_w or 0) if real else None
        pk = max(real, key=lambda w: w.max_power or 0) if real else None
        real_pts = [p for p in ftp_pts if p.get("real")]
        pts = real_pts or ftp_pts
        out["engine"] = {
            "best20_w": round(b20.best20_w) if b20 and b20.best20_w else None,
            "best20_ride": _wref(b20) if b20 and b20.best20_w else None,
            "peak_w": round(pk.max_power) if pk and pk.max_power else None,
            "peak_ride": _wref(pk) if pk and pk.max_power else None,
            "ftp_first": pts[0]["ftp"] if pts else None,
            "ftp_last": pts[-1]["ftp"] if pts else None,
            "ftp_source": "misurata" if real_pts else "stimata dal GPS",
            "n_power_rides": len(real),
        }

    # ---- nuoto
    swims = [w for w in ws if family(w) in ("swim", "swim_ow")]
    if swims:
        ow = [w for w in swims if family(w) == "swim_ow"]
        longest = max(swims, key=lambda w: w.distance_m or 0)
        pbs = []
        for e in swim_events:
            if not str(e.get("best_date", "")).startswith(str(year)):
                continue
            yr = [p for p in e["series"] if p["date"].startswith(str(year))]
            first = yr[0]["s"] if yr else None
            pbs.append({"label": e["label"], "best": e["best"], "date": e["best_date"],
                        "n": len(yr), "gain_s": round(first - e["best_s"], 1)
                        if first and first > e["best_s"] else None})
        pbs.sort(key=lambda p: -(p["gain_s"] or 0))
        out["swim"] = {"n": len(swims), "n_ow": len(ow),
                       "km": round(sum(w.distance_m or 0 for w in swims) / 1000, 1),
                       "km_ow": round(sum(w.distance_m or 0 for w in ow) / 1000, 1),
                       "hours": round(sum(_hours(w) for w in swims), 1),
                       "longest": {**_wref(longest), "km": round(longest.distance_m / 1000, 2)},
                       "pbs": pbs[:4]}

    # ---- a piedi e corpo libero
    walks = [w for w in ws if family(w) in ("walk", "run")]
    if walks:
        out["walk"] = {"n": len(walks), "km": round(sum(w.distance_m or 0 for w in walks) / 1000),
                       "ascent_m": round(sum(w.ascent_m or 0 for w in walks)),
                       "hours": round(sum(_hours(w) for w in walks), 1)}
    hikes = [w for w in ws if family(w) == "hike"]
    if hikes:
        top = max(hikes, key=lambda w: w.ascent_m or 0)
        out["hike"] = {"n": len(hikes), "km": round(sum(w.distance_m or 0 for w in hikes) / 1000, 1),
                       "ascent_m": round(sum(w.ascent_m or 0 for w in hikes)),
                       "hours": round(sum(_hours(w) for w in hikes), 1),
                       "top": {**_wref(top), "km": round((top.distance_m or 0) / 1000, 1),
                               "ascent_m": round(top.ascent_m or 0),
                               "hours": round(_hours(top), 1)}}
    strength = [w for w in ws if family(w) == "strength"]
    if strength:
        out["strength"] = {"n": len(strength), "hours": round(sum(_hours(w) for w in strength), 1)}

    # ---- costanza
    days = {local_dt(w).date() for w in ws}
    weeks = {local_dt(w).isocalendar()[:2] for w in ws}
    last = min(today, date(year, 12, 31))
    weeks_elapsed = max(1, (last - date(year, 1, 1)).days // 7 + 1)
    wd = Counter(local_dt(w).weekday() for w in ws)
    imported = [w for w in ws if not w.manual]          # l'ora delle manuali è fittizia
    slots = Counter(("mattina" if local_dt(w).hour < 12 else
                     "pomeriggio" if local_dt(w).hour < 18 else "sera") for w in imported)
    dawn = [w for w in imported if 4 <= local_dt(w).hour < 12]   # 00:50 è sera tardi, non alba
    early = min(dawn, key=lambda w: (local_dt(w).hour, local_dt(w).minute)) if dawn else None
    busiest = max(days, key=lambda d: sum(_hours(w) for w in ws if local_dt(w).date() == d))
    out["habits"] = {
        "active_days": len(days), "active_weeks": len(weeks), "weeks_elapsed": weeks_elapsed,
        "day_streak": _streaks(days), "week_streak": _week_streak(weeks),
        "fav_weekday": WEEKDAYS[wd.most_common(1)[0][0]],
        "fav_slot": slots.most_common(1)[0][0] if slots else None,
        "earliest": ({**_wref(early), "time": local_dt(early).strftime("%H:%M")}
                     if early else None),
        "busiest_day": {"date": busiest.isoformat(),
                        "day": f"{busiest.day} {MONTHS_LONG[busiest.month - 1]}",
                        "hours": round(sum(_hours(w) for w in ws
                                           if local_dt(w).date() == busiest), 1),
                        "n": sum(1 for w in ws if local_dt(w).date() == busiest)},
    }
    planned = [s for s in plan_sessions if s.kind == "planned" and s.date
               and s.date.year == year and s.date.date() < today]
    if planned:
        out["habits"]["program"] = {"done": sum(1 for s in planned if s.done),
                                    "total": len(planned)}

    # ---- corpo
    wi = [d for d in weighins if d["date"].year == year and d.get("weight_kg")]
    if len(wi) >= 2:
        a, b = wi[0], wi[-1]
        out["body"] = {"n": len(wi), "from": a["date"].isoformat(), "to": b["date"].isoformat(),
                       "weight_from": round(a["weight_kg"], 1), "weight_to": round(b["weight_kg"], 1),
                       "weight_delta": round(b["weight_kg"] - a["weight_kg"], 1),
                       "fat_from": round(a["body_fat"], 1) if a.get("body_fat") else None,
                       "fat_to": round(b["body_fat"], 1) if b.get("body_fat") else None}
    return out


def add_google(stats: dict, ov: dict | None) -> dict:
    """Passi e sonno da Google (solo la parte dell'anno che Google restituisce)."""
    if not ov:
        return stats
    g: dict = {}
    steps = (ov.get("metrics", {}).get("steps") or {}).get("series") or []
    if steps:
        tot = sum(p["value"] or 0 for p in steps)
        g["steps"] = {"total": int(tot), "avg": int(tot / len(steps)),
                      "from": steps[0]["date"], "days": len(steps),
                      "best": max(steps, key=lambda p: p["value"] or 0)}
    nights = ov.get("sleep") or []
    if nights:
        mins = [n["asleep_min"] for n in nights if n.get("asleep_min")]
        if mins:
            g["sleep"] = {"avg_h": round(sum(mins) / len(mins) / 60, 1), "nights": len(mins),
                          "from": nights[0]["date"] if nights[0]["date"] < nights[-1]["date"]
                          else nights[-1]["date"]}
    # peso: la bilancia c'è solo da ottobre, Google (Pixel/app) va più indietro
    gw = (ov.get("body", {}).get("weight") or {}).get("series") or []
    body = stats.get("body")
    if gw and (not body or gw[0]["date"] < body["from"]):
        first = gw[0]
        last_w = body["weight_to"] if body else gw[-1]["value"]
        stats["body"] = {**(body or {"n": len(gw), "to": gw[-1]["date"], "weight_to": last_w,
                                     "fat_from": None, "fat_to": None}),
                         "fat_since": body["from"] if body else None,   # la massa grassa è della bilancia
                         "from": first["date"], "weight_from": round(first["value"], 1),
                         "weight_delta": round(last_w - first["value"], 1),
                         "from_source": "Google"}
    if g:
        stats["google"] = g
    return stats


def ai_payload(stats: dict) -> dict:
    """Versione compatta per scrivere titolo e highlights (niente tracciati)."""
    s = json.loads(json.dumps(stats))
    for k in ("biggest", "fastest"):
        if (s.get("climbs") or {}).get(k):
            s["climbs"][k].pop("path", None)
    s.pop("months", None)
    s["ore_per_mese"] = {m["m"]: m["h"] for m in stats.get("months", [])}
    return s
