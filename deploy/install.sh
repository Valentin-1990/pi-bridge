#!/usr/bin/env bash
# Встановлення pi-bridge на Raspberry Pi (Raspberry Pi OS Bookworm/Trixie, 64-bit) або інший Linux з apt і systemd.
# Запуск:  sudo ./deploy/install.sh
#          sudo PORT=8095 ./deploy/install.sh   # інший порт веб-інтерфейсу (за замовчуванням 8090)
set -euo pipefail
PORT="${PORT:-8090}"
[ "$(id -u)" -eq 0 ] || { echo "Запустіть через sudo"; exit 1; }
SRC="$(cd "$(dirname "$0")/.." && pwd)"
# Порт веб-інтерфейсу не повинен бути зайнятий іншою програмою (наш pi-bridge при перевстановленні — можна)
if ss -ltn "sport = :${PORT}" | grep -q LISTEN && ! systemctl is-active -q pi-bridge; then
  echo "Порт ${PORT} уже зайнятий іншою програмою:"; ss -ltnp "sport = :${PORT}" | tail -n +2
  echo "Запустіть з іншим портом, наприклад: sudo PORT=8095 ./deploy/install.sh"; exit 1
fi
case "$(uname -m)" in   # архітектура для завантаження MediaMTX (Pi, інші ARM-плати, x86 міні-ПК)
  aarch64) MTX_ARCH=arm64 ;;
  x86_64)  MTX_ARCH=amd64 ;;
  armv6l)  MTX_ARCH=armv6 ;;
  *)       MTX_ARCH=armv7 ;;
esac

echo "== Пакети"
apt-get update
apt-get install -y python3-venv python3-dev git meson ninja-build pkg-config gcc g++ \
                   ffmpeg curl jq alsa-utils bluez

echo "== mavlink-router"
if ! command -v mavlink-routerd >/dev/null; then
  tmp=$(mktemp -d)
  git clone --depth 1 --recurse-submodules --shallow-submodules https://github.com/mavlink-router/mavlink-router "$tmp/mr"
  # Zero 2 W (512 МБ): кілька паралельних компіляторів не вміщаються в пам'ять — збираємо в 1 потік
  # і на час збірки додаємо тимчасовий swap, якщо пам'яті разом зі swap менше ~1.5 ГБ
  mem_mb=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
  swap_mb=$(awk '/SwapTotal/ {print int($2/1024)}' /proc/meminfo)
  jobs=$(nproc); [ "$mem_mb" -lt 1500 ] && jobs=1
  tmpswap=""
  if [ $((mem_mb + swap_mb)) -lt 1500 ]; then
    tmpswap=/var/tmp/pibridge-build.swap
    echo "Мало пам'яті (${mem_mb} МБ + swap ${swap_mb} МБ): тимчасовий swap 1 ГБ на час збірки"
    fallocate -l 1G "$tmpswap" 2>/dev/null || dd if=/dev/zero of="$tmpswap" bs=1M count=1024 status=none
    chmod 600 "$tmpswap" && mkswap -q "$tmpswap" && swapon "$tmpswap" || { rm -f "$tmpswap"; tmpswap=""; }
  fi
  echo "Збірка mavlink-router у ${jobs} потік(и) — на слабких платах це 10–25 хвилин"
  rc=0
  (cd "$tmp/mr" && meson setup build . -Dsystemdsystemunitdir=/etc/systemd/system && ninja -j "$jobs" -C build && ninja -C build install) || rc=$?
  [ -n "$tmpswap" ] && { swapoff "$tmpswap"; rm -f "$tmpswap"; }
  rm -rf "$tmp"
  [ "$rc" -eq 0 ] || { echo "Збірка mavlink-router не вдалася"; exit 1; }
fi

echo "== MediaMTX"
if ! command -v mediamtx >/dev/null; then
  tag=$(curl -fsSL https://api.github.com/repos/bluenviron/mediamtx/releases/latest | jq -r .tag_name)
  curl -fsSL "https://github.com/bluenviron/mediamtx/releases/download/${tag}/mediamtx_${tag}_linux_${MTX_ARCH}.tar.gz" \
    | tar -xz -C /usr/local/bin mediamtx
fi
install -m 644 "$SRC/deploy/mediamtx.service" /etc/systemd/system/mediamtx.service

echo "== Tailscale"
if ! command -v tailscale >/dev/null; then
  curl -fsSL https://tailscale.com/install.sh | sh
fi
systemctl enable --now tailscaled

echo "== UART до політного контролера (вимикаємо консоль на serial, вмикаємо порт)"
if command -v raspi-config >/dev/null; then
  raspi-config nonint do_serial_cons 1 || true
  raspi-config nonint do_serial_hw 0 || true
fi
CFG=/boot/firmware/config.txt; [ -f "$CFG" ] || CFG=/boot/config.txt
# Додаткові UART для другого/третього політника (Pi 4): розкоментуйте потрібні в $CFG
#   dtoverlay=uart2  -> /dev/ttyAMA1  (GPIO0/1)
#   dtoverlay=uart3  -> /dev/ttyAMA2  (GPIO4/5)
#   dtoverlay=uart4  -> /dev/ttyAMA3  (GPIO8/9)
#   dtoverlay=uart5  -> /dev/ttyAMA4  (GPIO12/13)
# Bluetooth (для BMS) переносимо на mini-UART: повноцінний UART /dev/serial0 лишається політнику (стабільно на 921600)
"$SRC/deploy/bt-uart.sh"

echo "== pi-bridge"
mkdir -p /opt/pi-bridge /etc/pi-bridge /etc/mavlink-router /etc/mediamtx
cp -r "$SRC/app" "$SRC/static" "$SRC/requirements.txt" /opt/pi-bridge/
python3 -m venv /opt/pi-bridge/venv
/opt/pi-bridge/venv/bin/pip install -q -r /opt/pi-bridge/requirements.txt
sed "s/__PORT__/${PORT}/" "$SRC/deploy/pi-bridge.service" > /etc/systemd/system/pi-bridge.service

# Початкові конфіги зі стандартних налаштувань
(cd /opt/pi-bridge && venv/bin/python - <<'PY'
from app import config, generators
from app.config import atomic_write
from pathlib import Path
s = config.load(); config.save(s)
atomic_write(Path("/etc/mavlink-router/main.conf"), generators.mavlink_router_conf(s))
atomic_write(Path("/etc/mediamtx/mediamtx.yml"), generators.mediamtx_conf(s))
PY
)

echo "== Пароль адміністратора веб-інтерфейсу"
if (cd /opt/pi-bridge && venv/bin/python -c "from app import config; exit(0 if config.load().password_hash else 1)"); then
  echo "Пароль уже задано — залишаю"
else
  (cd /opt/pi-bridge && venv/bin/python -m app.setpass) || echo "Пропущено: діятиме пароль 'admin', змініть його у веб-інтерфейсі"
fi

systemctl daemon-reload
systemctl enable --now mavlink-router mediamtx pi-bridge

# Чи не зайняті порти відеосервера іншою програмою (наприклад, іншим RTSP-сервером)
(cd /opt/pi-bridge && venv/bin/python -m app.portcheck) || true
IP=$(hostname -I | awk '{print $1}')
echo
echo "Готово. Веб-інтерфейс: http://${IP}:${PORT}"
echo "Далі: вкладка Tailscale — вхід у мережу; вкладка MAVLink — «Шукати політники»."
echo "Перезавантажте Pi, щоб застосувати налаштування UART: sudo reboot"
