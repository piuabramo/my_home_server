#!/usr/bin/env python3
"""my_home_server: un unico servizio per la domotica di casa.

Un solo processo che contiene:
- i worker (thread) che leggono i dispositivi e mandano le notifiche:
    voltage.collector  tensione dallo Shelly ogni secondo
    voltage.notifier   riepilogo Telegram dei valori fuori norma
    ftv.collector      inverter Fronius in tempo reale
    ftv.archive        storico a 5 minuti del Datamanager
    ftv.forecast       meteo, previsione, calibrazione (in sottoprocesso), notifiche
- il server web (porta 9000):
    /                  pagina unica a schede (web/index.html)
    /voltage/ /ftv/    pagine delle singole sezioni (caricate dalle schede)
    /api/...           API JSON, vedi GET /api

Se un worker termina per un errore, il processo si ferma con codice 1 e systemd lo riavvia."""
import json
import logging
import os
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import common
import ftv.api
import ftv.archive
import ftv.collector
import ftv.db
import ftv.forecast
import voltage.api
import voltage.collector
import voltage.db
import voltage.notifier

log = logging.getLogger("main")
BIND = os.environ.get("MHS_BIND", "0.0.0.0")
WEB = os.path.join(common.ROOT, "web")
STARTED = int(time.time())

WORKERS = {
    "voltage.collector": voltage.collector.run,
    "voltage.notifier": voltage.notifier.run,
    "ftv.collector": ftv.collector.run,
    "ftv.archive": ftv.archive.run,
    "ftv.forecast": ftv.forecast.run,
}
SECTIONS = {"voltage": voltage.api, "ftv": ftv.api}
PAGES = {  # percorso -> (file in web/, content-type)
    "/": ("index.html", "text/html; charset=utf-8"),
    "/voltage/": ("voltage.html", "text/html; charset=utf-8"),
    "/ftv/": ("ftv.html", "text/html; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}
API_INDEX = {
    "summary": "GET /api/summary — ultima tensione, potenza FTV e produzione di oggi",
    "health": "GET /api/health — stato dei worker",
    "voltage": {
        "stats": "GET /api/voltage/stats?from&to (epoch s, default ultima ora)",
        "series": "GET /api/voltage/series?from&to&points",
        "compliance": "GET /api/voltage/compliance?from&to — verifica CEI EN 50160",
        "events": "GET /api/voltage/events?from&to&limit",
        "export.csv": "GET /api/voltage/export.csv?from&to",
    },
    "ftv": {
        "stats": "GET /api/ftv/stats?from&to (epoch s, default ultime 24 h)",
        "series": "GET /api/ftv/series?from&to&points&metric=pac|uac|fac|udc|idc|temp",
        "energy": "GET /api/ftv/energy?from&to&group=day|month|year",
        "events": "GET /api/ftv/events?from&to&limit",
        "status": "GET /api/ftv/status — stato dell'archivio",
        "forecast": "GET /api/ftv/forecast — previsione e orari elettrodomestici",
        "appliances": "GET /api/ftv/appliances · POST /api/ftv/appliances (salva le impostazioni)",
        "export.csv": "GET /api/ftv/export.csv?from&to&source=archive|samples",
    },
}

stop = threading.Event()
failed = threading.Event()
threads = {}


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    server_version = "MyHomeServer/1.0"

    def log_message(self, *a):
        pass

    def _cors(self):
        # Solo lettura da altre origini (my_home_app); il POST resta riservato alla stessa origine.
        self.send_header("Access-Control-Allow-Origin", "*")

    def send_json(self, code, body):
        self.send_body(code, json.dumps(body).encode(), "application/json")

    def send_body(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if self.path.startswith("/api/"):
            self._cors()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_csv(self, filename, header, chunks):
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self._cors()
        self.end_headers()
        if self.command == "HEAD":
            return
        self.wfile.write(header.encode())
        for c in chunks:
            self.wfile.write(c.encode())

    def redirect(self, location):
        self.send_response(301)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _dispatch(self, fn):
        try:
            fn()
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            self.send_json(400, {"error": str(e)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            log.exception("Errore su %s %s", self.command, self.path)
            try:
                self.send_json(500, {"error": str(e)})
            except OSError:
                pass

    def do_GET(self):
        self._dispatch(self._get)

    do_HEAD = do_GET

    def do_POST(self):
        self._dispatch(self._post)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def _get(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = "/" if u.path == "/index.html" else u.path
        if path in PAGES:
            name, ctype = PAGES[path]
            with open(os.path.join(WEB, name), "rb") as f:
                return self.send_body(200, f.read(), ctype)
        if path.rstrip("/") in ("/voltage", "/ftv"):
            return self.redirect(path.rstrip("/") + "/")
        if path in ("/api", "/api/"):
            return self.send_json(200, API_INDEX)
        if path == "/api/health":
            return self.send_json(200, health())
        if path == "/api/summary":
            return self.send_json(200, summary())
        parts = path.split("/")  # ['', 'api', sezione, route]
        if len(parts) == 4 and parts[1] == "api" and parts[2] in SECTIONS:
            if SECTIONS[parts[2]].handle_get(self, parts[3], q):
                return
        self.send_json(404, {"error": "not found"})

    def _post(self):
        parts = urlparse(self.path).path.split("/")
        if len(parts) == 4 and parts[1] == "api" and parts[2] == "ftv":
            n = int(self.headers.get("Content-Length", 0))
            if n > 20000:
                raise ValueError("richiesta troppo grande")
            if ftv.api.handle_post(self, parts[3], self.rfile.read(n)):
                return
        self.send_json(404, {"error": "not found"})


def health():
    return {"ok": all(t.is_alive() for t in threads.values()), "started": STARTED,
            "workers": {n: t.is_alive() for n, t in threads.items()}}


def summary():
    out = {"ts": int(time.time())}
    for name, mod, db in (("voltage", voltage.api, voltage.db), ("ftv", ftv.api, ftv.db)):
        try:
            conn = db.connect(readonly=True)
            try:
                out[name] = mod.summary(conn)
            finally:
                conn.close()
        except Exception as e:
            out[name] = {"error": str(e)}
    return out


# ---------- worker ----------

def start_worker(name, fn):
    def wrap():
        try:
            fn(stop)
        except Exception:
            log.exception("Worker %s: errore non gestito", name)
        if not stop.is_set():
            log.error("Worker %s terminato inatteso: arresto del servizio", name)
            failed.set()
            stop.set()

    t = threading.Thread(target=wrap, name=name)
    t.start()
    threads[name] = t


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())

    # crea DB e schemi prima di avviare i thread (i lettori aprono in sola lettura)
    voltage.db.connect().close()
    ftv.db.connect().close()

    srv = ThreadingHTTPServer((BIND, common.PORT), Handler)
    srv.daemon_threads = True
    for name, fn in WORKERS.items():
        start_worker(name, fn)
    web = threading.Thread(target=srv.serve_forever, name="http", daemon=True)
    web.start()
    log.info("Interfaccia su http://%s:%d (dati in %s)", BIND, common.PORT, common.DATA_DIR)

    while not stop.wait(1):
        pass
    log.info("Arresto in corso...")
    srv.shutdown()
    deadline = time.time() + 20
    for name, t in threads.items():
        t.join(max(0.1, deadline - time.time()))
        if t.is_alive():
            log.warning("Worker %s non si è fermato in tempo", name)
    srv.server_close()
    log.info("Arrestato")
    sys.exit(1 if failed.is_set() else 0)


if __name__ == "__main__":
    main()
