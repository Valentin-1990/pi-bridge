# Pi Bridge — бортовий міст MAVLink + відео + VPN з веб-інтерфейсом

Raspberry Pi 4 на платформі з'єднує політний контролер (MAVLink по UART) і камери
з наземною станцією (НС) через WireGuard VPN. Налаштування робляться з браузера.

```
 Політний контролер ──UART──┐                         ┌── QGroundControl / Mission Planner (UDP 14550)
                            │   Raspberry Pi 4        │
 CSI / USB / IP-камери ─────┤  mavlink-router  ══ VPN ══ НС ── відео RTSP :8554 / WebRTC :8889 / SRT :8890
                            │  MediaMTX               │
                            │  pi-bridge (веб :8080) ─┘── браузер: налаштування і стан
```

| Компонент | Що робить |
|---|---|
| **mavlink-router** | Маршрутизує MAVLink: UART ↔ НС (UDP), TCP 5760, локальний вихід для веб-інтерфейсу |
| **MediaMTX** | Відеосервер: CSI-камера (апаратний H.264), USB-камера через ffmpeg, проксі IP-камер |
| **WireGuard** | VPN-тунель Pi ↔ сервер/НС; працює за NAT мобільного оператора |
| **pi-bridge** (цей код) | Веб-інтерфейс: стан, налаштування, журнали, перезапуск служб |

## Встановлення на Pi

Raspberry Pi OS Bookworm 64-bit:

```bash
git clone <цей репозиторій> pi-bridge && cd pi-bridge
sudo ./deploy/install.sh     # спитає пароль для веб-інтерфейсу
sudo reboot                  # застосувати налаштування UART
```

Підключення до ПК: TX/RX/GND політного контролера → GPIO14/15/GND Pi (`/dev/serial0`).
На ArduPilot для цього порту: `SERIALx_PROTOCOL=2`, `SERIALx_BAUD=921`.

Після встановлення відкрийте `http://<IP Pi>:8080`.

## Налаштування VPN (типова схема)

Pi зазвичай за LTE-модемом без білої IP, тому потрібен сервер-«точка зустрічі» з білою IP
(VPS або роутер НС). Pi і НС підключаються до нього як клієнти.

1. Вкладка **VPN** → «Згенерувати ключ» → скопіюйте публічний ключ Pi.
2. На сервері в `wg0.conf` додайте Pi як peer:
   ```ini
   [Peer]
   PublicKey = <публічний ключ Pi>
   AllowedIPs = 10.8.0.2/32
   ```
3. У веб-інтерфейсі вкажіть публічний ключ сервера, `Endpoint` (`host:51820`), увімкніть VPN і збережіть.
4. На вкладці **MAVLink** адреса НС — її IP у VPN (напр. `10.8.0.1`, порт 14550).

## Безпека

- Веб-інтерфейс захищено паролем (PBKDF2), сесійні cookie, захист від CSRF.
- **Рекомендовано** відкривати порти 8080/8554/8889 лише в VPN: у `/etc/systemd/system/pi-bridge.service`
  замініть `--host 0.0.0.0` на IP Pi у VPN або закрийте ці порти на інших інтерфейсах (nftables).
- Служба працює від root, бо пише в `/etc` і перезапускає служби.
- Пароль можна скинути з консолі: `cd /opt/pi-bridge && sudo venv/bin/python -m app.setpass`.

## Розробка без Pi

```bash
pip install -r requirements.txt
PIBRIDGE_DRY_RUN=1 uvicorn app.main:app --port 8080   # конфіги пишуться в ./dry-run, systemctl не викликається
```
Пароль за замовчуванням `admin`. Телеметрію можна імітувати, надсилаючи MAVLink на UDP `127.0.0.1:14555`
(або запустити ArduPilot SITL з `--out udp:127.0.0.1:14555`).

## Структура

```
app/main.py        REST API (FastAPI)
app/models.py      схеми налаштувань і валідація
app/generators.py  генерація main.conf / mediamtx.yml / wg0.conf
app/services.py    systemd, журнали, стан WireGuard і Pi
app/telemetry.py   читання MAVLink для сторінки стану
static/            веб-інтерфейс (без збирання)
deploy/            install.sh і systemd-юніти
```
