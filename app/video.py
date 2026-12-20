"""Стан відеопотоків (API MediaMTX) і кадри для перегляду у веб-інтерфейсі.

Перегляд кадрами не залежить від WebRTC: Pi сам бере кадр із потоку через ffmpeg і віддає
JPEG через той самий порт веб-інтерфейсу. Працює з H.264 і H.265 через будь-яку мережу.
"""
import json
import subprocess
import threading
import time
import urllib.error
import urllib.request

from .config import DRY_RUN

from .models import VideoPorts
_locks: dict[str, threading.Lock] = {}
_cache: dict[str, tuple[float, bytes]] = {}
_guard = threading.Lock()


def _fake_info(name: str, idx: int) -> dict:
    if idx == 0:
        return {"available": True, "codec": "H264", "width": 1280, "height": 720, "readers": 1,
                "inbound_bytes": 48_000_000, "source": "rpiCameraSource", "audio": None}
    return {"available": True, "codec": "H265", "width": 1920, "height": 1080, "readers": 0,
            "inbound_bytes": 91_000_000, "source": "rtspSource", "audio": "G711"}


def info(name: str, ports: VideoPorts, idx: int = 0) -> dict:
    """Стан шляху в MediaMTX: чи є потік, кодек, роздільність, глядачі."""
    if DRY_RUN:
        return _fake_info(name, idx)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{ports.api}/v3/paths/get/{name}", timeout=2) as r:
            p = json.load(r)
    except urllib.error.HTTPError as e:
        return {"available": False, "error": "шлях не знайдено в MediaMTX (збережіть камеру)" if e.code == 404 else f"API: {e.code}"}
    except (urllib.error.URLError, OSError, ValueError):
        return {"available": False, "error": "MediaMTX не відповідає"}
    res = {"available": bool(p.get("available", p.get("ready"))),
           "readers": p.get("readerCount", len(p.get("readers") or [])),
           "inbound_bytes": p.get("inboundBytes", p.get("bytesReceived", 0)),
           "frames_error": p.get("inboundFramesInError", 0),
           "source": (p.get("source") or {}).get("type", "")}
    video = None
    for t in p.get("tracks2") or []:
        if (t.get("codec") or "").upper() in ("H264", "H265", "MJPEG", "AV1", "VP8", "VP9", "MPEG-4 VIDEO"):
            video = t
            break
    audio = next((t for t in p.get("tracks2") or []
                  if (t.get("codec") or "").upper() in ("G711", "OPUS", "MPEG-4 AUDIO", "AAC", "G722", "LPCM", "MPEG-1/2 AUDIO", "AC-3")), None)
    if audio is None:  # старіші версії: назви доріжок
        audio_lbl = next((x for x in (p.get("tracks") or []) if isinstance(x, str)
                          and x.upper().replace(" ", "") in ("G711", "OPUS", "MPEG-4AUDIO", "AAC", "G722", "LPCM")), None)
        res["audio"] = audio_lbl
    else:
        res["audio"] = audio.get("codec")
    if video:
        res["codec"] = video.get("codec", "").upper()
        props = video.get("codecProps") or {}
        res["width"], res["height"] = props.get("width"), props.get("height")
        res["profile"] = props.get("profile")
    else:  # старіші версії MediaMTX: лише назви кодеків
        labels = [x for x in (p.get("tracks") or []) if isinstance(x, str)]
        vids = [x for x in labels if x.upper().replace(".", "") in ("H264", "H265", "MJPEG", "AV1", "VP8", "VP9")]
        if vids:
            res["codec"] = vids[0].upper().replace(".", "")
    return res


def _grab(url: str, timeout: float = 12) -> tuple[bytes | None, str]:
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin"]
    if url.startswith("rtsp://"):
        cmd += ["-rtsp_transport", "tcp", "-timeout", "6000000"]
    cmd += ["-i", url, "-an", "-frames:v", "1", "-vf", "scale='min(960,iw)':-2",
            "-q:v", "6", "-f", "image2", "-c:v", "mjpeg", "pipe:1"]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except FileNotFoundError:
        return None, "ffmpeg не встановлено"
    except subprocess.TimeoutExpired:
        return None, "немає кадру: потік не надходить"
    if p.returncode != 0 or not p.stdout.startswith(b"\xff\xd8"):
        lines = p.stderr.decode("utf-8", "replace").strip().splitlines()
        err = " ".join(lines[-2:]) if lines else ""
        low = err.lower()
        if "refused" in low:
            return None, "MediaMTX не запущено (вкладка «Система» → журнал mediamtx)"
        if "404" in low or "not found" in low:
            return None, "Потоку немає: камера не віддає відео (перевірте RTSP URL, пароль, мережу)"
        if "401" in low or "unauthorized" in low:
            return None, "Камера відхилила логін або пароль"
        return None, (err or "ffmpeg не зміг отримати кадр")[:200]
    return p.stdout, ""


def _fake_frame() -> tuple[bytes | None, str]:
    """Тестовий кадр для режиму розробки (без MediaMTX і камер)."""
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
           "-i", f"testsrc2=size=960x540:rate=25:duration={1 + time.time() % 8:.2f}",
           "-update", "1", "-q:v", "6", "-f", "image2", "-c:v", "mjpeg", "pipe:1"]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=10)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None, "ffmpeg недоступний"
    data = p.stdout
    last = data.rfind(b"\xff\xd8")  # останній кадр — час на годиннику testsrc2 змінюється
    return (data[last:], "") if last >= 0 else (None, "немає кадру")


def snapshot(name: str, ports: VideoPorts) -> tuple[bytes | None, str]:
    """Один кадр із потоку (JPEG). Не частіше разу на секунду на камеру; паралельні запити
    до тієї самої камери чекають одного ffmpeg, а не запускають кілька."""
    with _guard:
        lock = _locks.setdefault(name, threading.Lock())
    with lock:
        hit = _cache.get(name)
        if hit and time.time() - hit[0] < 1.0:
            return hit[1], ""
        img, err = _fake_frame() if DRY_RUN else _grab(f"rtsp://127.0.0.1:{ports.rtsp}/{name}")
        if img:
            _cache[name] = (time.time(), img)
        return img, err


# ---------------------------------------------------------------- конфлікти портів
def listeners() -> list[dict]:
    """Хто слухає які порти на Pi (TCP і UDP), з назвою програми."""
    if DRY_RUN:  # інший відеосервер на 8555, як у реальній установці
        return [{"proto": "tcp", "port": 8555, "proc": "rtsp-server"},
                {"proto": "tcp", "port": 8090, "proc": "uvicorn"}]
    try:
        p = subprocess.run(["ss", "-Hlntup"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return parse_ss(p.stdout)


def parse_ss(out: str) -> list[dict]:
    import re
    res = []
    for line in out.splitlines():
        f = line.split()
        if len(f) < 5:
            continue
        port = f[4].rsplit(":", 1)[-1]
        m = re.search(r'users:\(\("([^"]+)"', line)
        if port.isdigit():
            res.append({"proto": f[0], "port": int(port), "proc": m.group(1) if m else "?"})
    return res


def port_conflicts(ports: VideoPorts) -> list[str]:
    """Порти MediaMTX, які вже зайняті ІНШОЮ програмою."""
    want = {"RTSP": ("tcp", ports.rtsp), "WebRTC": ("tcp", ports.webrtc),
            "WebRTC (UDP)": ("udp", ports.webrtc_udp), "API": ("tcp", ports.api)}
    if ports.srt:
        want["SRT"] = ("udp", ports.srt)
    busy = {(l["proto"], l["port"]): l["proc"] for l in listeners() if l["proc"] != "mediamtx"}
    return [f"{what}: порт {port} зайнятий програмою «{busy[(proto, port)]}»"
            for what, (proto, port) in want.items() if (proto, port) in busy]
