"""Sincronizza lo storico a 5 minuti del Datamanager nella tabella archive.
Al primo avvio importa tutto lo storico disponibile (circa un anno), poi
ogni 10 minuti scarica gli ultimi due giorni."""
import datetime as dt
import logging
import os
import time

from . import db, fronius

SYNC_EVERY = int(os.environ.get("FTV_ARCHIVE_EVERY", "600"))
WINDOW_DAYS = 14          # l'API accetta al massimo 16 giorni per richiesta
EMPTY_STOP = 3            # finestre vuote consecutive dopo cui lo storico è finito
PAUSE = 10                # pausa tra le richieste del backfill (non sovraccaricare il Datamanager)
COLS = ("pac", "wh", "uac", "iac", "udc1", "idc1", "udc2", "idc2", "temp")

log = logging.getLogger("ftv.archive")


def store(conn, rows, errors):
    conn.executemany(
        f"INSERT OR REPLACE INTO archive (ts, {', '.join(COLS)}) VALUES (?{', ?' * len(COLS)})",
        [(ts, *(r.get(c) for c in COLS)) for ts, r in rows.items()])
    for ts, code, detail in errors:
        if not conn.execute("SELECT 1 FROM events WHERE type='error' AND start=?", (ts,)).fetchone():
            conn.execute("INSERT INTO events (type, start, end, code, detail) VALUES ('error',?,?,?,?)",
                         (ts, ts, code, detail))
    conn.commit()


def fetch(conn, start, end):
    rows, errors = fronius.archive(start, end)
    store(conn, rows, errors)
    return len(rows)


def local_midnight(d):
    return dt.datetime.combine(d, dt.time()).astimezone()


def backfill(conn, stop):
    """Scorre all'indietro a finestre di 14 giorni finché lo storico non finisce.
    Riprende da dove era arrivato se il servizio viene riavviato."""
    if db.meta_get(conn, "backfill_done"):
        return
    pos = db.meta_get(conn, "backfill_pos")
    day = dt.date.fromisoformat(pos) if pos else dt.date.today() + dt.timedelta(days=1)
    empty = int(db.meta_get(conn, "backfill_empty", 0))
    log.info("Importazione storico dal Datamanager (da %s all'indietro)", day)
    while not stop.is_set() and empty < EMPTY_STOP:
        start = day - dt.timedelta(days=WINDOW_DAYS)
        try:
            # finestre sovrapposte di un giorno: il Datamanager sposta la richiesta di 1-2 ore
            n = fetch(conn, local_midnight(start), local_midnight(day + dt.timedelta(days=1)))
        except Exception as e:
            log.warning("Backfill %s..%s fallito: %s (riprovo)", start, day, e)
            stop.wait(60)
            continue
        log.info("Storico %s..%s: %d intervalli", start, day, n)
        empty = 0 if n else empty + 1
        day = start
        db.meta_set(conn, "backfill_pos", day.isoformat())
        db.meta_set(conn, "backfill_empty", empty)
        conn.commit()
        stop.wait(PAUSE)
    if empty >= EMPTY_STOP:
        first = conn.execute("SELECT MIN(ts) FROM archive").fetchone()[0]
        db.meta_set(conn, "backfill_done", int(time.time()))
        conn.commit()
        log.info("Importazione completata, storico dal %s",
                 time.strftime("%Y-%m-%d", time.localtime(first)) if first else "—")


def run(stop):
    conn = db.connect()
    next_sync = 0
    while not stop.is_set():
        if time.time() >= next_sync:
            try:
                today = dt.date.today()
                n = fetch(conn, local_midnight(today - dt.timedelta(days=1)),
                          local_midnight(today + dt.timedelta(days=1)))
                db.meta_set(conn, "archive_sync", int(time.time()))
                conn.commit()
                log.debug("Sincronizzati %d intervalli", n)
                next_sync = time.time() + SYNC_EVERY
            except Exception as e:
                log.warning("Sincronizzazione fallita: %s", e)
                next_sync = time.time() + 120
            backfill(conn, stop)  # no-op quando già completato
        stop.wait(1)
    conn.close()
