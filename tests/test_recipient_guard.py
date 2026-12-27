import asyncio
import json
from contextlib import nullcontext
from datetime import date
from types import SimpleNamespace
from uuid import uuid4

import pytest
from conftest import consent, sign_review
from mcp.shared.memory import create_connected_server_and_client_session
from test_cleanup_memory import message, roles
from ya_mail import accounts, delivery, mail, outbox, server


def test_local_mcp_first_reply_after_one_verified_host_confirmation(env, monkeypatch):
    acc, box = env
    monkeypatch.setattr(server, "interactive", True)
    now = [1_800_000_000]
    monkeypatch.setattr(delivery.time, "time", lambda: now[0])
    source = message(box, acc, "INBOX", "buyer@example.net", 1, True)
    submitted = []

    def accept(msg, **envelope):
        submitted.append((str(msg["In-Reply-To"]), envelope))
        return {}

    monkeypatch.setattr(
        outbox, "outgoing", lambda _: nullcontext(SimpleNamespace(send_message=accept))
    )

    async def check():
        from mcp import types

        prompts = []

        async def owner(_, params):
            prompts.append(params.message)
            return types.ElicitResult(
                action="accept",
                content={"owner_signature": sign_review(params.message)},
            )

        async with create_connected_server_and_client_session(
            server.mcp, elicitation_callback=owner
        ) as session:
            result = await session.call_tool(
                "prepare_reply", {"ref": source.model_dump(), "text": "Ответ"}
            )
            draft = json.loads(result.content[0].text)
            assert not server.list_outbox(acc.email)
            args = draft["send_draft"]
            queued = await session.call_tool("send_draft", args)
            assert not queued.isError, queued.content
            receipt = json.loads(queued.content[0].text)
            assert receipt["state"] == "queued"
            assert (
                await session.call_tool("send_draft", args)
            ).content == queued.content
            status = await session.call_tool(
                "list_outbox", {"account": acc.email, "draft_ref": draft["ref"]}
            )
            assert json.loads(status.content[0].text)["job_id"] == receipt["job_id"]
            assert len(prompts) == 1 and "Ответ" in prompts[0]
            return args

    args = asyncio.run(check())
    with accounts.database() as db:
        (row,) = db.execute("SELECT * FROM delivery_jobs").fetchall()
    now[0] += 29
    delivery.dispatch(row, now[0])
    assert not submitted
    now[0] += 1
    delivery.dispatch(row, now[0])
    delivery.dispatch(row, now[0])
    assert submitted == [
        (
            "<1-INBOX@example.org>",
            {"from_addr": acc.email, "to_addrs": ["buyer@example.net"]},
        )
    ]
    assert (
        server.list_outbox(acc.email, draft_ref=mail.Ref(**args["ref"]))[0]["state"]
        == "finished"
    )


def test_reopen_existing_reply_only_restores_send_arguments_for_a_full_match(env):
    acc, box = env
    source = message(box, acc, "INBOX", "buyer@example.net", 1, True)
    saved = server.prepare_reply(source, "Ответ покупателю")
    ref = mail.Ref(**saved["ref"])
    assert "send_draft" not in server.read_message(source)
    assert "send_draft" not in server.read_message(ref, count=3)
    assert "send_draft" not in server.read_message(ref, offset=3)
    assert server.read_message(ref)["send_draft"] == saved["send_draft"]
    token = mail.READ_ONLY.set(True)
    try:
        assert "send_draft" not in server.read_message(ref)
    finally:
        mail.READ_ONLY.reset(token)
    altered = mail.raw_message(box, ref, acc)
    altered.set_content("Changed body")
    box.data[ref.folder][ref.uid] = altered.as_bytes()
    assert "send_draft" not in server.read_message(ref)
    assert not server.list_outbox(acc.email)


@pytest.mark.parametrize(
    "risk",
    [
        "reply_to",
        "cc",
        "bcc",
        "lookalike",
        "choice",
        "new",
        "remote",
        "no_preview",
        "changed_source",
    ],
)
def test_preview_cannot_authorize_other_recipients_or_clients(env, monkeypatch, risk):
    from ya_mail import approval_local

    monkeypatch.setattr(approval_local, "desktop", lambda: True)
    acc, box = env
    monkeypatch.setattr(server, "interactive", risk != "remote")
    peer = "buyer@printing.example"
    source = message(box, acc, "INBOX", peer, 1, True)
    if risk == "reply_to":
        original = mail.raw_message(box, source, acc)
        original["Reply-To"] = "other@example.net"
        box.data["INBOX"][source.uid] = original.as_bytes()
    if risk == "lookalike":
        with accounts.database() as db:
            db.execute(
                "INSERT INTO contact_aliases VALUES(?,?,?)",
                (acc.email, "buyer@printlng.example", "Buyer"),
            )
    if risk == "choice":
        with accounts.database() as db:
            db.execute("INSERT INTO contact_choices VALUES(?,?)", (acc.email, peer))
    if risk in ("cc", "bcc", "new"):
        fields = (
            {"to": [peer]}
            if risk == "new"
            else {"reply_to_message": source, risk: ["copy@example.net"]}
        )
        draft = server.create_draft(
            acc.email, outbox.Letter(subject="Test", text="Hello", **fields)
        )
    else:
        draft = server.prepare_reply(source, "Hello")
    if risk == "changed_source":
        original = mail.raw_message(box, source, acc)
        original.replace_header("Message-ID", "<changed@example.org>")
        box.data["INBOX"][source.uid] = original.as_bytes()
    args = draft["send_draft"]
    if risk == "no_preview":
        args.pop("expected")

    async def check():
        async with create_connected_server_and_client_session(server.mcp) as session:
            result = await session.call_tool("send_draft", args)
            if risk == "remote":
                assert result.isError
            else:
                assert (
                    json.loads(result.content[0].text)["state"]
                    == "awaiting_confirmation"
                )

    asyncio.run(check())
    assert all(
        job["state"] == "awaiting_confirmation" for job in server.list_outbox(acc.email)
    )


def test_known_reply_similar_domain_and_account_isolation(env):
    acc, box = env
    roles(box)
    message(box, acc, "Sent", "buyer@printing.example", 1)
    verify = consent()
    verify.elicit.return_value.data = SimpleNamespace(trust_address=True)
    asyncio.run(
        server.set_contact_alias(acc.email, "buyer@printing.example", "Иван", verify)
    )
    original = message(box, acc, "INBOX", "buyer@printing.example", 2, True)
    ref = mail.Ref(**server.prepare_reply(original, "Ответ")["ref"])
    ctx = consent()
    assert asyncio.run(server.send_draft(ref, ctx))["state"] == "queued"
    ctx.elicit.assert_awaited_once()
    assert "Новый адрес" not in ctx.elicit.call_args.args[0]
    lookalike = outbox.Letter(
        to=["buyer@printlng.example"], subject="Расчёт", text="Текст"
    )
    deny = consent()
    deny.elicit.return_value = SimpleNamespace(action="decline", data=None)
    refused = asyncio.run(server.send_email(acc.email, uuid4(), lookalike, deny))
    assert (
        refused["state"] == "stopped"
        and "не запланирована" in refused["result"]["error"]
    )
    prompt = deny.elicit.call_args.args[0]
    assert "buyer@printing.example" in prompt and "buyer@printlng.example" in prompt
    other = accounts.Account("other@example.org", "read", "fixture")
    accounts.save(other)
    # The other account cannot inherit trust from the first even when the same IMAP
    # fixture contains a Sent message bearing the first account's From address.
    assert server.resolve_recipient(other.email, "buyer@printing.example")["total"] == 0
    server.mail_learning(acc.email, "contacts")
    with pytest.raises(accounts.Problem, match="памяти"):
        server.save_mail_fact(
            original,
            "preference",
            "Бумага",
            "buyer@printing.example",
            date.today(),
            "Бумага",
        )
