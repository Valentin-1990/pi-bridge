"""Звук: USB-карта на Pi (динаміки), прослуховування мікрофона камери, голос із НС у динаміки.

  мікрофон камери ──RTSP──► MediaMTX ──► ffmpeg → MP3 ──HTTP :8090──► браузер НС («Слухати»)
  браузер НС (мікрофон) ──WebSocket :8090──► ffmpeg ──RTSP──► MediaMTX /talk ──► ffmpeg ──► ALSA (USB-карта)
  ffmpeg / OBS на НС ──RTSP/SRT через Tailscale──────────────► MediaMTX /talk ──┘
"""
import asyncio
import re
import subprocess
from pathlib import Path

from .config import DRY_RUN
from .generators import MIC_PATH, TALK_PATH
from .models import AudioSettings
from .services import _run

MIXER_PREFERRED = ("Speaker", "PCM", "Master", "Headphone", "Playback")


# ---------------------------------------------------------------- карти та гучність
def cards() -> list[dict]:
    """Звукові карти з /proc/asound/cards. id (напр. «Device») стабільний, на відміну від номера."""
    if DRY_RUN:
        text = (" 0 [Headphones     ]: bcm2835_headpho - bcm2835 Headphones\n"
                "                      bcm2835 Headphones\n"
                " 1 [Device         ]: USB-Audio - USB Audio Device\n"
                "                      C-Media Electronics Inc. USB Audio Device at usb-0000:01:00.0-1.3, full speed\n")
    else:
        try:
            text = Path("/proc/asound/cards").read_text()
        except OSError:
            return []
    res = []
    for m in re.finditer(r"^\s*(\d+) \[(\S+)\s*\]: (.+?) - (.*)$", text, re.M):
        idx = int(m.group(1))
        capture = (DRY_RUN and m.group(3).strip() == "USB-Audio") or any(Path(f"/proc/asound/card{idx}").glob("pcm*c"))
        res.append({"index": idx, "id": m.group(2), "driver": m.group(3),
                    "name": m.group(4).strip(), "usb": m.group(3).strip() == "USB-Audio", "capture": capture})
    return res


def _mixer_control(card: str) -> str | None:
    if DRY_RUN:
        return "Speaker"
    code, out = _run(["amixer", "-c", card, "scontrols"], 5)
    names = re.findall(r"Simple mixer control '([^']+)'", out) if code == 0 else []
    for pref in MIXER_PREFERRED:
        if pref in names:
            return pref
    return names[0] if names else None


def set_volume(card: str, volume: int) -> tuple[int, str]:
    ctl = _mixer_control(card)
    if not ctl:
        return 0, f"У карти {card} немає регулятора гучності: гучність задається на самих динаміках"
    code, out = _run(["amixer", "-c", card, "-M", "sset", ctl, f"{volume}%", "unmute"], 5)
    if code == 0:
        _run(["alsactl", "store"], 5)  # щоб гучність пережила перезавантаження
        return 0, f"Гучність {card}/{ctl}: {volume}%"
    return code, out


def set_mic_gain(card: str, gain: int) -> tuple[int, str]:
    """Чутливість мікрофона карти (регулятор запису: Mic/Capture)."""
    if DRY_RUN:
        return 0, f"[dry-run] мікрофон {card}: {gain}%"
    code, out = _run(["amixer", "-c", card, "scontrols"], 5)
    names = re.findall(r"Simple mixer control '([^']+)'", out) if code == 0 else []
    ctl = next((n for n in ("Mic", "Capture", "Mic Capture") if n in names), None)
    if not ctl:
        return 0, f"У карти {card} немає регулятора мікрофона"
    code, out = _run(["amixer", "-c", card, "-M", "sset", ctl, f"{gain}%", "cap"], 5)
    if code == 0:
        _run(["alsactl", "store"], 5)
        return 0, f"Мікрофон {card}/{ctl}: {gain}%"
    return code, out


def get_volume(card: str) -> int | None:
    ctl = _mixer_control(card)
    if not ctl or DRY_RUN:
        return None
    code, out = _run(["amixer", "-c", card, "-M", "sget", ctl], 5)
    m = re.search(r"\[(\d+)%\]", out) if code == 0 else None
    return int(m.group(1)) if m else None


def alsa_device(card: str) -> str:
    return f"plughw:CARD={card},DEV=0"


def test_tone(card: str) -> tuple[int, str]:
    """Два коротких тони в динаміки — перевірка, що карта і динаміки працюють."""
    if DRY_RUN:
        return 0, "[dry-run] тестовий сигнал"
    filt = "sine=frequency=880:duration=0.35,apad=pad_dur=0.15[a];sine=frequency=660:duration=0.45[b];[a][b]concat=n=2:v=0:a=1"
    try:
        p = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-filter_complex", filt,
                            "-f", "alsa", alsa_device(card)], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)
    if p.returncode != 0:
        err = p.stderr.strip()
        if "busy" in err.lower():
            return 1, "Карта зайнята: зараз у динаміки йде голос з НС. Спробуйте пізніше."
        return 1, err[-300:] or "помилка відтворення"
    return 0, "Тестовий сигнал відтворено"


# ---------------------------------------------------------------- «Слухати» камеру
async def listen_mp3(rtsp_port: int, name: str):
    """Звук камери як потік MP3 (для тегу <audio>). ffmpeg зупиняється, щойно браузер відключився."""
    if DRY_RUN:
        freq = 660 if name == MIC_PATH else 440
        args = ["-re", "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=16000,volume=0.2"]
    else:
        args = ["-rtsp_transport", "tcp", "-i", f"rtsp://127.0.0.1:{rtsp_port}/{name}"]
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-fflags", "nobuffer", *args,
        "-vn", "-ac", "1", "-ar", "22050", "-c:a", "libmp3lame", "-b:a", "48k", "-id3v2_version", "0", "-write_xing", "0",
        "-f", "mp3", "-flush_packets", "1", "pipe:1",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        while True:
            chunk = await proc.stdout.read(2048)
            if not chunk:
                break
            yield chunk
    finally:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()


# ---------------------------------------------------------------- голос із браузера → динаміки
def talk_ffmpeg_args(fmt: str, rate: int, rtsp_port: int) -> list[str]:
    """ffmpeg, що приймає звук із браузера (stdin) і публікує його в MediaMTX /talk."""
    if fmt == "webm":   # MediaRecorder: Opus у WebM — копіюємо без перекодування
        inp = ["-f", "matroska", "-i", "pipe:0", "-c:a", "copy"]
    else:               # сирий PCM 16 біт моно (запасний варіант для браузерів без WebM)
        inp = ["-f", "s16le", "-ar", str(rate), "-ac", "1", "-i", "pipe:0",
               "-ar", "48000", "-c:a", "libopus", "-b:a", "32k", "-application", "voip"]
    out = (["-f", "null", "-"] if DRY_RUN
           else ["-f", "rtsp", "-rtsp_transport", "tcp", f"rtsp://127.0.0.1:{rtsp_port}/{TALK_PATH}"])
    return ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
            "-fflags", "nobuffer", "-flags", "low_delay", *inp, "-vn", *out]


def ready(a: AudioSettings) -> str | None:
    """Чому голос у динаміки зараз неможливий (або None, якщо все гаразд)."""
    if not a.enabled:
        return "Звук вимкнено у вкладці «Звук»"
    if not a.card:
        return "Не вибрано звукову карту"
    if not any(c["id"] == a.card for c in cards()):
        return f"Звукову карту «{a.card}» не знайдено: її відключено?"
    return None
