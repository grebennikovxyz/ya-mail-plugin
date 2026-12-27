"""No credentials, mail servers or real UI in this suite."""

import asyncio
import json
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from conftest import consent, send_now
from mcp.shared.memory import create_connected_server_and_client_session
from test_cleanup_memory import roles
from test_delivery import record
from ya_mail import accounts, delivery, mail, outbox, server


def sample():
    return outbox.Letter(
        to=["new@example.net"],
        cc=["cc@example.org"],
        bcc=["hidden@example.org"],
        subject="Проба",
        text="Секретное письмо",
        attachments=[outbox.Attachment(name="a.pdf", content_base64="YQ==")],
    )


@pytest.mark.parametrize("action", ["decline", "cancel"])
def test_host_rejection_is_terminal_even_for_link_retry(env, action):
    acc, _ = env
    ctx = consent()
    ctx.elicit.return_value = SimpleNamespace(action=action, data=None)
    key = uuid4()
    refused = asyncio.run(server.send_email(acc.email, key, sample(), ctx))
    assert refused["status"] == "error" and refused["state"] == "stopped"
    assert "не запланирована" in refused["result"]["error"]
    assert not record(refused["job_id"])["mime"]
    for mode in ("auto", "link"):
        assert (
            asyncio.run(server.send_email(acc.email, key, sample(), ctx, mode))
            == refused
        )
    assert ctx.elicit.call_count == 1


def test_pending_edit_preserves_payload_and_retry_keeps_new_request(env, monkeypatch):
    from ya_mail import approval_local

    monkeypatch.setattr(approval_local, "desktop", lambda: True)
    monkeypatch.setattr(server, "interactive", True)
    acc, _ = env
    pending = asyncio.run(server.send_email(acc.email, uuid4(), sample(), None))
    job = pending["job_id"]
    revised = server.edit_queued_email(acc.email, job, subject="Правка")
    assert not record(job)["mime"]
    ref = mail.Ref(**revised["ref"])
    waiting = asyncio.run(server.send_draft(ref, None))
    assert server.edit_queued_email(acc.email, job, subject="Правка") == revised
    assert server.list_outbox(acc.email, draft_ref=ref) == [waiting]
    assert waiting["status"] == "awaiting_confirmation"


def test_review_includes_all_bodies_and_nested_inline_files_without_contents(env):
    from email.message import EmailMessage

    from ya_mail import approval

    acc, _ = env
    msg = EmailMessage()
    msg["From"], msg["To"] = acc.email, "peer@example.org"
    msg.set_content("plain")
    msg.add_alternative("<p>first</p>", subtype="html")
    msg.add_alternative("<p>last</p>", subtype="html")
    msg.get_payload()[-1].add_related(
        b"img_bytes", maintype="image", subtype="png", cid="<logo>"
    )
    attached = EmailMessage()
    attached.set_content("not for the relay")
    msg.add_attachment(attached, filename="forward.eml")
    review = approval.review(msg, delivery.preview(msg), [], uuid4(), msg.as_bytes())
    assert all(s in review["text"] for s in ["plain", "<p>first</p>", "<p>last</p>"])
    assert "not for the relay" not in str(review) and "img_bytes" not in str(review)
    assert len(review["attachments"]) == 2
    assert (
        "image/png" in review["attachments"][0]
        and "forward.eml" in review["attachments"][1]
    )


def test_host_cannot_reply_with_boolean_or_approve_different_letter(env):
    acc, _ = env
    for data in (
        SimpleNamespace(send_to_these_addresses=True),
        SimpleNamespace(owner_signature="a" * 128),
    ):
        ctx = consent()
        ctx.elicit.side_effect = None
        ctx.elicit.return_value = SimpleNamespace(action="accept", data=data)
        with pytest.raises(accounts.Problem):
            asyncio.run(server.send_email(acc.email, uuid4(), sample(), ctx))
    assert not server.list_outbox(acc.email)


def test_real_host_signature_cannot_be_replayed(env):
    acc, _ = env
    ctx = consent()
    queued = asyncio.run(server.send_email(acc.email, uuid4(), sample(), ctx))
    from conftest import sign_review

    sig = sign_review(ctx.elicit.call_args.args[0])
    ctx.elicit.side_effect = None
    ctx.elicit.return_value = SimpleNamespace(
        action="accept", data=SimpleNamespace(owner_signature=sig)
    )
    with pytest.raises(accounts.Problem):
        asyncio.run(server.send_email(acc.email, uuid4(), sample(), ctx))
    assert server.list_outbox(acc.email) == [queued]


def test_host_review_has_complete_message_and_retry_is_same(env):
    acc, _ = env
    ctx = consent()
    key = uuid4()
    result = asyncio.run(server.send_email(acc.email, key, sample(), ctx))
    assert result["request_id"] == str(key)
    assert result["status"] == "queued"
    assert "Секретное письмо" in ctx.elicit.call_args.args[0]
    assert "a.pdf" in ctx.elicit.call_args.args[0]
    assert asyncio.run(server.send_email(acc.email, key, sample(), ctx)) == result
    assert ctx.elicit.call_count == 1


@pytest.mark.parametrize("field", ["Subject", "Message-ID"])
def test_ambiguous_draft_never_reaches_confirmation(env, field):
    acc, box = env
    saved = server.create_draft(acc.email, sample())
    ref = mail.Ref(**saved["ref"])
    box.data[ref.folder][ref.uid] = (
        f"{field}: <second@example.org>\r\n".encode() + box.data[ref.folder][ref.uid]
    )
    ctx = consent()
    with pytest.raises(accounts.Problem, match="повтор"):
        asyncio.run(server.send_draft(ref, ctx))
    ctx.elicit.assert_not_called()
    assert not server.list_outbox(acc.email)


def test_unsigned_host_cannot_display_a_second_prompt(env, monkeypatch):
    from ya_mail import approval_local

    acc, _ = env
    (accounts.DATA / "approval" / "host.pub").unlink()
    monkeypatch.setattr(approval_local, "desktop", lambda: True)
    monkeypatch.setattr(server, "interactive", True)
    ctx = consent()
    job = asyncio.run(server.send_email(acc.email, uuid4(), sample(), ctx))
    ctx.elicit.assert_not_called()
    assert job["status"] == "awaiting_confirmation" and "confirmation_url" in job


def test_dot_no_form_pending_and_no_mcp_boolean(env, monkeypatch):
    acc, _ = env
    from ya_mail import approval_local

    monkeypatch.setattr(approval_local, "desktop", lambda: True)
    monkeypatch.setattr(server, "interactive", True)
    saved = server.create_draft(acc.email, sample())

    async def run():
        async with create_connected_server_and_client_session(server.mcp) as s:
            res = await s.call_tool("send_draft", saved["send_draft"])
            assert not res.isError, res.content
            pending = json.loads(res.content[0].text)
            assert pending["state"] == pending["status"] == "awaiting_confirmation"
            assert pending["confirmation_url"].startswith("http://127.0.0.1:")
            assert not pending["due_at"]
            assert (
                await s.call_tool("send_draft", saved["send_draft"])
            ).content == res.content
            bad = await s.call_tool(
                "send_draft", dict(saved["send_draft"], approved=True)
            )
            assert (
                bad.isError or bad.content == res.content
            )  # SDK can discard unknown fields
            return pending

    result = asyncio.run(run())
    assert record(result["job_id"])["state"] == "awaiting_confirmation"
    assert server.list_outbox(acc.email, request_id=UUID(result["request_id"])) == [
        result
    ]
    assert server.cancel_send(acc.email, UUID(result["job_id"]))["state"] == "stopped"
    assert not record(result["job_id"])["mime"]


def test_sent_copy_recheck_exact_and_no_duplicate(env, monkeypatch):
    acc, box = env
    roles(box)
    smtp = Mock()
    smtp.send_message.return_value = {}
    monkeypatch.setattr(outbox, "outgoing", lambda a: nullcontext(smtp))
    key = uuid4()
    send_now(server.send_email(acc.email, key, sample(), consent()))
    result = server.list_outbox(acc.email, request_id=key)[0]
    assert result["status"] == "sent"
    assert result["sent_copy"] == "not_found"
    assert result["message_id"] == result["result"]["message_id"]
    msg = smtp.send_message.call_args.args[0]
    msg.replace_header("From", "other@example.org")
    box.data["Sent"][1] = msg.as_bytes()
    assert server.list_outbox(acc.email, request_id=key)[0]["sent_copy"] == "not_found"
    msg.replace_header("From", acc.email)
    box.data["Sent"][2] = msg.as_bytes()
    checked = server.list_outbox(acc.email, request_id=key)[0]
    assert checked["sent_copy"] == "saved"
    assert checked["status"] == "sent"
    assert (
        asyncio.run(server.send_email(acc.email, key, sample(), consent())) == checked
    )
    assert smtp.send_message.call_count == 1


@pytest.mark.parametrize(
    "change",
    ["to", "body", "subject", "attachment", "bcc", "account", "expiry", "deny", "ok"],
)
def test_phone_decision_is_bound_to_one_immutable_draft(env, monkeypatch, change):
    from ya_mail import approval, approval_phone

    acc, box = env
    saved = server.create_draft(acc.email, sample())
    ref = mail.Ref(**saved["ref"])
    ctx = consent()
    published = []
    monkeypatch.setattr(approval_phone, "paired", lambda: "a" * 32)
    monkeypatch.setattr(
        approval_phone,
        "make_ticket",
        lambda device, rid, review: {
            "id": rid,
            "url": "https://example.org/#open." + rid,
            "digest": review["digest"],
            "expires": review["expires"],
            "device_id": device,
        },
    )
    monkeypatch.setattr(approval_phone, "publish", published.append)
    monkeypatch.setattr(approval_phone, "drop", lambda _: None)
    monkeypatch.setattr(
        approval_phone, "poll", lambda _: "cancel" if change == "deny" else "send"
    )

    def request():
        return asyncio.run(server.send_draft(ref, ctx, confirmation="link"))

    sent = request()
    assert request() == sent and sent["state"] == "awaiting_confirmation"
    assert len(published) == 1
    ctx.elicit.assert_not_called()
    job = sent["job_id"]
    if change == "account":
        accounts.save(accounts.Account(acc.email, "send", "replacement"))
    elif change == "expiry":
        with accounts.database() as db:
            db.execute("UPDATE send_reviews SET expires=0")
    elif change not in ("ok", "deny"):
        msg = mail.raw_message(box, ref, acc)
        if change == "body":
            msg.get_body().set_content("замена")
        elif change == "attachment":
            next(msg.iter_attachments()).set_payload("Yg==")
        else:
            msg.replace_header(change, "changed@example.org")
        box.data[ref.folder][ref.uid] = msg.as_bytes()
    tick = time.time()
    approval.wait(job)
    receipt = server.list_outbox(acc.email, job)[0]
    assert "confirmation_url" not in receipt
    assert receipt["request_id"] == sent["request_id"]
    if change == "ok":
        assert receipt["status"] == "queued" and record(job)["due"] >= tick + 30
        approval.wait(job)
        assert request() == receipt and len(published) == 1
    else:
        assert receipt["state"] == "stopped" and receipt["status"] == "error"
        assert not record(job)["mime"]


def test_cli_send_and_check_without_mcp_or_inline_secret(env, monkeypatch, capsys):
    import io
    import sys

    from ya_mail import approval_local, cli

    acc, _ = env
    monkeypatch.setattr(approval_local, "desktop", lambda: True)
    key = str(uuid4())
    for _ in range(2):
        monkeypatch.setattr(
            sys, "argv", ["ya-mail", "send", acc.email, "--request-id", key]
        )
        monkeypatch.setattr(sys, "stdin", io.StringIO(sample().model_dump_json()))
        cli.main()
        pending = json.loads(capsys.readouterr().out)
        assert (
            pending["request_id"] == key
            and pending["status"] == "awaiting_confirmation"
        )
    monkeypatch.setattr(sys, "argv", ["ya-mail", "send-status", acc.email, key])
    cli.main()
    assert json.loads(capsys.readouterr().out) == pending
    assert len(server.list_outbox(acc.email)) == 1
