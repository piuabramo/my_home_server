"""API della sezione fotovoltaico: /api/ftv/<route>. Le funzioni di calcolo leggono il DB in sola lettura."""
import datetime as dt
import json
import logging
import math
import os
import time

from . import db, fronius, planner

log = logging.getLogger("ftv.api")

MAX_POINTS = 2000
STEP = db.ARCHIVE_STEP
MAX_GAP = 60  # oltre questo intervallo tra due campioni live non si integra l'energia

# Grandezze del grafico: colonne nei campioni live e nell'archivio a 5 minuti
METRICS = {
    "pac":  {"samples": ["pac"], "archive": ["pac"], "names": ["Potenza AC"], "unit": "W"},
    "uac":  {"samples": ["uac"], "archive": ["uac"], "names": ["Tensione AC"], "unit": "V"},
    "fac":  {"samples": ["fac"], "archive": None, "names": ["Frequenza"], "unit": "Hz"},
    "udc":  {"samples": None, "archive": ["udc1", "udc2"], "names": ["Stringa 1", "Stringa 2"], "unit": "V"},
    "idc":  {"samples": None, "archive": ["idc1", "idc2"], "names": ["Stringa 1", "Stringa 2"], "unit": "A"},
    "temp": {"samples": None, "archive": ["temp"], "names": ["Stadio di potenza"], "unit": "°C"},
}


def bounds(conn):
    """Primo campione live e fine dell'archivio (oltre si usano i campioni live)."""
    sfirst = conn.execute("SELECT MIN(ts) FROM samples").fetchone()[0]
    alast = conn.execute("SELECT MAX(ts) FROM archive").fetchone()[0]
    return (sfirst if sfirst is not None else 1 << 40), (alast + STEP if alast is not None else 0)


NICE = (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400,
        172800, 604800)


def nice_bucket(seconds):
    return next((n for n in NICE if n >= seconds), -(-seconds // 86400) * 86400)


def _buckets(conn, table, cols, a, b, bucket):
    if b <= a or not cols:
        return []
    sel = ", ".join(f"AVG({c}), MIN({c}), MAX({c})" for c in cols)
    off = time.localtime().tm_gmtoff  # intervalli allineati all'ora locale (es. giorni da mezzanotte)
    rows = conn.execute(f"SELECT ((ts+{off})/{bucket})*{bucket}-{off} k, {sel} FROM {table} "
                        f"WHERE ts>=? AND ts<? GROUP BY k", (a, b)).fetchall()
    out = []
    for r in rows:
        vals = [r[1 + 3 * i: 4 + 3 * i] for i in range(len(cols))]
        if any(v[0] is not None for v in vals):
            out.append((r[0], bucket, vals))
    return out


def series(conn, metric, t0, t1, points):
    m = METRICS[metric]
    bucket = nice_bucket(max(1, math.ceil((t1 - t0) / points)))
    abucket = max(STEP, bucket)
    sfirst, aend = bounds(conn)
    sc, ac = m["samples"], m["archive"]
    if sc and ac:
        if bucket < STEP:  # dettaglio: campioni live dove ci sono, archivio prima
            pts = (_buckets(conn, "archive", ac, t0, min(t1, sfirst), STEP)
                   + _buckets(conn, "samples", sc, max(t0, sfirst), t1, bucket))
        else:              # intervalli lunghi: archivio, campioni live solo dopo la fine dell'archivio
            pts = (_buckets(conn, "archive", ac, t0, min(t1, aend), abucket)
                   + _buckets(conn, "samples", sc, max(t0, aend), t1, abucket))
    elif sc:
        pts = _buckets(conn, "samples", sc, t0, t1, bucket)
    else:
        pts = _buckets(conn, "archive", ac, t0, t1, abucket)
    pts.sort(key=lambda p: p[0])
    ser = []
    for i, name in enumerate(m["names"]):
        ser.append({"name": name,
                    "avg": [None if p[2][i][0] is None else round(p[2][i][0], 2) for p in pts],
                    "min": [p[2][i][1] for p in pts], "max": [p[2][i][2] for p in pts]})
    return {"metric": metric, "unit": m["unit"], "t": [p[0] for p in pts], "w": [p[1] for p in pts],
            "series": ser}


def _integrate(conn, a, b):
    """Energia (Wh) dai campioni live in [a,b), per giorno locale."""
    out = {}
    if b <= a:
        return out
    rows = conn.execute("SELECT ts, pac FROM samples WHERE ts>=? AND ts<? ORDER BY ts", (a, b)).fetchall()
    for (ts, p), nxt in zip(rows, rows[1:] + [(b, None)]):
        dt_ = min(nxt[0] - ts, MAX_GAP)
        if p and dt_ > 0:
            d = time.strftime("%Y-%m-%d", time.localtime(ts))
            out[d] = out.get(d, 0.0) + p * dt_ / 3600
    return out


def daily(conn, t0, t1):
    """Energia per giorno locale (Wh): archivio + campioni live dopo la fine dell'archivio."""
    _, aend = bounds(conn)
    days = dict(conn.execute(
        "SELECT date(ts,'unixepoch','localtime') d, SUM(wh) FROM archive "
        "WHERE ts>=? AND ts<? GROUP BY d", (t0, min(t1, aend))).fetchall())
    for d, wh in _integrate(conn, max(t0, aend), t1).items():
        days[d] = days.get(d, 0.0) + wh
    return days


def stats(conn, t0, t1):
    sfirst, aend = bounds(conn)
    days = daily(conn, t0, t1)
    energy = sum(v or 0 for v in days.values())
    # picco: preferisce i campioni live (istantanei), altrimenti le medie a 5 minuti
    pk = conn.execute("SELECT pac, ts FROM samples WHERE ts>=? AND ts<? ORDER BY pac DESC LIMIT 1",
                      (t0, t1)).fetchone()
    pka = conn.execute("SELECT pac, ts FROM archive WHERE ts>=? AND ts<? ORDER BY pac DESC LIMIT 1",
                       (t0, t1)).fetchone()
    peak = None
    if pk and pk[0]:
        peak = {"w": pk[0], "ts": pk[1], "src": "live"}
    if pka and pka[0] and (not peak or (pka[0] > peak["w"] and t0 < sfirst)):
        peak = {"w": pka[0], "ts": pka[1], "src": "5min"}
    best = max(days.items(), key=lambda kv: kv[1] or 0) if days else None
    prod_s = (conn.execute("SELECT COUNT(*) FROM archive WHERE ts>=? AND ts<? AND pac>0",
                           (t0, min(t1, aend))).fetchone()[0] * STEP)
    tail = conn.execute("SELECT ts, pac FROM samples WHERE ts>=? AND ts<? ORDER BY ts",
                        (max(t0, aend), t1)).fetchall()
    for (ts, p), nxt in zip(tail, tail[1:] + [(t1, None)]):
        if p:
            prod_s += min(nxt[0] - ts, MAX_GAP)
    last = conn.execute("SELECT ts, pac, uac, iac, fac, udc, idc, day_wh, total_wh, status, err "
                        "FROM samples ORDER BY ts DESC LIMIT 1").fetchone()
    last = dict(zip(("ts", "pac", "uac", "iac", "fac", "udc", "idc", "day_wh", "total_wh",
                     "status", "err"), last)) if last else None
    if last:
        last["status_txt"] = fronius.STATUS.get(last["status"], str(last["status"]))
    d0 = dt.date.today()
    today0 = int(dt.datetime.combine(d0, dt.time()).timestamp())
    today1 = int(dt.datetime.combine(d0 + dt.timedelta(days=1), dt.time()).timestamp())
    today = daily(conn, today0, today1).get(d0.isoformat(), 0) or 0
    temp = conn.execute("SELECT ts, temp FROM archive WHERE temp IS NOT NULL ORDER BY ts DESC LIMIT 1").fetchone()
    info = db.meta_json(conn, "info", {})
    kwh = energy / 1000
    return {"from": t0, "to": t1, "energy_wh": energy, "peak": peak, "production_s": prod_s,
            "days": len([v for v in days.values() if v]),
            "best_day": {"date": best[0], "wh": best[1]} if best and best[1] else None,
            "co2_kg": kwh * info["co2_factor"] if info.get("co2_factor") else None,
            "cash": kwh * info["cash_factor"] if info.get("cash_factor") else None,
            "currency": info.get("currency"), "today_wh": today,
            "temp": {"ts": temp[0], "c": temp[1]} if temp else None,
            "last": last, "info": info}


def energy(conn, t0, t1, group):
    n = {"day": 10, "month": 7, "year": 4}[group]
    out = {}
    for d, wh in daily(conn, t0, t1).items():
        out[d[:n]] = out.get(d[:n], 0.0) + (wh or 0)
    keys = sorted(out)
    return {"group": group, "keys": keys, "kwh": [round(out[k] / 1000, 3) for k in keys]}


def events(conn, t0, t1, limit):
    now = int(time.time())
    out = []
    for typ, start, end, code, detail in conn.execute(
            "SELECT type, start, end, code, detail FROM events WHERE start < ? AND COALESCE(end, ?) >= ? "
            "ORDER BY start DESC LIMIT ?", (t1, now, t0, limit)):
        desc = fronius.ERRORS.get(code) if typ == "error" else None
        out.append({"type": typ, "start": start, "end": end, "code": code, "detail": detail, "desc": desc,
                    "duration": (end if end is not None else now) - start, "ongoing": end is None})
    return out


def status(conn):
    first = conn.execute("SELECT MIN(ts), MAX(ts), COUNT(*) FROM archive").fetchone()
    sfirst = conn.execute("SELECT MIN(ts), COUNT(*) FROM samples").fetchone()
    return {"archive_from": first[0], "archive_to": first[1], "archive_rows": first[2],
            "samples_from": sfirst[0], "samples_rows": sfirst[1],
            "backfill_done": bool(db.meta_get(conn, "backfill_done")),
            "backfill_pos": db.meta_get(conn, "backfill_pos"),
            "archive_sync": db.meta_get(conn, "archive_sync")}


# ---------- HTTP ----------

def default_range(q):
    now = int(time.time()) + 1
    t1 = int(float(q.get("to", [now])[0]))
    t0 = int(float(q.get("from", [t1 - 86400])[0]))
    if t0 >= t1:
        raise ValueError("from >= to")
    return t0, t1


def handle_get(h, route, q):
    """h = request handler (send_json, send_csv). Ritorna False se la route non esiste."""
    if not os.path.exists(db.DB_PATH):
        h.send_json(503, {"error": "database fotovoltaico non ancora creato"})
        return True
    conn = db.connect(readonly=True)
    try:
        if route == "stats":
            h.send_json(200, stats(conn, *default_range(q)))
        elif route == "series":
            pts = min(MAX_POINTS, max(10, int(q.get("points", [1000])[0])))
            metric = q.get("metric", ["pac"])[0]
            if metric not in METRICS:
                raise ValueError("metric non valida")
            h.send_json(200, series(conn, metric, *default_range(q), pts))
        elif route == "energy":
            group = q.get("group", ["day"])[0]
            if group not in ("day", "month", "year"):
                raise ValueError("group non valido")
            h.send_json(200, energy(conn, *default_range(q), group))
        elif route == "events":
            lim = min(1000, max(1, int(q.get("limit", [200])[0])))
            h.send_json(200, events(conn, *default_range(q), lim))
        elif route == "status":
            h.send_json(200, status(conn))
        elif route == "forecast":
            h.send_json(200, planner.build(conn))
        elif route == "appliances":
            h.send_json(200, planner.load_config())
        elif route == "export.csv":
            export(h, conn, *default_range(q), q.get("source", ["archive"])[0])
        else:
            return False
        return True
    finally:
        conn.close()


def handle_post(h, route, body):
    """Unica scrittura: impostazioni degli elettrodomestici (non comanda dispositivi)."""
    if route != "appliances":
        return False
    cfg = planner.save_config(json.loads(body or b"{}"))
    log.info("Impostazioni elettrodomestici salvate da %s", h.user)
    h.send_json(200, {"ok": True, "base_w": cfg["base_w"], "limit_w": cfg["limit_w"]})
    return True


def export(h, conn, t0, t1, source):
    if source == "samples":
        cols = ("ts", "pac", "uac", "iac", "fac", "udc", "idc", "day_wh", "total_wh", "status", "err")
        head = "power_W,ac_V,ac_A,freq_Hz,dc_V,dc_A,day_Wh,total_Wh,status,error"
    else:
        source = "archive"
        cols = ("ts", "pac", "wh", "uac", "iac", "udc1", "idc1", "udc2", "idc2", "temp")
        head = "power_W,energy_Wh,ac_V,ac_A,dc1_V,dc1_A,dc2_V,dc2_A,temp_C"
    cur = conn.execute(f"SELECT {', '.join(cols)} FROM {source} WHERE ts>=? AND ts<? ORDER BY ts", (t0, t1))
    h.send_csv(f"ftv_{source}_{t0}_{t1}.csv", f"timestamp_utc,epoch,{head}\n",
               ("".join(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r[0])) + ","
                        + ",".join("" if x is None else str(x) for x in r) + "\n" for r in rows)
                for rows in iter(lambda: cur.fetchmany(5000), [])))


def summary(conn):
    """Ultima lettura e produzione di oggi, per /api/summary."""
    last = conn.execute("SELECT ts, pac, status, err FROM samples ORDER BY ts DESC LIMIT 1").fetchone()
    d0 = dt.date.today()
    t0 = int(dt.datetime.combine(d0, dt.time()).timestamp())
    t1 = int(dt.datetime.combine(d0 + dt.timedelta(days=1), dt.time()).timestamp())
    out = {"today_wh": daily(conn, t0, t1).get(d0.isoformat(), 0) or 0, "last": None}
    if last:
        out["last"] = {"ts": last[0], "pac": last[1], "status": last[2], "err": last[3],
                       "status_txt": fronius.STATUS.get(last[2], str(last[2]))}
    return out
