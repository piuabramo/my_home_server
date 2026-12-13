#!/bin/sh
# Passaggio completo a my-home-server, in un solo comando (da lanciare in un terminale, serve la password):
#
#   sudo ./install-system.sh             installa o aggiorna il servizio
#   sudo ./install-system.sh --rollback  torna ai vecchi servizi voltage-meter e ftv-meater
#
# Al primo passaggio:
#   1. controlla codice, ambiente Python e porta 9000
#   2. ferma i vecchi servizi voltage-meter e ftv-meater
#   3. copia i loro dati aggiornati in data/ e telegram.env (migrate_data.py)
#   4. disabilita i vecchi servizi (le unità restano come *.service.disabled, le vecchie cartelle intatte)
#   5. installa e avvia my-home-server
#   6. verifica che risponda e che le letture arrivino; se non parte, rimette in funzione i vecchi servizi
# Le volte successive (aggiornamento del codice) riavvia il servizio e lo verifica, senza toccare i dati.
set -e
[ "$(id -u)" = 0 ] || { echo "Lancia con sudo: sudo $0 $*"; exit 1; }

DIR="$(cd "$(dirname "$0")" && pwd)"
USR="$(stat -c %U "$DIR")"   # il servizio gira col proprietario della cartella, non con chi lancia sudo
PY="$DIR/.venv/bin/python"
UNIT=my-home-server
PORT=9000
OLD_UNITS="voltage-meter ftv-meater"
SYSD=/etc/systemd/system

say()  { printf '\n==> %s\n' "$*"; }
info() { printf '    %s\n' "$*"; }
as_user() { (cd "$DIR" && sudo -u "$USR" "$@"); }

start_old() {
  for s in $OLD_UNITS; do
    [ -f "$SYSD/$s.service.disabled" ] && mv "$SYSD/$s.service.disabled" "$SYSD/$s.service"
  done
  systemctl daemon-reload
  for s in $OLD_UNITS; do
    [ -f "$SYSD/$s.service" ] && systemctl enable --now "$s.service" >/dev/null 2>&1 && info "$s riattivato"
  done
  return 0
}

rollback() {
  say "Ritorno ai vecchi servizi"
  systemctl disable --now "$UNIT.service" >/dev/null 2>&1 || true
  start_old
  info "I dati raccolti da $UNIT nel frattempo restano in $DIR/data"
}

# Verifica: il servizio risponde e i worker sono vivi (/api/health, pubblico), le letture sono recenti
# (lette direttamente dai DB: le altre API richiedono il login).
# Esce con 1 solo se il servizio non risponde o un worker è fermo; dati vecchi = solo avviso.
check() {
  as_user "$PY" - "$PORT" <<'EOF'
import json, sqlite3, sys, time, urllib.request
import common
port = sys.argv[1]

def last(db, cols):
    c = sqlite3.connect(f"file:{common.data_path(db)}?mode=ro", uri=True, timeout=10)
    try:
        return c.execute(f"SELECT ts, {cols} FROM samples ORDER BY ts DESC LIMIT 1").fetchone() or (0, None)
    finally:
        c.close()

deadline, err = time.time() + 60, "nessuna risposta"
while time.time() < deadline:
    try:
        if not json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=3))["ok"]:
            err = "uno o più worker fermi"
            time.sleep(2); continue
        v, f = last("voltage/voltage.db", "voltage"), last("ftv/ftv.db", "pac")
        av, af = time.time() - v[0], time.time() - f[0]
        if (av > 15 or af > 120) and time.time() < deadline - 30:
            time.sleep(2); continue          # attende le prime letture
        print("    servizio attivo, tutti i worker in funzione")
        print(f"    tensione: {v[1]} V, letta {av:.0f} s fa" + ("  <-- ATTENZIONE: Shelly non risponde?" if av > 15 else ""))
        print(f"    fotovoltaico: {f[1]} W, letto {af:.0f} s fa" + ("  <-- ATTENZIONE: inverter non risponde?" if af > 120 else ""))
        sys.exit(0)
    except Exception as e:
        err = str(e)
    time.sleep(2)
print("    verifica fallita:", err)
sys.exit(1)
EOF
}

if [ "$1" = "--rollback" ]; then
  rollback
  exit 0
fi

# ---------- 1. controlli ----------
say "Controlli preliminari"
[ -x "$PY" ] || { sudo -u "$USR" python3 -m venv --without-pip "$DIR/.venv"; info "creato .venv"; }
as_user "$PY" -c "import main" || { echo "Il codice non si carica: nessuna modifica fatta"; exit 1; }
info "codice ok ($("$PY" --version))"
if ! systemctl is-active --quiet "$UNIT.service" && ss -ltn "sport = :$PORT" | grep -q LISTEN; then
  echo "La porta $PORT è già occupata da un altro programma: nessuna modifica fatta"
  ss -ltnp "sport = :$PORT"
  exit 1
fi
info "porta $PORT disponibile"

OLD=""
for s in $OLD_UNITS; do
  [ -f "$SYSD/$s.service" ] && OLD="$OLD $s"
done

# ---------- 2-4. passaggio dai vecchi servizi ----------
if [ -n "$OLD" ]; then
  say "Fermo i vecchi servizi:$OLD"
  systemctl stop $OLD
  say "Copio dati e telegram.env in $DIR"
  if ! as_user "$PY" migrate_data.py --force --with-telegram; then
    echo "Copia dei dati fallita: riavvio i vecchi servizi, nessun'altra modifica fatta"
    systemctl start $OLD
    exit 1
  fi
  say "Disabilito i vecchi servizi"
  systemctl disable $OLD >/dev/null 2>&1
  for s in $OLD; do mv "$SYSD/$s.service" "$SYSD/$s.service.disabled"; done
  info "unità conservate come $SYSD/<nome>.service.disabled"
else
  say "Vecchi servizi già sostituiti: aggiorno solo $UNIT (dati invariati)"
fi

if [ -f "$DIR/telegram.env" ]; then
  chown "$USR" "$DIR/telegram.env" && chmod 600 "$DIR/telegram.env"
  info "telegram.env presente (notifiche attive)"
else
  info "telegram.env assente: notifiche Telegram disattivate (vedi telegram.env.example)"
fi

# ---------- 5. installazione e avvio ----------
say "Installo e avvio $UNIT"
sed -e "s|@USER@|$USR|g" -e "s|@DIR@|$DIR|g" "$DIR/systemd/$UNIT.service" > "$SYSD/$UNIT.service"
systemctl daemon-reload
systemctl enable "$UNIT.service" >/dev/null 2>&1
systemctl restart "$UNIT.service"

# ---------- 6. verifica ----------
say "Verifica"
if check; then
  IP="$(hostname -I 2>/dev/null | cut -d' ' -f1)"
  say "Fatto. Interfaccia: http://${IP:-localhost}:$PORT/   API: http://${IP:-localhost}:$PORT/api"
  if ! as_user "$PY" -c "import auth, sys; sys.exit(0 if auth.has_users() else 1)"; then
    info "ATTENZIONE: nessun utente, l'interfaccia non è accessibile. Crealo con:"
    info "  cd $DIR && sudo -u $USR .venv/bin/python auth.py user add NOME"
  fi
  info "log:            journalctl -u $UNIT -f"
  info "tornare indietro: sudo $0 --rollback"
else
  journalctl -u "$UNIT" -n 30 --no-pager || true
  [ -n "$OLD" ] && rollback
  exit 1
fi
