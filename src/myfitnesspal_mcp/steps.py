from datetime import date, timedelta
from urllib import parse

from .mfp_web import api_url, get_json

MAX_RANGE_DAYS = 31


# The web app asks for `types=steps_aggregate`; the bracketed `types[]=` form
# that api_url's fields produce gets HTTP 400, so the query is built here.
def steps_url(client, day: date) -> str:
    query = parse.urlencode({"entry_date": day.isoformat(), "types": "steps_aggregate"})
    return f"{api_url(client, 'diary')}?{query}"


def daily_steps(client, day: date) -> int | None:
    """None when MFP has no steps_aggregate item for the day, which is what
    an unsynced day looks like."""
    data = get_json(client, steps_url(client, day)) or {}
    for item in data.get("items") or []:
        if item.get("type") == "steps_aggregate" and item.get("steps") is not None:
            return int(item["steps"])
    return None


def steps_range(client, start: date, end: date) -> list[dict]:
    if start > end:
        raise ValueError(
            f"start ({start.isoformat()}) must be on or before end ({end.isoformat()})"
        )
    span = (end - start).days + 1
    if span > MAX_RANGE_DAYS:
        raise ValueError(
            f"{start.isoformat()} to {end.isoformat()} is {span} days; ask for at "
            f"most {MAX_RANGE_DAYS} days per call and split longer ranges"
        )
    days = [start + timedelta(days=offset) for offset in range(span)]
    return [{"date": d.isoformat(), "steps": daily_steps(client, d)} for d in days]
