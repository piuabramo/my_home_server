"""Client minimale per la Fronius Solar API v1 (sola lettura)."""
import datetime as dt
import html
import json
import os
import urllib.parse
import urllib.request

HOST = os.environ.get("FTV_HOST", "192.168.178.35")
DEVICE = os.environ.get("FTV_DEVICE", "1")
BASE = f"http://{HOST}/solar_api/v1"

ARCHIVE_CHANNELS = {  # canale Fronius -> colonna della tabella archive
    "PowerReal_PAC_Sum": "pac",
    "EnergyReal_WAC_Sum_Produced": "wh",
    "Voltage_AC_Phase_1": "uac",
    "Current_AC_Phase_1": "iac",
    "Voltage_DC_String_1": "udc1",
    "Current_DC_String_1": "idc1",
    "Voltage_DC_String_2": "udc2",
    "Current_DC_String_2": "idc2",
    "Temperature_Powerstage": "temp",
}

# StatusCode dell'inverter (documentazione Solar API)
STATUS = {0: "Avvio", 1: "Avvio", 2: "Avvio", 3: "Avvio", 4: "Avvio", 5: "Avvio", 6: "Avvio",
          7: "In produzione", 8: "Standby", 9: "Bootloading", 10: "Errore", 11: "Inattivo",
          12: "Pronto", 13: "In sospensione", 255: "Sconosciuto", -1: "Spento (notte)"}


# Codici di stato/errore più comuni (classe 1: rete AC). Gli altri sono nel manuale dell'inverter.
ERRORS = {102: "Tensione AC troppo alta", 103: "Tensione AC troppo bassa",
          105: "Frequenza AC troppo alta", 106: "Frequenza AC troppo bassa",
          107: "Rete AC assente o fuori tolleranza", 108: "Funzionamento in isola rilevato"}


class ApiError(Exception):
    pass


def get(path, params=None, timeout=10):
    url = f"{BASE}/{path}"
    if params:
        # il Datamanager non decodifica "%3A": i due punti delle date vanno lasciati in chiaro
        url += "?" + urllib.parse.urlencode(params, doseq=True, safe=":")
    with urllib.request.urlopen(url, timeout=timeout) as r:
        d = json.load(r)
    code = d.get("Head", {}).get("Status", {}).get("Code", 0)
    if code != 0:
        raise ApiError(f"codice {code}: {d['Head']['Status'].get('Reason', '')}")
    return d["Body"]


def _v(data, key):
    x = data.get(key)
    return x.get("Value") if isinstance(x, dict) else None


def realtime(timeout=5):
    """Ritorna un dict con le grandezze istantanee. Di notte l'inverter è spento:
    il Datamanager risponde con un errore o senza dati -> status -1, pac 0."""
    try:
        d = get("GetInverterRealtimeData.cgi", {"Scope": "Device", "DeviceId": DEVICE,
                                                "DataCollection": "CommonInverterData"},
                timeout=timeout)["Data"]
    except ApiError:
        d = {}
    st = d.get("DeviceStatus") or {}
    return {
        "pac": _v(d, "PAC") or 0.0,
        "uac": _v(d, "UAC"), "iac": _v(d, "IAC"), "fac": _v(d, "FAC"),
        "udc": _v(d, "UDC"), "idc": _v(d, "IDC"),
        "day_wh": _v(d, "DAY_ENERGY"), "total_wh": _v(d, "TOTAL_ENERGY"),
        "status": st.get("StatusCode", -1) if d else -1,
        "err": st.get("ErrorCode", 0) if d else 0,
    }


def info():
    """Informazioni statiche su Datamanager e inverter."""
    out = {}
    try:
        li = get("GetLoggerInfo.cgi")["LoggerInfo"]
        out.update(co2_factor=li.get("CO2Factor"), co2_unit=li.get("CO2Unit"),
                   cash_factor=li.get("CashFactor"), currency=li.get("CashCurrency"),
                   logger_sw=li.get("SWVersion"), logger=li.get("ProductID"))
    except Exception:
        pass
    try:
        inv = get("GetInverterInfo.cgi")["Data"].get(DEVICE, {})
        out.update(name=html.unescape(inv.get("CustomName", "")), pv_power=inv.get("PVPower"),
                   inverter_id=inv.get("UniqueID"))
    except Exception:
        pass
    try:
        m = get("GetInverterRealtimeData.cgi", {"Scope": "Device", "DeviceId": DEVICE,
                                                "DataCollection": "MinMaxInverterData"})["Data"]
        out["minmax"] = {k: _v(m, k) for k in m}
    except Exception:
        pass
    return out


def archive(start, end, timeout=180):
    """Scarica lo storico a 5 minuti tra due datetime (max 16 giorni).
    Il Datamanager interpreta male il fuso delle date richieste, ma l'orario 'Start'
    nella risposta è corretto: i timestamp si calcolano sempre come Start + offset.
    Ritorna (righe {ts: {col: valore}}, errori [(ts, codice, dettaglio)])."""
    params = [("Scope", "System"), ("StartDate", start.isoformat(timespec="seconds")),
              ("EndDate", end.isoformat(timespec="seconds"))]
    params += [("Channel", c) for c in (*ARCHIVE_CHANNELS, "InverterErrors")]
    body = get("GetArchiveData.cgi", params, timeout=timeout)
    rows, errors = {}, []
    for dev, v in body.get("Data", {}).items():
        if not dev.startswith("inverter/"):
            continue
        t0 = int(dt.datetime.fromisoformat(v["Start"]).timestamp())
        for ch, c in v.get("Data", {}).items():
            vals = c.get("Values", {})
            if ch == "InverterErrors":
                for off, e in vals.items():
                    code, flags = e, []
                    if isinstance(e, dict):  # formato: {"#": 103, "flags": ["fatal", ...]}
                        code = e.get("#", e.get("value", e.get("Code")))
                        flags = e.get("flags") or []
                    try:
                        code = int(code)
                    except (TypeError, ValueError):
                        code = None
                    errors.append((t0 + int(off), code, ", ".join(map(str, flags)) or json.dumps(e)))
                continue
            col = ARCHIVE_CHANNELS.get(ch)
            if not col:
                continue
            for off, val in vals.items():
                # il valore registrato si riferisce ai 5 minuti precedenti
                rows.setdefault(t0 + int(off) - 300, {})[col] = val
    return rows, errors
