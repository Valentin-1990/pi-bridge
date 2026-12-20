"""Генерація конфігураційних файлів для mavlink-router, MediaMTX і WireGuard."""
import json

from .models import Camera, Settings


def mavlink_router_conf(s: Settings) -> str:
    m = s.mavlink
    out = [
        "# Згенеровано pi-bridge. Ручні зміни буде перезаписано.",
        "[General]",
        f"TcpServerPort={m.tcp_server_port}",
        "ReportStats=false",
        "MavlinkDialect=auto",
        "",
        "[UartEndpoint fc]",
        f"Device={m.serial_device}",
        f"Baud={m.baud}",
        f"FlowControl={'true' if m.flow_control else 'false'}",
        "",
    ]
    for ep in m.gcs_endpoints:
        out += [f"[UdpEndpoint {ep.name}]"]
        if ep.mode == "server":
            out += ["Mode=Server", "Address=0.0.0.0", f"Port={ep.port}", ""]
        else:
            out += ["Mode=Normal", f"Address={ep.address}", f"Port={ep.port}", ""]
    if s.telemetry_port:
        out += ["# Локальний вихід для веб-інтерфейсу (телеметрія на сторінці стану)",
                "[UdpEndpoint webui]", "Mode=Normal", "Address=127.0.0.1",
                f"Port={s.telemetry_port}", ""]
    return "\n".join(out)


def _q(v: str) -> str:
    # JSON-рядок є коректним YAML-рядком; так немає ризику зламати YAML.
    return json.dumps(v, ensure_ascii=False)


def _camera_path(c: Camera) -> list[str]:
    lines = [f"  {c.name}:"]
    if c.type == "csi":
        lines += [
            "    source: rpiCamera",
            f"    rpiCameraCamID: {c.csi_id}",
            f"    rpiCameraWidth: {c.width}",
            f"    rpiCameraHeight: {c.height}",
            f"    rpiCameraFPS: {c.fps}",
            f"    rpiCameraBitrate: {c.bitrate_kbps * 1000}",
            f"    rpiCameraIDRPeriod: {c.fps}",
        ]
    elif c.type == "usb":
        enc = (f"-c:v h264_v4l2m2m -b:v {c.bitrate_kbps}k"
               if c.encoder == "h264_v4l2m2m"
               else f"-c:v libx264 -preset ultrafast -tune zerolatency -b:v {c.bitrate_kbps}k")
        cmd = (f"ffmpeg -nostdin -f v4l2 -framerate {c.fps} -video_size {c.width}x{c.height} "
               f"-i {c.device} -pix_fmt yuv420p {enc} -g {c.fps} -bf 0 "
               f"-f rtsp rtsp://localhost:$RTSP_PORT/$MTX_PATH")
        lines += [f"    runOnInit: {_q(cmd)}", "    runOnInitRestart: yes"]
    else:  # rtsp (IP-камера)
        lines += [f"    source: {_q(c.url)}", "    rtspTransport: tcp", "    sourceOnDemand: yes"]
    return lines


def mediamtx_conf(s: Settings) -> str:
    out = [
        "# Згенеровано pi-bridge. Ручні зміни буде перезаписано.",
        "logLevel: info",
        "rtsp: yes", "rtspAddress: :8554", "rtspTransports: [tcp, udp]",
        "webrtc: yes", "webrtcAddress: :8889",
        "hls: no", "rtmp: no", "srt: yes", "srtAddress: :8890",
        "api: yes", "apiAddress: 127.0.0.1:9997",
        "paths:",
    ]
    cams = [c for c in s.cameras.cameras if c.enabled]
    for c in cams:
        out += _camera_path(c)
    if not cams:
        out += ["  all_others:"]
    return "\n".join(out) + "\n"


def wireguard_conf(s: Settings) -> str:
    v = s.vpn
    out = ["# Згенеровано pi-bridge.", "[Interface]",
           f"PrivateKey = {s.vpn_private_key}", f"Address = {v.address}", f"MTU = {v.mtu}"]
    if v.listen_port:
        out.append(f"ListenPort = {v.listen_port}")
    out += ["", "[Peer]", f"PublicKey = {v.peer_public_key}", f"AllowedIPs = {v.allowed_ips}"]
    if v.peer_endpoint:
        out.append(f"Endpoint = {v.peer_endpoint}")
    if v.keepalive:
        out.append(f"PersistentKeepalive = {v.keepalive}")
    return "\n".join(out) + "\n"
