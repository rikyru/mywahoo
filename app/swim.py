"""Tempi cronometrati a nuoto: parsing dei tempi/passaggi e progressi per gara
(distanza + stile). Puro, senza DB."""
import re

STYLES = {"libero": "Stile libero", "dorso": "Dorso", "rana": "Rana",
          "delfino": "Delfino", "misti": "Misti"}
# ordine delle frazioni nei misti individuali
MEDLEY_ORDER = ["delfino", "dorso", "rana", "libero"]


# ---------------------------------------------------------------- lavoro senza vasche
# L'orologio conta le vasche dal movimento del polso: a braccia ferme (gambe con la
# tavoletta, alcuni esercizi) non vede niente e quel tempo finisce tra le «pause».
# Il cuore invece lo vede: in una pausa vera la FC scende, in una ripetuta di gambe
# risale. Si cercano, nei buchi tra le ripetute, salite nette della FC fino a
# un'intensità da allenamento.
GAP_MIN_S = 90          # buchi più corti: recupero tra le ripetute
BIN_S = 20              # FC media su finestre di 20 s (il sensore ottico in acqua è rumoroso)
RISE_BPM = 12           # salita minima dal minimo precedente
NEAR_LAP_BPM = 15       # il picco deve arrivare vicino alla FC delle vasche
MIN_BOUT_S = 40


def unseen_work(intervals: list[tuple[float, float]], t: list, hr: list) -> list[dict]:
    """Ripetute fatte senza vasche registrate (probabili gambe o esercizi), dal battito.
    `intervals`: (inizio, fine) delle ripetute registrate, in secondi dall'inizio;
    `t`, `hr`: flusso della FC. -> [{a, b, peak_hr, from_hr}] in secondi."""
    pts = [(x, h) for x, h in zip(t or [], hr or []) if h]
    if not pts or not intervals:
        return []
    iv = sorted(intervals)
    in_lap = sorted(h for x, h in pts if any(a <= x <= b for a, b in iv))
    if not in_lap:
        return []
    ref = in_lap[len(in_lap) // 2]
    out = []
    for (_, end), (start, _) in zip(iv, iv[1:]):
        if start - end < GAP_MIN_S:
            continue
        bins = []
        k = end
        while k < start:
            v = [h for x, h in pts if k <= x < min(k + BIN_S, start)]
            if v:
                bins.append((k, sum(v) / len(v)))
            k += BIN_S
        lo_i = 0
        for i in range(1, len(bins)):
            if bins[i][1] < bins[lo_i][1]:
                lo_i = i
            is_peak = (i == len(bins) - 1 or bins[i + 1][1] < bins[i][1]) and bins[i][1] >= bins[i - 1][1]
            rise = bins[i][1] - bins[lo_i][1]
            if is_peak and lo_i < i and rise >= RISE_BPM and bins[i][1] >= ref - NEAR_LAP_BPM:
                a, b = bins[lo_i][0], min(bins[i][0] + BIN_S, start)
                if b - a >= MIN_BOUT_S:
                    out.append({"a": round(a, 1), "b": round(b, 1), "peak_hr": round(bins[i][1]),
                                "from_hr": round(bins[lo_i][1])})
                lo_i = i            # il prossimo minimo si cerca dopo questo picco
    return out


def parse_time(text) -> float | None:
    """'1:23.45', "1'23\"45", '1.23.45', '83.4', '83,4' -> secondi. None se illeggibile."""
    s = str(text or "").strip().replace(",", ".").replace("''", '"')
    if not s:
        return None
    s = re.sub(r"[’'′]", ":", s).replace('"', ".").replace("″", ".")
    parts = s.split(":")
    if len(parts) == 1 and s.count(".") == 2:          # 1.23.45 = min.sec.cent
        m, sec, cent = s.split(".")
        parts = [m, f"{sec}.{cent}"]
    try:
        nums = [float(p) for p in parts if p != ""]
    except ValueError:
        return None
    if not nums or len(nums) > 3:
        return None
    total = 0.0
    for n in nums:
        total = total * 60 + n
    return round(total, 2) if total > 0 else None


def laps_to_passages(values: dict, total_s: float, distance_m: int) -> tuple[list, str | None]:
    """Tempi delle singole vasche dal form {metri a fine vasca: "tempo vasca"} ->
    passaggi cumulativi [[metri, s], ...]. Vanno compilate dall'inizio senza buchi;
    l'ultima vasca, se vuota, si ricava dal tempo finale."""
    laps = []
    for m, txt in sorted(values.items()):
        if not str(txt or "").strip():
            continue
        t = parse_time(txt)
        if not t or not 0 < m <= distance_m:
            return [], f"Vasca ai {m} m non valida: «{txt}»"
        laps.append((m, t))
    if not laps:
        return [], None
    pool = laps[0][0]
    for i, (m, _) in enumerate(laps):
        if m != (i + 1) * pool:
            return [], (f"Manca il tempo della vasca ai {(i + 1) * pool} m: con i tempi per "
                        "vasca vanno messi in ordine dalla prima, senza buchi.")
    pts, cum = [], 0.0
    for m, t in laps:
        cum = round(cum + t, 2)
        pts.append([m, cum])
    if pts[-1][0] == distance_m:
        if abs(cum - total_s) > 1.0:
            return [], (f"Le vasche sommano {fmt(cum)} ma il tempo finale è {fmt(total_s)}: "
                        "controlla i tempi (o lascia vuota l'ultima vasca).")
        pts.pop()          # l'arrivo è il tempo finale
    elif cum >= total_s:
        return [], f"Le vasche inserite sommano già {fmt(cum)}, oltre il tempo finale {fmt(total_s)}."
    return pts, None


def parse_passages(values: dict, total_s: float, distance_m: int) -> tuple[list, str | None]:
    """Passaggi dal form: {metri: "tempo letto al cronometro"} (vuoti ammessi) ->
    ([[metri, secondi], ...] crescenti, errore|None). Il tempo finale non serve: è
    il tempo totale."""
    pts = []
    for m, txt in sorted(values.items()):
        if not str(txt or "").strip():
            continue
        t = parse_time(txt)
        if not t or not 0 < m < distance_m:
            return [], f"Passaggio ai {m} m non valido: «{txt}»"
        pts.append([m, t])
    prev = 0.0
    for m, t in pts + [[distance_m, total_s]]:
        if t <= prev:
            return [], (f"I passaggi devono crescere: ai {m} m hai {fmt(t)}, prima {fmt(prev)}. "
                        "Scrivi il tempo letto sul cronometro in quel punto, non quello della vasca.")
        prev = t
    # anche i tempi delle singole vasche possono crescere (17.5, 19.5, 21.9): un
    # passaggio a meno di metà del tempo "a passo medio" è quasi certamente quello
    for m, t in pts:
        if t < total_s * m / distance_m * 0.5:
            return [], (f"Ai {m} m {fmt(t)} è troppo veloce per un arrivo in {fmt(total_s)}: "
                        "scrivi il tempo letto sul cronometro in quel punto, non quello della vasca.")
    return pts, None


def fmt(s: float | None) -> str:
    """Secondi -> '1:23.45' (o '34.20' sotto il minuto)."""
    if s is None:
        return "–"
    m, sec = divmod(round(s, 2), 60)
    return f"{int(m)}:{sec:05.2f}" if m else f"{sec:.2f}"


def medley_leg(distance_m: int, at_m: int) -> str:
    """Frazione dei misti in cui cade il tratto che finisce a `at_m`."""
    return MEDLEY_ORDER[min(3, max(0, -(-at_m * 4 // distance_m) - 1))]


def as_passages(splits, pool_m: int) -> list:
    """Normalizza i passaggi salvati in [[metri, s cumulativi], ...]; accetta anche
    il vecchio formato (tempi delle singole vasche)."""
    if splits and not isinstance(splits[0], (list, tuple)):
        out, cum = [], 0.0
        for i, lap in enumerate(splits):
            cum += lap
            out.append([(i + 1) * pool_m, round(cum, 2)])
        return out
    return [list(p) for p in splits or []]


def segments(passages: list, total_s: float, distance_m: int, style: str) -> list[dict]:
    """Tratti tra un passaggio e il successivo (fino all'arrivo): tempo al passaggio
    e tempo del solo tratto."""
    pts = [p for p in passages if p[0] < distance_m] + [[distance_m, total_s]]
    if len(pts) == 1:
        return []
    out, prev_m, prev_t = [], 0, 0.0
    for m, t in pts:
        out.append({"at": f"{m} m" + (f" · {medley_leg(distance_m, m)}" if style == "misti" else ""),
                    "cum": fmt(t), "split": fmt(t - prev_t), "span": m - prev_m})
        prev_m, prev_t = m, t
    return out


STYLE_ORDER = list(STYLES)


def events(rows: list[dict]) -> list[dict]:
    """Raggruppa per gara (distanza+stile+vasca): record (UNO solo: la prova più
    veloce, a parità la prima), ultima, delta dalla prima e dalla precedente.
    `rows`: {id, date (iso), distance_m, style, time_s, splits, pool_m, note}."""
    groups: dict = {}
    for r in rows:
        groups.setdefault((r["distance_m"], r["style"], r.get("pool_m") or 25), []).append(r)
    out = []
    for (dist, style, pool), rs in groups.items():
        rs = sorted(rs, key=lambda r: (r["date"], r.get("id") or 0))
        best = min(rs, key=lambda r: r["time_s"])          # min() tiene la prima a parità
        first, last = rs[0], rs[-1]
        attempts, prev = [], None
        for r in rs:
            passages = as_passages(r.get("splits"), pool)
            attempts.append({**r, "pb": r is best, "fmt": fmt(r["time_s"]), "passages": passages,
                             "pace_100": fmt(r["time_s"] * 100 / dist),
                             "vs_pb": round(r["time_s"] - best["time_s"], 2),
                             "vs_prev": round(r["time_s"] - prev, 2) if prev is not None else None,
                             "segments": segments(passages, r["time_s"], dist, style)})
            prev = r["time_s"]
        n = len(rs)
        out.append({
            "key": f"{dist}-{style}-{pool}", "distance_m": dist, "style": style, "pool_m": pool,
            "label": f"{dist} {STYLES.get(style, style).lower()}" + ("" if pool == 25 else f" (vasca {pool})"),
            "n": n, "best": fmt(best["time_s"]), "best_date": best["date"],
            "best_s": best["time_s"], "last": fmt(last["time_s"]), "last_date": last["date"],
            "last_is_pb": last is best and n > 1,
            "last_vs_prev": attempts[-1]["vs_prev"],
            "delta_s": round(last["time_s"] - first["time_s"], 2) if n > 1 else None,
            "delta_pct": round((last["time_s"] / first["time_s"] - 1) * 100, 1) if n > 1 else None,
            "series": [{"date": r["date"], "s": r["time_s"]} for r in rs],
            "attempts": attempts[::-1],
        })
    return sorted(out, key=lambda e: (e["distance_m"], STYLE_ORDER.index(e["style"])
                                      if e["style"] in STYLE_ORDER else 99, e["pool_m"]))


def ai_payload(evs: list[dict]) -> dict:
    """Vista compatta per l'AI: per gara le prove in ordine con i tempi delle
    singole vasche/tratti (stringhe corte, pochi token)."""
    gare = []
    for e in evs:
        prove = []
        for a in reversed(e["attempts"]):                  # dalla più vecchia
            p = {"data": a["date"], "tempo": a["fmt"]}
            if a["segments"]:
                p["tratti"] = " | ".join(f"{g['at']} {g['split']}" for g in a["segments"])
            if a.get("note"):
                p["note"] = a["note"]
            prove.append(p)
        g = {"gara": e["label"], "record": f"{e['best']} ({e['best_date']})",
             "ultima": f"{e['last']} ({e['last_date']})", "prove": prove}
        if e["delta_s"] is not None:
            g["delta_dalla_prima_s"] = e["delta_s"]
        gare.append(g)
    return {"nota": "prove cronometrate al corso di nuoto (vasca corta salvo indicato); "
                    "tempi in m:ss.cc; 'tratti' = tempo di ogni tratto tra i passaggi",
            "gare": gare}


def free_pace(laps: list[dict], min_lengths: int = 8) -> float | None:
    """Passo medio a stile libero (s/100 m) di una seduta: solo le vasche attive a
    stile libero (niente pause, gambe, altri stili). La lunghezza della vasca viene
    dai giri (distanza / vasche). None se le vasche a stile sono troppo poche."""
    t = m = 0.0
    n = 0
    for lap in laps or []:
        lens = lap.get("lengths") or []
        if not lens or not lap.get("distance_m"):
            continue
        pool = lap["distance_m"] / len(lens)
        if not 15 <= pool <= 55:
            continue
        for x in lens:
            if x.get("stroke") == "freestyle" and x.get("time_s"):
                t += x["time_s"]
                m += pool
                n += 1
    return round(t / m * 100, 1) if n >= min_lengths and m else None
