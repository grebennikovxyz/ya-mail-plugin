import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from conftest import accept_digest
from ya_mail import accounts, cli, mail, server


def test_labels_categories_and_trash(env, monkeypatch):
    acc, box = env
    box.add()
    ref = mail.Ref(account=acc.email, folder="INBOX", uid=1, validity=50)
    server.add_message_labels([ref], ["job"])
    assert server.search_messages(acc.email, mail.Filter(label="job"))["messages"]
    server.remove_message_labels([ref], ["job"])
    assert not server.search_messages(acc.email, mail.Filter(label="job"))["messages"]
    ctx = SimpleNamespace(elicit=AsyncMock(side_effect=accept_digest))
    move = box.move

    def mapped(ids, dest):
        move(ids, dest)
        return b"[COPYUID 50 1 1]"

    monkeypatch.setattr(box, "move", mapped)
    result = asyncio.run(
        server.move_messages([ref], ctx, folder="Archive", local_category="Заказы")
    )
    assert result["categorized"] == 1
    assert (
        server.search_messages(acc.email, mail.Filter(), folder="Archive")["messages"][
            0
        ]["local_category"]
        == "Заказы"
    )
    new = ref.model_copy(update={"folder": "Archive"})
    ctx.elicit.reset_mock()
    asyncio.run(server.delete_message(new, ctx))
    assert ctx.elicit.await_count == 1
    assert box.data["Trash"]


def test_never_guess_destination_for_category(env):
    acc, box = env
    box.add()
    ref = mail.Ref(account=acc.email, folder="INBOX", uid=1, validity=50)
    ctx = SimpleNamespace(elicit=AsyncMock(side_effect=accept_digest))
    result = asyncio.run(
        server.move_messages([ref], ctx, folder="Archive", local_category="Orders")
    )
    assert result["categorized"] == 0 and result["warning"]


def test_local_mcp_link_restricted(env):
    acc, box = env
    box.add()
    ref = mail.Ref(account=acc.email, folder="INBOX", uid=1, validity=50)
    with pytest.raises(accounts.Problem):
        server.create_attachment_link(ref, 1)
    assert "create_attachment_link" not in {
        t.name for t in asyncio.run(server.mcp.list_tools())
    }


def test_watch_cli_status_no_services(env, monkeypatch, capsys):
    import sys

    monkeypatch.setattr(sys, "argv", ["ya-mail", "watch", "status"])
    cli.main()
    assert '"pending": 0' in capsys.readouterr().out


def test_watch_real_stdio_tool_registration_names():
    from mcp.server.fastmcp import FastMCP

    local = FastMCP("isolated")
    server.register_local(local)
    names = {t.name for t in asyncio.run(local.list_tools())}
    assert {
        "control_mail_watch",
        "set_mail_watch",
        "mail_watch_status",
        "mail_watch_results",
        "create_attachment_link",
    } <= names
