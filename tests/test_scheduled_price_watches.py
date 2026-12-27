"""Price Watch schedules on the Profile Gateway's own scheduler and persistent stores."""

import asyncio
import json
import sqlite3
from datetime import datetime

import pytest
from ag2.knowledge import SqliteKnowledgeStore

from tests.support.apps import api
from tests.support.cards import (
    HOURLY,
    PRICE_PATH,
    PRICE_RULE,
    DeferredQuote,
    WatchEvents,
    block_watch_writes,
    check_now,
    create_watch,
    quote,
    scheduled_check,
    task_service,
    tick,
    wait_for_run,
    watch_gateway,
)
from tests.support.chat import wait_for
from tests.support.fakes import ScriptedModels

ONCE = {"kind": "once", "at": "2099-01-01T10:00:00+00:00"}


def test_one_off_sets_a_silent_baseline_then_cron_alerts_after_restart(paths, pid):
    models = ScriptedModels()
    with watch_gateway(paths, [quote(149)], models=models) as client:
        watch = create_watch(client, pid, ONCE)
        tid = watch["id"]
        url = api(pid, f"/tasks/{tid}")
        assert watch["next_run_at"] == ONCE["at"]
        assert tick(client, pid, ONCE["at"]) == [tid]
        task = client.get(url).json()["task"]
        first = wait_for_run(client, pid, task["last_run"])
        assert first["trigger"] == "once" and first["summary"] == "Baseline: NVDA: 149 USD"
        assert not first["watch_triggered"] and first["seen"]
        assert task["schedule"]["kind"] == "manual" and not task["next_run_at"]
        assert tick(client, pid, ONCE["at"]) == []
        edits = {"name": "NVDA", "description": "Markets", "schedule": HOURLY}
        updated = client.patch(url, json=edits).json()["task"]
        assert updated["price_watch"] == watch["price_watch"]
        assert updated["name"] == "NVDA" and updated["description"] == "Markets"
        slot = updated["next_run_at"]
    with watch_gateway(paths, [quote(155)], [quote(149)], models=models) as client:
        assert check_now(client, pid, tid)["summary"] == "NVDA: 155 USD"
        assert client.get(url).json()["task"]["next_run_at"] == slot
        assert tick(client, pid, slot) == [tid]
        task = client.get(url).json()["task"]
        alert = wait_for_run(client, pid, task["last_run"])
        assert alert["trigger"] == "schedule" and alert["watch_triggered"]
        assert task["next_run_at"] > slot and tick(client, pid, slot) == []
        assert client.get(url).json()["task"]["unread"] == 1
        assert client.get(api(pid, "/chats")).json()["chats"] == []
        assert client.delete(url).is_success
        assert tick(client, pid, task["next_run_at"]) == []
        assert client.get(api(pid, "/card-instances"), params={"path": PRICE_PATH}).is_success
    assert not models.requests


@pytest.mark.parametrize("action", ["pause", "resume", "stop"])
def test_inflight_schedule_cannot_consume_the_next_crossing(paths, pid, action):
    slow = DeferredQuote(149)
    with (
        watch_gateway(paths, provider=slow) as owner,
        watch_gateway(paths, [quote(155)], [quote(148)]) as peer,
    ):
        assert task_service(owner, pid).scheduler_running
        assert not task_service(peer, pid).scheduler_running
        task = create_watch(owner, pid)
        tid = task["id"]
        url = api(pid, f"/tasks/{tid}")
        assert tick(peer, pid, task["next_run_at"]) == []
        assert peer.get(url).json()["task"]["runs"] == []
        assert check_now(peer, pid, tid)["summary"] == "Baseline: NVDA: 155 USD"
        assert tick(owner, pid, task["next_run_at"]) == [tid]
        try:
            assert slow.pending.wait(5)
            assert owner.app.state.profiles.activity.busy
            current = peer.get(url).json()["task"]
            run = current["last_run"]
            assert run["status"] == "running"
            if action == "stop":
                assert peer.post(api(pid, f"/runs/{run['id']}/stop")).json()["ok"]
            else:
                paused = peer.patch(url, json={"paused": True}).json()["task"]
                assert paused["paused"] and not paused["next_run_at"]
                assert tick(owner, pid, current["next_run_at"]) == []
                if action == "resume":
                    resumed = peer.patch(url, json={"paused": False}).json()["task"]
                    assert resumed["next_run_at"]
        finally:
            slow.release.set()
        outcome = wait_for_run(owner, pid, run)
        assert outcome["status"] == "cancelled" and not outcome["price_sample"]
        assert check_now(peer, pid, tid)["watch_triggered"]
        assert peer.get(url).json()["task"]["unread"] == 1


def test_timezone_less_once_is_reported_as_a_gateway_local_instant(paths, pid):
    with watch_gateway(paths) as client:
        time = "2099-01-03T09:00:00"
        task = create_watch(client, pid, {"kind": "once", "at": time})
        instant = datetime.fromisoformat(time).astimezone()
        assert datetime.fromisoformat(task["next_run_at"]) == instant
        assert datetime.fromisoformat(task["schedule"]["at"]) == instant


def test_compact_one_off_is_returned_as_an_instant_the_editor_can_parse(paths, pid):
    with watch_gateway(paths) as client:
        watch = create_watch(client, pid, {"kind": "once", "at": "20990101T100000+00:00"})
        assert watch["schedule"]["at"] == watch["next_run_at"] == ONCE["at"]
        updated = client.patch(
            api(pid, f"/tasks/{watch['id']}"),
            json={"schedule": {"kind": "once", "at": "20990102T100000Z"}},
        ).json()["task"]
        assert updated["schedule"]["at"] == updated["next_run_at"] == "2099-01-02T10:00:00Z"
        assert tick(client, pid, ONCE["at"]) == []


def test_failed_pause_keeps_inflight_check_alive(paths, pid):
    slow = DeferredQuote(149)
    with watch_gateway(paths, provider=slow) as client:
        task = create_watch(client, pid)
        url = api(pid, f"/tasks/{task['id']}")
        tick(client, pid, task["next_run_at"])
        try:
            assert slow.pending.wait(5)
            before = client.get(url).json()["task"]
            with block_watch_writes(paths, pid), pytest.raises(sqlite3.Error, match="temporary"):
                client.patch(url, json={"paused": True})
            assert client.get(url).json()["task"] == before
        finally:
            slow.release.set()
        assert wait_for_run(client, pid, before["last_run"])["status"] == "completed"


def test_pause_discards_queued_slots_together_but_keeps_manual_check(paths, pid):
    slow = DeferredQuote(149)
    with watch_gateway(paths, provider=slow) as client:
        task = create_watch(client, pid)
        tid = task["id"]
        url = api(pid, f"/tasks/{tid}")
        tick(client, pid, task["next_run_at"])
        try:
            assert slow.pending.wait(5)
            tick(client, pid, client.get(url).json()["task"]["next_run_at"])
            queued = client.get(url).json()["task"]["last_run"]
            manual = client.post(url + "/run").json()["run"]
            paused = client.patch(url, json={"paused": True}).json()["task"]
            assert {(r["id"], r["status"]) for r in paused["runs"]} == {
                (queued["id"], "cancelled"),
                (manual["id"], "running"),
            }
        finally:
            slow.release.set()
        assert wait_for_run(client, pid, manual)["summary"] == "Baseline: NVDA: 149 USD"
        assert len(client.get(url).json()["task"]["runs"]) == 1


@pytest.mark.parametrize("schedule", [ONCE, HOURLY])
def test_stop_consumes_a_reserved_slot_even_across_restart(paths, pid, schedule):
    with watch_gateway(paths) as client:
        task = create_watch(client, pid, schedule)
        slot = task["next_run_at"]
        url = api(pid, f"/tasks/{task['id']}")
        with block_watch_writes(paths, pid):
            with pytest.raises(sqlite3.Error, match="temporary failure"):
                tick(client, pid, slot)
            run = client.get(url).json()["task"]["last_run"]
            stop = api(pid, f"/runs/{run['id']}/stop")
            with pytest.raises(sqlite3.Error, match="temporary failure"):
                client.post(stop)
            assert client.get(url).json()["task"]["last_run"] == run
        assert client.post(stop).json()["ok"]
        stopped = client.get(url).json()["task"]
        assert stopped["last_run"]["status"] == "cancelled"
        if schedule == ONCE:
            assert stopped["next_run_at"] is None and stopped["schedule"]["kind"] == "manual"
            assert not client.app.state.profiles.activity.holds()
        else:
            assert stopped["next_run_at"] > slot
    with watch_gateway(paths, [quote(149)]) as client:
        assert tick(client, pid, slot) == []
        assert client.get(url).json()["task"]["last_run"] == stopped["last_run"]


@pytest.mark.parametrize(
    "failure,replace", [("/runs/%", False), ("/tasks/%", False), ("/tasks/%", True)]
)
def test_failed_launch_leaves_one_off_armed_until_replaced(paths, pid, failure, replace):
    with watch_gateway(paths) as client:
        watch = create_watch(client, pid, ONCE)
        tid = watch["id"]
        with (
            block_watch_writes(paths, pid, failure),
            pytest.raises(sqlite3.Error, match="temporary"),
        ):
            tick(client, pid, ONCE["at"])
        url = api(pid, f"/tasks/{tid}")
        assert client.get(url).json()["task"]["next_run_at"] == ONCE["at"]
        if replace:
            assert client.patch(url, json={"schedule": {"kind": "manual"}}).is_success
    with watch_gateway(paths, [quote(149)]) as client:
        if replace:
            assert tick(client, pid, ONCE["at"]) == []
            previous = client.get(url).json()["task"]["last_run"]
            assert wait_for_run(client, pid, previous)["status"] == "cancelled"
            return
        assert tick(client, pid, ONCE["at"]) == [tid]
        task = client.get(api(pid, f"/tasks/{tid}")).json()["task"]
        assert wait_for_run(client, pid, task["last_run"])["summary"] == "Baseline: NVDA: 149 USD"
        assert len(task["runs"]) == 1


def test_owner_resumes_a_consumed_one_off_before_the_first_http_request(paths, pid):
    with watch_gateway(paths, [quote(155)]) as client:
        tid = create_watch(client, pid, ONCE)["id"]
        run = scheduled_check(client, pid, tid)
    # The slot is disarmed but the Gateway exited with only the reservation persisted.
    reservation = {k: run[k] for k in ("id", "task_id", "started_at", "trigger")}
    reservation.update(status="running", scheduled_for=ONCE["at"])
    store = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "tasks.db"))
    asyncio.run(store.write(f"/runs/{run['id']}.json", json.dumps(reservation)))
    slow = DeferredQuote(149)
    with watch_gateway(paths, provider=slow) as client:
        try:
            assert slow.pending.wait(5)
        finally:
            slow.release.set()
        result = wait_for_run(client, pid, reservation)
        assert result["summary"] == "Baseline: NVDA: 149 USD"
        assert tick(client, pid, ONCE["at"]) == []


def test_unreadable_history_does_not_accumulate_scheduled_failures(paths, pid):
    with watch_gateway(paths, [quote(155)]) as client:
        tid = create_watch(client, pid)["id"]
        run = check_now(client, pid, tid)
    store = SqliteKnowledgeStore(str(paths.profile_dir(pid) / "tasks.db"))
    key = f"/runs/{run['id']}.json"
    original = asyncio.run(store.read(key))
    asyncio.run(store.write(key, "{"))
    with watch_gateway(paths, *([[quote(149)]] * 3)) as client:
        for _ in range(3):
            failure = scheduled_check(client, pid, tid)
            assert failure["status"] == "failed" and "history" in failure["error"]
        task = client.get(api(pid, f"/tasks/{tid}")).json()["task"]
        assert [r["id"] for r in task["runs"]] == [failure["id"]]
    asyncio.run(store.write(key, original))
    with watch_gateway(paths, [quote(149)]) as client:
        assert scheduled_check(client, pid, tid)["watch_triggered"]
        assert len(client.get(api(pid, f"/tasks/{tid}")).json()["task"]["runs"]) == 2


def test_disabled_host_keeps_the_slot_dormant_and_allows_manual_checks(paths, pid):
    with watch_gateway(paths) as client:
        watch = create_watch(client, pid, ONCE)
        tid = watch["id"]
        url = api(pid, f"/tasks/{tid}")
        assert any(h["kind"] == "scheduled" for h in client.app.state.profiles.activity.holds())
    with watch_gateway(paths, [quote(155)], local_timed_tasks=False) as client:
        manager = client.app.state.profiles
        assert not task_service(client, pid).scheduler_running
        task = client.get(url).json()["task"]
        assert not task["next_run_at"] and "disabled" in task["schedule_desc"]
        assert not any(h["kind"] == "scheduled" for h in manager.activity.holds())
        draft = {"price_watch": PRICE_RULE, "schedule": HOURLY}
        assert client.post(api(pid, "/tasks"), json=draft).status_code == 422
        assert client.patch(url, json={"schedule": HOURLY}).status_code == 422
        assert check_now(client, pid, tid)["summary"] == "Baseline: NVDA: 155 USD"
    with watch_gateway(paths, [quote(149)]) as client:
        assert client.get(url).json()["task"]["next_run_at"] == ONCE["at"]
        assert scheduled_check(client, pid, tid)["watch_triggered"]
        activity = client.app.state.profiles.activity
        wait_for(lambda: not activity.busy)
        assert not any(h["kind"] == "scheduled" for h in activity.holds())


def test_display_refresh_does_not_consume_a_crossing_and_manual_overlap_alerts_once(paths, pid):
    slow = DeferredQuote(149)
    live = WatchEvents()
    prices = iter([155, 149, slow, 148])

    async def quotes(**args):
        price = next(prices)
        if price is slow:
            return await slow(**args)
        return {"title": "Markets", "quotes": [quote(price)]}

    with watch_gateway(paths, provider=quotes, stream_observers=[live.observe]) as client:
        task = create_watch(client, pid)
        tid = task["id"]
        url = api(pid, f"/tasks/{tid}")
        check_now(client, pid, tid)
        target = {"path": PRICE_PATH, "source_id": "root"}
        refresh = client.post(api(pid, "/card-sources/refresh"), json=target).json()
        assert refresh["status"] == "updated"
        assert tick(client, pid, task["next_run_at"]) == [tid]
        try:
            assert slow.pending.wait(5)
            manual = client.post(url + "/run").json()["run"]
        finally:
            slow.release.set()
        assert wait_for_run(client, pid, manual)["summary"] == "NVDA: 148 USD"
        wait_for(lambda: not client.app.state.profiles.activity.busy)
        task = client.get(url).json()["task"]
        assert task["unread"] == 1
        (alert,) = [r for r in task["runs"] if r["watch_triggered"]]
        assert alert["trigger"] == "schedule" and alert["summary"] == "NVDA: 149 USD"
        assert [event.run_id for event in live] == [alert["id"]]


def test_history_keeps_alerts_manual_checks_and_last_good_price_during_outage(paths, pid):
    prices = [155, 154, 149, 148, 147, 151, 152]
    with watch_gateway(paths, *([quote(p)] for p in prices), [], [], []) as client:
        tid = create_watch(client, pid)["id"]
        url = api(pid, f"/tasks/{tid}")
        before = (paths.profile_dir(pid) / "workspace" / PRICE_PATH).read_bytes()
        first = scheduled_check(client, pid, tid)
        manual = check_now(client, pid, tid)
        alert = scheduled_check(client, pid, tid)
        assert alert["watch_triggered"]
        client.post(url + "/seen")
        for price in prices[3:]:
            good = scheduled_check(client, pid, tid)
            assert good["summary"] == f"NVDA: {price} USD"
        for _ in range(3):
            failed = scheduled_check(client, pid, tid)
            assert failed["status"] == "failed" and failed["error"]
        runs = client.get(url).json()["task"]["runs"]
        assert [r["id"] for r in runs] == [failed["id"], good["id"], alert["id"], manual["id"]]
        assert client.get(api(pid, f"/runs/{first['id']}")).status_code == 404
        assert (paths.profile_dir(pid) / "workspace" / PRICE_PATH).read_bytes() == before
    with watch_gateway(paths, [quote(149)], [quote(148)]) as client:
        assert scheduled_check(client, pid, tid)["watch_triggered"]
        assert not scheduled_check(client, pid, tid)["watch_triggered"]
        task = client.get(url).json()["task"]
        assert task["unread"] == 1
        assert [r["summary"] for r in task["runs"]] == [
            "NVDA: 148 USD",
            "NVDA: 149 USD",
            "NVDA: 149 USD",
            "NVDA: 154 USD",
        ]
        assert [r["seen"] for r in task["runs"] if r["watch_triggered"]] == [False, True]
