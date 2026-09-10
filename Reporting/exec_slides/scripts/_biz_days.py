from datetime import date, timedelta


def biz_days(as_of: date, n: int) -> list[date]:
    """Return the n most recent Mon-Fri days ending on or before as_of (desc order)."""
    result: list[date] = []
    d = as_of
    while len(result) < n:
        if d.weekday() < 5:
            result.append(d)
        d -= timedelta(days=1)
    return result
