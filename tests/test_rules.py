import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import test_routing
from ya_mail import accounts, folders, routing, server

quote = test_routing.quote
disk = test_routing.disk


def settings(calendar=True, **changes):
    values = {
        "name": "Orders",
        "folder": "INBOX",
        "runner": "n8n",
        "interval_minutes": 15,
        "phrases": ["расчет цены"],
        "subject": "каталог",
        "disk_owner_uid": "42",
        "disk_folder": "/В работу",
        "include_existing": True,
    }
    if calendar:
        values["calendar"] = {
            "account": "calendar@example.org",
            "calendar_id": "work",
            "deadline_rule": "Только точные даты, по Москве, на полчаса",
        }
    return server.rules.Settings(**(values | changes))


def active(account, rule_id, enabled=True, consent=True):
    answer = SimpleNamespace(action="accept", data=SimpleNamespace(activate=consent))
    ctx = SimpleNamespace(elicit=AsyncMock(return_value=answer))
    return asyncio.run(server.set_routing_rule_active(account, rule_id, enabled, ctx))


def test_rule_preview_does_not_save_and_owner_controls_activation(env, quote, disk):
    account, box = env
    _, files = disk
    plan = settings()
    preview = server.preview_routing_rule(account.email, plan)
    assert preview["items"][0]["matched"] and not files
    with accounts.database() as db:
        assert not db.execute("SELECT count(*) FROM routed_messages").fetchone()[0]
        assert not db.execute("SELECT count(*) FROM feeds").fetchone()[0]
    assert not server.routing_rule_status(account.email)["rules"]
    item = server.save_routing_rule(account.email, plan)
    rule_id = item["rule_id"]
    assert not item["active"] and item["settings"]["interval_minutes"] == 15
    with pytest.raises(accounts.Problem):
        active(account.email, rule_id, consent=False)
    with pytest.raises(accounts.Problem):
        server.run_routing_rule(account.email, rule_id)
    assert not files
    active(account.email, rule_id)
    page = server.run_routing_rule(account.email, rule_id)
    assert page["items"][0]["state"] == "needs_deadline" and len(files) == 2
    receipt = page["receipt"]
    with pytest.raises(accounts.Problem):
        server.acknowledge_batch(account.email, page["feed"], receipt)
    with pytest.raises(accounts.Problem):
        server.acknowledge_routing_rule(account.email, rule_id, receipt)
    active(account.email, rule_id, False)
    with pytest.raises(accounts.Problem):
        server.run_routing_rule(account.email, rule_id, receipt=receipt)
    with pytest.raises(accounts.Problem):
        server.acknowledge_routing_rule(account.email, rule_id, receipt)
    state = server.routing_rule_status(account.email, rule_id)["rules"][0]
    assert not state["active"] and state["pending_uids"] == [1]
    assert state["last_checked"] and not state["last_success"]
    active(account.email, rule_id)
    box.add(subject="outside the first page")
    decision = server.rules.Decision(
        uid=1, start="2030-05-02T10:00:00+03:00", end="2030-05-02T10:30:00+03:00"
    )
    with pytest.raises(accounts.Problem):
        server.run_routing_rule(account.email, rule_id, decisions=[decision])
    result = server.run_routing_rule(
        account.email, rule_id, receipt=receipt, decisions=[decision]
    )
    request = result["items"][0]["calendar_request"]
    assert (
        request["calendar_id"] == "work" and request["event"]["start"] == decision.start
    )
    retry = server.run_routing_rule(account.email, rule_id)
    assert retry["items"][0]["calendar_request"] == request
    for changed in (
        decision.model_copy(update={"end": "2030-05-02T11:00:00+03:00"}),
        server.rules.Decision(uid=1, skip_calendar=True),
    ):
        with pytest.raises(accounts.Problem, match="календар"):
            server.run_routing_rule(
                account.email, rule_id, receipt=receipt, decisions=[changed]
            )
    assert (
        server.run_routing_rule(account.email, rule_id)["items"][0]["calendar_request"]
        == request
    )
    assert len(files) == 2 and retry["has_more"]
    with pytest.raises(accounts.Problem):
        server.acknowledge_routing_rule(
            account.email, rule_id, receipt, calendar_saved=["wrong"]
        )
    assert server.acknowledge_routing_rule(
        account.email, rule_id, receipt, calendar_saved=[request["request_id"]]
    )["advanced"]
    assert not server.acknowledge_routing_rule(account.email, rule_id, receipt)[
        "advanced"
    ]
    state = server.routing_rule_status(account.email, rule_id)["rules"][0]
    assert state["last_success"] and not state["pending_uids"]
    next_page = server.run_routing_rule(account.email, rule_id)
    assert [i["state"] for i in next_page["items"]] == ["filtered"]


def test_owner_calendar_skip_cannot_be_overridden_on_retry(env, quote, disk):
    account, _ = env
    rule_id = server.save_routing_rule(account.email, settings())["rule_id"]
    active(account.email, rule_id)
    receipt = server.run_routing_rule(account.email, rule_id)["receipt"]
    skip = server.rules.Decision(uid=1, skip_calendar=True)
    result = server.run_routing_rule(
        account.email, rule_id, receipt=receipt, decisions=[skip]
    )
    assert result["items"][0]["state"] == "calendar_skipped"
    changed = server.rules.Decision(
        uid=1, start="2030-05-02T10:00:00+03:00", end="2030-05-02T10:30:00+03:00"
    )
    with pytest.raises(accounts.Problem, match="календар"):
        server.run_routing_rule(
            account.email, rule_id, receipt=receipt, decisions=[changed]
        )
    assert server.acknowledge_routing_rule(account.email, rule_id, receipt)["advanced"]


def test_rule_starts_at_activation_pauses_and_masks_closed_folder(env, quote, disk):
    account, box = env
    _, files = disk
    config = settings(False, include_existing=False)
    rule_id = server.save_routing_rule(account.email, config)["rule_id"]
    active(account.email, rule_id)
    box.data["INBOX"][2] = box.data["INBOX"][1]
    page = server.run_routing_rule(account.email, rule_id)
    assert [i["ref"]["uid"] for i in page["items"]] == [2]
    assert page["items"][0]["state"] == "done" and len(files) == 2
    folders.update(account.email, "INBOX", "/", "blocked", None)
    assert not server.routing_rule_status(account.email)["rules"]
    with pytest.raises(accounts.Problem):
        server.acknowledge_routing_rule(account.email, rule_id, page["receipt"])
    with pytest.raises(accounts.Problem):
        server.run_routing_rule(account.email, rule_id)
    assert not active(account.email, rule_id, False)["active"]


def test_failed_upload_stays_pending_and_can_resume(env, quote, disk):
    account, _ = env
    owner, files = disk
    rule_id = server.save_routing_rule(account.email, settings(False))["rule_id"]
    active(account.email, rule_id)
    owner.uid = "changed"
    first = server.run_routing_rule(account.email, rule_id)
    assert not files and first["items"][0]["state"] == "failed"
    with pytest.raises(accounts.Problem):
        server.acknowledge_routing_rule(account.email, rule_id, first["receipt"])
    owner.uid = "42"
    after = server.run_routing_rule(account.email, rule_id)
    assert after["receipt"] == first["receipt"] and len(files) == 2
    assert server.acknowledge_routing_rule(account.email, rule_id, first["receipt"])[
        "advanced"
    ]


def test_pausing_mid_batch_stops_remaining_transfers(env, quote, disk, monkeypatch):
    account, _ = env
    _, files = disk
    rule_id = server.save_routing_rule(account.email, settings(False))["rule_id"]
    active(account.email, rule_id)
    upload = routing.Disk.upload

    def pause_after_one(self, path, data):
        result = upload(self, path, data)
        active(account.email, rule_id, False)
        return result

    monkeypatch.setattr(routing.Disk, "upload", pause_after_one)
    with pytest.raises(accounts.Problem):
        server.run_routing_rule(account.email, rule_id)
    assert len(files) == 1
    monkeypatch.setattr(routing.Disk, "upload", upload)
    active(account.email, rule_id)
    assert (
        server.run_routing_rule(account.email, rule_id)["items"][0]["state"] == "done"
    )
    assert len(files) == 2


def test_offline_status_keeps_last_success_but_hides_mailbox_data(
    env, quote, disk, monkeypatch
):
    account, _ = env
    config = settings(False, include_existing=False)
    rule_id = server.save_routing_rule(account.email, config)["rule_id"]
    active(account.email, rule_id)
    assert not server.run_routing_rule(account.email, rule_id)["receipt"]
    last = server.routing_rule_status(account.email)["rules"][0]["last_success"]

    def unavailable(*args, **kw):
        raise accounts.Problem("unavailable")

    monkeypatch.setattr(server, "mailbox", unavailable)
    with pytest.raises(accounts.Problem):
        server.run_routing_rule(account.email, rule_id)
    result = server.routing_rule_status(account.email, rule_id)
    row = result["rules"][0]
    assert result["offline"] and row["last_error"] and row["last_success"] == last
    assert "settings" not in row and "receipt" not in row
    assert not active(account.email, rule_id, False)["active"]


def test_rule_moved_message_keeps_exact_unfinished_page(env, quote, disk):
    account, box = env
    rule_id = server.save_routing_rule(account.email, settings())["rule_id"]
    active(account.email, rule_id)
    page = server.run_routing_rule(account.email, rule_id)
    box.data["Orders"] = {9: box.data["INBOX"].pop(1)}
    box.data["INBOX"][2] = box.data["Orders"][9]
    retry = server.run_routing_rule(account.email, rule_id)
    assert retry["receipt"] == page["receipt"] and not retry["items"]
    assert retry["missing_uids"] == [1]
    assert not server.acknowledge_routing_rule(account.email, rule_id, page["receipt"])[
        "advanced"
    ]
    assert server.acknowledge_routing_rule(
        account.email, rule_id, page["receipt"], skip_missing_uids=[1]
    )["advanced"]
    new = server.run_routing_rule(account.email, rule_id)
    uid = new["items"][0]["ref"]["uid"]
    assert uid == 2
    decision = server.rules.Decision(uid=uid, skip_calendar=True)
    with pytest.raises(accounts.Problem):
        server.run_routing_rule(
            account.email, rule_id, receipt=page["receipt"], decisions=[decision]
        )
    resume = server.run_routing_rule(
        account.email, rule_id, receipt=new["receipt"], decisions=[decision]
    )
    assert resume["items"][0]["state"] == "calendar_skipped"
    assert server.acknowledge_routing_rule(account.email, rule_id, new["receipt"])[
        "advanced"
    ]
