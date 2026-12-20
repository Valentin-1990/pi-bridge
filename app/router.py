"""Pi як маршрутизатор мережі камер.

  камери ── комутатор ── eth0 (LAN, напр. 192.168.144.1/24, DHCP)
                          Pi ── uplink (LTE-модем / Wi-Fi) ── інтернет ── Tailscale ── НС

* NetworkManager: статична адреса на LAN-інтерфейсі (з'єднання «pibridge-lan»).
* dnsmasq: DHCP для камер (окрема служба pi-bridge-dnsmasq, свій конфіг).
* nftables: таблиця inet pibridge — NAT для камер в інтернет або заборона виходу.
* Tailscale: оголошення мережі камер (subnet route), щоб НС бачила камери напряму.
"""
import ipaddress
import json
import os
import re
import socket
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .config import BASE, DRY_RUN, atomic_write
from .models import RouterSettings
from .services import _run

NM_CON = "pibridge-lan"
LEASES = Path("/var/lib/pi-bridge/dnsmasq.leases") if not DRY_RUN else BASE / "dnsmasq.leases"
DNSMASQ_CONF = BASE / "dnsmasq.conf"
NFT_CONF = BASE / "router.nft"
SYSCTL_CONF = Path("/etc/sysctl.d/90-pi-bridge.conf") if not DRY_RUN else BASE / "sysctl.conf"
DNSMASQ_UNIT = "pi-bridge-dnsmasq.service"
NFT_UNIT = "pi-bridge-router.service"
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
     "addr_info": [{"family": "inet", "local": "192.168.144.1", "prefixlen": 24}]},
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


def check_conflicts(r: RouterSettings, force: bool, current: RouterSettings | None = None) -> str | None:
    """Повертає текст проблеми або None. current — чинні налаштування: адресу, яку поставив
    сам pi-bridge (наприклад, на старому LAN-порту), за конфлікт не вважаємо."""
    ours = (current.interface, current.address) if current and current.enabled else None
    ifs = {i["name"]: i for i in interfaces()}
    if r.interface not in ifs:
        return f"Інтерфейсу {r.interface} немає"
    i = ifs[r.interface]
    if i["kind"] in ("wifi", "lte", "tailscale"):
        return f"{r.interface} ({i['kind']}) не підходить для мережі камер — потрібен Ethernet"
    net = ipaddress.ip_network(r.network)
    for other in ifs.values():
        if other["name"] == r.interface:
            continue
        for a in other["ipv4"]:
            if ours == (other["name"], a):
                continue
            if ipaddress.ip_interface(a).network.overlaps(net):
                return (f"Мережа {net} перетинається з {a} на {other['name']}. "
                        f"Оберіть іншу підмережу (напр. 192.168.150.1/24)")
    if i["uplink"] and not force:
        return (f"Через {r.interface} зараз іде інтернет (маршрут за замовчуванням). "
                f"Якщо зробити його мережею камер, Pi може втратити інтернет і Tailscale.")
    return None


# ---------------------------------------------------------------- конфіги
def dnsmasq_conf(r: RouterSettings) -> str:
    net = ipaddress.ip_network(r.network)
    out = ["# Згенеровано pi-bridge", f"interface={r.interface}", "bind-dynamic", "except-interface=lo",
           f"dhcp-leasefile={LEASES}",
           # НЕ authoritative: якщо порт камер випадково ввімкнуть у домашню мережу, Pi не
           # відхилятиме (NAK) чужі оренди і не зламає адреси домашнім пристроям
           f"dhcp-range={r.dhcp_start},{r.dhcp_end},{net.netmask},{r.lease_hours}h",
           f"dhcp-option=option:router,{r.ip}"]
    if r.cameras_internet:
        out += [f"dhcp-option=option:dns-server,{r.ip}", "domain-needed", "bogus-priv"]
    else:
        out += ["port=0"]  # без DNS: камерам в інтернет не можна
    for l in r.static_leases:
        out.append(f"dhcp-host={l.mac.lower()},{l.ip}" + (f",{l.name}" if l.name else "") + ",infinite")
    return "\n".join(out) + "\n"


def nft_conf(r: RouterSettings) -> str:
    head = "# Згенеровано pi-bridge\ntable inet pibridge\ndelete table inet pibridge\n"
    if not r.enabled:
        return head
    lan = r.interface
    body = [f"table inet pibridge {{",
            "  chain forward {",
            "    type filter hook forward priority filter; policy accept;"]
    if not r.cameras_internet:
        body.append(f'    iifname "{lan}" oifname != {{ "{lan}", "tailscale0" }} drop  # камерам — без інтернету')
    body += ["  }", "  chain postrouting {", "    type nat hook postrouting priority srcnat; policy accept;"]
    if r.cameras_internet:
        body.append(f'    ip saddr {r.network} oifname != {{ "{lan}", "tailscale0" }} masquerade')
    body += ["  }", "}"]
    return head + "\n".join(body) + "\n"


SYSCTL = "net.ipv4.ip_forward = 1\nnet.ipv6.conf.all.forwarding = 1\n"


# ---------------------------------------------------------------- застосування
def _nm_apply(r: RouterSettings) -> list[tuple[int, str]]:
    steps = []
    code, out = _run(["nmcli", "-t", "-f", "NAME", "connection", "show"], 10)
    exists = NM_CON in out.splitlines() if not DRY_RUN else False
    props = ["ipv4.method", "manual", "ipv4.addresses", r.address, "ipv4.gateway", "",
             "ipv4.never-default", "yes", "ipv6.method", "disabled",
             "connection.autoconnect", "yes", "connection.autoconnect-priority", "100"]
    if exists:
        steps.append(_run(["nmcli", "connection", "modify", NM_CON, "connection.interface-name", r.interface, *props]))
    else:
        steps.append(_run(["nmcli", "connection", "add", "type", "ethernet", "con-name", NM_CON,
                           "ifname", r.interface, *props]))
    steps.append(_run(["nmcli", "connection", "up", NM_CON], 30))
    return steps


def apply(r: RouterSettings) -> tuple[int, str]:
    log: list[tuple[int, str]] = []
    if r.enabled:
        atomic_write(SYSCTL_CONF, SYSCTL)
        log.append(_run(["sysctl", "-p", str(SYSCTL_CONF)]))
        log += _nm_apply(r)
        if r.dhcp:
            LEASES.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(DNSMASQ_CONF, dnsmasq_conf(r))
            log.append(_run(["systemctl", "enable", DNSMASQ_UNIT]))
            log.append(_run(["systemctl", "restart", DNSMASQ_UNIT]))
        else:
            log.append(_run(["systemctl", "disable", "--now", DNSMASQ_UNIT]))
    else:
        log.append(_run(["systemctl", "disable", "--now", DNSMASQ_UNIT]))
        log.append(_run(["nmcli", "connection", "down", NM_CON]))
        log.append(_run(["nmcli", "connection", "modify", NM_CON, "connection.autoconnect", "no"]))
        log.append(_run(["nmcli", "device", "connect", r.interface], 30))
    atomic_write(NFT_CONF, nft_conf(r))
    log.append(_run(["nft", "-f", str(NFT_CONF)]))
    # помилки «з'єднання не існує» при вимкненні не критичні
    bad = [x for x in log if x[0] != 0 and not (not r.enabled and "pibridge-lan" in x[1])]
    return (1 if bad else 0), "\n".join(o for _, o in log if o)


# ---------------------------------------------------------------- пристрої в мережі
def leases() -> list[dict]:
    if DRY_RUN:
        now = int(time.time())
        return [{"expires": now + 80000, "mac": "4c:bd:8f:12:34:56", "ip": "192.168.144.101", "hostname": "IPC"},
                {"expires": 0, "mac": "bc:ad:28:aa:bb:01", "ip": "192.168.144.20", "hostname": "cam-front"}]
    res = []
    try:
        for line in LEASES.read_text().splitlines():
            f = line.split()
            if len(f) >= 4:
                res.append({"expires": int(f[0]), "mac": f[1].lower(), "ip": f[2],
                            "hostname": "" if f[3] == "*" else f[3]})
    except (OSError, ValueError):
        pass
    return res


def neighbours(iface: str) -> list[dict]:
    if DRY_RUN:
        return [{"dst": "192.168.144.101", "lladdr": "4c:bd:8f:12:34:56", "state": ["REACHABLE"]},
                {"dst": "192.168.144.20", "lladdr": "bc:ad:28:aa:bb:01", "state": ["STALE"]},
                {"dst": "192.168.144.25", "lladdr": "a0:3e:6b:00:11:22", "state": ["REACHABLE"]}]
    code, out = _run(["ip", "-j", "-4", "neigh", "show", "dev", iface], 5)
    try:
        return [n for n in json.loads(out) if n.get("lladdr")] if code == 0 else []
    except json.JSONDecodeError:
        return []


def _kick_arp(r: RouterSettings):
    """Порожній UDP-пакет на кожну адресу змушує ядро зробити ARP-запит.
    Хто відповів — з'явиться в таблиці сусідів (ip neigh). Без root і без ping."""
    net = ipaddress.ip_network(r.network)
    if net.num_addresses > 1024:
        return
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setblocking(False)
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


def devices(r: RouterSettings, deep: bool = False) -> list[dict]:
    """Список пристроїв у мережі камер. deep=True — активний пошук (ARP + ONVIF + порти)."""
    onvif = {}
    if deep and not DRY_RUN:
        with ThreadPoolExecutor(2) as ex:
            f_onvif = ex.submit(onvif_discover, r.ip)
            ex.submit(_kick_arp, r).result()
            onvif = f_onvif.result()
    if DRY_RUN and deep:
        onvif = {"192.168.144.101": {"onvif": True, "model": "DS-2CD2043G2-I", "name": "HIKVISION", "onvif_url": "http://192.168.144.101/onvif/device_service"},
                 "192.168.144.20": {"onvif": True, "model": "IPC-HFW2431S", "name": "Dahua", "onvif_url": ""}}
    by_ip: dict[str, dict] = {}
    static = {l.mac.lower(): l for l in r.static_leases}
    for l in leases():
        by_ip[l["ip"]] = {"ip": l["ip"], "mac": l["mac"], "hostname": l["hostname"], "dhcp": True,
                          "lease_expires_s": max(0, l["expires"] - int(time.time())) if l["expires"] else None}
    for n in neighbours(r.interface):
        d = by_ip.setdefault(n["dst"], {"ip": n["dst"], "mac": n["lladdr"].lower(), "hostname": "", "dhcp": False})
        d["online"] = any(s in ("REACHABLE", "STALE", "DELAY", "PROBE") for s in n.get("state", []))
    for ip, o in onvif.items():
        by_ip.setdefault(ip, {"ip": ip, "mac": "", "hostname": "", "dhcp": False}).update(o, online=True)
    net = ipaddress.ip_network(r.network)
    res = [d for d in by_ip.values() if ipaddress.ip_address(d["ip"]) in net and d["ip"] != r.ip]
    for d in res:
        d["static"] = d.get("mac") in static
        if d["static"]:
            d["static_name"] = static[d["mac"]].name
    if deep:
        if DRY_RUN:
            fake = {"192.168.144.101": ["RTSP:554", "HTTP:80"], "192.168.144.20": ["RTSP:554", "HTTP:80", "SDK:8000"],
                    "192.168.144.25": ["RTSP:8554", "HTTP:80"]}
            for d in res:
                d["ports"] = fake.get(d["ip"], [])
        else:
            with ThreadPoolExecutor(16) as ex:
                for d, p in zip(res, ex.map(lambda d: _ports(d["ip"]), res)):
                    d["ports"] = p
    return sorted(res, key=lambda d: ipaddress.ip_address(d["ip"]))
