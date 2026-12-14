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
    /voltage/ /ftv/ /gate/  pagine delle singole sezioni (caricate dalle schede)
    /api/...           API JSON, vedi GET /api
    /login             accesso (tutto il resto richiede login: cookie di sessione o token Bearer, vedi auth.py)

Se un worker termina per un errore, il processo si ferma con codice 1 e systemd lo riavvia."""
import json
import logging
import os
import signal
import sys
import threading
import time
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

import auth
import common
import ftv.api
import ftv.archive
import ftv.collector
import ftv.db
import ftv.forecast
import gate.api
import gate.db
import gate.relay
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
SECTIONS = {"voltage": voltage.api, "ftv": ftv.api, "gate": gate.api}
PAGES = {  # percorso -> (file in web/, content-type)
    "/": ("index.html", "text/html; charset=utf-8"),
    "/voltage/": ("voltage.html", "text/html; charset=utf-8"),
    "/ftv/": ("ftv.html", "text/html; charset=utf-8"),
    "/gate/": ("gate.html", "text/html; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}
API_INDEX = {
    "summary": "GET /api/summary — ultima tensione, potenza FTV e produzione di oggi",
    "health": "GET /api/health — stato del servizio (pubblico: solo ok)",
    "me": "GET /api/me — utente autenticato",
    "auth": "browser: login su /login (cookie di sessione); app: intestazione Authorization: Bearer <token>",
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
    "gate": {
        "open": "POST /api/gate/open — impulso al relè del cancello (Shelly, o simulato); 409 se già in corso, 429 se troppo presto",
        "status": "GET /api/gate/status — modalità, durata impulso, stato del relè, ultima apertura",
        "log": "GET /api/gate/log?limit&from&to — registro delle aperture",
    },
}

stop = threading.Event()
failed = threading.Event()
threads = {}


# ---------- HTTP ----------

PUBLIC = {"/login", "/manifest.webmanifest", "/icon.svg", "/api/health"}  # accessibili senza login


def safe_next(n):
    """Solo percorsi interni dopo il login (niente redirect verso altri siti)."""
    return n if n.startswith("/") and not n.startswith("//") and "\\" not in n else "/"


class Handler(BaseHTTPRequestHandler):
    server_version = "MyHomeServer/1.0"
    user = via = client = None

    def log_message(self, *a):
        pass

    def end_headers(self):  # intestazioni di sicurezza su ogni risposta
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "same-origin")
        super().end_headers()

    # ----- risposte -----

    def send_json(self, code, body, headers=()):
        self.send_body(code, json.dumps(body).encode(), "application/json", headers)

    def send_body(self, code, body, ctype, headers=()):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_csv(self, filename, header, chunks):
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command == "HEAD":
            return
        self.wfile.write(header.encode())
        for c in chunks:
            self.wfile.write(c.encode())

    def redirect(self, location, code=303, headers=()):
        self.send_response(code)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()

    def page(self, name, ctype="text/html; charset=utf-8"):
        with open(os.path.join(WEB, name), "rb") as f:
            self.send_body(200, f.read(), ctype)

    # ----- richiesta -----

    def client_ip(self):
        ip = self.client_address[0]
        if ip in ("127.0.0.1", "::1"):  # cloudflared gira sulla stessa macchina: IP reale nell'intestazione
            ip = self.headers.get("CF-Connecting-IP", ip)
        return ip

    def is_https(self):
        return (self.headers.get("X-Forwarded-Proto") == "https"
                or '"https"' in self.headers.get("Cf-Visitor", ""))

    def cookie(self, name):
        c = SimpleCookie()
        try:
            c.load(self.headers.get("Cookie", ""))
        except CookieError:
            return None
        return c[name].value if name in c else None

    def same_origin(self):
        """Protezione CSRF per le richieste che modificano qualcosa con il cookie di sessione."""
        src = self.headers.get("Origin") or self.headers.get("Referer")
        if not src:
            return False
        host = urlparse(src).netloc
        return bool(host) and host in (self.headers.get("Host"), self.headers.get("X-Forwarded-Host"))

    def authenticate(self):
        h = self.headers.get("Authorization", "")
        if h.startswith("Bearer "):
            r = auth.check_token(h[7:].strip())
            if r:
                self.user, self.via, self.client = r[0], "token", r[1]
        else:
            u = auth.check_session(self.cookie(auth.COOKIE))
            if u:
                self.user, self.via, self.client = u, "session", "browser"
        return self.user is not None

    def deny(self, path):
        if path.startswith("/api/"):
            return self.send_json(401, {"error": "autenticazione richiesta"},
                                  [("WWW-Authenticate", 'Bearer realm="my_home_server"')])
        nxt = self.path if self.path.startswith("/") else "/"
        self.redirect("/login?next=" + quote(nxt, safe=""))

    def read_body(self, limit):
        n = int(self.headers.get("Content-Length", 0))
        if n > limit:
            raise ValueError("richiesta troppo grande")
        return self.rfile.read(n)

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

    # ----- GET -----

    def _get(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = "/" if u.path == "/index.html" else u.path
        authed = self.authenticate()
        if path == "/login":
            if authed and self.via == "session":
                return self.redirect(safe_next(q.get("next", ["/"])[0]))
            return self.page("login.html")
        if path == "/api/health":
            return self.send_json(200, health(detail=authed))
        if path in PUBLIC and path in PAGES:
            return self.page(*PAGES[path])
        if not authed:
            return self.deny(path)
        if path in PAGES:
            return self.page(*PAGES[path])
        if path.rstrip("/") in ("/voltage", "/ftv", "/gate"):
            return self.redirect(path.rstrip("/") + "/", 301)
        if path in ("/api", "/api/"):
            return self.send_json(200, API_INDEX)
        if path == "/api/me":
            return self.send_json(200, {"user": self.user, "via": self.via})
        if path == "/api/summary":
            return self.send_json(200, summary())
        parts = path.split("/")  # ['', 'api', sezione, route]
        if len(parts) == 4 and parts[1] == "api" and parts[2] in SECTIONS:
            if SECTIONS[parts[2]].handle_get(self, parts[3], q):
                return
        self.send_json(404, {"error": "not found"})

    # ----- POST -----

    def _post(self):
        path = urlparse(self.path).path
        if path == "/login":
            return self._login()
        if path == "/logout":
            if not self.same_origin():
                return self.send_json(403, {"error": "origine non consentita"})
            auth.delete_session(self.cookie(auth.COOKIE))
            return self.redirect("/login?out=1", headers=[("Set-Cookie", self._cookie("", 0))])
        if not self.authenticate():
            return self.deny(path)
        if self.via == "session" and not self.same_origin():
            return self.send_json(403, {"error": "origine non consentita"})
        parts = path.split("/")
        if len(parts) == 4 and parts[1] == "api" and parts[2] in SECTIONS:
            mod = SECTIONS[parts[2]]
            if hasattr(mod, "handle_post") and mod.handle_post(self, parts[3], self.read_body(20000)):
                return
        self.send_json(404, {"error": "not found"})

    def _cookie(self, value, max_age):
        return (f"{auth.COOKIE}={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax"
                + ("; Secure" if self.is_https() else ""))

    def _login(self):
        form = parse_qs(self.read_body(4096).decode("utf-8", "replace"))
        nxt = safe_next(form.get("next", ["/"])[0])
        back = "/login?next=" + quote(nxt, safe="")
        if not self.same_origin():
            return self.redirect(back + "&e=origin")
        ip = self.client_ip()
        wait = auth.limiter.wait(ip)
        if wait:
            return self.redirect(back + f"&e=wait&s={wait}")
        name = form.get("user", [""])[0].strip()[:64]
        if name and auth.verify_user(name, form.get("password", [""])[0]):
            auth.limiter.ok(ip)
            tok = auth.create_session(name, ip, self.headers.get("User-Agent"))
            log.info("Login di %s da %s", name, ip)
            return self.redirect(nxt, headers=[("Set-Cookie", self._cookie(tok, auth.SESSION_S))])
        auth.limiter.fail(ip)
        log.warning("Login fallito per %r da %s", name, ip)
        self.redirect(back + "&e=1")


def health(detail=False):
    """Pubblico: solo ok; con login anche il dettaglio dei worker."""
    out = {"ok": all(t.is_alive() for t in threads.values())}
    if detail:
        out.update(started=STARTED, workers={n: t.is_alive() for n, t in threads.items()})
    return out


def summary():
    out = {"ts": int(time.time())}
    for name, mod, db in (("voltage", voltage.api, voltage.db), ("ftv", ftv.api, ftv.db), ("gate", gate.api, gate.db)):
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
    gate.db.connect().close()
    for problem in gate.relay.check_config():
        log.error("Cancello: %s", problem)
    log.info("Cancello: modalità %s%s", gate.relay.MODE,
             f" (Shelly {gate.relay.SHELLY_HOST}, id {gate.relay.SHELLY_ID})" if gate.relay.MODE == "shelly" else "")
    if not auth.has_users():
        log.warning("Nessun utente configurato: nessuno può accedere. Crealo con: .venv/bin/python auth.py user add NOME")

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
