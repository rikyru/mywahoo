from datetime import datetime, timedelta

from app import fit as F

START = datetime(2026, 12, 12, 16, 0, 0)


def _lap(time_s, avg_power, i=1):
    return {"i": i, "time_s": time_s, "avg_power": avg_power, "start": START.isoformat()}


def _streams(pw, hr):
    return {"t": list(range(len(pw))), "power": pw, "hr": hr}


def test_steady_block_no_cut():
    pw = [200] * 1200
    hr = [170 + i * 10 // 1200 for i in range(1200)]
    d = F.block_drift([_lap(1200, 200)], _streams(pw, hr), START)[1]
    assert d["esclusi_finali_s"] == 0 and d["deriva_pct"] > 2


def test_ftp_test_final_sprint_is_trimmed():
    # 20′ a 200 W con volata negli ultimi 4′ (250 W): prima veniva scartato
    pw = [200] * 960 + [250] * 240
    hr = [170 + i * 8 // 1200 for i in range(1200)]
    d = F.block_drift([_lap(1200, 210)], _streams(pw, hr), START)[1]
    assert 180 <= d["esclusi_finali_s"] <= 300       # quasi tutta la volata è fuori
    assert abs(d["deriva_pct"]) < 3


def test_ramp_still_excluded():
    pw = [150 + i // 12 for i in range(1200)]       # +100 W in rampa costante
    hr = [140 + i // 30 for i in range(1200)]
    assert F.block_drift([_lap(1200, 200)], _streams(pw, hr), START) == {}


def test_fading_power_not_trimmed():
    pw = [220] * 600 + [190] * 600                  # calo: tagliare la fine non serve
    hr = [175] * 1200
    assert F.block_drift([_lap(1200, 205)], _streams(pw, hr), START) == {}
