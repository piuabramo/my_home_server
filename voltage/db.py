"""Schema e helper SQLite condivisi tra collector e server."""
import os
import sqlite3

import common

DB_PATH = os.environ.get("VM_DB", common.data_path("voltage", "voltage.db"))

# ---- CEI EN 50160 (bassa tensione) ----
V_NOMINAL = 230.0
V_LOW = V_NOMINAL * 0.90        # 207 V    -10%  (soglia buco di tensione)
V_HIGH = V_NOMINAL * 1.10       # 253 V    +10%  (soglia sovratensione)
V_LOW_ABS = V_NOMINAL * 0.85    # 195.5 V  -15%  (limite per il 100% delle medie 10 min)
V_INTERRUPT = V_NOMINAL * 0.05  # 11.5 V   <5%   = interruzione
RVC_STEP = V_NOMINAL * 0.05     # 11.5 V   variazione rapida tra due campioni
F_NOMINAL = 50.0
F1 = (49.5, 50.5)               # ±1%       per il 99.5% dell'anno
F2 = (47.0, 52.0)               # +4%/-6%   per il 100% del tempo
GAP_S = 5                       # buco nei dati oltre cui si registra un evento
SHORT_INTERRUPTION_S = 180      # interruzione breve <= 3 min, lunga > 3 min

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    ts       INTEGER PRIMARY KEY,   -- epoch secondi (UTC)
    voltage  REAL NOT NULL,
    freq     REAL,
    current  REAL,
    apower   REAL
);
-- Aggregati al minuto (per interrogare in fretta intervalli lunghi)
CREATE TABLE IF NOT EXISTS minutes (
    ts     INTEGER PRIMARY KEY,     -- inizio minuto
    n      INTEGER NOT NULL,
    vsum   REAL NOT NULL,
    vsumsq REAL NOT NULL,
    vmin   REAL NOT NULL,
    tmin   INTEGER NOT NULL,
    vmax   REAL NOT NULL,
    tmax   INTEGER NOT NULL,
    nlow   INTEGER NOT NULL,        -- campioni < V_LOW
    nhigh  INTEGER NOT NULL,        -- campioni > V_HIGH
    fsum   REAL
);
-- Eventi di qualità: dip (buco), swell (sovratensione), interruption, gap (dati assenti),
-- rvc (variazione rapida). end NULL = evento in corso.
CREATE TABLE IF NOT EXISTS events (
    id       INTEGER PRIMARY KEY,
    type     TEXT NOT NULL,
    start    INTEGER NOT NULL,
    end      INTEGER,
    extreme  REAL,
    n        INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS events_start ON events(start);
-- Avvii dello Shelly (boot = unixtime - uptime): servono a riconoscere le interruzioni
CREATE TABLE IF NOT EXISTS reboots (boot_ts INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value);
"""

MINUTE_EXTRA_COLS = ("nf", "nf1", "nf2")  # campioni di frequenza, fuori ±1%, fuori +4/-6%


def connect(readonly=False):
    if readonly:
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10)
    else:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        conn = sqlite3.connect(DB_PATH, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(SCHEMA)
        _migrate(conn)
    return conn


def _migrate(conn):
    cols = {r[1] for r in conn.execute("PRAGMA table_info(minutes)")}
    missing = [c for c in MINUTE_EXTRA_COLS if c not in cols]
    for c in missing:
        conn.execute(f"ALTER TABLE minutes ADD COLUMN {c} INTEGER NOT NULL DEFAULT 0")
    if missing:  # ricalcola gli aggregati esistenti con le nuove colonne
        rollup(conn, 0, 1 << 40)
    conn.commit()


def meta_get(conn, key, default=None):
    r = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return r[0] if r else default


def meta_set(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, value))


def rollup(conn, start, end):
    """Ricalcola gli aggregati al minuto per i minuti in [start, end)."""
    start -= start % 60
    conn.execute(
        f"""
        INSERT OR REPLACE INTO minutes (ts, n, vsum, vsumsq, vmin, tmin, vmax, tmax,
                                        nlow, nhigh, fsum, nf, nf1, nf2)
        SELECT m, n, vsum, vsumsq, vmin,
               (SELECT ts FROM samples WHERE ts >= m AND ts < m+60 ORDER BY voltage ASC, ts LIMIT 1),
               vmax,
               (SELECT ts FROM samples WHERE ts >= m AND ts < m+60 ORDER BY voltage DESC, ts LIMIT 1),
               nlow, nhigh, fsum, nf, nf1, nf2
        FROM (
            SELECT (ts/60)*60 AS m, COUNT(*) n, SUM(voltage) vsum, SUM(voltage*voltage) vsumsq,
                   MIN(voltage) vmin, MAX(voltage) vmax,
                   SUM(voltage < {V_LOW}) nlow, SUM(voltage > {V_HIGH}) nhigh, SUM(freq) fsum,
                   COUNT(freq) nf,
                   COALESCE(SUM(freq < {F1[0]} OR freq > {F1[1]}), 0) nf1,
                   COALESCE(SUM(freq < {F2[0]} OR freq > {F2[1]}), 0) nf2
            FROM samples WHERE ts >= ? AND ts < ? GROUP BY m
        )
        """,
        (start, end),
    )


def _level(v):
    if v < V_INTERRUPT:
        return "interruption"
    if v < V_LOW:
        return "dip"
    if v > V_HIGH:
        return "swell"
    return None


def process_events(conn):
    """Analizza i campioni non ancora elaborati e aggiorna la tabella events.
    Incrementale e ripristinabile: lo stato è nel DB (meta.events_ts + evento aperto)."""
    last = meta_get(conn, "events_ts")
    if last is None:
        last = (conn.execute("SELECT MIN(ts) FROM samples").fetchone()[0] or 1) - 1
    prev = conn.execute("SELECT ts, voltage FROM samples WHERE ts=?", (last,)).fetchone()
    op = conn.execute("SELECT id, type, extreme, n FROM events "
                      "WHERE end IS NULL AND type IN ('dip','swell','interruption')").fetchone()
    op = list(op) if op else None  # evento di livello aperto: [id, type, extreme, n]

    def close(end_ts):
        nonlocal op
        if op:
            conn.execute("UPDATE events SET end=?, extreme=?, n=? WHERE id=?",
                         (end_ts, op[2], op[3], op[0]))
            op = None

    for ts, v in conn.execute("SELECT ts, voltage FROM samples WHERE ts>? ORDER BY ts",
                              (last,)).fetchall():
        if prev and ts - prev[0] > GAP_S:
            close(prev[0])
            boot = conn.execute("SELECT 1 FROM reboots WHERE boot_ts BETWEEN ? AND ?",
                                (prev[0] - 2, ts + 2)).fetchone()
            conn.execute("INSERT INTO events (type, start, end, n) VALUES (?,?,?,?)",
                         ("interruption" if boot else "gap", prev[0] + 1, ts - 1, ts - prev[0] - 1))
            prev = None
        lvl = _level(v)
        if op and op[1] != lvl:
            close(prev[0] if prev else ts - 1)
        if lvl:
            if op:
                op[2] = max(op[2], v) if lvl == "swell" else min(op[2], v)
                op[3] += 1
            else:
                cur = conn.execute("INSERT INTO events (type, start, extreme) VALUES (?,?,?)",
                                   (lvl, ts, v))
                op = [cur.lastrowid, lvl, v, 1]
        elif prev and _level(prev[1]) is None and abs(v - prev[1]) >= RVC_STEP:
            conn.execute("INSERT INTO events (type, start, end, extreme) VALUES ('rvc',?,?,?)",
                         (ts, ts, round(v - prev[1], 1)))
        prev = (ts, v)
        last = ts
    if op:  # resta aperto: salva estremo e conteggio aggiornati
        conn.execute("UPDATE events SET extreme=?, n=? WHERE id=?", (op[2], op[3], op[0]))
    meta_set(conn, "events_ts", last)
