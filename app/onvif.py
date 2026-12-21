"""Керування IP-камерою через ONVIF: день/ніч (ІЧ-фільтр) і ІЧ-підсвітка.

День/ніч — Imaging SetImagingSettings, поле IrCutFilter: ON — фільтр стоїть, кольорова картинка (день);
OFF — фільтр прибрано, чорно-біла картинка з ІЧ (ніч); AUTO — камера вирішує сама за освітленням.
Підсвітка — допоміжна команда tt:IRLamp|On/Off/Auto: через PTZ-вузол, якщо камера там її показує,
інакше через Device SendAuxiliaryCommand.

Лише стандартна бібліотека: SOAP 1.2 з WS-Security (PasswordDigest) і, якщо камера вимагає,
HTTP Digest. Годинник камери часто не синхронізований (немає NTP у бортовій мережі), тому
мітку часу для підпису беремо з часу камери (GetSystemDateAndTime не вимагає пароля).
"""
import base64
import calendar
import hashlib
import os
import time
import xml.etree.ElementTree as ET
from urllib.parse import unquote, urlsplit
from xml.sax.saxutils import escape

from .camhttp import ControlError, Http

NS = {
    "s": "http://www.w3.org/2003/05/soap-envelope",
    "tds": "http://www.onvif.org/ver10/device/wsdl",
    "trt": "http://www.onvif.org/ver10/media/wsdl",
    "timg": "http://www.onvif.org/ver20/imaging/wsdl",
    "tptz": "http://www.onvif.org/ver20/ptz/wsdl",
    "tt": "http://www.onvif.org/ver10/schema",
}
_WSSE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
_WSU = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
_DIGEST = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest"
_B64 = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary"

DAYNIGHT = {"day": "ON", "night": "OFF", "auto": "AUTO"}   # наш режим → IrCutFilter
IR_STATES = ("On", "Off", "Auto")
CACHE_S = 600


OnvifError = ControlError


def target(url: str, port: int, user: str, password: str) -> tuple[str, int, str, str]:
    """Адреса і облікові дані камери: що не вказано окремо, береться з її RTSP URL."""
    u = urlsplit(url)
    if not u.hostname:
        raise OnvifError("У RTSP URL немає адреси камери")
    return (u.hostname, port, user or unquote(u.username or ""),
            password or (unquote(u.password or "") if not user or user == unquote(u.username or "") else ""))


class Client:
    def __init__(self, host: str, port: int, user: str, password: str):
        self.host, self.port, self.user, self.password = host, port, user, password
        self.http = Http(host, port, user, password)
        self.device_url = "/onvif/device_service"
        self.offset = 0.0  # час камери мінус наш, с

    @staticmethod
    def fix_xaddr(xaddr: str) -> str:
        """Камера може повідомити внутрішню або стару адресу: беремо лише шлях, запити йдуть на нашу адресу."""
        u = urlsplit(xaddr.strip())
        return (u.path or "/onvif/device_service") + (f"?{u.query}" if u.query else "")

    def _security(self) -> str:
        if not self.user:
            return ""
        nonce = os.urandom(16)
        created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + self.offset))
        digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + self.password.encode()).digest()).decode()
        return (f'<s:Header><wsse:Security xmlns:wsse="{_WSSE}" xmlns:wsu="{_WSU}" s:mustUnderstand="1"><wsse:UsernameToken>'
                f"<wsse:Username>{escape(self.user)}</wsse:Username>"
                f'<wsse:Password Type="{_DIGEST}">{digest}</wsse:Password>'
                f'<wsse:Nonce EncodingType="{_B64}">{base64.b64encode(nonce).decode()}</wsse:Nonce>'
                f"<wsu:Created>{created}</wsu:Created></wsse:UsernameToken></wsse:Security></s:Header>")

    def call(self, url: str, body: str, auth: bool = True) -> ET.Element:
        """SOAP-запит; повертає перший елемент у Body відповіді."""
        ns = " ".join(f'xmlns:{k}="{v}"' for k, v in NS.items())
        env = f'<?xml version="1.0" encoding="UTF-8"?><s:Envelope {ns}>{self._security() if auth else ""}<s:Body>{body}</s:Body></s:Envelope>'
        try:
            code, data = self.http.request("POST", url, env.encode(), "application/soap+xml; charset=utf-8")
        except ControlError as e:
            raise OnvifError(str(e).replace("з камерою", "з ONVIF камери"))
        if code in (401, 403) and b"Fault" not in data:
            raise OnvifError("Камера не прийняла логін або пароль ONVIF")
        if code >= 400 and b"Fault" not in data:
            raise OnvifError(f"Камера відповіла HTTP {code} (перевірте порт ONVIF)")
        try:
            root = ET.fromstring(data)
        except ET.ParseError:
            raise OnvifError("Камера відповіла не ONVIF (перевірте порт ONVIF)")
        body_el = root.find("s:Body", NS)
        if body_el is None or not len(body_el):
            raise OnvifError("Порожня відповідь камери")
        first = body_el[0]
        if first.tag == f"{{{NS['s']}}}Fault":
            text = " ".join(t.strip() for t in first.itertext() if t.strip())
            low = text.lower()
            if "notauthorized" in low or "not authorized" in low or "sender not authorized" in low:
                raise OnvifError("Камера не прийняла логін або пароль ONVIF")
            raise OnvifError("Камера відхилила команду: " + text[:200])
        return first

    def sync_clock(self) -> None:
        r = self.call(self.device_url, "<tds:GetSystemDateAndTime/>", auth=False)
        utc = r.find(".//tt:UTCDateTime", NS)
        if utc is None:
            return
        try:
            v = {e.tag.split("}")[1]: int(e.text) for e in utc.iter() if e.text and e.text.strip().isdigit()}
            cam = calendar.timegm((v["Year"], v["Month"], v["Day"], v["Hour"], v["Minute"], v["Second"], 0, 0, 0))
            self.offset = cam - time.time()
        except (KeyError, ValueError, OverflowError):
            pass


def _text(el: ET.Element | None, path: str) -> str:
    x = el.find(path, NS) if el is not None else None
    return (x.text or "").strip() if x is not None else ""


class Camera:
    """Що вміє камера (визначається один раз і кешується) і команди для неї."""
    protocol = "onvif"

    def __init__(self, c: Client):
        self.c = c
        c.sync_clock()
        caps = c.call(c.device_url, "<tds:GetCapabilities><tds:Category>All</tds:Category></tds:GetCapabilities>")
        x = lambda k: _text(caps, f".//tt:{k}/tt:XAddr")
        self.media = c.fix_xaddr(x("Media")) if x("Media") else ""
        self.imaging = c.fix_xaddr(x("Imaging")) if x("Imaging") else ""
        self.ptz = c.fix_xaddr(x("PTZ")) if x("PTZ") else ""
        try:
            info = c.call(c.device_url, "<tds:GetDeviceInformation/>")
            self.vendor, self.model = _text(info, "tds:Manufacturer"), _text(info, "tds:Model")
        except OnvifError:
            self.vendor = self.model = ""
        self.source = self.profile = ""
        has_ptz_conf = False
        if self.media:
            prof = c.call(self.media, "<trt:GetProfiles/>").find("trt:Profiles", NS)
            if prof is not None:
                self.profile = prof.get("token", "")
                self.source = _text(prof, "tt:VideoSourceConfiguration/tt:SourceToken")
                has_ptz_conf = prof.find("tt:PTZConfiguration", NS) is not None
        self.daynight_modes: list[str] = []
        if self.imaging and self.source:
            try:
                opt = c.call(self.imaging, f"<timg:GetOptions><timg:VideoSourceToken>{escape(self.source)}</timg:VideoSourceToken></timg:GetOptions>")
                modes = {(m.text or "").strip().upper() for m in opt.findall(".//tt:IrCutFilterModes", NS)}
                self.daynight_modes = [k for k, v in DAYNIGHT.items() if v in modes]
            except OnvifError:
                pass
        # допоміжні команди: PTZ-вузол і Device (Misc AuxiliaryCommands)
        self.ptz_aux: list[str] = []
        if self.ptz and self.profile and has_ptz_conf:
            try:
                for a in c.call(self.ptz, "<tptz:GetNodes/>").findall(".//tt:AuxiliaryCommands", NS):
                    if a.text and a.text.strip() not in self.ptz_aux:
                        self.ptz_aux.append(a.text.strip())
            except OnvifError:
                pass
        self.dev_aux: list[str] = []
        try:
            misc = c.call(c.device_url, "<tds:GetServiceCapabilities/>").find(".//tds:Misc", NS)
            if misc is not None:
                self.dev_aux = misc.get("AuxiliaryCommands", "").split()
        except OnvifError:
            pass

    def _ir_command(self, state: str) -> tuple[str, str] | None:
        """Рядок команди підсвітки так, як його називає сама камера, і через яку службу слати."""
        want = f"irlamp|{state.lower()}"
        for where, lst in (("ptz", self.ptz_aux), ("device", self.dev_aux)):
            for a in lst:
                if a.lower().split(":", 1)[-1] == want:
                    return where, a
        return None

    @property
    def ir_states(self) -> list[str]:
        return [s for s in IR_STATES if self._ir_command(s)]

    @property
    def aux_commands(self) -> list[str]:
        return self.ptz_aux + [a for a in self.dev_aux if a not in self.ptz_aux]

    def ir(self) -> str | None:
        return None  # ONVIF не повідомляє стан підсвітки

    def daynight(self) -> str | None:
        if not self.daynight_modes:
            return None
        st = self.c.call(self.imaging, f"<timg:GetImagingSettings><timg:VideoSourceToken>{escape(self.source)}</timg:VideoSourceToken></timg:GetImagingSettings>")
        v = _text(st, ".//tt:IrCutFilter").upper()
        return next((k for k, m in DAYNIGHT.items() if m == v), None)

    def set_daynight(self, mode: str) -> None:
        if mode not in self.daynight_modes:
            raise OnvifError("Камера не підтримує цей режим день/ніч")
        tok = escape(self.source)
        try:
            self.c.call(self.imaging, f"<timg:SetImagingSettings><timg:VideoSourceToken>{tok}</timg:VideoSourceToken>"
                                      f"<timg:ImagingSettings><tt:IrCutFilter>{DAYNIGHT[mode]}</tt:IrCutFilter></timg:ImagingSettings>"
                                      f"<timg:ForcePersistence>true</timg:ForcePersistence></timg:SetImagingSettings>")
        except OnvifError as first_error:
            # деякі камери приймають лише повний набір налаштувань: беремо поточні й міняємо одне поле
            st = self.c.call(self.imaging, f"<timg:GetImagingSettings><timg:VideoSourceToken>{tok}</timg:VideoSourceToken></timg:GetImagingSettings>")
            full = st.find("timg:ImagingSettings", NS)
            ir = full.find("tt:IrCutFilter", NS) if full is not None else None
            if ir is None:
                raise first_error
            ir.text = DAYNIGHT[mode]
            for k, v in NS.items():
                ET.register_namespace(k, v)
            self.c.call(self.imaging, f"<timg:SetImagingSettings><timg:VideoSourceToken>{tok}</timg:VideoSourceToken>"
                                      f"{ET.tostring(full, encoding='unicode')}"
                                      f"<timg:ForcePersistence>true</timg:ForcePersistence></timg:SetImagingSettings>")

    def set_ir(self, state: str) -> None:
        cmd = self._ir_command(state)
        if not cmd:
            raise OnvifError("Камера не має команди підсвітки через ONVIF")
        where, data = cmd
        if where == "ptz":
            self.c.call(self.ptz, f"<tptz:SendAuxiliaryCommand><tptz:ProfileToken>{escape(self.profile)}</tptz:ProfileToken>"
                                  f"<tptz:AuxiliaryData>{escape(data)}</tptz:AuxiliaryData></tptz:SendAuxiliaryCommand>")
        else:
            self.c.call(self.c.device_url, f"<tds:SendAuxiliaryCommand><tds:AuxiliaryCommand>{escape(data)}</tds:AuxiliaryCommand></tds:SendAuxiliaryCommand>")
