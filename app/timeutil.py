from datetime import datetime, timedelta, timezone
from typing import Optional

# 金融值班以北京时间（CST，UTC+8）为准；固定偏移，不依赖 tzdata/zoneinfo，
# 云主机与容器里都能稳定运行（中国无夏令时）。
CST = timezone(timedelta(hours=8))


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


def to_cst(value: Optional[datetime]) -> Optional[datetime]:
    """把 naive UTC（或 aware）时间转换为 naive 北京时间（UTC+8），秒精度。"""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(CST).replace(tzinfo=None, microsecond=0)


def format_utc(value: Optional[datetime]) -> Optional[str]:
    """回放/复盘统一的 UTC 文本：YYYY-MM-DD HH:MM:SS。"""
    if value is None:
        return None
    return to_naive_utc(value).strftime("%Y-%m-%d %H:%M:%S")


def format_cst(value: Optional[datetime]) -> Optional[str]:
    """回放/复盘统一的北京时间文本：YYYY-MM-DD HH:MM:SS（UTC+8）。"""
    if value is None:
        return None
    return to_cst(value).strftime("%Y-%m-%d %H:%M:%S")
