"""Керування системними службами (systemd) та записом їхніх конфігів."""
import base64
import os
import subprocess
from pathlib import Path

from . import generators
from .config import BASE, DRY_RUN, atomic_write
from .models import Settings

UNITS = {
    "mavlink-router": "mavlink-router.service",
    "mediamtx": "mediamtx.service",
    "vpn": "wg-quick@wg0.service",
}

if DRY_RUN:
    PATHS = {"mavlink-router": BASE / "mavlink-router/main.conf",
             "mediamtx": BASE / "mediamtx/mediamtx.yml",
             "vpn": BASE / "wireguard/wg0.conf"}
else:
    PATHS = {"mavlink-router": Path("/etc/mavlink-router/main.conf"),
             "mediamtx": Path("/etc/mediamtx/mediamtx.yml"),
             "vpn": Path("/etc/wireguard/wg0.conf")}


def _run(cmd: list[str], timeout: int = 20) -> tuple[int, str]:
    if DRY_RUN:
        return 0, f"[dry-run] {' '.join(cmd)}"
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def unit_state(name: str) -> str:
    if DRY_RUN:
        return "dry-run"
    _, out = _run(["systemctl", "is-active", UNITS[name]], 5)
    return out.splitlines()[0] if out else "unknown"


def restart(name: str) -> tuple[int, str]:
    return _run(["systemctl", "restart", UNITS[name]])


def logs(name: str, lines: int = 150) -> str:
    if DRY_RUN:
        return "[dry-run] журнал недоступний"
    _, out = _run(["journalctl", "-u", UNITS[name], "-n", str(lines), "--no-pager", "-o", "short-iso"])
    return out


def apply(name: str, s: Settings) -> tuple[int, str]:
    """Записати конфіг служби і перезапустити її."""
    if name == "mavlink-router":
        atomic_write(PATHS[name], generators.mavlink_router_conf(s))
        return restart(name)
    if name == "mediamtx":
        atomic_write(PATHS[name], generators.mediamtx_conf(s))
        return restart(name)
    if name == "vpn":
        unit = UNITS["vpn"]
        if not s.vpn.enabled:
            return _run(["systemctl", "disable", "--now", unit])
        if not (s.vpn_private_key and s.vpn.peer_public_key):
            return 1, "Потрібні приватний ключ (згенеруйте) і публічний ключ наземної станції"
        atomic_write(PATHS[name], generators.wireguard_conf(s), 0o600)
        _run(["systemctl", "enable", unit])
        return restart(name)
    raise KeyError(name)


# ---- WireGuard ключі (через утиліту wg або чистий Python як запасний варіант) ----
def wg_genkey() -> str:
    try:
        return subprocess.run(["wg", "genkey"], capture_output=True, text=True,
                              check=True, timeout=5).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
        from cryptography.hazmat.primitives import serialization as ser
        raw = X25519PrivateKey.generate().private_bytes(
            ser.Encoding.Raw, ser.PrivateFormat.Raw, ser.NoEncryption())
        return base64.b64encode(raw).decode()


def wg_pubkey(priv: str) -> str:
    if not priv:
        return ""
    try:
        return subprocess.run(["wg", "pubkey"], input=priv, capture_output=True, text=True,
                              check=True, timeout=5).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
        from cryptography.hazmat.primitives import serialization as ser
        k = X25519PrivateKey.from_private_bytes(base64.b64decode(priv))
        return base64.b64encode(k.public_key().public_bytes(ser.Encoding.Raw, ser.PublicFormat.Raw)).decode()


def wg_status() -> dict:
    if DRY_RUN:
        return {"up": False, "handshake_age_s": None, "rx": 0, "tx": 0}
    code, out = _run(["wg", "show", "wg0", "dump"], 5)
    if code != 0 or not out:
        return {"up": False, "handshake_age_s": None, "rx": 0, "tx": 0}
    import time
    lines = out.splitlines()
    if len(lines) < 2:
        return {"up": True, "handshake_age_s": None, "rx": 0, "tx": 0}
    f = lines[1].split("\t")
    hs = int(f[4]) if f[4].isdigit() else 0
    return {"up": True, "handshake_age_s": (int(time.time()) - hs) if hs else None,
            "rx": int(f[5]), "tx": int(f[6]), "endpoint": f[2]}


def system_info() -> dict:
    info: dict = {}
    try:
        info["cpu_temp_c"] = round(int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000, 1)
    except (OSError, ValueError):
        info["cpu_temp_c"] = None
    try:
        info["load"] = os.getloadavg()[0]
    except OSError:
        info["load"] = None
    try:
        mem = dict(l.split(":", 1) for l in Path("/proc/meminfo").read_text().splitlines())
        tot = int(mem["MemTotal"].split()[0]); av = int(mem["MemAvailable"].split()[0])
        info["mem_used_pct"] = round(100 * (tot - av) / tot)
        info["uptime_s"] = int(float(Path("/proc/uptime").read_text().split()[0]))
    except (OSError, KeyError, ValueError):
        pass
    code, out = _run(["vcgencmd", "get_throttled"], 3) if not DRY_RUN else (1, "")
    if code == 0 and "=" in out:
        v = int(out.split("=")[1], 16)
        info["undervoltage_now"] = bool(v & 0x1)
        info["throttled_now"] = bool(v & 0x4)
        info["undervoltage_seen"] = bool(v & 0x10000)
    return info


def reboot() -> tuple[int, str]:
    return _run(["systemctl", "reboot"])
