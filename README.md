# my_home_server
Un unico servizio per la domotica di casa: unisce **voltage_meter** (tensione di rete) e **ftv_meater**
(fotovoltaico) in **un solo processo, su una sola porta (9000)**, con una pagina web a schede e un'API JSON
pensata anche per `my_home_app`. Solo libreria standard Python.

## Struttura
```
main.py              punto d'ingresso: server HTTP + worker (thread) + arresto ordinato
common.py            configurazione comune (porta, cartella dati) e helper Telegram
migrate_data.py      copia i dati dai vecchi servizi in data/
voltage/             sezione tensione (Shelly PM Mini Gen3 192.168.178.96, CEI EN 50160)
  db.py collector.py notifier.py api.py
ftv/                 sezione fotovoltaico (Fronius Primo 192.168.178.35, previsioni Open-Meteo)
  db.py collector.py archive.py forecast.py calibrate.py planner.py fronius.py weather.py solar.py api.py
  appliances.json    impostazioni predefinite degli elettrodomestici
web/                 index.html (pagina a schede), voltage.html, ftv.html, manifest + icona (PWA "Casa")
data/                voltage/voltage.db, voltage/notifier_state.json, ftv/ftv.db, ftv/model.json,
                     ftv/appliances.json (impostazioni salvate dalla pagina)   — non versionata
telegram.env         TELEGRAM_TOKEN / TELEGRAM_CHAT_ID, un solo bot per tutte le notifiche — non versionato
systemd/             unità my-home-server.service (installata da install-system.sh)
```

Worker avviati da `main.py`: `voltage.collector` (1 lettura/s), `voltage.notifier` (riepilogo Telegram ogni
10 min se fuori norma), `ftv.collector` (5 s di giorno, 30 s di notte), `ftv.archive` (storico 5 min ogni
10 min), `ftv.forecast` (meteo ogni 30 min, notifiche alle 7:00 e alle 20:00). La calibrazione del modello
FTV (settimanale, alle 3) gira in un **sottoprocesso** (`python -m ftv.calibrate`): è un calcolo pesante e
non deve rallentare la lettura della tensione. Se un worker termina per errore il processo esce con codice 1
e systemd lo riavvia.

## Web
| Percorso | Contenuto |
|---|---|
| `/` | pagina "Casa" a schede: `#tensione`, `#fotovoltaico`, `#fotovoltaico/previsione`; in alto i valori live |
| `/voltage/`, `/ftv/` | pagine delle sezioni (caricate nelle schede, usabili anche da sole) |

Le pagine delle sezioni usano percorsi relativi (`../api/voltage/...`) e non si aggiornano mentre la loro
scheda è nascosta.

## API
Tutte in GET, JSON, `Access-Control-Allow-Origin: *` (lettura da `my_home_app` anche da un'altra origine).
`from`/`to` = epoch in secondi. Elenco completo: `GET /api`.

| Endpoint | |
|---|---|
| `/api/summary` | ultima tensione, ultima potenza FTV con stato, produzione di oggi |
| `/api/health` | stato dei worker |
| `/api/voltage/stats`, `series`, `compliance`, `events`, `export.csv` | come nel vecchio voltage_meter (default ultima ora) |
| `/api/ftv/stats`, `series`, `energy`, `events`, `status`, `forecast`, `appliances`, `export.csv` | come nel vecchio ftv_meater (default ultime 24 h) |
| `POST /api/ftv/appliances` | salva le impostazioni degli elettrodomestici (unica scrittura; nessun dispositivo comandato) |

Errori: 400 `{"error": ...}` per parametri non validi, 404 per percorsi sconosciuti, 503 se il DB manca.

## Configurazione (variabili d'ambiente, tutte facoltative)
`MHS_PORT` (9000), `MHS_BIND` (0.0.0.0), `MHS_DATA` (./data), `MHS_TELEGRAM_ENV` (./telegram.env);
come prima: `VM_SHELLY`, `VM_COMMIT_EVERY`, `FTV_HOST`, `FTV_DEVICE`, `FTV_INTERVAL`, `FTV_ARCHIVE_EVERY`,
`FTV_LAT`, `FTV_LON`, `FTV_NOTIFY_MORNING`, `FTV_NOTIFY_EVENING`.

## Comandi
```sh
.venv/bin/python main.py                         # avvio manuale (in primo piano)
.venv/bin/python -m voltage.notifier --chat-id   # chat id Telegram dopo aver scritto al bot
.venv/bin/python -m voltage.notifier --test      # messaggio di prova
.venv/bin/python -m ftv.forecast --print         # previsione e piano, senza inviare
.venv/bin/python -m ftv.calibrate                # ricalibra subito il modello
```

## Installazione / passaggio dai vecchi servizi
Un solo comando, da un terminale vero (SSH: `sudo` deve poter chiedere la password):
```sh
sudo /home/claude/agenti/home-assistant/my_home_server/install-system.sh
```
1. controlla codice, ambiente Python e porta 9000 (se qualcosa non va esce senza cambiare nulla);
2. ferma `voltage-meter` e `ftv-meater`;
3. copia i loro dati aggiornati in `data/` e `telegram.env` (`migrate_data.py --force --with-telegram`);
4. li disabilita (unità conservate come `*.service.disabled`, vecchie cartelle intatte come backup);
5. installa e avvia `my-home-server`;
6. verifica che risponda e che arrivino letture di tensione e FTV; se il servizio non parte, rimette in
   funzione i vecchi servizi da solo.

Rilanciato più avanti (dopo modifiche al codice) riavvia e verifica soltanto, senza toccare i dati.
Tornare ai vecchi servizi: `sudo ./install-system.sh --rollback` (i dati raccolti nel frattempo restano
solo in `my_home_server/data/`).
