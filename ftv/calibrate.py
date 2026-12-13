"""Calibra il modello dell'impianto confrontando lo storico di produzione (archive) con le
previsioni meteo storiche di Open-Meteo per gli stessi giorni.

Stima: orientamento e inclinazione dei moduli, potenza equivalente, tabella delle ombre
(per posizione del sole), correzione per classe di nuvolosità e incertezza giornaliera.
Valida sugli ultimi 60 giorni con un modello calibrato solo sui mesi precedenti.

Uso (dalla cartella principale): .venv/bin/python -m ftv.calibrate     (scrive data/ftv/model.json)
main.py la lancia in un processo separato: è un calcolo pesante e non deve rallentare le letture."""
import datetime as dt
import json
import logging
import math
import os
import time

from . import db, solar, weather

MODEL_PATH = os.path.join(os.path.dirname(db.DB_PATH), "model.json")
TEST_DAYS = 60
log = logging.getLogger("ftv.calibrate")


def load_model():
    try:
        with open(MODEL_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def observed_hours(conn):
    """Potenza media osservata per ora UTC (W): {inizio_ora: (somma pac, n campioni 5 min)}."""
    return {h: (s, n) for h, s, n in conn.execute(
        "SELECT (ts/3600)*3600 h, SUM(pac), COUNT(*) FROM archive WHERE pac IS NOT NULL GROUP BY h")}


def build_hours(conn, wx):
    obs = observed_hours(conn)
    first = min(obs) if obs else None
    hours = []
    for ts, w in sorted(wx.items()):
        if first is None or ts < first:
            continue
        s, n = obs.get(ts, (0.0, 0))
        ghi = w["ghi"] or 0
        if n >= 10:
            o = s / n
        elif n and ghi < 150:           # inverter acceso solo per parte dell'ora (alba/tramonto)
            o = s / 12
        elif n == 0 and ghi < 30:       # notte o luce troppo debole: inverter spento
            o = 0.0
        else:                           # dati mancanti con il sole alto: ora esclusa
            continue
        geo = solar.geometry(ts, 3600, weather.LAT, weather.LON)
        hours.append({"ts": ts, "w": w, "geo": geo, "e0": solar.extraterrestrial(ts), "obs": o})
    return hours


def _x(h, tilt, az):
    w = h["w"]
    g = solar.poa(h["geo"], w["ghi"], w["dni"], w["dhi"], tilt, az, h["e0"])
    tc = (w["temp"] if w["temp"] is not None else 15) + g * solar.TEMP_RISE
    return g * (1 + solar.GAMMA * (tc - 25))


def _fit_k(hs, tilt, az):
    xs = [_x(h, tilt, az) for h in hs]
    sxx = sum(x * x for x in xs)
    if not sxx:
        return 0.0, float("inf")
    k = sum(h["obs"] * x for h, x in zip(hs, xs)) / sxx
    err = sum((h["obs"] - k * x) ** 2 for h, x in zip(hs, xs))
    return k, err


def _search(hs):
    best = None
    for tilt in range(0, 61, 10):
        for az in range(90, 271, 15):
            k, e = _fit_k(hs, tilt, az)
            if best is None or e < best[0]:
                best = (e, tilt, az, k)
    _, t0, a0, _ = best
    for tilt in range(max(0, t0 - 8), min(70, t0 + 8) + 1, 2):
        for az in range(a0 - 12, a0 + 13, 3):
            k, e = _fit_k(hs, tilt, az)
            if e < best[0]:
                best = (e, tilt, az, k)
    return best


def fit(hours, pmax):
    # 1) orientamento sulle ore serene previste, escluse quelle con potenza limitata dall'inverter
    clear = [h for h in hours if (h["w"]["cloud"] or 0) < 20 and (h["w"]["ghi"] or 0) > 100
             and h["obs"] < 0.97 * pmax]
    _, tilt, az, k = _search(clear)
    # scarta le ore in cui il meteo previsto era sbagliato (nuvole non previste) e ripete
    kept = [h for h in clear if 0.7 <= h["obs"] / max(1e-6, k * _x(h, tilt, az)) <= 1.3]
    if len(kept) > 100:
        _, tilt, az, k = _search(kept)
    model = {"lat": weather.LAT, "lon": weather.LON, "tilt": tilt, "azimuth": az, "k": k,
             "pmax": pmax, "shade": {}, "cloud_bias": {}}

    # 2) tabella ombre: rapporto osservato/previsto per posizione del sole, sulle ore serene
    acc = {}
    for h in hours:
        if (h["w"]["cloud"] or 0) >= 20:
            continue
        key = solar.shade_key(h["geo"])
        p, _ = solar.raw_power(model, h["geo"], h["w"]["ghi"], h["w"]["dni"], h["w"]["dhi"], h["w"]["temp"], h["e0"])
        p = min(pmax, p)
        if key and p > 50:
            a = acc.setdefault(key, [0.0, 0.0, 0])
            a[0] += h["obs"]; a[1] += p; a[2] += 1
    for key, (so, sp, n) in acc.items():
        r = so / sp
        model["shade"][key] = round(max(0.2, min(1.3, (n * r + 10) / (n + 10))), 3)  # pochi dati -> ~1

    # 3) correzione per classe di nuvolosità prevista (bias del modello meteo)
    acc = {}
    for h in hours:
        p = solar.power({**model, "cloud_bias": {}}, h["ts"], 3600, h["w"])
        if p > 50:
            a = acc.setdefault(solar.cloud_bin(h["w"]["cloud"]), [0.0, 0.0])
            a[0] += h["obs"]; a[1] += p
    model["cloud_bias"] = {b: round(max(0.3, min(1.5, so / sp)), 3) for b, (so, sp) in acc.items()}

    # 4) incertezza: distribuzione del rapporto giornaliero osservato/previsto per nuvolosità media
    model["quantiles"] = quantiles(model, hours)
    return model


def daily(model, hours):
    days = {}
    for h in hours:
        d = time.strftime("%Y-%m-%d", time.localtime(h["ts"]))
        x = days.setdefault(d, {"obs": 0.0, "pred": 0.0, "cw": 0.0, "gw": 0.0, "n": 0})
        p = solar.power(model, h["ts"], 3600, h["w"])
        x["obs"] += h["obs"]; x["pred"] += p; x["n"] += 1
        g = h["w"]["ghi"] or 0
        x["cw"] += (h["w"]["cloud"] or 0) * g; x["gw"] += g
    # solo giorni completi (nessuna ora diurna mancante)
    return {d: x for d, x in days.items() if x["n"] >= 23}


def day_bin(x):
    c = x["cw"] / x["gw"] if x["gw"] else 100
    return "sereno" if c < 30 else "variabile" if c < 70 else "coperto"


def _q(vals, p):
    vals = sorted(vals)
    i = (len(vals) - 1) * p
    lo, hi = math.floor(i), math.ceil(i)
    return vals[lo] + (vals[hi] - vals[lo]) * (i - lo)


def quantiles(model, hours):
    by = {}
    for x in daily(model, hours).values():
        if x["pred"] > 500:
            by.setdefault(day_bin(x), []).append(x["obs"] / x["pred"])
    out = {}
    for b, r in by.items():
        if len(r) >= 8:
            out[b] = [round(_q(r, 0.1), 3), round(_q(r, 0.5), 3), round(_q(r, 0.9), 3)]
    return out


def evaluate(model, hours):
    ds = [x for x in daily(model, hours).values() if x["obs"] > 0 or x["pred"] > 0]
    if not ds:
        return None
    err = [abs(x["obs"] - x["pred"]) for x in ds]
    tot = sum(x["obs"] for x in ds)
    inside = 0
    for x in ds:
        q = model["quantiles"].get(day_bin(x))
        if q and q[0] * x["pred"] <= x["obs"] <= q[2] * x["pred"]:
            inside += 1
    return {"days": len(ds), "mae_kwh": round(sum(err) / len(ds) / 1000, 2),
            "wape_pct": round(100 * sum(err) / tot, 1) if tot else None,
            "bias_pct": round(100 * (sum(x["pred"] for x in ds) - tot) / tot, 1) if tot else None,
            "in_p10_p90_pct": round(100 * inside / len(ds), 0)}


def calibrate():
    conn = db.connect(readonly=True)
    first = conn.execute("SELECT MIN(ts) FROM archive").fetchone()[0]
    if not first:
        raise RuntimeError("archivio vuoto: attendi l'importazione dello storico")
    pmax = conn.execute("SELECT MAX(pac) FROM archive").fetchone()[0]
    start = dt.date.fromtimestamp(first)
    end = dt.date.today() - dt.timedelta(days=1)
    log.info("Scarico le previsioni storiche %s..%s", start, end)
    wx = {}
    d = start
    while d <= end:  # a blocchi di ~6 mesi
        e = min(end, d + dt.timedelta(days=180))
        wx.update(weather.history(d.isoformat(), e.isoformat()))
        d = e + dt.timedelta(days=1)
    hours = build_hours(conn, wx)
    log.info("%d ore utilizzabili", len(hours))

    split = time.time() - TEST_DAYS * 86400
    train = [h for h in hours if h["ts"] < split]
    test = [h for h in hours if h["ts"] >= split]
    validation = None
    if len(train) > 2000 and test:
        validation = evaluate(fit(train, pmax), test)
        log.info("Validazione ultimi %d giorni (modello calibrato senza di essi): %s", TEST_DAYS, validation)
    model = fit(hours, pmax)
    model.update(calibrated_at=int(time.time()), hours=len(hours), validation=validation,
                 test_days=TEST_DAYS, fit_all=evaluate(model, hours))
    os.makedirs(os.path.dirname(MODEL_PATH), exist_ok=True)
    tmp = MODEL_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(model, f, indent=1)
    os.replace(tmp, MODEL_PATH)
    log.info("Modello: inclinazione %d°, azimut %d° (180 = sud), potenza equivalente %.2f kWp, "
             "nuvolosità %s, incertezza %s", model["tilt"], model["azimuth"], model["k"],
             model["cloud_bias"], model["quantiles"])
    conn.close()
    return model


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    calibrate()
