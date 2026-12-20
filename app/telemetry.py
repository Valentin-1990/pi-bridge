"""Пасивне читання телеметрії з локального виходу mavlink-router."""
import os
import threading
import time

os.environ.setdefault("MAVLINK20", "1")
from pymavlink import mavutil  # noqa: E402


class Telemetry:
    def __init__(self, port: int):
        self.port = port
        self.data: dict = {}
        self.last_hb = 0.0
        self._lock = threading.Lock()
        threading.Thread(target=self._loop, daemon=True, name="telemetry").start()

    def snapshot(self) -> dict:
        with self._lock:
            d = dict(self.data)
        age = time.time() - self.last_hb if self.last_hb else None
        d["heartbeat_age_s"] = round(age, 1) if age is not None else None
        d["connected"] = age is not None and age < 3
        return d

    def _set(self, **kw):
        with self._lock:
            self.data.update(kw)

    def _loop(self):
        while True:
            try:
                conn = mavutil.mavlink_connection(f"udpin:127.0.0.1:{self.port}", source_system=254)
                while True:
                    msg = conn.recv_match(blocking=True, timeout=1)
                    if msg is not None:
                        self._handle(conn, msg)
            except Exception as e:  # перепідключення при будь-якій помилці
                self._set(error=str(e))
                time.sleep(2)

    def _handle(self, conn, msg):
        t = msg.get_type()
        if t == "HEARTBEAT":
            if msg.type == mavutil.mavlink.MAV_TYPE_GCS or msg.autopilot == mavutil.mavlink.MAV_AUTOPILOT_INVALID:
                return
            self.last_hb = time.time()
            self._set(sysid=msg.get_srcSystem(),
                      armed=bool(msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED),
                      mode=mavutil.mode_string_v10(msg),
                      vehicle_type=mavutil.mavlink.enums["MAV_TYPE"][msg.type].name.replace("MAV_TYPE_", ""),
                      autopilot=mavutil.mavlink.enums["MAV_AUTOPILOT"][msg.autopilot].name.replace("MAV_AUTOPILOT_", ""))
        elif t == "SYS_STATUS":
            self._set(battery_v=round(msg.voltage_battery / 1000, 2) if msg.voltage_battery != 65535 else None,
                      battery_pct=msg.battery_remaining if msg.battery_remaining >= 0 else None)
        elif t == "GPS_RAW_INT":
            self._set(gps_fix=msg.fix_type, gps_sats=msg.satellites_visible)
        elif t == "GLOBAL_POSITION_INT":
            self._set(lat=msg.lat / 1e7, lon=msg.lon / 1e7, alt_rel_m=round(msg.relative_alt / 1000, 1))
        elif t == "VFR_HUD":
            self._set(groundspeed=round(msg.groundspeed, 1), heading=msg.heading, throttle=msg.throttle)
        elif t == "RADIO_STATUS":
            self._set(rssi=msg.rssi, remrssi=msg.remrssi)
        elif t == "STATUSTEXT":
            with self._lock:
                log = self.data.setdefault("messages", [])
                log.append({"t": time.time(), "sev": msg.severity, "text": msg.text})
                del log[:-20]
