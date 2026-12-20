"""Tailscale: стан мережі, вхід, налаштування вузла."""
import json
import subprocess
import time
from datetime import datetime, timezone

from .config import DRY_RUN
from .models import TailscaleSettings


def _run(args: list[str], timeout: int = 15) -> tuple[int, str]:
    if DRY_RUN:
        return 0, "[dry-run] tailscale " + " ".join(args)
    try:
        p = subprocess.run(["tailscale", *args], capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except FileNotFoundError:
        return 127, "tailscale не встановлено"
    except subprocess.TimeoutExpired:
        return 1, "tailscale не відповів вчасно"


def _ago(ts: str | None) -> int | None:
    if not ts or ts.startswith("0001-"):
        return None
    try:
        t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return int((datetime.now(timezone.utc) - t).total_seconds())
    except ValueError:
        return None


def _peer(p: dict) -> dict:
    if p.get("CurAddr"):
        path = "direct"
    elif p.get("PeerRelay"):
        path = "peer-relay"
    elif p.get("Relay") and p.get("Active"):
        path = "derp"
    else:
        path = "idle"
    return {
        "hostname": p.get("HostName", ""),
        "dns": (p.get("DNSName") or "").rstrip("."),
        "ip": next((ip for ip in p.get("TailscaleIPs") or [] if "." in ip), ""),
        "os": p.get("OS", ""),
        "online": bool(p.get("Online")),
        "active": bool(p.get("Active")),
        "path": path,
        "cur_addr": p.get("CurAddr", ""),
        "relay": p.get("Relay", ""),
        "rx": p.get("RxBytes", 0), "tx": p.get("TxBytes", 0),
        "last_seen_s": _ago(p.get("LastSeen")),
    }


_FAKE = {  # для режиму розробки без Pi
    "BackendState": "Running", "Version": "1.90.0-dry-run", "Health": [],
    "Self": {"HostName": "drone-pi", "DNSName": "drone-pi.tail1234.ts.net.", "TailscaleIPs": ["100.101.12.7"], "Online": True,
             "PrimaryRoutes": ["192.168.144.0/24"]},
    "Peer": {
        "a": {"HostName": "gcs-laptop", "DNSName": "gcs-laptop.tail1234.ts.net.", "TailscaleIPs": ["100.88.4.21"], "OS": "windows",
              "Online": True, "Active": True, "CurAddr": "185.12.4.9:41641", "Relay": "fra", "RxBytes": 81234567, "TxBytes": 912345678},
        "b": {"HostName": "tablet", "DNSName": "tablet.tail1234.ts.net.", "TailscaleIPs": ["100.77.1.3"], "OS": "android",
              "Online": True, "Active": True, "CurAddr": "", "Relay": "waw", "RxBytes": 120000, "TxBytes": 3400000},
        "c": {"HostName": "home-nas", "DNSName": "home-nas.tail1234.ts.net.", "TailscaleIPs": ["100.64.0.9"], "OS": "linux",
              "Online": False, "LastSeen": "2026-12-19T10:00:00Z"},
    },
}


def status() -> dict:
    if DRY_RUN:
        st = _FAKE
    else:
        code, out = _run(["status", "--json"], 8)
        if code == 127:
            return {"installed": False, "state": "NotInstalled"}
        try:
            st = json.loads(out)
        except json.JSONDecodeError:
            return {"installed": True, "state": "Error", "error": out[:300]}
    me = st.get("Self") or {}
    return {
        "installed": True,
        "state": st.get("BackendState", "Unknown"),  # Running / NeedsLogin / Stopped / ...
        "auth_url": st.get("AuthURL", ""),
        "version": st.get("Version", ""),
        "health": st.get("Health") or [],
        "hostname": me.get("HostName", ""),
        "dns": (me.get("DNSName") or "").rstrip("."),
        "ips": me.get("TailscaleIPs") or [],
        "primary_routes": me.get("PrimaryRoutes") or [],  # схвалені в admin console маршрути
        "peers": sorted((_peer(p) for p in (st.get("Peer") or {}).values()),
                        key=lambda x: (not x["online"], x["hostname"])),
    }


def _flags(s: TailscaleSettings, routes: list[str]) -> list[str]:
    f = [f"--ssh={'true' if s.ssh else 'false'}", f"--accept-dns={'true' if s.accept_dns else 'false'}",
         f"--advertise-routes={','.join(routes)}"]
    if s.hostname:
        f.append(f"--hostname={s.hostname}")
    return f


def apply(s: TailscaleSettings, routes: list[str]) -> tuple[int, str]:
    """Змінити налаштування без перепідключення (tailscale set)."""
    return _run(["set", *_flags(s, routes)])


def login(s: TailscaleSettings, auth_key: str, routes: list[str]) -> tuple[int, str]:
    if auth_key:
        # ключ не зберігаємо: після входу він більше не потрібен
        return _run(["up", f"--auth-key={auth_key}", *_flags(s, routes)], 60)
    # Інтерактивний вхід: tailscale up чекає на підтвердження, тож запускаємо у фоні
    # і віддаємо посилання для входу, яке з'явиться у статусі.
    if DRY_RUN:
        return 0, "[dry-run] tailscale up"
    subprocess.Popen(["tailscale", "up", *_flags(s, routes)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    for _ in range(20):
        time.sleep(0.5)
        url = status().get("auth_url")
        if url:
            return 0, url
    return 0, "Запит на вхід надіслано; оновіть сторінку за кілька секунд"


def logout() -> tuple[int, str]:
    return _run(["logout"])


def ping(ip: str) -> tuple[int, str]:
    return _run(["ping", "--c=3", "--timeout=3s", ip], 20)


# ---------------------------------------------------------------- HTTPS через tailscale serve
HTTPS_PORT, WEBRTC_HTTPS_PORT = 443, 8443


def serve_status() -> dict:
    """Чи вмикнено HTTPS-доступ (tailscale serve) до веб-інтерфейсу."""
    if DRY_RUN:
        return {"https": False}
    code, out = _run(["serve", "status", "--json"], 8)
    try:
        web = (json.loads(out) or {}).get("Web") or {} if code == 0 else {}
    except json.JSONDecodeError:
        web = {}
    return {"https": any(k.endswith(f":{HTTPS_PORT}") for k in web),
            "webrtc_https": any(k.endswith(f":{WEBRTC_HTTPS_PORT}") for k in web)}


def serve_set(on: bool, web_port: int, webrtc_port: int) -> tuple[int, str]:
    """HTTPS-адреса https://<ім'я>.<tailnet>.ts.net з дійсним сертифікатом.
    Потрібна браузеру, щоб дати доступ до мікрофона (голос у динаміки)."""
    if on:
        c1, o1 = _run(["serve", "--bg", f"--https={HTTPS_PORT}", str(web_port)], 30)
        if c1 != 0:
            hint = ""
            if "https" in o1.lower() or "cert" in o1.lower():
                hint = ("\nУвімкніть HTTPS-сертифікати в admin console Tailscale: DNS → HTTPS Certificates "
                        "(і MagicDNS), потім спробуйте ще раз.")
            return c1, o1 + hint
        c2, o2 = _run(["serve", "--bg", f"--https={WEBRTC_HTTPS_PORT}", str(webrtc_port)], 30)
        return c2, o1 + "\n" + o2
    c1, o1 = _run(["serve", f"--https={HTTPS_PORT}", "off"], 15)
    c2, o2 = _run(["serve", f"--https={WEBRTC_HTTPS_PORT}", "off"], 15)
    return 0, (o1 + "\n" + o2).strip()
