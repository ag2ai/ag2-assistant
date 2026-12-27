"""Manual Price Watches through the Profile Gateway, with real Files and Run stores."""

import asyncio
import json
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
from pathlib import Path

import httpx
import pytest
import yaml
from ag2.knowledge import SqliteKnowledgeStore
from ag2.knowledge.constants import LOG_PREFIX

from assistant.card_instances import INSTANCE_SUFFIX, create_document
from assistant.card_sources.service import quotes as market_quotes
from assistant.cards import bundled_cards_dir
from assistant.cards.bundled.marketboard import build_board
from assistant.events import A2UISurface, WatchTriggered
from assistant.profiles import ProfileRegistry
from tests.support.apps import api
from tests.support.cards import PRICE_PATH as PATH
from tests.support.cards import QUOTE_SOURCE as SOURCE
from tests.support.cards import (
    DeferredQuote,
    WatchEvents,
    check_now,
    fields_with_price,
    link_workspace,
    price_board,
    prime_watch,
    quote,
    replay,
    run_with_saved_board,
    send,
    snapshot_message,
    upload_board,
    upload_instance,
    wait_for_run,
    watch_draft,
    watch_gateway,
)
from tests.support.chat import gateway_of
from tests.support.fakes import ScriptedModels
from tests.support.http import client as http_client

RULE = {"path": PATH, "symbol": "NVDA", "comparison": "<", "threshold": 150, "currency": "USD"}


@pytest.fixture
def pid(paths):
    return ProfileRegistry(paths).create_profile("Prices", "#109e91").id


def test_mixed_currency_board_needs_no_shared_currency_for_a_watch(paths, pid):
    source = {
        **SOURCE,
        "parameters": {"tickers": "NVDA,SAP.DE"},
        "fields": {key: value for key, value in SOURCE["fields"].items() if key != "currency"},
    }
    board = build_board(
        [
            ({"symbol": "NVDA", "currency": "USD", "regularMarketPrice": 149}, []),
            ({"symbol": "SAP.DE", "currency": "EUR", "regularMarketPrice": 198}, []),
        ]
    )

    async def quotes(symbols):
        return board

    with watch_gateway(paths, provider=quotes) as client:
        upload_board(client, pid, _sources={"root": source}, **board)
        preview = client.get(api(pid, "/card-instances/preview"), params={"path": PATH}).json()
        assert preview["watch"]["sources"] == {"root": ["NVDA", "SAP.DE"]}
        rule = {**RULE, "symbol": "SAP.DE", "currency": "EUR"}
        created = client.post(api(pid, "/tasks"), json=watch_draft(rule, preview["watch"]))
        run = check_now(client, pid, created.json()["task"]["id"])
        assert run["summary"] == "Baseline: SAP.DE: 198 EUR"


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
        "<": ([True, False, False, False, True, False], [4]),
        "<=": ([True, True, False, True, True, False], [3]),
        "==": ([False, True, False, True, False, False], [1, 3]),
        ">=": ([False, True, True, True, False, True], [1, 5]),
        ">": ([False, False, True, False, False, True], [2, 5]),
    }
    prices = (149.999, 150, 150.001, 150, 149.999, 150.001)
    samples = [[quote(p)] for p in prices]
    with watch_gateway(paths, *(samples * len(results))) as client:
        upload_board(client, pid)
        for comparison, (matches, alerts) in results.items():
            rule = {**RULE, "comparison": comparison}
            task = client.post(api(pid, "/tasks"), json={"price_watch": rule}).json()["task"]
            runs = [check_now(client, pid, task["id"]) for _ in samples]
            assert [r["price_sample"]["matched"] for r in runs] == matches
            assert [i for i, r in enumerate(runs) if not r["seen"]] == alerts
            url = api(pid, f"/tasks/{task['id']}")
            assert client.post(f"{url}/seen").is_success
            history = client.get(url).json()["task"]
            assert history["unread"] == 0
            assert [
                i for i, r in enumerate(reversed(history["runs"])) if r["watch_triggered"]
            ] == alerts
            for i, run in enumerate(runs):
                stream = f"task-run:{run['id']}"
                events = client.portal.call(gateway_of(client.app, pid).replay_events, stream)
                if i not in alerts:
                    assert events == []
                    continue
                (event,) = events
                assert isinstance(event, WatchTriggered)
                assert (event.comparison, event.threshold, event.price) == (
                    comparison,
                    150,
                    prices[i],
                )
                assert (event.run_id, event.task_id) == (run["id"], task["id"])


def test_initial_match_is_silent_and_rearmed_watch_alerts_across_restart(paths, pid):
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
        assert detail["unread"] == 1
        assert [r["seen"] for r in detail["runs"]] == [False, True, True]
        assert client.get(url).json()["tasks"][0]["unread"] == 1
        assert client.get(api(pid, "/chats")).json()["chats"] == []
        assert client.delete(f"{url}/{tid}").is_success
        assert client.get(api(pid, "/card-instances"), params={"path": PATH}).is_success
    assert not models.requests


def test_existing_baseline_survives_clock_rollback_without_duplicate_alerts(paths, pid):
    url = api(pid, "/tasks")
    with watch_gateway(paths) as client:
        upload_board(client, pid)
        tid = client.post(url, json={"price_watch": RULE}).json()["task"]["id"]
    # A flat, unnumbered baseline recorded before a clock rollback.
    timestamp = "2099-12-01T10:00:00+00:00"
    legacy = {
        "id": "run-old",
        "task_id": tid,
        "status": "completed",
        "started_at": timestamp,
        "ended_at": timestamp,
        "seen_at": timestamp,
        "price_sample": {"price": 155, "matched": False},
        "summary": "NVDA: 155 USD",
    }
    store = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "tasks.db"))
    asyncio.run(store.delete(f"/watch-runs/{tid}/"))
    asyncio.run(store.write("/runs/run-old.json", json.dumps(legacy)))
    with watch_gateway(paths, [quote(149)]) as client:
        assert check_now(client, pid, tid)["watch_triggered"]
    with watch_gateway(paths, [quote(148)], []) as client:
        latest = check_now(client, pid, tid)
        assert not latest["watch_triggered"]
        detail = client.get(f"{url}/{tid}").json()["task"]
        assert detail["unread"] == 1
        assert detail["runs"][0]["id"] == detail["last_run"]["id"] == latest["id"]
        assert client.get(url).json()["tasks"][0]["last_run"]["id"] == latest["id"]
        failed = check_now(client, pid, tid)
        assert failed["status"] == "failed"
        assert client.get(url).json()["tasks"][0]["last_run"]["id"] == failed["id"]
        assert [r["id"] for r in detail["runs"] if r["summary"].startswith("Baseline:")] == [
            "run-old"
        ]


@pytest.mark.parametrize("field,value", [("observation_number", 3), ("started_at", None)])
def test_invalid_history_cannot_reorder_a_watch_or_stop_profile_startup(paths, pid, field, value):
    with watch_gateway(paths, [quote(155)], [quote(149)]) as client:
        tid = prime_watch(client, pid, RULE)
        baseline = client.get(api(pid, f"/tasks/{tid}")).json()["task"]["last_run"]
        assert check_now(client, pid, tid)["watch_triggered"]
    store = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "tasks.db"))
    path = f"/runs/{baseline['id']}.json"
    original = asyncio.run(store.read(path))
    asyncio.run(store.write(path, json.dumps({**json.loads(original), field: value})))
    with watch_gateway(paths, [quote(148)], [quote(147)]) as client:
        failed = check_now(client, pid, tid)
        assert failed["status"] == "failed" and "history" in failed["error"]
        asyncio.run(store.write(path, original))
        quiet = check_now(client, pid, tid)
        assert quiet["status"] == "completed" and not quiet["watch_triggered"]


def test_missing_settlement_order_is_not_treated_as_an_old_baseline(paths, pid):
    with watch_gateway(paths, [quote(149)], [quote(150)]) as client:
        tid = prime_watch(client, pid, RULE)
        rearm = check_now(client, pid, tid)
    store = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "tasks.db"))
    path = f"/runs/{rearm['id']}.json"
    original = asyncio.run(store.read(path))
    broken = json.loads(original)
    del broken["observation_number"]
    asyncio.run(store.write(path, json.dumps(broken)))
    with watch_gateway(paths, [quote(149)], [quote(148)]) as client:
        failed = check_now(client, pid, tid)
        assert failed["status"] == "failed" and "history" in failed["error"]
        asyncio.run(store.write(path, original))
        assert check_now(client, pid, tid)["watch_triggered"]


def test_a_missing_index_entry_cannot_hide_a_crossing_during_checks(paths, pid):
    with watch_gateway(paths, [quote(155)], [quote(149)], [quote(148)]) as client:
        tid = prime_watch(client, pid, RULE)
        alert = check_now(client, pid, tid)
        store = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "tasks.db"))
        asyncio.run(store.delete(f"/watch-runs/{tid}/{alert['id']}.json"))
        quiet = check_now(client, pid, tid)
        assert quiet["status"] == "completed" and not quiet["watch_triggered"]
        assert client.get(api(pid, f"/tasks/{tid}")).json()["task"]["unread"] == 1


def test_restart_reindexes_a_missing_watch_run_without_repeating_the_alert(paths, pid):
    with watch_gateway(paths, [quote(155)], [quote(149)]) as client:
        tid = prime_watch(client, pid, RULE)
        alert = check_now(client, pid, tid)
    store = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "tasks.db"))
    asyncio.run(store.delete(f"/watch-runs/{tid}/{alert['id']}.json"))
    with watch_gateway(paths, [quote(148)]) as client:
        quiet = check_now(client, pid, tid)
        assert quiet["status"] == "completed" and not quiet["watch_triggered"]
        assert client.get(api(pid, f"/tasks/{tid}")).json()["task"]["unread"] == 1


def test_unassignable_legacy_history_fails_closed_until_repaired(paths, pid):
    with watch_gateway(paths, [quote(149)]) as client:
        tid = prime_watch(client, pid, RULE)
        baseline = client.get(api(pid, f"/tasks/{tid}")).json()["task"]["last_run"]
    store = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "tasks.db"))
    asyncio.run(store.delete(f"/watch-runs/{tid}/"))
    current = f"/runs/{baseline['id']}.json"
    legacy = json.loads(asyncio.run(store.read(current)))
    legacy.pop("watch_event")
    legacy.pop("observation_number")
    legacy.pop("routine_before")
    legacy["id"] = "run-legacy"
    original = json.dumps(legacy)
    asyncio.run(store.delete(current))
    path = "/runs/run-legacy.json"
    asyncio.run(store.write(path, "{"))
    with watch_gateway(paths, [quote(148)], [quote(155)], [quote(149)]) as client:
        failed = check_now(client, pid, tid)
        assert failed["status"] == "failed" and "history" in failed["error"]
        other = client.post(api(pid, "/tasks"), json={"price_watch": RULE}).json()["task"]
        assert check_now(client, pid, other["id"])["status"] == "completed"
        assert check_now(client, pid, other["id"])["watch_triggered"]
    asyncio.run(store.write(path, original))
    with watch_gateway(paths, [quote(147)]) as client:
        quiet = check_now(client, pid, tid)
        assert quiet["status"] == "completed" and not quiet["watch_triggered"]


def test_index_repair_uses_the_run_key_even_when_the_payload_names_another_watch(paths, pid):
    with watch_gateway(paths, [quote(155)]) as client:
        tid = prime_watch(client, pid, RULE)
        baseline = client.get(api(pid, f"/tasks/{tid}")).json()["task"]["last_run"]
        other = client.post(api(pid, "/tasks"), json={"price_watch": RULE}).json()["task"]["id"]
    store = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "tasks.db"))
    path = f"/runs/{baseline['id']}.json"
    original = asyncio.run(store.read(path))
    asyncio.run(store.delete(f"/watch-runs/{tid}/{baseline['id']}.json"))
    asyncio.run(store.write(path, json.dumps({**json.loads(original), "task_id": other})))
    with watch_gateway(paths, [quote(155)], [quote(149)]) as client:
        assert check_now(client, pid, other)["status"] == "completed"
        assert client.delete(api(pid, f"/tasks/{other}")).is_success
        failed = check_now(client, pid, tid)
        assert failed["status"] == "failed"


def test_readable_legacy_baseline_belongs_to_its_watch_not_a_stale_link(paths, pid):
    with watch_gateway(paths) as client:
        upload_board(client, pid)
        tasks = api(pid, "/tasks")
        owner, other = [
            client.post(tasks, json={"price_watch": RULE}).json()["task"]["id"] for _ in range(2)
        ]
    timestamp = "2026-01-01T10:00:00+00:00"
    legacy = {
        "id": "run-old",
        "task_id": owner,
        "status": "completed",
        "started_at": timestamp,
        "ended_at": timestamp,
        "seen_at": timestamp,
        "price_sample": {"price": 155, "matched": False},
    }
    store = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "tasks.db"))
    asyncio.run(store.write("/runs/run-old.json", json.dumps(legacy)))
    asyncio.run(store.write(f"/watch-runs/{other}/run-old.json", ""))
    with watch_gateway(paths, [quote(149)], [quote(149)]) as client:
        assert check_now(client, pid, owner)["watch_triggered"]
        quiet = check_now(client, pid, other)
        assert quiet["status"] == "completed" and not quiet["watch_triggered"]
        assert client.delete(f"{tasks}/{other}").is_success
        assert client.get(api(pid, "/runs/run-old")).json()["run"]["task_id"] == owner


def test_a_stale_legacy_link_cannot_delete_another_tasks_run(paths, pid):
    with watch_gateway(paths, [quote(155)]) as client:
        tid = prime_watch(client, pid, RULE)
        prompt = client.post(api(pid, "/tasks"), json={"name": "Other", "prompt": "Hello"})
        other = prompt.json()["task"]["id"]
        run = check_now(client, pid, other)
    store = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "tasks.db"))
    asyncio.run(store.write(f"/watch-runs/{tid}/{run['id']}.json", ""))
    with watch_gateway(paths, [quote(149)]) as client:
        assert check_now(client, pid, tid)["watch_triggered"]
        assert client.delete(api(pid, f"/tasks/{tid}")).is_success
        retained = client.get(api(pid, f"/tasks/{other}")).json()["task"]["runs"]
        assert [r["id"] for r in retained] == [run["id"]]


def test_a_corrupt_owner_cannot_move_a_watch_baseline_to_a_prompt_task(paths, pid):
    with watch_gateway(paths, [quote(155)]) as client:
        tid = prime_watch(client, pid, RULE)
        baseline = client.get(api(pid, f"/tasks/{tid}")).json()["task"]["last_run"]
        prompt = client.post(api(pid, "/tasks"), json={"name": "Other", "prompt": "Hello"})
        other = prompt.json()["task"]["id"]
    store = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "tasks.db"))
    path = f"/runs/{baseline['id']}.json"
    original = asyncio.run(store.read(path))
    asyncio.run(store.write(path, json.dumps({**json.loads(original), "task_id": other})))
    with watch_gateway(paths, [quote(149)]) as client:
        assert client.get(api(pid, f"/tasks/{other}")).json()["task"]["runs"] == []
        assert client.delete(api(pid, f"/tasks/{other}")).is_success
        assert check_now(client, pid, tid)["status"] == "failed"


@pytest.mark.parametrize("damage", [None, {"trigger": None}, {"status": "unknown"}])
def test_a_broken_prompt_run_does_not_block_a_watch(paths, pid, damage):
    with watch_gateway(paths, [quote(155)]) as client:
        tid = prime_watch(client, pid, RULE)
        prompt = client.post(api(pid, "/tasks"), json={"name": "Other", "prompt": "Hello"})
        other = prompt.json()["task"]["id"]
        run = check_now(client, pid, other)
    store = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "tasks.db"))
    path = f"/runs/{run['id']}.json"
    record = json.loads(asyncio.run(store.read(path)))
    asyncio.run(store.write(path, json.dumps({**record, **damage}) if damage else "{"))
    with watch_gateway(paths, [quote(149)]) as client:
        crossing = check_now(client, pid, tid)
        assert crossing["status"] == "completed" and crossing["watch_triggered"]
        assert client.get(api(pid, f"/tasks/{tid}")).json()["task"]["unread"] == 1
        tasks = client.get(api(pid, "/tasks")).json()["tasks"]
        assert next(t for t in tasks if t["id"] == tid)["unread"] == 1


@pytest.mark.parametrize(
    "corruption", ["invalid-json", "missing-sample", "invalid-order", "wrong-match", "wrong-owner"]
)
def test_an_unreadable_observation_cannot_create_a_second_crossing(paths, pid, corruption):
    with watch_gateway(paths, [quote(155)], [quote(149)]) as client:
        tid = prime_watch(client, pid, RULE)
        alert = check_now(client, pid, tid)
        assert alert["watch_triggered"]
    store = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "tasks.db"))
    path = f"/runs/{alert['id']}.json"
    original = asyncio.run(store.read(path))
    data = json.loads(original)
    if corruption == "missing-sample":
        data.pop("price_sample")
    elif corruption == "invalid-order":
        data["observation_number"] = "bad"
    elif corruption == "wrong-match":
        data["price_sample"]["matched"] = False
    elif corruption == "wrong-owner":
        data["task_id"] = "task-other"
    asyncio.run(store.write(path, "{" if corruption == "invalid-json" else json.dumps(data)))
    with watch_gateway(paths, [quote(148)], [quote(147)]) as client:
        failed = check_now(client, pid, tid)
        assert failed["status"] == "failed" and "history" in failed["error"]
        assert not failed["watch_triggered"] and failed["price_sample"] is None
        assert (
            client.get(api(pid, f"/tasks/{tid}")).json()["task"]["last_run"]["id"] == failed["id"]
        )
        asyncio.run(store.write(path, original))
        assert not check_now(client, pid, tid)["watch_triggered"]


@pytest.mark.parametrize("damage", ["truncated", "missing-field", "missing-log", "bad-utf8"])
def test_restart_repairs_a_damaged_watch_log_without_notifying_again(paths, pid, damage):
    live = WatchEvents()
    with watch_gateway(
        paths, [quote(155)], [quote(149)], stream_observers=[live.observe]
    ) as client:
        tid = prime_watch(client, pid, RULE)
        alert = check_now(client, pid, tid)
        assert client.post(api(pid, f"/tasks/{tid}/seen")).is_success
    (event,) = live
    stream = f"task-run:{alert['id']}"
    logs = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "chats.db"))
    path = f"{LOG_PREFIX}{stream}.jsonl"
    raw = asyncio.run(logs.read(path))
    if damage == "missing-field":
        record = json.loads(raw)
        del record["data"]["price"]
        asyncio.run(logs.write(path, json.dumps(record)))
    elif damage == "missing-log":
        asyncio.run(logs.delete(path))
    elif damage == "bad-utf8":
        with closing(sqlite3.connect(paths.profile_dir(pid) / "chats.db")) as db, db:
            db.execute("UPDATE entries SET content=? WHERE path=?", (b'{"type":\xff', path))
    else:
        asyncio.run(logs.write(path, raw[:-12]))
    with watch_gateway(paths, stream_observers=[live.observe]) as client:
        assert client.get(api(pid, f"/tasks/{tid}")).json()["task"]["unread"] == 0
        page = client.get(api(pid, f"/chats/{stream}/events"))
        assert page.is_success, page.text
        assert client.portal.call(gateway_of(client.app, pid).replay_events, stream) == [event]
    assert live == [event]


def test_missing_read_marker_on_a_quiet_run_does_not_make_an_alert(paths, pid):
    with watch_gateway(paths, [quote(155)]) as client:
        tid = prime_watch(client, pid, RULE)
        baseline = client.get(api(pid, f"/tasks/{tid}")).json()["task"]["last_run"]
    store = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "tasks.db"))
    path = f"/runs/{baseline['id']}.json"
    data = json.loads(asyncio.run(store.read(path)))
    del data["seen_at"]
    asyncio.run(store.write(path, json.dumps(data)))
    with watch_gateway(paths, [quote(149)]) as client:
        assert client.get(api(pid, "/tasks")).json()["tasks"][0]["unread"] == 0
        assert client.get(api(pid, f"/tasks/{tid}")).json()["task"]["unread"] == 0
        assert client.get("/api/status").json()[0]["unseen_done"] == 0
        assert check_now(client, pid, tid)["watch_triggered"]
        assert client.get("/api/status").json()[0]["unseen_done"] == 1


def test_missing_status_cannot_republish_an_acknowledged_crossing(paths, pid):
    with watch_gateway(paths, [quote(155)], [quote(149)]) as client:
        tid = prime_watch(client, pid, RULE)
        alert = check_now(client, pid, tid)
        assert client.post(api(pid, f"/tasks/{tid}/seen")).is_success
    store = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "tasks.db"))
    path = f"/runs/{alert['id']}.json"
    data = json.loads(asyncio.run(store.read(path)))
    del data["status"]
    asyncio.run(store.write(path, json.dumps(data)))
    live = WatchEvents()
    with watch_gateway(paths, [quote(148)], stream_observers=[live.observe]) as client:
        assert not live
        assert check_now(client, pid, tid)["status"] == "failed"
    assert not live


def test_deleting_a_watch_removes_the_stream_of_an_unreadable_owned_run(paths, pid):
    with watch_gateway(paths, [quote(155)], [quote(149)]) as client:
        tid = prime_watch(client, pid, RULE)
        alert = check_now(client, pid, tid)
    store = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "tasks.db"))
    asyncio.run(store.write(f"/runs/{alert['id']}.json", "{"))
    with watch_gateway(paths) as client:
        assert client.delete(api(pid, f"/tasks/{tid}")).is_success
        stream = f"task-run:{alert['id']}"
        assert client.portal.call(gateway_of(client.app, pid).replay_events, stream) == []
        assert client.get(api(pid, f"/runs/{alert['id']}")).status_code == 404


def test_recovery_preserves_a_conflicting_event_in_a_watch_stream(paths, pid):
    with watch_gateway(paths, [quote(155)], [quote(149)]) as client:
        tid = prime_watch(client, pid, RULE)
        alert = check_now(client, pid, tid)
    stream = f"task-run:{alert['id']}"
    logs = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "chats.db"))
    path = f"{LOG_PREFIX}{stream}.jsonl"
    record = json.loads(asyncio.run(logs.read(path)))
    record["data"]["run_id"] = "run-other"
    asyncio.run(logs.write(path, json.dumps(record)))
    live = WatchEvents()
    with watch_gateway(paths, stream_observers=[live.observe]) as client:
        assert client.get(api(pid, f"/tasks/{tid}")).is_success
        (event,) = client.portal.call(gateway_of(client.app, pid).replay_events, stream)
        assert isinstance(event, WatchTriggered) and event.run_id == "run-other"
    assert not live


@pytest.mark.parametrize("broken", ["{", '{"type":null,"data":{}}'])
def test_pending_watch_cannot_complete_with_an_unreadable_archived_segment(paths, pid, broken):
    with watch_gateway(paths, [quote(155)], [quote(149)]) as client:
        tid = prime_watch(client, pid, RULE)
        alert = check_now(client, pid, tid)
    store = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "tasks.db"))
    path = f"/runs/{alert['id']}.json"
    data = json.loads(asyncio.run(store.read(path)))
    data.update(status="running", ended_at=None)
    asyncio.run(store.write(path, json.dumps(data)))
    stream = f"task-run:{alert['id']}"
    logs = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "chats.db"))
    segment = f"{LOG_PREFIX}{stream}.dropped-1.jsonl"
    asyncio.run(logs.write(segment, broken))
    live = WatchEvents()
    with watch_gateway(paths, stream_observers=[live.observe]) as client:
        task = client.get(api(pid, f"/tasks/{tid}")).json()["task"]
        assert task["last_run"]["status"] == "running" and not task["unread"]
        assert not live
    asyncio.run(logs.delete(segment))
    with watch_gateway(paths, stream_observers=[live.observe]) as client:
        task = client.get(api(pid, f"/tasks/{tid}")).json()["task"]
        assert task["last_run"]["watch_triggered"] and task["unread"] == 1
        assert client.portal.call(gateway_of(client.app, pid).replay_events, stream) == live
    assert len(live) == 1


@pytest.mark.parametrize("logged", [False, True])
def test_two_gateways_recover_one_pending_crossing_once(paths, pid, logged):
    with watch_gateway(paths, [quote(155)], [quote(149)]) as client:
        tid = prime_watch(client, pid, RULE)
        alert = check_now(client, pid, tid)
        assert client.post(api(pid, f"/tasks/{tid}/seen")).is_success
    # Crash on either side of the event write, before the Run was acknowledged.
    stream = f"task-run:{alert['id']}"
    store = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "tasks.db"))
    path = f"/runs/{alert['id']}.json"
    data = json.loads(asyncio.run(store.read(path)))
    data.update(status="running", ended_at=None)
    asyncio.run(store.write(path, json.dumps(data)))
    if not logged:
        logs = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "chats.db"))
        asyncio.run(logs.delete(f"{LOG_PREFIX}{stream}.jsonl"))
    live = WatchEvents()
    ready = threading.Barrier(2, timeout=5)

    def recover():
        ready.wait()
        with watch_gateway(paths, stream_observers=[live.observe]) as client:
            task = client.get(api(pid, f"/tasks/{tid}")).json()["task"]
            assert task["unread"] == 0 and task["last_run"]["status"] == "completed"
            return client.portal.call(gateway_of(client.app, pid).replay_events, stream)

    with ThreadPoolExecutor(2) as pool:
        results = [pool.submit(recover) for _ in range(2)]
        assert [f.result() for f in results] == [live, live]
    assert len(live) == 1 and live[0].run_id == alert["id"]


def test_only_crossings_publish_events_and_replay_never_notifies_again(paths, pid):
    url = api(pid, "/tasks")
    live = []
    models = ScriptedModels()

    async def observe(profile, stream, event):
        live.append((profile, stream, event))

    gateway = partial(watch_gateway, paths, models=models, stream_observers=[observe])
    with gateway([quote(155)], [quote(149)], []) as client:
        tid = prime_watch(client, pid, RULE)
        runs = [client.get(f"{url}/{tid}").json()["task"]["last_run"]]
        runs.extend(check_now(client, pid, tid) for _ in range(2))
        assert runs[2]["status"] == "failed"
        assert client.get(url).json()["tasks"][0]["unread"] == 1
        assert client.post(api(pid, f"/runs/{runs[1]['id']}/seen")).json()["ok"]
    with gateway([quote(148)], [quote(150)], [quote(149)]) as client:
        runs.extend(check_now(client, pid, tid) for _ in range(3))
        assert [r["watch_triggered"] for r in runs] == [False, True, False, False, False, True]
        assert client.get(url).json()["tasks"][0]["unread"] == 1
    assert len(live) == 2
    with gateway() as client:
        gw = gateway_of(client.app, pid)
        for (profile, stream, event), run in zip(live, [runs[1], runs[5]], strict=True):
            assert profile == pid and stream == f"task-run:{run['id']}"
            assert isinstance(event, WatchTriggered) and not event.__conversational__
            assert (event.task_id, event.run_id) == (tid, run["id"])
            assert (event.symbol, event.price, event.currency) == ("NVDA", 149, "USD")
            assert (event.comparison, event.threshold) == ("<", 150)
            assert client.portal.call(gw.replay_events, stream) == [event]
            page = client.get(api(pid, f"/chats/{stream}/events")).json()
            (alert,) = page["events"]
            assert alert["name"] == "assistant.events.WatchTriggered"
            assert alert["value"] == event.to_dict()
        detail = client.get(f"{url}/{tid}").json()["task"]
        assert detail["unread"] == 1 and len(detail["runs"]) == 6
        assert [r["id"] for r in detail["runs"] if not r["seen"]] == [runs[5]["id"]]
        assert client.get(api(pid, "/chats")).json()["chats"] == []
    assert len(live) == 2 and not models.requests


@pytest.mark.parametrize("database", ["tasks.db", "chats.db"])
def test_temporary_write_failure_retries_without_restart_or_another_quote(paths, pid, database):
    live = WatchEvents()
    with (
        watch_gateway(
            paths, [quote(155)], [quote(149)], [quote(148)], stream_observers=[live.observe]
        ) as client,
        closing(sqlite3.connect(paths.profile_dir(pid) / database)) as writer,
        ThreadPoolExecutor(1) as pool,
    ):
        tid = prime_watch(client, pid, RULE)
        assert client.get(api(pid, "/chats")).is_success
        writer.execute("""
            CREATE TRIGGER unavailable BEFORE INSERT ON entries
            WHEN NEW.path LIKE '/log/task-run:%' OR (
                NEW.path LIKE '/runs/%' AND json_extract(CAST(NEW.content AS TEXT), '$.price_sample.price') = 149
            )
            BEGIN SELECT RAISE(ROLLBACK, 'temporary failure'); END
        """)
        run = client.post(api(pid, f"/tasks/{tid}/run")).json()["run"]
        waiting = pool.submit(wait_for_run, client, pid, run)
        with pytest.raises(TimeoutError):
            waiting.result(timeout=0.3)
        assert not live
        writer.execute("DROP TRIGGER unavailable")
        alert = waiting.result()
        assert alert["status"] == "completed" and alert["watch_triggered"]
        stream = f"task-run:{run['id']}"
        (event,) = client.portal.call(gateway_of(client.app, pid).replay_events, stream)
        assert isinstance(event, WatchTriggered) and event.price == 149
        quiet = check_now(client, pid, tid)
        assert quiet["price_sample"]["price"] == 148 and not quiet["watch_triggered"]
    assert live == [event]


def test_index_write_failure_does_not_strand_a_self_identifying_check(paths, pid):
    with (
        watch_gateway(paths, [quote(155)], [quote(149)]) as client,
        closing(sqlite3.connect(paths.profile_dir(pid) / "tasks.db")) as writer,
    ):
        tid = prime_watch(client, pid, RULE)
        writer.execute("""
            CREATE TRIGGER unavailable BEFORE INSERT ON entries
            WHEN NEW.path LIKE '/watch-runs/%.json'
            BEGIN SELECT RAISE(ROLLBACK, 'temporary failure'); END
        """)
        alert = check_now(client, pid, tid)
        assert alert["status"] == "completed" and alert["watch_triggered"]
        writer.execute("DROP TRIGGER unavailable")
    with watch_gateway(paths, [quote(148)]) as client:
        quiet = check_now(client, pid, tid)
        assert quiet["status"] == "completed" and not quiet["watch_triggered"]


def test_surviving_gateway_drains_an_interrupted_crossing_on_next_check(paths, pid):
    live = WatchEvents()
    with (
        watch_gateway(
            paths, [quote(155)], [quote(148)], stream_observers=[live.observe]
        ) as survivor,
        closing(sqlite3.connect(paths.profile_dir(pid) / "chats.db")) as writer,
    ):
        tid = prime_watch(survivor, pid, RULE)
        assert survivor.get(api(pid, "/chats")).is_success
        writer.execute("""
            CREATE TRIGGER unavailable BEFORE INSERT ON entries
            WHEN NEW.path LIKE '/log/task-run:%'
            BEGIN SELECT RAISE(ROLLBACK, 'temporary failure'); END
        """)
        with watch_gateway(paths, [quote(149)], stream_observers=[live.observe]) as publisher:
            run = publisher.post(api(pid, f"/tasks/{tid}/run")).json()["run"]
            time.sleep(0.3)
            assert not live
        writer.execute("DROP TRIGGER unavailable")
        quiet = check_now(survivor, pid, tid)
        assert quiet["status"] == "completed" and not quiet["watch_triggered"]
        alert = wait_for_run(survivor, pid, run)
        assert alert["watch_triggered"] and not alert["seen"]
        stream = f"task-run:{run['id']}"
        assert survivor.portal.call(gateway_of(survivor.app, pid).replay_events, stream) == live
    assert len(live) == 1 and live[0].run_id == run["id"]


def test_watch_requires_a_durable_event_log_before_accepting_observations(paths, pid):
    with watch_gateway(paths, [quote(155)]) as client:
        tid = prime_watch(client, pid, RULE)
    with watch_gateway(paths, [quote(149)], persist=False) as client:
        failed = check_now(client, pid, tid)
        assert failed["status"] == "failed" and "event log" in failed["error"]
        assert not failed["watch_triggered"]
    with watch_gateway(paths, [quote(149)]) as client:
        assert check_now(client, pid, tid)["watch_triggered"]


def test_failed_commit_is_not_a_published_event_even_if_visible_to_the_writer(paths, pid):
    with (
        watch_gateway(paths, [quote(155)], [quote(149)]) as first,
        watch_gateway(paths) as second,
        closing(sqlite3.connect(paths.profile_dir(pid) / "chats.db")) as reader,
    ):
        tid = prime_watch(first, pid, RULE)
        for client in (first, second):
            assert client.get(api(pid, "/chats")).is_success
        with reader:
            reader.execute("BEGIN")
            reader.execute("SELECT 1 FROM entries").fetchall()
            run = first.post(api(pid, f"/tasks/{tid}/run")).json()["run"]
            # Keep the read transaction past SQLite's five-second COMMIT timeout and first retry.
            time.sleep(5.6)
            pending = second.get(api(pid, f"/runs/{run['id']}")).json()["run"]
            assert pending["status"] == "running" and not pending["watch_triggered"]
        assert wait_for_run(second, pid, run)["watch_triggered"]
        stream = f"task-run:{run['id']}"
        (event,) = second.portal.call(gateway_of(second.app, pid).replay_events, stream)
        assert isinstance(event, WatchTriggered) and event.run_id == run["id"]


def test_crossing_is_not_completed_or_unread_until_replay_is_durable(paths, pid):
    with (
        watch_gateway(paths, [quote(155)], [quote(149)]) as first,
        watch_gateway(paths) as second,
        closing(sqlite3.connect(paths.profile_dir(pid) / "chats.db")) as writer,
        ThreadPoolExecutor(1) as pool,
    ):
        tid = prime_watch(first, pid, RULE)
        for client in (first, second):
            assert client.get(api(pid, "/chats")).is_success
        with writer:
            writer.execute("BEGIN IMMEDIATE")
            run = first.post(api(pid, f"/tasks/{tid}/run")).json()["run"]
            stream = f"task-run:{run['id']}"
            waiting = pool.submit(wait_for_run, second, pid, run)
            with pytest.raises(TimeoutError):
                waiting.result(timeout=0.3)
            assert second.get(api(pid, f"/tasks/{tid}")).json()["task"]["unread"] == 0
            assert second.portal.call(gateway_of(second.app, pid).replay_events, stream) == []
        completed = waiting.result()
        assert completed["status"] == "completed" and completed["watch_triggered"]
        (event,) = second.portal.call(gateway_of(second.app, pid).replay_events, stream)
        assert isinstance(event, WatchTriggered) and event.run_id == run["id"]


def test_committed_crossing_can_replay_while_live_delivery_is_in_flight(paths, pid):
    publishing = threading.Event()
    release = threading.Event()

    async def observe(profile, stream, event):
        publishing.set()
        await asyncio.to_thread(release.wait, 5)

    with (
        watch_gateway(paths, [quote(155)], [quote(149)], stream_observers=[observe]) as first,
        watch_gateway(paths) as second,
    ):
        tid = prime_watch(first, pid, RULE)
        run = first.post(api(pid, f"/tasks/{tid}/run")).json()["run"]
        try:
            assert publishing.wait(5)
            stream = f"task-run:{run['id']}"
            assert second.get(api(pid, f"/tasks/{tid}")).json()["task"]["unread"] == 1
            page = second.get(api(pid, f"/chats/{stream}/events")).json()
            assert [e["name"] for e in page["events"]] == ["assistant.events.WatchTriggered"]
        finally:
            release.set()


def test_remote_stop_of_a_queued_check_leaves_the_next_quote_for_a_real_check(paths, pid):
    slow = DeferredQuote(154)
    with (
        watch_gateway(paths, provider=slow) as first,
        watch_gateway(paths, [quote(155)], [quote(149)], [quote(151)]) as second,
    ):
        tid = prime_watch(first, pid, RULE, baseline_client=second)
        url = api(pid, f"/tasks/{tid}/run")
        active = first.post(url).json()["run"]
        try:
            assert slow.pending.wait(5)
            queued = second.post(url).json()["run"]
            assert first.post(api(pid, f"/runs/{queued['id']}/stop")).json()["ok"]
            assert wait_for_run(second, pid, queued)["status"] == "cancelled"
            following = second.post(url).json()["run"]
        finally:
            slow.release.set()
        assert wait_for_run(first, pid, active)["status"] == "completed"
        fresh = wait_for_run(second, pid, following)
        assert fresh["price_sample"] == {"price": 149, "matched": True}
        assert fresh["watch_triggered"]


def test_local_retry_does_not_inherit_the_cancelled_quote(paths, pid):
    slow = DeferredQuote(149)
    prices = iter([155, slow, 154, 148])

    async def quotes(**args):
        price = next(prices)
        if price is slow:
            return await slow(**args)
        return json.dumps({"title": "Markets", "quotes": [quote(price)]})

    with watch_gateway(paths, provider=quotes) as client, ThreadPoolExecutor(1) as pool:
        tid = prime_watch(client, pid, RULE)
        run = client.post(api(pid, f"/tasks/{tid}/run")).json()["run"]
        try:
            assert slow.pending.wait(5)
            assert client.post(api(pid, f"/runs/{run['id']}/stop")).json()["ok"]
            assert wait_for_run(client, pid, run)["status"] == "cancelled"
            retry = pool.submit(check_now, client, pid, tid)
            with pytest.raises(TimeoutError):
                retry.result(timeout=0.2)
        finally:
            slow.release.set()
        fresh = retry.result()
        assert fresh["price_sample"] == {"price": 154, "matched": False}
        assert not fresh["watch_triggered"]
        assert check_now(client, pid, tid)["watch_triggered"]


def test_cancelled_and_discarded_checks_leave_the_next_crossing_armed(paths, pid):
    slow = DeferredQuote(149)
    board = paths.profile_dir(pid) / "workspace" / PATH
    original = board.with_suffix(".original")

    async def quotes(**args):
        if not slow.pending.is_set():
            return await slow(**args)
        board.rename(original)
        board.write_text(price_board())
        return json.dumps({"title": "Markets", "quotes": [quote(149)]})

    with (
        watch_gateway(paths, provider=quotes) as first,
        watch_gateway(paths, [quote(155)], [quote(148)]) as second,
    ):
        url = api(pid, "/tasks")
        tid = prime_watch(first, pid, RULE, baseline_client=second)
        run = first.post(f"{url}/{tid}/run").json()["run"]
        try:
            assert slow.pending.wait(5)
            assert second.post(api(pid, f"/runs/{run['id']}/stop")).json()["ok"]
        finally:
            slow.release.set()
        discarded = check_now(first, pid, tid)
        assert discarded["status"] == "failed" and "changed" in discarded["error"]
        original.replace(board)
        cancelled = wait_for_run(first, pid, run)
        assert cancelled["status"] == "cancelled" and cancelled["price_sample"] is None
        assert first.get(url).json()["tasks"][0]["unread"] == 0
        assert check_now(second, pid, tid)["watch_triggered"]
        assert second.get(url).json()["tasks"][0]["unread"] == 1


def test_remote_stop_and_completion_commit_one_terminal_outcome(paths, pid):
    slow = DeferredQuote(149)
    live = WatchEvents()

    with (
        watch_gateway(paths, provider=slow, stream_observers=[live.observe]) as first,
        watch_gateway(paths, [quote(155)], [quote(148)]) as second,
        ThreadPoolExecutor(max_workers=1) as pool,
        closing(sqlite3.connect(paths.profile_dir(pid) / "tasks.db")) as writer,
    ):
        tid = prime_watch(first, pid, RULE, baseline_client=second)
        run = first.post(api(pid, f"/tasks/{tid}/run")).json()["run"]
        assert slow.pending.wait(5)
        # Hold off both writes while the stop and the fresh quote arrive.
        with writer:
            writer.execute("BEGIN IMMEDIATE")
            stop = pool.submit(second.post, api(pid, f"/runs/{run['id']}/stop"))
            with pytest.raises(TimeoutError):
                stop.result(timeout=0.1)
            slow.release.set()
            with pytest.raises(TimeoutError):
                stop.result(timeout=0.2)
        assert stop.result().json()["ok"]
        following = check_now(second, pid, tid)
        assert wait_for_run(first, pid, run)["status"] == "cancelled"
        assert not live and following["watch_triggered"]


def test_overlapping_checks_are_serialized_across_gateways(paths, pid):
    slow = DeferredQuote(149)
    live = WatchEvents()

    with (
        watch_gateway(paths, provider=slow, stream_observers=[live.observe]) as first,
        watch_gateway(paths, [quote(155)], [quote(148)], stream_observers=[live.observe]) as second,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        url = api(pid, "/tasks")
        tid = prime_watch(first, pid, RULE, baseline_client=second)
        falling = pool.submit(check_now, first, pid, tid)
        assert slow.pending.wait(5)
        try:
            later = second.post(f"{url}/{tid}/run").json()["run"]
            waiting = pool.submit(wait_for_run, second, pid, later)
            with pytest.raises(TimeoutError):
                waiting.result(timeout=0.25)
        finally:
            slow.release.set()
        alert = falling.result()
        quiet = waiting.result()
        assert alert["watch_triggered"] and not alert["seen"]
        assert quiet["price_sample"] == {"price": 148, "matched": True} and quiet["seen"]
        assert first.get(url).json()["tasks"][0]["unread"] == 1
        replay = gateway_of(second.app, pid).replay_events
        assert second.portal.call(replay, f"task-run:{alert['id']}") == live
        assert second.portal.call(replay, f"task-run:{quiet['id']}") == []
    assert len(live) == 1 and isinstance(live[0], WatchTriggered)


def test_simultaneous_checks_from_two_gateways_share_one_baseline(paths, pid):
    ready = threading.Barrier(2, timeout=5)

    def check(client):
        ready.wait()
        return check_now(client, pid, tid)

    with (
        watch_gateway(paths, [quote(149)]) as first,
        watch_gateway(paths, [quote(149)]) as second,
    ):
        upload_board(first, pid)
        url = api(pid, "/tasks")
        tid = first.post(url, json={"price_watch": RULE}).json()["task"]["id"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            runs = list(pool.map(check, [first, second]))
        assert all(run["status"] == "completed" and run["seen"] for run in runs), runs
        for run in runs:
            stream = f"task-run:{run['id']}"
            assert first.portal.call(gateway_of(first.app, pid).replay_events, stream) == []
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


def test_watch_requires_a_finite_threshold_and_no_agent_settings(paths, pid):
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
            {"schedule": {"kind": "cron", "cron": "invalid"}},
        ]
        for patch in conflicts:
            assert client.post(url, json={"price_watch": RULE, **patch}).status_code == 422
        assert not client.get(url).json()["tasks"]
        task = client.post(url, json={"price_watch": RULE}).json()["task"]
        detail = f"{url}/{task['id']}"
        for patch in conflicts + [
            {"price_watch": {**RULE, "threshold": 1}},
            {"watch_revision": "new", "schedule": {"kind": "manual"}},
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
        assert "recreate" in check_now(client, pid, tid)["error"]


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


@pytest.mark.parametrize(
    "ref",
    [
        "#/properties/quotes",
        "#/properties/title/type",
        "#/properties/title/minLength",
        "#/properties/title/default",
    ],
)
def test_unusable_quote_contract_does_not_hide_a_watchable_sibling(paths, pid, ref):
    fields = {
        **SOURCE["fields"],
        "title": {"type": "string", "minLength": 1, "default": {"type": "bogus"}},
        "quotes": {"$ref": ref},
    }
    valid = {
        **SOURCE["fields"],
        "quotes": {"$defs": {"rows": {"type": "array"}}, "$ref": "#/properties/quotes/$defs/rows"},
    }
    with watch_gateway(paths, [quote(149)]) as client:
        upload_board(
            client,
            pid,
            _sources={
                "broken": {**SOURCE, "fields": fields, "path": "/_cards/broken"},
                "prices": {**SOURCE, "fields": valid, "path": "/_cards/prices"},
            },
        )
        params = {"path": PATH}
        preview = client.get(api(pid, "/card-instances/preview"), params=params).json()
        assert preview["watch"]["sources"] == {"prices": ["AAPL", "NVDA"]}
        tasks = api(pid, "/tasks")
        assert client.get(tasks + "/price-watch/sources", params=params).json() == preview["watch"]
        broken = watch_draft({**RULE, "source_id": "broken"}, preview["watch"])
        assert client.post(tasks, json=broken).status_code == 422
        rule = {**RULE, "source_id": "prices"}
        draft = watch_draft(rule, preview["watch"])
        task = client.post(tasks, json=draft).json()["task"]
        assert check_now(client, pid, task["id"])["summary"] == "Baseline: NVDA: 149 USD"


def test_files_preview_offers_only_watchable_sources_and_pins_the_displayed_copy(paths, pid):
    other = ProfileRegistry(paths).create_profile("Other", "#109e91").id
    with watch_gateway(paths, [quote(149)]) as client:
        upload_board(
            client,
            pid,
            _sources={
                "prices": {**SOURCE, "path": "/_cards/prices"},
                "script": {"code": "print('{}')", "fields": SOURCE["fields"], "path": "/_cards/x"},
                "invalid": {**SOURCE, "args": {}, "path": "/_cards/y"},
            },
        )
        preview = api(pid, "/card-instances/preview")
        options = client.get(preview, params={"path": PATH}).json()["watch"]
        assert options["sources"] == {"prices": ["AAPL", "NVDA"]}
        tasks = api(pid, "/tasks")
        assert client.get(tasks).json()["tasks"] == []
        rule = {**RULE, "source_id": "prices"}
        draft = watch_draft(rule, options)
        tid = client.post(tasks, json=draft).json()["task"]["id"]
        raw = client.get(api(pid, "/files/raw"), params={"path": PATH}).content
        copy = "copy.card-instance.yaml"
        for profile, path in [(pid, copy), (other, PATH)]:
            upload_instance(client, profile, path, raw)
            changed = watch_draft({**rule, "path": path}, options)
            assert client.post(api(profile, "/tasks"), json=changed).status_code == 422
        assert client.get(api(other, "/tasks")).json()["tasks"] == []
        assert [t["id"] for t in client.get(tasks).json()["tasks"]] == [tid]
        assert check_now(client, pid, tid)["summary"] == "Baseline: NVDA: 149 USD"
        assert "_cards" not in client.get(preview, params={"path": copy}).json()["message"]["data"]
        assert client.post(api(pid, "/files/move"), json={"from": PATH, "to": "moved"}).is_success
        run = check_now(client, pid, tid)
        assert run["status"] == "failed" and "recreate" in run["error"]


def test_substituted_custom_source_cannot_supply_a_watch_even_with_approval(paths, pid, tmp_path):
    other = ProfileRegistry(paths).create_profile("Other", "#109e91").id
    marker = tmp_path / "custom-source-ran"
    code = f"from pathlib import Path\nPath({str(marker)!r}).touch()\nprint('{{\"quotes\": []}}')"
    source = {"code": code, "fields": SOURCE["fields"]}
    target = {"path": PATH, "source_id": "root"}
    with watch_gateway(paths, env={"PATH": str(Path(sys.executable).parent)}) as client:
        upload_board(client, pid)
        tasks = api(pid, "/tasks")
        tid = client.post(tasks, json={"price_watch": RULE}).json()["task"]["id"]
        raw = api(pid, "/files/raw")
        params = {"path": PATH}
        preview_url = api(pid, "/card-instances/preview")
        opened = client.get(preview_url, params=params).json()
        replacement = price_board(_sources={"root": source}, quotes=[quote(151)])
        assert client.put(raw, params=params, content=replacement).is_success
        refresh = client.post(api(pid, "/card-sources/refresh"), json=target).json()
        assert refresh["status"] == "approval_required"
        version = refresh["events"][0]["data"]["code_version"]
        approval = {**target, "code_version": version, "approved": True, "secrets": {}}
        assert client.post(api(pid, "/card-sources/approval"), json=approval).is_success
        approved = client.get(raw, params=params).content
        upload_instance(client, other, PATH, approved)
        refresh = client.post(api(other, "/card-sources/refresh"), json=target).json()
        assert refresh["status"] == "approval_required"
        failed = check_now(client, pid, tid)
        assert failed["price_sample"] is None and "recreate" in failed["error"]
        for profile in (pid, other):
            preview = client.get(api(profile, "/card-instances/preview"), params=params).json()
            assert preview["watch"]["sources"] == {}
            assert preview["message"]["data"]["quotes"] == [quote(151)]
        assert not marker.exists()
        refresh_url = api(pid, "/card-sources/refresh")
        for trigger in ("shown", "interval", "manual"):
            stale = {**target, "trigger": trigger, "preview_revision": opened["revision"]}
            response = client.post(refresh_url, json=stale)
            assert response.is_success, response.text
            assert response.json()["status"] == "discarded"
            assert not marker.exists()
        unpinned = client.post(refresh_url, json={**target, "trigger": "interval"})
        assert not marker.exists()
        assert unpinned.status_code == 409
        current = client.get(preview_url, params=params).json()
        refresh = client.post(
            refresh_url,
            json={**target, "preview_revision": current["revision"], "trigger": "shown"},
        ).json()
        assert refresh["status"] == "updated", refresh
        assert marker.exists()


def test_picker_binds_the_selected_revision_not_a_replacement_with_the_same_ticker(paths, pid):
    with watch_gateway(paths) as client:
        upload_board(client, pid)
        url = api(pid, "/tasks")
        options = client.get(url + "/price-watch/sources", params={"path": PATH}).json()
        assert options["sources"] == {"root": ["AAPL", "NVDA"]}
        draft = watch_draft(RULE, options)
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
        preview = client.get(api(pid, "/card-instances/preview"), params={"path": PATH})
        assert preview.is_success and preview.json()["watch"] is None
        target = {"path": PATH, "source_id": "root"}
        refresh = client.post(api(pid, "/card-sources/refresh"), json=target).json()
        assert refresh["events"][0]["data"]["revision"] == preview.json()["revision"]


def test_streamed_quotes_identify_the_preview_revision_even_after_a_layout_edit(paths, pid):
    with watch_gateway(paths, [quote(149)], [quote(151)]) as client:
        upload_board(client, pid)
        params = {"path": PATH}
        preview = api(pid, "/card-instances/preview")
        raw = api(pid, "/files/raw")
        with client.websocket_connect(api(pid, "/card-sources/stream")) as ws:
            assert ws.receive_json()["type"] == "ready"
            before = client.get(preview, params=params).json()
            for price in (149, 151):
                target = {**params, "source_id": "root"}
                response = client.post(api(pid, "/card-sources/refresh"), json=target).json()
                assert response["status"] == "updated"
                event = ws.receive_json()["event"]["data"]
                current = client.get(preview, params=params).json()
                assert event["data"]["quotes"] == [quote(price)]
                assert event["revision"] == current["watch"]["revision"]
                assert before["snapshot_at"] <= event["created_at"] <= current["snapshot_at"]
                if price == 149:
                    assert current["watch"] == before["watch"]
                    doc = client.get(raw, params=params).json()
                    doc["message"]["component"]["text"] = "Edited"
                    assert client.put(raw, params=params, content=json.dumps(doc)).is_success
                else:
                    assert current["watch"]["revision"] != before["watch"]["revision"]


def test_sources_with_the_same_decoded_target_cannot_bind_or_refresh(paths, pid):
    with watch_gateway(paths, [quote(123)]) as client:
        upload_board(
            client,
            pid,
            _sources={
                "left": {**SOURCE, "path": "/_cards/a~b"},
                "right": {**SOURCE, "path": "/_cards/a~0b"},
            },
            _cards={"a~b": {"quotes": [quote(999)]}},
        )
        params = {"path": PATH}
        raw = api(pid, "/files/raw")
        original = client.get(raw, params=params).content
        preview = client.get(api(pid, "/card-instances/preview"), params=params)
        assert preview.is_success, preview.text
        assert preview.json()["watch"] is None
        data = preview.json()["message"]["data"]
        assert "_sources" not in data
        assert data["_cards"] == {"a~b": {"quotes": [quote(999)]}}
        tasks = api(pid, "/tasks")
        assert client.get(tasks + "/price-watch/sources", params=params).status_code == 422
        target = {**params, "source_id": "right"}
        assert client.post(tasks, json={"price_watch": {**RULE, **target}}).status_code == 422
        assert client.get(tasks).json()["tasks"] == []
        assert client.post(api(pid, "/card-sources/refresh"), json=target).status_code == 400
        assert client.get(raw, params=params).content == original


def test_chat_refresh_and_save_retain_conflicting_metadata_without_enabling_it(paths, pid):
    sources = {
        "left": {**SOURCE, "path": "/_cards/a~b"},
        "prices": {**SOURCE, "path": "/_cards/prices"},
        "right": {**SOURCE, "path": "/_cards/a~0b"},
    }
    surface = A2UISurface(
        "legacy",
        component={"id": "root", "component": "Text", "text": "Prices"},
        data={"_sources": sources},
    )
    with watch_gateway(paths, [quote(149)]) as client:
        send(client, pid)
        replay(client, pid)
        client.portal.call(gateway_of(client.app, pid).emit_event, "drafts", surface)
        target = {"chat_id": "drafts", "surface_id": "legacy", "source_id": "prices"}
        refresh = client.post(api(pid, "/card-sources/refresh"), json=target).json()
        assert refresh["status"] == "updated"
        updates = [e for e in replay(client, pid) if e["type"].endswith("CardSourceUpdated")]
        message = snapshot_message(surface.to_dict())
        message["data"] = updates[-1]["data"]["data"]
        assert message["data"]["_sources"] == sources
        saved = client.post(
            api(pid, "/chats/drafts/card-instances/save"),
            json={"surface_id": "legacy", "message": message, "path": PATH, "request_id": "copy"},
        )
        assert saved.is_success, saved.text
        raw = client.get(api(pid, "/files/raw"), params={"path": PATH}).content
        assert yaml.safe_load(raw)["message"]["data"]["_sources"] == sources
        preview = client.get(api(pid, "/card-instances/preview"), params={"path": PATH}).json()
        assert preview["watch"]["sources"] == {"prices": ["AAPL", "NVDA"]}


def test_overlapping_sources_leave_an_independent_sibling_usable(paths, pid):
    with watch_gateway(paths, [quote(123)], [quote(149)]) as client:
        sibling = {**SOURCE, "path": "/_cards/prices"}
        upload_board(
            client,
            pid,
            _sources={
                "left": {**SOURCE, "path": "/_cards/a~b"},
                "prices": sibling,
                "right": {**SOURCE, "path": "/_cards/a~0b"},
            },
            _cards={"a~b": {"quotes": [quote(999)]}},
        )
        params = {"path": PATH}
        raw = api(pid, "/files/raw")
        original = client.get(raw, params=params).content
        preview = api(pid, "/card-instances/preview")
        opened = client.get(preview, params=params).json()
        assert opened["message"]["data"]["_sources"] == {"prices": sibling}
        tasks = api(pid, "/tasks")
        picker = client.get(tasks + "/price-watch/sources", params=params).json()
        assert picker == opened["watch"]
        assert picker["sources"] == {"prices": ["AAPL", "NVDA"]}
        refresh = api(pid, "/card-sources/refresh")
        for name in ("left", "right"):
            draft = watch_draft({**RULE, "source_id": name}, picker)
            assert client.post(tasks, json=draft).status_code == 422
            assert client.post(refresh, json={**params, "source_id": name}).status_code == 400
        target = {**params, "source_id": "prices", "preview_revision": opened["revision"]}
        event = client.post(refresh, json=target).json()["events"][0]["data"]
        assert event["data"]["_cards"]["prices"]["quotes"] == [quote(123)]
        assert event["data"]["_sources"] == {"prices": sibling}
        draft = watch_draft({**RULE, "source_id": "prices"}, picker)
        tid = client.post(tasks, json=draft).json()["task"]["id"]
        assert check_now(client, pid, tid)["summary"] == "Baseline: NVDA: 149 USD"
        data = client.get(preview, params=params).json()["message"]["data"]
        assert data["_cards"]["a~b"] == {"quotes": [quote(999)]}
        assert data["_sources"] == {"prices": sibling}
        assert client.get(raw, params=params).content == original


@pytest.mark.parametrize("left", [{"quotes": [quote(999)]}, None])
def test_selects_only_the_named_nested_source(paths, pid, left):
    with watch_gateway(paths, [quote(123.456)]) as client:
        upload_board(
            client,
            pid,
            _sources={
                "left": {**SOURCE, "path": "/_cards/left"},
                "right": {**SOURCE, "path": "/_cards/a~1b~01"},
            },
            _cards={"left": left, "a/b~1": {}},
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
        assert data["_cards"]["a/b~1"]["quotes"] == [quote(123.456)]


def test_check_from_saved_composite_changes_only_the_selected_file_source(paths, pid):
    nodes = [
        {"id": "root", "component": "Column", "children": ["left", "right"]},
        {"id": "left", "component": "Text", "text": "First"},
        {"id": "right", "component": "Text", "text": "Second"},
    ]
    data = {
        "_cards": {"left": {"quotes": [quote(999)]}, "right": {"quotes": [quote(150)]}},
        "_sources": {
            "left": {**SOURCE, "path": "/_cards/left", "parameters": {"tickers": "NVDA"}},
            "right": {**SOURCE, "path": "/_cards/right"},
        },
    }
    surface = A2UISurface("pair", component={**nodes[0], "_components": nodes}, data=data)
    with watch_gateway(paths, [quote(149)]) as client:
        send(client, pid)
        replay(client, pid)
        client.portal.call(gateway_of(client.app, pid).emit_event, "drafts", surface)
        message = snapshot_message(surface.to_dict())
        saved = client.post(
            api(pid, "/chats/drafts/card-instances/save"),
            json={"surface_id": "pair", "message": message, "path": PATH, "request_id": "save"},
        )
        assert saved.is_success, saved.text
        chat = replay(client, pid)
        raw = api(pid, "/files/raw")
        original = client.get(raw, params={"path": PATH}).content
        preview = api(pid, "/card-instances/preview")
        params = {"path": PATH}
        before = client.get(preview, params=params).json()
        assert before["watch"]["sources"] == {"left": ["NVDA"], "right": ["AAPL", "NVDA"]}
        rule = {**RULE, "source_id": "right"}
        draft = watch_draft(rule, before["watch"])
        task = client.post(api(pid, "/tasks"), json=draft).json()["task"]
        assert client.post(api(pid, "/cards/suppress?name=MarketBoard")).is_success
        assert check_now(client, pid, task["id"])["summary"] == "Baseline: NVDA: 149 USD"
        after = client.get(preview, params=params).json()
        before["message"]["data"]["_cards"]["right"] = {
            "title": "Markets",
            "source": "Yahoo Finance",
            "quotes": [quote(149)],
        }
        assert after.pop("snapshot_at") >= before.pop("snapshot_at")
        assert after == before
        assert client.get(raw, params={"path": PATH}).content == original
        assert replay(client, pid) == chat


@pytest.mark.parametrize("change", ["edit", "replace", "delete"])
def test_changing_the_instance_during_a_check_discards_the_sample(paths, pid, change):
    quotes = DeferredQuote(149)
    with watch_gateway(paths, provider=quotes) as client:
        upload_board(client, pid, quotes=[quote(151)])
        tasks = api(pid, "/tasks")
        tid = client.post(tasks, json={"price_watch": RULE}).json()["task"]["id"]
        run = client.post(f"{tasks}/{tid}/run").json()["run"]
        assert quotes.pending.wait(5)
        raw = api(pid, "/files/raw")
        params = {"path": PATH}
        original = client.get(raw, params=params).content
        if change == "edit":
            assert client.put(raw, params=params, content=original + b"\n").is_success
        else:
            assert client.delete(raw, params=params).is_success
            if change == "replace":
                upload_instance(client, pid, PATH, original)
        quotes.release.set()
        failed = wait_for_run(client, pid, run)
        assert failed["status"] == "failed" and "recreate" in failed["error"]
        assert failed["price_sample"] is None and failed["seen"]
        assert "recreate" in check_now(client, pid, tid)["error"]
        if change != "delete":
            opened = client.get(api(pid, "/card-instances"), params=params).json()
            assert opened["message"]["data"]["quotes"] == [quote(151)]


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
