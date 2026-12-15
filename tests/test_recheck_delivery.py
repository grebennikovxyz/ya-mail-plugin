import asyncio
import time
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from conftest import accept_digest, consent
from test_cleanup_memory import roles
from test_delivery import enqueue, record
from ya_mail import accounts, delivery, folders, mail, outbox, removal, server


def test_retrying_old_edit_keeps_new_delivery_queued(env):
    acc, box = env
    original = enqueue(acc)["job_id"]
    updated = server.edit_queued_email(acc.email, original, text="fixed")
    job = asyncio.run(server.send_draft(mail.Ref(**updated["ref"]), consent()))
    assert server.edit_queued_email(acc.email, original, text="fixed") == updated
    assert record(job["job_id"])["state"] == "queued"
    assert len(box.data["Drafts"]) == 1


def test_only_stopped_local_copy_can_be_erased_without_reopening_request(env):
    acc, _ = env
    key = uuid4()
    job = enqueue(acc, key=key)["job_id"]
    with pytest.raises(accounts.Problem):
        delivery.forget_stopped_copy(acc.email, job)
    server.cancel_send(acc.email, job)
    with pytest.raises(accounts.Problem):
        delivery.forget_stopped_copy("other@example.org", job)
    with delivery.worker_lock(job, prefix="edit") as owner:
        assert owner
        with pytest.raises(accounts.Problem):
            delivery.forget_stopped_copy(acc.email, job)
    assert record(job)["mime"]
    for _ in range(2):
        assert delivery.forget_stopped_copy(acc.email, job)["copy_removed"]
    assert record(job)["mime"] is None
    assert enqueue(acc, key=key)["state"] == "stopped"
    with pytest.raises(accounts.Problem):
        server.edit_queued_email(acc.email, job, text="never")


@pytest.mark.parametrize("change", ["read", "reconnect", "block"])
def test_smtp_rechecks_rights_after_authentication(env, monkeypatch, change):
    acc, _ = env
    job = enqueue(acc)["job_id"]
    with accounts.database() as db:
        db.execute("UPDATE delivery_jobs SET due=0")
    sent = []

    def send(msg, *, from_addr, to_addrs):
        sent.append(msg)
        return {}

    @contextmanager
    def revoked(_):
        if change == "block":
            folders.update(acc.email, "Archive", "/", "blocked", None)
        else:
            mode = "read" if change == "read" else "send"
            accounts.save(accounts.Account(acc.email, mode, "rotated"))
        yield SimpleNamespace(send_message=send)

    monkeypatch.setattr(outbox, "outgoing", revoked)
    delivery.dispatch(record(job), time.time())
    assert not sent
    assert record(job)["state"] == "failed"
    with accounts.database() as db:
        assert not db.execute("SELECT 1 FROM sends").fetchone()


@pytest.mark.parametrize("mode", ["read", "send"])
def test_cleanup_rechecks_permission_after_search(env, monkeypatch, mode):
    acc, box = env
    roles(box)
    box.add("Trash")
    search = box.search

    def revoked(*args, **kwargs):
        uids = search(*args, **kwargs)
        accounts.save(accounts.Account(acc.email, mode, "rotated"))
        return uids

    monkeypatch.setattr(box, "search", revoked)
    with pytest.raises(accounts.Problem):
        server.cleanup_folder(acc.email, "trash", 0)
    assert not box.flags and box.data["Trash"]


def test_cleanup_preview_excludes_protected_drafts_and_does_not_age_messages(env):
    acc, box = env
    roles(box)
    job = enqueue(acc)["job_id"]
    server.edit_queued_email(acc.email, job, text="protected")
    uid = box.add("Drafts")
    accounts.save(accounts.Account(acc.email, "read", "rotated"))
    summary = removal.cleanup(
        accounts.current(acc.email), "drafts", 0, server.mailbox, preview=True
    )
    assert summary["protected"] == 1 and summary["deleted"] == 0
    assert summary["eligible"] == 1 and summary["size_bytes"] == len(
        box.data["Drafts"][uid]
    )
    assert not box.writable and not box.flags and len(box.data["Drafts"]) == 2
    with accounts.database() as db:
        assert db.execute("SELECT count(*) FROM observed_uids").fetchone()[0] == 1


def test_copy_fallback_rolls_back_only_our_deleted_flags(env):
    _, box = env
    roles(box)
    box.has_capability = lambda name: name == "UIDPLUS"
    box.copy = lambda ids, dest: b"copied"
    box.select_folder("INBOX")
    ids = [box.add(), box.add()]
    box.add_flags([ids[0]], [r"\Deleted"])
    seen = []

    def gate(*, expunge=False):
        seen.append(expunge)
        if expunge:
            raise accounts.Problem("cancel")

    with pytest.raises(accounts.Problem):
        removal.move_uids(box, ids, "Trash", before_delete=gate)
    assert seen == [False, False, True]  # COPY, STORE, UID EXPUNGE
    assert box.get_flags(ids) == {1: (rb"\Deleted",), 2: ()}
    assert len(box.data["INBOX"]) == 2


def test_unverified_spam_folder_requires_digest_before_bulk_move(env):
    acc, box = env
    box.data["Bulk"] = {}
    box.list_folders = lambda: [
        ((rb"\Trash",) if name == "Trash" else (), b"/", name) for name in box.data
    ]
    refs = [
        mail.Ref(account=acc.email, folder="INBOX", validity=50, uid=box.add())
        for _ in range(2)
    ]
    ctx = consent()
    ctx.elicit.return_value.action = "decline"
    with pytest.raises(accounts.Problem):
        asyncio.run(server.move_messages(refs, ctx, folder="Bulk"))
    assert len(box.data["INBOX"]) == 2 and not box.data["Bulk"]


@pytest.mark.parametrize("change", ["read", "reconnect", "block"])
def test_move_rechecks_after_final_selection(env, monkeypatch, change):
    acc, box = env
    roles(box)
    ref = mail.Ref(account=acc.email, folder="INBOX", validity=50, uid=box.add())
    flags = box.get_flags

    def revoked(ids):
        if box.writable:
            if change == "block":
                folders.update(acc.email, "INBOX", "/", "blocked", None)
            else:
                mode = "read" if change == "read" else "send"
                accounts.save(accounts.Account(acc.email, mode, "rotated"))
        return flags(ids)

    monkeypatch.setattr(box, "get_flags", revoked)
    ctx = SimpleNamespace(elicit=accept_digest)
    with pytest.raises(accounts.Problem):
        asyncio.run(server.move_messages([ref], ctx, role="trash"))
    assert not box.data["Trash"] and box.data["INBOX"]


def test_revision_retains_old_draft_when_access_revoked_after_append(env, monkeypatch):
    acc, box = env
    roles(box)
    old = server.create_draft(acc.email, outbox.Letter(subject="old", text="old"))
    append = box.append

    def revoked(*args, **kwargs):
        result = append(*args, **kwargs)
        accounts.save(accounts.Account(acc.email, "read", "rotated"))
        return result

    monkeypatch.setattr(box, "append", revoked)
    new = outbox.Letter(subject="new", text="new")
    with pytest.raises(accounts.Problem):
        server.update_draft(mail.Ref(**old["ref"]), new)
    assert not box.data["Trash"] and len(box.data["Drafts"]) == 2
    accounts.save(accounts.Account(acc.email, "send", "fresh"))
    saved = server.update_draft(mail.Ref(**old["ref"]), new)
    assert saved["ref"]["uid"] == 2 and len(box.data["Drafts"]) == 1


def test_recovery_never_adopts_changed_draft_with_same_message_id(env, monkeypatch):
    acc, box = env
    roles(box)
    old = server.create_draft(acc.email, outbox.Letter(subject="old", text="old"))
    ref = mail.Ref(**old["ref"])
    new = outbox.Letter(subject="new", text="new", to=["owner@example.org"])
    append = box.append

    def interrupted(*args, **kwargs):
        append(*args, **kwargs)
        raise OSError("lost APPEND response")

    with monkeypatch.context() as patch:
        patch.setattr(box, "append", interrupted)
        with pytest.raises(OSError):
            server.update_draft(ref, new)
    raw = box.data["Drafts"][2]
    box.data["Drafts"][2] = raw.replace(b"owner@example.org", b"other@example.org")
    with pytest.raises(accounts.Problem):
        server.update_draft(ref, new)
    assert not box.data["Trash"] and len(box.data["Drafts"]) == 2
