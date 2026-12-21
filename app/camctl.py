"""Керування IP-камерою: день/ніч і ІЧ-підсвітка через протокол виробника або ONVIF.

Протоколи:
- hikvision — ISAPI (Hikvision, HiWatch, багато OEM на їхній прошивці): IrcutFilter і supplementLight;
- dahua — CGI configManager (Dahua, IMOU, Amcrest, Lorex та інші OEM): VideoInDayNight і Lighting;
- reolink — JSON API (api.cgi): Isp.dayNight і IrLights;
- onvif — стандарт, який розуміє більшість камер: Imaging IrCutFilter і команда tt:IRLamp.
«auto» спершу шукає API виробника (без пароля, щоб не блокувати обліковий запис камери спробами),
потім переходить на ONVIF.

Усім драйверам спільне: vendor, model, daynight_modes, ir_states, daynight(), ir(), set_daynight(), set_ir().
День/ніч: day — кольорова картинка (ІЧ-фільтр стоїть), night — чорно-біла з ІЧ, auto — камера вирішує сама.
Підсвітка: On, Off, Auto.
"""
import json
import re
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET

from . import onvif
from .camhttp import ControlError, Http

PROTOCOLS = ("auto", "onvif", "hikvision", "dahua", "reolink")
CACHE_S = 600


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _find(root: ET.Element, name: str) -> ET.Element | None:
    return next((e for e in root.iter() if _local(e.tag) == name), None)


# ---------------- Hikvision ISAPI ----------------
class Hikvision:
    protocol = "hikvision"
    DN = {"day": "day", "night": "night", "auto": "auto"}

    def __init__(self, http: Http):
        self.h = http
        info = self._xml("/ISAPI/System/deviceInfo")
        self.vendor = (_find(info, "manufacturer").text if _find(info, "manufacturer") is not None else "") or "Hikvision"
        self.model = (_find(info, "model").text or "") if _find(info, "model") is not None else ""
        self.daynight_modes: list[str] = []
        if self.h.request("GET", "/ISAPI/Image/channels/1/IrcutFilter")[0] == 200:
            opts = self._opts("/ISAPI/Image/channels/1/IrcutFilter/capabilities", "IrcutFilterType")
            self.daynight_modes = [m for m in self.DN if not opts or m in opts]
        self.light_modes: list[str] = []
        self.has_regulate = False
        if self.h.request("GET", "/ISAPI/Image/channels/1/supplementLight")[0] == 200:
            cur = self._xml("/ISAPI/Image/channels/1/supplementLight")
            self.light_modes = self._opts("/ISAPI/Image/channels/1/supplementLight/capabilities", "supplementLightMode")
            mode = _find(cur, "supplementLightMode")
            if mode is not None and mode.text and mode.text not in self.light_modes:
                self.light_modes.append(mode.text)
            self.has_regulate = _find(cur, "mixedLightBrightnessRegulatMode") is not None
        self.ir_mode = next((m for m in self.light_modes if m.lower().startswith("ir")), "")
        self.aux_commands: list[str] = []

    def _xml(self, path: str) -> ET.Element:
        try:
            return ET.fromstring(self.h.ok("GET", path))
        except ET.ParseError:
            raise ControlError(f"Камера відповіла не ISAPI на {path}")

    def _opts(self, path: str, name: str) -> list[str]:
        code, body = self.h.request("GET", path)
        if code != 200:
            return []
        try:
            el = _find(ET.fromstring(body), name)
        except ET.ParseError:
            return []
        return [o for o in (el.get("opt", "") if el is not None else "").split(",") if o]

    def _put(self, path: str, root: ET.Element) -> None:
        ns = root.tag[1:].split("}")[0] if root.tag.startswith("{") else ""
        ET.register_namespace("", ns)
        body = self.h.ok("PUT", path, ET.tostring(root, encoding="utf-8"), "application/xml")
        try:
            st = ET.fromstring(body)
        except ET.ParseError:
            return
        code = _find(st, "statusCode")
        if code is not None and code.text not in ("1", "7"):  # 7 = потрібне перезавантаження, але прийнято
            msg = _find(st, "subStatusCode")
            raise ControlError("Камера відхилила команду: " + (msg.text if msg is not None else code.text))

    @property
    def ir_states(self) -> list[str]:
        if not self.ir_mode or "close" not in self.light_modes:
            return ["On"] if self.ir_mode else []
        return ["On", "Off", "Auto"] if self.has_regulate else ["On", "Off"]

    def daynight(self) -> str | None:
        if not self.daynight_modes:
            return None
        t = _find(self._xml("/ISAPI/Image/channels/1/IrcutFilter"), "IrcutFilterType")
        return t.text if t is not None and t.text in self.DN else None

    def set_daynight(self, mode: str) -> None:
        if mode not in self.daynight_modes:
            raise ControlError("Камера не підтримує цей режим день/ніч")
        root = self._xml("/ISAPI/Image/channels/1/IrcutFilter")
        t = _find(root, "IrcutFilterType")
        if t is None:
            raise ControlError("Камера не повідомила режим день/ніч")
        t.text = self.DN[mode]
        self._put("/ISAPI/Image/channels/1/IrcutFilter", root)

    def ir(self) -> str | None:
        if not self.ir_mode:
            return None
        cur = self._xml("/ISAPI/Image/channels/1/supplementLight")
        mode, reg = _find(cur, "supplementLightMode"), _find(cur, "mixedLightBrightnessRegulatMode")
        if mode is None:
            return None
        if mode.text == "close":
            return "Off"
        if mode.text == self.ir_mode:
            return "Auto" if reg is not None and reg.text == "auto" else "On"
        return None

    def set_ir(self, state: str) -> None:
        if state not in self.ir_states:
            raise ControlError("Камера не підтримує такий режим підсвітки")
        root = self._xml("/ISAPI/Image/channels/1/supplementLight")
        mode, reg = _find(root, "supplementLightMode"), _find(root, "mixedLightBrightnessRegulatMode")
        mode.text = "close" if state == "Off" else self.ir_mode
        if reg is not None and state != "Off":
            reg.text = "auto" if state == "Auto" else "manual"
            bright = _find(root, "irLightBrightness")
            if state == "On" and bright is not None and bright.text in ("0", None):
                bright.text = "100"
        self._put("/ISAPI/Image/channels/1/supplementLight", root)


# ---------------- Dahua CGI ----------------
class Dahua:
    protocol = "dahua"
    DN = {"day": "Color", "night": "BlackWhite", "auto": "Brightness"}
    IR = {"On": "Manual", "Off": "Off", "Auto": "Auto"}

    def __init__(self, http: Http):
        self.h = http
        self.vendor = self._kv("/cgi-bin/magicBox.cgi?action=getVendor").get("vendor", "") or "Dahua"
        self.model = self._kv("/cgi-bin/magicBox.cgi?action=getDeviceType").get("type", "")
        self.dn_keys = self._keys("VideoInDayNight", r"VideoInDayNight\[0\]\[\d+\]\.Mode")
        self.daynight_modes = list(self.DN) if self.dn_keys else []
        self.ir_keys = self._keys("Lighting", r"Lighting\[0\]\[\d+\]\.Mode") or \
            self._keys("Lighting_V2", r"Lighting_V2\[0\]\[\d+\]\[0\]\.Mode")
        self.ir_states = list(self.IR) if self.ir_keys else []
        self.aux_commands: list[str] = []

    def _kv(self, path: str) -> dict[str, str]:
        code, body = self.h.request("GET", path)
        if code == 401:
            raise ControlError("Камера не прийняла логін або пароль")
        if code != 200:
            return {}
        out = {}
        for line in body.decode("utf-8", "replace").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                out[k.strip().removeprefix("table.")] = v.strip()
        return out

    def _keys(self, name: str, pattern: str) -> dict[str, str]:
        cfg = self._kv(f"/cgi-bin/configManager.cgi?action=getConfig&name={name}")
        return {k: v for k, v in cfg.items() if re.fullmatch(pattern, k)}

    def _profile(self) -> int:
        """Який профіль (0 день, 1 ніч, 2 звичайний) зараз діє."""
        v = self._kv("/cgi-bin/configManager.cgi?action=getConfig&name=VideoInMode").get("VideoInMode[0].Config[0]", "")
        return int(v) if v.isdigit() else 2

    def _set(self, values: dict[str, str]) -> None:
        q = "&".join(f"{urllib.parse.quote(k, safe='[]._')}={urllib.parse.quote(v)}" for k, v in values.items())
        body = self.h.ok("GET", f"/cgi-bin/configManager.cgi?action=setConfig&{q}").decode("utf-8", "replace").strip()
        if not body.startswith("OK"):
            raise ControlError("Камера відхилила команду: " + body[:120])

    def _current(self, keys: dict[str, str], name: str) -> str | None:
        fresh = self._keys(name, "|".join(re.escape(k) for k in keys)) or keys
        p = self._profile()
        k = next((k for k in fresh if f"[0][{p}]" in k), next(iter(fresh), None))
        return fresh.get(k) if k else None

    def daynight(self) -> str | None:
        if not self.dn_keys:
            return None
        v = self._current(self.dn_keys, "VideoInDayNight")
        return {"Color": "day", "BlackWhite": "night"}.get(v or "", "auto" if v else None)

    def set_daynight(self, mode: str) -> None:
        if mode not in self.daynight_modes:
            raise ControlError("Камера не підтримує керування день/ніч")
        self._set({k: self.DN[mode] for k in self.dn_keys})

    def ir(self) -> str | None:
        if not self.ir_keys:
            return None
        name = "Lighting_V2" if "_V2" in next(iter(self.ir_keys)) else "Lighting"
        v = self._current(self.ir_keys, name)
        return {"Manual": "On", "Off": "Off"}.get(v or "", "Auto" if v else None)

    def set_ir(self, state: str) -> None:
        if state not in self.ir_states:
            raise ControlError("Камера не підтримує керування підсвіткою")
        values = {k: self.IR[state] for k in self.ir_keys}
        if state == "On":  # ручний режим з нульовою яскравістю нічого не світить
            name = "Lighting_V2" if "_V2" in next(iter(self.ir_keys)) else "Lighting"
            cfg = self._kv(f"/cgi-bin/configManager.cgi?action=getConfig&name={name}")
            values |= {k: "100" for k, v in cfg.items() if re.search(r"(Middle|Far|Near)Light\[\d+\]\.Light$", k) and v == "0"}
        self._set(values)


# ---------------- Reolink JSON API ----------------
class Reolink:
    protocol = "reolink"
    DN = {"day": "Color", "night": "Black&White", "auto": "Auto"}

    def __init__(self, http: Http):
        self.h = http
        self.token = ""
        self._login()
        dev = self._cmd("GetDevInfo", {"channel": 0}).get("DevInfo", {})
        self.vendor, self.model = "Reolink", str(dev.get("model", ""))
        isp, rng = self._cmd_range("GetIsp")
        opts = (rng.get("Isp") or {}).get("dayNight") or list(self.DN.values())
        self.daynight_modes = [k for k, v in self.DN.items() if v in opts] if "Isp" in isp else []
        try:
            ir, rng = self._cmd_range("GetIrLights")
            opts = (rng.get("IrLights") or {}).get("state") or ["Auto", "Off"]
            self.ir_states = [s for s in ("On", "Off", "Auto") if s in opts] if "IrLights" in ir else []
        except ControlError:
            self.ir_states = []
        self.aux_commands: list[str] = []

    def _post(self, cmd: str, body: list) -> dict:
        q = f"cmd={cmd}" + (f"&token={urllib.parse.quote(self.token)}" if self.token else "")
        raw = self.h.ok("POST", f"/api.cgi?{q}", json.dumps(body).encode(), "application/json")
        try:
            r = json.loads(raw)[0]
        except (ValueError, IndexError, KeyError, TypeError):
            raise ControlError("Камера відповіла не Reolink API")
        if r.get("code") != 0:
            err = r.get("error") or {}
            if err.get("rspCode") in (-6, -7, -27, -28):
                raise ControlError("Камера не прийняла логін або пароль")
            raise ControlError(f"Камера відхилила команду {cmd}: {err.get('detail', r.get('code'))}")
        return r

    def _login(self) -> None:
        r = self._post("Login", [{"cmd": "Login", "param": {"User": {"Version": "0", "userName": self.h.user, "password": self.h.password}}}])
        self.token = ((r.get("value") or {}).get("Token") or {}).get("name", "")

    def _cmd(self, cmd: str, param: dict, action: int = 0) -> dict:
        try:
            r = self._post(cmd, [{"cmd": cmd, "action": action, "param": param}])
        except ControlError as e:
            if "логін" not in str(e):
                raise
            self._login()  # токен прострочено
            r = self._post(cmd, [{"cmd": cmd, "action": action, "param": param}])
        self._last_range = r.get("range") or {}
        return r.get("value") or {}

    def _cmd_range(self, cmd: str) -> tuple[dict, dict]:
        v = self._cmd(cmd, {"channel": 0}, 1)
        return v, self._last_range

    def daynight(self) -> str | None:
        if not self.daynight_modes:
            return None
        v = self._cmd("GetIsp", {"channel": 0}).get("Isp", {}).get("dayNight")
        return next((k for k, m in self.DN.items() if m == v), None)

    def set_daynight(self, mode: str) -> None:
        if mode not in self.daynight_modes:
            raise ControlError("Камера не підтримує цей режим день/ніч")
        self._cmd("SetIsp", {"Isp": {"channel": 0, "dayNight": self.DN[mode]}})

    def ir(self) -> str | None:
        if not self.ir_states:
            return None
        v = self._cmd("GetIrLights", {"channel": 0}).get("IrLights", {}).get("state")
        return v if v in ("On", "Off", "Auto") else None

    def set_ir(self, state: str) -> None:
        if state not in self.ir_states:
            raise ControlError("Камера не підтримує такий режим підсвітки")
        self._cmd("SetIrLights", {"IrLights": {"channel": 0, "state": state}})


# ---------------- вибір драйвера ----------------
DRIVERS = {"hikvision": Hikvision, "dahua": Dahua, "reolink": Reolink}


def _guess(http: Http) -> str | None:
    """Який API у камери, за запитами без пароля."""
    code, body = http.request("POST", "/api.cgi?cmd=GetDevInfo", b'[{"cmd":"GetDevInfo","param":{"channel":0}}]',
                              "application/json", auth=False)
    if code == 200 and body.lstrip().startswith(b"[") and b'"cmd"' in body:
        return "reolink"
    code, _ = http.request("GET", "/ISAPI/System/deviceInfo", auth=False)
    if code in (200, 401):
        return "hikvision"
    code, _ = http.request("GET", "/cgi-bin/magicBox.cgi?action=getDeviceType", auth=False)
    if code in (200, 401):
        return "dahua"
    return None


def connect(protocol: str, host: str, port: int, user: str, password: str):
    if protocol == "onvif":
        return onvif.Camera(onvif.Client(host, port, user, password))
    if protocol in DRIVERS:
        return DRIVERS[protocol](Http(host, port, user, password))
    http = Http(host, port, user, password)
    try:
        found = _guess(http)
    except ControlError:
        found = None
    if found:
        try:
            return DRIVERS[found](http)
        except ControlError as e:
            if "логін" in str(e):
                raise
    return onvif.Camera(onvif.Client(host, port, user, password))


def target(protocol: str, url: str, port: int, user: str, password: str) -> tuple:
    """Ключ камери: протокол, адреса і облікові дані; чого не вказано окремо — з її RTSP URL."""
    return (protocol, *onvif.target(url, port, user, password))


_cache: dict[tuple, tuple[float, object]] = {}
_guard = threading.Lock()
_ir_last: dict[tuple, str] = {}   # якщо камера не повідомляє стан підсвітки — остання команда


def _camera(key: tuple):
    with _guard:
        hit = _cache.get(key)
        if hit and hit[0] > time.time():
            return hit[1]
    cam = connect(*key)
    with _guard:
        _cache[key] = (time.time() + CACHE_S, cam)
    return cam


def _forget(key: tuple) -> None:
    with _guard:
        _cache.pop(key, None)


def _read(key: tuple) -> dict:
    cam = _camera(key)
    return {"ok": True, "protocol": cam.protocol, "vendor": cam.vendor, "model": cam.model,
            "daynight": cam.daynight(), "daynight_modes": cam.daynight_modes,
            "ir": cam.ir() or _ir_last.get(key), "ir_states": cam.ir_states, "aux_commands": cam.aux_commands}


def state(key: tuple) -> dict:
    try:
        try:
            return _read(key)
        except ControlError as e:
            _forget(key)  # камеру могли перезавантажити або замінити: визначимо заново
            if "логін" in str(e):
                raise
            return _read(key)
    except ControlError as e:
        _forget(key)
        return {"ok": False, "error": str(e)}


def apply(key: tuple, daynight: str | None, ir: str | None) -> dict:
    try:
        cam = _camera(key)
        if daynight:
            cam.set_daynight(daynight)
        if ir:
            cam.set_ir(ir)
            _ir_last[key] = ir
    except ControlError as e:
        _forget(key)
        return {"ok": False, "error": str(e)}
    return state(key)
