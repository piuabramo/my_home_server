"""Comando del relè del cancello: un impulso (contatto chiuso per PULSE_S secondi) = apertura.

Unico punto che parla con l'hardware. Oggi il relè non c'è ancora: MODE = "simulation" non comanda
nulla, attende soltanto la durata dell'impulso e lo registra nel log.

Quando arriva il relè Shelly si aggiunge qui la modalità "shelly". Consigliato (Shelly Gen2+, RPC):
    GET http://<ip-shelly>/rpc/Switch.Set?id=0&on=true&toggle_after=0.5
toggle_after fa spegnere il relè allo Shelly stesso dopo 0,5 s: il contatto si riapre anche se la rete
o questo server cadono a metà impulso. Verificare l'esito leggendo la risposta (was_on) e, se serve,
Switch.GetStatus. Configurare lo Shelly con "stato all'accensione = spento"."""
import logging
import os
import time

MODE = os.environ.get("MHS_GATE_MODE", "simulation")
PULSE_S = float(os.environ.get("MHS_GATE_PULSE_S", "0.5"))
MODES = ("simulation",)

log = logging.getLogger("gate.relay")


class RelayError(Exception):
    pass


def simulated():
    return MODE == "simulation"


def pulse():
    """Chiude il contatto per PULSE_S secondi. Ritorna un dict con i dettagli; RelayError se fallisce."""
    if MODE == "simulation":
        log.info("SIMULAZIONE: relè chiuso per %.1f s (nessun dispositivo comandato)", PULSE_S)
        time.sleep(PULSE_S)
        return {"simulated": True, "pulse_s": PULSE_S}
    raise RelayError(f"modalità relè '{MODE}' non supportata (valide: {', '.join(MODES)})")
