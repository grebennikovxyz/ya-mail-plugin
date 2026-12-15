import pytest
from ya_mail import accounts, folders, mail, routing, server


def test_receipt_records_exact_uids_and_requires_explicit_missing_decision(env):
    account, box = env
    for _ in range(4):
        box.add()
    del box.data["INBOX"][2]  # A pre-existing gap is not a missing batch member.
    page = server.poll_new(account.email, "work", limit=2, include_existing=True)
    receipt = page["receipt"]
    box.data["Orders"] = {17: box.data["INBOX"].pop(1)}
    box.data["INBOX"][2] = box.data["INBOX"][4]  # previously hidden, now visible
    retry = server.poll_new(account.email, "work", limit=20)
    assert [m["ref"]["uid"] for m in retry["messages"]] == [3]
    assert retry["receipt"] == receipt
    assert retry["missing_uids"] == [1]
    assert not server.acknowledge_batch(account.email, "work", receipt)["advanced"]
    with pytest.raises(accounts.Problem):
        server.acknowledge_batch(account.email, "work", receipt, skip_missing_uids=[2])
    assert server.acknowledge_batch(
        account.email, "work", receipt, skip_missing_uids=[1]
    )["advanced"]
    assert not server.acknowledge_batch(account.email, "work", receipt)["advanced"]
    assert [
        m["ref"]["uid"] for m in server.poll_new(account.email, "work")["messages"]
    ] == [4]


def test_missing_before_ack_without_retry_or_changed_validity_cannot_advance(env):
    account, box = env
    box.add()
    page = server.poll_new(account.email, "job", include_existing=True)
    box.validity += 1
    with pytest.raises(accounts.Problem, match="UIDVALIDITY"):
        server.acknowledge_batch(account.email, "job", page["receipt"])
    box.validity -= 1
    box.data["INBOX"].clear()
    result = server.acknowledge_batch(account.email, "job", page["receipt"])
    assert not result["advanced"] and result["missing_uids"] == [1]


def test_partial_fetch_blocks_ack_until_successful_replay(env, monkeypatch):
    account, box = env
    box.add()
    with monkeypatch.context() as m:
        m.setattr(box, "fetch", lambda *a, **kw: {})
        page = server.poll_new(account.email, "job", include_existing=True)
    assert page["missing_uids"] == [1] and page["messages"] == []
    assert not server.acknowledge_batch(account.email, "job", page["receipt"])[
        "advanced"
    ]
    retry = server.poll_new(account.email, "job")
    assert retry["missing_uids"] == [] and retry["receipt"] == page["receipt"]
    assert server.acknowledge_batch(account.email, "job", page["receipt"])["advanced"]


@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize("offline", [False, True])
def test_failed_initial_check_requires_explicit_recovery(
    env, monkeypatch, grouped, offline
):
    account, box = env
    scope = [server.MailboxScope(account=account.email, folders=["INBOX"])]

    def poll(include=False):
        if grouped:
            group = server.poll_mailboxes("daily", scope, include_existing=include)[
                "mailboxes"
            ][0]
            row = group if "error" in group else group["folders"][0]
            if "error" in row:
                raise accounts.Problem(row["error"])
            return row
        return server.poll_new(account.email, "daily", include_existing=include)

    def unavailable(*a, **kw):
        raise accounts.Problem("unavailable")

    with monkeypatch.context() as m:
        if offline:
            m.setattr(server, "mailbox", unavailable)
        else:
            m.setattr(box, "select_folder", unavailable)
        with pytest.raises(accounts.Problem, match="unavailable"):
            poll()
    box.add()
    with pytest.raises(
        accounts.Problem, match=r"\d{4}-\d\d-\d\d .*UTC.*include_existing"
    ):
        poll()
    assert [m["ref"]["uid"] for m in poll(True)["messages"]] == [1]


def test_legacy_pending_range_with_gap_is_never_auto_confirmed(env):
    account, box = env
    box.add()
    box.add()
    del box.data["INBOX"][1]
    with accounts.database() as db:
        db.execute(
            "INSERT INTO feeds VALUES(?,?,?,?,?,?,?)",
            (account.email, "INBOX", "daily", 50, 0, 2, "old"),
        )
    page = server.poll_new(account.email, "daily")
    assert page["receipt"] == "old" and page["legacy_gap"]
    assert not server.acknowledge_batch(account.email, "daily", "old")["advanced"]
    assert server.acknowledge_batch(
        account.email, "daily", "old", confirm_legacy_gap=True
    )["advanced"]


def test_blocked_origin_cannot_be_reused_in_calendar_request(env, monkeypatch):
    account, box = env
    box.data["Private"] = {}
    box.add("Private")
    ref = mail.Ref(account=account.email, folder="Private", uid=1, validity=50)
    deadline = routing.CalendarDeadline(
        account=account.email,
        calendar_id="work",
        start="2030-01-01T12:00:00+03:00",
        end="2030-01-01T13:00:00+03:00",
    )
    monkeypatch.setattr(routing, "store_files", lambda *a: None)
    server.route_attachments(ref, "42", "/orders", [], False, deadline)
    box.data["INBOX"][3] = box.data["Private"].pop(1)
    folders.update(account.email, "Private", "/", "blocked", None)
    moved = ref.model_copy(update={"folder": "INBOX", "uid": 3})
    for preview in (True, False):
        with pytest.raises(accounts.Problem) as exc:
            server.route_attachments(moved, "42", "/orders", [], preview, deadline)
        assert "Private" not in str(exc.value)
