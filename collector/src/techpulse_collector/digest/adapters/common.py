from datetime import datetime
from email.utils import parsedate_to_datetime


def timestamp(value) -> int | None:
    if type(value) is int:
        return value if 0 <= value <= 253402300799 else None
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        try:
            stamp = datetime.fromisoformat(value.strip())
        except ValueError:
            stamp = parsedate_to_datetime(value)
        return int(stamp.timestamp()) if stamp.tzinfo else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None
