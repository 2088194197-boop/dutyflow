from datetime import datetime, timezone
from typing import Optional


def utcnow() -> datetime:
    """UTC now, second precision, naive. MySQL DATETIME does not store timezone."""
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def to_naive_utc(value: Optional[datetime]) -> Optional[datetime]:
    """Normalize an incoming datetime (aware or naive) to naive UTC, second precision."""
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.replace(microsecond=0)
