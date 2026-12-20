"""Додаткові IP-адреси на порту (LAN alias) і пошук камер у цих підмережах.

Камери зі статичними адресами з різних підмереж (192.168.144.x, 192.168.1.x, ...) підключені до
одного порту Pi через комутатор. Pi отримує на цьому порту по адресі в кожній підмережі й бачить
усі камери напряму. Основна адреса (DHCP від роутера) не змінюється.

Адреси додаються в профіль NetworkManager цього порту і застосовуються через `nmcli device reapply`,
без розриву з'єднання. Pi не роздає адрес (DHCP-сервера немає) і не робить NAT.
"""
import ipaddress
import json
import os
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .config import BASE, DRY_RUN, atomic_write
from .models import NetworkSettings
from .services import _run

SYSCTL_CONF = Path("/etc/sysctl.d/90-pi-bridge.conf") if not DRY_RUN else BASE / "sysctl.conf"
SYSCTL = "net.ipv4.ip_forward = 1\nnet.ipv6.conf.all.forwarding = 1\n"  # для Tailscale subnet route
PROFILE_PREFIX = "pibridge-"


CAMERA_PORTS = {554: "RTSP", 8554: "RTSP", 80: "HTTP", 443: "HTTPS", 8000: "SDK"}


# ---------------------------------------------------------------- інтерфейси
def _kind(name: str, info: dict) -> str:
    if name.startswith("tailscale"):
        return "tailscale"
    if name.startswith(("wlan", "wl")):
        return "wifi"
    try:
        drv = os.path.basename(os.readlink(f"/sys/class/net/{name}/device/driver"))
    except OSError:
        drv = ""
    if name.startswith(("wwan", "ppp")) or drv in ("qmi_wwan", "cdc_mbim", "huawei_cdc_ncm"):
        return "lte"
    if name.startswith("usb") or drv in ("cdc_ether", "rndis_host", "cdc_ncm", "ipheth"):
        return "usb-net"   # LTE-модем у режимі HiLink/RNDIS, телефон-модем
    if info.get("link_type") == "ether":
        return "ethernet"
    return info.get("link_type", "?")


_FAKE_IF = [
    {"ifname": "eth0", "operstate": "UP", "link_type": "ether", "address": "dc:a6:32:11:22:33",
     "addr_info": [{"family": "inet", "local": "192.168.0.57", "prefixlen": 24},
                   {"family": "inet", "local": "192.168.144.200", "prefixlen": 24}]},
    {"ifname": "wlan0", "operstate": "DOWN", "link_type": "ether", "address": "dc:a6:32:11:22:34", "addr_info": []},
    {"ifname": "usb0", "operstate": "UP", "link_type": "ether", "address": "0c:5b:8f:27:9a:64",
     "addr_info": [{"family": "inet", "local": "192.168.8.100", "prefixlen": 24}]},
    {"ifname": "tailscale0", "operstate": "UNKNOWN", "link_type": "none", "addr_info": [{"family": "inet", "local": "100.101.12.7", "prefixlen": 32}]},
]


def default_route_devs() -> list[str]:
    if DRY_RUN:
        return ["usb0"]
    code, out = _run(["ip", "-j", "route", "show", "default"], 5)
    try:
        return [r["dev"] for r in json.loads(out)] if code == 0 else []
    except (json.JSONDecodeError, KeyError):
        return []


def interfaces() -> list[dict]:
    if DRY_RUN:
        raw = _FAKE_IF
    else:
        code, out = _run(["ip", "-j", "addr"], 5)
        raw = json.loads(out) if code == 0 else []
    uplinks = default_route_devs()
    res = []
    for i in raw:
        name = i.get("ifname", "")
        if name == "lo":
            continue
        res.append({
            "name": name, "kind": _kind(name, i), "state": i.get("operstate", "?"), "mac": i.get("address", ""),
            "ipv4": [f"{a['local']}/{a['prefixlen']}" for a in i.get("addr_info", []) if a.get("family") == "inet"],
            "uplink": name in uplinks,
        })
    return res


def check_conflicts(new: NetworkSettings, old: NetworkSettings) -> str | None:
    """Аліас не повинен перетинатися з мережею ІНШОГО інтерфейсу (наприклад, Wi-Fi у тій самій
    підмережі): тоді незрозуміло, куди йдуть пакети. Наші ж попередні аліаси не рахуємо."""
    ifs = {i["name"]: i for i in interfaces()}
    ours = {(a.interface, a.address) for a in old.aliases}
    for a in new.aliases:
        if a.interface not in ifs:
            return f"Інтерфейсу {a.interface} немає"
        if ifs[a.interface]["kind"] in ("tailscale", "lte"):
            return f"{a.interface}: на цей інтерфейс аліаси не додаються"
        net = ipaddress.ip_network(a.network)
        for other in ifs.values():
            if other["name"] == a.interface or other["kind"] == "tailscale":
                continue
            for addr in other["ipv4"]:
                if (other["name"], addr) in ours:
                    continue
                if ipaddress.ip_interface(addr).network.overlaps(net):
                    return (f"{a.address}: підмережа {net} уже є на {other['name']} ({addr}). "
                            f"Одна підмережа на двох портах — пакети підуть не туди")
    return None


# ---------------------------------------------------------------- NetworkManager
def _profile_for(iface: str) -> tuple[str | None, bool]:
    """Профіль NetworkManager цього порту: (назва, чи активний зараз)."""
    code, out = _run(["nmcli", "-g", "GENERAL.CONNECTION", "device", "show", iface], 10)
    name = out.strip() if code == 0 else ""
    if name and name != "--":
        return name, True
    code, out = _run(["nmcli", "-t", "-f", "NAME,DEVICE", "connection", "show"], 10)
    for line in out.splitlines() if code == 0 else []:
        n = line.rsplit(":", 1)[0].replace("\\:", ":")
        c2, ifn = _run(["nmcli", "-g", "connection.interface-name", "connection", "show", n], 10)
        if c2 == 0 and ifn.strip() == iface:
            return n, False
    return None, False


def _profile_addresses(name: str) -> list[str]:
    code, out = _run(["nmcli", "-g", "ipv4.addresses", "connection", "show", name], 10)
    return [a.strip() for a in out.split(",") if a.strip()] if code == 0 else []


def apply(new: NetworkSettings, old: NetworkSettings) -> tuple[int, str]:
    log: list[tuple[int, str]] = []
    if any(a.advertise for a in new.aliases):
        atomic_write(SYSCTL_CONF, SYSCTL)
        log.append(_run(["sysctl", "-p", str(SYSCTL_CONF)]))
    ifaces = sorted({a.interface for a in new.aliases} | {a.interface for a in old.aliases})
    for iface in ifaces:
        want = [a.address for a in new.aliases if a.interface == iface]
        was = {a.address for a in old.aliases if a.interface == iface}
        if DRY_RUN:
            log.append(_run(["nmcli", "connection", "modify", f"<профіль {iface}>", "ipv4.addresses", ", ".join(want)]))
            log.append(_run(["nmcli", "device", "reapply", iface]))
            continue
        name, active = _profile_for(iface)
        if name is None:
            if not want:
                continue
            # профілю немає (порт ще не використовувався) — створюємо: DHCP + наші адреси
            name = PROFILE_PREFIX + iface
            log.append(_run(["nmcli", "connection", "add", "type", "ethernet", "con-name", name, "ifname", iface,
                             "ipv4.method", "auto", "ipv6.method", "auto"]))
        # чужі адреси (задані користувачем вручну) не чіпаємо: прибираємо лише свої старі
        keep = [x for x in _profile_addresses(name) if x not in was and x not in want]
        props = ["ipv4.addresses", ", ".join(keep + want)]
        method_out = _run(["nmcli", "-g", "ipv4.method", "connection", "show", name], 10)[1].strip()
        if want and method_out == "auto":
            # Без DHCP-сервера (на борту, порт лише до камер) профіль не повинен «падати» через 45 с:
            # чекаємо DHCP безстроково, а аліаси працюють одразу.
            props += ["ipv4.dhcp-timeout", "infinity", "ipv4.may-fail", "yes"]
        if method_out == "disabled" and want:
            props += ["ipv4.method", "manual"]
        if method_out == "manual" and not (keep + want):
            props += ["ipv4.method", "disabled"]  # manual без жодної адреси NetworkManager не прийме
        log.append(_run(["nmcli", "connection", "modify", name, *props]))
        if active:
            log.append(_run(["nmcli", "device", "reapply", iface], 30))
        else:
            c, o = _run(["nmcli", "connection", "up", name], 30)
            log.append((0, f"{iface}: збережено; застосується, коли порт підключиться" if c else o))
    bad = [x for x in log if x[0] != 0]
    return (1 if bad else 0), "\n".join(o for _, o in log if o)


def alias_status(s: NetworkSettings) -> list[dict]:
    ifs = {i["name"]: i for i in interfaces()}
    return [{"interface": a.interface, "address": a.address, "label": a.label, "advertise": a.advertise,
             "network": a.network,
             "active": a.address in ifs.get(a.interface, {}).get("ipv4", []),
             "link": ifs.get(a.interface, {}).get("state", "відсутній")} for a in s.aliases]


# ---------------------------------------------------------------- пошук пристроїв
def neighbours(iface: str) -> list[dict]:
    if DRY_RUN:
        return [{"dst": "192.168.1.64", "lladdr": "4c:bd:8f:12:34:56", "state": ["REACHABLE"]},
                {"dst": "192.168.1.108", "lladdr": "bc:ad:28:aa:bb:01", "state": ["STALE"]},
                {"dst": "192.168.144.25", "lladdr": "a0:3e:6b:00:11:22", "state": ["REACHABLE"]},
                {"dst": "192.168.0.1", "lladdr": "f4:f2:6d:00:00:01", "state": ["REACHABLE"]}]
    code, out = _run(["ip", "-j", "-4", "neigh", "show", "dev", iface], 5)
    try:
        return [n for n in json.loads(out) if n.get("lladdr")] if code == 0 else []
    except json.JSONDecodeError:
        return []


def _kick_arp(networks: list[str]):
    """Порожній UDP-пакет на кожну адресу змушує ядро зробити ARP-запит.
    Хто відповів — з'явиться в таблиці сусідів (ip neigh). Без root і без ping."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setblocking(False)
    for n in networks:
        net = ipaddress.ip_network(n)
        if net.num_addresses > 1024:
            continue
        for h in net.hosts():
            try:
                s.sendto(b"", (str(h), 9))
            except OSError:
                pass
    s.close()
    time.sleep(2.0)


def _ports(ip: str) -> list[str]:
    found = []
    for port, name in CAMERA_PORTS.items():
        try:
            with socket.create_connection((ip, port), timeout=0.5):
                found.append(f"{name}:{port}")
        except OSError:
            pass
    return found


PROBE = """<?xml version="1.0" encoding="UTF-8"?>
<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing" xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" xmlns:dn="http://www.onvif.org/ver10/network/wsdl">
<e:Header><w:MessageID>uuid:{id}</w:MessageID><w:To e:mustUnderstand="true">urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To><w:Action e:mustUnderstand="true">http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action></e:Header>
<e:Body><d:Probe><d:Types>dn:NetworkVideoTransmitter</d:Types></d:Probe></e:Body></e:Envelope>"""


def onvif_discover(local_ip: str, wait: float = 2.5) -> dict[str, dict]:
    """ONVIF WS-Discovery: більшість IP-камер відповідає на цей запит назвою моделі."""
    found: dict[str, dict] = {}
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind((local_ip, 0))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(local_ip))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        s.sendto(PROBE.format(id=uuid.uuid4()).encode(), ("239.255.255.250", 3702))
        s.settimeout(0.3)
        end = time.time() + wait
        while time.time() < end:
            try:
                data, (ip, _) = s.recvfrom(65535)
            except socket.timeout:
                continue
            txt = data.decode("utf-8", "replace")
            scopes = " ".join(re.findall(r"<[^>]*Scopes[^>]*>([^<]*)<", txt))
            xaddr = re.search(r"<[^>]*XAddrs[^>]*>([^<\s]*)", txt)

            def scope(k):
                m = re.search(rf"onvif://www\.onvif\.org/{k}/(\S+)", scopes)
                from urllib.parse import unquote
                return unquote(m.group(1)).replace("_", " ")[:60] if m else ""
            found[ip] = {"onvif": True, "model": scope("hardware"), "name": scope("name"),
                         "onvif_url": xaddr.group(1)[:200] if xaddr else ""}
        s.close()
    except OSError:
        pass
    return found


def devices(s: NetworkSettings, deep: bool = False) -> list[dict]:
    """Пристрої в підмережах аліасів. deep=True — активний пошук (ARP + ONVIF + порти)."""
    if not s.aliases:
        return []
    nets = [ipaddress.ip_network(a.network) for a in s.aliases]
    own = {a.ip for a in s.aliases}
    onvif: dict[str, dict] = {}
    if deep and not DRY_RUN:
        with ThreadPoolExecutor(len(s.aliases) + 1) as ex:
            futs = [ex.submit(onvif_discover, a.ip) for a in s.aliases]
            ex.submit(_kick_arp, [a.network for a in s.aliases]).result()
            for f in futs:
                onvif.update(f.result())
    if DRY_RUN and deep:
        onvif = {"192.168.1.64": {"onvif": True, "model": "DS-2CD2043G2-I", "name": "HIKVISION", "onvif_url": ""},
                 "192.168.1.108": {"onvif": True, "model": "IPC-HFW2431S", "name": "Dahua", "onvif_url": ""}}
    by_ip: dict[str, dict] = {}
    for iface in sorted({a.interface for a in s.aliases}):
        for n in neighbours(iface):
            by_ip[n["dst"]] = {"ip": n["dst"], "mac": n["lladdr"].lower(), "interface": iface,
                               "online": any(x in ("REACHABLE", "STALE", "DELAY", "PROBE") for x in n.get("state", []))}
    for ip, o in onvif.items():
        by_ip.setdefault(ip, {"ip": ip, "mac": "", "online": True}).update(o)
    res = [d for d in by_ip.values()
           if d["ip"] not in own and any(ipaddress.ip_address(d["ip"]) in n for n in nets)]
    for d in res:
        a = next(a for a in s.aliases if ipaddress.ip_address(d["ip"]) in ipaddress.ip_network(a.network))
        d["subnet"] = a.network
        d["subnet_label"] = a.label
    if deep:
        if DRY_RUN:
            fake = {"192.168.1.64": ["RTSP:554", "HTTP:80"], "192.168.1.108": ["RTSP:554", "HTTP:80", "SDK:8000"],
                    "192.168.144.25": ["RTSP:8554", "HTTP:80"]}
            for d in res:
                d["ports"] = fake.get(d["ip"], [])
        else:
            with ThreadPoolExecutor(16) as ex:
                for d, p in zip(res, ex.map(lambda d: _ports(d["ip"]), res)):
                    d["ports"] = p
    return sorted(res, key=lambda d: ipaddress.ip_address(d["ip"]))
