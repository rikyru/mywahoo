from datetime import date, datetime, timedelta

from app import wrapped
from app.db import ClimbEffort, PlanSession, Workout

_id = iter(range(1, 10_000))


def _w(day, sport, km=0.0, h=1.0, asc=0.0, manual=False, name="", **kw):
    return Workout(id=next(_id), name=name, sport=sport, start_date=datetime(2026, *day, 7, 0),
                   moving_s=int(h * 3600), duration_s=int(h * 3600), distance_m=km * 1000,
                   ascent_m=asc, manual=manual, **kw)


def _stats(ws, climbs=(), plan=()):
    return wrapped.compute(2026, ws, list(climbs), [], [], [], list(plan), date(2026, 12, 1))


def test_rest_days_and_empty_entries_are_not_activities():
    ws = [_w((3, 2), "Cycling", 30), _w((3, 3), "Riposo", 2.0, h=0, manual=True),
          _w((3, 4), "Corpo libero", h=0.5, manual=True), _w((3, 5), "Walking", h=0, km=0)]
    s = _stats(ws)
    assert s["totals"]["n"] == 2                 # bici + corpo libero
    assert s["totals"]["km"] == 30               # i 2 km del «riposo» non contano


def test_sport_families_merge_labels():
    ws = [_w((4, 1), "Cycling", 20), _w((4, 2), "Ciclismo", 10), _w((4, 3), "Swimming", 1.5),
          _w((4, 4), "Nuoto", 1.0), _w((4, 5), "Swimming (open water)", 0.8),
          _w((4, 6), "Ciclismo indoor", 25, avg_power=150, best20_w=160)]
    fams = {e["key"]: e["n"] for e in _stats(ws)["sports"]}
    assert fams == {"bike": 3, "swim": 3}                     # rulli e acque libere nel loro sport


def test_implausible_ride_counts_for_km_but_not_for_records():
    real = _w((10, 31), "Ciclismo indoor", 30, avg_power=117, best20_w=167, max_power=327)
    ebike = _w((8, 10), "Cycling", 17, asc=502, best20_w=267, max_speed_ms=15)
    normal = _w((10, 3), "Cycling", 40, asc=300, best20_w=150, max_speed_ms=13.8)
    climbs = [ClimbEffort(workout_id=ebike.id, date=ebike.start_date, gain_m=289, length_m=3425,
                          avg_grade=8.4, time_s=1132, vam=919, start_lat=45.0, start_lng=7.0,
                          top_lat=45.02, top_lng=7.01),
              ClimbEffort(workout_id=normal.id, date=normal.start_date, gain_m=103, length_m=1650,
                          avg_grade=6.2, time_s=596, vam=621, start_lat=45.1, start_lng=7.1,
                          top_lat=45.11, top_lng=7.11)]
    s = _stats([real, ebike, normal], climbs)
    assert s["bike"]["km"] == 57                              # i km dell'e-bike restano
    assert [x["date"] for x in s["bike"]["excluded"]] == ["2026-08-10"]
    assert s["climbs"]["n"] == 1 and s["climbs"]["biggest"]["gain_m"] == 103
    assert s["bike"]["max_speed_kmh"] == round(13.8 * 3.6, 1)
    assert s["engine"]["best20_w"] == 167                     # solo potenza misurata


def test_habits_streaks_and_program():
    start = date(2026, 1, 5)                                  # lunedì
    ws = [_w(((start + timedelta(weeks=k)).month, (start + timedelta(weeks=k)).day), "Walking", 3)
          for k in range(5)]
    ws += [_w((6, 1), "Walking", 3), _w((6, 2), "Walking", 3), _w((6, 3), "Walking", 3)]
    plan = [PlanSession(plan_id=1, kind="planned", date=datetime(2026, 11, d), done=d != 3)
            for d in (2, 3, 4)] + [PlanSession(plan_id=1, kind="planned", date=datetime(2026, 12, 20))]
    h = _stats(ws, plan=plan)["habits"]
    assert h["week_streak"] == 5
    assert h["day_streak"] == 3
    assert h["program"] == {"done": 2, "total": 3}            # la seduta futura non conta


def test_empty_year():
    s = _stats([_w((5, 1), "Cycling", 10)])
    assert wrapped.compute(2025, [], [], [], [], [], [], date(2026, 12, 1))["totals"]["n"] == 0
    assert s["prev"] is None


def test_ebike_counts_for_km_but_not_for_records():
    from app import google_health
    assert google_health.is_ebike("E-Bike") and google_health.is_ebike("E Bike Fitness")
    assert not google_health.is_ebike("Road")
    eb = _w((8, 10), "Cycling", 17, asc=502, sub_sport="E-Bike", max_speed_ms=15)
    normal = _w((10, 3), "Cycling", 40, asc=300, best20_w=150, max_speed_ms=13.8)
    climb = ClimbEffort(workout_id=eb.id, date=eb.start_date, gain_m=289, length_m=3425,
                        avg_grade=8.4, time_s=1132, vam=919, start_lat=45.0, start_lng=7.0,
                        top_lat=45.02, top_lng=7.01)
    s = _stats([eb, normal], [climb])
    assert s["bike"]["km"] == 57 and s["bike"]["n_ebike"] == 1
    assert s["bike"]["excluded"][0]["ebike"] is True
    assert "climbs" not in s                                   # l'unica salita era in e-bike
    assert s["bike"]["max_speed_kmh"] == round(13.8 * 3.6, 1)


def test_wahoo_open_water_type_without_fit_is_a_plain_swim():
    from app import wahoo
    pool = _w((3, 18), wahoo.WORKOUT_TYPES[26], 1.7, h=1.6)          # corso, niente FIT
    ow = _w((8, 14), "Swimming", 0.74, h=0.2, sub_sport="Open Water")  # col FIT: GPS vero
    assert wrapped.family(pool) == "swim" and wrapped.family(ow) == "swim_ow"


def test_hikes_are_split_from_walks():
    hike = _w((7, 12), "Hiking", 12.3, h=4.4, asc=680)
    mountain_walk = _w((8, 9), "Walking", 6.9, h=1.7, asc=128)     # registrata come camminata
    flat = _w((10, 25), "Camminata", 5.6, h=1.2, asc=18)
    long_flat = _w((7, 26), "Walking", 30, h=6, asc=150)          # 5 m/km: resta camminata
    s = _stats([hike, mountain_walk, flat, long_flat])
    assert s["hike"]["n"] == 2 and s["hike"]["ascent_m"] == 808
    assert s["hike"]["top"]["ascent_m"] == 680
    assert s["walk"]["n"] == 2


def test_google_cannot_rewrite_wahoo_duration():
    import json
    from app import google_health as g
    w = Workout(id=1, start_date=datetime(2026, 8, 11, 8, 12), sport="Walking",
                raw_summary=json.dumps({"workout": {"minutes": 102}}))
    assert not g.duration_ok(w, 48 * 60)          # l'orologio ne ha registrato solo un pezzo
    assert g.duration_ok(w, 101.5 * 60)           # ritocco ai secondi: ok
    pool = Workout(id=2, start_date=datetime(2026, 3, 18), sport="Swimming",
                   raw_summary=json.dumps({"workout": {"minutes": 68}}))
    assert not g.duration_ok(pool, 101 * 60)      # tutto il tempo in piscina
    assert g.duration_ok(Workout(id=3, start_date=datetime(2026, 1, 1)), 3600)   # niente Wahoo
