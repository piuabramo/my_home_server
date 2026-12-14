"""Comando del relè del cancello: un impulso (contatto chiuso per PULSE_S secondi) = apertura.

Unico punto che parla con l'hardware. Modalità (MHS_GATE_MODE):
  simulation  nessun dispositivo: attende la durata dell'impulso e lo registra nel log (default)
  shelly      Shelly Gen2+ (es. Shelly 1 Mini Gen3) via RPC HTTP sulla rete di casa

Shelly: l'impulso è  Switch.Set?id=<ID>&on=true&toggle_after=<PULSE_S>. toggle_after fa spegnere il relè allo
Shelly stesso: il contatto si riapre anche se la rete o questo server cadono a metà impulso. Prima si controlla
che il relè sia aperto (mai un impulso sopra un contatto già chiuso); dopo, che si sia riaperto (se no lo si
spegne esplicitamente). Una richiesta senza risposta NON viene ripetuta: l'impulso potrebbe essere già partito.
Se lo Shelly ha la password (consigliato) serve MHS_GATE_SHELLY_PASSWORD: digest HTTP SHA-256, utente "admin"."""
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

MODE = os.environ.get("MHS_GATE_MODE", "simulation")
PULSE_S = float(os.environ.get("MHS_GATE_PULSE_S", "0.5"))
MODES = ("simulation", "shelly")

SHELLY_HOST = os.environ.get("MHS_GATE_SHELLY_HOST", "")
SHELLY_ID = int(os.environ.get("MHS_GATE_SHELLY_ID", "0"))
SHELLY_PASSWORD = os.environ.get("MHS_GATE_SHELLY_PASSWORD") or None
TIMEOUT_S = float(os.environ.get("MHS_GATE_SHELLY_TIMEOUT_S", "3"))

log = logging.getLogger("gate.relay")


class RelayError(Exception):
    pass


def simulated():
    return MODE == "simulation"


def check_config():
    """Problemi di configurazione (lista vuota = ok). Chiamata all'avvio."""
    if MODE not in MODES:
        return [f"MHS_GATE_MODE='{MODE}' non valida (valide: {', '.join(MODES)})"]
    if MODE == "shelly" and not SHELLY_HOST:
        return ["MHS_GATE_MODE=shelly ma MHS_GATE_SHELLY_HOST non è impostato"]
    if not 0.1 <= PULSE_S <= 5:
        return [f"MHS_GATE_PULSE_S={PULSE_S} fuori intervallo (0,1–5 s)"]
    return []


# ---------- Shelly RPC ----------

def _digest_header(challenge, method, uri):
    """Risposta al challenge digest (SHA-256, qop=auth) degli Shelly Gen2+."""
    p = dict(re.findall(r'(\w+)="?([^",]*)"?', challenge))
    alg = p.get("algorithm", "SHA-256").upper()
    if alg != "SHA-256":
        raise RelayError(f"autenticazione Shelly: algoritmo {alg} non supportato")
    h = lambda s: hashlib.sha256(s.encode()).hexdigest()
    cnonce, nc = secrets.token_hex(8), "00000001"
    ha1 = h(f"admin:{p['realm']}:{SHELLY_PASSWORD}")
    ha2 = h(f"{method}:{uri}")
    resp = h(f"{ha1}:{p['nonce']}:{nc}:{cnonce}:auth:{ha2}")
    return (f'Digest username="admin", realm="{p["realm"]}", nonce="{p["nonce"]}", uri="{uri}", '
            f'algorithm=SHA-256, response="{resp}", qop=auth, nc={nc}, cnonce="{cnonce}"')


def _rpc(method, timeout=TIMEOUT_S, **params):
    uri = f"/rpc/{method}" + ("?" + urllib.parse.urlencode(params) if params else "")
    url = f"http://{SHELLY_HOST}{uri}"
    req = urllib.request.Request(url)
    try:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            # 401 = richiesta rifiutata prima di eseguire qualsiasi cosa: si può ripetere con le credenziali
            if e.code != 401:
                raise RelayError(f"Shelly {method}: HTTP {e.code} {e.read()[:120].decode(errors='replace')}")
            if not SHELLY_PASSWORD:
                raise RelayError("lo Shelly richiede la password: impostare MHS_GATE_SHELLY_PASSWORD")
            req.add_header("Authorization", _digest_header(e.headers.get("WWW-Authenticate", ""), "GET", uri))
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e2:
                if e2.code == 401:
                    raise RelayError("password dello Shelly errata (MHS_GATE_SHELLY_PASSWORD)")
                raise RelayError(f"Shelly {method}: HTTP {e2.code}")
    except RelayError:
        raise
    except (OSError, ValueError) as e:   # timeout, rete, JSON non valido
        raise RelayError(f"Shelly {method}: {getattr(e, 'reason', e)}") from e


def _output():
    st = _rpc("Switch.GetStatus", id=SHELLY_ID)
    if "output" not in st:
        raise RelayError(f"risposta inattesa dello Shelly: {str(st)[:120]}")
    return bool(st["output"])


def _pulse_shelly():
    if _output():
        raise RelayError("il relè risulta già chiuso: impulso non inviato")
    t0 = time.monotonic()
    try:
        _rpc("Switch.Set", id=SHELLY_ID, on="true", toggle_after=PULSE_S)
    except RelayError as e:
        # Senza risposta non sappiamo se l'impulso è partito: non si ripete (toggle_after lo chiude comunque)
        raise RelayError(f"{e} (l'impulso potrebbe essere partito: non ripetere subito)") from e
    log.info("Shelly %s: relè chiuso per %.1f s", SHELLY_HOST, PULSE_S)
    time.sleep(max(0, PULSE_S + 0.4 - (time.monotonic() - t0)))
    warning = None
    try:
        if _output():
            _rpc("Switch.Set", id=SHELLY_ID, on="false")
            warning = "il relè non si era riaperto da solo: spento esplicitamente"
            log.error("Shelly %s: %s", SHELLY_HOST, warning)
    except RelayError as e:
        warning = f"riapertura del relè non verificata: {e}"
        log.warning("Shelly %s: %s", SHELLY_HOST, warning)
    return {"simulated": False, "pulse_s": PULSE_S, **({"warning": warning} if warning else {})}


# ---------- interfaccia usata da gate.api ----------

def pulse():
    """Chiude il contatto per PULSE_S secondi. Ritorna un dict con i dettagli; RelayError se fallisce."""
    if MODE == "simulation":
        log.info("SIMULAZIONE: relè chiuso per %.1f s (nessun dispositivo comandato)", PULSE_S)
        time.sleep(PULSE_S)
        return {"simulated": True, "pulse_s": PULSE_S}
    if MODE == "shelly" and SHELLY_HOST:
        return _pulse_shelly()
    raise RelayError("; ".join(check_config()) or f"modalità relè '{MODE}' non supportata")


_health_lock = threading.Lock()
_health = (0.0, None)   # (istante, risultato) per non interrogare lo Shelly a ogni GET status


def health(max_age=10):
    """Stato del relè per GET /api/gate/status: None in simulazione, altrimenti {reachable, output|error}."""
    global _health
    if MODE != "shelly":
        return None
    with _health_lock:
        ts, res = _health
        if res is None or time.monotonic() - ts > max_age:
            try:
                res = {"reachable": True, "output": _output()}
            except RelayError as e:
                res = {"reachable": False, "error": str(e)[:200]}
            _health = (time.monotonic(), res)
        return res
