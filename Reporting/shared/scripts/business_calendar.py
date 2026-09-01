"""business_calendar.py — Client-configurable business-day calendar math.

Shared, source-agnostic utility (used first by JIRA/scripts/raid_hygiene.py,
but deliberately free of any JIRA/Smartsheet-specific imports so any future
module can reuse it) for computing ages, staleness, and SLA windows in
*business days* rather than raw calendar days.

Every real engagement has its own weekend definition (most run Sat/Sun, some
run Fri/Sat) and its own holiday calendar (a client's corporate holidays, not
a generic US-federal list) — hard-coding either, as health_report/hr_data.py's
`_us_federal_holidays` does, silently produces wrong SLA math for any other
client. This module takes both as data, loaded from an engagement's config
(``business_calendar`` section — see
JIRA/config/profiles/raid_hygiene_config_sw_bios.json for the shape), so the
same code works for every calendar without a single hard-coded date.

Usage
-----
    from business_calendar import BusinessCalendar, parse_iso_date

    cal = BusinessCalendar.from_config(engagement_config)
    cal.is_business_day(date(2026, 8, 29))          # -> True/False
    cal.business_days_between(start_date, as_of)     # signed business-day age
    cal.add_business_days(start_date, 5)             # shift by N business days

Design notes
------------
- ``business_days_between(start, end)`` is signed: positive when end is after
  start, negative when end is before start (a data-quality signal in its own
  right — callers use a negative result to flag "negative age" rather than
  silently clamping to zero).
- ``weekend_days`` uses Python's ``date.weekday()`` convention: Monday=0 ...
  Sunday=6. Default is Saturday/Sunday ({5, 6}) when a config omits it.
- Holidays are exact ISO dates (``YYYY-MM-DD``), not recurring rules — this
  keeps the calendar dead simple to author and audit per engagement. A client
  observing a holiday on a weekend is a no-op (already excluded).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

# ---------------------------------------------------------------------------
# Date parsing — tolerant of the handful of shapes seen across ingested data:
# date-only ISO, full ISO datetime (with/without trailing Z or fractional
# seconds). Returns None (never raises) so callers can treat an unparseable
# value as an explicit hygiene finding rather than a crash.
# ---------------------------------------------------------------------------

_DATETIME_FORMATS = (
    "%Y-%m-%dT%H:%M:%S.%f%z",
    "%Y-%m-%dT%H:%M:%S%z",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d",
)


def parse_iso_date(value) -> date | None:
    """Parse an ISO date/datetime string down to its ``date`` component.

    Accepts a trailing 'Z' (UTC marker) by normalizing it to '+00:00' first.
    Returns None for blank, None, or unparseable input — callers use that to
    raise an explicit "unparseable date" finding rather than guessing.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    for fmt in _DATETIME_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    # Last resort: fromisoformat handles a couple of shapes strptime's fixed
    # format list above doesn't (e.g. ISO with a colon in the UTC offset).
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# BusinessCalendar
# ---------------------------------------------------------------------------

_DEFAULT_WEEKEND_DAYS = frozenset({5, 6})  # Saturday, Sunday


@dataclass(frozen=True)
class BusinessCalendar:
    """A client's business-day calendar: which weekdays are weekends, and
    which specific dates are observed holidays."""

    weekend_days: frozenset = field(default_factory=lambda: _DEFAULT_WEEKEND_DAYS)
    holidays: frozenset = field(default_factory=frozenset)

    @classmethod
    def from_config(cls, config: dict | None) -> "BusinessCalendar":
        """Build a BusinessCalendar from an engagement config's
        ``business_calendar`` section.

        Expected shape::

            {
              "business_calendar": {
                "weekend_days": [5, 6],
                "holidays": ["2026-01-01", "2026-12-25"]
              }
            }

        Missing/empty config falls back to a Saturday/Sunday weekend with no
        holidays. Unparseable holiday strings are skipped rather than raised
        — a malformed calendar entry shouldn't crash the whole hygiene run.
        """
        cal_cfg = (config or {}).get("business_calendar") or {}
        raw_weekend = cal_cfg.get("weekend_days")
        if raw_weekend:
            weekend_days = frozenset(int(d) for d in raw_weekend)
        else:
            weekend_days = _DEFAULT_WEEKEND_DAYS
        holidays = frozenset(
            d for d in (parse_iso_date(h) for h in cal_cfg.get("holidays") or []) if d is not None
        )
        return cls(weekend_days=weekend_days, holidays=holidays)

    # -- Core predicate ------------------------------------------------------

    def is_business_day(self, value: date) -> bool:
        if value.weekday() in self.weekend_days:
            return False
        if value in self.holidays:
            return False
        return True

    # -- Shifting --------------------------------------------------------

    def add_business_days(self, start: date, amount: int) -> date:
        """Return the date *amount* business days after *start* (negative
        *amount* moves backward). ``start`` itself is never counted — this
        mirrors "5 business days from today", not "today counts as day 1"."""
        if amount == 0:
            return start
        current = start
        step = 1 if amount > 0 else -1
        remaining = abs(amount)
        while remaining > 0:
            current += timedelta(days=step)
            if self.is_business_day(current):
                remaining -= 1
        return current

    def next_business_day(self, value: date) -> date:
        return self.add_business_days(value, 1)

    def previous_business_day(self, value: date) -> date:
        return self.add_business_days(value, -1)

    # -- Measuring ---------------------------------------------------------

    def business_days_between(self, start: date, end: date) -> int:
        """Signed count of business days from *start* to *end*.

        Zero when start == end. Positive when end is after start (the normal
        "age" / "staleness" direction); negative when end is before start —
        callers use a negative result as a data-quality signal ("negative
        age": a first-seen/last-updated timestamp that is somehow in the
        future relative to the as-of date), not something to clamp away.
        """
        if end == start:
            return 0
        if end < start:
            return -self.business_days_between(end, start)
        count = 0
        current = start
        while current < end:
            current += timedelta(days=1)
            if self.is_business_day(current):
                count += 1
        return count

    # Alias — same computation, clearer name at call sites that are
    # specifically computing "how old is this item as of today".
    def age_in_business_days(self, reference: date, as_of: date) -> int:
        return self.business_days_between(reference, as_of)
