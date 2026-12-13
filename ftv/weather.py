"""Previsioni meteo da Open-Meteo (gratuito, senza chiave). Si inviano solo le coordinate
arrotondate a ~1 km. Gli orari sono richiesti in epoch UTC per evitare ambiguità col cambio d'ora.
Open-Meteo restituisce la radiazione come media dell'intervallo PRECEDENTE l'orario indicato:
qui viene convertita a 'inizio intervallo' (ts - step)."""
import json
import os
import urllib.parse
import urllib.request

LAT = float(os.environ.get("FTV_LAT", "45.90"))
LON = float(os.environ.get("FTV_LON", "13.24"))
VARS = ("shortwave_radiation", "direct_normal_irradiance", "diffuse_radiation",
        "temperature_2m", "cloud_cover")
KEYS = ("ghi", "dni", "dhi", "temp", "cloud")
UA = "ftv-meater/1.0"


def _get(base, params, timeout=60):
    url = base + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.load(r)
    if d.get("error"):
        raise RuntimeError(d.get("reason", "errore Open-Meteo"))
    return d


def _rows(block, step):
    out = {}
    for i, t in enumerate(block["time"]):
        vals = [block[v][i] for v in VARS]
        if vals[0] is None:
            continue
        out[int(t) - step] = dict(zip(KEYS, vals))
    return out


def forecast(days=3):
    """Previsione a 15 minuti per oggi e i giorni successivi: {ts_inizio: {ghi, dni, dhi, temp, cloud}}."""
    d = _get("https://api.open-meteo.com/v1/forecast", {
        "latitude": f"{LAT:.2f}", "longitude": f"{LON:.2f}", "minutely_15": ",".join(VARS),
        "forecast_days": days, "timeformat": "unixtime", "timezone": "GMT"})
    return _rows(d["minutely_15"], 900)


def history(start_date, end_date):
    """Previsioni storiche orarie (archivio delle corse dei modelli) per la calibrazione."""
    d = _get("https://historical-forecast-api.open-meteo.com/v1/forecast", {
        "latitude": f"{LAT:.2f}", "longitude": f"{LON:.2f}", "hourly": ",".join(VARS),
        "start_date": start_date, "end_date": end_date, "timeformat": "unixtime", "timezone": "GMT"},
        timeout=120)
    return _rows(d["hourly"], 3600)
