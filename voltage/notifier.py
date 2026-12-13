"""Notifiche Telegram: ogni 10 minuti invia un riepilogo se ci sono stati valori fuori
norma CEI EN 50160 (buchi, sovratensioni, interruzioni, media 10 min fuori 207–253 V).

Configurazione in telegram.env nella cartella principale (non versionato):
    TELEGRAM_TOKEN=123456:ABC...
    TELEGRAM_CHAT_ID=123456789

Uso (dalla cartella principale):
    .venv/bin/python -m voltage.notifier --chat-id   # mostra il chat id dopo aver scritto al bot
    .venv/bin/python -m voltage.notifier --test      # invia un messaggio di prova
(come servizio è avviato da main.py)
"""
import json
import logging
import os
import sys
import time

import common
from common import load_env, send, tg

from . import db

ENV_FILE = common.TELEGRAM_ENV
URL = "#tensione"
STATE_FILE = os.path.join(os.path.dirname(db.DB_PATH), "notifier_state.json")
WINDOW = 600
DELAY = 20          # secondi dopo la fine della finestra (aggregati ed eventi già scritti)
MAX_LINES = 15
NORM_TYPES = ("dip", "swell", "interruption")
LABELS = {"dip": "Buco di tensione", "swell": "Sovratensione",
          "interruption_short": "Interruzione breve", "interruption_long": "Interruzione lunga"}

log = logging.getLogger("voltage.notifier")


def hm(ts, sec=True):
    return time.strftime("%H:%M:%S" if sec else "%H:%M", time.localtime(ts))


def dur(s):
    return f"{s} s" if s < 60 else f"{s // 60} min {s % 60} s" if s < 3600 else f"{s // 3600} h {s % 3600 // 60} min"


def fmt_v(v):
    return f"{v:.1f}".replace(".", ",")


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def save_state(st):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, STATE_FILE)


def collect(conn, st, window_end):
    """Raccoglie le novità fuori norma: eventi nuovi (per id) e medie 10 min fuori fascia."""
    lines = []
    max_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]
    now = int(time.time())
    q = ("SELECT id, type, start, end, extreme FROM events WHERE id > ? AND id <= ? AND type IN (%s) "
         "ORDER BY id" % ",".join("?" * len(NORM_TYPES)))
    for eid, typ, start, end, ext in conn.execute(q, (st["last_event_id"], max_id, *NORM_TYPES)):
        d = (end if end is not None else now) - start + 1
        if typ == "interruption":
            typ = "interruption_short" if d <= db.SHORT_INTERRUPTION_S else "interruption_long"
        line = f"• {LABELS[typ]} alle {hm(start)}, {dur(d)}{' (in corso)' if end is None else ''}"
        if ext is not None:
            line += f", {'max' if typ == 'swell' else 'min'} {fmt_v(ext)} V"
        lines.append(line)

    for w, mean in conn.execute(
            "SELECT (ts/?)*? w, SUM(vsum)/SUM(n) FROM minutes WHERE ts>=? AND ts<? "
            "GROUP BY w HAVING SUM(n) >= 300", (WINDOW, WINDOW, st["last_window"], window_end)):
        if not (db.V_LOW <= mean <= db.V_HIGH):
            lines.append(f"• Media 10 min {hm(w, False)}–{hm(w + WINDOW, False)}: "
                         f"{fmt_v(mean)} V (fuori 207–253 V)")
    return lines, max_id


def build_message(lines, w0, w1):
    head = f"⚠️ Tensione fuori norma CEI EN 50160 ({hm(w0, False)}–{hm(w1, False)})"
    body = lines[:MAX_LINES]
    if len(lines) > MAX_LINES:
        body.append(f"… e altri {len(lines) - MAX_LINES}")
    return "\n".join([head, *body, "", common.local_url(URL)])


def run(stop):
    warned = False
    while not stop.is_set():
        try:
            cfg = load_env()
            if not common.telegram_ready(cfg):
                if not warned:
                    log.info("Telegram non configurato (%s): notifiche disattivate", ENV_FILE)
                    warned = True
                stop.wait(60)
                continue
            warned = False
            now = time.time()
            window_end = int(now - DELAY) // WINDOW * WINDOW
            conn = db.connect(readonly=True)
            try:
                st = load_state()
                if st is None:  # primo avvio: non notificare lo storico
                    st = {"last_event_id": conn.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0],
                          "last_window": window_end}
                    save_state(st)
                    log.info("Avvio notifiche Telegram")
                if window_end > st["last_window"]:
                    lines, max_id = collect(conn, st, window_end)
                    if lines:
                        send(cfg, build_message(lines, st["last_window"], window_end))
                        log.info("Notifica inviata (%d righe)", len(lines))
                    # lo stato avanza solo dopo un invio riuscito (altrimenti si riprova)
                    st = {"last_event_id": max_id, "last_window": window_end}
                    save_state(st)
            finally:
                conn.close()
        except Exception as e:  # rete, Telegram, DB occupato: riprova al giro successivo
            log.warning("Errore: %s", e)
        nxt = (int(time.time() - DELAY) // WINDOW + 1) * WINDOW + DELAY
        stop.wait(max(5, min(60, nxt - time.time())))


def main():
    cfg = load_env()
    if "--chat-id" in sys.argv:
        if not cfg.get("TELEGRAM_TOKEN"):
            sys.exit(f"Inserisci TELEGRAM_TOKEN in {ENV_FILE}")
        chats = {}
        for u in tg(cfg["TELEGRAM_TOKEN"], "getUpdates"):
            m = u.get("message") or u.get("channel_post") or {}
            c = m.get("chat")
            if c:
                chats[c["id"]] = c.get("username") or c.get("title") or c.get("first_name")
        if not chats:
            sys.exit("Nessun messaggio trovato: scrivi /start al bot su Telegram e riprova")
        for cid, name in chats.items():
            print(f"chat id {cid}  ({name})")
    elif "--test" in sys.argv:
        send(cfg, f"✅ Casa · tensione: notifiche Telegram attive.\n{common.local_url(URL)}")
        print("Messaggio di prova inviato")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
