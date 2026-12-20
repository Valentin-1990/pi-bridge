import asyncio
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import auth, config, services
from .models import CameraSettings, Login, MavlinkSettings, PasswordChange, VpnSettings
from .telemetry import Telemetry

app = FastAPI(title="pi-bridge", docs_url=None, redoc_url=None)
STATIC = Path(__file__).resolve().parent.parent / "static"
telemetry = Telemetry(config.load().telemetry_port or 14555)
authed = [Depends(auth.require_auth)]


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
    return {
        "vehicle": telemetry.snapshot(),
        "services": {n: services.unit_state(n) for n in services.UNITS},
        "vpn": services.wg_status() | {"enabled": s.vpn.enabled},
        "system": services.system_info(),
        "default_password": not s.password_hash,
        "dry_run": config.DRY_RUN,
    }


# ---------------- налаштування ----------------
@app.get("/api/config", dependencies=authed)
def get_config():
    s = config.load()
    return {"mavlink": s.mavlink.model_dump(), "cameras": s.cameras.model_dump(),
            "vpn": s.vpn.model_dump() | {"public_key": services.wg_pubkey(s.vpn_private_key)}}


def _result(code: int, out: str):
    return {"ok": code == 0, "output": out}


@app.put("/api/config/mavlink", dependencies=authed)
def put_mavlink(body: MavlinkSettings):
    names = [e.name for e in body.gcs_endpoints]
    if len(set(names)) != len(names) or {"fc", "webui"} & set(names):
        raise HTTPException(422, "Назви кінцевих точок мають бути унікальні (fc і webui зарезервовані)")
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
    s = config.load(); s.cameras = body; config.save(s)
    return _result(*services.apply("mediamtx", s))


@app.put("/api/config/vpn", dependencies=authed)
def put_vpn(body: VpnSettings):
    s = config.load(); s.vpn = body; config.save(s)
    return _result(*services.apply("vpn", s))


@app.post("/api/vpn/genkey", dependencies=authed)
def vpn_genkey():
    s = config.load(); s.vpn_private_key = services.wg_genkey(); config.save(s)
    return {"public_key": services.wg_pubkey(s.vpn_private_key)}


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
