#!/usr/bin/env python3
"""Autenticazione di my_home_server: utenti con password, sessioni del browser, token API per my_home_app.

- Password: hash scrypt con sale casuale, mai salvate in chiaro.
- Sessioni (browser): cookie casuale da 256 bit; il DB conserva solo lo SHA-256. Durata 30 giorni,
  rinnovata con l'uso (al massimo una scrittura al giorno per sessione).
- Token API (my_home_app): "mhs_..." da 256 bit, uno per dispositivo, inviati come
  "Authorization: Bearer <token>"; il DB conserva solo lo SHA-256. Mostrati una sola volta.
- Tentativi di login limitati per IP (attesa crescente) e in totale.
Tutto in data/auth.db (permessi 600).

Uso (dalla cartella principale, come proprietario della cartella):
    .venv/bin/python auth.py user add NOME        crea un utente (chiede la password)
    .venv/bin/python auth.py user passwd NOME     cambia password (chiude le sue sessioni)
    .venv/bin/python auth.py user del NOME        elimina utente, sessioni e token
    .venv/bin/python auth.py user list
    .venv/bin/python auth.py token add NOME --user UTENTE   nuovo token per un dispositivo
    .venv/bin/python auth.py token del NOME       revoca un token
    .venv/bin/python auth.py token list
    .venv/bin/python auth.py sessions clear [UTENTE]        chiude le sessioni (tutte o di un utente)"""
import base64
import getpass
import hashlib
import hmac
import logging
import os
import secrets
import sqlite3
import sys
import threading
import time

import common

DB_PATH = os.environ.get("MHS_AUTH_DB", common.data_path("auth.db"))
SESSION_DAYS = int(os.environ.get("MHS_SESSION_DAYS", "30"))
SESSION_S = SESSION_DAYS * 86400
RENEW_AFTER = 86400          # rinnova la scadenza della sessione al massimo una volta al giorno
TOKEN_TOUCH = 3600           # aggiorna "ultimo uso" del token al massimo una volta all'ora
MIN_PASSWORD = 10
SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1}
COOKIE = "mhs_session"

# limiti ai tentativi di login
IP_FREE = 5                  # errori consentiti per IP prima delle attese
IP_WINDOW = 900              # finestra di conteggio (s)
IP_MAX_WAIT = 3600
FORGET = 2 * IP_MAX_WAIT     # senza errori per questo tempo, il conteggio di un IP si azzera
GLOBAL_MAX = 50              # errori totali nella finestra oltre cui il login si blocca per tutti
GLOBAL_BLOCK = 900

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (name TEXT PRIMARY KEY, pw TEXT NOT NULL, created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (
    hash TEXT PRIMARY KEY, user TEXT NOT NULL, created INTEGER NOT NULL, expires INTEGER NOT NULL,
    ip TEXT, agent TEXT);
CREATE TABLE IF NOT EXISTS tokens (
    name TEXT PRIMARY KEY, hash TEXT NOT NULL UNIQUE, user TEXT NOT NULL, created INTEGER NOT NULL,
    last_used INTEGER);
"""

log = logging.getLogger("auth")


def connect():
    new = not os.path.exists(DB_PATH)
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    if new:
        os.chmod(DB_PATH, 0o600)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


def _sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


# ---------- password ----------

def hash_password(pw):
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, maxmem=64 * 1024 * 1024, **SCRYPT)
    return "scrypt${n}${r}${p}$".format(**SCRYPT) + base64.b64encode(salt).decode() + "$" + base64.b64encode(h).decode()


def check_password(pw, stored):
    try:
        _, n, r, p, salt, h = stored.split("$")
        got = hashlib.scrypt(pw.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             maxmem=64 * 1024 * 1024)
        return hmac.compare_digest(got, base64.b64decode(h))
    except (ValueError, TypeError):
        return False


_DUMMY = hash_password(secrets.token_hex(16))  # per utenti inesistenti: stesso tempo di risposta


def verify_user(name, pw):
    conn = connect()
    try:
        r = conn.execute("SELECT pw FROM users WHERE name=?", (name,)).fetchone()
    finally:
        conn.close()
    ok = check_password(pw, r[0] if r else _DUMMY)
    return bool(r) and ok


def has_users():
    conn = connect()
    try:
        return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0
    finally:
        conn.close()


# ---------- sessioni ----------

def create_session(user, ip=None, agent=None):
    tok = secrets.token_urlsafe(32)
    now = int(time.time())
    conn = connect()
    try:
        conn.execute("DELETE FROM sessions WHERE expires < ?", (now,))
        conn.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?)",
                     (_sha(tok), user, now, now + SESSION_S, ip, (agent or "")[:200]))
        conn.commit()
    finally:
        conn.close()
    return tok


def check_session(tok):
    """Ritorna l'utente della sessione valida (rinnovandone la scadenza), altrimenti None."""
    if not tok:
        return None
    now = int(time.time())
    h = _sha(tok)
    conn = connect()
    try:
        r = conn.execute("SELECT user, expires FROM sessions WHERE hash=?", (h,)).fetchone()
        if not r or r[1] < now:
            return None
        if r[1] - now < SESSION_S - RENEW_AFTER:
            conn.execute("UPDATE sessions SET expires=? WHERE hash=?", (now + SESSION_S, h))
            conn.commit()
        return r[0]
    finally:
        conn.close()


def delete_session(tok):
    if not tok:
        return
    conn = connect()
    try:
        conn.execute("DELETE FROM sessions WHERE hash=?", (_sha(tok),))
        conn.commit()
    finally:
        conn.close()


# ---------- token API ----------

def check_token(tok):
    """Ritorna (utente, nome del token) se il token è valido, altrimenti None."""
    if not tok or not tok.startswith("mhs_"):
        return None
    conn = connect()
    try:
        r = conn.execute("SELECT user, name, last_used FROM tokens WHERE hash=?", (_sha(tok),)).fetchone()
        if not r:
            return None
        now = int(time.time())
        if not r[2] or now - r[2] > TOKEN_TOUCH:
            conn.execute("UPDATE tokens SET last_used=? WHERE name=?", (now, r[1]))
            conn.commit()
        return r[0], r[1]
    finally:
        conn.close()


# ---------- limiti ai tentativi ----------

class Limiter:
    """Errori di login per IP (attesa crescente dopo IP_FREE errori) e totali. In memoria."""

    def __init__(self):
        self.lock = threading.Lock()
        self.ip = {}          # ip -> [errori, ultimo errore]
        self.recent = []      # istanti degli errori (tutti gli IP)
        self.blocked_until = 0

    def wait(self, ip):
        """Secondi da attendere prima di poter riprovare (0 = consentito)."""
        now = time.time()
        with self.lock:
            if now < self.blocked_until:
                return int(self.blocked_until - now) + 1
            n, last = self.ip.get(ip, (0, 0))
            if n < IP_FREE or now - last > FORGET:
                return 0
            rem = last + min(IP_MAX_WAIT, 30 * 2 ** (n - IP_FREE)) - now
            return int(rem) + 1 if rem > 0 else 0

    def fail(self, ip):
        now = time.time()
        with self.lock:
            if len(self.ip) > 10000:  # dimentica gli IP vecchi (memoria limitata)
                self.ip = {k: v for k, v in self.ip.items() if now - v[1] <= FORGET}
            n, last = self.ip.get(ip, (0, 0))
            self.ip[ip] = [1 if now - last > FORGET else n + 1, now]
            self.recent = [t for t in self.recent if now - t < IP_WINDOW] + [now]
            if len(self.recent) >= GLOBAL_MAX:
                self.blocked_until = now + GLOBAL_BLOCK
                self.recent = []
                log.warning("Troppi login falliti (%d in %d min): login bloccato per %d min",
                            GLOBAL_MAX, IP_WINDOW // 60, GLOBAL_BLOCK // 60)

    def ok(self, ip):
        with self.lock:
            self.ip.pop(ip, None)


limiter = Limiter()


# ---------- comandi ----------

def _ask_password():
    while True:
        pw = getpass.getpass("Password: ")
        if len(pw) < MIN_PASSWORD:
            print(f"Almeno {MIN_PASSWORD} caratteri.")
            continue
        if getpass.getpass("Ripeti la password: ") != pw:
            print("Le password non coincidono.")
            continue
        return pw


def _fmt(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "—"


def cli(args):
    conn = connect()
    try:
        cmd = args[:2]
        if cmd == ["user", "add"] and len(args) == 3:
            name = args[2]
            if conn.execute("SELECT 1 FROM users WHERE name=?", (name,)).fetchone():
                sys.exit(f"L'utente {name} esiste già (per cambiare password: user passwd {name})")
            conn.execute("INSERT INTO users VALUES (?,?,?)", (name, hash_password(_ask_password()), int(time.time())))
            print(f"Utente {name} creato.")
        elif cmd == ["user", "passwd"] and len(args) == 3:
            if not conn.execute("SELECT 1 FROM users WHERE name=?", (args[2],)).fetchone():
                sys.exit(f"Utente {args[2]} inesistente")
            conn.execute("UPDATE users SET pw=? WHERE name=?", (hash_password(_ask_password()), args[2]))
            n = conn.execute("DELETE FROM sessions WHERE user=?", (args[2],)).rowcount
            print(f"Password cambiata; chiuse {n} sessioni.")
        elif cmd == ["user", "del"] and len(args) == 3:
            if not conn.execute("DELETE FROM users WHERE name=?", (args[2],)).rowcount:
                sys.exit(f"Utente {args[2]} inesistente")
            conn.execute("DELETE FROM sessions WHERE user=?", (args[2],))
            conn.execute("DELETE FROM tokens WHERE user=?", (args[2],))
            print(f"Utente {args[2]} eliminato con sessioni e token.")
        elif cmd == ["user", "list"]:
            now = int(time.time())
            for name, created in conn.execute("SELECT name, created FROM users ORDER BY name"):
                s = conn.execute("SELECT COUNT(*) FROM sessions WHERE user=? AND expires>=?", (name, now)).fetchone()[0]
                t = conn.execute("SELECT COUNT(*) FROM tokens WHERE user=?", (name,)).fetchone()[0]
                print(f"{name:20} creato {_fmt(created)}  sessioni attive {s}  token {t}")
        elif cmd == ["token", "add"] and len(args) == 5 and args[3] == "--user":
            name, user = args[2], args[4]
            if not conn.execute("SELECT 1 FROM users WHERE name=?", (user,)).fetchone():
                sys.exit(f"Utente {user} inesistente")
            if conn.execute("SELECT 1 FROM tokens WHERE name=?", (name,)).fetchone():
                sys.exit(f"Esiste già un token {name}")
            tok = "mhs_" + secrets.token_urlsafe(32)
            conn.execute("INSERT INTO tokens VALUES (?,?,?,?,NULL)", (name, _sha(tok), user, int(time.time())))
            print(f"Token {name} (utente {user}). Copialo ora, non verrà più mostrato:\n\n{tok}\n")
            print("Uso: intestazione HTTP  Authorization: Bearer <token>")
        elif cmd == ["token", "del"] and len(args) == 3:
            if not conn.execute("DELETE FROM tokens WHERE name=?", (args[2],)).rowcount:
                sys.exit(f"Token {args[2]} inesistente")
            print(f"Token {args[2]} revocato.")
        elif cmd == ["token", "list"]:
            for name, user, created, used in conn.execute("SELECT name, user, created, last_used FROM tokens ORDER BY name"):
                print(f"{name:24} utente {user:16} creato {_fmt(created)}  ultimo uso {_fmt(used)}")
        elif cmd == ["sessions", "clear"] and len(args) in (2, 3):
            if len(args) == 3:
                n = conn.execute("DELETE FROM sessions WHERE user=?", (args[2],)).rowcount
            else:
                n = conn.execute("DELETE FROM sessions").rowcount
            print(f"Chiuse {n} sessioni.")
        else:
            sys.exit(__doc__)
        conn.commit()
    finally:
        conn.close()


if __name__ == "__main__":
    cli(sys.argv[1:])
