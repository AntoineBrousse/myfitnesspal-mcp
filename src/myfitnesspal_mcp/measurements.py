import json
from datetime import date

from lxml import html as lh

from .diary_tables import STONE_AND_POUNDS, parse_number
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


def set_weight(client, day: date, value: float) -> dict:
    """Value is in the account's weight unit (unit_preferences.weight on the
    MFP profile). The v2 API does not necessarily store a bare value in that
    unit: it tags the item it stored with its own unit. When that unit differs
    from the account's, the value was misread (a 73.5 kg weigh-in stored as
    73.5 lb), so it is re-posted converted into the API's unit; re-logging the
    same date replaces the entry. The result is always in the account's unit."""
    account_unit = account_weight_unit(client)
    item = _post_weight(client, day, value)
    stored_unit = normalize_weight_unit(item.get("unit"))
    if account_unit and stored_unit and stored_unit != account_unit:
        item = _post_weight(
            client, day, round(convert_weight(value, account_unit, stored_unit), 2)
        )
        stored_unit = normalize_weight_unit(item.get("unit"))
    weight = convert_weight(float(item["value"]), stored_unit, account_unit)
    return {
        "day": item["date"],
        "weight": round(weight, 2),
        "unit": account_unit or stored_unit or item.get("unit"),
    }


def page_weights(doc: lh.HtmlElement, unit: str | None = None) -> dict[date, float]:
    """The measurements page is a Next.js app: its entries sit in the
    dehydrated query cache in __NEXT_DATA__. Each item carries its own unit;
    values come back in `unit` (the account's), converted when they differ."""
    weights = {}
    for script in doc.xpath("//script[@id='__NEXT_DATA__']"):
        queries = json.loads(script.text)["props"]["pageProps"]["dehydratedState"]
        for query in queries["queries"]:
            data = query["state"].get("data")
            if "measurements" not in query["queryKey"] or not isinstance(data, dict):
                continue
            for item in data.get("items", []):
                if item.get("value") is not None:
                    day = date.fromisoformat(item["date"])
                    text = str(item["value"])
                    value = parse_number(text)
                    item_unit = normalize_weight_unit(item.get("unit"))
                    if STONE_AND_POUNDS.match(text):
                        item_unit = "lb"  # parse_number turns "12 st 3 lb" into pounds
                    weights[day] = round(convert_weight(value, item_unit, unit), 2)
    return weights


def weight_history(client, since: date, until: date) -> dict[date, float]:
    unit = account_weight_unit(client)
    weights: dict[date, float] = {}
    page = 1
    while True:
        url = site_url(
            client, "measurements/edit", params={"page": page, "type": "Weight"}
        )
        found = page_weights(get_document(client, url), unit)
        weights.update(found)
        if not found or min(found) <= since:
            break
        page += 1
    return {day: value for day, value in weights.items() if since <= day <= until}
