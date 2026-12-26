"""Manual Price Watches through the Profile Gateway, with real Files and Run stores."""

import asyncio
import json

from ag2.knowledge import SqliteKnowledgeStore
from fastapi.testclient import TestClient

from assistant.gateway.app import create_app
from assistant.profiles import ProfileRegistry
from tests.support.apps import api, make_manager
from tests.support.cards import PRICE_PATH as PATH
from tests.support.cards import QUOTE_SOURCE as SOURCE
from tests.support.cards import check_now as check
from tests.support.cards import price_board as board
from tests.support.cards import quote
from tests.support.cards import upload_board as upload
from tests.support.cards import watch_gateway as gateway
from tests.support.fakes import ScriptedModels

RULE = {"path": PATH, "symbol": "NVDA", "comparison": "<", "threshold": 150, "currency": "USD"}


def test_comparison_boundaries(paths):
    pid = ProfileRegistry(paths).create_profile("Prices", "#109e91").id
    results = {
        "<": [True, False, False],
        "<=": [True, True, False],
        "==": [False, True, False],
        ">=": [False, True, True],
        ">": [False, False, True],
    }
    samples = [[quote(149.999)], [quote(150)], [quote(150.001)]]
    with gateway(paths, *(samples * len(results))) as client:
        upload(client, pid)
        for comparison, expected in results.items():
            rule = {**RULE, "comparison": comparison}
            task = client.post(api(pid, "/tasks"), json={"price_watch": rule}).json()["task"]
            assert [
                check(client, pid, task["id"])["price_sample"]["matched"] for _ in samples
            ] == expected


def test_fresh_manual_checks_are_silent_and_durable_across_restart(paths):
    pid = ProfileRegistry(paths).create_profile("Prices", "#109e91").id
    models = ScriptedModels()
    url = api(pid, "/tasks")
    other = quote(1, "AAPL")
    with gateway(paths, [other, quote(149.75)], [quote(151), other], models=models) as client:
        upload(client, pid)
        response = client.post(url, json={"price_watch": RULE})
        assert response.is_success, response.text
        task = response.json()["task"]
        tid = task["id"]
        assert task["name"] == "Watch NVDA < 150 USD"
        assert task["schedule"]["kind"] == "manual" and not task["next_run_at"]
        assert task["price_watch"] == {**RULE, "source_id": "root"}
        assert client.get(url).json()["tasks"] == [task]
        first = check(client, pid, tid)
        assert first["status"] == "completed", first
        assert first["summary"] == "Baseline: NVDA: 149.75 USD"
        assert first["ended_at"] and first["seen"]
        assert first["price_sample"] == {"price": 149.75, "matched": True}
        assert check(client, pid, tid)["price_sample"] == {"price": 151, "matched": False}
        assert client.get(api(pid, "/chats")).json()["chats"] == []
    with gateway(paths, [quote(149)], models=models) as client:
        assert check(client, pid, tid)["summary"] == "NVDA: 149 USD"
        detail = client.get(f"{url}/{tid}").json()["task"]
        assert detail["price_watch"] == task["price_watch"]
        assert detail["unread"] == 0 and len(detail["runs"]) == 3
        assert all(r["seen"] for r in detail["runs"])
        assert client.get(api(pid, "/chats")).json()["chats"] == []
        assert client.delete(f"{url}/{tid}").is_success
        assert client.get(api(pid, "/card-instances"), params={"path": PATH}).is_success
    assert not models.requests


def test_invalid_quotes_are_visible_failures_not_samples(paths):
    pid = ProfileRegistry(paths).create_profile("Prices", "#109e91").id
    bad = [
        [],
        [quote(1, "AAPL")],
        [quote(1, currency="CAD")],
        [quote(1), quote(2)],
        [{"symbol": "NVDA", "currency": "USD"}],
        *[[quote(value)] for value in (None, "150", True, False, float("nan"), float("inf"))],
    ]
    with gateway(paths, bad[0], [quote(150), quote(99, currency="CAD")], *bad[1:]) as client:
        upload(client, pid)
        task = client.post(api(pid, "/tasks"), json={"price_watch": RULE}).json()["task"]
        tid = task["id"]
        assert check(client, pid, tid)["status"] == "failed"
        assert check(client, pid, tid)["summary"] == "Baseline: NVDA: 150 USD"
        for _ in bad[1:]:
            run = check(client, pid, tid)
            assert run["status"] == "failed" and run["error"], run
            assert run["price_sample"] is None and run["seen"]
    with gateway(paths, [quote(0)]) as client:
        detail = client.get(api(pid, f"/tasks/{tid}")).json()["task"]
        assert detail["unread"] == 0
        assert [r["price_sample"] for r in detail["runs"] if r["price_sample"]] == [
            {"price": 150, "matched": False}
        ]
        assert check(client, pid, tid)["summary"] == "NVDA: 0 USD"


def test_only_manual_rules_with_a_finite_threshold_and_no_agent_settings(paths):
    pid = ProfileRegistry(paths).create_profile("Prices", "#109e91").id
    url = api(pid, "/tasks")
    with gateway(paths) as client:
        upload(client, pid)
        for change in (
            {"threshold": True},
            {"threshold": "10"},
            {"comparison": "!="},
            {"currency": "US"},
            {"currency": "12$"},
            {"symbol": "TSLA"},
            {"source_id": "missing"},
            {"path": "../" + PATH},
        ):
            assert client.post(url, json={"price_watch": {**RULE, **change}}).status_code == 422
        payload = json.dumps({"price_watch": RULE}).replace("150", "1e999")
        assert (
            client.post(
                url, content=payload, headers={"Content-Type": "application/json"}
            ).status_code
            == 422
        )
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
        for patch in conflicts + [{"price_watch": {**RULE, "threshold": 1}}]:
            assert client.patch(f"{url}/{task['id']}", json=patch).status_code == 422


def test_target_is_a_regular_saved_instance_in_this_profile_not_a_catalog_entry(paths):
    registry = ProfileRegistry(paths)
    pid = registry.create_profile("Prices", "#109e91").id
    other = registry.create_profile("Other", "#109e91").id
    with gateway(paths, [quote(1)]) as client:
        upload(client, other)
        root = paths.profile_dir(pid) / "workspace"
        root.mkdir(parents=True, exist_ok=True)
        outside = paths.profile_dir(other) / "workspace" / PATH
        (root / "soft.card-instance.yaml").symlink_to(outside)
        (root / "hard.card-instance.yaml").hardlink_to(outside)
        (root / "linked").symlink_to(outside.parent, target_is_directory=True)
        upload(client, pid, "static.card-instance.yaml", _sources={})
        unsupported = {**SOURCE, "fields": {"quotes": {"type": "string"}}}
        upload(client, pid, "bad.card-instance.yaml", _sources={"root": unsupported})
        too_many = {**SOURCE, "args": {"symbols": "A,B,C,D,E,F,G,H,I,J,NVDA"}}
        upload(client, pid, "limit.card-instance.yaml", _sources={"root": too_many})
        malformed = {**SOURCE, "args": {"parameter": "tickers"}}
        upload(client, pid, "args.card-instance.yaml", _sources={"root": malformed})
        upload(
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
        upload(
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
        upload(client, pid)
        tid = client.post(url, json={"price_watch": RULE}).json()["task"]["id"]
        assert client.get(api(other, f"/tasks/{tid}")).status_code == 404
        assert client.post(api(other, f"/tasks/{tid}/run")).status_code == 404
        target = root / PATH
        replacement = root / "replacement"
        replacement.write_bytes(target.read_bytes())
        replacement.replace(target)
        assert "recreate" in check(client, pid, tid)["error"]
        target.unlink()
        assert check(client, pid, tid)["status"] == "failed"


def test_picker_binds_the_selected_revision_not_a_replacement_with_the_same_ticker(paths):
    pid = ProfileRegistry(paths).create_profile("Prices", "#109e91").id
    with gateway(paths) as client:
        upload(client, pid)
        url = api(pid, "/tasks")
        options = client.get(url + "/price-watch/sources", params={"path": PATH}).json()
        assert options["sources"] == {"root": ["AAPL", "NVDA"]}
        draft = {"price_watch": RULE, "watch_revision": options["revision"]}
        assert client.get(url).json()["tasks"] == []
        (paths.profile_dir(pid) / "workspace" / PATH).write_text(board())
        assert client.post(url, json=draft).status_code == 422
        assert client.get(url).json()["tasks"] == []


def test_a_linked_workspace_cannot_supply_another_profiles_quotes(paths):
    registry = ProfileRegistry(paths)
    pid = registry.create_profile("Prices", "#109e91").id
    other = registry.create_profile("Other", "#109e91").id
    with gateway(paths) as client:
        upload(client, other)
        root = paths.profile_dir(pid) / "workspace"
        if root.exists():
            root.rename(root.with_name("original"))
        root.symlink_to(paths.profile_dir(other) / "workspace", target_is_directory=True)
        assert client.post(api(pid, "/tasks"), json={"price_watch": RULE}).status_code == 422


def test_selects_only_the_named_nested_source(paths):
    pid = ProfileRegistry(paths).create_profile("Prices", "#109e91").id
    with gateway(paths, [quote(123.456)]) as client:
        upload(
            client,
            pid,
            _sources={
                "left": {**SOURCE, "path": "/_cards/left"},
                "right": {**SOURCE, "path": "/_cards/a~1b"},
            },
            _cards={"left": {"quotes": [quote(999)]}, "a/b": {}},
        )
        rule = {**RULE, "source_id": "right", "comparison": ">=", "threshold": 123.456}
        task = client.post(api(pid, "/tasks"), json={"price_watch": rule}).json()["task"]
        assert check(client, pid, task["id"])["price_sample"] == {"price": 123.456, "matched": True}
        data = client.get(api(pid, "/card-instances"), params={"path": PATH}).json()["message"][
            "data"
        ]
        assert data["_cards"]["left"]["quotes"] == [quote(999)]
        assert data["_cards"]["a/b"]["quotes"] == [quote(123.456)]


def test_replacing_the_instance_during_a_check_discards_the_sample(paths):
    pid = ProfileRegistry(paths).create_profile("Prices", "#109e91").id

    async def replaced(**args):
        (paths.profile_dir(pid) / "workspace" / PATH).write_text(board())
        return json.dumps({"quotes": [quote(149)]})

    app = create_app(make_manager(paths, persist=True), card_source_tools={"get_quotes": replaced})
    with TestClient(app) as client:
        upload(client, pid)
        task = client.post(api(pid, "/tasks"), json={"price_watch": RULE}).json()["task"]
        run = check(client, pid, task["id"])
        assert run["status"] == "failed" and "changed" in run["error"]
        assert run["price_sample"] is None and run["seen"]


def test_legacy_prompt_task_still_runs_a_turn(paths):
    pid = ProfileRegistry(paths).create_profile("Prompts", "#109e91").id
    directory = paths.profile_dir(pid)
    directory.mkdir(parents=True, exist_ok=True)
    store = SqliteKnowledgeStore(str(directory / "tasks.db"))
    legacy = {"id": "task-old", "name": "Daily", "prompt": "Say hello", "recall_depth": 1}
    asyncio.run(store.write("/tasks/task-old.json", json.dumps(legacy)))
    with gateway(paths) as client:
        task = client.get(api(pid, "/tasks/task-old")).json()["task"]
        assert task["prompt"] == "Say hello" and task["recall_depth"] == 1
        assert task["price_watch"] is None
        run = check(client, pid, task["id"])
        assert run["status"] == "completed" and not run["seen"]
        assert run["summary"] == "Fake summary." and run["price_sample"] is None
