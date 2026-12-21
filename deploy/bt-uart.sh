#!/usr/bin/env bash
# Bluetooth + UART політника одночасно: Bluetooth переноситься на mini-UART (dtoverlay=miniuart-bt),
# а повноцінний UART (PL011) на GPIO 14/15 = /dev/serial0 лишається політнику.
# Викликається з install.sh і update.sh; повторний запуск нічого не змінює.
#   PIBRIDGE_BT=off ./deploy/bt-uart.sh   — не чіпати config.txt (наприклад, якщо Bluetooth свідомо вимкнено)
set -uo pipefail
CFG=/boot/firmware/config.txt; [ -f "$CFG" ] || CFG=/boot/config.txt
BEGIN="# >>> pi-bridge: Bluetooth на mini-UART, /dev/serial0 (GPIO 14/15) — для політника"
END="# <<< pi-bridge"
changed=0

if [ "${PIBRIDGE_BT:-}" = "off" ]; then
  echo "Bluetooth: PIBRIDGE_BT=off — config.txt не змінюю"
elif [ ! -f "$CFG" ]; then
  echo "Bluetooth: config.txt не знайдено — це не Raspberry Pi OS? Пропускаю"
elif ! grep -qF "$BEGIN" "$CFG"; then
  cp "$CFG" "$CFG.pibridge.bak"
  # старі налаштування Bluetooth (у т.ч. disable-bt від попередніх версій pi-bridge) — коментуємо
  sed -i -E 's/^[[:space:]]*(dtoverlay=(pi3-)?(disable|miniuart)-bt.*)$/#pi-bridge# \1/' "$CFG"
  # частота ядра фіксується, бо від неї тактується mini-UART (інакше Bluetooth збоїть)
  cat >> "$CFG" <<CONF

$BEGIN
[pi4]
dtoverlay=miniuart-bt
core_freq_min=500
[pi3]
dtoverlay=miniuart-bt
core_freq=250
[pi02]
dtoverlay=miniuart-bt
core_freq=250
[all]
enable_uart=1
$END
CONF
  changed=1
  echo "Bluetooth: увімкнено на mini-UART ($CFG, копія — $CFG.pibridge.bak)"
fi

systemctl list-unit-files hciuart.service >/dev/null 2>&1 && systemctl enable hciuart >/dev/null 2>&1 || true
systemctl enable bluetooth >/dev/null 2>&1 || true

booted=$(date -d "$(uptime -s)" +%s 2>/dev/null || echo 0)
pending=0; [ "$changed" = 1 ] || { [ -f "$CFG" ] && [ "$(stat -c %Y "$CFG")" -gt "$booted" ]; } && pending=1
if ls /sys/class/bluetooth/hci* >/dev/null 2>&1; then
  systemctl start bluetooth 2>/dev/null || true
  echo "Bluetooth: адаптер працює ($(ls /sys/class/bluetooth | tr '\n' ' '))"
  [ "$pending" = 1 ] && echo "Bluetooth: перезавантажте Pi, щоб застосувати нові налаштування UART: sudo reboot"
elif [ "$pending" = 1 ]; then
  echo "Bluetooth: запрацює після перезавантаження: sudo reboot"
else
  echo "Bluetooth: адаптер не знайдено. Якщо плата без Bluetooth — підключіть USB-Bluetooth-адаптер (потрібен для BMS)"
fi
exit 0
