"""Manual Price Watches through the Profile Gateway, with real Files and Run stores."""

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import partial

import httpx
import pytest
import yaml
from ag2.knowledge import SqliteKnowledgeStore

from assistant.card_instances import INSTANCE_SUFFIX, create_document
from assistant.card_sources.service import quotes as market_quotes
from assistant.cards import bundled_cards_dir
from assistant.cards.bundled.marketboard import build_board
from assistant.profiles import ProfileRegistry
from tests.support.apps import api
from tests.support.cards import PRICE_PATH as PATH
from tests.support.cards import QUOTE_SOURCE as SOURCE
from tests.support.cards import (
    check_now,
    fields_with_price,
    link_workspace,
    price_board,
    quote,
    run_with_saved_board,
    upload_board,
    watch_gateway,
)
from tests.support.fakes import ScriptedModels
from tests.support.http import client as http_client

RULE = {"path": PATH, "symbol": "NVDA", "comparison": "<", "threshold": 150, "currency": "USD"}


@pytest.fixture
def pid(paths):
    return ProfileRegistry(paths).create_profile("Prices", "#109e91").id


def test_saved_marketboard_accepts_full_provider_result_and_exact_ticker(paths, pid):
    card = yaml.safe_load((bundled_cards_dir() / "marketboard.card.yaml").read_text())
    source = {
        **card["source"],
        "parameters": {"symbols": "M&M.NS,NVDA", "title": "Markets"},
        "fields": card["fields"],
        "required": card["required"],
    }

    async def quotes(symbols, title):
        meta = {
            "symbol": symbols.split(",")[0],
            "currency": "INR",
            "regularMarketPrice": 123.45,
            "chartPreviousClose": 120,
            "regularMarketTime": 1500,
            "currentTradingPeriod": {"regular": {"start": 1000, "end": 2000}},
        }
        return json.dumps(build_board([(meta, [120, 123.45])], title))

    with watch_gateway(paths, provider=quotes) as client:
        upload_board(client, pid, _sources={"root": source})
        url = api(pid, "/tasks")
        options = client.get(url + "/price-watch/sources", params={"path": PATH}).json()
        assert options["sources"] == {"root": ["M&M.NS", "NVDA"]}
        rule = {**RULE, "symbol": "M&M.NS", "currency": "INR", "threshold": 2**53 - 1}
        task = client.post(url, json={"price_watch": rule}).json()["task"]
        assert task["price_watch"]["threshold"] == 2**53 - 1
        run = check_now(client, pid, task["id"])
        assert run["status"] == "completed", run
        assert run["summary"] == "Baseline: M&M.NS: 123.45 INR"


@pytest.mark.parametrize(
    "fields",
    [
        {"quotes": {"type": "array"}},
        {
            **SOURCE["fields"],
            "quotes": {"type": "array", "items": {"type": "object", "required": ["note"]}},
        },
        {**SOURCE["fields"], "quotes": {"type": "array", "items": {"type": "string"}}},
        {
            **SOURCE["fields"],
            "quotes": {
                "type": "array",
                "items": {
                    "properties": {"price": True, "currency": True, "symbol": True},
                    "additionalProperties": False,
                },
            },
        },
        fields_with_price({"type": "string"}),
        fields_with_price({"type": "number", "minimum": 0, "not": {"minimum": 0}}),
        fields_with_price({"const": "150"}),
        fields_with_price({"enum": [True, None, "150"]}),
        fields_with_price({"oneOf": [{"type": "string"}, {"type": "null"}]}),
        fields_with_price({"oneOf": [{"type": "number"}, {"type": ["number", "null"]}]}),
    ],
)
def test_incompatible_contract_is_neither_selectable_nor_bindable(paths, pid, fields):
    source = {**SOURCE, "fields": fields, "required": ["quotes"]}
    with watch_gateway(paths) as client:
        upload_board(client, pid, _sources={"root": source})
        url = api(pid, "/tasks")
        options = client.get(url + "/price-watch/sources", params={"path": PATH}).json()
        assert options["sources"] == {}
        assert client.post(url, json={"price_watch": RULE}).status_code == 422
        assert client.get(url).json()["tasks"] == []


def test_only_the_selected_price_must_survive_decimal_round_trip(paths, pid):
    responses = iter(
        [
            '{"title":"Markets","quotes":[{"symbol":"NVDA","currency":"USD","price":149.99999999999999}]}',
            '{"title":"Markets","quotes":[{"symbol":"AAPL","currency":"USD","price":149.99999999999999},'
            '{"symbol":"NVDA","currency":"USD","price":149.75,"change":0.1234567890123456789}]}',
        ]
    )

    async def quotes(**args):
        return next(responses)

    with watch_gateway(paths, provider=quotes) as client:
        upload_board(client, pid)
        task = client.post(api(pid, "/tasks"), json={"price_watch": RULE}).json()["task"]
        failed = check_now(client, pid, task["id"])
        assert failed["status"] == "failed" and failed["error"], failed
        assert failed["price_sample"] is None
        assert check_now(client, pid, task["id"])["summary"] == "Baseline: NVDA: 149.75 USD"


def test_yahoo_price_precision_survives_the_bundled_provider(paths, pid):
    def respond(request):
        return httpx.Response(
            200,
            content=b'{"chart":{"result":[{"meta":{"symbol":"NVDA","currency":"USD",'
            b'"regularMarketPrice":149.99999999999999,"chartPreviousClose":145}}]}}',
        )

    with (
        http_client(respond) as http,
        watch_gateway(paths, provider=partial(market_quotes, client=http)) as client,
    ):
        source = {**SOURCE, "args": {"symbols": "NVDA"}}
        upload_board(client, pid, _sources={"root": source})
        target = {"path": PATH, "source_id": "root"}
        refresh = client.post(api(pid, "/card-sources/refresh"), json=target).json()
        assert refresh["status"] == "updated", refresh
        task = client.post(api(pid, "/tasks"), json={"price_watch": RULE}).json()["task"]
        run = check_now(client, pid, task["id"])
        assert run["status"] == "failed" and "rounding" in run["error"], run
        assert run["price_sample"] is None


def test_underflow_in_raw_quote_is_not_a_zero_baseline(paths, pid):
    async def quotes(**args):
        return '{"title":"Market","quotes":[{"symbol":"NVDA","currency":"USD","price":1e-999}]}'

    with watch_gateway(paths, provider=quotes) as client:
        upload_board(client, pid)
        task = client.post(api(pid, "/tasks"), json={"price_watch": RULE}).json()["task"]
        run = check_now(client, pid, task["id"])
        assert run["status"] == "failed" and run["price_sample"] is None
        target = {"path": PATH, "source_id": "root"}
        refresh = client.post(api(pid, "/card-sources/refresh"), json=target).json()
        assert refresh["status"] == "error"


@pytest.mark.parametrize(
    ("price_schema", "price"),
    [({"type": "number", "not": {"type": "integer"}}, 149.75), ({"type": "integer"}, 150)],
)
def test_price_contract_can_require_a_fractional_or_whole_number(paths, pid, price_schema, price):
    source = {**SOURCE, "fields": fields_with_price(price_schema)}
    with watch_gateway(paths, [quote(price)]) as client:
        upload_board(client, pid, _sources={"root": source}, quotes=[])
        response = client.post(api(pid, "/tasks"), json={"price_watch": RULE})
        assert response.is_success, response.text
        run = check_now(client, pid, response.json()["task"]["id"])
        assert run["price_sample"]["price"] == price


def test_nullable_price_contract_allows_the_watch_but_null_fails_the_run(paths, pid):
    source = {**SOURCE, "fields": fields_with_price({"type": ["number", "null"]})}
    with watch_gateway(paths, [quote(149.75)], [quote(None)]) as client:
        upload_board(client, pid, _sources={"root": source})
        url = api(pid, "/tasks")
        options = client.get(url + "/price-watch/sources", params={"path": PATH}).json()
        response = client.post(url, json={"price_watch": RULE})
        assert response.is_success, response.text
        assert options["sources"] == {"root": ["AAPL", "NVDA"]}
        tid = response.json()["task"]["id"]
        assert check_now(client, pid, tid)["price_sample"] == {"price": 149.75, "matched": True}
        failed = check_now(client, pid, tid)
        assert failed["status"] == "failed" and failed["price_sample"] is None


@pytest.mark.parametrize(
    ("symbol", "currency", "constraints", "invalid"),
    [
        ("NVDA", "USD", {"price": {"type": "number", "minimum": 200}}, quote(199)),
        ("RY.TO", "CAD", {"currency": {"const": "CAD"}}, quote(250, "RY.TO", "USD")),
        ("NVDA", "USD", {"price": {"enum": [250, 300, None]}}, quote(225)),
        ("NVDA", "USD", {"price": {"type": "number", "not": {"const": 0}}}, quote(0)),
        ("NVDA", "USD", {"price": {"type": "number", "not": {"maximum": 0}}}, quote(0)),
        ("NVDA", "USD", {"price": {"oneOf": [{"const": 250}, {"const": 300}]}}, quote(225)),
    ],
)
def test_empty_board_defers_value_constraints_until_refresh(
    paths, pid, symbol, currency, constraints, invalid
):
    fields = fields_with_price({"type": "number"})
    fields["quotes"]["items"]["properties"].update(constraints)
    source = {**SOURCE, "fields": fields, "args": {"symbols": symbol}}
    samples = iter([quote(250, symbol, currency), invalid])

    async def quotes(**args):
        return json.dumps({"title": "Markets", "quotes": [next(samples)]})

    with watch_gateway(paths, provider=quotes) as client:
        upload_board(client, pid, _sources={"root": source}, quotes=[])
        url = api(pid, "/tasks")
        options = client.get(url + "/price-watch/sources", params={"path": PATH}).json()
        assert options["sources"] == {"root": [symbol]}
        rule = {**RULE, "symbol": symbol, "currency": currency}
        response = client.post(url, json={"price_watch": rule})
        assert response.is_success, response.text
        tid = response.json()["task"]["id"]
        assert check_now(client, pid, tid)["summary"] == f"Baseline: {symbol}: 250 {currency}"
        failed = check_now(client, pid, tid)
        assert failed["status"] == "failed" and failed["price_sample"] is None
        assert "source result" in failed["error"]


def test_saved_quote_can_demonstrate_compatibility_with_value_constraints(paths, pid):
    fields = fields_with_price({"type": "number", "minimum": 200})
    fields["quotes"]["items"]["properties"].update(
        currency={"const": "CAD"}, exchange={"const": "NYSE"}
    )
    fields["quotes"]["items"]["properties"]["spark"] = {"type": "array", "minItems": 2}
    fields["status"] = {"const": "closed"}
    source = {**SOURCE, "fields": fields}
    saved = {**quote(210, currency="CAD"), "exchange": "NYSE", "state": "closed", "spark": [0, 100]}

    async def quotes(**args):
        return json.dumps(
            {"title": "Markets", "status": "closed", "quotes": [{**saved, "price": 212.25}]}
        )

    with watch_gateway(paths, provider=quotes) as client:
        upload_board(client, pid, _sources={"root": source}, quotes=[saved], status="closed")
        url = api(pid, "/tasks")
        options = client.get(url + "/price-watch/sources", params={"path": PATH}).json()
        assert "NVDA" in options["sources"]["root"]
        rule = {**RULE, "currency": "CAD"}
        task = client.post(url, json={"price_watch": rule}).json()["task"]
        run = check_now(client, pid, task["id"])
        assert run["summary"] == "Baseline: NVDA: 212.25 CAD"


@pytest.mark.parametrize("rows", [[], [quote(100, "7203.T"), quote(150, "AAPL")]])
def test_search_names_and_unconfigured_provider_matches_are_not_tickers(paths, pid, rows):
    source = {**SOURCE, "args": {"symbols": "Toyota,AAPL"}}
    with watch_gateway(paths) as client:
        upload_board(client, pid, _sources={"root": source}, quotes=rows)
        url = api(pid, "/tasks")
        options = client.get(url + "/price-watch/sources", params={"path": PATH}).json()
        assert options["sources"] == {"root": ["AAPL"]}
        for symbol in ("Toyota", "7203.T"):
            rule = {**RULE, "symbol": symbol}
            assert client.post(url, json={"price_watch": rule}).status_code == 422


def test_search_results_count_towards_board_size_but_are_not_selectable(paths, pid):
    fields = fields_with_price({"type": "number"})
    fields["quotes"]["minItems"] = 2
    source = {**SOURCE, "fields": fields, "args": {"symbols": "Toyota,NVDA"}}
    rows = [quote(210, "7203.T"), quote(150)]

    async def quotes(**args):
        return json.dumps({"title": "Markets", "quotes": rows})

    with watch_gateway(paths, provider=quotes) as client:
        upload_board(client, pid, _sources={"root": source}, quotes=rows)
        url = api(pid, "/tasks")
        options = client.get(url + "/price-watch/sources", params={"path": PATH}).json()
        assert options["sources"] == {"root": ["NVDA"]}
        task = client.post(url, json={"price_watch": RULE}).json()["task"]
        assert check_now(client, pid, task["id"])["summary"] == "Baseline: NVDA: 150 USD"


def test_partial_saved_quotes_do_not_hide_an_exact_configured_ticker(paths, pid):
    with watch_gateway(paths, [quote(149)]) as client:
        upload_board(client, pid, quotes=[quote(220, "AAPL")])
        url = api(pid, "/tasks")
        options = client.get(url + "/price-watch/sources", params={"path": PATH}).json()
        assert options["sources"] == {"root": ["AAPL", "NVDA"]}
        task = client.post(url, json={"price_watch": RULE}).json()["task"]
        assert check_now(client, pid, task["id"])["summary"] == "Baseline: NVDA: 149 USD"


def test_missing_ticker_can_share_the_saved_sources_price_and_currency_contract(paths, pid):
    fields = fields_with_price({"type": "number", "minimum": 200})
    fields["quotes"]["items"]["properties"]["currency"] = {"const": "CAD"}
    source = {**SOURCE, "fields": fields, "args": {"symbols": "RY.TO,TD.TO"}}

    async def quotes(**args):
        return json.dumps({"title": "Banks", "quotes": [quote(250, "TD.TO", "CAD")]})

    with watch_gateway(paths, provider=quotes) as client:
        upload_board(client, pid, _sources={"root": source}, quotes=[quote(220, "RY.TO", "CAD")])
        url = api(pid, "/tasks")
        options = client.get(url + "/price-watch/sources", params={"path": PATH}).json()
        assert options["sources"] == {"root": ["RY.TO", "TD.TO"]}
        rule = {**RULE, "symbol": "TD.TO", "currency": "CAD"}
        task = client.post(url, json={"price_watch": rule}).json()["task"]
        assert check_now(client, pid, task["id"])["summary"] == "Baseline: TD.TO: 250 CAD"


@pytest.mark.parametrize("array", ["quotes", "spark"])
def test_source_selection_allows_variable_provider_array_lengths(paths, pid, array):
    fields = fields_with_price({"type": "number"})
    if array == "quotes":
        fields["quotes"].update(minItems=2, maxItems=2)
    else:
        fields["quotes"]["items"]["properties"]["spark"] = {"type": "array", "minItems": 3}
    source = {**SOURCE, "fields": fields, "args": {"symbols": "AAPL,NVDA,MSFT"}}
    rows = [quote(210, "AAPL"), {**quote(250), "spark": list(range(16))}]

    async def quotes(**args):
        return json.dumps({"title": "Markets", "quotes": rows})

    with watch_gateway(paths, provider=quotes) as client:
        upload_board(client, pid, _sources={"root": source}, quotes=rows)
        url = api(pid, "/tasks")
        options = client.get(url + "/price-watch/sources", params={"path": PATH}).json()
        assert options["sources"] == {"root": ["AAPL", "NVDA", "MSFT"]}
        task = client.post(url, json={"price_watch": RULE}).json()["task"]
        assert check_now(client, pid, task["id"])["summary"] == "Baseline: NVDA: 250 USD"


def test_market_status_requires_a_quote_with_state(paths, pid):
    fields = fields_with_price({"type": "number"})
    fields["quotes"]["items"]["properties"]["state"] = False
    source = {**SOURCE, "fields": fields, "required": ["quotes", "status"]}
    with watch_gateway(paths) as client:
        upload_board(client, pid, _sources={"root": source}, quotes=[])
        url = api(pid, "/tasks")
        options = client.get(url + "/price-watch/sources", params={"path": PATH}).json()
        assert options["sources"] == {}
        assert client.post(url, json={"price_watch": RULE}).status_code == 422


@pytest.mark.parametrize(
    ("field", "constraint", "value", "required"),
    [
        ("spark", {"type": "array", "maxItems": 0}, [0, 100], {}),
        ("state", False, "open", {"spark": [0, 100]}),
    ],
)
def test_optional_quote_fields_are_validated_only_when_present(
    paths, pid, field, constraint, value, required
):
    fields = fields_with_price({"type": "number"})
    fields["quotes"]["items"]["properties"][field] = constraint
    fields["quotes"]["items"]["required"] = list(required)
    source = {**SOURCE, "fields": fields}
    valid = {**quote(150), **required}
    with watch_gateway(paths, [valid], [{**valid, field: value}]) as client:
        upload_board(client, pid, _sources={"root": source}, quotes=[])
        url = api(pid, "/tasks")
        options = client.get(url + "/price-watch/sources", params={"path": PATH}).json()
        assert options["sources"] == {"root": ["AAPL", "NVDA"]}
        task = client.post(url, json={"price_watch": RULE}).json()["task"]
        assert check_now(client, pid, task["id"])["summary"] == "Baseline: NVDA: 150 USD"
        failed = check_now(client, pid, task["id"])
        assert failed["status"] == "failed" and "source result" in failed["error"]


@pytest.mark.parametrize("count", [1, 2])
def test_selectable_tickers_must_belong_to_a_valid_partial_result(paths, pid, count):
    fields = fields_with_price({"type": "number"})
    array = fields["quotes"]
    if count == 1:
        array.update(maxItems=1, contains={"properties": {"symbol": {"const": "AAPL"}}})
    else:
        array["minItems"] = 2
        array["items"]["properties"]["symbol"] = {"enum": ["AAPL", "NVDA"]}
    source = {**SOURCE, "fields": fields, "args": {"symbols": "AAPL,NVDA,MSFT"}}
    rows = [quote(210, "AAPL"), quote(250)][:count]

    async def quotes(**args):
        return json.dumps({"title": "Markets", "quotes": rows})

    with watch_gateway(paths, provider=quotes) as client:
        upload_board(client, pid, _sources={"root": source}, quotes=rows)
        url = api(pid, "/tasks")
        options = client.get(url + "/price-watch/sources", params={"path": PATH}).json()
        assert options["sources"] == {"root": ["AAPL", "NVDA"][:count]}
        invalid = {**RULE, "symbol": "NVDA" if count == 1 else "MSFT"}
        assert client.post(url, json={"price_watch": invalid}).status_code == 422
        rule = {**RULE, "symbol": "AAPL"}
        task = client.post(url, json={"price_watch": rule}).json()["task"]
        assert check_now(client, pid, task["id"])["summary"] == "Baseline: AAPL: 210 USD"


def test_configured_symbol_must_be_allowed_by_the_retained_contract(paths, pid):
    fields = fields_with_price({"type": "number"})
    fields["quotes"]["items"]["properties"]["symbol"] = {"const": "AAPL"}
    source = {**SOURCE, "fields": fields}
    with watch_gateway(paths) as client:
        upload_board(client, pid, _sources={"root": source}, quotes=[quote(220, "AAPL")])
        url = api(pid, "/tasks")
        options = client.get(url + "/price-watch/sources", params={"path": PATH}).json()
        assert options["sources"] == {"root": ["AAPL"]}
        assert client.post(url, json={"price_watch": RULE}).status_code == 422


@pytest.mark.parametrize("watch_first", [True, False])
def test_watch_and_file_refresh_share_only_the_inflight_quote(paths, pid, watch_first):
    prices = iter([149, 151])

    async def quotes(**args):
        return json.dumps({"title": "Markets", "quotes": [quote(next(prices))]})

    async def overlap(sources, revision):
        file = sources.refresh("root", path=PATH)
        watch = sources.refresh_saved("root", PATH, revision)
        if watch_first:
            sample, event = await asyncio.gather(watch, file)
        else:
            event, sample = await asyncio.gather(file, watch)
        assert event.data["quotes"] == sample["quotes"] == [quote(149)]
        fresh = await sources.refresh_saved("root", PATH, revision)
        assert fresh["quotes"] == [quote(151)]

    run_with_saved_board(paths, pid, quotes, overlap)


def test_watch_rechecks_links_when_joining_a_regular_refresh(paths, pid):
    async def quotes(**args):
        link_workspace(paths, pid)
        return json.dumps({"title": "Markets", "quotes": [quote(149)]})

    async def overlap(sources, revision):
        event, result = await asyncio.gather(
            sources.refresh("root", path=PATH),
            sources.refresh_saved("root", PATH, revision),
            return_exceptions=True,
        )
        assert event.status == "updated"
        assert isinstance(result, ValueError) and "link" in str(result)

    run_with_saved_board(paths, pid, quotes, overlap)


def test_equal_decimal_price_and_exponent_threshold_match(paths, pid):
    with watch_gateway(paths, [quote(10**23)]) as client:
        upload_board(client, pid)
        rule = {**RULE, "comparison": "==", "threshold": 1e23}
        task = client.post(api(pid, "/tasks"), json={"price_watch": rule}).json()["task"]
        run = check_now(client, pid, task["id"])
        assert run["price_sample"] == {"price": 10**23, "matched": True}


def test_comparison_boundaries(paths, pid):
    results = {
        "<": [True, False, False],
        "<=": [True, True, False],
        "==": [False, True, False],
        ">=": [False, True, True],
        ">": [False, False, True],
    }
    samples = [[quote(149.999)], [quote(150)], [quote(150.001)]]
    with watch_gateway(paths, *(samples * len(results))) as client:
        upload_board(client, pid)
        for comparison, expected in results.items():
            rule = {**RULE, "comparison": comparison}
            task = client.post(api(pid, "/tasks"), json={"price_watch": rule}).json()["task"]
            assert [
                check_now(client, pid, task["id"])["price_sample"]["matched"] for _ in samples
            ] == expected


def test_fresh_manual_checks_are_silent_and_durable_across_restart(paths, pid):
    models = ScriptedModels()
    url = api(pid, "/tasks")
    other = quote(1, "AAPL")
    with watch_gateway(paths, [other, quote(149.75)], [quote(151), other], models=models) as client:
        upload_board(client, pid)
        response = client.post(url, json={"price_watch": RULE})
        assert response.is_success, response.text
        task = response.json()["task"]
        tid = task["id"]
        assert task["name"] == "Watch NVDA < 150 USD"
        assert task["schedule"]["kind"] == "manual" and not task["next_run_at"]
        assert task["price_watch"] == {**RULE, "source_id": "root"}
        assert client.get(url).json()["tasks"] == [task]
        first = check_now(client, pid, tid)
        assert first["status"] == "completed", first
        assert first["summary"] == "Baseline: NVDA: 149.75 USD"
        assert first["ended_at"] and first["seen"]
        assert first["price_sample"] == {"price": 149.75, "matched": True}
        assert check_now(client, pid, tid)["price_sample"] == {"price": 151, "matched": False}
        assert client.get(api(pid, "/chats")).json()["chats"] == []
    with watch_gateway(paths, [quote(149)], models=models) as client:
        assert check_now(client, pid, tid)["summary"] == "NVDA: 149 USD"
        detail = client.get(f"{url}/{tid}").json()["task"]
        assert detail["price_watch"] == task["price_watch"]
        assert detail["unread"] == 0 and len(detail["runs"]) == 3
        assert all(r["seen"] for r in detail["runs"])
        assert client.get(api(pid, "/chats")).json()["chats"] == []
        assert client.delete(f"{url}/{tid}").is_success
        assert client.get(api(pid, "/card-instances"), params={"path": PATH}).is_success
    assert not models.requests


def test_simultaneous_checks_from_two_gateways_share_one_baseline(paths, pid):
    ready = threading.Barrier(2, timeout=5)

    async def quotes(**args):
        await asyncio.to_thread(ready.wait)
        return json.dumps({"title": "Markets", "quotes": [quote(149)]})

    with (
        watch_gateway(paths, provider=quotes) as first,
        watch_gateway(paths, provider=quotes) as second,
    ):
        upload_board(first, pid)
        url = api(pid, "/tasks")
        tid = first.post(url, json={"price_watch": RULE}).json()["task"]["id"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            runs = list(pool.map(lambda client: check_now(client, pid, tid), [first, second]))
        assert all(run["status"] == "completed" for run in runs), runs
        history = first.get(f"{url}/{tid}").json()["task"]["runs"]
        assert sorted(run["summary"] for run in history) == [
            "Baseline: NVDA: 149 USD",
            "NVDA: 149 USD",
        ]


def test_invalid_quotes_are_visible_failures_not_samples(paths, pid):
    bad = [
        [],
        [quote(1, "AAPL")],
        [quote(1, currency="CAD")],
        [quote(1), quote(2)],
        [{"symbol": "NVDA", "currency": "USD"}],
        *[[quote(value)] for value in (None, "150", True, False, float("nan"), float("inf"))],
    ]
    with watch_gateway(paths, bad[0], [quote(150), quote(99, currency="CAD")], *bad[1:]) as client:
        upload_board(client, pid)
        task = client.post(api(pid, "/tasks"), json={"price_watch": RULE}).json()["task"]
        tid = task["id"]
        assert check_now(client, pid, tid)["status"] == "failed"
        assert check_now(client, pid, tid)["summary"] == "Baseline: NVDA: 150 USD"
        for _ in bad[1:]:
            run = check_now(client, pid, tid)
            assert run["status"] == "failed" and run["error"], run
            assert run["price_sample"] is None and run["seen"]
    with watch_gateway(paths, [quote(0)]) as client:
        detail = client.get(api(pid, f"/tasks/{tid}")).json()["task"]
        assert detail["unread"] == 0
        assert [r["price_sample"] for r in detail["runs"] if r["price_sample"]] == [
            {"price": 150, "matched": False}
        ]
        assert check_now(client, pid, tid)["summary"] == "NVDA: 0 USD"


def test_only_manual_rules_with_a_finite_threshold_and_no_agent_settings(paths, pid):
    url = api(pid, "/tasks")
    with watch_gateway(paths) as client:
        upload_board(client, pid)
        for change in (
            {"threshold": True},
            {"threshold": 2**53 + 1},
            {"threshold": -(2**53 + 1)},
            {"threshold": 10**400},
            {"threshold": "10"},
            {"comparison": "!="},
            {"currency": "US"},
            {"currency": "12$"},
            {"symbol": "TSLA"},
            {"source_id": "missing"},
            {"path": "../" + PATH},
        ):
            assert client.post(url, json={"price_watch": {**RULE, **change}}).status_code == 422
        conflicts = [
            {"prompt": "do this"},
            {"model": "model"},
            {"recall_depth": 1},
            {"schedule": {"kind": "cron", "cron": "*/15 * * * *"}},
        ]
        for patch in conflicts:
            assert client.post(url, json={"price_watch": RULE, **patch}).status_code == 422
        assert not client.get(url).json()["tasks"]
        task = client.post(url, json={"price_watch": RULE}).json()["task"]
        detail = f"{url}/{task['id']}"
        for patch in conflicts + [
            {"price_watch": {**RULE, "threshold": 1}},
            {"paused": True},
            {"schedule": {"kind": "manual"}},
        ]:
            assert client.patch(detail, json=patch).status_code == 422
        meta = {"name": "Markets", "description": "My watch", "starred": True}
        updated = client.patch(detail, json=meta).json()["task"]
        assert {k: updated[k] for k in meta} == meta
        assert not updated["paused"] and updated["price_watch"] == task["price_watch"]


def test_raw_threshold_must_survive_the_json_round_trip(paths, pid):
    with watch_gateway(paths, [quote(150)]) as client:
        upload_board(client, pid)
        url = api(pid, "/tasks")

        def create(raw):
            rule = {**RULE, "comparison": ">", "threshold": "RAW"}
            body = json.dumps({"price_watch": rule}).replace('"RAW"', raw)
            return client.post(url, content=body, headers={"Content-Type": "application/json"})

        for raw in (
            "149.99999999999999",
            "9.007199254740993e15",
            "1.0000000000000001e18",
            "1e-999",
            "1e999",
            "NaN",
            "Infinity",
            "-Infinity",
        ):
            response = create(raw)
            assert response.status_code == 422, response.text
        assert not client.get(url).json()["tasks"]
        task = create("1.497500e2").json()["task"]
        assert task["price_watch"]["threshold"] == 149.75
        assert check_now(client, pid, task["id"])["price_sample"] == {"price": 150, "matched": True}
        assert create("1e20").json()["task"]["price_watch"]["threshold"] == 10**20


@pytest.mark.parametrize("threshold", [1e20, 10**20, -(2**53), 1.5e-8])
def test_representable_finite_thresholds_round_trip(paths, pid, threshold):
    with watch_gateway(paths) as client:
        upload_board(client, pid)
        url = api(pid, "/tasks")
        rule = {**RULE, "threshold": threshold}
        task = client.post(url, json={"price_watch": rule}).json()["task"]
        saved = client.get(f"{url}/{task['id']}").json()["task"]
        assert saved["price_watch"]["threshold"] == threshold


def test_target_is_a_regular_saved_instance_in_this_profile_not_a_catalog_entry(paths, pid):
    other = ProfileRegistry(paths).create_profile("Other", "#109e91").id
    with watch_gateway(paths, [quote(1)]) as client:
        upload_board(client, other)
        root = paths.profile_dir(pid) / "workspace"
        root.mkdir(parents=True, exist_ok=True)
        outside = paths.profile_dir(other) / "workspace" / PATH
        (root / "soft.card-instance.yaml").symlink_to(outside)
        (root / "hard.card-instance.yaml").hardlink_to(outside)
        (root / "linked").symlink_to(outside.parent, target_is_directory=True)
        upload_board(client, pid, "static.card-instance.yaml", _sources={})
        unsupported = {**SOURCE, "fields": {**SOURCE["fields"], "quotes": {"type": "string"}}}
        upload_board(client, pid, "bad.card-instance.yaml", _sources={"root": unsupported})
        too_many = {**SOURCE, "args": {"symbols": "A,B,C,D,E,F,G,H,I,J,NVDA"}}
        upload_board(client, pid, "limit.card-instance.yaml", _sources={"root": too_many})
        malformed = {**SOURCE, "args": {"parameter": "tickers"}}
        upload_board(client, pid, "args.card-instance.yaml", _sources={"root": malformed})
        upload_board(
            client,
            pid,
            "custom.card-instance.yaml",
            _sources={
                "root": {
                    "code": "print('{}')",
                    "fields": SOURCE["fields"],
                }
            },
        )
        upload_board(
            client,
            pid,
            "weather.card-instance.yaml",
            _sources={
                "root": {
                    **SOURCE,
                    "tool": "get_weather",
                }
            },
        )
        url = api(pid, "/tasks")
        for path in (
            PATH,
            str(outside),
            "linked/" + PATH,
            "soft.card-instance.yaml",
            "hard.card-instance.yaml",
            "static.card-instance.yaml",
            "bad.card-instance.yaml",
            "limit.card-instance.yaml",
            "args.card-instance.yaml",
            "custom.card-instance.yaml",
            "weather.card-instance.yaml",
        ):
            response = client.post(url, json={"price_watch": {**RULE, "path": path}})
            assert response.status_code == 422, path
        assert not client.get(url).json()["tasks"]
        upload_board(client, pid)
        tid = client.post(url, json={"price_watch": RULE}).json()["task"]["id"]
        assert client.get(api(other, f"/tasks/{tid}")).status_code == 404
        assert client.post(api(other, f"/tasks/{tid}/run")).status_code == 404
        target = root / PATH
        replacement = root / "replacement"
        replacement.write_bytes(target.read_bytes())
        replacement.replace(target)
        assert "recreate" in check_now(client, pid, tid)["error"]
        target.unlink()
        assert check_now(client, pid, tid)["status"] == "failed"


def test_watch_accepts_long_saved_instance_paths(paths, pid):
    root = paths.profile_dir(pid) / "workspace"
    folder = "/".join(["d" * 200] * 4)
    (root / folder).mkdir(parents=True, exist_ok=True)
    path = f"{folder}/{'p' * 210}{INSTANCE_SUFFIX}"
    create_document(root, path, INSTANCE_SUFFIX, price_board().encode())
    with watch_gateway(paths, [quote(150)]) as client:
        url = api(pid, "/tasks")
        options = client.get(url + "/price-watch/sources", params={"path": path})
        assert options.is_success, options.text
        response = client.post(url, json={"price_watch": {**RULE, "path": path}})
        assert response.is_success, response.text
        task = response.json()["task"]
        assert task["price_watch"]["path"] == path
        assert check_now(client, pid, task["id"])["status"] == "completed"


def test_picker_binds_the_selected_revision_not_a_replacement_with_the_same_ticker(paths, pid):
    with watch_gateway(paths) as client:
        upload_board(client, pid)
        url = api(pid, "/tasks")
        options = client.get(url + "/price-watch/sources", params={"path": PATH}).json()
        assert options["sources"] == {"root": ["AAPL", "NVDA"]}
        draft = {"price_watch": RULE, "watch_revision": options["revision"]}
        assert client.get(url).json()["tasks"] == []
        (paths.profile_dir(pid) / "workspace" / PATH).write_text(price_board())
        assert client.post(url, json=draft).status_code == 422
        assert client.get(url).json()["tasks"] == []


def test_a_linked_workspace_cannot_supply_another_profiles_quotes(paths, pid):
    other = ProfileRegistry(paths).create_profile("Other", "#109e91").id
    with watch_gateway(paths) as client:
        upload_board(client, other)
        root = paths.profile_dir(pid) / "workspace"
        if root.exists():
            root.rename(root.with_name("original"))
        root.symlink_to(paths.profile_dir(other) / "workspace", target_is_directory=True)
        assert client.post(api(pid, "/tasks"), json={"price_watch": RULE}).status_code == 422


def test_picker_and_save_require_an_unlinked_profile_directory(paths, pid):
    with watch_gateway(paths) as client:
        upload_board(client, pid)
        directory = paths.profile_dir(pid)
        original = directory.rename(directory.with_name("original"))
        directory.symlink_to(original, target_is_directory=True)
        try:
            url = api(pid, "/tasks")
            picker = client.get(url + "/price-watch/sources", params={"path": PATH})
            assert picker.status_code == 422
            assert client.post(url, json={"price_watch": RULE}).status_code == 422
        finally:
            directory.unlink()
            original.rename(directory)


def test_existing_watch_rejects_linked_workspace_even_with_same_file(paths, pid):
    with watch_gateway(paths, [quote(123)]) as client:
        upload_board(client, pid)
        task = client.post(api(pid, "/tasks"), json={"price_watch": RULE}).json()["task"]
        link_workspace(paths, pid)
        assert check_now(client, pid, task["id"])["status"] == "failed"
        assert client.get(api(pid, "/card-instances"), params={"path": PATH}).is_success


@pytest.mark.parametrize("left", [{"quotes": [quote(999)]}, None])
def test_selects_only_the_named_nested_source(paths, pid, left):
    with watch_gateway(paths, [quote(123.456)]) as client:
        upload_board(
            client,
            pid,
            _sources={
                "left": {**SOURCE, "path": "/_cards/left"},
                "right": {**SOURCE, "path": "/_cards/a~1b"},
            },
            _cards={"left": left, "a/b": {}},
        )
        options = client.get(api(pid, "/tasks/price-watch/sources"), params={"path": PATH})
        assert options.is_success, options.text
        assert "right" in options.json()["sources"]
        rule = {**RULE, "source_id": "right", "comparison": ">=", "threshold": 123.456}
        task = client.post(api(pid, "/tasks"), json={"price_watch": rule}).json()["task"]
        assert check_now(client, pid, task["id"])["price_sample"] == {
            "price": 123.456,
            "matched": True,
        }
        data = client.get(api(pid, "/card-instances"), params={"path": PATH}).json()["message"][
            "data"
        ]
        assert data["_cards"]["left"] == left
        assert data["_cards"]["a/b"]["quotes"] == [quote(123.456)]


def test_replacing_the_instance_during_a_check_discards_the_sample(paths, pid):
    async def replaced(**args):
        (paths.profile_dir(pid) / "workspace" / PATH).write_text(price_board())
        return json.dumps({"title": "Markets", "source": "Yahoo Finance", "quotes": [quote(149)]})

    with watch_gateway(paths, provider=replaced) as client:
        upload_board(client, pid)
        task = client.post(api(pid, "/tasks"), json={"price_watch": RULE}).json()["task"]
        run = check_now(client, pid, task["id"])
        assert run["status"] == "failed" and "changed" in run["error"]
        assert run["price_sample"] is None and run["seen"]


def test_legacy_prompt_task_still_runs_a_turn(paths):
    pid = ProfileRegistry(paths).create_profile("Prompts", "#109e91").id
    directory = paths.profile_dir(pid)
    directory.mkdir(parents=True, exist_ok=True)
    store = SqliteKnowledgeStore(str(directory / "tasks.db"))
    legacy = {"id": "task-old", "name": "Daily", "prompt": "Say hello", "recall_depth": 1}
    asyncio.run(store.write("/tasks/task-old.json", json.dumps(legacy)))
    with watch_gateway(paths) as client:
        task = client.get(api(pid, "/tasks/task-old")).json()["task"]
        assert task["prompt"] == "Say hello" and task["recall_depth"] == 1
        assert task["price_watch"] is None
        run = check_now(client, pid, task["id"])
        assert run["status"] == "completed" and not run["seen"]
        assert run["summary"] == "Fake summary." and run["price_sample"] is None
