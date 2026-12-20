import asyncio
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, Response as RawResponse
from fastapi.staticfiles import StaticFiles

import os

from . import auth, config, network, services, tailscale, video
from .models import (CameraSettings, Login, MavlinkSettings, NetworkSettings, PasswordChange,
                     TailscaleLogin, TailscaleSettings)
from .scanner import ScanJob
from .telemetry import Telemetry

app = FastAPI(title="pi-bridge", docs_url=None, redoc_url=None)
STATIC = Path(__file__).resolve().parent.parent / "static"
telemetry = Telemetry(config.load().telemetry_port or 14555)
scan_job = ScanJob()
authed = [Depends(auth.require_auth)]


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
            "tailscale": s.tailscale.model_dump(), "network": s.network.model_dump()}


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


# ---------------- Tailscale ----------------
@app.get("/api/tailscale", dependencies=authed)
def ts_status():
    return tailscale.status()


@app.put("/api/config/tailscale", dependencies=authed)
def put_tailscale(body: TailscaleSettings):
    s = config.load(); s.tailscale = body; config.save(s)
    return _result(*tailscale.apply(body, ts_routes(s)))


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
