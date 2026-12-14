"""API del cancello: /api/gate/<route>.

POST open    impulso al relè (apertura). Un impulso alla volta, almeno COOLDOWN_S tra due aperture.
GET  status  modalità (simulazione o reale), durata impulso, stato del relè, ultima apertura
GET  log     registro delle aperture (chi, quando, da dove, esito)
Ogni richiesta di apertura viene registrata, anche se rifiutata."""
import logging
import os
import threading
import time

from . import db, relay

COOLDOWN_S = float(os.environ.get("MHS_GATE_COOLDOWN_S", "3"))
FIELDS = ("id", "ts", "user", "via", "client", "ip", "result", "simulated", "detail")

log = logging.getLogger("gate")
_lock = threading.Lock()   # un solo impulso alla volta
_last_open = 0.0           # istante dell'ultima apertura tentata (ok o errore)


def _record(h, result, simulated=False, detail=None):
    conn = db.connect()
    try:
        cur = conn.execute(
            "INSERT INTO openings (ts, user, via, client, ip, result, simulated, detail) VALUES (?,?,?,?,?,?,?,?)",
            (int(time.time()), h.user, h.via, h.client, h.client_ip(), result, int(simulated), detail))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def _rows(conn, sql, args):
    return [dict(zip(FIELDS, r)) for r in conn.execute(
        f"SELECT {', '.join(FIELDS)} FROM openings {sql}", args)]


def last_ok(conn):
    r = _rows(conn, "WHERE result='ok' ORDER BY id DESC LIMIT 1", ())
    return r[0] if r else None


def open_gate(h):
    global _last_open
    if not _lock.acquire(blocking=False):
        _record(h, "busy")
        return h.send_json(409, {"error": "impulso già in corso"})
    try:
        wait = _last_open + COOLDOWN_S - time.time()
        if wait > 0:
            _record(h, "cooldown")
            retry = max(1, round(wait))
            return h.send_json(429, {"error": f"attendi {retry} s tra due aperture", "retry_after": retry},
                               [("Retry-After", str(retry))])
        _last_open = time.time()
        try:
            res = relay.pulse()
        except Exception as e:
            eid = _record(h, "error", relay.simulated(), str(e)[:200])
            log.error("Apertura cancello FALLITA (richiesta di %s via %s, %s): %s", h.user, h.client, h.client_ip(), e)
            return h.send_json(502, {"error": f"relè non raggiungibile: {e}", "id": eid})
        eid = _record(h, "ok", res["simulated"], res.get("warning"))
        log.info("Cancello aperto%s da %s via %s (%s)", " (SIMULAZIONE)" if res["simulated"] else "",
                 h.user, h.client, h.client_ip())
        h.send_json(200, {"ok": True, "id": eid, "ts": int(_last_open), **res})
    finally:
        _lock.release()


def handle_get(h, route, q):
    if route not in ("status", "log"):
        return False
    conn = db.connect(readonly=True)
    try:
        if route == "status":
            h.send_json(200, {"mode": relay.MODE, "simulated": relay.simulated(), "pulse_s": relay.PULSE_S,
                              "cooldown_s": COOLDOWN_S, "busy": _lock.locked(), "relay": relay.health(),
                              "last": last_ok(conn)})
        else:
            lim = min(500, max(1, int(q.get("limit", [50])[0])))
            sql, args = "", []
            if "from" in q or "to" in q:
                sql = "WHERE ts>=? AND ts<?"
                args = [int(float(q.get("from", [0])[0])), int(float(q.get("to", [time.time() + 1])[0]))]
            h.send_json(200, _rows(conn, sql + " ORDER BY id DESC LIMIT ?", (*args, lim)))
        return True
    finally:
        conn.close()


def handle_post(h, route, body):
    if route != "open":
        return False
    open_gate(h)
    return True


def summary(conn):
    """Per /api/summary."""
    return {"simulated": relay.simulated(), "last": last_ok(conn)}
