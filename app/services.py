"""Керування системними службами (systemd) та записом їхніх конфігів."""
import os
import subprocess
from pathlib import Path

from . import generators
from .config import BASE, DRY_RUN, atomic_write
from .models import Settings

UNITS = {
    "mavlink-router": "mavlink-router.service",
    "mediamtx": "mediamtx.service",
    "tailscale": "tailscaled.service",
    "dhcp": "pi-bridge-dnsmasq.service",
}

if DRY_RUN:
    PATHS = {"mavlink-router": BASE / "mavlink-router/main.conf",
             "mediamtx": BASE / "mediamtx/mediamtx.yml"}
else:
    PATHS = {"mavlink-router": Path("/etc/mavlink-router/main.conf"),
             "mediamtx": Path("/etc/mediamtx/mediamtx.yml")}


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
    raise KeyError(name)


def stop(name: str) -> tuple[int, str]:
    return _run(["systemctl", "stop", UNITS[name]])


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
