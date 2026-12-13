"""Previsione di produzione e notifiche.

- ogni 30 minuti scarica la previsione meteo a 15 minuti (Open-Meteo) nella tabella weather;
- ricalibra il modello dell'impianto ogni 7 giorni (alle 3 di notte) o se manca;
- salva le istantanee giornaliere della previsione (sera prima, mattino) per valutarne l'accuratezza;
- invia su Telegram il piano del giorno alle 7:00 e quello di domani alle 20:00.

Uso (dalla cartella principale):
    .venv/bin/python -m ftv.forecast --print   # stampa previsione e piano senza inviare nulla
    .venv/bin/python -m ftv.forecast --test    # invia subito il messaggio del mattino su Telegram
(come servizio è avviato da main.py)"""
import datetime as dt
import logging
import os
import subprocess
import sys
import time

import common
from common import send

from . import calibrate, db, planner, weather

ENV_FILE = common.TELEGRAM_ENV
URL = "#fotovoltaico/previsione"
FETCH_EVERY = 1800
RECALIBRATE_DAYS = 7
MORNING = os.environ.get("FTV_NOTIFY_MORNING", "07:00")
EVENING = os.environ.get("FTV_NOTIFY_EVENING", "20:00")
DAYS_IT = ["lun", "mar", "mer", "gio", "ven", "sab", "dom"]

log = logging.getLogger("ftv.forecast")


# ---------- Telegram ----------

def load_env():
    cfg = common.load_env()
    return cfg if common.telegram_ready(cfg) else None


def kwh(wh):
    return f"{wh / 1000:.1f}".replace(".", ",")


def message(res, offset):
    days = [d for d in res["days"] if d["offset"] == offset]
    if not days:
        return None
    d = days[0]
    date = dt.date.fromisoformat(d["date"])
    when = "oggi" if offset == 0 else "domani"
    lines = [f"☀️ Fotovoltaico {when} ({DAYS_IT[date.weekday()]} {date.day:02d}/{date.month:02d}): "
             f"stimati {kwh(d['p50_wh'])} kWh ({kwh(d['p10_wh'])}–{kwh(d['p90_wh'])}), cielo {d['sky']}"]
    if d["p50_wh"] > 300:
        lines.append(f"Picco previsto verso le {planner.fmt_hm(d['peak']['ts'])} (~{d['peak']['w'] / 1000:.1f} kW)".replace(".", ","))
    for p in d["plan"]:
        tom = p.get("tomorrow")
        later = f" · meglio domani alle {planner.fmt_hm(tom['start'])} (solare {tom['solar_pct']}%)" if tom else ""
        if p.get("status") == "low":
            lines.append(f"• {p['name']}: surplus solare insufficiente{later}")
            continue
        if p.get("status") != "ok":
            lines.append(f"• {p['name']}: {p.get('status')}{later}")
            continue
        win = ""
        if p["window"][1] > p["window"][0]:
            win = f" (avvio ok tra {planner.fmt_hm(p['window'][0])} e {planner.fmt_hm(p['window'][1])})"
        lines.append(f"• {p['name']}: {planner.fmt_hm(p['start'])}–{planner.fmt_hm(p['end'])}, "
                     f"solare {p['solar_pct']}%{win}{later}")
    if offset == 0 and res.get("advice"):
        lines.append(res["advice"])
    lines.append(common.local_url(URL))
    return "\n".join(lines)


# ---------- servizio ----------

def store_weather(conn, rows):
    now = int(time.time())
    conn.executemany("INSERT OR REPLACE INTO weather VALUES (?,?,?,?,?,?,?)",
                     [(ts, w["ghi"], w["dni"], w["dhi"], w["temp"], w["cloud"], now) for ts, w in rows.items()])
    db.meta_set(conn, "weather_fetched", now)
    conn.commit()


def snapshots(conn, res):
    """Salva la previsione del giorno: 'dayahead' dalle 18 del giorno prima, 'morning' tra le 6 e le 10."""
    h = dt.datetime.now().hour
    for d in res["days"]:
        kind = "dayahead" if d["offset"] == 1 and h >= 18 else "morning" if d["offset"] == 0 and 6 <= h < 10 else None
        if kind and not conn.execute("SELECT 1 FROM forecast_daily WHERE date=? AND kind=?", (d["date"], kind)).fetchone():
            conn.execute("INSERT INTO forecast_daily VALUES (?,?,?,?,?,?)",
                         (d["date"], kind, int(time.time()), d["p10_wh"], d["p50_wh"], d["p90_wh"]))
    conn.commit()


def need_calibration():
    m = calibrate.load_model()
    if not m:
        return True
    old = time.time() - m.get("calibrated_at", 0) > RECALIBRATE_DAYS * 86400
    return old and dt.datetime.now().hour == 3


def due(conn, key, hhmm):
    """True una volta al giorno dopo l'orario hhmm (entro 2 ore, per non inviare messaggi vecchi)."""
    now = dt.datetime.now()
    h, m = map(int, hhmm.split(":"))
    t = now.replace(hour=h, minute=m, second=0, microsecond=0)
    today = now.date().isoformat()
    if t <= now < t + dt.timedelta(hours=2) and db.meta_get(conn, key) != today:
        return True
    return False


def notify(conn, offset, key):
    cfg = load_env()
    db.meta_set(conn, key, dt.date.today().isoformat())
    conn.commit()
    if not cfg:
        return
    msg = message(planner.build(conn), offset)
    if msg:
        send(cfg, msg)
        log.info("Notifica inviata (%s)", "oggi" if offset == 0 else "domani")


def run_calibration(stop):
    """Calibrazione in un processo separato (calcolo pesante: non deve rallentare gli altri thread)."""
    p = subprocess.Popen([sys.executable, "-m", "ftv.calibrate"], cwd=common.ROOT)
    while p.poll() is None:
        if stop.wait(1):
            p.terminate()
            p.wait(30)
            return
    if p.returncode:
        log.warning("Calibrazione terminata con codice %s", p.returncode)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    conn = db.connect()
    if "--print" in sys.argv or "--test" in sys.argv:
        store_weather(conn, weather.forecast())
        res = planner.build(conn)
        for off in (0, 1):
            m = message(res, off)
            print(m, "\n")
        if "--test" in sys.argv:
            cfg = load_env()
            if not cfg:
                sys.exit(f"Telegram non configurato: {ENV_FILE}")
            send(cfg, message(res, 0))
            print("Inviato.")
        return
    sys.exit(__doc__)


def run(stop):
    conn = db.connect()
    log.info("Avvio previsione (coordinate %.2f, %.2f; Telegram %s)", weather.LAT, weather.LON,
             "attivo" if load_env() else "non configurato")
    next_fetch = next_calib = 0
    while not stop.is_set():
        try:
            if time.time() >= next_calib and need_calibration():
                next_calib = time.time() + 3600   # in caso di errore riprova tra un'ora
                log.info("Calibrazione del modello...")
                run_calibration(stop)
            if time.time() >= next_fetch:
                store_weather(conn, weather.forecast())
                snapshots(conn, planner.build(conn))
                next_fetch = time.time() + FETCH_EVERY
            if due(conn, "notify_morning", MORNING):
                notify(conn, 0, "notify_morning")
            if due(conn, "notify_evening", EVENING):
                notify(conn, 1, "notify_evening")
        except Exception as e:
            log.warning("Errore: %s", e)
            next_fetch = min(next_fetch, time.time() + 300)
        stop.wait(30)
    conn.close()


if __name__ == "__main__":
    main()
