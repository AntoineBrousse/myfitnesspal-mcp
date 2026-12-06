import json
from datetime import date

from lxml import html as lh

from .diary_tables import STONE_AND_POUNDS, parse_number
from .entry_matching import DiaryLookupError
from .mfp_web import api_headers, api_url, get_document, require_status, site_url
from .weight_units import account_weight_unit, convert_weight, normalize_weight_unit


def _post_weight(client, day: date, value: float) -> dict:
    resp = client.session.post(
        api_url(client, "measurements"),
        json={"items": [{"type": "Weight", "value": value, "date": day.isoformat()}]},
        headers=api_headers(
            client, {"Accept": "application/json", "Content-Type": "application/json"}
        ),
    )
    require_status(resp, "/v2/measurements", (200, 201))
    return resp.json()["items"][0]


WEIGHT_TOLERANCE = 0.15  # MFP shows one decimal


class WeightNotSaved(DiaryLookupError):
    pass


def _saved_weight(client, day: date) -> float | None:
    return weight_history(client, day, day).get(day)


def set_weight(client, day: date, value: float) -> dict:
    """Value is in the account's weight unit (unit_preferences.weight on the
    MFP profile). The v2 API takes a bare value as pounds: that is how a
    73.5 kg weigh-in logged through this tool was saved as 73.5 lb and showed
    as 33.3 kg. So the weigh-in is checked twice:

    1. the unit the API says it stored: if it differs from the account's, the
       value is re-posted converted into it;
    2. what MyFitnessPal then shows for the date, read back from the
       measurements page: if it is the value taken as pounds, it is re-posted
       converted to pounds; if it is still not the value asked for, this
       raises instead of reporting a weigh-in that was not saved.

    Re-logging a date replaces its weigh-in. Results are in the account's
    unit. Without a profile unit the value is posted as given, unchecked."""
    account_unit = account_weight_unit(client)
    item = _post_weight(client, day, value)
    stored_unit = normalize_weight_unit(item.get("unit"))
    if account_unit and stored_unit and stored_unit != account_unit:
        item = _post_weight(
            client, day, round(convert_weight(value, account_unit, stored_unit), 2)
        )
        stored_unit = normalize_weight_unit(item.get("unit"))
    if account_unit is None:
        return {
            "day": item["date"],
            "weight": float(item["value"]),
            "unit": stored_unit or item.get("unit"),
            "verified": False,
        }

    saved = _saved_weight(client, day)
    read_as_pounds = round(convert_weight(value, "lb", account_unit), 2)
    if (
        saved is not None
        and account_unit != "lb"
        and abs(saved - value) > WEIGHT_TOLERANCE
        and abs(saved - read_as_pounds) <= WEIGHT_TOLERANCE
    ):
        _post_weight(client, day, round(convert_weight(value, account_unit, "lb"), 2))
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


TIMESTAMP_FIELDS = ("updated_at", "updatedAt", "created_at", "createdAt")


def page_items(doc: lh.HtmlElement) -> list[dict]:
    """Every weigh-in item on a measurements page, as MFP sent it, tagged with
    the query it came from (`query`) and its position on the page (`position`).
    The page is a Next.js app: entries sit in the dehydrated query cache in
    __NEXT_DATA__, and the same date can appear more than once (a corrected
    weigh-in next to the old one, or another query such as a chart)."""
    items = []
    for script in doc.xpath("//script[@id='__NEXT_DATA__']"):
        queries = json.loads(script.text)["props"]["pageProps"]["dehydratedState"]
        for query in queries["queries"]:
            data = query["state"].get("data")
            if "measurements" not in query["queryKey"] or not isinstance(data, dict):
                continue
            for item in data.get("items", []):
                if item.get("date") and item.get("value") is not None:
                    tagged = {**item, "query": query["queryKey"]}
                    tagged["position"] = len(items)
                    items.append(tagged)
    return items


def _item_weight(item: dict, unit: str | None) -> float:
    text = str(item["value"])
    value = parse_number(text)
    item_unit = normalize_weight_unit(item.get("unit"))
    if STONE_AND_POUNDS.match(text):
        item_unit = "lb"  # parse_number turns "12 st 3 lb" into pounds
    return round(convert_weight(value, item_unit, unit), 2)


def _preference(item: dict) -> tuple:
    """Which of several items for one date is the weigh-in MFP shows: one
    from the weight list itself (["measurements", "Weight", page]) over other
    queries, then the most recently updated, then the first on the page."""
    query = item["query"]
    from_weight_list = len(query) >= 2 and query[:2] == ["measurements", "Weight"]
    stamp = next((str(item[f]) for f in TIMESTAMP_FIELDS if item.get(f)), "")
    return (from_weight_list, stamp, -item["position"])


def _chosen_items(doc: lh.HtmlElement) -> dict[date, dict]:
    chosen: dict[date, dict] = {}
    for item in page_items(doc):
        day = date.fromisoformat(item["date"])
        if day not in chosen or _preference(item) > _preference(chosen[day]):
            chosen[day] = item
    return chosen


def page_weights(doc: lh.HtmlElement, unit: str | None = None) -> dict[date, float]:
    """One weight per date, in `unit` (the account's): each item carries its
    own unit and is converted when it differs. When a date appears more than
    once, the item `_preference` ranks first wins."""
    return {day: _item_weight(item, unit) for day, item in _chosen_items(doc).items()}


def _pages(client, since: date):
    page = 1
    while True:
        url = site_url(
            client, "measurements/edit", params={"page": page, "type": "Weight"}
        )
        doc = get_document(client, url)
        dates = [date.fromisoformat(item["date"]) for item in page_items(doc)]
        yield doc
        if not dates or min(dates) <= since:
            return
        page += 1


def weight_history(client, since: date, until: date) -> dict[date, float]:
    unit = account_weight_unit(client)
    weights: dict[date, float] = {}
    for doc in _pages(client, since):
        for day, value in page_weights(doc, unit).items():
            weights.setdefault(day, value)  # a newer page wins over an older one
    return {day: value for day, value in weights.items() if since <= day <= until}


def weight_entries(client, since: date, until: date) -> dict:
    """The raw weigh-ins MFP holds between since and until, duplicates
    included, each with its own unit, its value in the account's unit, and
    whether it is the one kept for its date, so a wrong reading can be traced
    to the item it came from."""
    unit = account_weight_unit(client)
    entries = []
    for doc in _pages(client, since):
        chosen = _chosen_items(doc)
        for item in page_items(doc):
            day = date.fromisoformat(item["date"])
            if since <= day <= until:
                entries.append(
                    {
                        **{k: v for k, v in item.items() if k != "position"},
                        "value_in_account_unit": _item_weight(item, unit),
                        "kept_for_date": chosen[day]["position"] == item["position"],
                    }
                )
    return {"account_unit": unit, "entries": entries}
