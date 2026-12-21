"""BMS по Bluetooth (BLE) → стан батареї в MAVLink (BATTERY_STATUS) → QGroundControl.

  BMS (JK / JBD) ──BLE──► Pi (bleak) ──► BATTERY_STATUS ──► mavlink-router ──► НС (QGC) і політник

Протоколи — як у прошивці bms_bridge (ESP32):
  JK BMS (JK02_24S і JK02_32S, розкладка визначається за кадром): сервіс FFE0, характеристика FFE1;
  JBD / Xiaoxiang / Jiabaida і клони: сервіс FF00, FF01 — відповіді (notify), FF02 — запити.

Повідомлення йдуть від імені SYSID політника (QGC приймає батарею лише від «свого» апарата),
компонент 180 (MAV_COMP_ID_BATTERY), id батареї за замовчуванням 1 — щоб не змішатися з батареєю
самого політника (id 0).
"""
import asyncio
import math
import os
import random
import threading
import time
from dataclasses import asdict, dataclass, field

os.environ.setdefault("MAVLINK20", "1")
from pymavlink import mavutil  # noqa: E402

from .config import DRY_RUN  # noqa: E402

MAV = mavutil.mavlink
MAX_CELLS = 32


def _uuid16(x: int) -> str:
    return f"0000{x:04x}-0000-1000-8000-00805f9b34fb"


JK_SVC, JK_CHR = _uuid16(0xFFE0), _uuid16(0xFFE1)
JBD_SVC, JBD_RX, JBD_TX = _uuid16(0xFF00), _uuid16(0xFF01), _uuid16(0xFF02)


@dataclass
class BmsData:
    voltage: float = 0.0          # В
    current: float = 0.0          # А, «+» = розряд (як в ArduPilot і MAVLink)
    power: float = 0.0            # Вт
    soc: int = -1                 # %
    remain_ah: float = 0.0
    nominal_ah: float = 0.0
    cycles: int = 0
    cells: list[int] = field(default_factory=list)   # мВ
    temps: list[float] = field(default_factory=list)  # °C
    mos_temp: float | None = None
    chg: bool = False
    dis: bool = False
    bal: bool = False
    model: str = ""
    hw: str = ""
    sw: str = ""
    name: str = ""

    @property
    def cell_min(self) -> int:
        return min(self.cells) if self.cells else 0

    @property
    def cell_max(self) -> int:
        return max(self.cells) if self.cells else 0


def _le16(b, i): return b[i] | (b[i + 1] << 8)
def _les16(b, i): v = _le16(b, i); return v - 0x10000 if v & 0x8000 else v
def _le32(b, i): return b[i] | (b[i + 1] << 8) | (b[i + 2] << 16) | (b[i + 3] << 24)
def _les32(b, i): v = _le32(b, i); return v - 0x100000000 if v & 0x80000000 else v
def _be16(b, i): return (b[i] << 8) | b[i + 1]
def _bes16(b, i): v = _be16(b, i); return v - 0x10000 if v & 0x8000 else v


def _text(b: bytes) -> str:
    out = []
    for c in b:
        if c == 0:
            break
        if 0x20 <= c < 0x7F:
            out.append(chr(c))
    return "".join(out)


# ---------------------------------------------------------------- JK BMS (JK02)
JK_HEADER = b"\x55\xAA\xEB\x90"
JK_FRAME = 300


def jk_request(cmd: int) -> bytes:
    f = bytearray([0xAA, 0x55, 0x90, 0xEB, cmd] + [0] * 15)
    f[19] = sum(f[:19]) & 0xFF
    return bytes(f)


class JkParser:
    """Збирає кадри 55 AA EB 90 … (300 байт, остання — сума) з шматків BLE і розбирає їх."""

    def __init__(self, data: BmsData, invert: bool = False):
        self.d, self.invert = data, invert
        self.buf = bytearray()
        self.layout: int | None = None   # 0 = JK02_24S, 1 = JK02_32S
        self.ok = self.bad = 0

    @property
    def name(self) -> str:
        return {0: "JK02_24S", 1: "JK02_32S"}.get(self.layout, "JK02")

    def feed(self, chunk: bytes) -> bool:
        """True, якщо з'явилися нові дані банок/напруги."""
        if 0 < len(chunk) <= 4 and all(c in b"AT\r\n" for c in chunk):
            return False   # модуль BLE у JK шле "AT\r\n" між кадрами
        if not self.buf:
            i = chunk.find(JK_HEADER)
            if i < 0:
                return False
            chunk = chunk[i:]
        elif chunk.startswith(JK_HEADER):
            self.buf.clear()   # новий кадр почався раніше, ніж закінчився старий
        if len(self.buf) + len(chunk) > 640:
            self.buf.clear()
            return False
        self.buf += chunk
        if len(self.buf) < JK_FRAME:
            return False
        f, self.buf = bytes(self.buf[:JK_FRAME]), bytearray()
        if sum(f[:JK_FRAME - 1]) & 0xFF != f[JK_FRAME - 1]:
            self.bad += 1
            return False
        self.ok += 1
        return self._parse(f)

    def _parse(self, f: bytes) -> bool:
        if f[4] == 0x03:   # інформація про пристрій
            self.d.model, self.d.hw = _text(f[6:22]), _text(f[22:30])
            self.d.sw, self.d.name = _text(f[30:38]), _text(f[46:62])
            return False
        if f[4] != 0x02:   # 0x01 — налаштування, не потрібні
            return False
        if self.layout is None or not self._cells(f, self.layout, False):
            self.layout = 1 if self._cells(f, 1, False) else 0 if self._cells(f, 0, False) else None
            if self.layout is None:
                self.bad += 1
                return False
        return self._cells(f, self.layout, True)

    def _cells(self, f: bytes, lay: int, apply: bool) -> bool:
        """Розкладка правильна, якщо сума напруг банок збігається із загальною напругою."""
        off, nmax = (32, 32) if lay else (0, 24)
        mask = _le32(f, 70 if lay else 54)
        v = _le32(f, 118 + off) / 1000
        cells = []
        for i in range(nmax):
            mv = _le16(f, 6 + i * 2)
            if (mask & (1 << i)) if mask else 500 < mv < 5000:
                cells.append(mv)
        if not cells or not 1.0 <= v <= 300.0 or abs(sum(cells) / 1000 - v) > 0.05 * v + 0.5:
            return False
        if not apply:
            return True
        d = self.d
        d.cells, d.voltage = cells, v
        d.current = _sign(_les32(f, 126 + off) / 1000, self.invert)
        d.power = d.voltage * d.current
        d.temps = [_les16(f, 130 + off) / 10, _les16(f, 132 + off) / 10]
        d.mos_temp = (_les16(f, 112 + off) if lay else _les16(f, 134)) / 10
        d.bal = f[140 + off] != 0
        d.soc = f[141 + off]
        d.remain_ah = _le32(f, 142 + off) / 1000
        d.nominal_ah = _le32(f, 146 + off) / 1000
        d.cycles = _le32(f, 150 + off)
        d.chg, d.dis = f[166 + off] != 0, f[167 + off] != 0
        return True


# ---------------------------------------------------------------- JBD / Xiaoxiang
def jbd_request(reg: int) -> bytes:
    return bytes([0xDD, 0xA5, reg, 0x00, 0xFF, (0x100 - reg) & 0xFF, 0x77])


class JbdParser:
    """Кадри DD <cmd> <status> <len> <data…> <crc16> 77. 0x03 — загальне, 0x04 — банки."""
    name = "JBD"

    def __init__(self, data: BmsData, invert: bool = False):
        self.d, self.invert = data, invert
        self.buf = bytearray()
        self.ok = self.bad = 0
        self.have_basic = self.have_cells = False

    def feed(self, chunk: bytes) -> bool:
        new = False
        for c in chunk:
            if not self.buf and c != 0xDD:
                continue
            if len(self.buf) >= 256:
                self.buf.clear()
                continue
            self.buf.append(c)
            if len(self.buf) >= 4 and len(self.buf) == self.buf[3] + 7:
                b, self.buf = bytes(self.buf), bytearray()
                total = len(b)
                ok = b[-1] == 0x77 and b[2] == 0x00 and (0x10000 - sum(b[2:total - 3])) & 0xFFFF == _be16(b, total - 3)
                if ok:
                    self.ok += 1
                    new |= self._parse(b)
                else:
                    self.bad += 1
        return new

    def _parse(self, b: bytes) -> bool:
        cmd, n, d, x = b[1], b[3], b[4:4 + b[3]], self.d
        if cmd == 0x03 and n >= 23:
            x.voltage = _be16(d, 0) / 100
            x.current = _sign(_bes16(d, 2) / 100, self.invert)
            x.power = x.voltage * x.current
            x.remain_ah, x.nominal_ah, x.cycles = _be16(d, 4) / 100, _be16(d, 6) / 100, _be16(d, 8)
            x.bal = (_be16(d, 12) | (_be16(d, 14) << 16)) != 0
            x.sw = f"{d[18] >> 4}.{d[18] & 0x0F}"
            x.soc = d[19]
            x.chg, x.dis = bool(d[20] & 1), bool(d[20] & 2)
            x.temps = [(_be16(d, 23 + i * 2) - 2731) / 10 for i in range(min(d[22], 6)) if 23 + i * 2 + 1 < n]
            x.mos_temp = None
            x.model = x.model or "JBD"
            self.have_basic = True
        elif cmd == 0x04:
            x.cells = [_be16(d, i * 2) for i in range(min(n // 2, MAX_CELLS))]
            self.have_cells = True
        else:
            return False
        return self.have_basic and self.have_cells   # публікуємо, коли вже маємо і загальне, і банки


def _sign(bms_current_charge_positive: float, invert: bool) -> float:
    c = -bms_current_charge_positive   # BMS: «+» = заряд; MAVLink/ArduPilot: «+» = розряд
    return -c if invert else c


# ---------------------------------------------------------------- MAVLink
def battery_status(d: BmsData, sysid: int, compid: int, battery_id: int, cells: bool, seq: int = 0) -> bytes:
    """Кадр BATTERY_STATUS (MAVLink 2) з даних BMS."""
    v = [65535] * 10
    ext = [0] * 4
    if cells and 0 < len(d.cells) <= 14:
        for i, mv in enumerate(d.cells):
            if i < 10:
                v[i] = mv
            else:
                ext[i - 10] = mv
    else:
        # загальна напруга в cell 0; понад 65.534 В — залишок у cell 1 (так вимагає специфікація)
        mv = round(d.voltage * 1000)
        v[0], v[1] = (65534, min(mv - 65534, 65534)) if mv > 65534 else (mv, 65535)
    temp = d.mos_temp if d.mos_temp is not None else (d.temps[0] if d.temps else None)
    consumed = round((d.nominal_ah - d.remain_ah) * 1000) if d.nominal_ah > 0 else -1
    mav = MAV.MAVLink(None, srcSystem=sysid, srcComponent=compid)
    mav.seq = seq & 0xFF
    msg = mav.battery_status_encode(
        battery_id, MAV.MAV_BATTERY_FUNCTION_ALL, MAV.MAV_BATTERY_TYPE_LION,
        round(temp * 100) if temp is not None and math.isfinite(temp) else 32767,
        v, max(-32767, min(32767, round(d.current * 100))), consumed, -1,
        max(0, min(100, d.soc)) if d.soc >= 0 else -1,
        0, MAV.MAV_BATTERY_CHARGE_STATE_OK, ext, 0, 0)
    return msg.pack(mav)


def heartbeat(sysid: int, compid: int, seq: int = 0) -> bytes:
    mav = MAV.MAVLink(None, srcSystem=sysid, srcComponent=compid)
    mav.seq = seq & 0xFF
    msg = mav.heartbeat_encode(MAV.MAV_TYPE_BATTERY, MAV.MAV_AUTOPILOT_INVALID, 0, 0, MAV.MAV_STATE_ACTIVE)
    return msg.pack(mav)


# ---------------------------------------------------------------- транспорт
class BleTransport:
    """BLE через bleak (BlueZ)."""

    def __init__(self):
        self.client = None
        self.write_chr = None
        self.write_response = False

    @staticmethod
    async def scan(timeout: float = 6.0) -> list[dict]:
        from bleak import BleakScanner
        found = await BleakScanner.discover(timeout=timeout, return_adv=True)
        out = []
        for dev, adv in found.values():
            name = adv.local_name or dev.name or ""
            uu = {u.lower() for u in adv.service_uuids}
            up = name.upper()
            kind = ("JK" if JK_SVC in uu or up.startswith("JK") else
                    "JBD" if JBD_SVC in uu or up.startswith(("XIAOXIANG", "JBD", "SP")) else "")
            if name or kind:
                out.append({"mac": dev.address, "name": name, "rssi": adv.rssi, "kind": kind})
        return sorted(out, key=lambda x: (not x["kind"], -x["rssi"]))

    async def connect(self, mac: str, proto: str, on_data, on_lost) -> str:
        from bleak import BleakClient
        self.client = BleakClient(mac, disconnected_callback=lambda _c: on_lost(), timeout=15)
        await self.client.connect()
        svcs = self.client.services
        jk, jbd = svcs.get_service(JK_SVC), svcs.get_service(JBD_SVC)
        if proto == "auto":
            proto = "jk" if jk else "jbd" if jbd else "auto"
        if proto == "jk" and jk:
            rx = self.write_chr = jk.get_characteristic(JK_CHR)
        elif proto == "jbd" and jbd:
            rx, self.write_chr = jbd.get_characteristic(JBD_RX), jbd.get_characteristic(JBD_TX)
        else:
            await self.client.disconnect()
            raise RuntimeError("невідомий протокол BMS (немає BLE-сервісів FFE0 / FF00)")
        if rx is None or self.write_chr is None:
            await self.client.disconnect()
            raise RuntimeError("BMS не має потрібних характеристик BLE")
        self.write_response = "write-without-response" not in self.write_chr.properties
        await self.client.start_notify(rx, lambda _s, data: on_data(bytes(data)))
        return proto

    async def write(self, data: bytes) -> None:
        await self.client.write_gatt_char(self.write_chr, data, response=self.write_response)

    @property
    def connected(self) -> bool:
        return bool(self.client and self.client.is_connected)

    async def disconnect(self) -> None:
        if self.client:
            try:
                await self.client.disconnect()
            except Exception:
                pass


class FakeTransport:
    """Для PIBRIDGE_DRY_RUN: JK BMS 16S, що відповідає справжніми кадрами протоколу."""
    MAC = "C8:47:80:12:34:56"

    def __init__(self):
        self.on_data = None
        self.task = None
        self.alive = False

    @staticmethod
    async def scan(timeout: float = 6.0) -> list[dict]:
        await asyncio.sleep(1.5)
        return [{"mac": FakeTransport.MAC, "name": "JK-B2A16S20P", "rssi": -61, "kind": "JK"},
                {"mac": "A4:C1:38:00:11:22", "name": "xiaoxiang BMS", "rssi": -78, "kind": "JBD"},
                {"mac": "5C:F2:86:AA:BB:CC", "name": "Mi Band", "rssi": -85, "kind": ""}]

    async def connect(self, mac, proto, on_data, on_lost) -> str:
        await asyncio.sleep(0.5)
        if mac.upper() != self.MAC:
            raise RuntimeError("connect: пристрій не знайдено")
        self.on_data, self.alive = on_data, True
        return "jk"

    async def write(self, data: bytes) -> None:
        if data[4] == 0x97:
            self.on_data(fake_jk_info())
        elif data[4] == 0x96 and not self.task:
            self.task = asyncio.create_task(self._stream())

    async def _stream(self):
        t0 = time.time()
        while self.alive:
            f = fake_jk_cells(16, 52.8 - (time.time() - t0) / 600, 12.5 + random.uniform(-1, 1), 81)
            for i in range(0, len(f), 128):   # як BLE: шматками
                self.on_data(f[i:i + 128])
            await asyncio.sleep(1)

    @property
    def connected(self) -> bool:
        return self.alive

    async def disconnect(self) -> None:
        self.alive = False


def _jk_frame(kind: int, body: dict[int, bytes]) -> bytes:
    f = bytearray(JK_FRAME)
    f[0:4], f[4] = JK_HEADER, kind
    for off, b in body.items():
        f[off:off + len(b)] = b
    f[JK_FRAME - 1] = sum(f[:JK_FRAME - 1]) & 0xFF
    return bytes(f)


def fake_jk_info() -> bytes:
    return _jk_frame(0x03, {6: b"BK-BLE-1.0", 22: b"11.XW", 30: b"11.26", 46: b"JK-B2A16S20P"})


def fake_jk_cells(n: int, volts: float, amps_discharge: float, soc: int, layout32: bool = True) -> bytes:
    """Кадр 0x02 JK02 (32S або 24S) з n банками приблизно однакової напруги."""
    import struct
    off = 32 if layout32 else 0
    per = round(volts * 1000 / n)
    cells = [per + random.randint(-4, 4) for _ in range(n)]
    total = sum(cells)
    b = {6: b"".join(struct.pack("<H", c) for c in cells),
         (70 if layout32 else 54): struct.pack("<I", (1 << n) - 1),
         118 + off: struct.pack("<I", total),
         126 + off: struct.pack("<i", round(-amps_discharge * 1000)),
         130 + off: struct.pack("<hh", 231, 236),
         140 + off: bytes([1, soc]),
         142 + off: struct.pack("<III", 162_000, 200_000, 37),
         166 + off: bytes([1, 1])}
    b[(112 + off) if layout32 else 134] = struct.pack("<h", 298)
    return _jk_frame(0x02, b)


# ---------------------------------------------------------------- робота з BMS
STATES = {"off": "вимкнено", "no_device": "BMS не вибрано", "connecting": "підключення",
          "connected": "підключено", "retry": "очікування повторної спроби", "no_adapter": "немає Bluetooth"}


class BmsWorker:
    """Окремий потік зі своїм asyncio: підключення до BMS, запити, розбір, BATTERY_STATUS у MAVLink."""

    def __init__(self, settings_fn, telemetry):
        self._settings = settings_fn          # () -> BmsSettings (актуальні налаштування)
        self._tm = telemetry                  # Telemetry: SYSID політника і вихід у mavlink-router
        self._transport_cls = FakeTransport if DRY_RUN else BleTransport
        self.state = "off"
        self.proto = ""
        self.error = ""
        self.data = BmsData()
        self.updated = 0.0
        self.parser = None
        self.sent = 0
        self.sysid_used = None
        self.scan_results: list[dict] = []
        self.scan_busy = False
        self._scan_req = False
        self._reconnect = False
        self._lock = threading.Lock()
        self._seq = 0
        threading.Thread(target=lambda: asyncio.run(self._main()), daemon=True, name="bms").start()

    # ---- для API
    def snapshot(self) -> dict:
        s = self._settings()
        with self._lock:
            d = asdict(self.data)
            fresh = self.updated and time.time() - self.updated < s.stale_s
            return {"state": self.state, "state_text": STATES.get(self.state, self.state), "proto": self.proto,
                    "error": self.error, "fresh": bool(fresh), "age_s": round(time.time() - self.updated, 1) if self.updated else None,
                    "data": d | {"cell_min": self.data.cell_min, "cell_max": self.data.cell_max} if self.updated else None,
                    "frames_ok": self.parser.ok if self.parser else 0, "frames_bad": self.parser.bad if self.parser else 0,
                    "mav_sent": self.sent, "mav_sysid": self.sysid_used,
                    "scan_busy": self.scan_busy, "scan": self.scan_results}

    def request_scan(self) -> bool:
        if self.scan_busy:
            return False
        self.scan_busy = self._scan_req = True
        return True

    def reconnect(self) -> None:
        self._reconnect = True

    # ---- робота
    async def _main(self):
        tr = None
        mac_used = proto_used = None
        last_try = last_req = last_frame = last_mav = last_hb = 0.0
        started = False
        jbd_toggle = 0
        lost = asyncio.Event()

        def on_data(chunk: bytes):
            nonlocal last_frame
            with self._lock:
                if self.parser and self.parser.feed(chunk):
                    self.updated = last_frame = time.time()

        while True:
            s = self._settings()
            now = time.time()
            if self._scan_req:
                await self._scan(tr)
            want = s.enabled and bool(s.mac)
            changed = (s.mac, s.proto, s.invert_current) != (mac_used, proto_used, getattr(self.parser, "invert", None))
            if tr and (not want or changed or self._reconnect or lost.is_set()):
                await tr.disconnect()
                tr = None
                if lost.is_set() and want:
                    self.error = self.error or "з'єднання з BMS втрачено"
            if self._reconnect:
                self._reconnect, last_try = False, 0
            if not want:
                self.state = "off" if not s.enabled else "no_device"
                await asyncio.sleep(0.3)
                continue
            if tr is None:
                if last_try and now - last_try < 5:
                    self.state = "retry"
                    await asyncio.sleep(0.2)
                    continue
                last_try = now
                self.state = "connecting"
                lost.clear()
                t = self._transport_cls()
                try:
                    proto = await asyncio.wait_for(t.connect(s.mac, s.proto, on_data, lost.set), 25)
                except Exception as e:
                    self.state, self.error = ("no_adapter" if _no_adapter(e) else "retry"), _err(e)
                    await t.disconnect()
                    continue
                with self._lock:
                    self.data = BmsData()
                    self.updated = 0.0
                    self.parser = (JkParser if proto == "jk" else JbdParser)(self.data, s.invert_current)
                    self.parser.invert = s.invert_current
                tr, mac_used, proto_used = t, s.mac, s.proto
                self.state, self.error, self.proto = "connected", "", proto
                started, last_req, last_frame = False, 0.0, now
                continue

            self.proto = self.parser.name if self.parser else ""
            try:
                if isinstance(self.parser, JkParser):
                    if not started:
                        await tr.write(jk_request(0x97))   # інформація про пристрій
                        await asyncio.sleep(0.3)
                        await tr.write(jk_request(0x96))   # потік даних банок
                        started, last_req = True, now
                    elif now - last_frame > 8 and now - last_req > 8:
                        await tr.write(jk_request(0x96))   # дані перестали йти — повторюємо запит
                        last_req = now
                elif now - last_req > 0.7:
                    await tr.write(jbd_request(0x04 if jbd_toggle else 0x03))
                    jbd_toggle ^= 1
                    last_req = now
            except Exception as e:
                self.error = f"запит до BMS: {_err(e)}"
                lost.set()
                continue
            if now - last_frame > 30:
                self.error = "немає даних 30 с, перепідключення"
                lost.set()
                continue

            if s.mav_enabled and now - last_mav >= 1 / s.rate_hz:
                last_mav = now
                self._send_mav(s, send_hb=now - last_hb >= 1)
                if now - last_hb >= 1:
                    last_hb = now
            await asyncio.sleep(0.05)

    def _send_mav(self, s, send_hb: bool) -> None:
        with self._lock:
            fresh = self.updated and time.time() - self.updated < s.stale_s
            data = BmsData(**asdict(self.data)) if fresh else None
        sysid = s.sysid or self._tm.autopilot_sysid()
        self.sysid_used = sysid
        if not data or not sysid:
            return
        frames = [battery_status(data, sysid, s.compid, s.battery_id, s.send_cells, self._next())]
        if send_hb:
            frames.append(heartbeat(sysid, s.compid, self._next()))
        for f in frames:
            if self._tm.send(f):
                self.sent += 1

    def _next(self) -> int:
        self._seq = (self._seq + 1) & 0xFF
        return self._seq

    async def _scan(self, tr) -> None:
        try:
            self.scan_results = await self._transport_cls.scan(6.0)
            if not self.scan_results:
                self.error = "BMS не знайдено: увімкніть BMS (у JK — кнопка) і підійдіть ближче"
        except Exception as e:
            self.error = "пошук: " + _err(e)
            if _no_adapter(e):
                self.state = "no_adapter"
        finally:
            self._scan_req = self.scan_busy = False


def _err(e: Exception) -> str:
    msg = str(e) or type(e).__name__
    if _no_adapter(e):
        return ("Bluetooth на Pi недоступний: перевірте, що служба bluetooth працює і в /boot/firmware/config.txt "
                "немає dtoverlay=disable-bt (або підключіть USB-Bluetooth)")
    if isinstance(e, asyncio.TimeoutError):
        return "BMS не відповідає (вимкнена, далеко або вже підключена до телефона)"
    return msg[:200]


def _no_adapter(e: Exception) -> bool:
    m = str(e).lower()
    return any(k in m for k in ("no bluetooth adapters", "bluetooth device is turned off", "org.bluez.error.notready",
                                "serviceunknown", "no such file or directory"))
