#!/bin/sh
# Installa my-home-server come servizio di sistema. Uso: sudo ./install-system.sh
# Al primo avvio sostituisce i vecchi servizi voltage-meter e ftv-meater:
# li ferma, copia i loro dati aggiornati in data/ e li disabilita (le vecchie cartelle restano come backup).
set -e
[ "$(id -u)" = 0 ] || { echo "Lancia con sudo"; exit 1; }
DIR="$(cd "$(dirname "$0")" && pwd)"
# Il servizio gira con il proprietario della cartella (che possiede anche data/), non con chi lancia sudo
USR="$(stat -c %U "$DIR")"
[ -x "$DIR/.venv/bin/python" ] || sudo -u "$USR" python3 -m venv --without-pip "$DIR/.venv"

OLD=""
for s in voltage-meter ftv-meater; do
  [ -f "/etc/systemd/system/$s.service" ] && OLD="$OLD $s"
done
if [ -n "$OLD" ]; then
  echo "Fermo i vecchi servizi:$OLD"
  systemctl stop $OLD
  echo "Copio i dati aggiornati in $DIR/data"
  (cd "$DIR" && sudo -u "$USR" .venv/bin/python migrate_data.py --force --with-telegram)
  systemctl disable $OLD
  for s in $OLD; do mv "/etc/systemd/system/$s.service" "/etc/systemd/system/$s.service.disabled"; done
fi

sed -e "s|@USER@|$USR|g" -e "s|@DIR@|$DIR|g" "$DIR/systemd/my-home-server.service" \
  > /etc/systemd/system/my-home-server.service
systemctl daemon-reload
systemctl enable my-home-server.service
systemctl restart my-home-server.service
sleep 3
systemctl --no-pager status my-home-server.service | head -15
