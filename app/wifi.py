"""Wi-Fi через NetworkManager: стан, пошук мереж, збережені мережі з пріоритетом, безпечне перемикання.

Паролі зберігає лише NetworkManager (/etc/NetworkManager/system-connections), у config.json їх немає.
Перемикання на іншу мережу робиться у фоні: якщо нова не підключилася, Pi повертається на попередню,
щоб не втратити доступ (Tailscale і веб-інтерфейс часто йдуть саме через Wi-Fi).
"""
import re
import threading
import time

from .config import DRY_RUN
from .services import _run

WIFI_TYPE = "802-11-wireless"


def _split(line: str) -> list[str]:
    """Рядок `nmcli -t`: поля через ':', а ':' і '\\' всередині значень екрановані '\\'."""
    out, cur, esc = [], [], False
    for ch in line:
        if esc:
            cur.append(ch); esc = False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            out.append("".join(cur)); cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return out


def _nm(*args: str, timeout: int = 20) -> tuple[int, str]:
    return _run(["nmcli", *args], timeout)


# ---------------------------------------------------------------- dry-run
_fake = {
    "radio": True,
    "saved": [{"uuid": "3f0d6a52-1b7e-4c55-9a43-0c1d2e3f4a5b", "name": "preconfigured", "ssid": "Home-2G", "priority": 0},
              {"uuid": "8a1b2c3d-4e5f-4061-8273-94a5b6c7d8e9", "name": "STARLINK", "ssid": "STARLINK", "priority": 10}],
    "active": "3f0d6a52-1b7e-4c55-9a43-0c1d2e3f4a5b",
}
_FAKE_SCAN = [("STARLINK", 78, "WPA2", 6), ("Home-2G", 64, "WPA2", 1), ("Kyivstar-5G-guest", 31, "", 11),
              ("TP-Link_9A3C", 22, "WPA1 WPA2", 3)]


class Wifi:
    def __init__(self, iface_fn):
        self._iface_fn = iface_fn          # () -> назва Wi-Fi інтерфейсу або None
        self._lock = threading.Lock()
        self.job = {"busy": False, "text": "", "ok": None, "t": 0.0}

    # ---- стан
    def iface(self) -> str | None:
        return "wlan0" if DRY_RUN else self._iface_fn()

    def status(self) -> dict:
        iface = self.iface()
        res = {"iface": iface, "radio": None, "active": None, "saved": [], "job": dict(self.job)}
        if DRY_RUN:
            res["radio"] = _fake["radio"]
            res["saved"] = [s | {"active": s["uuid"] == _fake["active"], "autoconnect": True} for s in _fake["saved"]]
            act = next((s for s in _fake["saved"] if s["uuid"] == _fake["active"]), None)
            if act and _fake["radio"]:
                sig = next((x[1] for x in _FAKE_SCAN if x[0] == act["ssid"]), 50)
                res["active"] = {"ssid": act["ssid"], "uuid": act["uuid"], "signal": sig, "ip": "192.168.1.57/24"}
            return res
        code, out = _nm("radio", "wifi", timeout=5)
        res["radio"] = out.strip() == "enabled" if code == 0 else None
        code, out = _nm("-t", "-f", "NAME,UUID,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY,ACTIVE,DEVICE", "connection", "show", timeout=10)
        if code == 0:
            for line in out.splitlines():
                f = _split(line)
                if len(f) < 7 or f[2] != WIFI_TYPE:
                    continue
                c2, ssid = _nm("-g", "802-11-wireless.ssid,802-11-wireless.mode", "connection", "show", f[1], timeout=5)
                ssid_mode = ssid.splitlines() if c2 == 0 else []
                if len(ssid_mode) > 1 and ssid_mode[1] in ("ap", "adhoc"):
                    continue   # точка доступу, не клієнт
                res["saved"].append({"uuid": f[1], "name": f[0], "ssid": ssid_mode[0] if ssid_mode else f[0],
                                     "autoconnect": f[3] == "yes", "priority": int(f[4] or 0), "active": f[5] == "yes"})
        act = next((s for s in res["saved"] if s["active"]), None)
        if act and iface:
            sig = None
            c3, o3 = _nm("-t", "-f", "IN-USE,SIGNAL", "device", "wifi", "list", "ifname", iface, "--rescan", "no", timeout=5)
            for line in o3.splitlines() if c3 == 0 else []:
                f = _split(line)
                if f[0] == "*":
                    sig = int(f[1] or 0)
            c4, ip = _nm("-g", "IP4.ADDRESS", "device", "show", iface, timeout=5)
            res["active"] = {"ssid": act["ssid"], "uuid": act["uuid"], "signal": sig,
                             "ip": ip.split("|")[0].strip() if c4 == 0 and ip else None}
        return res

    def scan(self) -> list[dict]:
        if DRY_RUN:
            time.sleep(1.5)
            return [{"ssid": s, "signal": g, "security": sec, "chan": ch} for s, g, sec, ch in _FAKE_SCAN]
        iface = self.iface()
        if not iface:
            raise RuntimeError("Wi-Fi адаптер не знайдено")
        code, out = _nm("-t", "-f", "SSID,SIGNAL,SECURITY,CHAN", "device", "wifi", "list", "ifname", iface,
                        "--rescan", "yes", timeout=30)
        if code != 0:
            raise RuntimeError(out or "пошук Wi-Fi не вдався")
        best: dict[str, dict] = {}
        for line in out.splitlines():
            f = _split(line)
            if len(f) < 4 or not f[0]:
                continue   # приховані мережі (без SSID) не показуємо
            item = {"ssid": f[0], "signal": int(f[1] or 0), "security": f[2].replace("--", "").strip(), "chan": int(f[3] or 0)}
            if f[0] not in best or item["signal"] > best[f[0]]["signal"]:
                best[f[0]] = item
        return sorted(best.values(), key=lambda x: -x["signal"])

    # ---- зміни
    def add(self, ssid: str, password: str, priority: int, hidden: bool) -> tuple[int, str, str | None]:
        """Нова мережа або новий пароль/пріоритет для вже збереженої з тим самим SSID. Повертає (code, out, uuid)."""
        if DRY_RUN:
            ex = next((s for s in _fake["saved"] if s["ssid"] == ssid), None)
            if ex:
                ex["priority"] = priority
                return 0, f"Оновлено «{ssid}»", ex["uuid"]
            uuid = f"00000000-0000-4000-8000-{len(_fake['saved']):012d}"
            _fake["saved"].append({"uuid": uuid, "name": ssid, "ssid": ssid, "priority": priority})
            return 0, f"Збережено «{ssid}»", uuid
        existing = next((s for s in self.status()["saved"] if s["ssid"] == ssid), None)
        sec = ["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password] if password else []
        props = ["connection.autoconnect", "yes", "connection.autoconnect-priority", str(priority),
                 "802-11-wireless.hidden", "yes" if hidden else "no"]
        if existing:
            if not password:   # пароль не міняємо, лише пріоритет / прихованість
                sec = []
            code, out = _nm("connection", "modify", existing["uuid"], *props, *sec)
            return code, out or f"Оновлено «{ssid}»", existing["uuid"]
        iface = self.iface() or "wlan0"
        code, out = _nm("connection", "add", "type", "wifi", "ifname", iface, "con-name", ssid, "ssid", ssid, *props, *sec)
        if code != 0:
            return code, out, None
        m = re.search(r"\(([0-9a-f-]{36})\)", out)   # Connection 'X' (uuid) successfully added.
        return 0, f"Збережено «{ssid}»", m.group(1) if m else None

    def set_priority(self, uuid: str, priority: int) -> tuple[int, str]:
        if DRY_RUN:
            for s in _fake["saved"]:
                if s["uuid"] == uuid:
                    s["priority"] = priority
            return 0, "Пріоритет змінено"
        return _nm("connection", "modify", uuid, "connection.autoconnect-priority", str(priority))

    def delete(self, uuid: str) -> tuple[int, str]:
        if DRY_RUN:
            _fake["saved"] = [s for s in _fake["saved"] if s["uuid"] != uuid]
            if _fake["active"] == uuid:
                _fake["active"] = None
            return 0, "Видалено"
        return _nm("connection", "delete", uuid)

    def radio(self, on: bool) -> tuple[int, str]:
        if DRY_RUN:
            _fake["radio"] = on
            return 0, ""
        return _nm("radio", "wifi", "on" if on else "off")

    def connect(self, uuid: str) -> bool:
        """Фонове перемикання з поверненням на попередню мережу, якщо нова не підключилася."""
        with self._lock:
            if self.job["busy"]:
                return False
            self.job = {"busy": True, "text": "Підключення…", "ok": None, "t": time.time()}
        threading.Thread(target=self._connect, args=(uuid,), daemon=True, name="wifi-connect").start()
        return True

    def _connect(self, uuid: str) -> None:
        st = self.status()
        prev = st["active"]["uuid"] if st["active"] else None
        name = next((s["ssid"] for s in st["saved"] if s["uuid"] == uuid), uuid)
        if DRY_RUN:
            time.sleep(3)
            ok = any(s["uuid"] == uuid for s in _fake["saved"]) and _fake["radio"]
            if ok:
                _fake["active"] = uuid
            code, out = (0, "") if ok else (4, "Error: Connection activation failed: Secrets were required, but not provided")
        else:
            code, out = _nm("--wait", "40", "connection", "up", uuid, timeout=50)
        if code == 0:
            self.job = {"busy": False, "text": f"Підключено до «{name}»", "ok": True, "t": time.time()}
            return
        why = _reason(out)
        back = ""
        if prev and prev != uuid:
            c2, _ = (0, "") if DRY_RUN else _nm("--wait", "40", "connection", "up", prev, timeout=50)
            if DRY_RUN:
                _fake["active"] = prev
            back = " Повернувся на попередню мережу." if c2 == 0 else " Попередню мережу відновити не вдалося — NetworkManager підключиться до доступної сам."
        self.job = {"busy": False, "text": f"«{name}»: не вдалося підключитися ({why}).{back}", "ok": False, "t": time.time()}


def _reason(out: str) -> str:
    o = out.lower()
    if "secrets were required" in o or "802-1x" in o or "psk" in o:
        return "невірний пароль"
    if "no network with ssid" in o or "not found" in o:
        return "мережу не знайдено поруч"
    if "timeout" in o or "timed out" in o:
        return "мережа не відповіла вчасно"
    return out.strip().splitlines()[-1][:160] if out.strip() else "невідома помилка"
