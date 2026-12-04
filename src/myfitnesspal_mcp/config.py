import os
from pathlib import Path

import platformdirs

APP_NAME = "myfitnesspal-mcp"


def config_dir() -> Path:
    path = Path(platformdirs.user_config_dir(APP_NAME))
    path.mkdir(parents=True, exist_ok=True)
    return path


def data_dir() -> Path:
    override = os.environ.get("MFP_MCP_DATA_DIR")
    if override:
        path = Path(override)
    else:
        path = Path(platformdirs.user_data_dir(APP_NAME))
    path.mkdir(parents=True, exist_ok=True)
    return path


def cookies_path() -> Path:
    return config_dir() / "cookies.json"


def database_path() -> Path:
    return data_dir() / "data.db"


def db_backup_path() -> Path | None:
    value = os.environ.get("MFP_DB_BACKUP_PATH", "").strip()
    return Path(value) if value else None


def cookie_env() -> str | None:
    return os.environ.get("MFP_COOKIE")


def username_env() -> str | None:
    return os.environ.get("MFP_USERNAME")


def impersonate() -> str:
    return os.environ.get("MFP_IMPERSONATE", "chrome")


def sync_days() -> int:
    return int(os.environ.get("MFP_SYNC_DAYS", "30"))


DEFAULT_REDIRECT_HOSTS = ("claude.ai", "claude.com")


def public_url() -> str | None:
    value = os.environ.get("MFP_PUBLIC_URL", "").strip()
    return value.rstrip("/") or None


def auth_password_hash() -> str | None:
    return os.environ.get("MFP_AUTH_PASSWORD_HASH", "").strip() or None


def oauth_store_path() -> Path:
    override = os.environ.get("MFP_OAUTH_STORE")
    if override:
        return Path(override)
    return data_dir() / "oauth.json"


def oauth_redirect_hosts() -> frozenset[str]:
    raw = os.environ.get("MFP_OAUTH_REDIRECT_HOSTS")
    hosts = raw.split(",") if raw else DEFAULT_REDIRECT_HOSTS
    return frozenset(host.strip().lower() for host in hosts if host.strip())


def port_env() -> int | None:
    value = os.environ.get("PORT", "").strip()
    return int(value) if value else None
