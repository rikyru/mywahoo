from datetime import datetime

from app.bodycomp import daily_weighins, is_repush, weighin_changes
from app import bodycomp
from app.db import BodyMeasure


def _m(at, w, imp=513.0, fat=27.3, mus=56.3):
    return BodyMeasure(measured_at=at, weight_kg=w, impedance=imp, body_fat=fat, muscle_kg=mus)


def test_repush_and_same_day_merge():
    rows = [_m(datetime(2026, 10, 22, 5, 34), 81.65),
            *[_m(datetime(2026, 10, 22, h, 0), 81.65) for h in (10, 11, 12, 14)],   # re-invii HA
            _m(datetime(2026, 10, 23, 19, 0), 81.65),                                # re-invio il giorno dopo
            _m(datetime(2026, 10, 29, 3, 16), 82.1, 520, 27.6, 56.45),
            _m(datetime(2026, 10, 29, 7, 0), 81.9, 515, 27.4, 56.55)]               # 2 pesate vere stesso giorno
    days = daily_weighins(rows)
    assert [d["date"].isoformat() for d in days] == ["2026-10-22", "2026-10-29"]
    assert days[1]["n"] == 2 and round(days[1]["weight_kg"], 2) == 82.0
    assert round(days[1]["body_fat"], 2) == 27.5


def test_changes_vs_previous_weighin():
    days = daily_weighins([_m(datetime(2026, 11, 4, 6), 81.2, 550, 27.4, 55.94),
                           _m(datetime(2026, 11, 11, 6), 81.4, 520, 27.3, 56.19)])
    ch = {c["field"]: c for c in weighin_changes(days)}
    assert ch["weight_kg"]["delta"] == 0.2 and ch["weight_kg"]["tone"] == ""   # rumore bilancia
    assert ch["body_fat"]["delta"] == -0.1 and ch["body_fat"]["tone"] == "gd-good"
    # muscolo = peso − grasso − ossa: derivato, mai colorato
    assert ch["muscle_kg"]["delta"] == 0.2 and ch["muscle_kg"]["tone"] == ""
    assert not ch["muscle_kg"]["measured"] and ch["weight_kg"]["measured"]


def test_changes_use_week_vs_previous_four_weeks():
    # le pesate reali 06/10 → 11/11: l'ultima (81.4) contro la media delle 4 settimane prima
    w = [("2026-10-06", 81.6), ("2026-10-13", 81.8), ("2026-10-16", 82.0), ("2026-10-22", 81.65),
         ("2026-10-27", 82.1), ("2026-10-29", 82.1), ("2026-10-30", 82.45), ("2026-11-04", 81.2),
         ("2026-11-11", 81.4)]
    days = daily_weighins([_m(datetime.fromisoformat(d + "T06:00"), kg, 500 + i) for i, (d, kg) in enumerate(w)])
    c = next(c for c in weighin_changes(days) if c["field"] == "weight_kg")
    base = [81.8, 82.0, 81.65, 82.1, 82.1, 82.45, 81.2]     # 13/10 … 04/11 (il 06/10 è fuori)
    assert c["base_n"] == len(base) and c["delta"] == round(81.4 - sum(base) / len(base), 1)


def test_is_repush_needs_same_impedance():
    a = _m(datetime(2026, 11, 1), 81.4, 520)
    assert is_repush(a, _m(datetime(2026, 11, 2), 81.4, 520))
    assert not is_repush(a, _m(datetime(2026, 11, 2), 81.4, 530))   # stesso peso, pesata nuova


def test_other_person_on_the_scale_is_recognised():
    own = [81.6, 81.8, 82.0, 81.2, 81.4, 81.25, 80.8]
    assert bodycomp.is_other_person(52.0, own)          # la compagna
    assert bodycomp.is_other_person(55.5, own)
    assert not bodycomp.is_other_person(79.5, own)      # oscillazione / calo vero
    assert not bodycomp.is_other_person(84.0, own)
    assert bodycomp.is_other_person(53.0, [], fallback=81.0)   # niente storico: profilo
    assert not bodycomp.is_other_person(53.0, [])               # niente di niente: si accetta
