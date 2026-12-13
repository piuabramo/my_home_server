#!/bin/sh
# Pubblica my_home_server su internet tramite il tunnel cloudflared già presente sulla macchina.
# Uso (in un terminale, serve la password):  sudo ./setup-domain.sh [home.abramo.cloud]
#
#  1. controlla che esista almeno un utente (altrimenti nessuno potrebbe entrare)
#  2. imposta MHS_PUBLIC_URL in server.env (link nei messaggi Telegram)
#  3. installa/aggiorna my-home-server (install-system.sh) e verifica che le API rifiutino chi non ha fatto login:
#     solo dopo si espone il servizio
#  4. crea il record DNS del nome verso il tunnel (cloudflared tunnel route dns)
#  5. aggiunge la regola nome -> localhost:9000 a /etc/cloudflared/config.yml (con backup), la valida
#  6. riavvia cloudflared (gli altri siti del tunnel, es. angelario, restano fermi qualche secondo)
#  7. verifica dall'esterno: https://<nome>/api/health risponde, /api/summary chiede il login
# Se la configurazione non è valida o cloudflared non riparte, ripristina il backup.
# Si può rilanciare: i passaggi già fatti vengono saltati.
set -e
[ "$(id -u)" = 0 ] || { echo "Lancia con sudo: sudo $0 $*"; exit 1; }

HOST="${1:-home.abramo.cloud}"
DIR="$(cd "$(dirname "$0")" && pwd)"
USR="$(stat -c %U "$DIR")"
HOME_USR="$(getent passwd "$USR" | cut -d: -f6)"
PY="$DIR/.venv/bin/python"
PORT=9000
CF_CONF=/etc/cloudflared/config.yml

say()  { printf '\n==> %s\n' "$*"; }
info() { printf '    %s\n' "$*"; }
as_user() { (cd "$DIR" && sudo -u "$USR" "$@"); }

# ---------- 1. utenti ----------
say "Controlli preliminari"
command -v cloudflared >/dev/null || { echo "cloudflared non installato"; exit 1; }
[ -f "$CF_CONF" ] || { echo "Manca $CF_CONF"; exit 1; }
TUNNEL="$(sed -n 's/^tunnel:[[:space:]]*\([^[:space:]#]*\).*/\1/p' "$CF_CONF")"
[ -n "$TUNNEL" ] || { echo "Tunnel non trovato in $CF_CONF"; exit 1; }
info "tunnel $TUNNEL, nome $HOST"
if ! as_user "$PY" -c "import auth, sys; sys.exit(0 if auth.has_users() else 1)"; then
  echo "Nessun utente: prima creane uno, poi rilancia questo script:"
  echo "  cd $DIR && sudo -u $USR .venv/bin/python auth.py user add NOME"
  exit 1
fi
info "utenti: $(as_user "$PY" auth.py user list | cut -d' ' -f1 | tr '\n' ' ')"

# ---------- 2. indirizzo pubblico ----------
say "Indirizzo pubblico nei messaggi: https://$HOST"
ENVF="$DIR/server.env"
if [ -f "$ENVF" ] && grep -q '^MHS_PUBLIC_URL=' "$ENVF"; then
  sed -i "s|^MHS_PUBLIC_URL=.*|MHS_PUBLIC_URL=https://$HOST|" "$ENVF"
else
  echo "MHS_PUBLIC_URL=https://$HOST" >> "$ENVF"
fi
chown "$USR" "$ENVF"

# ---------- 3. servizio con login ----------
say "Aggiorno my-home-server (versione con login)"
"$DIR/install-system.sh"
code="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/api/summary" || true)"
if [ "$code" != 401 ]; then
  echo "Le API rispondono $code senza login (atteso 401): non espongo il servizio su internet"
  exit 1
fi
info "senza login le API rispondono 401: ok"

# ---------- 4. DNS ----------
say "Record DNS $HOST -> tunnel"
CERT="$HOME_USR/.cloudflared/cert.pem"   # certificato dell'account (da "cloudflared tunnel login")
[ -f "$CERT" ] || { echo "Manca $CERT: esegui prima  cloudflared tunnel login  come $USR"; exit 1; }
if out="$(cloudflared tunnel --origincert "$CERT" route dns "$TUNNEL" "$HOST" 2>&1)"; then
  info "$(echo "$out" | tail -1)"
elif echo "$out" | grep -qi "already exists"; then
  info "record già presente"
else
  echo "$out"
  echo "Creazione del record DNS fallita: nessuna modifica al tunnel"
  exit 1
fi

# ---------- 5-6. regola nel tunnel ----------
if grep -q "hostname: $HOST\$" "$CF_CONF"; then
  say "Regola per $HOST già presente in $CF_CONF"
else
  say "Aggiungo la regola $HOST -> localhost:$PORT al tunnel"
  BAK="$CF_CONF.bak-$(date +%Y%m%d-%H%M%S)"
  cp -p "$CF_CONF" "$BAK"
  info "backup: $BAK"
  python3 - "$CF_CONF" "$HOST" "$PORT" <<'PYEOF'
import sys
path, host, port = sys.argv[1:]
s = open(path).read()
anchor = "  - service: http_status:404"
if s.count(anchor) != 1:
    sys.exit("regola finale 'http_status:404' non trovata: modifica il file a mano")
rule = f"""  - hostname: {host}
    service: http://localhost:{port}
    originRequest:
      httpHostHeader: {host}
"""
open(path, "w").write(s.replace(anchor, rule + anchor))
PYEOF
  if ! cloudflared tunnel --config "$CF_CONF" ingress validate >/dev/null 2>&1; then
    cp -p "$BAK" "$CF_CONF"
    echo "Configurazione non valida: ripristinato il backup"
    exit 1
  fi
  cloudflared tunnel --config "$CF_CONF" ingress rule "https://$HOST/" | sed 's/^/    /'
  say "Riavvio cloudflared"
  systemctl restart cloudflared
  sleep 5
  if ! systemctl is-active --quiet cloudflared; then
    echo "cloudflared non è ripartito: ripristino il backup"
    cp -p "$BAK" "$CF_CONF"
    systemctl restart cloudflared
    journalctl -u cloudflared -n 20 --no-pager
    exit 1
  fi
  info "cloudflared attivo"
fi

# ---------- 7. verifica dall'esterno ----------
say "Verifica tramite https://$HOST"
ok=""
for i in $(seq 1 30); do
  h="$(curl -s --max-time 10 "https://$HOST/api/health" || true)"
  if [ "$h" = '{"ok": true}' ]; then ok=1; break; fi
  sleep 3
done
if [ -z "$ok" ]; then
  info "ATTENZIONE: https://$HOST non risponde ancora (risposta: ${h:-nessuna})."
  info "Il DNS può impiegare qualche minuto: riprova con  curl https://$HOST/api/health"
  exit 1
fi
info "https://$HOST/api/health -> $h"
s="$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "https://$HOST/api/summary")"
info "https://$HOST/api/summary senza login -> $s (atteso 401)"
l="$(curl -s -o /dev/null -w '%{http_code} %{redirect_url}' --max-time 10 "https://$HOST/")"
info "https://$HOST/ senza login -> $l"
[ "$s" = 401 ] || { echo "ATTENZIONE: i dati sono raggiungibili senza login! Controlla subito."; exit 1; }
say "Fatto: https://$HOST/"
