import re
from datetime import date, datetime, timedelta

import pytz

DAY_MAP = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
}

MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_MONTH = (
    r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|"
    r"aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_MONTH_DAY = re.compile(rf"\b{_MONTH}\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b(?:,?\s+(\d{{4}}))?")
_DAY_MONTH = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}\b(?:,?\s+(\d{{4}}))?")


def is_valid_timezone(tz: str) -> bool:
    try:
        pytz.timezone(tz)
    except (pytz.UnknownTimeZoneError, AttributeError):
        return False
    return True


def local_now(tz: str = "UTC") -> datetime:
    """Current wall-clock time in `tz`, naive like the stored appointment times."""
    return datetime.now(pytz.timezone(tz)).replace(tzinfo=None)


def _build_date(year: int | None, month: int, day: int, today: date) -> date | None:
    try:
        if year is not None:
            return date(year + 2000 if year < 100 else year, month, day)
        candidate = date(today.year, month, day)
        # Without a year, people mean the next occurrence, not one already gone.
        return candidate if candidate >= today else date(today.year + 1, month, day)
    except ValueError:
        return None


def parse_relative_date(text: str, tz: str = "UTC") -> date | None:
    text_lower = text.lower().strip()
    today = local_now(tz).date()

    iso = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", text_lower)
    if iso:
        return _build_date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)), today)

    if re.search(r"\bday after tomorrow\b", text_lower):
        return today + timedelta(days=2)
    if re.search(r"\btoday\b", text_lower):
        return today
    if re.search(r"\btomorrow\b", text_lower):
        return today + timedelta(days=1)

    match = _MONTH_DAY.search(text_lower)
    if match:
        year = int(match.group(3)) if match.group(3) else None
        return _build_date(year, MONTH_MAP[match.group(1)[:3]], int(match.group(2)), today)
    match = _DAY_MONTH.search(text_lower)
    if match:
        year = int(match.group(3)) if match.group(3) else None
        return _build_date(year, MONTH_MAP[match.group(2)[:3]], int(match.group(1)), today)

    # DD/MM[/YYYY], or DD-MM-YYYY. A bare "2-3" is more likely a time range.
    match = (
        re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{4}|\d{2}))?\b", text_lower)
        or re.search(r"\b(\d{1,2})-(\d{1,2})-(\d{4}|\d{2})\b", text_lower)
    )
    if match:
        day, month = int(match.group(1)), int(match.group(2))
        if month > 12 >= day:  # can only be MM/DD
            day, month = month, day
        return _build_date(int(match.group(3)) if match.group(3) else None, month, day, today)

    for day_name, day_num in DAY_MAP.items():
        if re.search(rf"\b{day_name}\b", text_lower):
            days_ahead = (day_num - today.weekday()) % 7
            if days_ahead == 0:
                days_ahead = 7
            if re.search(r"\bnext\b", text_lower):
                days_ahead += 7
            return today + timedelta(days=days_ahead)

    return None


def parse_time_of_day(text: str) -> str | None:
    text_lower = text.lower().strip()
    text_lower = re.sub(r"(?<![a-z])([ap])\.\s?m\b\.?", r"\1m", text_lower)
    # "Good morning, ..." is a greeting, not a requested time.
    text_lower = re.sub(r"\bgood (morning|afternoon|evening)\b", " ", text_lower)

    hhmm = re.search(r"\b(\d{1,2}):(\d{2})\s*(am|pm)?\b", text_lower)
    if hhmm:
        hour, minute, ampm = int(hhmm.group(1)), int(hhmm.group(2)), hhmm.group(3)
        if ampm == "pm" and hour < 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return f"{hour:02d}:{minute:02d}"

    hampm = re.search(r"\b(\d{1,2})\s*(am|pm)\b", text_lower)
    if hampm:
        hour, ampm = int(hampm.group(1)), hampm.group(2)
        if ampm == "pm" and hour < 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        if 0 <= hour <= 23:
            return f"{hour:02d}:00"

    if re.fullmatch(r"\d{1,2}", text_lower):
        hour = int(text_lower)
        if 0 <= hour <= 23:
            return f"{hour:02d}:00"

    if "midnight" in text_lower:
        return "00:00"
    if "morning" in text_lower:
        return "09:00"
    if "afternoon" in text_lower:
        return "14:00"
    if "evening" in text_lower:
        return "18:00"
    if re.search(r"\b(noon|midday)\b", text_lower):
        return "12:00"

    return None


def convert_to_utc(dt: datetime, from_tz: str) -> datetime:
    if dt.tzinfo is None:
        tz_obj = pytz.timezone(from_tz)
        dt = tz_obj.localize(dt)
    return dt.astimezone(pytz.UTC)


def convert_from_utc(dt: datetime, to_tz: str) -> datetime:
    if dt.tzinfo is None:
        dt = pytz.UTC.localize(dt)
    tz_obj = pytz.timezone(to_tz)
    return dt.astimezone(tz_obj)


def format_datetime(dt: datetime, tz: str = "UTC", fmt: str = "%A, %B %d at %I:%M %p") -> str:
    local_dt = convert_from_utc(dt, tz) if dt.tzinfo else dt
    return local_dt.strftime(fmt)


def get_day_of_week(d: date) -> int:
    return d.weekday()


def is_within_business_hours(dt: datetime, open_time: str, close_time: str) -> bool:
    time_str = dt.strftime("%H:%M")
    return open_time <= time_str < close_time


def add_minutes(time_str: str, minutes: int) -> str:
    h, m = map(int, time_str.split(":"))
    total = h * 60 + m + minutes
    return f"{total // 60:02d}:{total % 60:02d}"


def time_to_minutes(time_str: str) -> int:
    h, m = map(int, time_str.split(":"))
    return h * 60 + m


def minutes_to_time(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"
