import asyncio
import json
import threading
from contextlib import contextmanager, nullcontext
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from conftest import consent
from test_cleanup_memory import message, roles
from test_lazy import Inbox
from ya_mail import (
    accounts,
    knowledge,
    lazy_codex,
    lazy_store,
    lazy_worker,
    mail,
    outbox,
    server,
)


def test_saved_digest_rechecks_canonical_account_and_both_ends_of_moves(
    env, monkeypatch
):
    acc, box = env
    box.data.update({"Private": {}, "Private/Orders": {}})
    monkeypatch.setattr(lazy_worker, "mailbox", server.mailbox)
    run = lazy_store.start_run([acc.email])
    with lazy_store.db() as db:
        for uid, (folder, dest) in enumerate(
            [
                ("Private", None),
                ("Private/Orders", "Archive"),
                ("INBOX", "Private/Orders"),
                ("INBOX", "Archive"),
            ],
            1,
        ):
            db.execute(
                "INSERT INTO lazy_results VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    run,
                    acc.email,
                    folder,
                    50,
                    uid,
                    uid,
                    "review",
                    f"Subject {uid}",
                    f"Note {uid}",
                    dest,
                ),
            )
    assert server.lazy_digest(acc.email, run)["counts"] == {"review": 4}
    asyncio.run(server.set_folder_rule(acc.email, "Private", "blocked", consent()))
    for email in (acc.email, acc.email.upper(), " " + acc.email + " "):
        result = server.lazy_digest(email, run, limit=1)
        assert result["counts"] == {"review": 1}
        assert result["attention"][0]["original_uid"] == 4
        assert result["next_offset"] is None
        assert not server.lazy_digest(email, run, offset=1)["attention"]
    del box.data["Private"]
    with pytest.raises(accounts.Problem):
        server.lazy_digest(acc.email.upper(), run)


@pytest.mark.parametrize("move", [False, True])
def test_imap_evidence_ranks_contacts_but_never_authorizes_sending(env, move):
    acc, box = env
    roles(box)
    peer = "ivan@example.org"
    ref = message(box, acc, "INBOX" if move else "Sent", peer, 1)
    if move:
        asyncio.run(server.move_messages([ref], consent(), folder="Sent"))
    else:
        # Existing installations can already have a sent=1 contact and a saved cursor.
        server.resolve_recipient(acc.email, peer)
    contact = server.resolve_recipient(acc.email, "Ивану")["matches"][0]
    assert contact["address"] == peer and contact["frequency"] == 1
    assert not contact["trusted"]
    reply = message(box, acc, "INBOX", peer, 2, True)
    draft = mail.Ref(**server.prepare_reply(reply, "Ответ")["ref"])
    ctx = consent()
    ctx.elicit.return_value = SimpleNamespace(action="decline", data=None)
    rejected = asyncio.run(server.send_draft(draft, ctx))
    assert (
        rejected["state"] == "stopped"
        and "не запланирована" in rejected["result"]["error"]
    )
    assert server.list_outbox(acc.email) == [rejected]


def test_pre_upgrade_partial_send_is_not_proof_of_trust(env):
    acc, _ = env
    result = (
        '{"message_id":"mid","accepted":["a@example.org"],"refused":["b@example.org"]}'
    )
    with accounts.database() as db:
        db.execute(
            "INSERT INTO sends VALUES (?,?,?,?,?)",
            (acc.email, "old", "test", "mid", result),
        )
        assert not knowledge.smtp_accepted(db, acc.email)


def test_only_smtp_acceptance_in_this_account_suppresses_verification(env, monkeypatch):
    acc, box = env
    roles(box)
    accepted, rejected = "yes@example.org", "no@example.org"
    refused = {rejected: (550, b"refused")}
    smtp = SimpleNamespace(send_message=lambda *a, **kw: refused)
    monkeypatch.setattr(outbox, "outgoing", lambda a: nullcontext(smtp))
    letter = outbox.Letter(to=[accepted, rejected], text="test", subject="test")
    msg = outbox.build(box, acc, letter)
    result = outbox.submit_digest(acc, uuid4(), "fixture", msg)
    assert result["accepted"] == [accepted]
    assert knowledge.guard(box, acc, msg) == [f"Новый адрес: {rejected}"]
    for peer in (accepted, rejected):
        message(box, acc, "Sent", peer, 1)
        assert server.resolve_recipient(acc.email, peer)["matches"][0]["trusted"] == (
            peer == accepted
        )
    other = accounts.Account("other@example.org", "send", "fixture")
    accounts.save(other)
    assert len(knowledge.guard(box, other, msg)) == 2
    server.mail_learning(acc.email, "off")
    assert len(knowledge.guard(box, acc, msg)) == 2
    server.mail_learning(acc.email, "contacts")
    server.forget_mail_memory(acc.email, contact_address=accepted)
    assert len(knowledge.guard(box, acc, msg)) == 2


def test_forget_removes_old_correspondent_revisions_from_both_exports(env):
    acc, box = env
    old, new = "previous@example.org", "current@example.org"
    first = message(box, acc, "INBOX", old, 1, True)
    second = message(box, acc, "INBOX", new, 2, True)
    saved = server.save_mail_fact(
        first, "context", "Old fact", old, date.today(), "Бумага"
    )
    server.save_mail_fact(
        second, "context", "Latest", new, date.today(), "200", saved["id"]
    )
    paths = server.export_mail_memory(acc.email)
    files = [Path(paths[k]) for k in ("markdown", "jsonl")]
    assert all(old in path.read_text("utf-8") for path in files)
    server.forget_mail_memory(acc.email, contact_address=old)
    assert not server.recall_mail_memory(acc.email, old)["items"]
    assert server.recall_mail_memory(acc.email, new)["items"][0]["history"] == []
    for path in files:
        content = path.read_text("utf-8")
        assert new in content
        assert all(secret not in content for secret in (old, "Old fact", "Бумага"))


def mailboxes(acc, monkeypatch, size):
    second = accounts.Account("other@example.org", "organize", "fixture")
    accounts.save(second)
    boxes, policies = {}, {}
    for account in (acc, second):
        email = account.email
        box = boxes[email] = Inbox()
        for uid in range(1, size + 1):
            box.message(uid, subject=email, body=email, to=email)
        rules = policies[email] = lazy_store.Rules(
            sent=True, approved=["shop@example.org"]
        )
        lazy_store.save(email, rules)
    lock = threading.Lock()

    @contextmanager
    def connection(account):
        with lock:
            yield boxes[account.email]

    monkeypatch.setattr(lazy_worker, "mailbox", connection)
    return policies


def proposals(items):
    records = json.loads(lazy_codex.prompt(items).splitlines()[-1])
    return {
        "decisions": [
            {"id": r["id"], "kind": "advertisement", "reason": records[-1]["body"]}
            for r in reversed(records)
        ]
    }


@pytest.mark.parametrize("width", [1, 3])
def test_classifier_never_combines_mailboxes(env, monkeypatch, width):
    policies = mailboxes(env[0], monkeypatch, 5)
    requests = []

    async def classify(items):
        requests.append({item.subject for item in items})
        return proposals(items)

    result = asyncio.run(lazy_worker.run(policies, classify, width=lambda: width))
    assert requests and all(len(request) == 1 for request in requests)
    for account in policies:
        digest = server.lazy_digest(account, result["run"])
        assert digest["counts"] == {"awaiting_trash": 5}
        assert all(row["reason"] == account for row in digest["attention"])


def test_classifier_rejects_stale_decisions_from_another_mailbox(env, monkeypatch):
    policies = mailboxes(env[0], monkeypatch, 1)
    response = None

    async def replay(items):
        nonlocal response
        if response is None:
            response = proposals(items)
        return response

    for email, rules in policies.items():
        asyncio.run(lazy_worker.run({email: rules}, replay))
    assert server.lazy_digest(env[0].email)["counts"] == {"awaiting_trash": 1}
    other = server.lazy_digest("other@example.org")
    assert "awaiting_trash" not in other["counts"]
    assert env[0].email not in json.dumps(other)


def test_classifier_discards_result_when_rules_change(env, monkeypatch):
    acc = env[0]
    policies = mailboxes(acc, monkeypatch, 1)

    async def revoke(items):
        lazy_store.save(acc.email, lazy_store.Rules(sent=False))
        return proposals(items)

    result = asyncio.run(lazy_worker.run({acc.email: policies[acc.email]}, revoke))
    assert "Правила изменились" in result["reason"]
    assert server.lazy_digest(acc.email)["counts"] == {}
