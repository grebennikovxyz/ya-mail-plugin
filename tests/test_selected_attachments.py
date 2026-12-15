import asyncio
import base64
from email import policy
from email.message import EmailMessage
from uuid import uuid4

import pytest
from conftest import consent
from ya_mail import accounts, delivery, folders, mail, outbox, server


def original(acc, box):
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = "sender@example.org"
    msg["Subject"] = "Invoice"
    msg["Bcc"] = "hidden@example.org"
    msg["X-Original-To"] = "private@example.org"
    msg.set_content(
        "<head><title>hidden</title></head><script>secret</script>"
        "<p>Check this</p><img src='cid:logo'>",
        subtype="html",
    )
    msg.add_related(b"logo", maintype="image", subtype="png", cid="<logo>")
    for name, payload in [("omit.pdf", b"confidential"), ("../order.pdf", b"order")]:
        msg.add_attachment(
            payload, maintype="application", subtype="pdf", filename=name
        )
    nested = EmailMessage(policy=policy.SMTP)
    nested["Bcc"] = "recipient@example.org"
    nested["Received"] = "by private.example.org"
    nested.set_content("nested letter")
    msg.add_attachment(nested, filename="message.eml")
    box.data["Archive"][7] = msg.as_bytes()
    return mail.Ref(account=acc.email, folder="Archive", validity=box.validity, uid=7)


def inline(ref, parts=None):
    return outbox.Letter(
        to=["peer@example.org"],
        subject="Fwd",
        text="FYI",
        forward_message=ref,
        forward_inline=True,
        forward_attachments=parts,
    )


def test_forward_by_original_part_number_preserves_origin_and_privacy(env):
    acc, box = env
    ref = original(acc, box)
    letter = inline(ref, [3, 3, 4])
    draft = server.create_draft(acc.email, letter)
    saved = mail.Ref(**draft["ref"])
    assert delivery.origins(saved) == [ref]
    msg = mail.raw_message(box, saved, acc)
    text, mime = mail.body(msg)
    assert mime == "text/plain" and "FYI" in text and "Check this" in text
    assert "secret" not in text and "hidden" not in text and "<img" not in text
    assert [p.get_filename() for p in mail.parts(msg)] == ["order.pdf", "message.eml"]
    pdf, nested = mail.parts(msg)
    assert mail.attachment_content(pdf) == b"order"
    assert nested.get_content_type() == "message/rfc822"
    assert "nested letter" in mail.body(nested.get_payload(0))[0]
    for value in (b"hidden@", b"private@", b"recipient@", b"private.example.org"):
        assert value not in msg.as_bytes()
    queued = asyncio.run(server.send_email(acc.email, uuid4(), letter, consent()))
    assert queued["attachments"] == ["order.pdf", "message.eml"]
    folders.update(acc.email, "Archive", "/", "blocked", None)
    assert server.list_outbox(acc.email, queued["job_id"])[0]["restricted"]
    with pytest.raises(accounts.Problem):
        asyncio.run(server.send_draft(saved, consent()))


def test_inline_defaults_to_text_and_rejects_invisible_or_ambiguous_parts(env):
    acc, box = env
    ref = original(acc, box)
    for parts in (None, []):
        msg = outbox.build(box, acc, inline(ref, parts))
        assert not mail.attachments(msg)
        assert "Check this" in mail.body(msg)[0]
    letter = inline(ref, [3])
    for update in (
        {"forward_attachments": [1]},
        {"forward_attachments": [2, 99]},
        {"forward_inline": False},
        {"forward_message": None},
        {"forward_message": None, "forward_messages": [ref]},
    ):
        with pytest.raises(accounts.Problem):
            server.create_draft(acc.email, letter.model_copy(update=update))
    assert not box.data["Drafts"]


def test_retry_key_binds_the_chosen_files(env):
    acc, box = env
    ref = original(acc, box)
    request = uuid4()
    first = asyncio.run(
        server.send_email(acc.email, request, inline(ref, [2]), consent())
    )
    assert first["attachments"] == ["omit.pdf"]
    with pytest.raises(accounts.Problem):
        asyncio.run(server.send_email(acc.email, request, inline(ref, [3]), consent()))
    assert len(server.list_outbox(acc.email)) == 1


@pytest.mark.parametrize("mime", ["message/rfc822", "application/octet-stream"])
def test_encoded_attached_message_cannot_bypass_header_stripping(env, mime):
    acc, box = env
    ref = original(acc, box)
    src = mail.PARSER.parsebytes(box.data["Archive"][7])
    private = b"Bcc: hidden@example.org\r\nSubject: payment\r\n\r\nPrivate"
    main, sub = mime.split("/")
    src.add_attachment(private, maintype=main, subtype=sub, filename="bad.eml")
    box.data["Archive"][7] = src.as_bytes()
    # Python's email parser cannot descend into a base64-encoded message/rfc822.
    assert base64.b64encode(private) in box.data["Archive"][7]
    with pytest.raises(accounts.Problem):
        server.create_draft(acc.email, inline(ref, [5]))
    assert not box.data["Drafts"]
    assert server.create_draft(acc.email, inline(ref, [3]))["attachments"] == [
        "order.pdf"
    ]
