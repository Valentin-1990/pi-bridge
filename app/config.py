import json
import logging
import os
import threading
import time
from pathlib import Path

from pydantic import ValidationError

from .models import Settings

log = logging.getLogger("pi-bridge")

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
        if not CONFIG_PATH.exists():
            return Settings()
        raw = CONFIG_PATH.read_text()
        try:
            return Settings.model_validate_json(raw)
        except ValidationError as e:
            return _recover(raw, e)


def _recover(raw: str, err: ValidationError) -> Settings:
    """Конфіг не пройшов перевірку (наприклад, після оновлення правила стали суворішими).
    Не падаємо: зберігаємо копію файлу, а розділи з помилками замінюємо стандартними."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = CONFIG_PATH.with_name(f"config.json.bad-{stamp}")
    atomic_write(backup, raw, 0o600)
    log.error("Конфіг має помилки, копія: %s\n%s", backup, err)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return Settings()
    good = {}
    for key in Settings.model_fields:
        if key not in data:
            continue
        try:
            Settings.model_validate({key: data[key]})
            good[key] = data[key]
        except ValidationError:
            log.error("Розділ «%s» скинуто до стандартного", key)
    s = Settings.model_validate(good)
    atomic_write(CONFIG_PATH, json.dumps(s.model_dump(), indent=2, ensure_ascii=False), 0o600)
    return s


def save(s: Settings) -> None:
    with _lock:
        # 0600: файл містить приватний ключ VPN і хеш пароля
        atomic_write(CONFIG_PATH, json.dumps(s.model_dump(), indent=2, ensure_ascii=False), 0o600)
