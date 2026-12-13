"""API della sezione tensione: /api/voltage/<route>. Le funzioni di calcolo leggono il DB in sola lettura."""
import math
import os
import time

from . import db

MAX_POINTS = 2000


# ---------- aggregazioni ----------

def _empty():
    return {"n": 0, "sum": 0.0, "sq": 0.0, "min": None, "tmin": None, "max": None,
            "tmax": None, "low": 0, "high": 0, "fsum": 0.0}


def _merge(a, b):
    if b["n"] == 0:
        return a
    if a["n"] == 0:
        return b
    out = {k: a[k] + b[k] for k in ("n", "sum", "sq", "low", "high", "fsum")}
    lo, hi = (a, b) if a["min"] <= b["min"] else (b, a)
    out["min"], out["tmin"] = lo["min"], lo["tmin"]
    lo, hi = (a, b) if a["max"] >= b["max"] else (b, a)
    out["max"], out["tmax"] = lo["max"], lo["tmax"]
    return out


def _agg_raw(conn, a, b):
    if b <= a:
        return _empty()
    n, s, sq, lo, hi, fs = conn.execute(
        f"""SELECT COUNT(*), SUM(voltage), SUM(voltage*voltage), SUM(voltage<{db.V_LOW}),
                   SUM(voltage>{db.V_HIGH}), SUM(freq) FROM samples WHERE ts>=? AND ts<?""",
        (a, b)).fetchone()
    if not n:
        return _empty()
    vmin, tmin = conn.execute("SELECT MIN(voltage), ts FROM samples WHERE ts>=? AND ts<?", (a, b)).fetchone()
    vmax, tmax = conn.execute("SELECT MAX(voltage), ts FROM samples WHERE ts>=? AND ts<?", (a, b)).fetchone()
    return {"n": n, "sum": s, "sq": sq, "min": vmin, "tmin": tmin, "max": vmax, "tmax": tmax,
            "low": lo, "high": hi, "fsum": fs or 0.0}


def _agg_minutes(conn, a, b):
    if b <= a:
        return _empty()
    n, s, sq, lo, hi, fs = conn.execute(
        "SELECT SUM(n), SUM(vsum), SUM(vsumsq), SUM(nlow), SUM(nhigh), SUM(fsum) "
        "FROM minutes WHERE ts>=? AND ts<?", (a, b)).fetchone()
    if not n:
        return _empty()
    vmin, tmin = conn.execute("SELECT MIN(vmin), tmin FROM minutes WHERE ts>=? AND ts<?", (a, b)).fetchone()
    vmax, tmax = conn.execute("SELECT MAX(vmax), tmax FROM minutes WHERE ts>=? AND ts<?", (a, b)).fetchone()
    return {"n": n, "sum": s, "sq": sq, "min": vmin, "tmin": tmin, "max": vmax, "tmax": tmax,
            "low": lo, "high": hi, "fsum": fs or 0.0}


def _split(conn, t0, t1):
    """Divide [t0,t1) in: testa raw, parte coperta dagli aggregati al minuto, coda raw."""
    rolled_end = (conn.execute("SELECT COALESCE(MAX(ts),0) FROM minutes").fetchone()[0] or 0) + 60
    m0 = -(-t0 // 60) * 60
    m1 = min(t1 - t1 % 60, rolled_end)
    if m1 <= m0:
        return (t0, t1), None, None
    return (t0, m0), (m0, m1), (m1, t1)


def stats(conn, t0, t1):
    head, mid, tail = _split(conn, t0, t1)
    a = _agg_raw(conn, *head)
    if mid:
        a = _merge(a, _agg_minutes(conn, *mid))
        a = _merge(a, _agg_raw(conn, *tail))
    first = conn.execute("SELECT COALESCE(MIN(ts), 0) FROM samples").fetchone()[0]
    last = conn.execute("SELECT ts, voltage, freq, current, apower FROM samples "
                        "ORDER BY ts DESC LIMIT 1").fetchone()
    res = {"from": t0, "to": t1, "count": a["n"],
           "expected": max(0, min(t1, int(time.time()) + 1) - max(t0, first)),
           "last": dict(zip(("ts", "voltage", "freq", "current", "apower"), last)) if last else None,
           "nominal": db.V_NOMINAL, "low_limit": db.V_LOW, "high_limit": db.V_HIGH}
    if a["n"]:
        mean = a["sum"] / a["n"]
        res.update(avg=mean, std=math.sqrt(max(0.0, a["sq"] / a["n"] - mean * mean)),
                   min=a["min"], tmin=a["tmin"], max=a["max"], tmax=a["tmax"],
                   below=a["low"], above=a["high"], freq_avg=a["fsum"] / a["n"] if a["fsum"] else None)
    return res


def series(conn, t0, t1, points):
    span = max(1, t1 - t0)
    bucket = max(1, math.ceil(span / points))
    buckets = {}

    def add(rows):
        for b, n, s, lo, hi in rows:
            if b in buckets:
                on, os_, olo, ohi = buckets[b]
                buckets[b] = (on + n, os_ + s, min(olo, lo), max(ohi, hi))
            else:
                buckets[b] = (n, s, lo, hi)

    raw_q = ("SELECT (ts/?)*? b, COUNT(*), SUM(voltage), MIN(voltage), MAX(voltage) "
             "FROM samples WHERE ts>=? AND ts<? GROUP BY b")
    if bucket < 60:
        add(conn.execute(raw_q, (bucket, bucket, t0, t1)))
    else:
        bucket = -(-bucket // 60) * 60
        head, mid, tail = _split(conn, t0, t1)
        add(conn.execute(raw_q, (bucket, bucket, *head)))
        if mid:
            add(conn.execute("SELECT (ts/?)*? b, SUM(n), SUM(vsum), MIN(vmin), MAX(vmax) "
                             "FROM minutes WHERE ts>=? AND ts<? GROUP BY b", (bucket, bucket, *mid)))
            add(conn.execute(raw_q, (bucket, bucket, *tail)))
    keys = sorted(buckets)
    return {"bucket": bucket, "t": keys,
            "avg": [round(buckets[k][1] / buckets[k][0], 2) for k in keys],
            "min": [buckets[k][2] for k in keys],
            "max": [buckets[k][3] for k in keys]}


# ---------- CEI EN 50160 ----------

def _events(conn, t0, t1, limit=None):
    now = int(time.time())
    q = ("SELECT type, start, end, extreme, n FROM events "
         "WHERE start < ? AND COALESCE(end, ?) >= ? ORDER BY start DESC")
    args = [t1, now, t0]
    if limit:
        q += " LIMIT ?"
        args.append(limit)
    out = []
    for typ, start, end, ext, n in conn.execute(q, args):
        ongoing = end is None
        dur = (end if end is not None else now) - start + 1
        if typ == "interruption":
            typ = "interruption_short" if dur <= db.SHORT_INTERRUPTION_S else "interruption_long"
        out.append({"type": typ, "start": start, "end": end, "duration": dur,
                    "extreme": ext, "ongoing": ongoing})
    return out


def compliance(conn, t0, t1):
    # Medie su 10 minuti (finestre complete già aggregate, con almeno il 50% dei campioni)
    rolled_end = (conn.execute("SELECT COALESCE(MAX(ts),0) FROM minutes").fetchone()[0] or 0) + 60
    w0 = -(-t0 // 600) * 600
    w1 = min(t1 - t1 % 600, rolled_end - rolled_end % 600)
    wins = conn.execute(
        "SELECT (ts/600)*600 w, SUM(vsum)/SUM(n) FROM minutes WHERE ts>=? AND ts<? "
        "GROUP BY w HAVING SUM(n) >= 300", (w0, w1)).fetchall()
    means = [m for _, m in wins]
    in10 = sum(db.V_LOW <= m <= db.V_HIGH for m in means)
    in15 = sum(db.V_LOW_ABS <= m <= db.V_HIGH for m in means)
    out_wins = [{"start": w, "mean": round(m, 1)} for w, m in wins
                if not (db.V_LOW <= m <= db.V_HIGH)]

    # Frequenza (campioni da 1 s): aggregati al minuto + coda grezza
    head, mid, tail = _split(conn, t0, t1)
    fq = ("SELECT COUNT(freq), COALESCE(SUM(freq<? OR freq>?),0), COALESCE(SUM(freq<? OR freq>?),0) "
          "FROM samples WHERE ts>=? AND ts<?")
    fa = (*db.F1, *db.F2)
    nf = nf1 = nf2 = 0
    parts = [conn.execute(fq, (*fa, *head)).fetchone()]
    if mid:
        parts.append(conn.execute("SELECT SUM(nf), SUM(nf1), SUM(nf2) FROM minutes "
                                  "WHERE ts>=? AND ts<?", mid).fetchone())
        parts.append(conn.execute(fq, (*fa, *tail)).fetchone())
    for a, b, c in parts:
        nf += a or 0; nf1 += b or 0; nf2 += c or 0

    ev = _events(conn, t0, t1)
    counts = {}
    for e in ev:
        counts[e["type"]] = counts.get(e["type"], 0) + 1

    def pct(x, n):
        return 100.0 * x / n if n else None

    p10, p15 = pct(in10, len(means)), pct(in15, len(means))
    pf1, pf2 = pct(nf - nf1, nf), pct(nf - nf2, nf)
    checks = [
        {"id": "v95", "label": "Medie 10 min entro 230 V ±10% (207–253 V)",
         "limit": "≥ 95% (settimana)", "value": p10, "ok": None if p10 is None else p10 >= 95},
        {"id": "v100", "label": "Medie 10 min entro 230 V +10% / −15% (195,5–253 V)",
         "limit": "100%", "value": p15, "ok": None if p15 is None else in15 == len(means)},
        {"id": "f1", "label": "Frequenza entro 50 Hz ±1% (49,5–50,5 Hz)",
         "limit": "≥ 99,5% (anno)", "value": pf1, "ok": None if pf1 is None else pf1 >= 99.5},
        {"id": "f2", "label": "Frequenza entro 50 Hz +4% / −6% (47–52 Hz)",
         "limit": "100%", "value": pf2, "ok": None if pf2 is None else nf2 == 0},
    ]
    oks = [c["ok"] for c in checks if c["ok"] is not None]
    verdict = None if not oks else all(oks)
    out_of_norm = (counts.get("dip", 0) + counts.get("swell", 0)
                   + counts.get("interruption_short", 0) + counts.get("interruption_long", 0))
    return {"from": t0, "to": t1, "verdict": verdict, "checks": checks,
            "windows": len(means), "windows_out": len(means) - in10, "windows_out_list": out_wins[-50:],
            "events": counts, "out_of_norm": out_of_norm,
            "partial": (t1 - t0) < 7 * 86400}


# ---------- HTTP ----------

def default_range(q):
    return _range(q, 3600)


def _range(q, default_span):
    now = int(time.time()) + 1
    t1 = int(float(q.get("to", [now])[0]))
    t0 = int(float(q.get("from", [t1 - default_span])[0]))
    if t0 >= t1:
        raise ValueError("from >= to")
    return t0, t1


def handle_get(h, route, q):
    """h = request handler (send_json, send_csv). Ritorna False se la route non esiste."""
    if not os.path.exists(db.DB_PATH):
        h.send_json(503, {"error": "database tensione non ancora creato"})
        return True
    conn = db.connect(readonly=True)
    try:
        if route == "stats":
            h.send_json(200, stats(conn, *default_range(q)))
        elif route == "series":
            pts = min(MAX_POINTS, max(10, int(q.get("points", [1000])[0])))
            h.send_json(200, series(conn, *default_range(q), pts))
        elif route == "compliance":
            h.send_json(200, compliance(conn, *default_range(q)))
        elif route == "events":
            lim = min(1000, max(1, int(q.get("limit", [200])[0])))
            h.send_json(200, _events(conn, *default_range(q), lim))
        elif route == "export.csv":
            export(h, conn, *default_range(q))
        else:
            return False
        return True
    finally:
        conn.close()


def export(h, conn, t0, t1):
    cur = conn.execute("SELECT ts, voltage, freq, current, apower FROM samples "
                       "WHERE ts>=? AND ts<? ORDER BY ts", (t0, t1))
    h.send_csv(f"tensione_{t0}_{t1}.csv", "timestamp_utc,epoch,voltage_V,freq_Hz,current_A,power_W\n",
               ("".join(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(r[0]))},{r[0]},{r[1]},"
                        f"{'' if r[2] is None else r[2]},{'' if r[3] is None else r[3]},"
                        f"{'' if r[4] is None else r[4]}\n" for r in rows)
                for rows in iter(lambda: cur.fetchmany(5000), [])))


def summary(conn):
    """Ultima lettura, per /api/summary."""
    last = conn.execute("SELECT ts, voltage, freq, current, apower FROM samples "
                        "ORDER BY ts DESC LIMIT 1").fetchone()
    return dict(zip(("ts", "voltage", "freq", "current", "apower"), last)) if last else None
