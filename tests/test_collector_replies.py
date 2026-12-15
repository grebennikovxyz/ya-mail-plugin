import asyncio
import time
from contextlib import contextmanager, nullcontext
from email import policy
from email.message import EmailMessage
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from conftest import Box, consent
from test_delivery import record
from ya_mail import accounts, delivery, mail, outbox, server

SOURCE = "shop@example.org"
SENDER = "sales@example.org"
TEMPLATE = "Здравствуйте!\n\n{text}\n\nОтдел заказов"


@pytest.fixture
def hub(env, monkeypatch):
    acc, box = env
    box.data["Shop"] = {}
    boxes = {acc.email: box, SENDER: Box(), SOURCE: Box()}
    for email in [SOURCE, SENDER]:
        accounts.save(accounts.Account(email, "send", "fixture"))
    monkeypatch.setattr(server, "mailbox", lambda a: nullcontext(boxes[a.email]))
    original = EmailMessage(policy=policy.SMTP)
    original["From"] = "customer@example.org"
    original["Reply-To"] = "payments@example.org"
    original["To"] = SOURCE
    original["Cc"] = "copy@example.org, foreign@gmail.com"
    original["Subject"] = "Orders"
    original["Message-ID"] = "<order@example.org>"
    original.set_content("Hello")
    box.data["Shop"][1] = original.as_bytes()
    ref = mail.Ref(account=acc.email, folder="Shop", validity=box.validity, uid=1)
    return ref, boxes


def configure(ref, sender=SENDER):
    return server.set_collector(
        ref.account, ref.folder, SOURCE, sender, TEMPLATE, "Ответить на русском"
    )


def draft(ref):
    return mail.Ref(**server.prepare_reply(ref, "ответ")["ref"])


def queue(draft_ref):
    return asyncio.run(server.send_draft(draft_ref, consent()))["job_id"]


def run(job):
    with accounts.database() as db:
        db.execute("UPDATE delivery_jobs SET due=0 WHERE id=?", (job,))
    delivery.dispatch(record(job), time.time())
    return record(job)["state"]


def test_read_only_and_generic_bypass(hub):
    ref, boxes = hub
    configure(ref, None)
    letter = outbox.Letter(reply_to_message=ref, subject="reply", text="body")
    for action in (
        lambda: server.prepare_reply(ref, "ответ"),
        lambda: server.prepare_reply(ref, "ответ", SENDER),
        lambda: server.create_draft(ref.account, letter),
        lambda: asyncio.run(server.send_email(ref.account, uuid4(), letter, consent())),
    ):
        with pytest.raises(accounts.Problem):
            action()
    assert not any(b.data["Drafts"] for b in boxes.values())


def test_template_selected_sender_and_smtp(hub, monkeypatch):
    ref, boxes = hub
    configure(ref)
    boxes[ref.account].data["Other"] = {}
    server.set_collector(ref.account, "Other", "foreign@gmail.com")
    # This is another assigned source. Remove it from the original for an unambiguous reply.
    raw = boxes[ref.account].data["Shop"][1]
    boxes[ref.account].data["Shop"][1] = raw.replace(b", foreign@gmail.com", b"")
    with pytest.raises(accounts.Problem):
        server.prepare_reply(ref, "ответ", ref.account)
    saved = server.prepare_reply(ref, "{text}", reply_all=True)
    assert saved["from"] == SENDER and saved["to"] == ["payments@example.org"]
    assert saved["cc"] == ["copy@example.org"] and saved["subject"] == "Re: Orders"
    assert saved["text"] == TEMPLATE
    assert saved["collector"]["source"] == SOURCE
    assert saved["collector"]["rules"] == "Ответить на русском"
    assert not boxes[ref.account].data["Drafts"]
    message = mail.PARSER.parsebytes(boxes[SENDER].data["Drafts"][saved["ref"]["uid"]])
    assert message["In-Reply-To"] == "<order@example.org>"
    assert message.get_content().splitlines() == TEMPLATE.splitlines()
    assert "collector" not in str(message).lower()
    smtp = MagicMock()
    smtp.send_message.return_value = {}
    opened = []

    def outgoing(account):
        opened.append(account.email)
        return nullcontext(smtp)

    monkeypatch.setattr(outbox, "outgoing", outgoing)
    start = time.time()
    job = queue(mail.Ref(**saved["ref"]))
    assert record(job)["due"] >= start + 30
    assert not opened
    assert run(job) == "finished"
    assert opened == [SENDER]
    assert smtp.send_message.call_args.kwargs["from_addr"] == SENDER


@pytest.mark.parametrize(
    "recipient",
    [
        "undisclosed-recipients:;",
        "somebody@example.org",
        SOURCE + ", foreign@gmail.com",
    ],
)
def test_wrong_or_hidden_delivery(hub, recipient):
    ref, boxes = hub
    configure(ref)
    boxes[ref.account].data["Other"] = {}
    server.set_collector(ref.account, "Other", "foreign@gmail.com")
    raw = boxes[ref.account].data["Shop"][1].replace(b", foreign@gmail.com", b"")
    boxes[ref.account].data["Shop"][1] = raw.replace(
        SOURCE.encode(), recipient.encode()
    )
    with pytest.raises(accounts.Problem, match="свер"):
        server.prepare_reply(ref, "ответ")


def test_reply_all_excludes_imported_addresses_even_outside_collector(hub):
    ref, boxes = hub
    server.set_collector(ref.account, ref.folder, "foreign@gmail.com")
    message = mail.PARSER.parsebytes(boxes[ref.account].data["Shop"][1])
    assert outbox.reply_all_addresses(message) == (
        ["payments@example.org"],
        ["copy@example.org"],
    )


def test_generic_reply_template_and_recipient(hub):
    ref, _ = hub
    configure(ref, ref.account)
    letter = outbox.Letter(subject="reply", text="Ответ", reply_to_message=ref)
    saved = server.create_draft(ref.account, letter)
    assert saved["text"] == TEMPLATE.replace("{text}", "Ответ")
    with pytest.raises(accounts.Problem):
        asyncio.run(
            server.send_email(
                ref.account,
                uuid4(),
                letter.model_copy(update={"to": ["wrong@example.org"]}),
                consent(),
            )
        )
    job = asyncio.run(server.send_email(ref.account, uuid4(), letter, consent()))[
        "job_id"
    ]
    assert "Отдел заказов" in mail.PARSER.parsebytes(record(job)["mime"]).get_content()


def test_unlinked_and_pre_assignment_drafts(hub):
    ref, boxes = hub
    old = draft(ref)
    configure(ref, ref.account)
    with pytest.raises(accounts.Problem):
        queue(old)
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = SOURCE
    msg["To"] = "customer@example.org"
    msg["In-Reply-To"] = "<order@example.org>"
    msg.set_content("External")
    boxes[SOURCE].data["Drafts"][1] = msg.as_bytes()
    with pytest.raises(accounts.Problem):
        queue(mail.Ref(account=SOURCE, folder="Drafts", uid=1, validity=50))
    # A mailbox outside the collection keeps the existing draft workflow.
    msg.replace_header("From", SENDER)
    boxes[SENDER].data["Drafts"][1] = msg.as_bytes()
    assert queue(mail.Ref(account=SENDER, folder="Drafts", uid=1, validity=50))


@pytest.mark.parametrize(
    "change", ["removed", "disconnected", "read", "replaced", "moved", "blocked"]
)
def test_undo_window_keeps_original_policy(hub, monkeypatch, change):
    ref, boxes = hub
    route = configure(ref)
    job = queue(draft(ref))
    if change == "removed":
        server.remove_collector(ref.account, ref.folder, route["revision"])
    elif change == "disconnected":
        accounts.forget(SOURCE)
    elif change == "read":
        accounts.save(accounts.Account(SOURCE, "read", "new"))
    elif change == "replaced":
        server.set_collector(
            ref.account, ref.folder, SOURCE, SENDER, revision=route["revision"]
        )
    elif change == "moved":
        boxes[ref.account].data["Shop"].clear()
    else:
        from ya_mail import folders

        folders.update(ref.account, ref.folder, "/", "blocked", None)
    smtp = MagicMock()
    monkeypatch.setattr(outbox, "outgoing", lambda _: nullcontext(smtp))
    assert run(job) == "stopped"
    smtp.send_message.assert_not_called()


def test_changed_policy_during_login(hub, monkeypatch):
    ref, _ = hub
    route = configure(ref)
    job = queue(draft(ref))
    smtp = MagicMock()

    @contextmanager
    def outgoing(_):
        server.remove_collector(ref.account, ref.folder, route["revision"])
        yield smtp

    monkeypatch.setattr(outbox, "outgoing", outgoing)
    assert run(job) == "failed"
    smtp.send_message.assert_not_called()


def test_corrections_preserve_revocation(hub):
    ref, _ = hub
    route = configure(ref)
    old = draft(ref)
    updated = server.update_draft(
        old,
        outbox.Letter(to=["payments@example.org"], subject="Re: Orders", text="new"),
    )
    job = queue(mail.Ref(**updated["ref"]))
    edited = server.edit_queued_email(SENDER, job, text="newer")
    server.remove_collector(ref.account, ref.folder, route["revision"])
    with pytest.raises(accounts.Problem):
        queue(mail.Ref(**edited["ref"]))


def test_deleted_before_expunge_stops_reply(hub, monkeypatch):
    ref, boxes = hub
    configure(ref)
    job = queue(draft(ref))
    boxes[ref.account].flags[ref.uid] = {rb"\Deleted"}
    smtp = MagicMock()
    monkeypatch.setattr(outbox, "outgoing", lambda _: nullcontext(smtp))
    assert run(job) == "stopped"
    smtp.send_message.assert_not_called()


def test_reissuing_foreign_reply_does_not_make_the_previous_draft_an_original(hub):
    ref, boxes = hub
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = SENDER
    msg["To"] = "customer@example.org"
    msg["In-Reply-To"] = "<order@example.org>"
    msg.set_content("External")
    boxes[SENDER].data["Drafts"][1] = msg.as_bytes()
    foreign = mail.Ref(account=SENDER, folder="Drafts", uid=1, validity=50)
    job = queue(foreign)
    revised = server.edit_queued_email(SENDER, job, text="Revised")
    revised_ref = mail.Ref(**revised["ref"])
    configure(ref)
    with pytest.raises(accounts.Problem, match="оригинал"):
        queue(revised_ref)
    assert not delivery.origins(revised_ref)
    # Legacy edits used to retain the previous draft as a source.
    import json

    with accounts.database() as db:
        db.execute(
            "UPDATE draft_origins SET sources=? WHERE ref=?",
            (json.dumps([foreign.model_dump()]), revised_ref.model_dump_json()),
        )
    with pytest.raises(accounts.Problem, match="оригинал"):
        queue(revised_ref)
