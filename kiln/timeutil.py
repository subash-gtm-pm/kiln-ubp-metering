"""UTC helpers. The database stores naive UTC datetimes."""

from datetime import UTC, datetime


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def naive_utc(value: datetime) -> datetime:
    return as_utc(value).replace(tzinfo=None)


def iso(value: datetime) -> str:
    return as_utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def to_unix(value: datetime) -> int:
    return int(as_utc(value).timestamp())


def month_period(now: datetime | None = None) -> tuple[datetime, datetime]:
    current = now or utcnow()
    start = current.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if start.month == 12:
        end = start.replace(year=start.year + 1, month=1)
    else:
        end = start.replace(month=start.month + 1)
    return start, end


def add_months(start: datetime, months: int) -> datetime:
    month_index = start.month - 1 + months
    year = start.year + month_index // 12
    month = month_index % 12 + 1
    return start.replace(year=year, month=month)


def align_minute(timestamp: int, *, up: bool) -> int:
    remainder = timestamp % 60
    if remainder == 0:
        return timestamp
    if up:
        return timestamp + (60 - remainder)
    return timestamp - remainder


def elapsed_ratio(start: datetime, end: datetime, now: datetime) -> float:
    total = (end - start).total_seconds()
    if total <= 0:
        return 1.0
    gone = (now - start).total_seconds()
    return min(1.0, max(0.0, gone / total))


def hours_between(start: datetime, end: datetime) -> int:
    seconds = (end - start).total_seconds()
    return max(0, int(seconds // 3600))
