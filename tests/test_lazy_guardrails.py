import asyncio
import json
from contextlib import nullcontext

import pytest
import test_lazy
from ya_mail import lazy_codex as codex
from ya_mail import lazy_mail as lm
from ya_mail import lazy_store as store
from ya_mail import lazy_worker as worker

inbox = test_lazy.inbox


async def advertising(items):
    return {
        "decisions": [
            {"id": sample.id, "kind": "advertisement", "reason": "Sale"}
            for sample in items
        ]
    }


@pytest.mark.parametrize(
    "change", ["flag", "answer", "sent", "blocked", "late_flag", "late_sent"]
)
def test_protected_while_building_batch_never_reaches_model(inbox, monkeypatch, change):
    from ya_mail import folders

    acc, box, rules = inbox
    box.message(1, body="Sensitive")
    box.message(2)
    fetch = box.fetch
    checks = 0

    def change_before_batch_ready(ids, items):
        nonlocal checks
        if change.startswith("late_"):
            if lm.HEADERS not in items or 2 not in ids:
                return fetch(ids, items)
            checks += 1
            trigger = checks == 2
        else:
            trigger = "BODY.PEEK[]" in items and 2 in ids
        if trigger:
            if change in ("sent", "late_sent"):
                box.message(
                    20,
                    folder="Sent",
                    sender=acc.email,
                    to="other@example.org",
                    refs="<INBOX-1@fixture.org>",
                )
            elif change == "blocked":
                with store.policy_lock():
                    folders.update(acc.email, "INBOX", "/", "blocked", None)
            else:
                box.flags[1] = {rb"\Answered" if change == "answer" else rb"\Flagged"}
        return fetch(ids, items)

    monkeypatch.setattr(box, "fetch", change_before_batch_ready)
    classified = []

    async def classify(items):
        classified.extend(i.mid for i in items)
        return await advertising(items)

    asyncio.run(worker.run({acc.email: rules}, classify, width=lambda: 1))
    assert classified == ([] if change == "blocked" else ["<INBOX-2@fixture.org>"])
    assert not box.moves
    if change != "blocked":
        assert worker.digest(acc.email)["counts"] == {"keep": 1, "awaiting_trash": 1}


@pytest.mark.parametrize("mode", ["read", "send"])
def test_permission_revoked_before_uidplus_copy(inbox, monkeypatch, mode):
    from ya_mail import accounts

    acc, box, rules = inbox
    box.message(1, subject="Invoice")
    reserve = store.reserve_move

    def revoke(*args):
        reserve(*args)
        accounts.save(accounts.Account(acc.email, mode, "local-test"))

    monkeypatch.setattr(store, "reserve_move", revoke)
    monkeypatch.setattr(box, "has_capability", lambda name: name == "UIDPLUS")
    monkeypatch.setattr(
        box,
        "copy",
        lambda *_: pytest.fail("Copied after permission revoked"),
        raising=False,
    )
    with pytest.raises(accounts.Problem):
        asyncio.run(worker.run({acc.email: rules}, advertising))
    assert worker.digest(acc.email)["counts"] == {}


@pytest.mark.parametrize("role_count", [0, 2])
def test_unverified_sent_keeps_mail_private(inbox, monkeypatch, role_count):
    acc, box, rules = inbox
    box.message(1)
    box.data["OtherSent"] = {}
    box.message(20, folder="OtherSent", sender=acc.email, to="shop@example.org")
    listed = box.list_folders()
    monkeypatch.setattr(
        box,
        "list_folders",
        lambda: [
            (
                ((rb"\Sent",) if role_count else ())
                if name in {"Sent", "OtherSent"}
                else roles,
                delim,
                name,
            )
            for roles, delim, name in listed
        ],
    )
    asyncio.run(worker.run({acc.email: rules}, advertising))
    assert not box.seen_bodies
    assert not box.moves


def test_repeated_thread_headers_cannot_hide_reply(inbox):
    acc, box, rules = inbox
    box.message(1)
    box.message(
        20,
        folder="Sent",
        sender=acc.email,
        to="other@example.org",
        refs="<other@example.org>",
    )
    box.data["Sent"][20] = box.data["Sent"][20].replace(
        b"References: <other@example.org>",
        b"References: <other@example.org>\r\nReferences: <INBOX-1@fixture.org>",
    )
    asyncio.run(worker.run({acc.email: rules}, advertising))
    assert not box.seen_bodies and not box.moves


@pytest.mark.parametrize("case", ["late", "duplicate", "incomplete_html"])
def test_incomplete_or_hidden_invoice_goes_to_review(inbox, case):
    acc, box, rules = inbox
    box.message(1)
    if case == "late":
        box.message(1, subject="Special offer " * 32 + "Your invoice dated 2016")
    elif case == "duplicate":
        box.data["INBOX"][1] = box.data["INBOX"][1].replace(
            b"Subject: Offers", b"Subject: Offers\r\nSubject: Invoice"
        )
    else:
        box.message(1, body="Sale<head><title>Sale</title><body>Invoice #1000</body>")
        box.data["INBOX"][1] = box.data["INBOX"][1].replace(
            b"Content-Type: text/plain", b"Content-Type: text/html"
        )
    asyncio.run(worker.run({acc.email: rules}, advertising))
    assert box.moves == [("INBOX", 1, lm.REVIEW)]


@pytest.mark.parametrize("when", ["copy", "flag", "deleted", "uninterrupted"])
def test_uidplus_stops_before_next_write(inbox, monkeypatch, when):
    acc, box, rules = inbox
    box.message(1, subject="Invoice")
    allowed = True
    writes = []
    add = box.add_flags

    def copy(ids, dest):
        nonlocal allowed
        writes.append("copy")
        box.data[dest][1] = box.data["INBOX"][1]
        if when == "copy":
            allowed = False
        if when == "flag":
            box.flags[1] = {rb"\Flagged"}

    def mark(ids, flags, silent=False):
        nonlocal allowed
        writes.append("deleted")
        add(ids, flags, silent)
        if when == "deleted":
            allowed = False

    def expunge(ids):
        writes.append("expunge")
        del box.data["INBOX"][1]

    monkeypatch.setattr(box, "has_capability", lambda name: name == "UIDPLUS")
    monkeypatch.setattr(box, "copy", copy, raising=False)
    monkeypatch.setattr(box, "add_flags", mark)
    monkeypatch.setattr(box, "uid_expunge", expunge, raising=False)
    if when == "uninterrupted":
        asyncio.run(worker.run({acc.email: rules}, advertising))
        assert writes == ["copy", "deleted", "expunge"]
        assert 1 not in box.data["INBOX"] and 1 in box.data[lm.REVIEW]
        assert worker.digest(acc.email)["counts"] == {"review": 1}
        return
    with pytest.raises(worker.Problem):
        asyncio.run(worker.run({acc.email: rules}, advertising, guard=lambda: allowed))
    assert writes == (["copy", "deleted"] if when == "deleted" else ["copy"])
    assert 1 in box.data["INBOX"]
    assert rb"\Deleted" not in box.flags.get(1, set())
    worker.reconcile(acc.email)
    assert worker.digest(acc.email)["counts"] == {"uncertain": 1}


def test_pause_after_reservation_clears_unissued_move_from_digest(inbox, monkeypatch):
    acc, box, rules = inbox
    box.message(1, subject="Invoice")
    reserve = store.reserve_move
    allowed = True

    def pause(*args):
        nonlocal allowed
        reserve(*args)
        allowed = False

    monkeypatch.setattr(store, "reserve_move", pause)
    result = asyncio.run(
        worker.run({acc.email: rules}, advertising, guard=lambda: allowed)
    )
    assert not box.moves
    assert worker.digest(acc.email, result["run"])["counts"] == {}
    monkeypatch.setattr(store, "reserve_move", reserve)
    asyncio.run(worker.run({acc.email: rules}, advertising))
    assert box.moves == [("INBOX", 1, lm.REVIEW)]
    assert worker.digest(acc.email, result["run"])["attention"] == []


@pytest.mark.parametrize(
    "short_used,week_used", [(96, 32), (60, 33), (60, 100), (100, 32)]
)
def test_reached_quota_stays_closed_until_new_window(short_used, week_used):
    now = 1800000000
    short = {"windowDurationMins": 300, "usedPercent": 60, "resetsAt": now + 1800}
    week = {"windowDurationMins": 10080, "usedPercent": 32, "resetsAt": now + 86400}
    data = {"accountId": "owner", "rateLimits": {"primary": short, "secondary": week}}
    stale = json.loads(json.dumps(data))
    assert codex.capacity(data, 1, now) == 3
    short["usedPercent"], week["usedPercent"] = short_used, week_used
    if short_used == 100:
        data["ordinaryUsageAllowed"] = False
    assert codex.capacity(data, 1, now + 60) == 0
    assert codex.capacity(stale, 1, now + 120) == 0
    assert codex.capacity(dict(stale, accountId="another"), 1, now + 120) == 3
    stale["rateLimits"]["primary"]["resetsAt"] += 18000
    assert codex.capacity(stale, 1, now + 18000) == 3


def test_watch_reconnects_when_socket_closed_between_polls(inbox, monkeypatch):
    from websockets.exceptions import WebSocketException

    acc, _, rules = inbox
    rules.anchor = "anchor"
    store.save(acc.email, rules)
    attempts = []

    class ClosedSocket:
        async def send(self, message):
            raise WebSocketException()

    async def open_proxy(proxy):
        attempts.append(proxy)
        if len(attempts) == 2:
            rules.anchor = ""
            store.save(acc.email, rules)
        proxy.ws = ClosedSocket()
        return proxy

    async def noop(*args):
        pass

    monkeypatch.setattr(codex.Proxy, "__aenter__", open_proxy)
    monkeypatch.setattr(codex.Proxy, "__aexit__", noop)
    monkeypatch.setattr(asyncio, "sleep", noop)
    asyncio.run(worker.watch())
    assert len(attempts) == 2 and not attempts[1].allowed()


@pytest.mark.parametrize("setup", [False, True])
def test_recheck_after_waiting_for_model_catalog(inbox, monkeypatch, setup):
    from ya_mail import lazy_cli

    acc, box, _ = inbox
    box.message(1)

    async def discover(_):
        box.flags[1] = {rb"\Flagged"}
        return "test-model"

    async def classify(model, items):
        pytest.fail("Starred while discovering the model")

    monkeypatch.setattr(codex, "Proxy", lambda **kwargs: nullcontext(None))
    monkeypatch.setattr(codex, "model_name", discover)
    monkeypatch.setattr(codex, "classify", classify)
    if setup:
        answers = iter(("", "yes", "", "", "", "", "", ""))
        monkeypatch.setattr("builtins.input", lambda _: next(answers))
        monkeypatch.setattr(lazy_cli, "mailbox", worker.mailbox)
        lazy_cli.setup(acc.email)
    else:
        result = asyncio.run(lazy_cli.manual(acc.email, 1, 5000))
        assert worker.digest(acc.email, result["run"])["counts"] == {"keep": 1}
    assert box.seen_bodies == [1] and not box.moves
