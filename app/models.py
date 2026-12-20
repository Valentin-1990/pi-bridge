"""Схеми налаштувань. Суворі обмеження полів не дають вписати у файли
конфігурації зайві рядки (наприклад, через символ нового рядка)."""
from typing import Literal, Optional
from pydantic import BaseModel, Field, field_validator

NAME = r"^[a-zA-Z0-9_-]{1,32}$"
HOST = r"^[a-zA-Z0-9.:\-]{1,253}$"
DEVICE = r"^/dev/[a-zA-Z0-9_/\-.]{1,64}$"
B64KEY = r"^[A-Za-z0-9+/]{42,43}=?$"


class GcsEndpoint(BaseModel):
    name: str = Field(pattern=NAME)
    address: str = Field(pattern=HOST)
    port: int = Field(ge=1, le=65535)
    mode: Literal["normal", "server"] = "normal"


class MavlinkSettings(BaseModel):
    serial_device: str = Field("/dev/serial0", pattern=DEVICE)
    baud: Literal[57600, 115200, 230400, 460800, 500000, 921600, 1500000] = 921600
    flow_control: bool = False
    tcp_server_port: int = Field(5760, ge=0, le=65535)  # 0 = вимкнено
    gcs_endpoints: list[GcsEndpoint] = Field(default_factory=list, max_length=8)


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
        return v


class CameraSettings(BaseModel):
    cameras: list[Camera] = Field(default_factory=list, max_length=6)


class VpnSettings(BaseModel):
    enabled: bool = False
    address: str = Field("10.8.0.2/24", pattern=r"^[0-9a-fA-F.:]+/\d{1,3}$")
    listen_port: int = Field(0, ge=0, le=65535)
    peer_public_key: str = ""
    peer_endpoint: str = Field("", pattern=r"^([a-zA-Z0-9.\-]+|\[[0-9a-fA-F:]+\]):\d{1,5}$|^$")
    allowed_ips: str = Field("10.8.0.0/24", pattern=r"^[0-9a-fA-F.:/, ]+$")
    keepalive: int = Field(25, ge=0, le=3600)
    mtu: int = Field(1380, ge=1100, le=1500)

    @field_validator("peer_public_key")
    @classmethod
    def _key(cls, v: str) -> str:
        import re
        if v and not re.match(B64KEY, v):
            raise ValueError("Невірний формат публічного ключа WireGuard")
        return v


class PasswordChange(BaseModel):
    old_password: str
    new_password: str = Field(min_length=8, max_length=128)


class Login(BaseModel):
    password: str = Field(max_length=128)


class Settings(BaseModel):
    mavlink: MavlinkSettings = Field(default_factory=lambda: MavlinkSettings(
        gcs_endpoints=[GcsEndpoint(name="gcs", address="10.8.0.1", port=14550)]))
    cameras: CameraSettings = Field(default_factory=lambda: CameraSettings(
        cameras=[Camera(name="cam1", type="csi")]))
    vpn: VpnSettings = Field(default_factory=VpnSettings)
    vpn_private_key: str = ""
    password_hash: str = ""
    telemetry_port: Optional[int] = 14555
