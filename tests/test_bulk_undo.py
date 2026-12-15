import asyncio

import pytest
from test_workflows import approve, ref
from ya_mail import accounts, folders, mail, server


def step(a, key, ctx, undo=False):
    return asyncio.run(server.apply_bulk_labels(a.email, key, ctx, undo=undo))


def finish(a, key, ctx, undo=False):
    for _ in range(25):
        result = step(a, key, ctx, undo)
        if result["done"]:
            return result
    pytest.fail("job stalled")


@pytest.mark.parametrize("local", [True, False])
def test_undo_1000_preserves_originals_and_manual_changes(env, local):
    a, box = env
    if local:
        box.permanent = ()
    box.add()
    box.data["INBOX"] = dict.fromkeys(range(1, 1001), box.data["INBOX"][1])
    server.modify_messages([ref(a)], mail.Changes(add_labels=["keep", "old"]))
    key = server.preview_bulk_labels(a.email, mail.Filter(), ["keep"], ["old"])[
        "plan_id"
    ]
    box.add()
    ctx = approve()
    assert finish(a, key, ctx)["applied"] == 1000
    assert server.count_messages(a.email, mail.Filter(label="keep"))["total"] == 1000
    server.modify_messages([ref(a, 2)], mail.Changes(add_labels=["keep"]))
    assert finish(a, key, ctx, True)["done"]
    status = server.bulk_label_status(a.email, key)
    assert status["undo"] and status["counts"]["changed"] == 1
    assert status["counts"]["undone"] == 999
    assert server.count_messages(a.email, mail.Filter(label="keep"))["total"] == 2
    assert server.count_messages(a.email, mail.Filter(label="old"))["total"] == 1
    assert ctx.elicit.await_count == 2
    assert step(a, key, ctx)["undo"]
    assert ctx.elicit.await_count == 2


def test_undo_stops_future_pages_and_honors_folder_access(env):
    a, box = env
    box.add()
    box.data["INBOX"] = dict.fromkeys(range(1, 151), box.data["INBOX"][1])
    key = server.preview_bulk_labels(a.email, mail.Filter(), ["new"])["plan_id"]
    assert not step(a, key, approve())["done"]
    with pytest.raises(accounts.Problem):
        step(a, key, approve(False), True)
    folders.update(a.email, "INBOX", "/", "blocked", None)
    with pytest.raises(accounts.Problem):
        server.bulk_label_status(a.email, key)
    with pytest.raises(accounts.Problem):
        step(a, key, approve(), True)
    folders.update(a.email, "INBOX", "/", "inherit", "blocked")
    assert finish(a, key, approve(), True)["done"]
    assert not any(box.flags.values())
    assert step(a, key, approve())["applied"] == 100


def test_lost_store_response_never_grants_undo_ownership(env, monkeypatch):
    a, box = env
    box.add()
    key = server.preview_bulk_labels(a.email, mail.Filter(), ["x"])["plan_id"]
    original = box.add_flags

    def lost(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError("lost")

    with monkeypatch.context() as changes:
        changes.setattr(box, "add_flags", lost)
        with pytest.raises(OSError):
            step(a, key, approve())
    assert finish(a, key, approve())["done"]
    assert finish(a, key, approve(), True)["done"]
    assert server.bulk_label_status(a.email, key)["counts"]["uncertain"] == 1
    assert b"x" in box.flags[1]


def test_reconnected_mailbox_rejects_old_plan(env):
    a, box = env
    box.add()
    key = server.preview_bulk_labels(a.email, mail.Filter(), ["old"])["plan_id"]
    accounts.save(a)
    with pytest.raises(accounts.Problem):
        step(a, key, approve())
    assert not box.flags


def test_bulk_keeps_existing_local_tag_local_when_server_gains_keyword_support(env):
    a, box = env
    box.add()
    box.add()
    box.permanent = ()
    server.modify_messages([ref(a)], mail.Changes(add_labels=["private"]))
    box.permanent = (rb"\*",)
    key = server.preview_bulk_labels(a.email, mail.Filter(), ["private"])["plan_id"]
    assert finish(a, key, approve())["done"]
    assert b"private" not in box.flags.get(1, ())
    assert b"private" in box.flags[2]
    assert finish(a, key, approve(), True)["done"]
    assert not any(box.flags.values())
    assert server.count_messages(a.email, mail.Filter(label="private"))["total"] == 1


def test_reconnect_before_store_stops_the_batch(env, monkeypatch):
    a, box = env
    box.add()
    key = server.preview_bulk_labels(a.email, mail.Filter(), ["private"])["plan_id"]
    original = box.get_flags
    calls = 0

    def switched(ids):
        nonlocal calls
        calls += 1
        if calls == 2:
            accounts.save(accounts.Account(a.email, "read", "fixture"))
        return original(ids)

    monkeypatch.setattr(box, "get_flags", switched)
    with pytest.raises(accounts.Problem):
        step(a, key, approve())
    assert not any(box.flags.values())


def test_invalid_manual_edit_does_not_disown_original_change(env):
    a, box = env
    box.add()
    key = server.preview_bulk_labels(a.email, mail.Filter(), ["orders"])["plan_id"]
    finish(a, key, approve())
    with pytest.raises(accounts.Problem):
        server.modify_messages([ref(a), ref(a, 2)], mail.Changes(add_labels=["orders"]))
    assert finish(a, key, approve(), True)["counts"] == {"undone": 1}
    assert not any(box.flags.values())


def test_concurrent_external_change_cannot_be_claimed_by_plan(env, monkeypatch):
    a, box = env
    box.add()
    key = server.preview_bulk_labels(a.email, mail.Filter(), ["orders"])["plan_id"]
    original = box.get_flags
    calls = 0

    def edited(ids):
        nonlocal calls
        calls += 1
        if calls == 2:
            box.flags[1] = {b"orders"}
        return original(ids)

    monkeypatch.setattr(box, "get_flags", edited)
    with pytest.raises(accounts.Problem):
        step(a, key, approve())
    assert finish(a, key, approve(), True)["done"]
    assert box.flags[1] == {b"orders"}
