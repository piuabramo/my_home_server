"""Modello fisico dell'impianto: posizione del sole, irraggiamento sul piano dei moduli (POA)
e potenza prevista. Solo libreria standard.

Convenzioni: azimut da nord in senso orario (180 = sud); i dati meteo sono medie
sull'intervallo [ts, ts+step) (ts = inizio intervallo, come la tabella archive)."""
import math

RAD = math.pi / 180
ALBEDO = 0.2
GAMMA = -0.0037       # coefficiente di temperatura della potenza (silicio cristallino, 1/°C)
TEMP_RISE = 0.028     # °C per W/m² di POA: temperatura cella = aria + POA * TEMP_RISE
SHADE_AZ = 15         # ampiezza delle celle della tabella ombre (gradi)
SHADE_EL = 10


def sun_position(ts, lat, lon):
    """(elevazione, azimut) in gradi per l'istante epoch ts (algoritmo NOAA semplificato, ~0.01°)."""
    n = ts / 86400.0 + 2440587.5 - 2451545.0
    L = (280.460 + 0.9856474 * n) % 360
    g = ((357.528 + 0.9856003 * n) % 360) * RAD
    lam = (L + 1.915 * math.sin(g) + 0.020 * math.sin(2 * g)) * RAD
    eps = (23.439 - 0.0000004 * n) * RAD
    ra = math.atan2(math.cos(eps) * math.sin(lam), math.cos(lam))
    dec = math.asin(math.sin(eps) * math.sin(lam))
    gmst = (18.697374558 + 24.06570982441908 * n) % 24
    h = ((gmst * 15 + lon) * RAD - ra)
    la = lat * RAD
    el = math.asin(math.sin(la) * math.sin(dec) + math.cos(la) * math.cos(dec) * math.cos(h))
    az = math.atan2(-math.sin(h), math.tan(dec) * math.cos(la) - math.sin(la) * math.cos(h))
    return el / RAD, (az / RAD) % 360


def geometry(ts, step, lat, lon, sub=None):
    """Geometria solare media sull'intervallo: lista di (cos zenit, sin zenit, azimut rad, elevazione)
    campionata in 'sub' punti (più punti per gli intervalli orari, utile all'alba/tramonto)."""
    sub = sub or (4 if step >= 3600 else 1)
    pts = []
    for i in range(sub):
        el, az = sun_position(ts + step * (i + 0.5) / sub, lat, lon)
        z = (90 - el) * RAD
        pts.append((math.cos(z), math.sin(z), az * RAD, el))
    return pts


def extraterrestrial(ts):
    doy = (ts / 86400.0) % 365.25
    return 1367 * (1 + 0.033 * math.cos(2 * math.pi * doy / 365.25))


def poa(geo, ghi, dni, dhi, tilt, azimuth, e0=1367.0):
    """Irraggiamento sul piano dei moduli (W/m²), modello di Hay-Davies, mediato sui punti di geo."""
    if not ghi:
        return 0.0
    t, a = tilt * RAD, azimuth * RAD
    ct, st = math.cos(t), math.sin(t)
    ai = min(1.0, (dni or 0) / e0)
    tot, n = 0.0, 0
    for cz, sz, saz, el in geo:
        n += 1
        if el <= 0:
            continue
        cos_aoi = max(0.0, cz * ct + sz * st * math.cos(saz - a))
        rb = cos_aoi / max(cz, 0.087)
        beam = (dni or 0) * cos_aoi
        sky = (dhi or 0) * (ai * rb + (1 - ai) * (1 + ct) / 2)
        ground = ghi * ALBEDO * (1 - ct) / 2
        tot += beam + sky + ground
    # la media include i sotto-intervalli con sole sotto l'orizzonte (contributo nullo)
    return tot / n if n else 0.0


def shade_key(geo):
    """Cella (azimut, elevazione) della tabella ombre per la posizione media del sole."""
    up = [g for g in geo if g[3] > 0]
    if not up:
        return None
    az = sum(g[2] for g in up) / len(up) / RAD
    el = sum(g[3] for g in up) / len(up)
    return f"{int(az // SHADE_AZ) * SHADE_AZ}:{int(el // SHADE_EL) * SHADE_EL}"


def cloud_bin(cloud):
    c = cloud or 0
    return "0" if c < 20 else "20" if c < 50 else "50" if c < 80 else "80"


def raw_power(model, geo, ghi, dni, dhi, temp, e0):
    """Potenza AC prevista (W) senza correzioni empiriche (ombre, nuvolosità)."""
    g = poa(geo, ghi, dni, dhi, model["tilt"], model["azimuth"], e0)
    tc = (temp if temp is not None else 15) + g * TEMP_RISE
    return model["k"] * g * (1 + GAMMA * (tc - 25)), g


def power(model, ts, step, w):
    """Potenza AC media prevista (W) sull'intervallo con meteo w = dict(ghi, dni, dhi, temp, cloud)."""
    geo = geometry(ts, step, model["lat"], model["lon"])
    p, _ = raw_power(model, geo, w["ghi"], w["dni"], w["dhi"], w["temp"], extraterrestrial(ts))
    key = shade_key(geo)
    p *= model.get("shade", {}).get(key, 1.0) if key else 0.0
    p *= model.get("cloud_bias", {}).get(cloud_bin(w["cloud"]), 1.0)
    return max(0.0, min(model["pmax"], p))
