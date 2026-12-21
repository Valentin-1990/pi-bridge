"""Генерація конфігураційних файлів для mavlink-router і MediaMTX."""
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
    ]
    for fc in m.flight_controllers:
        if not fc.enabled:
            continue
        out += [f"# {fc.label}" if fc.label else f"# політник {fc.name}",
                f"[UartEndpoint {fc.name}]", f"Device={fc.device}", f"Baud={fc.baud}",
                f"FlowControl={'true' if fc.flow_control else 'false'}", ""]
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
               f"-f rtsp -rtsp_transport tcp rtsp://localhost:$RTSP_PORT/$MTX_PATH")
        lines += [f"    runOnInit: {_q(cmd)}", "    runOnInitRestart: yes"]
    else:  # rtsp (IP-камера)
        # Камера в локальній мережі: тягнемо потік постійно — НС підключається миттєво,
        # а стан «є відео / немає» у веб-інтерфейсі відповідає дійсності.
        lines += [f"    source: {_q(c.url)}", "    rtspTransport: tcp"]
    return lines


def mediamtx_conf(s: Settings) -> str:
    pt = s.cameras.ports
    out = [
        "# Згенеровано pi-bridge. Ручні зміни буде перезаписано.",
        "logLevel: info",
        # RTSP лише по TCP: надійніше через LTE/Tailscale і не займає UDP-порти 8000/8001
        "rtsp: yes", f"rtspAddress: :{pt.rtsp}", "rtspTransports: [tcp]",
        "webrtc: yes", f"webrtcAddress: :{pt.webrtc}", f"webrtcLocalUDPAddress: :{pt.webrtc_udp}",
        "hls: no", "rtmp: no",
        *(["srt: yes", f"srtAddress: :{pt.srt}"] if pt.srt else ["srt: no"]),
        "api: yes", f"apiAddress: 127.0.0.1:{pt.api}",
        *_auth(s),
        "paths:",
    ]
    cams = [c for c in s.cameras.cameras if c.enabled]
    for c in cams:
        out += _camera_path(c)
    a = s.audio
    if a.enabled and a.card:
        # Голос з НС → USB-динаміки Pi: хто опублікував потік talk, того й чути.
        play = (f"ffmpeg -nostdin -loglevel error -fflags nobuffer -flags low_delay -rtsp_transport tcp "
                f"-i rtsp://localhost:$RTSP_PORT/$MTX_PATH -vn -af aresample=async=1 "
                f"-f alsa plughw:CARD={a.card},DEV=0")
        out += [f"  {TALK_PATH}:", "    source: publisher", f"    runOnReady: {_q(play)}", "    runOnReadyRestart: yes"]
    if a.enabled and a.mic_card:
        # Мікрофон USB-карти Pi → потік mic (Opus). Записує лише, поки хтось слухає.
        rec = (f"ffmpeg -nostdin -loglevel error -f alsa -ac 1 -ar 48000 -i plughw:CARD={a.mic_card},DEV=0 "
               f"-c:a libopus -b:a 48k -application voip -frame_duration 20 "
               f"-f rtsp -rtsp_transport tcp rtsp://localhost:$RTSP_PORT/$MTX_PATH")
        out += [f"  {MIC_PATH}:", "    source: publisher", f"    runOnDemand: {_q(rec)}",
                "    runOnDemandRestart: yes", "    runOnDemandStartTimeout: 10s", "    runOnDemandCloseAfter: 5s"]
    if not cams and not (a.enabled and (a.card or a.mic_card)):
        out += ["  all_others:"]
    return "\n".join(out) + "\n"


TALK_PATH = "talk"
MIC_PATH = "mic"


def _auth(s: Settings) -> list[str]:
    """Хто що може. Дивитися відео — будь-хто з мережі (як і раніше).
    Публікувати — лише сам Pi (USB-камери, голос із браузера через pi-bridge),
    а в динаміки (talk) — ще й пристрої з Tailscale та/або локальної мережі, якщо дозволено."""
    out = ["authInternalUsers:",
           "  - user: any", "    ips: []", "    permissions:", "      - action: read", "      - action: playback",
           "  - user: any", "    ips: ['127.0.0.1', '::1']", "    permissions:",
           "      - action: publish", "      - action: api", "      - action: metrics", "      - action: pprof"]
    talkers = []
    if s.audio.enabled and s.audio.talk_from_tailnet:
        talkers += ["100.64.0.0/10", "fd7a:115c:a1e0::/48"]
    if s.audio.enabled and s.audio.talk_from_lan:
        talkers += ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]
    if talkers:
        out += ["  - user: any", f"    ips: {talkers}", "    permissions:",
                "      - action: publish", f"        path: {TALK_PATH}"]
    return out
