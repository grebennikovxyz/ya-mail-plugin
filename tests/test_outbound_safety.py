"""Exercise the public mail tools against the synthetic mailbox and a local ledger."""

import asyncio
import json
import smtplib
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from conftest import consent, send_now
from test_cleanup_memory import roles
from ya_mail import accounts, delivery, folders, mail, outbox, removal, server


def letter(**fields):
    return outbox.Letter(
        **({"to": ["to@example.org"], "subject": "test", "text": "one"} | fields)
    )


def incoming(acc, box, folder="INBOX"):
    ref = mail.Ref(
        account=acc.email, folder=folder, validity=box.validity, uid=box.add(folder)
    )
    msg = mail.raw_message(box, ref, acc)
    msg.replace_header("From", "owner@example.org")
    msg.replace_header("To", f"{acc.email}, team@example.org")
    msg["Reply-To"] = "desk@example.org"
    msg["Cc"] = "copy@example.org, TEAM@example.org, second@example.org"
    msg["Bcc"] = "private@example.org"
    msg["Delivered-To"] = "private@example.org"
    box.data[folder][ref.uid] = msg.as_bytes()
    return ref


@pytest.mark.parametrize("header", ["cc", "bcc"])
def test_known_reply_recipient_in_copy_also_needs_consent(env, header):
    acc, box = env
    source = incoming(acc, box)
    with accounts.database() as db:
        db.execute(
            "INSERT INTO contact_aliases VALUES(?,?,?)",
            (acc.email, "other@example.org", "Bob"),
        )
    ctx = consent()
    ctx.elicit.return_value = SimpleNamespace(action="decline", data=None)
    reply = letter(to=[], reply_to_message=source, **{header: ["other@example.org"]})
    refused = asyncio.run(server.send_email(acc.email, uuid4(), reply, ctx))
    assert (
        refused["state"] == "stopped"
        and "не запланирована" in refused["result"]["error"]
    )
    prompt = ctx.elicit.call_args.args[0]
    assert all(
        a in prompt
        for a in ("owner@example.org", "desk@example.org", "other@example.org", header)
    )
    assert server.list_outbox(acc.email) == [refused]


def test_reply_all_excludes_self_duplicate_and_blind_copies(env):
    acc, box = env
    accounts.save(accounts.Account("second@example.org", "send", "test"))
    ref = incoming(acc, box)
    result = server.prepare_reply(
        ref, "answer", from_account="second@example.org", reply_all=True
    )
    assert result["to"] == ["desk@example.org", "team@example.org"]
    assert result["cc"] == ["copy@example.org"]
    assert result["reply_to"] == ["desk@example.org"] and not result["bcc"]
    saved = mail.PARSER.parsebytes(box.data["Drafts"][result["ref"]["uid"]])
    assert saved["From"] == "second@example.org"
    assert not saved["Reply-To"] and not saved["Bcc"]
    assert "private@example.org" not in str(result)
    assert delivery.origins(mail.Ref(**result["ref"])) == [ref]


@pytest.mark.parametrize("lost", [True, False])
def test_initial_append_and_confirmed_moves_keep_source_permissions(
    env, monkeypatch, lost
):
    acc, box = env
    source = incoming(acc, box, "Archive")
    draft = letter(forward_messages=[source])
    if lost:
        append = box.append

        def interrupt(*args, **kwargs):
            append(*args, **kwargs)
            raise OSError("lost APPEND")

        with monkeypatch.context() as patch:
            patch.setattr(box, "append", interrupt)
            with pytest.raises(OSError):
                server.create_draft(acc.email, draft)
        ref = mail.Ref(account=acc.email, folder="Drafts", validity=50, uid=1)
    else:
        ref = mail.Ref(**server.create_draft(acc.email, draft)["ref"])
        for folder, uid in [("INBOX", 8), ("Drafts", 9)]:
            box.data[folder][uid] = box.data[ref.folder].pop(ref.uid)
            removal.record_move(
                acc.email, folder, 1, f"[COPYUID 50 {ref.uid} {uid}]".encode(), [ref]
            )
            ref = ref.model_copy(update={"uid": uid, "folder": folder})
        assert delivery.origins(ref) == [source]
    folders.update(acc.email, "Archive", "/", "blocked", None)
    with pytest.raises(accounts.Problem):
        asyncio.run(server.send_draft(ref, consent()))
    with pytest.raises(accounts.Problem):
        server.update_draft(ref, letter())
    assert server.list_outbox(acc.email) == []
    folders.update(acc.email, "Archive", "/", "inherit", "blocked")
    assert asyncio.run(server.send_draft(ref, consent()))["state"] == "queued"
    assert delivery.origins(ref) == [source]


def test_forward_preview_strips_hidden_addresses_and_rechecks_every_source(env):
    acc, box = env
    sources = [incoming(acc, box), incoming(acc, box, "Archive")]
    msg = letter(forward_messages=sources)
    saved = server.create_draft(acc.email, msg)
    ref = mail.Ref(**saved["ref"])
    assert delivery.origins(ref) == sources
    assert saved["attachments"] == ["forwarded-1.eml", "forwarded-2.eml"]
    assert [item["ref"] for item in saved["forwarded"]] == [
        s.model_dump() for s in sources
    ]
    emls = list(mail.raw_message(box, ref, acc).iter_attachments())
    assert len(emls) == 2 and all(
        e.get_content_type() == "message/rfc822" for e in emls
    )
    assert all(b"private@example.org" not in e.as_bytes() for e in emls)
    q = asyncio.run(server.send_email(acc.email, uuid4(), msg, consent()))
    assert q["attachments"] == saved["attachments"]
    with accounts.database() as db:
        db.execute(
            "INSERT INTO folder_rules VALUES(?,?,?,?)",
            (acc.email, "Archive", "/", "blocked"),
        )
    assert server.list_outbox(acc.email, q["job_id"])[0]["restricted"]
    with pytest.raises(accounts.Problem):
        asyncio.run(server.send_draft(ref, consent()))


def test_legacy_send_fingerprint_and_incompatible_options(env):
    acc, box = env
    ref = incoming(acc, box)
    assert json.loads(letter().fingerprint()) == {
        "to": ["to@example.org"],
        "cc": [],
        "bcc": [],
        "subject": "test",
        "text": "one",
        "attachments": [],
        "reply_to_message": None,
        "forward_message": None,
    }
    for kwargs in (
        {"reply_all": True},
        {"reply_all": True, "reply_to_message": ref},
        {"forward_messages": [ref, ref]},
        {"forward_messages": [ref], "reply_to_message": ref},
        {"forward_messages": [ref], "forward_message": ref},
    ):
        with pytest.raises(ValueError):
            server.create_draft(acc.email, letter(**kwargs))
    assert not box.data["Drafts"]


@pytest.mark.parametrize("lost_response", [False, True])
def test_interrupted_revision_survives_cleanup_restart_and_retry(
    env, monkeypatch, lost_response
):
    acc, box = env
    roles(box)
    old = mail.Ref(**server.create_draft(acc.email, letter())["ref"])
    append = box.append

    def interrupt(*args, **kw):
        if lost_response:
            append(*args, **kw)
        raise OSError("interrupted")

    monkeypatch.setattr(box, "append", interrupt)
    with pytest.raises(OSError):
        server.update_draft(old, letter(text="new"))
    monkeypatch.setattr(box, "append", append)
    delivery.recover()
    server.cleanup_folder(acc.email, "drafts")
    with accounts.database() as db:
        db.execute("UPDATE observed_uids SET observed=observed-8*86400")
    cleanup = server.cleanup_folder(acc.email, "drafts")
    assert cleanup["deleted"] == 0 and cleanup["protected"] == (
        2 if lost_response else 1
    )
    updated = server.update_draft(old, letter(text="new"))
    assert updated == server.update_draft(old, letter(text="new"))
    assert len(box.data["Drafts"]) == 1 and len(box.data["Trash"]) == 1
    assert (
        "new"
        in mail.raw_message(box, mail.Ref(**updated["ref"]), acc)
        .get_body()
        .get_content()
    )
    assert not server.list_outbox(acc.email)


def test_pre_append_failure_allows_a_different_correction(env, monkeypatch):
    acc, box = env
    ref = mail.Ref(**server.create_draft(acc.email, letter())["ref"])
    with monkeypatch.context() as m:
        m.setattr(box, "append", Mock(side_effect=OSError()))
        with pytest.raises(OSError):
            server.update_draft(ref, letter(text="never saved"))
    result = server.update_draft(ref, letter(text="third"))
    with accounts.database() as db:
        assert not db.execute(
            "SELECT 1 FROM draft_appends WHERE ref IS NULL AND sources IS NOT NULL"
        ).fetchone()
    assert (
        "third"
        in mail.raw_message(box, mail.Ref(**result["ref"]), acc)
        .get_body()
        .get_content()
    )


def test_interrupted_second_queue_edit_keeps_last_copy_for_eight_days(env, monkeypatch):
    acc, box = env
    roles(box)
    job = asyncio.run(server.send_email(acc.email, uuid4(), letter(), consent()))[
        "job_id"
    ]
    server.edit_queued_email(acc.email, job, text="first")
    with monkeypatch.context() as m:
        m.setattr(box, "append", Mock(side_effect=OSError()))
        with pytest.raises(OSError):
            server.edit_queued_email(acc.email, job, text="second")
    with accounts.database() as db:
        db.execute("UPDATE observed_uids SET observed=observed-8*86400")
    assert server.cleanup_folder(acc.email, "drafts")["protected"] == 1
    result = server.edit_queued_email(acc.email, job, text="second")
    with accounts.database() as db:
        assert not db.execute(
            "SELECT 1 FROM draft_appends WHERE ref IS NULL AND sources IS NOT NULL"
        ).fetchone()
    assert (
        "second"
        in mail.raw_message(box, mail.Ref(**result["ref"]), acc)
        .get_body()
        .get_content()
    )


def test_edited_and_missing_ids_use_sender_domain(env):
    acc, box = env
    ref = mail.Ref(**server.create_draft(acc.email, letter())["ref"])
    stored = mail.raw_message(box, ref, acc)
    del stored["Message-ID"]
    box.data[ref.folder][ref.uid] = stored.as_bytes()
    queued = asyncio.run(server.send_draft(ref, consent()))
    assert queued["message_id"].endswith("@example.org>")
    edited = server.edit_queued_email(acc.email, queued["job_id"], text="fixed")
    assert edited["message_id"].endswith("@example.org>")
    assert edited["message_id"] != queued["message_id"]


@pytest.mark.parametrize("already_sent", [True, False])
def test_cancel_old_job_reports_the_current_job(env, monkeypatch, already_sent):
    acc, _ = env
    smtp = Mock()
    smtp.send_message.return_value = {}
    monkeypatch.setattr(outbox, "outgoing", lambda _: nullcontext(smtp))
    job = asyncio.run(server.send_email(acc.email, uuid4(), letter(), consent()))[
        "job_id"
    ]
    corrected = server.edit_queued_email(acc.email, job, text="corrected")
    call = server.send_draft(mail.Ref(**corrected["ref"]), consent())
    actual = send_now(call) if already_sent else asyncio.run(call)
    result = server.cancel_send(acc.email, job)
    assert result["job_id"] == actual["job_id"]
    assert result["state"] == ("finished" if already_sent else "stopped")
    if already_sent:
        with pytest.raises(accounts.Problem):
            server.edit_queued_email(acc.email, job)
    else:
        next_draft = server.edit_queued_email(acc.email, job, subject="fixed")
        assert next_draft["ref"] != corrected["ref"]
    assert smtp.send_message.call_count == int(already_sent)


def test_rcpt_421_during_envelope_accepts_nobody(env, monkeypatch):
    acc, _ = env
    smtp = Mock()
    smtp.send_message.side_effect = smtplib.SMTPRecipientsRefused(
        {"middle@example.org": (421, b"closing connection")}
    )
    monkeypatch.setattr(outbox, "outgoing", lambda _: nullcontext(smtp))
    original = letter(cc=["middle@example.org", "last@example.org"])
    ref = mail.Ref(**server.create_draft(acc.email, original)["ref"])
    result = send_now(server.send_draft(ref, consent()))
    assert result["state"] == "failed"
    assert result["result"]["accepted"] == []
    assert set(result["result"]["refused"]) == set(original.to + original.cc)
    assert server.update_draft(ref, letter())["ref"] != ref.model_dump()


def test_complete_rejection_allows_revision_but_partial_does_not_resend(
    env, monkeypatch
):
    acc, _ = env
    smtp = Mock()
    refused = {"to@example.org": (550, b"no")}
    smtp.send_message.side_effect = [smtplib.SMTPRecipientsRefused(refused), refused]
    monkeypatch.setattr(outbox, "outgoing", lambda _: nullcontext(smtp))
    ref = mail.Ref(**server.create_draft(acc.email, letter())["ref"])
    failed = send_now(server.send_draft(ref, consent()))
    assert failed["state"] == "failed" and failed["result"]["accepted"] == []
    assert asyncio.run(server.send_draft(ref, consent())) == failed
    new = server.update_draft(ref, letter(cc=["ok@example.org"]))
    latest = mail.Ref(**new["ref"])
    partial = send_now(server.send_draft(latest, consent()))
    assert partial["state"] == "partial"
    assert partial["result"]["accepted"] == ["ok@example.org"]
    assert partial["result"]["refused"] == ["to@example.org"]
    assert asyncio.run(server.send_draft(latest, consent())) == partial
    with pytest.raises(accounts.Problem):
        server.update_draft(latest, letter())
    assert smtp.send_message.call_count == 2


def test_lost_response_on_second_queue_edit_retires_first_version(env, monkeypatch):
    acc, box = env
    job = asyncio.run(server.send_email(acc.email, uuid4(), letter(), consent()))[
        "job_id"
    ]
    prior = server.edit_queued_email(acc.email, job, text="first")
    append = box.append

    def interrupt(*args, **kw):
        append(*args, **kw)
        raise OSError("lost reply")

    with monkeypatch.context() as m:
        m.setattr(box, "append", interrupt)
        with pytest.raises(OSError):
            server.edit_queued_email(acc.email, job, cc=["copy@example.org"])
    delivery.recover()
    recovered = server.edit_queued_email(acc.email, job, cc=["copy@example.org"])
    assert recovered["cc"] == ["copy@example.org"]
    assert len(box.data["Drafts"]) == 2
    with pytest.raises(accounts.Problem, match="заменён"):
        asyncio.run(server.send_draft(mail.Ref(**prior["ref"]), consent()))


def test_pending_revision_does_not_retry_on_incomplete_header_scan(env, monkeypatch):
    acc, box = env
    ref = mail.Ref(**server.create_draft(acc.email, letter())["ref"])
    append = box.append

    def interrupt(*args, **kw):
        append(*args, **kw)
        raise OSError("lost reply")

    with monkeypatch.context() as m:
        m.setattr(box, "append", interrupt)
        with pytest.raises(OSError):
            server.update_draft(ref, letter(text="next"))
    with monkeypatch.context() as m:
        m.setattr(box, "fetch", lambda *args: {})
        with pytest.raises(accounts.Problem):
            server.update_draft(ref, letter(text="next"))
    assert len(box.data["Drafts"]) == 2 and not box.data["Trash"]
    assert server.update_draft(ref, letter(text="next"))["ref"]["uid"] == 2


def test_pending_copy_is_not_deleted_or_duplicated_on_missing_message_id(
    env, monkeypatch
):
    acc, box = env
    roles(box)
    ref = mail.Ref(**server.create_draft(acc.email, letter())["ref"])
    append = box.append

    def lose_reply(*args, **kw):
        append(*args, **kw)
        raise OSError("reply lost")

    with monkeypatch.context() as m:
        m.setattr(box, "append", lose_reply)
        with pytest.raises(OSError):
            server.update_draft(ref, letter(text="next"))
    fetch = box.fetch

    def truncated_headers(ids, items):
        rows = fetch(ids, items)
        if mail.HEADER_PEEK in items and 2 in rows:
            rows[2][mail.HEADER] = b"Subject: truncated\r\n\r\n"
        return rows

    monkeypatch.setattr(box, "fetch", truncated_headers)
    assert server.cleanup_folder(acc.email, "drafts", 0)["protected"] == 2
    assert server.update_draft(ref, letter(text="next"))["ref"]["uid"] == 2
    assert len(box.data["Drafts"]) == 1


def test_stop_and_edit_follow_a_draft_revised_after_cancellation(env):
    acc, box = env
    ref = mail.Ref(**server.create_draft(acc.email, letter())["ref"])
    job = asyncio.run(server.send_draft(ref, consent()))["job_id"]
    server.cancel_send(acc.email, job)
    revised = server.update_draft(ref, letter(text="newest"))
    job2 = asyncio.run(server.send_draft(mail.Ref(**revised["ref"]), consent()))[
        "job_id"
    ]
    assert server.cancel_send(acc.email, job) == {"job_id": job2, "state": "stopped"}
    corrected = server.edit_queued_email(acc.email, job, subject="fixed")
    msg = mail.raw_message(box, mail.Ref(**corrected["ref"]), acc)
    assert "newest" in msg.get_body().get_content()


def test_reconcile_rejection_without_repeating_smtp(env, monkeypatch):
    acc, _ = env
    smtp = Mock()
    smtp.send_message.side_effect = smtplib.SMTPRecipientsRefused(
        {"to@example.org": (550, b"no")}
    )
    monkeypatch.setattr(outbox, "outgoing", lambda _: nullcontext(smtp))
    key = uuid4()
    queued = asyncio.run(server.send_email(acc.email, key, letter(), consent()))
    job = queued["job_id"]
    with monkeypatch.context() as m:
        m.setattr(delivery, "finish", Mock(side_effect=OSError("interrupted")))
        with pytest.raises(OSError):
            send_now(server.send_email(acc.email, key, letter(), consent()))
    assert server.list_outbox(acc.email, job)[0]["state"] == "dispatching"
    delivery.run(job)
    assert (
        asyncio.run(server.send_email(acc.email, key, letter(), consent()))["state"]
        == "failed"
    )
    updated = server.edit_queued_email(acc.email, job, to=["fixed@example.org"])
    assert updated["to"] == ["fixed@example.org"] and smtp.send_message.call_count == 1


def test_replay_forward_revision_checks_new_source_again(env):
    acc, box = env
    ref = mail.Ref(**server.create_draft(acc.email, letter())["ref"])
    forwarded = letter(
        forward_messages=[incoming(acc, box), incoming(acc, box, "Archive")]
    )
    server.update_draft(ref, forwarded)
    with accounts.database() as db:
        db.execute(
            "INSERT INTO folder_rules VALUES(?,?,?,?)",
            (acc.email, "Archive", "/", "blocked"),
        )
    with pytest.raises(accounts.Problem):
        server.update_draft(ref, forwarded)


def test_lost_append_cannot_send_unregistered_copy_before_recovery(env, monkeypatch):
    acc, box = env
    ref = mail.Ref(**server.create_draft(acc.email, letter())["ref"])
    forwarded = letter(forward_messages=[incoming(acc, box, "Archive")])
    append = box.append

    def lose_reply(*args, **kw):
        append(*args, **kw)
        raise OSError("lost reply")

    with monkeypatch.context() as m:
        m.setattr(box, "append", lose_reply)
        with pytest.raises(OSError):
            server.update_draft(ref, forwarded)
    new_ref = ref.model_copy(update={"uid": 2})
    ctx = consent()
    with pytest.raises(accounts.Problem):
        asyncio.run(server.send_draft(new_ref, ctx))
    ctx.elicit.assert_not_called()
    with pytest.raises(accounts.Problem):
        server.update_draft(new_ref, letter())
    assert server.update_draft(ref, forwarded)["ref"] == new_ref.model_dump()
    assert delivery.origins(new_ref) == forwarded.forward_messages


def test_pre_upgrade_rejection_reopens_for_manual_correction(env, monkeypatch):
    acc, _ = env
    smtp = Mock()
    smtp.send_message.side_effect = smtplib.SMTPRecipientsRefused(
        {"to@example.org": (550, b"no")}
    )
    monkeypatch.setattr(outbox, "outgoing", lambda _: nullcontext(smtp))
    original = mail.Ref(**server.create_draft(acc.email, letter())["ref"])
    result = send_now(server.send_draft(original, consent()))
    with accounts.database() as db:
        db.execute(
            "UPDATE delivery_jobs SET state='finished',mime=NULL WHERE id=?",
            (result["job_id"],),
        )
    assert server.list_outbox(acc.email, result["job_id"])[0]["state"] == "failed"
    assert asyncio.run(server.send_draft(original, consent()))["state"] == "failed"
    corrected = server.update_draft(original, letter(to=["fixed@example.org"]))
    assert (
        corrected["to"] == ["fixed@example.org"] and smtp.send_message.call_count == 1
    )
