"""Configurazione e helper condivisi tra le sezioni (tensione, fotovoltaico)."""
import json
import os
import socket
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("MHS_DATA", os.path.join(ROOT, "data"))
PORT = int(os.environ.get("MHS_PORT", "9000"))
TELEGRAM_ENV = os.environ.get("MHS_TELEGRAM_ENV", os.path.join(ROOT, "telegram.env"))


def data_path(*parts):
    return os.path.join(DATA_DIR, *parts)


# ---------- Telegram ----------

def load_env():
    """Legge telegram.env (TELEGRAM_TOKEN, TELEGRAM_CHAT_ID). Dict vuoto se manca."""
    cfg = {}
    if os.path.exists(TELEGRAM_ENV):
        with open(TELEGRAM_ENV) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    cfg[k.strip()] = v.strip().strip('"').strip("'")
    return cfg


def telegram_ready(cfg):
    return bool(cfg.get("TELEGRAM_TOKEN") and cfg.get("TELEGRAM_CHAT_ID"))


def tg(token, method, **params):
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=data)
    with urllib.request.urlopen(req, timeout=20) as r:
        res = json.load(r)
    if not res.get("ok"):
        raise RuntimeError(res.get("description", "errore Telegram"))
    return res["result"]


def send(cfg, text):
    tg(cfg["TELEGRAM_TOKEN"], "sendMessage", chat_id=cfg["TELEGRAM_CHAT_ID"], text=text,
       disable_web_page_preview="true")


def local_url(path=""):
    """Indirizzo dell'interfaccia per i link nei messaggi: MHS_PUBLIC_URL (es. il dominio del tunnel)
    se impostato, altrimenti l'indirizzo nella rete di casa."""
    public = os.environ.get("MHS_PUBLIC_URL", "").rstrip("/")
    if public:
        return f"{public}/{path}"
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.178.1", 80))
        ip = s.getsockname()[0]
        s.close()
    except OSError:
        ip = "localhost"
    return f"http://{ip}:{PORT}/{path}"
