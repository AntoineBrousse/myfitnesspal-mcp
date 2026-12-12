import datetime
import json
from pathlib import Path

from lxml import html as lh

from myfitnesspal_mcp import measurements

TODAY = datetime.date(2026, 7, 8)
FIXTURES = Path(__file__).parent / "fixtures"


def test_set_weight_sends_what_the_website_sends(client, make_response):
    """The request the website sends to save a 74.5 kg weigh-in, copied from
    the browser's network tab on 2026-12-12."""
    client.weight_unit = "kg"
    client.session.route("PUT", "measurements/upsert", make_response(json_data={}))
    client.session.route(
        "GET",
        "v2/measurements",
        make_response(
            json_data={
                "items": [
                    {
                        "type": "Weight",
                        "date": "2026-07-08",
                        "value": 74.5,
                        "unit": "kilograms",
                    }
                ]
            }
        ),
    )
    result = measurements.set_weight(client, TODAY, 74.5)
    assert result == {
        "day": "2026-07-08",
        "weight": 74.5,
        "unit": "kg",
        "verified": True,
    }
    method, url, kwargs = client.session.calls[0]
    assert method == "PUT"
    assert url == (
        "https://www.myfitnesspal.com/api/services/incubator/measurements/upsert"
    )
    assert kwargs["json"] == {
        "item": {
            "entry_date": "2026-07-08",
            "unit": "kilograms",
            "value": 74.5,
            "type": "weight",
        }
    }
    assert kwargs["headers"]["Content-Type"] == "application/json"
    assert kwargs["headers"]["Origin"] == "https://www.myfitnesspal.com"


def next_data_page(items):
    data = {
        "queryKey": ["measurements", "Weight", 1],
        "state": {"data": {"items": items}},
    }
    payload = {"props": {"pageProps": {"dehydratedState": {"queries": [data]}}}}
    return f'<script id="__NEXT_DATA__">{json.dumps(payload)}</script>'


def test_page_weights_skip_empty_weigh_ins():
    doc = lh.fromstring((FIXTURES / "measurements.html").read_text())
    assert measurements.page_weights(doc) == {
        datetime.date(2026, 7, 8): 80.4,
        datetime.date(2026, 7, 5): 80.9,
        datetime.date(2026, 6, 28): 81.6,
    }


def test_weight_history_pages_back_until_the_start(client, make_response):
    older = [{"date": "2026-06-20", "value": 82.0}, {"date": "2026-06-01", "value": 83}]
    client.session.route(
        "GET",
        "measurements/edit?page=1&type=Weight",
        make_response(text=(FIXTURES / "measurements.html").read_text()),
    )
    client.session.route(
        "GET",
        "measurements/edit?page=2&type=Weight",
        make_response(text=next_data_page(older)),
    )
    since = datetime.date(2026, 6, 10)
    history = measurements.weight_history(
        client, since, until=datetime.date(2026, 7, 6)
    )
    assert history == {
        datetime.date(2026, 7, 5): 80.9,
        datetime.date(2026, 6, 28): 81.6,
        datetime.date(2026, 6, 20): 82.0,
    }
    # The fake client has no v2/measurements route, so the API read fails
    # and the page is the fallback: two page requests.
    pages = [url for _, url, _ in client.session.calls if "measurements/edit" in url]
    assert len(pages) == 2


def test_weight_history_stops_on_an_empty_page(client, make_response):
    client.session.route(
        "GET", "measurements/edit", make_response(text=next_data_page([]))
    )
    assert measurements.weight_history(client, datetime.date(2026, 1, 1), TODAY) == {}
    pages = [url for _, url, _ in client.session.calls if "measurements/edit" in url]
    assert len(pages) == 1
