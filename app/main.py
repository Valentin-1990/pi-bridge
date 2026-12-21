import asyncio
from pathlib import Path

from fastapi import Depends, FastAPI, Path as ApiPath, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response as RawResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

import os

from . import audio, auth, bms, camctl, config, network, services, tailscale, video, wifi
from .generators import MIC_PATH, TALK_PATH
from .models import (AudioSettings, BmsSettings, CameraControl, CameraSettings, Login, MavlinkSettings, NetworkSettings, PasswordChange,
                     TailscaleLogin, TailscaleSettings, WifiAdd, WifiPriority, WifiRadio)
from .scanner import ScanJob
from .telemetry import Telemetry

app = FastAPI(title="pi-bridge", docs_url=None, redoc_url=None)
STATIC = Path(__file__).resolve().parent.parent / "static"
telemetry = Telemetry(config.load().telemetry_port or 14555)
scan_job = ScanJob()
bms_worker = bms.BmsWorker(lambda: config.load().bms, telemetry)
wifi_mgr = wifi.Wifi(lambda: next((i["name"] for i in network.interfaces() if i["kind"] == "wifi"), None))
authed = [Depends(auth.require_auth)]
controller = [Depends(auth.require_auth_or_key)]


def ts_routes(s) -> list[str]:
    return sorted({a.network for a in s.network.aliases if a.advertise})


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")


# ---------------- вхід ----------------
@app.post("/api/login")
async def login(body: Login, response: Response):
    s = config.load()
    if not auth.verify_password(body.password, s.password_hash):
        await asyncio.sleep(1.5)  # гальмуємо перебір паролів
        raise HTTPException(401, "Невірний пароль")
    response.set_cookie(auth.COOKIE, auth.new_session(), httponly=True, samesite="strict",
                        max_age=auth.SESSION_TTL)
    return {"ok": True, "default_password": not s.password_hash}


@app.post("/api/logout")
def logout(request: Request, response: Response):
    auth.drop_session(request.cookies.get(auth.COOKIE))
    response.delete_cookie(auth.COOKIE)
    return {"ok": True}


@app.post("/api/password", dependencies=authed)
def change_password(body: PasswordChange):
    s = config.load()
    if not auth.verify_password(body.old_password, s.password_hash):
        raise HTTPException(400, "Старий пароль невірний")
    s.password_hash = auth.hash_password(body.new_password)
    config.save(s)
    auth.drop_all()
    return {"ok": True}


# ---------------- стан ----------------
@app.get("/api/status", dependencies=authed)
def status():
    s = config.load()
    fcs = [{"name": f.name, "label": f.label, "device": f.device, "enabled": f.enabled,
            "sysid": f.sysid, "present": os.path.exists(f.device)} for f in s.mavlink.flight_controllers]
    ts = tailscale.status()
    return {
        "vehicles": telemetry.snapshot(),
        "flight_controllers": fcs,
        "services": {n: services.unit_state(n) for n in services.UNITS},
        "tailscale": {k: ts.get(k) for k in ("installed", "state", "hostname", "dns", "ips", "health")}
                     | {"peers_online": sum(p["online"] for p in ts.get("peers", [])),
                        "gcs_paths": [p for p in ts.get("peers", []) if p["active"]]},
        "network": _network_status(s, ts),
        "system": services.system_info(),
        "default_password": not s.password_hash,
        "bms": bms_worker.snapshot() | {"scan": None} if s.bms.enabled else None,
        "dry_run": config.DRY_RUN,
    }


def _network_status(s, ts) -> dict:
    approved = set(ts.get("primary_routes", []))
    al = network.alias_status(s.network)
    for a in al:
        a["tailscale_route"] = ("approved" if a["network"] in approved else "pending") if a["advertise"] else "off"
    return {"aliases": al,
            "uplinks": [{"name": i["name"], "kind": i["kind"], "ipv4": i["ipv4"]} for i in network.interfaces() if i["uplink"]]}


# ---------------- налаштування ----------------
@app.get("/api/config", dependencies=authed)
def get_config():
    s = config.load()
    return {"mavlink": s.mavlink.model_dump(), "cameras": s.cameras.model_dump(),
            "tailscale": s.tailscale.model_dump(), "network": s.network.model_dump(), "audio": s.audio.model_dump(),
            "bms": s.bms.model_dump(), "control_key": s.control_key}


@app.post("/api/control-key", dependencies=authed)
def new_control_key():
    """Новий ключ керування для QGC; старий перестає діяти."""
    import secrets
    s = config.load(); s.control_key = secrets.token_urlsafe(24); config.save(s)
    return {"control_key": s.control_key}


def _result(code: int, out: str):
    return {"ok": code == 0, "output": out}


@app.put("/api/config/mavlink", dependencies=authed)
def put_mavlink(body: MavlinkSettings):
    s = config.load(); s.mavlink = body; config.save(s)
    return _result(*services.apply("mavlink-router", s))


@app.put("/api/config/cameras", dependencies=authed)
def put_cameras(body: CameraSettings):
    names = [c.name for c in body.cameras]
    if len(set(names)) != len(names):
        raise HTTPException(422, "Назви камер мають бути унікальні")
    if TALK_PATH in names:
        raise HTTPException(422, f"Назва «{TALK_PATH}» зарезервована для голосу в динаміки")
    if MIC_PATH in names:
        raise HTTPException(422, f"Назва «{MIC_PATH}» зарезервована для мікрофона USB-карти Pi")
    for c in body.cameras:
        if c.type == "rtsp" and not c.url:
            raise HTTPException(422, f"Камера {c.name}: вкажіть RTSP URL")
        if c.type == "rtsp" and "ПАРОЛЬ" in c.url:
            raise HTTPException(422, f"Камера {c.name}: замініть ПАРОЛЬ у RTSP URL на справжній пароль камери")
    conflicts = video.port_conflicts(body.ports)
    if conflicts:
        raise HTTPException(422, "Порти відеосервера зайняті:\n" + "\n".join(conflicts)
                            + "\nОберіть інші порти в розділі «Порти відеосервера».")
    s = config.load(); s.cameras = body; config.save(s)
    return _result(*services.apply("mediamtx", s))


# ---------------- відео: стан і кадри для перегляду ----------------
@app.get("/api/cameras/status", dependencies=authed)
def cameras_status():
    cs = config.load().cameras
    cams = [c for c in cs.cameras if c.enabled]
    return {"cameras": {c.name: video.info(c.name, cs.ports, i) for i, c in enumerate(cams)},
            "conflicts": video.port_conflicts(cs.ports), "ports": cs.ports.model_dump()}


@app.get("/api/cameras/{name}/snapshot", dependencies=authed)
def camera_snapshot(name: str):
    if name not in {c.name for c in config.load().cameras.cameras if c.enabled}:
        raise HTTPException(404, "Камеру не збережено або вимкнено")
    img, err = video.snapshot(name, config.load().cameras.ports)
    if img is None:
        raise HTTPException(503, err)
    return RawResponse(img, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


# ---------------- керування камерою (ONVIF, Hikvision, Dahua, Reolink): день/ніч, підсвітка ----------------
def _control_target(name: str) -> tuple:
    c = next((c for c in config.load().cameras.cameras if c.name == name), None)
    if c is None:
        raise HTTPException(404, "Камеру не знайдено")
    if c.type != "rtsp" or not c.control.enabled:
        raise HTTPException(409, f"Камера {name}: керування камерою вимкнене (вкладка «Камери» у Pi Bridge)")
    k = c.control
    try:
        return camctl.target(k.protocol, c.url, k.port, k.user, k.password)
    except camctl.ControlError as e:
        raise HTTPException(422, str(e))


@app.get("/api/cameras/{name}/control", dependencies=controller)
def camera_control_state(name: str):
    return camctl.state(_control_target(name))


@app.post("/api/cameras/{name}/control", dependencies=controller)
def camera_control(name: str, body: CameraControl):
    return camctl.apply(_control_target(name), body.daynight, body.ir)


# ---------------- звук ----------------
@app.get("/api/audio", dependencies=authed)
def audio_state():
    a = config.load().audio
    return {"cards": audio.cards(), "volume_now": audio.get_volume(a.card) if a.card else None,
            "problem": audio.ready(a), "talk_path": TALK_PATH, "mic_path": MIC_PATH}


@app.put("/api/config/audio", dependencies=authed)
def put_audio(body: AudioSettings):
    if body.enabled and not (body.card or body.mic_card):
        raise HTTPException(422, "Виберіть звукову карту")
    s = config.load(); s.audio = body; config.save(s)
    log = []
    if body.enabled and body.card:
        log.append(audio.set_volume(body.card, body.volume))
    if body.enabled and body.mic_card:
        log.append(audio.set_mic_gain(body.mic_card, body.mic_gain))
    log.append(services.apply("mediamtx", s))  # потік talk і права на нього
    return _result(max(c for c, _ in log), "\n".join(o for _, o in log if o))


@app.post("/api/audio/test", dependencies=authed)
def audio_test():
    a = config.load().audio
    problem = audio.ready(a)
    if problem:
        raise HTTPException(409, problem)
    return _result(*audio.test_tone(a.card))


@app.get("/api/audio/listen/{name}", dependencies=authed)
def audio_listen(name: str):
    s = config.load()
    mic = name == MIC_PATH and s.audio.enabled and s.audio.mic_card
    if not mic and name not in {c.name for c in s.cameras.cameras if c.enabled}:
        raise HTTPException(404, "Камеру не збережено або вимкнено")
    return StreamingResponse(audio.listen_mp3(s.cameras.ports.rtsp, name), media_type="audio/mpeg",
                             headers={"Cache-Control": "no-store"})


_talk_lock = asyncio.Lock()


@app.websocket("/api/audio/talk")
async def audio_talk(ws: WebSocket):
    """Голос із браузера НС у динаміки Pi. Перше повідомлення — JSON з форматом, далі бінарні шматки звуку."""
    if not auth.ws_allowed(ws):
        await ws.close(code=4401)
        return
    await ws.accept()
    s = config.load()
    problem = audio.ready(s.audio)
    if problem or _talk_lock.locked():
        await ws.send_json({"error": problem or "Зараз говорить хтось інший"})
        await ws.close()
        return
    async with _talk_lock:
        try:
            hello = await ws.receive_json()
        except Exception:
            await ws.close(); return
        fmt = "webm" if hello.get("format") == "webm" else "pcm"
        rate = int(hello.get("rate") or 16000)
        if not 8000 <= rate <= 48000:
            await ws.close(); return
        proc = await asyncio.create_subprocess_exec(
            *audio.talk_ffmpeg_args(fmt, rate, s.cameras.ports.rtsp),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        await ws.send_json({"ok": True})
        received = 0
        try:
            while True:
                msg = await ws.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                data = msg.get("bytes")
                if data:
                    received += len(data)
                    if proc.returncode is not None:
                        break
                    proc.stdin.write(data)
                    await proc.stdin.drain()
                elif msg.get("text") == "stop":
                    break
        except (WebSocketDisconnect, ConnectionError, BrokenPipeError):
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass
            try:
                await asyncio.wait_for(proc.wait(), 3)
            except asyncio.TimeoutError:
                proc.kill(); await proc.wait()
            err = (await proc.stderr.read()).decode("utf-8", "replace").strip()
            try:
                await ws.send_json({"done": True, "bytes": received, "error": err[-300:] if proc.returncode else ""})
                await ws.close()
            except Exception:
                pass


# ---------------- BMS (Bluetooth) → MAVLink ----------------
@app.get("/api/bms", dependencies=authed)
def bms_state():
    return bms_worker.snapshot() | {"telemetry_port": config.load().telemetry_port}


@app.put("/api/config/bms", dependencies=authed)
def put_bms(body: BmsSettings):
    s = config.load(); s.bms = body.model_copy(update={"mac": body.mac.upper()}); config.save(s)
    bms_worker.reconnect()
    return {"ok": True, "output": "Збережено. Pi підключиться до BMS за кілька секунд." if body.enabled and body.mac else "Збережено."}


@app.post("/api/bms/scan", dependencies=authed)
def bms_scan():
    if not bms_worker.request_scan():
        raise HTTPException(409, "Пошук уже триває")
    return {"ok": True}


@app.post("/api/bms/reconnect", dependencies=authed)
def bms_reconnect():
    bms_worker.reconnect()
    return {"ok": True}


# ---------------- автопошук політників ----------------
@app.post("/api/mavlink/scan", dependencies=authed)
def scan_start():
    was_active = services.unit_state("mavlink-router") == "active"

    def before():
        if was_active:
            services.stop("mavlink-router")

    def after():
        if was_active:
            services.restart("mavlink-router")

    if not scan_job.start(before, after):
        raise HTTPException(409, "Пошук уже триває")
    return {"ok": True, "router_paused": was_active}


@app.get("/api/mavlink/scan", dependencies=authed)
def scan_state():
    return scan_job.snapshot()


# ---------------- мережа: LAN-аліаси ----------------
@app.get("/api/network/interfaces", dependencies=authed)
def net_interfaces():
    return network.interfaces()


@app.put("/api/config/network", dependencies=authed)
def put_network(body: NetworkSettings):
    s = config.load()
    problem = network.check_conflicts(body, s.network)
    if problem:
        raise HTTPException(422, problem)
    old = s.network
    s.network = body; config.save(s)
    code, out = network.apply(body, old)
    c2, o2 = tailscale.apply(s.tailscale, ts_routes(s))
    return _result(code or c2, out + ("\n" + o2 if o2 else ""))


@app.get("/api/network/devices", dependencies=authed)
def net_devices(deep: bool = False):
    return network.devices(config.load().network, deep)


# ---------------- Wi-Fi ----------------
UUID_RE = r"^[0-9a-fA-F-]{36}$"


@app.get("/api/wifi", dependencies=authed)
def wifi_status():
    return wifi_mgr.status()


@app.post("/api/wifi/scan", dependencies=authed)
def wifi_scan():
    try:
        return {"networks": wifi_mgr.scan()}
    except RuntimeError as e:
        raise HTTPException(503, str(e))


@app.post("/api/wifi", dependencies=authed)
def wifi_add(body: WifiAdd):
    code, out, uuid = wifi_mgr.add(body.ssid, body.password, body.priority, body.hidden)
    if code == 0 and body.connect and uuid:
        wifi_mgr.connect(uuid)
        out += ". Підключаюсь…"
    return _result(code, out)


@app.put("/api/wifi/{uuid}", dependencies=authed)
def wifi_priority(body: WifiPriority, uuid: str = ApiPath(pattern=UUID_RE)):
    return _result(*wifi_mgr.set_priority(uuid, body.priority))


@app.delete("/api/wifi/{uuid}", dependencies=authed)
def wifi_delete(uuid: str = ApiPath(pattern=UUID_RE)):
    return _result(*wifi_mgr.delete(uuid))


@app.post("/api/wifi/{uuid}/connect", dependencies=authed)
def wifi_connect(uuid: str = ApiPath(pattern=UUID_RE)):
    if not wifi_mgr.connect(uuid):
        raise HTTPException(409, "Уже триває підключення")
    return {"ok": True}


@app.post("/api/wifi-radio", dependencies=authed)
def wifi_radio(body: WifiRadio):
    return _result(*wifi_mgr.radio(body.on))


# ---------------- Tailscale ----------------
@app.get("/api/tailscale", dependencies=authed)
def ts_status():
    return tailscale.status() | tailscale.serve_status()


@app.put("/api/config/tailscale", dependencies=authed)
def put_tailscale(body: TailscaleSettings, request: Request):
    s = config.load()
    https_changed = body.https != tailscale.serve_status().get("https", False)
    s.tailscale = body; config.save(s)
    code, out = tailscale.apply(body, ts_routes(s))
    if https_changed:
        web_port = request.scope.get("server", (None, 8090))[1] or 8090
        c2, o2 = tailscale.serve_set(body.https, web_port, s.cameras.ports.webrtc)
        code, out = code or c2, (out + "\n" + o2).strip()
    return _result(code, out)


@app.post("/api/tailscale/login", dependencies=authed)
def ts_login(body: TailscaleLogin):
    s = config.load()
    return _result(*tailscale.login(s.tailscale, body.auth_key, ts_routes(s)))


@app.post("/api/tailscale/logout", dependencies=authed)
def ts_logout():
    return _result(*tailscale.logout())


@app.post("/api/tailscale/ping/{ip}", dependencies=authed)
def ts_ping(ip: str):
    import ipaddress
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        raise HTTPException(422, "Невірна IP-адреса")
    return _result(*tailscale.ping(ip))


# ---------------- служби ----------------
def _check(name: str):
    if name not in services.UNITS:
        raise HTTPException(404, "Невідома служба")


@app.post("/api/services/{name}/restart", dependencies=authed)
def restart(name: str):
    _check(name)
    return _result(*services.restart(name))


@app.get("/api/services/{name}/logs", dependencies=authed)
def logs(name: str):
    _check(name)
    return {"logs": services.logs(name)}


@app.post("/api/system/reboot", dependencies=authed)
def reboot():
    return _result(*services.reboot())
