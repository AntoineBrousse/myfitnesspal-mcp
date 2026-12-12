import datetime
import json

import pytest

from myfitnesspal_mcp import measurements, mfp_client
from myfitnesspal_mcp.weight_units import (
    convert_weight,
    normalize_weight_unit,
    profile_weight_unit,
)

DAY = datetime.date(2026, 12, 5)
KG_PER_LB = 0.45359237


def page(items):
    data = {
        "queryKey": ["measurements", "Weight", 1],
        "state": {"data": {"items": items}},
    }
    payload = {"props": {"pageProps": {"dehydratedState": {"queries": [data]}}}}
    return f'<script id="__NEXT_DATA__">{json.dumps(payload)}</script>'


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("kg", "kg"),
        ("Kilograms", "kg"),
        ("pounds", "lb"),
        ("lbs", "lb"),
        ("stone", "st"),
        ("furlongs", None),
        (None, None),
    ],
)
def test_unit_spellings_normalize(raw, expected):
    assert normalize_weight_unit(raw) == expected


def test_profile_unit_comes_from_unit_preferences():
    assert profile_weight_unit({"unit_preferences": {"weight": "kilograms"}}) == "kg"
    assert profile_weight_unit({"unit_preferences": {"weight": "pounds"}}) == "lb"
    assert profile_weight_unit({}) is None
    assert profile_weight_unit(None) is None


def test_conversion_is_identity_without_both_units():
    assert convert_weight(73.5, "kg", "kg") == 73.5
    assert convert_weight(73.5, None, "kg") == 73.5
    assert convert_weight(73.5, "lb", None) == 73.5
    assert convert_weight(73.5, "lb", "kg") == pytest.approx(73.5 * KG_PER_LB)
    assert convert_weight(14, "lb", "st") == pytest.approx(1.0)


def test_fetch_profile_and_username_share_one_request(client, make_response):
    profile = {"username": "pal", "unit_preferences": {"weight": "kilograms"}}
    client.session.route(
        "GET", "v2/users/user-1?", make_response(json_data={"item": profile})
    )
    fetched = mfp_client.fetch_profile(client)
    assert fetched == profile
    assert mfp_client.resolve_username(client, fetched) == "pal"
    assert len(client.session.calls) == 1
    assert "unit_preferences" in client.session.calls[0][1]


def test_failed_profile_is_empty_not_fatal(client, make_response):
    client.session.route("GET", "v2/users/", make_response(status_code=500))
    assert mfp_client.fetch_profile(client) == {}


def test_page_values_are_converted_to_the_account_unit():
    doc_items = [
        {"date": "2026-12-05", "value": 162.04, "unit": "pounds"},
        {"date": "2026-12-04", "value": 73.9, "unit": "kg"},
        {"date": "2026-12-03", "value": 73.7},
    ]
    from lxml import html as lh

    doc = lh.fromstring(page(doc_items))
    assert measurements.page_weights(doc, "kg") == {
        datetime.date(2026, 12, 5): 73.5,
        datetime.date(2026, 12, 4): 73.9,
        datetime.date(2026, 12, 3): 73.7,
    }
    # Without an account unit nothing is converted (previous behaviour).
    assert measurements.page_weights(doc)[datetime.date(2026, 12, 5)] == 162.04


def test_stone_text_is_read_as_pounds():
    from lxml import html as lh

    doc = lh.fromstring(page([{"date": "2026-12-05", "value": "11 st 8 lb"}]))
    assert measurements.page_weights(doc, "kg") == {
        DAY: round(162 * KG_PER_LB, 2),
    }


class FakeMfpWeights:
    """MFP as captured from the website's network tab on 2026-12-12: a PUT to
    the upsert route names its unit and replaces the date's weigh-in, and
    GET v2/measurements lists weigh-ins in kilograms with their ids."""

    def __init__(self):
        self.kg = {}

    def upsert(self, calls):
        item = calls[-1][2]["json"]["item"]
        assert item["unit"] == "kilograms" and item["type"] == "weight"
        self.kg[item["entry_date"]] = float(item["value"])
        return _response({"item": item})

    def items(self, calls):
        return _response(
            {
                "items": [
                    {
                        "id": str(1000 + i),
                        "type": "Weight",
                        "date": day,
                        "value": round(kg, 1),
                        "unit": "kilograms",
                    }
                    for i, (day, kg) in enumerate(sorted(self.kg.items()))
                ]
            }
        )


def _response(json_data=None, text="", status_code=200):
    from conftest import FakeResponse

    return FakeResponse(status_code=status_code, json_data=json_data, text=text)


@pytest.fixture
def mfp(client):
    fake = FakeMfpWeights()
    client.session.route("PUT", "measurements/upsert", fake.upsert)
    client.session.route("GET", "v2/measurements", fake.items)
    return fake


def _sent(client):
    return [
        c[2]["json"]["item"]["value"] for c in client.session.calls if c[0] == "PUT"
    ]


def test_logging_74_5_kg_sends_kilograms_and_reads_back_74_5(client, mfp):
    client.weight_unit = "kg"
    assert measurements.set_weight(client, DAY, 74.5) == {
        "day": "2026-12-05",
        "weight": 74.5,
        "unit": "kg",
        "verified": True,
    }
    assert _sent(client) == [74.5]
    assert not [c for c in client.session.calls if c[0] == "POST"]


def test_logging_again_replaces_the_weigh_in(client, mfp):
    # The bug of 2026-12-12: a second write for a date was ignored, so a wrong
    # value could not be corrected. The upsert route replaces it.
    client.weight_unit = "kg"
    mfp.kg["2026-12-05"] = 33.8
    assert measurements.set_weight(client, DAY, 74.5)["weight"] == 74.5
    assert measurements.weight_history(client, DAY, DAY) == {DAY: 74.5}


def test_pound_accounts_are_sent_in_kilograms(client, mfp):
    client.weight_unit = "lb"
    result = measurements.set_weight(client, DAY, 164.24)
    assert _sent(client) == [74.5]
    assert result["unit"] == "lb" and result["verified"] is True
    assert result["weight"] == pytest.approx(164.24, abs=0.15)


def test_a_weigh_in_that_does_not_read_back_raises(client, make_response):
    client.weight_unit = "kg"
    client.session.route("PUT", "measurements/upsert", make_response(json_data={}))
    client.session.route(
        "GET",
        "v2/measurements",
        _api([{"type": "Weight", "date": "2026-12-05", "value": 33.8, "unit": "kg"}]),
    )
    with pytest.raises(measurements.WeightNotSaved, match="shows 33.8 kg"):
        measurements.set_weight(client, DAY, 74.5)


def test_a_refused_write_raises(client, make_response):
    client.weight_unit = "kg"
    client.session.route(
        "PUT", "measurements/upsert", make_response(status_code=403, json_data={})
    )
    with pytest.raises(RuntimeError, match="HTTP 403"):
        measurements.set_weight(client, DAY, 74.5)


def test_nothing_is_sent_without_a_profile_unit(client, mfp):
    client.weight_unit = None
    with pytest.raises(measurements.WeightNotSaved, match="wasn't logged"):
        measurements.set_weight(client, DAY, 74.5)
    assert client.session.calls == []


def test_delete_sends_the_websites_delete(client, make_response):
    client.session.route(
        "DELETE", "user-measurements/measurements/", make_response(status_code=204)
    )
    measurements.delete_weight(client, "242880186494885")
    [(method, url, _)] = client.session.calls
    assert method == "DELETE"
    assert url == (
        "https://www.myfitnesspal.com/api/user-measurements/measurements/"
        "242880186494885"
    )


@pytest.mark.parametrize("bad", ["", "12a", "../v2/user", "1/2"])
def test_delete_refuses_anything_but_an_id(client, bad):
    with pytest.raises(ValueError, match="entry_id"):
        measurements.delete_weight(client, bad)
    assert client.session.calls == []


def _doc(queries):
    payload = {"props": {"pageProps": {"dehydratedState": {"queries": queries}}}}
    from lxml import html as lh

    return lh.fromstring(f'<script id="__NEXT_DATA__">{json.dumps(payload)}</script>')


def _weight_list(items, page_number=1):
    return {
        "queryKey": ["measurements", "Weight", page_number],
        "state": {"data": {"items": items}},
    }


def test_a_corrected_weigh_in_wins_over_the_old_one_on_the_same_date():
    # The app shows the correction (73.5 kg); the old 33.3 kg entry is still
    # listed after it. Keeping the last item read back 33.3.
    doc = _doc(
        [
            _weight_list(
                [
                    {"date": "2026-12-05", "value": 73.5, "unit": "kg"},
                    {"date": "2026-12-05", "value": 33.3, "unit": "kg"},
                ]
            )
        ]
    )
    assert measurements.page_weights(doc, "kg") == {DAY: 73.5}


def test_the_most_recently_updated_item_wins_when_timestamps_exist():
    doc = _doc(
        [
            _weight_list(
                [
                    {
                        "date": "2026-12-05",
                        "value": 33.3,
                        "unit": "kg",
                        "updated_at": "2026-12-05T07:00:00Z",
                    },
                    {
                        "date": "2026-12-05",
                        "value": 73.5,
                        "unit": "kg",
                        "updated_at": "2026-12-05T21:00:00Z",
                    },
                ]
            )
        ]
    )
    assert measurements.page_weights(doc, "kg") == {DAY: 73.5}


def test_the_weight_list_wins_over_another_measurements_query():
    chart = {
        "queryKey": ["measurements", "chart", "Weight"],
        "state": {"data": {"items": [{"date": "2026-12-05", "value": 33.3}]}},
    }
    doc = _doc(
        [chart, _weight_list([{"date": "2026-12-05", "value": 73.5, "unit": "kg"}])]
    )
    assert measurements.page_weights(doc, "kg") == {DAY: 73.5}


def test_weight_entries_show_every_item_and_which_one_is_kept(client):
    client.weight_unit = "kg"
    html = (
        '<script id="__NEXT_DATA__">'
        + json.dumps(
            {
                "props": {
                    "pageProps": {
                        "dehydratedState": {
                            "queries": [
                                _weight_list(
                                    [
                                        {
                                            "date": "2026-12-05",
                                            "value": 73.5,
                                            "unit": "kg",
                                        },
                                        {
                                            "date": "2026-12-05",
                                            "value": 73.5,
                                            "unit": "pounds",
                                        },
                                        {
                                            "date": "2026-12-01",
                                            "value": 73.9,
                                            "unit": "kg",
                                        },
                                    ]
                                )
                            ]
                        }
                    }
                }
            }
        )
        + "</script>"
    )
    client.session.route("GET", "measurements/edit", _response(text=html))
    result = measurements.weight_entries(client, DAY, DAY)
    assert result["account_unit"] == "kg"
    assert [
        (e["value"], e["unit"], e["value_in_account_unit"], e["kept_for_date"])
        for e in result["entries"]
    ] == [(73.5, "kg", 73.5, True), (73.5, "pounds", 33.34, False)]
    assert result["entries"][0]["query"] == ["measurements", "Weight", 1]


def _api(items):
    return _response({"items": items})


def test_weigh_ins_come_from_the_v2_api(client):
    client.weight_unit = "kg"
    client.session.route(
        "GET",
        "v2/measurements",
        _api(
            [
                {"type": "Weight", "date": "2026-12-05", "value": 73.5, "unit": "kg"},
                {"type": "Weight", "date": "2026-11-28", "value": 73.1, "unit": "kg"},
            ]
        ),
    )
    assert measurements.weight_history(client, datetime.date(2026, 11, 28), DAY) == {
        DAY: 73.5,
        datetime.date(2026, 11, 28): 73.1,
    }
    assert [c[1] for c in client.session.calls] == [
        "https://api.myfitnesspal.com/v2/measurements?type=Weight"
    ]


def test_a_reshaped_page_without_dehydrated_state_still_reads():
    # MyFitnessPal dropped props.pageProps.dehydratedState: the old fixed path
    # raised KeyError('dehydratedState') and every weight sync stopped.
    from lxml import html as lh

    payload = {
        "props": {
            "pageProps": {
                "initialData": {
                    "measurements": {
                        "items": [{"date": "2026-12-05", "value": 73.5, "unit": "kg"}]
                    }
                }
            }
        }
    }
    doc = lh.fromstring(f'<script id="__NEXT_DATA__">{json.dumps(payload)}</script>')
    assert measurements.page_weights(doc, "kg") == {DAY: 73.5}


def test_both_sources_failing_raises_instead_of_returning_nothing(
    client, make_response
):
    client.weight_unit = "kg"
    client.session.route("GET", "v2/measurements", make_response(status_code=500))
    client.session.route("GET", "measurements/edit", make_response(status_code=500))
    with pytest.raises(measurements.WeightReadError, match="v2/measurements"):
        measurements.weight_history(client, DAY, DAY)


def test_weight_entries_report_failed_sources(client, make_response):
    client.weight_unit = "kg"
    client.session.route("GET", "v2/measurements", make_response(status_code=500))
    client.session.route(
        "GET",
        "measurements/edit",
        make_response(text=page([{"date": "2026-12-05", "value": 73.5, "unit": "kg"}])),
    )
    result = measurements.weight_entries(client, DAY, DAY)
    assert result["errors"] and result["errors"][0].startswith("v2/measurements")
    assert [e["value_in_account_unit"] for e in result["entries"]] == [73.5]
