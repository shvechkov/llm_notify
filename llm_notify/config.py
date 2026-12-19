"""Config file (bot token, your chat and user id) and the per-user runtime dir."""
import json
import os
from pathlib import Path

DEFAULT_API_BASE = "https://api.telegram.org"
REQUIRED = ("bot_token", "chat_id", "user_id")


class ConfigError(Exception):
    pass


def config_path() -> Path:
    override = os.environ.get("LLM_NOTIFY_CONFIG")
    return Path(override) if override else Path.home() / ".config" / "llm-notify" / "config.json"


def runtime_dir() -> Path:
    """Private dir (0700) for the broker socket, lock, pid and log."""
    base = os.environ.get("XDG_RUNTIME_DIR")
    d = Path(base) / "llm-notify" if base else Path.home() / ".cache" / "llm-notify"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def load() -> dict:
    path = config_path()
    if not path.exists():
        raise ConfigError(f"llm-notify is not set up: no {path}. Run: llm-notify setup")
    st = path.stat()
    if st.st_uid != os.getuid():
        raise ConfigError(f"{path} is not owned by you; refusing to use it")
    if st.st_mode & 0o077:
        raise ConfigError(f"{path} is readable by other users; run: chmod 600 {path}")
    try:
        cfg = json.loads(path.read_text())
    except ValueError as e:
        raise ConfigError(f"{path} is not valid JSON: {e}") from None
    missing = [k for k in REQUIRED if not cfg.get(k)]
    if missing:
        raise ConfigError(f"{path} is missing {', '.join(missing)}. Run: llm-notify setup")
    cfg["chat_id"] = int(cfg["chat_id"])
    cfg["user_id"] = int(cfg["user_id"])
    cfg.setdefault("api_base", DEFAULT_API_BASE)
    return cfg


def save(cfg: dict) -> Path:
    path = config_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path
