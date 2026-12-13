"""Schema e helper SQLite condivisi tra collector, archive e server."""
import json
import os
import sqlite3
import time

import common

DB_PATH = os.environ.get("FTV_DB", common.data_path("ftv", "ftv.db"))
ARCHIVE_STEP = 300  # il Datamanager registra un valore ogni 5 minuti

SCHEMA = """
-- Letture in tempo reale (GetInverterRealtimeData, ogni 5 s di giorno, 30 s di notte)
CREATE TABLE IF NOT EXISTS samples (
    ts       INTEGER PRIMARY KEY,   -- epoch secondi (UTC)
    pac      REAL NOT NULL,         -- potenza AC immessa (W)
    uac      REAL, iac REAL, fac REAL,
    udc      REAL, idc REAL,
    day_wh   REAL, total_wh REAL,   -- contatori dell'inverter
    status   INTEGER,               -- StatusCode Fronius (7 = in produzione); -1 = inverter non attivo
    err      INTEGER                -- ErrorCode
);
-- Storico a 5 minuti scaricato dal Datamanager (GetArchiveData). ts = inizio intervallo.
CREATE TABLE IF NOT EXISTS archive (
    ts    INTEGER PRIMARY KEY,
    pac   REAL,                     -- potenza media (W)
    wh    REAL,                     -- energia prodotta nell'intervallo (Wh)
    uac   REAL, iac REAL,
    udc1  REAL, idc1 REAL, udc2 REAL, idc2 REAL,
    temp  REAL                      -- temperatura stadio di potenza (°C)
);
-- Eventi: error (codice errore inverter), unreachable (Datamanager non raggiungibile).
-- end NULL = in corso.
CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY,
    type    TEXT NOT NULL,
    start   INTEGER NOT NULL,
    end     INTEGER,
    code    INTEGER,
    detail  TEXT
);
CREATE INDEX IF NOT EXISTS events_start ON events(start);
-- Previsione meteo Open-Meteo a 15 minuti (ts = inizio intervallo), aggiornata ogni 30 minuti
CREATE TABLE IF NOT EXISTS weather (
    ts      INTEGER PRIMARY KEY,
    ghi     REAL, dni REAL, dhi REAL,   -- radiazione globale, diretta normale, diffusa (W/m²)
    temp    REAL, cloud REAL,           -- °C, copertura nuvolosa %
    fetched INTEGER NOT NULL
);
-- Istantanee della previsione giornaliera per misurarne l'accuratezza:
-- kind = 'dayahead' (la sera prima) o 'morning' (alle 7 del giorno stesso)
CREATE TABLE IF NOT EXISTS forecast_daily (
    date    TEXT NOT NULL,
    kind    TEXT NOT NULL,
    created INTEGER NOT NULL,
    p10 REAL, p50 REAL, p90 REAL,       -- Wh
    PRIMARY KEY (date, kind)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value);
"""


def connect(readonly=False):
    if readonly:
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10)
    else:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        conn = sqlite3.connect(DB_PATH, timeout=30)
        for attempt in range(10):  # più processi possono aprire il DB nello stesso istante
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.executescript(SCHEMA)
                conn.commit()
                break
            except sqlite3.OperationalError:
                if attempt == 9:
                    raise
                time.sleep(1)
        conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def meta_get(conn, key, default=None):
    r = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return r[0] if r else default


def meta_set(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, value))


def meta_json(conn, key, default=None):
    v = meta_get(conn, key)
    return json.loads(v) if v else default
