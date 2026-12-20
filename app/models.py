"""Схеми налаштувань. Суворі обмеження полів не дають вписати у файли
конфігурації зайві рядки (наприклад, через символ нового рядка)."""
from typing import Literal, Optional
from pydantic import BaseModel, Field, field_validator, model_validator

NAME = r"^[a-zA-Z0-9_-]{1,32}$"
HOST = r"^[a-zA-Z0-9.:\-]{1,253}$"
DEVICE = r"^/dev/[a-zA-Z0-9_/\-.:+]{1,200}$"
HOSTNAME = r"^[a-zA-Z0-9][a-zA-Z0-9-]{0,62}$|^$"


class GcsEndpoint(BaseModel):
    name: str = Field(pattern=NAME)
    address: str = Field(pattern=HOST)
    port: int = Field(ge=1, le=65535)
    mode: Literal["normal", "server"] = "normal"


BAUDS = (57600, 115200, 230400, 460800, 500000, 921600, 1500000, 2000000)


class FlightController(BaseModel):
    name: str = Field(pattern=NAME)
    enabled: bool = True
    device: str = Field(pattern=DEVICE)
    baud: int = 921600
    flow_control: bool = False
    # те, що побачив автопошук: для підписів на сторінці стану
    sysid: Optional[int] = Field(None, ge=1, le=255)
    label: str = Field("", max_length=120)

    @field_validator("device")
    @classmethod
    def _dev(cls, v: str) -> str:
        if ".." in v:
            raise ValueError("Недопустимий шлях")
        return v

    @field_validator("baud")
    @classmethod
    def _baud(cls, v: int) -> int:
        if v not in BAUDS:
            raise ValueError(f"Швидкість має бути однією з {BAUDS}")
        return v


class MavlinkSettings(BaseModel):
    flight_controllers: list[FlightController] = Field(default_factory=list, max_length=6)
    tcp_server_port: int = Field(5760, ge=0, le=65535)  # 0 = вимкнено
    gcs_endpoints: list[GcsEndpoint] = Field(default_factory=list, max_length=8)

    @model_validator(mode="before")
    @classmethod
    def _migrate(cls, d):
        # старий формат: один політник у полях serial_device/baud
        if isinstance(d, dict) and "serial_device" in d and "flight_controllers" not in d:
            d = dict(d)
            d["flight_controllers"] = [{"name": "fc1", "device": d.pop("serial_device"),
                                        "baud": d.pop("baud", 921600),
                                        "flow_control": d.pop("flow_control", False)}]
        return d

    @model_validator(mode="after")
    def _unique(self):
        names = [f.name for f in self.flight_controllers] + [e.name for e in self.gcs_endpoints]
        if len(set(names)) != len(names) or "webui" in names:
            raise ValueError("Назви політників і наземних станцій мають бути унікальні (webui зарезервовано)")
        devs = [f.device for f in self.flight_controllers]
        if len(set(devs)) != len(devs):
            raise ValueError("Один порт вказано для двох політників")
        return self


class Camera(BaseModel):
    name: str = Field(pattern=NAME)
    enabled: bool = True
    type: Literal["csi", "usb", "rtsp"] = "csi"
    csi_id: int = Field(0, ge=0, le=3)
    device: str = Field("/dev/video0", pattern=DEVICE)
    url: str = ""
    width: int = Field(1280, ge=160, le=3840)
    height: int = Field(720, ge=120, le=2160)
    fps: int = Field(30, ge=1, le=120)
    bitrate_kbps: int = Field(2000, ge=100, le=20000)
    encoder: Literal["libx264", "h264_v4l2m2m"] = "h264_v4l2m2m"

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        if v and (not v.startswith(("rtsp://", "rtsps://")) or any(c in v for c in "\r\n\"' ")):
            raise ValueError("URL має починатися з rtsp:// і не містити пробілів та лапок")
        if "ПАРОЛЬ" in v:
            raise ValueError("Замініть ПАРОЛЬ у RTSP URL на справжній пароль камери")
        return v


class CameraSettings(BaseModel):
    cameras: list[Camera] = Field(default_factory=list, max_length=6)


class TailscaleSettings(BaseModel):
    hostname: str = Field("", pattern=HOSTNAME)
    ssh: bool = True          # Tailscale SSH: доступ до консолі Pi без відкритого порту 22
    accept_dns: bool = False  # не чіпати DNS на борту (стабільніше на LTE)


class TailscaleLogin(BaseModel):
    auth_key: str = Field("", pattern=r"^(tskey-[A-Za-z0-9-]{10,200})?$")


IFACE = r"^[a-zA-Z0-9_.\-]{1,15}$"
MAC = r"^[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}$"


class StaticLease(BaseModel):
    mac: str = Field(pattern=MAC)
    ip: str
    name: str = Field("", pattern=r"^[a-zA-Z0-9-]{0,32}$")


class RouterSettings(BaseModel):
    """Pi як маршрутизатор для мережі камер (LAN на окремому Ethernet-порту)."""
    enabled: bool = False
    interface: str = Field("eth0", pattern=IFACE)
    address: str = "192.168.144.1/24"      # адреса Pi в мережі камер
    dhcp: bool = True
    dhcp_start: str = "192.168.144.100"
    dhcp_end: str = "192.168.144.199"
    lease_hours: int = Field(24, ge=1, le=720)
    static_leases: list[StaticLease] = Field(default_factory=list, max_length=64)
    cameras_internet: bool = False          # пускати камери в інтернет (NAT)
    advertise_tailscale: bool = True        # доступ до камер з НС через Tailscale (subnet route)

    @model_validator(mode="after")
    def _check(self):
        import ipaddress as ia
        try:
            itf = ia.ip_interface(self.address)
        except ValueError:
            raise ValueError("Адреса має бути у форматі 192.168.144.1/24")
        net = itf.network
        if itf.version != 4 or not net.is_private or net.prefixlen < 16 or net.prefixlen > 30:
            raise ValueError("Потрібна приватна IPv4-мережа з маскою від /16 до /30")
        if itf.ip in (net.network_address, net.broadcast_address):
            raise ValueError("Адреса Pi не може бути адресою мережі або broadcast")

        def inside(ip: str, what: str):
            try:
                a = ia.ip_address(ip)
            except ValueError:
                raise ValueError(f"{what}: невірна IP-адреса")
            if a not in net or a in (net.network_address, net.broadcast_address):
                raise ValueError(f"{what}: {ip} не належить мережі {net}")
            return a

        if self.dhcp:
            a, b = inside(self.dhcp_start, "Початок DHCP"), inside(self.dhcp_end, "Кінець DHCP")
            if a > b:
                raise ValueError("Початок діапазону DHCP більший за кінець")
            if a <= itf.ip <= b:
                raise ValueError("Адреса Pi потрапляє в діапазон DHCP")
        seen_ip, seen_mac = set(), set()
        for l in self.static_leases:
            if inside(l.ip, f"Закріплена адреса {l.mac}") == itf.ip:
                raise ValueError(f"{l.ip} — це адреса самого Pi")
            if l.ip in seen_ip or l.mac.lower() in seen_mac:
                raise ValueError(f"Дублікат у закріплених адресах: {l.ip} / {l.mac}")
            seen_ip.add(l.ip); seen_mac.add(l.mac.lower())
        return self

    @property
    def network(self) -> str:
        import ipaddress as ia
        return str(ia.ip_interface(self.address).network)

    @property
    def ip(self) -> str:
        return self.address.split("/")[0]


class PasswordChange(BaseModel):
    old_password: str
    new_password: str = Field(min_length=8, max_length=128)


class Login(BaseModel):
    password: str = Field(max_length=128)


class Settings(BaseModel):
    mavlink: MavlinkSettings = Field(default_factory=lambda: MavlinkSettings(
        gcs_endpoints=[GcsEndpoint(name="gcs", address="0.0.0.0", port=14550, mode="server")]))
    cameras: CameraSettings = Field(default_factory=lambda: CameraSettings(
        cameras=[Camera(name="cam1", type="csi")]))
    tailscale: TailscaleSettings = Field(default_factory=TailscaleSettings)
    router: RouterSettings = Field(default_factory=RouterSettings)
    password_hash: str = ""
    telemetry_port: Optional[int] = 14555
