"""Previsione di produzione per oggi e domani e scelta degli orari migliori per gli elettrodomestici.

- Previsione a 15 minuti dal meteo Open-Meteo (tabella weather) con il modello calibrato (data/model.json).
- Fascia P10–P90 dalla distribuzione storica degli errori giornalieri per tipo di cielo.
- Correzione in giornata: rapporto tra produzione reale e prevista nell'ultima ora e mezza,
  applicato alle ore successive con peso decrescente.
- Elettrodomestici: per ciascuno si cerca l'avvio che massimizza l'energia coperta dal surplus
  solare (produzione - consumo di base - elettrodomestici già pianificati), rispettando fascia
  oraria, dipendenze (asciugatrice dopo lavatrice) e limite di potenza del contatore."""
import datetime as dt
import json
import math
import os
import time

from . import calibrate, db, solar

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULTS = os.path.join(HERE, "appliances.json")
USER_CFG = os.path.join(os.path.dirname(db.DB_PATH), "appliances.json")
STEP = 900
CORR_WINDOW = 6       # passi da 15 min usati per la correzione in giornata (90 min)
CORR_DECAY = 9000     # s: la correzione si dimezza circa ogni 1,7 h
LOW_PCT = 10          # sotto questa copertura solare l'orario non conta: "surplus insufficiente"
GOOD_TOL = 0.05       # avvii entro il 5% dell'energia del ciclo dal migliore = fascia consigliata


# ---------- configurazione elettrodomestici ----------

def load_config():
    with open(DEFAULTS) as f:
        cfg = json.load(f)
    try:
        with open(USER_CFG) as f:
            user = json.load(f)
    except (OSError, ValueError):
        user = {}
    for k in ("base_w", "limit_w"):
        if isinstance(user.get(k), (int, float)):
            cfg[k] = user[k]
    over = {a.get("id"): a for a in user.get("appliances", []) if isinstance(a, dict)}
    for a in cfg["appliances"]:
        for k in ("enabled", "duration_min", "energy_kwh", "earliest", "latest_end"):
            if k in over.get(a["id"], {}):
                a[k] = over[a["id"]][k]
    return cfg


def _hm(s):
    h, m = s.split(":")
    h, m = int(h), int(m)
    if not (0 <= h <= 24 and 0 <= m < 60):
        raise ValueError(s)
    return h * 60 + m


def save_config(new):
    """Valida e salva le impostazioni modificabili dalla pagina web."""
    cfg = load_config()
    out = {"base_w": cfg["base_w"], "limit_w": cfg["limit_w"], "appliances": []}
    if "base_w" in new:
        out["base_w"] = max(0, min(5000, float(new["base_w"])))
    if "limit_w" in new:
        out["limit_w"] = max(1000, min(20000, float(new["limit_w"])))
    byid = {a.get("id"): a for a in new.get("appliances", [])}
    for a in cfg["appliances"]:
        n = byid.get(a["id"], {})
        e = {"id": a["id"], "enabled": bool(n.get("enabled", a["enabled"])),
             "duration_min": int(max(15, min(600, round(float(n.get("duration_min", a["duration_min"])) / 15) * 15))),
             "energy_kwh": round(max(0.05, min(20, float(n.get("energy_kwh", a["energy_kwh"])))), 2),
             "earliest": n.get("earliest", a["earliest"]), "latest_end": n.get("latest_end", a["latest_end"])}
        if _hm(e["earliest"]) >= _hm(e["latest_end"]):
            raise ValueError(f"{a['name']}: fascia oraria non valida")
        out["appliances"].append(e)
    os.makedirs(os.path.dirname(USER_CFG), exist_ok=True)
    with open(USER_CFG + ".tmp", "w") as f:
        json.dump(out, f, indent=1)
    os.replace(USER_CFG + ".tmp", USER_CFG)
    return load_config()


def profile(a):
    """Potenza (W) per passo da 15 minuti: forma tipica ricampionata sulla durata e scalata sull'energia."""
    n = max(1, a["duration_min"] // 15)
    shape = a["shape"]
    res = [shape[min(len(shape) - 1, int(i * len(shape) / n))] for i in range(n)]
    scale = a["energy_kwh"] * 4000 / sum(res)
    return [p * scale for p in res]


# ---------- previsione ----------

def local_midnight(d):
    return int(dt.datetime.combine(d, dt.time()).timestamp())


def day_sky(rows):
    gw = sum(w["ghi"] or 0 for w in rows)
    c = sum((w["cloud"] or 0) * (w["ghi"] or 0) for w in rows) / gw if gw else 100
    return "sereno" if c < 30 else "variabile" if c < 70 else "coperto"


def actual_steps(conn, t0, t1):
    """Potenza media reale per passo da 15 min: archivio a 5 min, poi letture live dopo la sua fine."""
    alast = conn.execute("SELECT MAX(ts) FROM archive").fetchone()[0] or 0
    aend = alast + db.ARCHIVE_STEP
    acc = {}
    for k, s, n in conn.execute(f"SELECT (ts/{STEP})*{STEP} k, SUM(pac), COUNT(*) FROM archive "
                                "WHERE ts>=? AND ts<? GROUP BY k", (t0, min(t1, aend))):
        acc[k] = [s / 3, n * 300]                       # 3 valori da 5 min per passo; mancanti = 0 (notte)
    for k, s, n in conn.execute(f"SELECT (ts/{STEP})*{STEP} k, AVG(pac), COUNT(*) FROM samples "
                                "WHERE ts>=? AND ts<? GROUP BY k", (max(t0, aend), t1)):
        if k in acc:   # passo a cavallo: combina le due fonti pesando per la durata coperta
            cov = acc[k][1]
            acc[k] = [acc[k][0] + s * (900 - cov) / 900, 900]
        else:
            acc[k] = [s, 900]
    return {k: v[0] for k, v in acc.items()}


def forecast_days(conn, model, now=None, days=2):
    now = now or time.time()
    today = dt.date.fromtimestamp(now)
    out = []
    for i in range(days):
        d = today + dt.timedelta(days=i)
        t0, t1 = local_midnight(d), local_midnight(d + dt.timedelta(days=1))
        wx = {ts: dict(zip(("ghi", "dni", "dhi", "temp", "cloud"), r)) for ts, *r in conn.execute(
            "SELECT ts, ghi, dni, dhi, temp, cloud FROM weather WHERE ts>=? AND ts<? ORDER BY ts", (t0, t1))}
        if len(wx) < (t1 - t0) // STEP * 0.9:
            continue  # previsione incompleta per quel giorno
        sky = day_sky(list(wx.values()))
        q10, q50, q90 = model.get("quantiles", {}).get(sky, [0.7, 1.0, 1.2])
        ts_list = list(range(t0, t1, STEP))
        base = [solar.power(model, ts, STEP, wx[ts]) if ts in wx else 0.0 for ts in ts_list]
        p50 = [min(model["pmax"], b * q50) for b in base]
        p10 = [min(model["pmax"], b * q10) for b in base]
        p90 = [min(model["pmax"], b * q90) for b in base]
        day = {"date": d.isoformat(), "offset": i, "sky": sky, "t": ts_list,
               "p10": p10, "p50": p50, "p90": p90, "act": None, "correction": None,
               "cloud": [wx[ts]["cloud"] if ts in wx else None for ts in ts_list],
               "forecast_wh": sum(p50) / 4, "fc": [round(x, 1) for x in p50]}  # fc = previsione senza correzioni
        if i == 0:
            act = actual_steps(conn, t0, min(t1, int(now)))
            past = [j for j, ts in enumerate(ts_list) if ts + STEP <= now]
            day["act"] = [round(act.get(ts, 0.0), 1) if j in past else None for j, ts in enumerate(ts_list)]
            recent = past[-CORR_WINDOW:]
            sp = sum(p50[j] for j in recent)
            if recent and sp / len(recent) >= 150:   # abbastanza luce per un confronto sensato
                r = max(0.3, min(1.7, sum(day["act"][j] for j in recent) / sp))
                day["correction"] = round(r, 3)
                for j, ts in enumerate(ts_list):
                    if ts + STEP > now:
                        f = 1 + (r - 1) * math.exp(-max(0, ts - now) / CORR_DECAY)
                        p10[j], p50[j], p90[j] = (min(model["pmax"], x * f) for x in (p10[j], p50[j], p90[j]))
            for j in past:     # nel passato la "previsione" diventa il dato reale
                p10[j] = p50[j] = p90[j] = day["act"][j]
            day["actual_wh"] = sum(day["act"][j] for j in past) / 4
        for k in ("p10", "p50", "p90"):
            day[k] = [round(x, 1) for x in day[k]]
            day[k + "_wh"] = sum(day[k]) / 4
        j = max(range(len(ts_list)), key=lambda j: p50[j])
        day["peak"] = {"ts": ts_list[j], "w": round(p50[j])}
        out.append(day)
    return out


# ---------- pianificazione ----------

def _candidates(day, a, now, n):
    t0 = local_midnight(dt.date.fromisoformat(day["date"]))
    lo, hi = t0 + _hm(a["earliest"]) * 60, t0 + _hm(a["latest_end"]) * 60
    first = max(lo, (int(now) // STEP + 1) * STEP if day["offset"] == 0 else lo)
    idx = {ts: j for j, ts in enumerate(day["t"])}
    return [idx[s] for s in range(first, hi - n * STEP + 1, STEP) if s in idx and idx[s] + n <= len(day["t"])]


def plan_day(day, cfg, now):
    """Pianifica gli elettrodomestici in sequenza sul surplus residuo."""
    base, limit = cfg["base_w"], cfg["limit_w"]
    m = len(day["t"])
    used = [0.0] * m
    result, ends = [], {}
    for a in cfg["appliances"]:
        if not a["enabled"]:
            continue
        prof = profile(a)
        n = len(prof)
        cands = _candidates(day, a, now, n)
        if a.get("after") and a["after"] in ends:   # es. asciugatrice dopo la fine della lavatrice
            cands = [j for j in cands if j >= ends[a["after"]]]
        scored = []
        for j in cands:
            if any(base + used[j + i] + prof[i] > limit for i in range(n)):
                continue
            cov = cov10 = 0.0
            for i in range(n):
                cov += min(prof[i], max(0.0, day["p50"][j + i] - base - used[j + i]))
                cov10 += min(prof[i], max(0.0, day["p10"][j + i] - base - used[j + i]))
            scored.append((cov / 4, cov10 / 4, j))
        entry = {"id": a["id"], "name": a["name"], "energy_kwh": a["energy_kwh"],
                 "duration_min": a["duration_min"], "after": a.get("after")}
        if not scored:
            entry["status"] = "nessuna fascia disponibile"
            result.append(entry)
            continue
        best = max(scored, key=lambda s: (round(s[0], 1), s[1], -s[2]))
        cov, cov10, j = best
        e_wh = a["energy_kwh"] * 1000
        good = sorted(s[2] for s in scored if s[0] >= cov - GOOD_TOL * e_wh)
        # fascia contigua attorno all'avvio migliore
        lo = hi = j
        while lo - 1 in good:
            lo -= 1
        while hi + 1 in good:
            hi += 1
        for i in range(n):
            used[j + i] += prof[i]
        ends[a["id"]] = j + n
        entry.update(start=day["t"][j], end=day["t"][j] + n * STEP, profile=[round(p) for p in prof],
                     window=[day["t"][lo], day["t"][hi]],
                     solar_pct=round(100 * cov / e_wh), solar_pct_p10=round(100 * cov10 / e_wh),
                     grid_kwh=round((e_wh - cov) / 1000, 2),
                     status="ok" if cov >= LOW_PCT / 100 * e_wh else "low")
        result.append(entry)
    return result, used


def build(conn, now=None):
    now = now or time.time()
    model = calibrate.load_model()
    cfg = load_config()
    res = {"generated": int(now), "base_w": cfg["base_w"], "limit_w": cfg["limit_w"],
           "appliances": [{k: a[k] for k in ("id", "name", "enabled", "duration_min", "energy_kwh",
                                             "earliest", "latest_end", "after")} for a in cfg["appliances"]],
           "days": [], "history": history(conn)}
    if not model:
        res["error"] = "modello non ancora calibrato"
        return res
    res["model"] = {k: model.get(k) for k in ("tilt", "azimuth", "k", "calibrated_at", "validation", "test_days", "hours")}
    res["weather_fetched"] = db.meta_get(conn, "weather_fetched")
    for day in forecast_days(conn, model, now):
        day["plan"], day["load"] = plan_day(day, cfg, now)
        day["load"] = [round(x) for x in day["load"]]
        res["days"].append(day)
    if len(res["days"]) == 2:   # per oggi: confronto con la fascia migliore di domani
        tom = {p["id"]: p for p in res["days"][1]["plan"] if p.get("status") in ("ok", "low")}
        for p in res["days"][0]["plan"]:
            t = tom.get(p["id"])
            if t and (p.get("status") != "ok" or t["solar_pct"] >= p["solar_pct"] + 20):
                p["tomorrow"] = {"start": t["start"], "solar_pct": t["solar_pct"]}
    res["advice"] = advice(res["days"])
    return res


def advice(days):
    """Confronto oggi/domani: suggerisce di rimandare se domani la copertura è molto migliore."""
    if len(days) < 2:
        return None
    t, d = days
    def avg(day):
        v = [p["solar_pct"] for p in day["plan"] if p.get("status") in ("ok", "low")]
        return sum(v) / len(v) if v else None
    a, b = avg(t), avg(d)
    if b is not None and (a is None or (a < 60 and b - a >= 25)):
        return f"Domani la copertura solare media è migliore ({round(b)}% contro {'—' if a is None else str(round(a)) + '%'}): se puoi, rimanda."
    if a is not None and a >= 80:
        return "Oggi la produzione basta per tutti gli elettrodomestici negli orari indicati."
    return None


def history(conn, days=14):
    """Previsione (del giorno prima e del mattino) a confronto con la produzione reale."""
    today = dt.date.today()
    since = (today - dt.timedelta(days=days)).isoformat()
    rows = {}
    for d, kind, p10, p50, p90 in conn.execute(
            "SELECT date, kind, p10, p50, p90 FROM forecast_daily WHERE date>=? AND date<? ORDER BY date",
            (since, today.isoformat())):
        rows.setdefault(d, {"date": d})[kind] = {"p10": p10, "p50": p50, "p90": p90}
    for d, r in rows.items():
        t0 = local_midnight(dt.date.fromisoformat(d))
        t1 = local_midnight(dt.date.fromisoformat(d) + dt.timedelta(days=1))
        r["actual"] = conn.execute("SELECT SUM(wh) FROM archive WHERE ts>=? AND ts<?", (t0, t1)).fetchone()[0]
    return [rows[d] for d in sorted(rows)]


def fmt_hm(ts):
    return time.strftime("%H:%M", time.localtime(ts))
