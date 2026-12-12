import json
import logging
from datetime import date

from lxml import html as lh

from .diary_tables import STONE_AND_POUNDS, parse_number
from .entry_matching import DiaryLookupError
from .mfp_web import (
    ORIGIN,
    api_headers,
    api_url,
    get_document,
    get_json,
    require_status,
    site_url,
)
from .weight_units import account_weight_unit, convert_weight, normalize_weight_unit

logger = logging.getLogger(__name__)


# The website's own calls, copied from the browser's network tab: saving a
# weigh-in is a PUT to an "upsert" route that names the unit and replaces the
# date's weigh-in, and deleting one is a DELETE on its id. The v2 API this
# replaced took a bare value as pounds and ignored a second POST for a date,
# so a 74.5 kg weigh-in stayed at 33.8 kg.
UPSERT_PATH = "api/services/incubator/measurements/upsert"
DELETE_PATH = "api/user-measurements/measurements"
UPSERT_UNIT = "kilograms"  # the unit the website sends; the only one seen working


def _site_headers(client, extra: dict | None = None) -> dict:
    return api_headers(
        client,
        {
            "Accept": "application/json",
            "Origin": ORIGIN,
            "Referer": site_url(client, "measurements/edit"),
            **(extra or {}),
        },
    )


def _upsert_weight(client, day: date, kilograms: float) -> None:
    resp = client.session.put(
        site_url(client, UPSERT_PATH),
        json={
            "item": {
                "entry_date": day.isoformat(),
                "unit": UPSERT_UNIT,
                "value": kilograms,
                "type": "weight",
            }
        },
        headers=_site_headers(client, {"Content-Type": "application/json"}),
    )
    require_status(resp, "/measurements/upsert", (200, 201, 204))


WEIGHT_TOLERANCE = 0.15  # MFP shows one decimal


class WeightNotSaved(DiaryLookupError):
    pass


def _saved_weight(client, day: date) -> float | None:
    return weight_history(client, day, day).get(day)


def set_weight(client, day: date, value: float) -> dict:
    """Value is in the account's weight unit (unit_preferences.weight on the
    MFP profile). It is converted to kilograms and saved the way the website
    saves it, with its unit named, which replaces any weigh-in already on that
    date. The date is then read back: if it doesn't show the value, this
    raises instead of reporting a weigh-in that was not saved. Without a
    profile unit nothing is sent, since the number couldn't be interpreted."""
    account_unit = account_weight_unit(client)
    if account_unit is None:
        raise WeightNotSaved(
            "Couldn't read the weight unit from the MyFitnessPal profile, so "
            f"{value} wasn't logged: it could be read in the wrong unit."
        )
    _upsert_weight(client, day, round(convert_weight(value, account_unit, "kg"), 2))
    saved = _saved_weight(client, day)
    if saved is None or abs(saved - value) > WEIGHT_TOLERANCE:
        shown = "nothing" if saved is None else f"{saved} {account_unit}"
        raise WeightNotSaved(
            f"Logged {value} {account_unit} for {day.isoformat()}, but MyFitnessPal "
            f"shows {shown} for that date. Don't report it as saved: check the "
            "weigh-in in the app, or call fitness_get_weight_entries to see "
            "what was stored."
        )
    return {
        "day": day.isoformat(),
        "weight": saved,
        "unit": account_unit,
        "verified": True,
    }


def delete_weight(client, entry_id: str) -> None:
    """Deletes one weigh-in by the id fitness_get_weight_entries lists."""
    entry_id = str(entry_id).strip()
    if not entry_id.isdigit():
        raise ValueError(
            "entry_id must be a weigh-in id as listed by fitness_get_weight_entries"
        )
    resp = client.session.delete(
        site_url(client, f"{DELETE_PATH}/{entry_id}"), headers=_site_headers(client)
    )
    require_status(resp, "/user-measurements/measurements", (200, 204))


TIMESTAMP_FIELDS = ("updated_at", "updatedAt", "created_at", "createdAt")


class WeightReadError(RuntimeError):
    pass


def _item_day(item: dict) -> date:
    return date.fromisoformat(str(item["date"])[:10])


def _looks_like_weigh_in(node: dict) -> bool:
    if not node.get("date") or node.get("value") is None:
        return False
    if node.get("type") not in (None, "Weight", "weight"):
        return False
    try:
        _item_day(node)
    except ValueError:
        return False
    return True


def _walk(node, query=None):
    """Weigh-in-like dicts anywhere in a JSON tree, with the react-query key
    they sit under when there is one. Searching the whole tree instead of a
    fixed path keeps working when MyFitnessPal reshapes __NEXT_DATA__ (it
    dropped `dehydratedState`, which silently stopped every weight sync)."""
    if isinstance(node, dict):
        if "queryKey" in node and "state" in node:
            query = node["queryKey"]
        if _looks_like_weigh_in(node):
            yield node, query
            return
        for value in node.values():
            yield from _walk(value, query)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value, query)


def page_items(doc: lh.HtmlElement) -> list[dict]:
    """Every weigh-in on a measurements page, as MFP sent it, tagged with the
    query it came from (`query`) and its position (`position`). The same date
    can appear more than once (a corrected weigh-in next to the old one)."""
    items = []
    for script in doc.xpath("//script[@id='__NEXT_DATA__']"):
        try:
            payload = json.loads(script.text or "")
        except ValueError:
            continue
        for item, query in _walk(payload):
            if query is not None and "measurements" not in query:
                continue
            items.append({**item, "query": query or ["page"], "position": len(items)})
    return items


def api_items(client) -> list[dict]:
    """Weigh-ins from the v2 API the web app reads (GET v2/measurements)."""
    data = get_json(client, api_url(client, "measurements") + "?type=Weight")
    items = data.get("items") if isinstance(data, dict) else None
    return [
        {**item, "query": ["api", "v2/measurements"], "position": position}
        for position, item in enumerate(items or [])
        if isinstance(item, dict) and _looks_like_weigh_in(item)
    ]


def _item_weight(item: dict, unit: str | None) -> float:
    text = str(item["value"])
    value = parse_number(text)
    item_unit = normalize_weight_unit(item.get("unit"))
    if STONE_AND_POUNDS.match(text):
        item_unit = "lb"  # parse_number turns "12 st 3 lb" into pounds
    return round(convert_weight(value, item_unit, unit), 2)


def _preference(item: dict) -> tuple:
    """Which of several items for one date is the weigh-in MFP shows: the
    API's over the page's, the page's weight list over other queries, then
    the most recently updated, then the first one listed."""
    query = item["query"]
    if query[:1] == ["api"]:
        source = 2
    elif len(query) >= 2 and query[:2] == ["measurements", "Weight"]:
        source = 1
    else:
        source = 0
    stamp = next((str(item[f]) for f in TIMESTAMP_FIELDS if item.get(f)), "")
    return (source, stamp, -item["position"])


def _choose(items: list[dict]) -> dict[date, dict]:
    chosen: dict[date, dict] = {}
    for item in items:
        day = _item_day(item)
        if day not in chosen or _preference(item) > _preference(chosen[day]):
            chosen[day] = item
    return chosen


def page_weights(doc: lh.HtmlElement, unit: str | None = None) -> dict[date, float]:
    """One weight per date, in `unit` (the account's): each item carries its
    own unit and is converted when it differs."""
    return {
        day: _item_weight(item, unit) for day, item in _choose(page_items(doc)).items()
    }


def _pages(client, since: date):
    page = 1
    while True:
        url = site_url(
            client, "measurements/edit", params={"page": page, "type": "Weight"}
        )
        doc = get_document(client, url)
        dates = [_item_day(item) for item in page_items(doc)]
        yield doc
        if not dates or min(dates) <= since:
            return
        page += 1


def _reraise_auth(exc: Exception) -> None:
    from .mfp_client import is_auth_error

    if is_auth_error(exc):
        raise exc


def _collect(client, since: date) -> tuple[list[dict], list[str], bool]:
    """Weigh-ins from the API, plus the measurements page when the API has
    none reaching back to `since`. A failing source is logged and reported,
    never swallowed; the last value says whether every source tried failed."""
    items: list[dict] = []
    errors: list[str] = []
    tried = 0
    sources = [("v2/measurements", lambda: api_items(client))]
    for name, read in sources:
        tried += 1
        try:
            items += read()
        except Exception as exc:
            _reraise_auth(exc)
            errors.append(f"{name}: {type(exc).__name__}: {exc}")
            logger.warning("reading weigh-ins from %s failed: %s", name, exc)
    if not any(_item_day(item) <= since for item in items):
        tried += 1
        try:
            for doc in _pages(client, since):
                items += page_items(doc)
        except Exception as exc:
            _reraise_auth(exc)
            errors.append(f"measurements page: {type(exc).__name__}: {exc}")
            logger.warning(
                "reading weigh-ins from the measurements page failed: %s", exc
            )
    for position, item in enumerate(items):
        item["position"] = position
    return items, errors, len(errors) == tried


def weight_history(client, since: date, until: date) -> dict[date, float]:
    unit = account_weight_unit(client)
    items, errors, all_failed = _collect(client, since)
    if all_failed:
        raise WeightReadError("couldn't read weigh-ins: " + "; ".join(errors))
    return {
        day: _item_weight(item, unit)
        for day, item in _choose(items).items()
        if since <= day <= until
    }


def weight_entries(client, since: date, until: date) -> dict:
    """The raw weigh-ins MFP holds between since and until, duplicates
    included, each with its source, its own unit, its value in the account's
    unit, and whether it is the one kept for its date; `errors` lists the
    sources that failed, so a wrong reading can be traced to its origin."""
    unit = account_weight_unit(client)
    items, errors, _ = _collect(client, since)
    chosen = _choose(items)
    entries = [
        {
            **{k: v for k, v in item.items() if k != "position"},
            "value_in_account_unit": _item_weight(item, unit),
            "kept_for_date": chosen[_item_day(item)]["position"] == item["position"],
        }
        for item in items
        if since <= _item_day(item) <= until
    ]
    return {"account_unit": unit, "errors": errors, "entries": entries}
