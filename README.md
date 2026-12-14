# my_home_server
Un unico servizio per la domotica di casa: unisce **voltage_meter** (tensione di rete) e **ftv_meater**
(fotovoltaico), più il comando del **cancello** (relè Shelly 1 Mini Gen3), in **un solo processo, su una sola porta (9000)**, con una pagina web a schede e un'API JSON
pensata anche per `my_home_app`. Solo libreria standard Python. **Tutto richiede il login** (vedi "Accesso"),
anche dalla rete di casa: il servizio è pensato per essere raggiungibile da internet tramite tunnel cloudflared.

## Struttura
```
main.py              punto d'ingresso: server HTTP + worker (thread) + arresto ordinato
common.py            configurazione comune (porta, cartella dati) e helper Telegram
auth.py              utenti, sessioni, token API, limiti ai tentativi + comandi di gestione
migrate_data.py      copia i dati dai vecchi servizi in data/
voltage/             sezione tensione (Shelly PM Mini Gen3 192.168.178.96, CEI EN 50160)
  db.py collector.py notifier.py api.py
ftv/                 sezione fotovoltaico (Fronius Primo 192.168.178.35, previsioni Open-Meteo)
  db.py collector.py archive.py forecast.py calibrate.py planner.py fronius.py weather.py solar.py api.py
  appliances.json    impostazioni predefinite degli elettrodomestici
gate/                cancello: relay.py (unico punto che comanda il relè: Shelly o simulazione), db.py (registro), api.py
web/                 index.html (pagina a schede), login.html, voltage.html, ftv.html, gate.html, manifest + icona (PWA "Casa")
data/                auth.db (utenti, sessioni, token; permessi 600), gate/gate.db (registro aperture), voltage/voltage.db, voltage/notifier_state.json, ftv/ftv.db, ftv/model.json,
                     ftv/appliances.json (impostazioni salvate dalla pagina)   — non versionata
telegram.env         TELEGRAM_TOKEN / TELEGRAM_CHAT_ID, un solo bot per tutte le notifiche — non versionato
server.env           facoltativo, variabili per il servizio (es. MHS_PUBLIC_URL) — non versionato, vedi server.env.example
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
| `/` | pagina "Casa" a schede: `#tensione`, `#fotovoltaico`, `#fotovoltaico/previsione`, `#cancello`; in alto i valori live |
| `/voltage/`, `/ftv/`, `/gate/` | pagine delle sezioni (caricate nelle schede, usabili anche da sole) |

Le pagine delle sezioni usano percorsi relativi (`../api/voltage/...`) e non si aggiornano mentre la loro
scheda è nascosta.

## Accesso
Più utenti, ognuno con la sua password; si gestiscono da terminale, come proprietario della cartella:
```sh
cd ~/agenti/home-assistant/my_home_server
.venv/bin/python auth.py user add NOME                    # crea un utente (chiede la password, min 10 caratteri)
.venv/bin/python auth.py user passwd NOME                 # cambia password e chiude le sue sessioni
.venv/bin/python auth.py user del NOME                    # elimina utente con sessioni e token
.venv/bin/python auth.py user list
.venv/bin/python auth.py token add telefono-NOME --user NOME   # token per my_home_app (mostrato una sola volta)
.venv/bin/python auth.py token list | token del NOME_TOKEN
.venv/bin/python auth.py sessions clear [NOME]            # es. telefono perso
```
- **Browser**: pagina `/login`, poi cookie di sessione (`HttpOnly`, `SameSite=Lax`, `Secure` quando arriva in
  HTTPS dal tunnel) valido 30 giorni e rinnovato con l'uso (`MHS_SESSION_DAYS`). Il DB conserva solo lo SHA-256.
  Pulsante "Esci" in alto a destra.
- **my_home_app** (app nativa): intestazione `Authorization: Bearer mhs_...`, un token per dispositivo,
  revocabile. Nessun CORS: non serve alle app native.
- Pubblici senza login solo `/login`, manifest, icona e `/api/health` (che senza login dice solo `{"ok": true}`).
- Password con hash scrypt; stesso tempo di risposta per utenti esistenti e no.
- Tentativi: dopo 5 errori dallo stesso IP attesa di 30 s che raddoppia a ogni errore (max 1 h); con 50 errori
  in 15 min da tutti gli IP il login si blocca per 15 min (le sessioni già aperte continuano a funzionare).
  Dietro il tunnel l'IP è quello reale del visitatore (`CF-Connecting-IP`, considerato solo se la richiesta
  arriva da cloudflared sulla stessa macchina).
- Login, logout e salvataggio impostazioni dal browser accettati solo dalla stessa origine (protezione CSRF).
- Login riusciti e falliti nel log del servizio (`journalctl -u my-home-server`).

## API
Riferimento completo per client (app Android `my_home_app`): **[API.md](API.md)**.

Tutte in GET, JSON, con login (cookie o `Authorization: Bearer`). Senza: `401`.
`from`/`to` = epoch in secondi. Elenco completo: `GET /api`.

| Endpoint | |
|---|---|
| `/api/summary` | ultima tensione, ultima potenza FTV con stato, produzione di oggi |
| `/api/health` | stato del servizio (pubblico: solo `ok`; con login anche i worker) |
| `/api/me` | utente autenticato e modalità (`session` o `token`) |
| `/api/voltage/stats`, `series`, `compliance`, `events`, `export.csv` | come nel vecchio voltage_meter (default ultima ora) |
| `/api/ftv/stats`, `series`, `energy`, `events`, `status`, `forecast`, `appliances`, `export.csv` | come nel vecchio ftv_meater (default ultime 24 h) |
| `POST /api/gate/open` | apre il cancello: impulso di 0,5 s al relè (**apre davvero**, vedi "Cancello") |
| `/api/gate/status`, `log` | modalità e ultima apertura; registro delle aperture |
| `POST /api/ftv/appliances` | salva le impostazioni degli elettrodomestici (unica scrittura; nessun dispositivo comandato) |

Errori: 400 `{"error": ...}` per parametri non validi, 401 senza login, 403 origine non consentita,
404 per percorsi sconosciuti, 503 se il DB manca.

## Cancello
Pulsante nella scheda "Cancello" (va **tenuto premuto 1 s**) o `POST /api/gate/open` dall'app: chiude il relè per
0,5 s. Protezioni: login obbligatorio (dal browser anche controllo dell'origine), un impulso alla volta (409),
almeno 3 s tra due aperture (429 con `Retry-After`). Ogni richiesta, anche rifiutata, finisce nel registro
`data/gate/gate.db` con utente, dispositivo (browser o nome del token), IP ed esito, e nel log del servizio.

Modalità (`MHS_GATE_MODE` in `server.env`, poi riavvio):
- `simulation` (default): nessun dispositivo comandato, la pagina lo segnala con un avviso.
- `shelly`: relè **Shelly 1 Mini Gen3** (`MHS_GATE_SHELLY_HOST=192.168.178.118`, uscita `MHS_GATE_SHELLY_ID=0`).
  L'impulso è `Switch.Set?id=0&on=true&toggle_after=0.5`: lo spegnimento lo garantisce lo Shelly stesso anche se
  rete o server cadono a metà. Prima dell'impulso si verifica che il contatto sia aperto, dopo che si sia
  riaperto (altrimenti viene spento e l'avviso finisce nel registro). Senza risposta il comando **non** viene
  ripetuto. Se allo Shelly si imposta una password: `MHS_GATE_SHELLY_PASSWORD` (digest SHA-256, utente admin).
  `GET /api/gate/status` riporta in `relay` se lo Shelly risponde; la pagina avvisa se è offline.

## Configurazione (variabili d'ambiente, tutte facoltative)
Per il servizio systemd vanno in `server.env` (vedi `server.env.example`).
`MHS_PORT` (9000), `MHS_BIND` (0.0.0.0), `MHS_DATA` (./data), `MHS_TELEGRAM_ENV` (./telegram.env),
`MHS_PUBLIC_URL` (indirizzo nei link Telegram, es. `https://casa.tuodominio.it`; default IP di casa:9000),
`MHS_SESSION_DAYS` (30), `MHS_GATE_MODE` (simulation | shelly), `MHS_GATE_SHELLY_HOST`, `MHS_GATE_SHELLY_ID` (0),
`MHS_GATE_SHELLY_PASSWORD`, `MHS_GATE_SHELLY_TIMEOUT_S` (3), `MHS_GATE_PULSE_S` (0.5), `MHS_GATE_COOLDOWN_S` (3);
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

## Dominio (internet tramite cloudflared)
Il servizio è pubblicato su **https://home.abramo.cloud** attraverso il tunnel cloudflared già presente sulla
macchina (tunnel "angelario", `/etc/cloudflared/config.yml`, servizio `cloudflared`), con una regola
`home.abramo.cloud -> http://localhost:9000`. Tutto con un comando (dopo aver creato almeno un utente):
```sh
sudo ./setup-domain.sh            # oppure: sudo ./setup-domain.sh altro.nome.abramo.cloud
```
Crea il record DNS, aggiunge la regola al tunnel (backup `config.yml.bak-*`), riavvia cloudflared e verifica che da
internet `/api/health` risponda e i dati chiedano il login. Imposta anche `MHS_PUBLIC_URL` in `server.env`.
Togliere la pubblicazione: rimuovere le 4 righe di `home.abramo.cloud` da `/etc/cloudflared/config.yml`,
`sudo systemctl restart cloudflared` e cancellare il record DNS dal pannello Cloudflare.
