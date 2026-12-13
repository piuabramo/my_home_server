#!/usr/bin/env python3
"""Copia i dati dei vecchi servizi (../voltage_meter, ../ftv_meater) in data/.

I database si copiano con l'API di backup di SQLite (copia coerente anche col WAL).
Senza --force non sovrascrive i file già presenti.

Uso: .venv/bin/python migrate_data.py [--force] [--with-telegram]
    --force          sovrascrive i dati già presenti in data/
    --with-telegram  copia anche telegram.env (se qui non c'è ancora)
Al passaggio definitivo lo lancia install-system.sh dopo aver fermato i vecchi servizi."""
import os
import shutil
import sqlite3
import sys

import common

PARENT = os.path.dirname(common.ROOT)
FILES = [  # (origine, destinazione relativa a data/)
    ("voltage_meter/data/voltage.db", "voltage/voltage.db"),
    ("voltage_meter/data/notifier_state.json", "voltage/notifier_state.json"),
    ("ftv_meater/data/ftv.db", "ftv/ftv.db"),
    ("ftv_meater/data/model.json", "ftv/model.json"),
    ("ftv_meater/data/appliances.json", "ftv/appliances.json"),
]


def copy_db(src, dst):
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(dst + ext):
            os.remove(dst + ext)
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
    d = sqlite3.connect(dst)
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()


def main():
    force = "--force" in sys.argv
    for src, dst in FILES:
        src, dst = os.path.join(PARENT, src), common.data_path(dst)
        if not os.path.exists(src):
            print(f"manca      {src}")
            continue
        if os.path.exists(dst) and not force:
            print(f"esiste già {dst} (usa --force per sovrascrivere)")
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if src.endswith(".db"):
            copy_db(src, dst)
        else:
            shutil.copy2(src, dst)
        print(f"copiato    {src} -> {dst}")

    env_src = os.path.join(PARENT, "voltage_meter", "telegram.env")
    if not os.path.exists(common.TELEGRAM_ENV) and os.path.exists(env_src) and "--with-telegram" in sys.argv:
        shutil.copy2(env_src, common.TELEGRAM_ENV)
        os.chmod(common.TELEGRAM_ENV, 0o600)
        print(f"copiato    {env_src} -> {common.TELEGRAM_ENV}")


if __name__ == "__main__":
    main()
