"""Settings from the environment. Values are read on use, so jobs only need the secrets they use."""
import os

USER_AGENT = "HolidayMapBot/1.0"


class MissingConfig(RuntimeError):
    pass


def get(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def require(name: str) -> str:
    value = get(name)
    if not value:
        raise MissingConfig(f"{name} is not set")
    return value


def public_url() -> str:
    return get("PUBLIC_URL", "http://localhost:8000").rstrip("/")


def timezone() -> str:
    """Decides when a spending month starts. Seasons and show times use each region's own zone."""
    return get("APP_TIMEZONE", "America/New_York")
