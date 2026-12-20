# Pi Bridge — бортовий міст MAVLink + відео + Tailscale з веб-інтерфейсом

Raspberry Pi 4 на платформі з'єднує один або кілька політних контролерів (UART / USB) і камери
з наземною станцією (НС) через Tailscale. Налаштування робляться з браузера.

```
 Політник 1 ──UART/USB──┐                           ┌── QGroundControl / Mission Planner (UDP 14550)
 Політник 2 ──UART/USB──┤   Raspberry Pi 4          │
 CSI / USB / IP-камери ─┤   mavlink-router ═ Tailscale ═ НС ── відео RTSP :8554 / WebRTC :8889 / SRT :8890
                        │   MediaMTX                │
                        │   pi-bridge (веб :8080) ──┘── браузер: налаштування і стан
```

| Компонент | Що робить |
|---|---|
| **mavlink-router** | Маршрутизує MAVLink між усіма політниками і НС (UDP), TCP 5760, локальний вихід для веб-інтерфейсу |
| **MediaMTX** | Відеосервер: CSI-камера (апаратний H.264), USB-камера через ffmpeg, проксі IP-камер |
| **Tailscale** | Мережа між Pi і НС через інтернет (LTE, NAT), без білої IP і без власного VPN-сервера |
| **pi-bridge** (цей код) | Веб-інтерфейс: автопошук політників, стан, налаштування, журнали |

## Встановлення на Pi

Raspberry Pi OS Bookworm 64-bit:

```bash
git clone <цей репозиторій> pi-bridge && cd pi-bridge
sudo ./deploy/install.sh     # спитає пароль для веб-інтерфейсу
sudo reboot                  # застосувати налаштування UART
```

Далі в браузері `http://<IP Pi>:8080`:
1. **Tailscale** → увійти (auth key або посилання для входу через браузер).
2. **MAVLink** → «Шукати політники» → «Додати» біля знайдених → «Зберегти».
3. На НС у QGroundControl: *Application Settings → Comm Links → Add → UDP*, сервер `<Tailscale-IP Pi>:14550`.

## Автопошук політників

Сканер перевіряє:
- USB: `/dev/serial/by-id/*`, `/dev/ttyACM*`, `/dev/ttyUSB*`. У конфіг зберігається стабільне ім'я з `by-id`,
  тож після перепідключення політник не «переплутається», навіть коли їх кілька.
- UART Pi: `/dev/serial0`, `/dev/ttyAMA*`, `/dev/ttyS0`, на швидкостях 921600, 115200, 57600, 460800, 230400, 1500000, 500000, 2000000.

Для кожного порту показує, що знайшов: автопілот, тип апарата, версію прошивки, SYSID, швидкість.
Поки HEARTBEAT не знайдено, сканер у порт нічого не пише, а порти, які тримають інші програми
(модем, GPS-демон), пропускає. На час пошуку mavlink-router зупиняється (5–15 с).

**Кілька політників на одній платформі:** у кожного має бути свій SYSID
(`SYSID_THISMAV` в ArduPilot, `MAV_SYS_ID` у PX4). Інакше НС не зможе їх розрізнити, і інтерфейс про це попередить.

Додаткові UART на Pi 4 (додайте в `/boot/firmware/config.txt`):

| Оверлей | Пристрій | Піни (TX/RX) |
|---|---|---|
| (основний) | `/dev/serial0` | GPIO14/15 |
| `dtoverlay=uart2` | `/dev/ttyAMA1` | GPIO0/1 |
| `dtoverlay=uart3` | `/dev/ttyAMA2` | GPIO4/5 |
| `dtoverlay=uart4` | `/dev/ttyAMA3` | GPIO8/9 |
| `dtoverlay=uart5` | `/dev/ttyAMA4` | GPIO12/13 |

На ArduPilot для порту, з'єднаного з Pi: `SERIALx_PROTOCOL=2`, `SERIALx_BAUD=921`.

## Tailscale

- Pi і НС входять в одну мережу Tailscale (tailnet), і кожен отримує постійну IP 100.x.y.z.
- Для борту зручніше **auth key**: *admin console → Settings → Keys → Generate auth key*
  (Reusable, бажано з тегом, наприклад `tag:drone`, і з вимкненим key expiry для цього вузла).
- У вкладці Tailscale видно, як Pi з'єднаний з кожним пристроєм: **пряме** з'єднання чи **через DERP**
  (ретранслятор). Через DERP затримка вища, а відео може гальмувати. Зазвичай причина в CGNAT
  мобільного оператора. Кнопка «Ping» показує реальну затримку і шлях.
- Tailscale SSH (увімкнено за замовчуванням) дає консоль Pi без відкритого порту 22.

## Безпека

- Веб-інтерфейс захищено паролем (PBKDF2), сесійні cookie, захист від CSRF; усі поля перевіряються.
- **Рекомендовано** відкривати веб-інтерфейс і відео лише в Tailscale: у `/etc/systemd/system/pi-bridge.service`
  замініть `--host 0.0.0.0` на Tailscale-IP Pi або закрийте порти на інших інтерфейсах.
  Можна також обмежити доступ ACL-правилами Tailscale (лише пристрої НС → `tag:drone`).
- Служба працює від root, бо пише в `/etc` і перезапускає служби.
- Пароль можна скинути з консолі: `cd /opt/pi-bridge && sudo venv/bin/python -m app.setpass`.

## Розробка без Pi

```bash
pip install -r requirements.txt
PIBRIDGE_DRY_RUN=1 uvicorn app.main:app --port 8080   # конфіги пишуться в ./dry-run, systemctl не викликається
```
Пароль за замовчуванням `admin`. Tailscale у цьому режимі показує тестові дані.
Телеметрію можна імітувати, надсилаючи MAVLink на UDP `127.0.0.1:14555`,
а для перевірки сканера додати порти через `PIBRIDGE_EXTRA_PORTS=/dev/pts/3:/dev/pts/4`.

## Структура

```
app/main.py        REST API (FastAPI)
app/models.py      схеми налаштувань і валідація
app/scanner.py     автопошук політників на USB/UART
app/tailscale.py   стан і керування Tailscale
app/generators.py  генерація main.conf (mavlink-router) і mediamtx.yml
app/services.py    systemd, журнали, стан Pi
app/telemetry.py   телеметрія з кількох апаратів для сторінки стану
static/            веб-інтерфейс (без збирання)
deploy/            install.sh і systemd-юніти
```
