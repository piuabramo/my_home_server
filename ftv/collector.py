"""Legge i dati in tempo reale dell'inverter Fronius e li salva su SQLite.
Di giorno ogni 5 s (il Datamanager risponde in ~1 s), di notte ogni 30 s."""
import json
import logging
import os
import time

from . import db, fronius

INTERVAL = float(os.environ.get("FTV_INTERVAL", "5"))
IDLE_INTERVAL = 30.0
INFO_EVERY = 600
UNREACHABLE_AFTER = 60  # secondi senza risposta prima di registrare un evento

log = logging.getLogger("ftv.collector")


def open_event(conn, typ, ts, code=None, detail=None):
    conn.execute("INSERT INTO events (type, start, code, detail) VALUES (?,?,?,?)",
                 (typ, ts, code, detail))


def close_events(conn, typ, ts):
    conn.execute("UPDATE events SET end=? WHERE type=? AND end IS NULL", (ts, typ))


def run(stop):
    conn = db.connect()
    log.info("Avvio: inverter %s, DB %s", fronius.HOST, db.DB_PATH)

    info_at = 0
    last_ok = time.time()
    errors = 0
    row = conn.execute("SELECT code FROM events WHERE type='error' AND end IS NULL").fetchone()
    cur_err = row[0] if row else 0
    while not stop.is_set():
        t_start = time.time()
        ts = int(t_start)
        producing = False
        try:
            r = fronius.realtime()
            conn.execute("INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (ts, r["pac"], r["uac"], r["iac"], r["fac"], r["udc"], r["idc"],
                          r["day_wh"], r["total_wh"], r["status"], r["err"]))
            producing = r["status"] != -1
            if errors:
                log.info("Datamanager di nuovo raggiungibile dopo %d errori", errors)
                close_events(conn, "unreachable", ts)
                errors = 0
            last_ok = t_start
            err = r["err"] or 0
            if err != cur_err:
                if cur_err:
                    close_events(conn, "error", ts)
                if err:
                    log.warning("Errore inverter %s (stato %s)", err, r["status"])
                    open_event(conn, "error", ts, err, f"StatusCode {r['status']}")
                cur_err = err
            if t_start - info_at > INFO_EVERY:
                inf = fronius.info()
                if inf:
                    db.meta_set(conn, "info", json.dumps(inf))
                    info_at = t_start
            conn.commit()
        except Exception as e:  # rete, timeout, JSON...
            errors += 1
            if errors in (1, 10) or errors % 100 == 0:
                log.warning("Lettura fallita (%d consecutive): %s", errors, e)
            if t_start - last_ok > UNREACHABLE_AFTER and not conn.execute(
                    "SELECT 1 FROM events WHERE type='unreachable' AND end IS NULL").fetchone():
                open_event(conn, "unreachable", int(last_ok) + 1, detail=str(e)[:200])
                conn.commit()

        period = INTERVAL if producing else IDLE_INTERVAL
        stop.wait(max(0, period - (time.time() - t_start)))
    conn.close()
    log.info("Arresto")
