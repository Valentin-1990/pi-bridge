#!/usr/bin/env bash
# Оновлення pi-bridge до останньої версії з GitHub.
# Запуск з папки репозиторію:  sudo ./deploy/update.sh
#   sudo PORT=8095 ./deploy/update.sh   — заодно змінити порт веб-інтерфейсу
# Налаштування, пароль, політники, камери й мережа зберігаються.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Запустіть через sudo"; exit 1; }
SRC="$(cd "$(dirname "$0")/.." && pwd)"
UNIT=/etc/systemd/system/pi-bridge.service

if [ ! -d /opt/pi-bridge/venv ]; then
  echo "pi-bridge ще не встановлено. Спершу: sudo ./deploy/install.sh"; exit 1
fi

echo "== Завантаження нової версії"
if [ -d "$SRC/.git" ]; then
  OWNER="$(stat -c %U "$SRC")"   # git від імені власника папки, а не root
  OLD="$(sudo -u "$OWNER" git -C "$SRC" rev-parse --short HEAD)"
  sudo -u "$OWNER" git -C "$SRC" pull --ff-only
  NEW="$(sudo -u "$OWNER" git -C "$SRC" rev-parse --short HEAD)"
  if [ "$OLD" = "$NEW" ]; then echo "Уже остання версія ($NEW), оновлюю файли все одно"; else
    echo "Версія $OLD → $NEW:"; sudo -u "$OWNER" git -C "$SRC" log --oneline "$OLD..$NEW"; fi
else
  echo "Папка не є git-репозиторієм — встановлюю файли як є"
fi

echo "== Порт веб-інтерфейсу"
CUR_PORT="$(grep -oE -- '--port [0-9]+' "$UNIT" 2>/dev/null | awk '{print $2}' || true)"
# 8080 був у перших версіях і часто зайнятий іншими програмами — переходимо на 8090
[ "${CUR_PORT:-}" = "8080" ] && CUR_PORT=8090
PORT="${PORT:-${CUR_PORT:-8090}}"
if [ "${CUR_PORT:-}" != "$PORT" ] && ss -ltn "sport = :${PORT}" | grep -q LISTEN; then
  echo "Порт ${PORT} зайнятий:"; ss -ltnp "sport = :${PORT}" | tail -n +2
  echo "Вкажіть інший: sudo PORT=8095 ./deploy/update.sh"; exit 1
fi
echo "Порт: ${PORT}"

echo "== Нові залежності"
command -v amixer >/dev/null || { apt-get update && apt-get install -y alsa-utils; }   # гучність USB-карти
command -v bluetoothctl >/dev/null || { apt-get update && apt-get install -y bluez; }  # BMS по Bluetooth

echo "== Bluetooth і UART"
"$SRC/deploy/bt-uart.sh"
if ! command -v tailscale >/dev/null; then
  curl -fsSL https://tailscale.com/install.sh | sh
  systemctl enable --now tailscaled
fi

echo "== Файли програми"
systemctl stop pi-bridge || true
rm -rf /opt/pi-bridge/app /opt/pi-bridge/static
cp -r "$SRC/app" "$SRC/static" "$SRC/requirements.txt" /opt/pi-bridge/
/opt/pi-bridge/venv/bin/pip install -q --upgrade -r /opt/pi-bridge/requirements.txt

echo "== Служби"
sed "s/__PORT__/${PORT}/" "$SRC/deploy/pi-bridge.service" > "$UNIT"
install -m 644 "$SRC/deploy/mediamtx.service" /etc/systemd/system/

# Попередня версія мала режим маршрутизатора (DHCP-сервер + NAT). Тепер замість нього — LAN-аліаси.
for u in pi-bridge-dnsmasq pi-bridge-router; do
  if [ -f "/etc/systemd/system/$u.service" ]; then
    systemctl disable --now "$u" 2>/dev/null || true
    rm -f "/etc/systemd/system/$u.service"
    echo "Вимкнено службу старого режиму маршрутизатора: $u"
  fi
done
command -v nft >/dev/null && nft delete table inet pibridge 2>/dev/null && echo "Прибрано правила NAT старого маршрутизатора" || true
rm -f /etc/pi-bridge/router.nft /etc/pi-bridge/dnsmasq.conf
if nmcli -t -f NAME connection show 2>/dev/null | grep -qx pibridge-lan; then
  echo
  echo "УВАГА: є мережевий профіль 'pibridge-lan' від старого режиму маршрутизатора."
  echo "Він тримає на порту статичну адресу без DHCP. Якщо він не потрібен, видаліть його"
  echo "(порт знову отримає адресу від роутера):  sudo nmcli connection delete pibridge-lan"
  echo "Робіть це не через той самий порт — зв'язок на ньому на мить зникне."
fi
systemctl daemon-reload
systemctl enable -q pi-bridge
systemctl start pi-bridge

if systemctl is-active -q wg-quick@wg0 2>/dev/null; then
  echo
  echo "УВАГА: працює старий WireGuard (wg-quick@wg0), який використовували попередні версії."
  echo "Коли Tailscale буде налаштовано і перевірено, вимкніть його: sudo systemctl disable --now wg-quick@wg0"
fi

# Чи не зайняті порти відеосервера іншою програмою (наприклад, іншим RTSP-сервером)
(cd /opt/pi-bridge && venv/bin/python -m app.portcheck) || true
sleep 3
IP=$(hostname -I | awk '{print $1}')
if systemctl is-active -q pi-bridge; then
  echo; echo "Готово. Веб-інтерфейс: http://${IP}:${PORT}"
else
  echo; echo "pi-bridge не запустився. Журнал:"; journalctl -u pi-bridge -n 30 --no-pager; exit 1
fi
