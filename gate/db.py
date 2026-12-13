"""Registro delle aperture del cancello (data/gate/gate.db)."""
import os
import sqlite3

import common

DB_PATH = os.environ.get("GATE_DB", common.data_path("gate", "gate.db"))

SCHEMA = """
-- Ogni richiesta di apertura, riuscita o no.
-- result: ok | error | busy (impulso già in corso) | cooldown (troppo presto dopo la precedente)
CREATE TABLE IF NOT EXISTS openings (
    id        INTEGER PRIMARY KEY,
    ts        INTEGER NOT NULL,     -- epoch s
    user      TEXT NOT NULL,
    via       TEXT NOT NULL,        -- session (browser) | token (app)
    client    TEXT,                 -- nome del token, o "browser"
    ip        TEXT,
    result    TEXT NOT NULL,
    simulated INTEGER NOT NULL DEFAULT 0,
    detail    TEXT
);
CREATE INDEX IF NOT EXISTS openings_ts ON openings(ts);
"""


def connect(readonly=False):
    if readonly:
        return sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10)
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn
