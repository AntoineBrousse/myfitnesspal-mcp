import asyncio
import datetime
from urllib import parse

import pytest

from myfitnesspal_mcp import server, steps
from myfitnesspal_mcp.store import Store

DAY = datetime.date(2026, 3, 14)
SYNTHETIC_STEPS = {"2026-03-14": 4321, "2026-03-16": 12007}


def diary_response(make_response):
    def respond(calls):
        url = calls[-1][1]
        entry_date = parse.parse_qs(parse.urlsplit(url).query)["entry_date"][0]
        items = []
        if entry_date in SYNTHETIC_STEPS:
            items.append(
                {"type": "steps_aggregate", "steps": SYNTHETIC_STEPS[entry_date]}
            )
        return make_response(json_data={"items": items})

    return respond


@pytest.fixture
def steps_client(client, make_response):
    client.session.route("GET", "v2/diary?", diary_response(make_response))
    return client


def test_daily_steps_reads_steps_aggregate(steps_client):
    assert steps.daily_steps(steps_client, DAY) == 4321


def test_daily_steps_requests_unbracketed_types(steps_client):
    steps.daily_steps(steps_client, DAY)

    method, url, kwargs = steps_client.session.calls[-1]
    assert method == "GET"
    assert url == (
        "https://api.myfitnesspal.com/v2/diary"
        "?entry_date=2026-03-14&types=steps_aggregate"
    )
    assert "[" not in url and "%5B" not in url
    assert kwargs["headers"]["Accept"] == "application/json"


def test_daily_steps_is_none_without_steps_item(steps_client):
    assert steps.daily_steps(steps_client, datetime.date(2026, 3, 15)) is None


def test_daily_steps_ignores_other_item_types(client, make_response):
    client.session.route(
        "GET",
        "v2/diary?",
        make_response(json_data={"items": [{"type": "food_entry", "id": "x"}]}),
    )
    assert steps.daily_steps(client, DAY) is None


def test_steps_range_lists_each_day(steps_client):
    result = steps.steps_range(steps_client, DAY, datetime.date(2026, 3, 16))

    assert result == [
        {"date": "2026-03-14", "steps": 4321},
        {"date": "2026-03-15", "steps": None},
        {"date": "2026-03-16", "steps": 12007},
    ]
    assert all(method == "GET" for method, _, _ in steps_client.session.calls)


def test_steps_range_allows_31_days(steps_client):
    result = steps.steps_range(steps_client, DAY, DAY + datetime.timedelta(days=30))
    assert len(result) == 31


def test_steps_range_rejects_more_than_31_days(steps_client):
    with pytest.raises(ValueError, match="32 days; ask for at most 31"):
        steps.steps_range(steps_client, DAY, DAY + datetime.timedelta(days=31))
    assert steps_client.session.calls == []


def test_steps_range_rejects_reversed_range(steps_client):
    with pytest.raises(ValueError, match="must be on or before"):
        steps.steps_range(steps_client, DAY, DAY - datetime.timedelta(days=1))


@pytest.fixture
def connected(steps_client, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_store", Store(tmp_path / "steps.db"))
    monkeypatch.setattr(server.mfp_client, "get_client", lambda: steps_client)
    return steps_client


def test_get_steps_tool_single_day(connected):
    result = asyncio.run(server.fitness_get_steps(date="2026-03-14"))
    assert result == {"date": "2026-03-14", "steps": 4321}


def test_get_steps_tool_range(connected):
    result = asyncio.run(server.fitness_get_steps(start="2026-03-14", end="2026-03-16"))
    assert result["start"] == "2026-03-14"
    assert result["end"] == "2026-03-16"
    assert [day["steps"] for day in result["days"]] == [4321, None, 12007]


def test_get_steps_tool_rejects_date_with_range(connected):
    with pytest.raises(ValueError, match="not both"):
        asyncio.run(server.fitness_get_steps(date="2026-03-14", start="2026-03-10"))
