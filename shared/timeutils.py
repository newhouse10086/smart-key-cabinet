from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
DEVICE_FMT = "%Y%m%d %H:%M:%S"


def now_local() -> datetime:
    return datetime.now(TZ)


def iso_now() -> str:
    return now_local().isoformat()


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    value = value.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        dt = datetime.strptime(value, DEVICE_FMT)
        return dt.replace(tzinfo=TZ)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


def to_iso(value: datetime | str | None) -> str:
    if value is None:
        return iso_now()
    if isinstance(value, str):
        parsed = parse_iso(value)
        return parsed.isoformat() if parsed else iso_now()
    if value.tzinfo is None:
        value = value.replace(tzinfo=TZ)
    return value.astimezone(TZ).isoformat()


def to_device_time(value: datetime | str | None = None) -> str:
    if value is None:
        value = now_local()
    elif isinstance(value, str):
        value = parse_iso(value) or now_local()
    elif value.tzinfo is None:
        value = value.replace(tzinfo=TZ)
    return value.astimezone(TZ).strftime(DEVICE_FMT)

