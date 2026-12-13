"""Legge ogni secondo la tensione dallo Shelly (PM Mini Gen3) e la salva su SQLite."""
import json
import logging
import os
import time
import urllib.request

from . import db

SHELLY_HOST = os.environ.get("VM_SHELLY", "192.168.178.96")
URL = f"http://{SHELLY_HOST}/rpc/PM1.GetStatus?id=0"
SYS_URL = f"http://{SHELLY_HOST}/rpc/Sys.GetStatus"
BOOT_CHECK_EVERY = 600
INTERVAL = 1.0
COMMIT_EVERY = int(os.environ.get("VM_COMMIT_EVERY", "5"))  # secondi: riduce le scritture su SD

log = logging.getLogger("voltage.collector")


def read_shelly():
    with urllib.request.urlopen(URL, timeout=0.8) as r:
        d = json.load(r)
    return d["voltage"], d.get("freq"), d.get("current"), d.get("apower")


def check_boot(conn):
    """Registra l'istante di avvio dello Shelly: se cambia, lo Shelly si è riavviato
    (tipicamente per mancanza di alimentazione = interruzione di rete)."""
    try:
        with urllib.request.urlopen(SYS_URL, timeout=2) as r:
            uptime = json.load(r)["uptime"]
    except Exception as e:
        log.warning("Sys.GetStatus fallita: %s", e)
        return False
    boot = int(time.time() - uptime)
    known = db.meta_get(conn, "shelly_boot")
    if known is None or abs(boot - known) > 10:
        conn.execute("INSERT OR IGNORE INTO reboots VALUES (?)", (boot,))
        db.meta_set(conn, "shelly_boot", boot)
        if known is not None:
            log.warning("Shelly riavviato alle %s", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(boot)))
    return True


def run(stop):
    """Ciclo di lettura; termina quando l'evento stop (threading.Event) è impostato."""
    conn = db.connect()
    # Ricostruisce gli aggregati mancanti (es. dopo un riavvio)
    last_min = conn.execute("SELECT COALESCE(MAX(ts), 0) FROM minutes").fetchone()[0]
    db.rollup(conn, last_min, int(time.time()) + 60)
    boot_checked = time.time() if check_boot(conn) else 0
    db.process_events(conn)
    conn.commit()
    log.info("Avvio: Shelly %s, DB %s", SHELLY_HOST, db.DB_PATH)

    pending = 0
    errors = 0
    last_minute = int(time.time()) // 60
    next_tick = time.time()
    while not stop.is_set():
        ts = int(next_tick)
        try:
            v, f, c, p = read_shelly()
            conn.execute("INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?)", (ts, v, f, c, p))
            pending += 1
            if errors:
                log.info("Shelly di nuovo raggiungibile dopo %d errori", errors)
                errors = 0
                boot_checked = 0  # verifica subito se si è riavviato
            if time.time() - boot_checked > BOOT_CHECK_EVERY and check_boot(conn):
                boot_checked = time.time()
        except Exception as e:  # rete, timeout, JSON...
            errors += 1
            if errors in (1, 10) or errors % 300 == 0:
                log.warning("Lettura fallita (%d consecutive): %s", errors, e)

        minute = ts // 60
        if minute != last_minute:
            db.rollup(conn, last_minute * 60, minute * 60)
            last_minute = minute
            pending = COMMIT_EVERY  # forza commit
        if pending >= COMMIT_EVERY:
            db.process_events(conn)
            conn.commit()
            pending = 0

        next_tick += INTERVAL
        delay = next_tick - time.time()
        if delay > 0:
            stop.wait(delay)
        else:  # in ritardo (es. timeout): riallinea al secondo successivo
            next_tick = float(int(time.time()) + 1)
            stop.wait(max(0, next_tick - time.time()))

    db.rollup(conn, last_minute * 60, int(time.time()) + 60)
    db.process_events(conn)
    conn.commit()
    conn.close()
    log.info("Arresto")
