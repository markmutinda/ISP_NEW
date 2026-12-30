"""
Holiday (seasonal) theme scheduling for the customer-facing portals.

A tenant keeps their regular theme and can book a holiday theme (Christmas or New Year)
for a date window. While today is inside the window the holiday theme is served;
before and after it the regular theme is. Dates are inclusive and use the server's
local date (settings.TIME_ZONE), so the switch happens at local midnight.
"""
from datetime import date

from django.utils import timezone

# Theme ids that are holiday themes (validated on save)
# Christmas: 23 Advent Calendar, 24 Silent Night. New Year: 25 Midnight Countdown, 26 Resolutions.
HOTSPOT_HOLIDAY_TEMPLATES = {23, 24, 25, 26}
# Christmas: Yuletide, Snowfall. New Year: Midnight Gala, New Dawn.
PPPOE_HOLIDAY_THEMES = {'yuletide', 'snowfall', 'midnight-gala', 'new-dawn'}
HOLIDAY_PRESETS = {
    'holiday-season', 'december', 'christmas-week',          # Christmas
    'new-year-week', 'new-years-eve', 'first-week',          # New Year
    'open', 'custom', '',
}


def _as_date(value):
    if value is None or isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def holiday_active(start, end, today=None):
    """True when today is within [start, end] (end may be open)."""
    start, end = _as_date(start), _as_date(end)
    if not start:
        return False
    today = today or timezone.localdate()
    return start <= today and (end is None or today <= end)


def resolve_theme(regular, holiday, start, end, today=None):
    """The theme to serve right now."""
    return holiday if holiday and holiday_active(start, end, today) else regular


def holiday_payload(theme, start, end):
    """Compact schedule embedded in cached payloads, resolved per request."""
    if not theme or not start:
        return None
    return {
        'theme': theme,
        'start': _as_date(start).isoformat(),
        'end': _as_date(end).isoformat() if end else None,
    }


def validate_window(start, end):
    """Error message or None."""
    start, end = _as_date(start), _as_date(end)
    if not start:
        return 'Choose when the holiday theme starts.'
    if end and end < start:
        return 'The end date must be on or after the start date.'
    return None
