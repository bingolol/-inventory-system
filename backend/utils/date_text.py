"""Date text for read-only views; preserves unknown and non-date source values."""
from datetime import date, datetime
from typing import Any, Optional


def iso_date(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)[:10]
