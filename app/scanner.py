"""Автопошук політних контролерів на USB- і UART-портах.

Кожен порт перевіряється в окремому потоці: відкриваємо його на різних
швидкостях і чекаємо HEARTBEAT. Поки не знайдено HEARTBEAT, у порт нічого
не пишемо, тож сторонні пристрої (модеми, GPS, консоль) не постраждають.
"""
import glob
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

os.environ.setdefault("MAVLINK20", "1")
from pymavlink import mavutil  # noqa: E402

# Найчастіші швидкості спершу. Для USB (CDC ACM) швидкість не має значення.
UART_BAUDS = [921600, 115200, 57600, 460800, 230400, 1500000, 500000, 2000000]
USB_TIMEOUT = 3.0
UART_TIMEOUT = 1.6

AUTOPILOTS = {3: "ArduPilot", 12: "PX4", 0: "Generic", 8: "—"}


def _is_usb(real: str) -> bool:
    return "ttyACM" in real or "ttyUSB" in real


def candidate_ports() -> list[dict]:
    """Список портів без дублікатів. Для USB беремо стабільне ім'я з /dev/serial/by-id,
    бо /dev/ttyACM0/1 можуть помінятися місцями після перепідключення."""
    found: dict[str, dict] = {}

    def add(path: str, kind: str, title: str = ""):
        try:
            real = os.path.realpath(path)
        except OSError:
            return
        if not os.path.exists(real) or real in found:
            return
        found[real] = {"device": path, "real": real, "kind": kind, "title": title}

    for p in sorted(glob.glob("/dev/serial/by-id/*")):
        name = os.path.basename(p)
        title = name.removeprefix("usb-").rsplit("-if", 1)[0].rsplit("_", 1)[0].replace("_", " ")
        add(p, "usb", title)
    for p in sorted(glob.glob("/dev/ttyACM*") + glob.glob("/dev/ttyUSB*")):
        add(p, "usb")
    # UART Raspberry Pi: serial0 = основний; ttyAMA1..4 = додаткові (dtoverlay=uart2..5)
    for p in ["/dev/serial0", "/dev/serial1"] + sorted(glob.glob("/dev/ttyAMA*")) + ["/dev/ttyS0"]:
        add(p, "uart", {"/dev/serial0": "основний UART (GPIO14/15)"}.get(p, ""))
    for p in filter(None, os.environ.get("PIBRIDGE_EXTRA_PORTS", "").split(":")):
        add(p, "uart", "тестовий")
    return list(found.values())


def ports_in_use() -> dict[str, str]:
    """Які порти тримають відкритими інші процеси: {справжній шлях: назва процесу}."""
    busy: dict[str, str] = {}
    me = os.getpid()
    for pid in filter(str.isdigit, os.listdir("/proc")):
        if int(pid) == me:
            continue
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(f"/proc/{pid}/fd/{fd}")
            except OSError:
                continue
            if target.startswith("/dev/tty") or target.startswith("/dev/pts/"):
                try:
                    with open(f"/proc/{pid}/comm") as f:
                        busy.setdefault(target, f.read().strip())
                except OSError:
                    busy.setdefault(target, "?")
    return busy


def _fw_version(v: int) -> str:
    major, minor, patch, typ = (v >> 24) & 0xFF, (v >> 16) & 0xFF, (v >> 8) & 0xFF, v & 0xFF
    tag = {0: "-dev", 64: "-alpha", 128: "-beta", 192: "-rc"}.get(typ, "")
    return f"{major}.{minor}.{patch}{tag}"


def _probe_baud(device: str, baud: int, timeout: float) -> dict | None:
    """Повертає опис політника або dict з raw_bytes, якщо дані є, але не MAVLink."""
    try:
        conn = mavutil.mavlink_connection(device, baud=baud, source_system=255,
                                          source_component=191, autoreconnect=False)
    except Exception as e:  # порт зайнятий, немає прав тощо
        return {"error": str(e)}
    try:
        end = time.time() + timeout
        hb = None
        while time.time() < end and hb is None:
            m = conn.recv_match(type="HEARTBEAT", blocking=True, timeout=0.3)
            if m is None:
                continue
            # пропускаємо НС, камери, гімбали — шукаємо саме автопілот
            if m.autopilot == mavutil.mavlink.MAV_AUTOPILOT_INVALID or m.type == mavutil.mavlink.MAV_TYPE_GCS:
                continue
            hb = m
        if hb is None:
            return {"raw_bytes": conn.mav.total_bytes_received,
                    "errors": conn.mav.total_receive_errors}
        info = {
            "baud": baud,
            "sysid": hb.get_srcSystem(),
            "compid": hb.get_srcComponent(),
            "autopilot": AUTOPILOTS.get(hb.autopilot, str(hb.autopilot)),
            "vehicle_type": mavutil.mavlink.enums["MAV_TYPE"][hb.type].name.replace("MAV_TYPE_", ""),
            "mavlink2": hb.get_msgbuf()[:1] == b"\xfd",
        }
        # Запит версії прошивки (лише читання). Не всі прошивки відповідають — це не помилка.
        try:
            conn.mav.command_long_send(info["sysid"], info["compid"],
                                       mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE, 0,
                                       mavutil.mavlink.MAVLINK_MSG_ID_AUTOPILOT_VERSION, 0, 0, 0, 0, 0, 0)
            av = conn.recv_match(type="AUTOPILOT_VERSION", blocking=True, timeout=1.2)
            if av:
                info["firmware"] = _fw_version(av.flight_sw_version)
                if av.board_version:
                    info["board_id"] = av.board_version >> 16
        except Exception:
            pass
        return info
    finally:
        try:
            conn.close()
        except Exception:
            pass


def probe_port(port: dict) -> dict:
    res = dict(port)
    bauds = [115200] if port["kind"] == "usb" else UART_BAUDS
    timeout = USB_TIMEOUT if port["kind"] == "usb" else UART_TIMEOUT
    saw_data = False
    empty = 0
    for baud in bauds:
        r = _probe_baud(port["device"], baud, timeout)
        if r is None:
            continue
        if "error" in r:
            res["status"] = "error"
            res["detail"] = r["error"]
            return res
        if "sysid" in r:
            res.update(r)
            res["status"] = "found"
            return res
        saw_data = saw_data or r["raw_bytes"] > 0
        # На невірній швидкості все одно приходить «сміття». Якщо байтів немає зовсім
        # двічі поспіль — на порту ніхто не передає, далі перебирати немає сенсу.
        empty = empty + 1 if r["raw_bytes"] == 0 else 0
        if empty >= 2 and not saw_data:
            break
    res["status"] = "noise" if saw_data else "silent"
    res["detail"] = ("Є дані, але не MAVLink: інший протокол або нестандартна швидкість"
                     if saw_data else "Тиша: на порту немає даних")
    return res


class ScanJob:
    """Фоновий пошук; веб-інтерфейс опитує його стан."""

    def __init__(self):
        self._lock = threading.Lock()
        self.state = {"running": False, "results": [], "started": None, "finished": None}

    def snapshot(self) -> dict:
        with self._lock:
            return {**self.state, "results": list(self.state["results"])}

    def start(self, before=None, after=None) -> bool:
        with self._lock:
            if self.state["running"]:
                return False
            self.state = {"running": True, "results": [], "started": time.time(), "finished": None,
                          "ports": [p["device"] for p in candidate_ports()]}
        threading.Thread(target=self._run, args=(before, after), daemon=True).start()
        return True

    def _run(self, before, after):
        try:
            if before:
                before()  # зупинити mavlink-router, щоб звільнити порти
            ports = candidate_ports()
            busy = ports_in_use()
            free = []
            for p in ports:
                if p["real"] in busy:
                    # порт тримає інша програма (модем, GPS-демон, консоль) — не заважаємо їй
                    r = dict(p, status="busy", detail=f"Зайнятий процесом «{busy[p['real']]}», пропущено")
                    with self._lock:
                        self.state["results"].append(r)
                else:
                    free.append(p)
            ports = free
            with ThreadPoolExecutor(max_workers=max(1, len(ports))) as ex:
                for r in ex.map(probe_port, ports):
                    with self._lock:
                        self.state["results"].append(r)
        finally:
            if after:
                after()
            with self._lock:
                self.state["running"] = False
                self.state["finished"] = time.time()
                found = [r for r in self.state["results"] if r.get("status") == "found"]
                ids = [r["sysid"] for r in found]
                self.state["duplicate_sysids"] = sorted({i for i in ids if ids.count(i) > 1})
