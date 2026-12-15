from app.swim import unseen_work


def _series(profile):
    """profile: [(da_s, a_s, fc_inizio, fc_fine)] -> t, hr al secondo (lineare)."""
    t, hr = [], []
    for a, b, h0, h1 in profile:
        for x in range(a, b):
            t.append(x)
            hr.append(h0 + (h1 - h0) * (x - a) / (b - a))
    return t, hr


LAPS = [(0, 120), (1000, 1120)]


def test_kick_sets_in_a_gap_are_found():
    t, hr = _series([(0, 120, 150, 165),            # vasche
                     (120, 300, 165, 100),          # pausa: scende
                     (300, 420, 100, 166),          # gambe 1
                     (420, 480, 166, 148),
                     (480, 600, 148, 172),          # gambe 2
                     (600, 1000, 172, 105),         # pausa
                     (1000, 1120, 150, 165)])
    b = unseen_work(LAPS, t, hr)
    assert len(b) == 2
    assert b[0]["peak_hr"] >= 160 and b[1]["peak_hr"] >= 168
    assert 280 <= b[0]["a"] <= 320 and 400 <= b[0]["b"] <= 440      # finestre da 20 s


def test_a_real_rest_is_not_work():
    t, hr = _series([(0, 120, 150, 165), (120, 1000, 165, 95), (1000, 1120, 150, 165)])
    assert unseen_work(LAPS, t, hr) == []


def test_easy_wiggle_far_below_lap_intensity_is_not_work():
    t, hr = _series([(0, 120, 150, 165), (120, 400, 165, 100), (400, 520, 100, 118),
                     (520, 1000, 118, 100), (1000, 1120, 150, 165)])
    assert unseen_work(LAPS, t, hr) == []


def test_free_pace_only_freestyle_lengths():
    from app.swim import free_pace
    lap = lambda strokes, t: {"distance_m": 25 * len(strokes),
                              "lengths": [{"stroke": s, "time_s": t} for s in strokes]}
    laps = [lap(["freestyle"] * 8, 25.0), lap(["breaststroke"] * 4, 40.0)]
    assert free_pace(laps) == 100.0          # 25 s per 25 m = 1:40/100
    assert free_pace([lap(["freestyle"] * 4, 25.0)]) is None   # troppo poche vasche
