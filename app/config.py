import json
import os
import threading
from pathlib import Path

from .models import Settings

DRY_RUN = os.environ.get("PIBRIDGE_DRY_RUN") == "1"
BASE = Path(os.environ.get("PIBRIDGE_DATA", "./dry-run" if DRY_RUN else "/etc/pi-bridge"))
CONFIG_PATH = BASE / "config.json"
_lock = threading.Lock()


def atomic_write(path: Path, content: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        f.write(content)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def load() -> Settings:
    with _lock:
        if CONFIG_PATH.exists():
            return Settings.model_validate_json(CONFIG_PATH.read_text())
        return Settings()


def save(s: Settings) -> None:
    with _lock:
        # 0600: файл містить приватний ключ VPN і хеш пароля
        atomic_write(CONFIG_PATH, json.dumps(s.model_dump(), indent=2, ensure_ascii=False), 0o600)
