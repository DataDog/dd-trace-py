"""Parsing for four-digit-year ISO timestamps with nanosecond precision."""

from datetime import datetime
import re
from typing import Any
from typing import Optional


_TIMESTAMP = re.compile(
    r"^([0-9]{4})-([0-9]{2})-([0-9]{2})[Tt]([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.([0-9]+))?([Zz]|([+-])([0-9]{2}):([0-9]{2}))$"
)


def parse_iso8601_instant(value: Any) -> Optional[tuple[int, str]]:
    """Return UTC seconds and fractional digits, truncating after nanoseconds."""
    if not isinstance(value, str):
        return None
    match = _TIMESTAMP.fullmatch(value)
    if match is None:
        return None
    year, month, day, hour, minute, second, fraction, zone, sign, zone_hour, zone_minute = match.groups()
    try:
        # Year zero shares year 400's leap calendar but is outside datetime's range.
        date = datetime(int(year) or 400, int(month), int(day), int(hour), int(minute), int(second))
        days = date.toordinal() - 719163 - (146097 if int(year) == 0 else 0)
        seconds = days * 86400 + date.hour * 3600 + date.minute * 60 + date.second
        if zone.lower() != "z":
            if int(zone_hour) > 23 or int(zone_minute) > 59:
                return None
            offset = int(zone_hour) * 3600 + int(zone_minute) * 60
            seconds += offset if sign == "-" else -offset
        # The normalized UTC instant must also have a four-digit year.
        if not -62167219200 <= seconds < 253402300800:
            return None
        return seconds, (fraction or "")[:9].rstrip("0")
    except (ValueError, OverflowError):
        return None
