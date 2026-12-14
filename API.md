# my_home_server — API per l'app Android (my_home_app)

Riferimento completo per un client nativo: accesso, autenticazione, endpoint, formati, errori.
Gli esempi sono risposte reali (array accorciati con `…`). Fonte di verità: il codice in `my_home_server/`
(`main.py`, `auth.py`, `voltage/api.py`, `ftv/api.py`, `ftv/planner.py`). Elenco sintetico sempre aggiornato:
`GET /api`.

Il server legge i dispositivi (Shelly per la tensione, inverter Fronius per il fotovoltaico). Le scritture sono
due: `POST /api/gate/open` (**apre il cancello**: impulso al relè Shelly, vedi §4 "Cancello") e
`POST /api/ftv/appliances` (impostazioni del pianificatore degli elettrodomestici).

### Novità
| Data | Modifica |
|---|---|
| 2026-12-14 | **Cancello reale**: relè Shelly collegato, `simulated` diventa `false` quando il server è in modalità `shelly`. Nuovo campo `relay` in `GET /api/gate/status`; in `log` il campo `detail` può contenere un avviso anche con `result: ok` |
| 2026-12-13 | **Cancello**: `POST /api/gate/open`, `GET /api/gate/status`, `GET /api/gate/log`; campo `gate` in `/api/summary`. Inizialmente solo simulazione (`simulated: true`), vedi §4 "Cancello" |
| 2026-12-13 | Prima versione: tensione, fotovoltaico, autenticazione con token Bearer |

---

## 1. Indirizzi

| | URL base | Note |
|---|---|---|
| **Internet (da usare)** | `https://home.abramo.cloud` | tunnel Cloudflare, HTTPS con certificato valido |
| Rete di casa / VPN | `http://192.168.178.87:9000` | HTTP in chiaro: su Android serve un `network_security_config` che lo consenta per quell'IP; sconsigliato, usare il dominio |

Tutti i percorsi qui sotto sono relativi all'URL base (es. `GET /api/summary`).

## 2. Autenticazione

Tutte le API richiedono un **token Bearer** personale, uno per dispositivo:

```
Authorization: Bearer mhs_XXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX
```

- Formato: stringa che inizia con `mhs_` seguita da 43 caratteri base64url (256 bit casuali).
- **Non c'è un endpoint di login per l'app** e il token **non scade**: lo crea l'amministratore sul server
  e si revoca dal server quando serve (telefono perso, reinstallazione):
  ```sh
  .venv/bin/python auth.py token add telefono-NOME --user NOME   # stampa il token una sola volta
  .venv/bin/python auth.py token list
  .venv/bin/python auth.py token del telefono-NOME
  ```
- La pagina web `/login` (form con cookie di sessione) è **solo per il browser**: l'app non deve usarla, né
  usare cookie o WebView autenticate.
- Verifica del token: `GET /api/me` → `{"user": "abramo", "via": "token"}`.

### Requisiti per l'app
1. **Primo avvio**: schermata in cui l'utente inserisce URL base (default `https://home.abramo.cloud`) e
   incolla il token (o lo legge da QR code). Validarlo subito con `GET /api/me`.
2. **Conservazione**: salvare il token cifrato (Android Keystore, es. `EncryptedSharedPreferences` o DataStore
   con chiave nel Keystore). Mai nel codice, nell'APK, nei log, negli URL o nei crash report.
3. **Invio**: aggiungere l'intestazione a ogni richiesta con un interceptor (OkHttp). Solo verso l'URL base
   configurato.
4. **401** (`{"error": "autenticazione richiesta"}`, intestazione `WWW-Authenticate: Bearer realm="my_home_server"`):
   token mancante, errato o revocato → non riprovare in loop; riportare l'utente alla schermata del token.
5. Escludere il token dai backup automatici (`android:allowBackup`/`dataExtractionRules`).

### Endpoint pubblico
`GET /api/health` funziona senza token: `{"ok": true}` (`ok: false` = un componente del server è fermo).
Con il token aggiunge `started` (epoch) e `workers` (`{nome: bool}`). Utile per distinguere "server giù" da
"token non valido".

## 3. Convenzioni

- **JSON UTF-8**, `Cache-Control: no-store`. Nessun CORS (non serve a un'app nativa).
- **Tempi**: epoch in **secondi** UTC (interi). I raggruppamenti per giorno/mese e l'allineamento dei
  bucket del fotovoltaico usano l'**ora locale del server (Europe/Rome)**; le date sono stringhe
  `YYYY-MM-DD` locali.
- **Intervalli**: parametri `from` e `to` (epoch s, `from` incluso, `to` escluso; anche decimali). Se mancano:
  `to` = adesso, `from` = `to` − 1 h (tensione) o − 24 h (fotovoltaico). `from >= to` → 400.
- **Numeri**: float a precisione piena (es. `253.00000000000003`): arrotondare in UI. Molti campi possono
  essere `null` (sensore assente, inverter spento di notte, nessun dato nell'intervallo): modellarli nullable.
- **Unità**: V, Hz, A, W, Wh, kWh, °C come indicato per ogni campo.
- I nomi di campi e valori sono stabili; le **etichette testuali** (`label`, `status_txt`, `desc`, `advice`,
  `sky`, `name`) sono in italiano e pensate per essere mostrate così come sono.

### Errori
| Codice | Quando | Corpo |
|---|---|---|
| 400 | parametro non valido | `{"error": "from >= to"}`, `{"error": "metric non valida"}` … |
| 401 | token mancante/errato/revocato | `{"error": "autenticazione richiesta"}` |
| 404 | percorso sconosciuto | `{"error": "not found"}` |
| 409 | cancello: impulso già in corso | `{"error": "impulso già in corso"}` |
| 429 | cancello: troppo presto dopo l'apertura precedente | `{"error": "…", "retry_after": 2}` + `Retry-After` |
| 500 | errore interno | `{"error": "…"}` |
| 503 | database non ancora creato | `{"error": "database … non ancora creato"}` |
| 502 | cancello: relè non raggiungibile | **JSON** `{"error": "relè non raggiungibile: …"}` |
| 502/503/504/530 | **da Cloudflare**: server o tunnel non raggiungibile | pagina **HTML**, non JSON |

Il client deve gestire corpi non-JSON (errori Cloudflare) e timeout: mostrare "server non raggiungibile"
e riprovare con backoff — **tranne `POST /api/gate/open`, che non va mai ripetuto in automatico**. Per
distinguere i due 502: corpo JSON con `error` = risposta del server, altrimenti errore del tunnel.

### Frequenza delle richieste
I dati cambiano: tensione ogni 1 s, fotovoltaico ogni 5 s di giorno e 30 s di notte, storico FTV ogni 5 min,
previsione ogni 30 min. Consigliato, solo con l'app in primo piano: `summary` ogni 5–10 s, grafici ogni
30–60 s, `forecast` ogni 5–15 min. In background niente polling (eventuale WorkManager ≥ 15 min).
Per i grafici chiedere `points` ≈ larghezza in pixel/2 (max 2000).

---

## 4. Endpoint

### `GET /api/summary` — riepilogo (schermata principale / widget)
```json
{
 "ts": 1797174609,
 "voltage": {"ts": 1797174605, "voltage": 235.0, "freq": 50.0, "current": 0.0, "apower": 0.0},
 "ftv": {
  "today_wh": 3945.906,
  "last": {"ts": 1797174606, "pac": 0.0, "status": 2, "err": 0, "status_txt": "Avvio"}
 }
}
```
| Campo | |
|---|---|
| `ts` | ora del server |
| `voltage` | ultima lettura Shelly: `voltage` V, `freq` Hz, `current` A, `apower` W (potenza misurata dallo Shelly sulla sua linea). `null` se non ci sono dati; se `ts` è più vecchio di ~15 s lo Shelly non risponde |
| `ftv.today_wh` | energia prodotta oggi (Wh) |
| `ftv.last` | ultima lettura inverter: `pac` W, `status` codice Fronius (vedi §5), `err` codice errore (0 = nessuno), `status_txt` |
| `gate` | `{"simulated": true, "last": {…}}`: modalità del cancello e ultima apertura riuscita (`null` se nessuna), campi come in `/api/gate/log` |
| `voltage`/`ftv`/`gate` | in caso di problema di una sezione: `{"error": "…"}` al posto dei dati |

Suggerimenti UI: tensione fuori 207–253 V = critica; inverter "in produzione" se `status` ≠ -1 e `ts`
recente (< 2 min); `err` ≠ 0 = avviso.

---

### Tensione di rete (`/api/voltage/…`)
Campioni ogni secondo dallo Shelly; valutazione secondo la norma CEI EN 50160
(nominale 230 V, fascia 207–253 V, frequenza 50 Hz).

#### `GET /api/voltage/stats?from&to` (default ultima ora)
```json
{"from": 1797171010, "to": 1797174610, "count": 3585, "expected": 3600,
 "last": {"ts": 1797174605, "voltage": 235.0, "freq": 50.0, "current": 0.0, "apower": 0.0},
 "nominal": 230.0, "low_limit": 207.0, "high_limit": 253.00000000000003,
 "avg": 237.01, "std": 5.24, "min": 222.2, "tmin": 1797173267, "max": 245.4, "tmax": 1797171921,
 "below": 0, "above": 0, "freq_avg": 50.0}
```
`count` campioni presenti, `expected` campioni attesi (1/s) → copertura = count/expected. `min`/`max` con
istante (`tmin`/`tmax`). `below`/`above` = numero di campioni (secondi) sotto 207 V / sopra 253 V.
Se l'intervallo è vuoto mancano `avg`, `std`, `min`, `tmin`, `max`, `tmax`, `below`, `above`, `freq_avg`.

#### `GET /api/voltage/series?from&to&points` (points 10–2000, default 1000)
```json
{"bucket": 360, "t": [1797170760, 1797171120, …], "avg": [238.46, 240.61, …],
 "min": [236.2, 234.5, …], "max": [240.5, 244.9, …]}
```
Array paralleli, un elemento per bucket di `bucket` secondi (`t` = inizio). Media e min/max nel bucket
(disegnare linea della media + banda min–max). I bucket **senza dati mancano** (non ci sono `null`): un salto
in `t` maggiore di ~3 × `bucket` è un buco nei dati e non va unito con una linea.

#### `GET /api/voltage/compliance?from&to` — verifica CEI EN 50160
Significativa su 7 giorni (`partial: true` se l'intervallo è più corto).
```json
{"from": 1796569809, "to": 1797174609, "verdict": false,
 "checks": [
  {"id": "v95",  "label": "Medie 10 min entro 230 V ±10% (207–253 V)", "limit": "≥ 95% (settimana)", "value": 100.0, "ok": true},
  {"id": "v100", "label": "Medie 10 min entro 230 V +10% / −15% (195,5–253 V)", "limit": "100%", "value": 100.0, "ok": true},
  {"id": "f1",   "label": "Frequenza entro 50 Hz ±1% (49,5–50,5 Hz)", "limit": "≥ 99,5% (anno)", "value": 99.9998, "ok": true},
  {"id": "f2",   "label": "Frequenza entro 50 Hz +4% / −6% (47–52 Hz)", "limit": "100%", "value": 99.9999, "ok": false}],
 "windows": 1007, "windows_out": 0, "windows_out_list": [],
 "events": {"gap": 20, "swell": 57, "dip": 14}, "out_of_norm": 71, "partial": false}
```
`verdict`: `true` conforme, `false` non conforme, `null` dati insufficienti; idem `ok` di ogni controllo
(`value` in %, può essere `null`). `windows` = medie di 10 minuti valutate; `windows_out_list` = le ultime 50
fuori fascia `{start, mean}`. `events` = conteggio per tipo (vedi sotto); `out_of_norm` = buchi +
sovratensioni + interruzioni.

#### `GET /api/voltage/events?from&to&limit` (limit 1–1000, default 200; dal più recente)
```json
[{"type": "dip", "start": 1797160000, "end": 1797160003, "duration": 4, "extreme": 201.3, "ongoing": false}, …]
```
| `type` | significato | `extreme` |
|---|---|---|
| `dip` | buco di tensione (< 207 V) | minimo V |
| `swell` | sovratensione (> 253 V) | massimo V |
| `interruption_short` | interruzione ≤ 3 min (< 11,5 V o riavvio dello Shelly) | minimo V o `null` |
| `interruption_long` | interruzione > 3 min | minimo V o `null` |
| `rvc` | variazione rapida (≥ 11,5 V tra due secondi) | variazione in V (con segno) |
| `gap` | dati mancanti (Shelly non raggiungibile, riavvio del server): **non** è un problema di rete | `null` |

`end` = `null` e `ongoing` = `true` se l'evento è in corso; `duration` in secondi.

#### `GET /api/voltage/export.csv?from&to`
CSV (`text/csv`, allegato `tensione_<from>_<to>.csv`), un campione al secondo — intervalli lunghi sono
file grandi (≈ 4 MB al giorno):
```
timestamp_utc,epoch,voltage_V,freq_Hz,current_A,power_W
2026-12-13T15:09:59Z,1797174599,234.6,50.0,0.0,0.0
```

---

### Fotovoltaico (`/api/ftv/…`)
Inverter Fronius Primo 6.0 (6 kWp, due stringhe). Due fonti unite dal server: letture in tempo reale
(ogni 5 s) e storico del Datamanager a 5 minuti (dal 2025, con tensioni/correnti di stringa e temperatura).

#### `GET /api/ftv/stats?from&to` (default ultime 24 h)
```json
{"from": 1797088209, "to": 1797174609, "energy_wh": 3945.9,
 "peak": {"w": 1561.0, "ts": 1797155255, "src": "live"},
 "production_s": 28200, "days": 1, "best_day": {"date": "2026-12-13", "wh": 3945.9},
 "co2_kg": 2.09, "cash": 0.47, "currency": "EUR", "today_wh": 3945.9,
 "temp": {"ts": 1797174000, "c": 39.0},
 "last": {"ts": 1797174606, "pac": 0.0, "uac": null, "iac": null, "fac": null, "udc": null, "idc": null,
          "day_wh": 3945.0, "total_wh": 25846000.0, "status": 2, "err": 0, "status_txt": "Avvio"},
 "info": {"co2_factor": 0.53, "co2_unit": "kg", "cash_factor": 0.12, "currency": "EUR",
          "logger_sw": "3.16.6-1", "logger": "fronius-datamanager-card", "name": "Primo 6.0-1 (1)",
          "pv_power": 6, "inverter_id": "1897628",
          "minmax": {"DAY_PMAX": 1566, "DAY_UACMAX": 256, "DAY_UDCMAX": 292, "TOTAL_PMAX": 6166, …}}}
```
| Campo | |
|---|---|
| `energy_wh` | energia nell'intervallo (Wh) |
| `peak` | potenza massima (W) e istante; `src` `live` (istantanea) o `5min` (media a 5 min). Può essere `null` |
| `production_s` | secondi di produzione nell'intervallo |
| `days`, `best_day` | giorni con produzione e il migliore (`null` se nessuno) |
| `co2_kg`, `cash`, `currency` | CO₂ evitata e valore economico secondo i fattori configurati sull'inverter (possono essere `null`) |
| `today_wh` | produzione di oggi (indipendente dall'intervallo) |
| `temp` | ultima temperatura dello stadio di potenza (°C), `null` se non disponibile |
| `last` | ultima lettura completa: `pac` W, `uac` V, `iac` A, `fac` Hz, `udc` V, `idc` A, `day_wh`/`total_wh` contatori dell'inverter (Wh), `status`, `err`, `status_txt`. Di notte quasi tutto `null` |
| `info` | dati statici dell'impianto; `minmax` = massimi del giorno/anno/totale (W, V) |

#### `GET /api/ftv/series?from&to&points&metric`
`metric` (default `pac`):
| metric | unità | serie | fonte |
|---|---|---|---|
| `pac` | W | Potenza AC | live (5 s) + storico 5 min |
| `uac` | V | Tensione AC | live + storico |
| `fac` | Hz | Frequenza | solo live (da 2026-11) |
| `udc` | V | Stringa 1, Stringa 2 | solo storico 5 min |
| `idc` | A | Stringa 1, Stringa 2 | solo storico 5 min |
| `temp` | °C | Stadio di potenza | solo storico 5 min |

```json
{"metric": "udc", "unit": "V", "t": [1797084000, 1797138000, …], "w": [10800, 10800, …],
 "series": [{"name": "Stringa 1", "avg": [146.05, …], "min": [25.7, …], "max": [202.2, …]},
            {"name": "Stringa 2", "avg": [145.63, …], "min": [25.5, …], "max": [201.7, …]}]}
```
`t` = inizio bucket (allineato all'ora locale), `w` = larghezza del bucket in secondi (può variare tra
storico e live). Per ogni serie `avg`/`min`/`max` paralleli a `t`; valori `null` possibili. Bucket senza
dati assenti: un salto in `t` maggiore di ~2 × `w` è un buco (es. la notte per `pac` live).

#### `GET /api/ftv/energy?from&to&group` — energia per giorno/mese/anno
`group`: `day` (default), `month`, `year`.
```json
{"group": "month", "keys": ["2026-09", "2026-10", "2026-11", …], "kwh": [340.642, 464.395, 224.401, …]}
```
`keys` = `YYYY-MM-DD` / `YYYY-MM` / `YYYY` (ora locale). **Periodi senza dati mancano**: per un grafico a
barre generare l'elenco completo lato app e mettere 0 dove manca. Esempi: ultimi 31 giorni
`group=day&from=<mezzanotte di 30 giorni fa>`; ultimi 13 mesi `group=month&from=<1° del mese di 12 mesi fa>`;
tutto lo storico `group=year&from=0`.

#### `GET /api/ftv/events?from&to&limit` (limit 1–1000, default 200; dal più recente)
```json
[{"type": "error", "start": 1797174576, "end": 1797174606, "code": 306, "detail": "StatusCode 3",
  "desc": null, "duration": 30, "ongoing": false}, …]
```
`type`: `error` (codice errore dell'inverter in `code`, descrizione in `desc` se nota, altrimenti `null`)
o `unreachable` (Datamanager non raggiungibile, `detail` = errore di rete). Codici 306, 522, 523 all'alba e al
tramonto sono normali (tensione DC bassa); codici 102–108 = problemi della rete elettrica.

#### `GET /api/ftv/status` — stato dei dati
```json
{"archive_from": 1755660900, "archive_to": 1797174000, "archive_rows": 74791,
 "samples_from": 1794661336, "samples_rows": 201601,
 "backfill_done": true, "backfill_pos": "2025-06-29", "archive_sync": 1797174526}
```
Inizio/fine dello storico a 5 min e delle letture live; `archive_sync` = ultima sincronizzazione.

#### `GET /api/ftv/forecast` — previsione di oggi e domani + orari consigliati elettrodomestici
```json
{"generated": 1797174610, "base_w": 300, "limit_w": 3300,
 "appliances": [{"id": "lavatrice", "name": "Lavatrice", "enabled": true, "duration_min": 120,
                 "energy_kwh": 1.1, "earliest": "07:00", "latest_end": "22:00", "after": null}, …],
 "days": [
  {"date": "2026-12-13", "offset": 0, "sky": "coperto",
   "t": [1797116400, 1797117300, …], "p10": [0.0, …], "p50": [0.0, …], "p90": [0.0, …],
   "act": [0.0, …], "fc": [0.0, …], "cloud": [67.0, …], "correction": 0.532,
   "forecast_wh": 5156.4, "actual_wh": 3950.6, "p10_wh": 3952.3, "p50_wh": 3953.7, "p90_wh": 3954.9,
   "peak": {"ts": 1797155100, "w": 1376},
   "plan": [{"id": "lavatrice", "name": "Lavatrice", "energy_kwh": 1.1, "duration_min": 120, "after": null,
             "start": 1797174900, "end": 1797182100, "window": [1797174900, 1797188400],
             "profile": [1956, 1173, 147, …], "solar_pct": 0, "solar_pct_p10": 0, "grid_kwh": 1.1,
             "status": "low", "tomorrow": {"start": 1797243300, "solar_pct": 56}}, …],
   "load": [0, 0, …]},
  {"date": "2026-12-14", "offset": 1, "act": null, "correction": null, …}],
 "history": [{"date": "2026-11-29", "dayahead": {"p10": 14024.7, "p50": 15561.0, "p90": 16412.9},
              "morning": {"p10": 14091.3, "p50": 15619.5, "p90": 16490.7}, "actual": 15383.3}, …],
 "model": {"tilt": 22, "azimuth": 153, "k": 4.696, "calibrated_at": 1797127473,
           "validation": {"days": 56, "mae_kwh": 1.39, "wape_pct": 13.5, "bias_pct": 7.4, "in_p10_p90_pct": 79.0},
           "test_days": 60, "hours": 11432},
 "weather_fetched": 1797174516,
 "advice": "Domani la copertura solare media è migliore (40% contro 0%): se puoi, rimanda."}
```
**`days[]`** (`offset` 0 = oggi, 1 = domani):
| Campo | |
|---|---|
| `t` | inizio di ogni quarto d'ora del giorno (passo 900 s) |
| `p10`, `p50`, `p90` | potenza prevista (W) per quarto d'ora: pessimistica, mediana, ottimistica. Per oggi, i quarti d'ora passati valgono la produzione reale |
| `act` | potenza reale (W) per i quarti d'ora passati, `null` per i futuri; tutto `null` per domani |
| `fc` | previsione grezza (W) senza la correzione in giornata |
| `correction` | fattore reale/previsto dell'ultima ora e mezza applicato alle ore successive (0,3–1,7), `null` se non calcolato |
| `cloud` | copertura nuvolosa % per quarto d'ora (`null` possibile) |
| `sky` | `sereno` / `variabile` / `coperto` |
| `forecast_wh` | totale previsto dal meteo (Wh) |
| `actual_wh` | solo oggi: prodotto finora (Wh) |
| `p10_wh`, `p50_wh`, `p90_wh` | totale del giorno (Wh); per oggi = reale finora + previsione del resto |
| `peak` | picco previsto `{ts, w}` |
| `plan` | orario consigliato per ogni elettrodomestico abilitato (sotto) |
| `load` | potenza (W) degli elettrodomestici pianificati per quarto d'ora (da sovrapporre al grafico) |

**`plan[]`**: `start`/`end` avvio e fine consigliati; `window` = fascia `[da, a]` in cui l'avvio è quasi
altrettanto buono; `profile` = potenza (W) per quarto d'ora del ciclo; `solar_pct` = % dell'energia del ciclo
coperta dal solare (stima mediana), `solar_pct_p10` (stima pessimistica); `grid_kwh` = energia dalla rete.
`status`: `ok` (consigliato), `low` (surplus solare insufficiente: orario indicativo), oppure un testo
(es. `nessuna fascia disponibile`) e in quel caso **mancano** `start`, `end`, `window`, `profile`, `solar_pct`…
`tomorrow` (solo oggi, facoltativo): domani conviene di più `{start, solar_pct}`. `after`: id dell'elettrodomestico
che deve finire prima (asciugatrice dopo lavatrice).

**`history[]`**: ultimi 14 giorni, previsione della sera prima (`dayahead`) e del mattino (`morning`) in Wh
contro `actual` (Wh); `dayahead`/`morning` possono mancare. **`model`**: parametri del modello e accuratezza
(`mae_kwh` errore medio giornaliero, `in_p10_p90_pct` % di giorni dentro la fascia). **`advice`**: consiglio
testuale o `null`.

#### `GET /api/ftv/appliances` — impostazioni del pianificatore
```json
{"base_w": 300, "limit_w": 3300,
 "appliances": [{"id": "lavatrice", "name": "Lavatrice", "enabled": true, "duration_min": 120, "energy_kwh": 1.1,
                 "earliest": "07:00", "latest_end": "22:00", "after": null, "shape": [2000, 1200, 150, …]}, …]}
```
`base_w` consumo di base della casa (W), `limit_w` potenza del contatore (W). `shape` = forma del ciclo
(potenze relative per quarto d'ora), solo informativa.

#### `POST /api/ftv/appliances` — salva le impostazioni
Corpo JSON (`Content-Type: application/json`, max 20 kB); tutti i campi facoltativi, quelli assenti restano
invariati; gli elettrodomestici sono solo quelli esistenti (per `id`), non se ne possono aggiungere:
```json
{"base_w": 300, "limit_w": 3300,
 "appliances": [{"id": "lavatrice", "enabled": true, "duration_min": 120, "energy_kwh": 1.1,
                 "earliest": "07:00", "latest_end": "22:00"}]}
```
Il server limita i valori: `base_w` 0–5000, `limit_w` 1000–20000, `duration_min` 15–600 arrotondato a
multipli di 15, `energy_kwh` 0,05–20; orari `HH:MM` con `earliest` < `latest_end`, altrimenti 400
(`{"error": "Lavatrice: fascia oraria non valida"}`).
Risposta: `{"ok": true, "base_w": 300, "limit_w": 3300}`; poi rileggere `GET /api/ftv/forecast` (ricalcolato).
Con il token Bearer non servono intestazioni `Origin`.

#### `GET /api/ftv/export.csv?from&to&source`
`source=archive` (default, 5 min) o `samples` (live, 5 s). Allegato `ftv_<source>_<from>_<to>.csv`:
```
timestamp_utc,epoch,power_W,energy_Wh,ac_V,ac_A,dc1_V,dc1_A,dc2_V,dc2_A,temp_C            (archive)
timestamp_utc,epoch,power_W,ac_V,ac_A,freq_Hz,dc_V,dc_A,day_Wh,total_Wh,status,error        (samples)
```

---

### Cancello (`/api/gate/…`)
Apertura del cancello di casa con un impulso di 0,5 s sul relè (Shelly 1 Mini Gen3). Il server può essere in
modalità **reale** (`simulated: false`: il cancello si apre davvero) o **simulazione** (`simulated: true`: nessun
dispositivo comandato). L'app legge `simulated` da `GET /api/gate/status` e, quando è `true`, lo mostra
chiaramente (es. "simulazione").

#### `POST /api/gate/open` — apre il cancello
Corpo vuoto o `{}`. La risposta arriva dopo la fine dell'impulso (~0,5 s): usare un timeout di almeno 10 s.
```json
{"ok": true, "id": 12, "ts": 1797175434, "simulated": false, "pulse_s": 0.5}
```
| Codice | Significato | Corpo |
|---|---|---|
| 200 | impulso eseguito (o simulato) | come sopra; può avere `"warning": "…"` se il relè non si è riaperto da solo (il server l'ha spento) o se la riapertura non è stata verificata: mostrarlo |
| 409 | un impulso è già in corso | `{"error": "impulso già in corso"}` |
| 429 | meno di 3 s dall'apertura precedente | `{"error": "attendi 2 s tra due aperture", "retry_after": 2}` + intestazione `Retry-After` |
| 502 | relè non raggiungibile / errore del dispositivo (anche: relè già chiuso, quindi impulso non inviato) | `{"error": "relè non raggiungibile: …", "id": 13}`. Se il testo contiene "potrebbe essere partito" il comando è arrivato ma la risposta no: il cancello può essersi aperto |
| 401 | token non valido | |

Regole per l'app:
- **Mai ripetere automaticamente** la richiesta (niente retry di OkHttp/WorkManager su questo endpoint): un
  timeout non dice se il cancello si è aperto; in caso di dubbio rileggere `GET /api/gate/status` (`last`).
- Chiedere un gesto esplicito per aprire (pressione prolungata o conferma), mai da azioni accidentali; niente
  aperture in background.
- Ogni richiesta, anche rifiutata, viene registrata sul server con utente, nome del token e IP.
- L'app comanda il cancello **solo** tramite queste API, mai chiamando direttamente lo Shelly (192.168.178.118):
  dall'esterno non è raggiungibile e una chiamata diretta salterebbe login, protezioni e registro.

#### `GET /api/gate/status`
```json
{"mode": "shelly", "simulated": false, "pulse_s": 0.5, "cooldown_s": 3.0, "busy": false,
 "relay": {"reachable": true, "output": false},
 "last": {"id": 12, "ts": 1797175434, "user": "abramo", "via": "token", "client": "telefono-abramo",
          "ip": "93.x.x.x", "result": "ok", "simulated": 0, "detail": null}}
```
`busy` = impulso in corso; `last` = ultima apertura riuscita (`null` se nessuna).
`relay`: `null` in simulazione; altrimenti `{"reachable": true, "output": false}` (`output` = contatto chiuso)
oppure `{"reachable": false, "error": "…"}` se lo Shelly non risponde: in quel caso mostrare un avviso, l'apertura
fallirebbe con 502. Il valore è letto al massimo ogni 10 s.

#### `GET /api/gate/log?limit&from&to` (limit 1–500, default 50; dal più recente)
Array di righe come `last`. `result`: `ok`, `error` (dettaglio in `detail`), `busy` (rifiutata: impulso in
corso), `cooldown` (rifiutata: troppo presto). `via`: `session` (browser, `client` = `browser`) o `token`
(`client` = nome del token). `simulated`: 1 se il comando era simulato.

## 5. Stato dell'inverter (`status`)
| Codice | `status_txt` |
|---|---|
| -1 | Spento (notte) — nessuna risposta dall'inverter, normale di notte |
| 0–6 | Avvio |
| 7 | In produzione |
| 8 | Standby |
| 9 | Bootloading |
| 10 | Errore |
| 11 | Inattivo |
| 12 | Pronto |
| 13 | In sospensione |
| 255 | Sconosciuto |

Usare `status_txt` per il testo; `err` ≠ 0 → errore in corso (dettagli in `/api/ftv/events`).

## 6. Ricette per le schermate

| Schermata | Richieste |
|---|---|
| Home / widget | `GET /api/summary` |
| Tensione, ultima ora | `stats` + `series?points=…` (default ultima ora) + `events?limit=50` |
| Tensione, settimana / conformità | `compliance?from=<now-604800>&to=<now>` |
| Fotovoltaico oggi | `stats?from=<mezzanotte locale>&to=<now>` + `series?metric=pac&from=<mezzanotte>` |
| Grafico energia | `energy?group=day|month|year&from=…` |
| Previsione ed elettrodomestici | `forecast` (oggi = `days[offset=0]`, domani = `offset=1`) |
| Impostazioni elettrodomestici | `GET appliances` → modifica → `POST appliances` → `GET forecast` |
| Cancello | `GET gate/status` (avviso simulazione o relè offline, ultima apertura) → gesto esplicito → `POST gate/open` → `GET gate/log` |

## 7. Prova rapida
```sh
TOKEN=mhs_...
curl -s https://home.abramo.cloud/api/health                                     # {"ok": true}
curl -s -H "Authorization: Bearer $TOKEN" https://home.abramo.cloud/api/me
curl -s -H "Authorization: Bearer $TOKEN" https://home.abramo.cloud/api/summary
curl -s -H "Authorization: Bearer $TOKEN" "https://home.abramo.cloud/api/ftv/energy?group=month&from=0"
```
Durante lo sviluppo usare un token dedicato (es. `token add sviluppo-app --user …`) e revocarlo alla fine.
Non mandare `POST` di prova verso il server reale senza volerlo: le impostazioni salvate sono quelle vere e
`POST /api/gate/open` **apre davvero il cancello** (controllare `simulated` in `GET /api/gate/status`).
