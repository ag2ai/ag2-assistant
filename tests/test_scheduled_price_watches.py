"""Price Watch schedules on the Profile Gateway's own scheduler and persistent stores."""

from datetime import datetime

import pytest

from assistant.profiles import ProfileRegistry
from tests.support.apps import api
from tests.support.cards import (
    PRICE_PATH,
    DeferredQuote,
    WatchEvents,
    check_now,
    quote,
    upload_board,
    wait_for_run,
    watch_gateway,
)
from tests.support.chat import wait_for
from tests.support.fakes import ScriptedModels

RULE = {
    "path": PRICE_PATH,
    "symbol": "NVDA",
    "comparison": "<",
    "threshold": 150,
    "currency": "USD",
}
ONCE = {"kind": "once", "at": "2099-01-01T10:00:00+00:00"}
HOURLY = {"kind": "cron", "cron": "@hourly"}


@pytest.fixture
def pid(paths):
    return ProfileRegistry(paths).create_profile("Prices", "#109e91").id


def create_watch(client, pid, schedule=HOURLY):
    upload_board(client, pid)
    response = client.post(api(pid, "/tasks"), json={"price_watch": RULE, "schedule": schedule})
    assert response.is_success, response.text
    return response.json()["task"]


def tick(client, pid, slot):
    service = client.app.state.profiles.get(pid).require_tasks()
    return client.portal.call(service._scheduler.tick, datetime.fromisoformat(slot))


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
        assert owner.app.state.profiles.get(pid).require_tasks().scheduler_running
        assert not peer.app.state.profiles.get(pid).require_tasks().scheduler_running
        task = create_watch(owner, pid)
        tid = task["id"]
        url = api(pid, f"/tasks/{tid}")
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


def test_disabled_host_keeps_the_slot_dormant_and_allows_manual_checks(paths, pid):
    with watch_gateway(paths) as client:
        watch = create_watch(client, pid, ONCE)
        tid = watch["id"]
        url = api(pid, f"/tasks/{tid}")
        assert any(h["kind"] == "scheduled" for h in client.app.state.profiles.activity.holds())
    with watch_gateway(paths, [quote(155)], local_timed_tasks=False) as client:
        manager = client.app.state.profiles
        assert not manager.get(pid).require_tasks().scheduler_running
        task = client.get(url).json()["task"]
        assert not task["next_run_at"] and "disabled" in task["schedule_desc"]
        assert not any(h["kind"] == "scheduled" for h in manager.activity.holds())
        draft = {"price_watch": RULE, "schedule": HOURLY}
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
        task = client.get(url).json()["task"]
        assert task["unread"] == 1
        (alert,) = [r for r in task["runs"] if r["watch_triggered"]]
        assert alert["trigger"] == "schedule" and alert["summary"] == "NVDA: 149 USD"
        wait_for(lambda: not client.app.state.profiles.activity.busy)
        assert [event.run_id for event in live] == [alert["id"]]


def scheduled_check(client, pid, tid):
    url = api(pid, f"/tasks/{tid}")
    slot = client.get(url).json()["task"]["next_run_at"]
    assert tick(client, pid, slot) == [tid]
    return wait_for_run(client, pid, client.get(url).json()["task"]["last_run"])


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
