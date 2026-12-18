import asyncio
import json
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

from mcp.shared.memory import create_connected_server_and_client_session
from ya_mail import accounts, cli, economy, server

ALLOWED = {
    "list_accounts",
    "list_folders",
    "list_labels",
    "count_messages",
    "search_message_ids",
    "search_email_ids",
    "search_messages",
    "read_message",
    "read_messages",
    "read_attachment",
    "get_message",
    "list_messages_by_label",
    "list_messages_in_folder",
    "read_thread",
    "read_threads",
    "mailbox_overview",
}


def test_restricted_mcp_forbids_writes_and_does_not_learn_or_refresh_exports(env):
    from ya_mail import readonly

    account, box = env
    box.add()
    root = {"account": account.email, "folder": "INBOX", "validity": 50, "uid": 1}
    with accounts.database() as db:
        db.execute("INSERT INTO memory_exports VALUES(?)", (account.email,))

    async def exercise():
        async with create_connected_server_and_client_session(readonly.mcp) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert set(tools) == ALLOWED
            assert all(t.annotations.readOnlyHint for t in tools.values())
            for action in [
                "send_email",
                "mail_learning",
                "poll_new",
                "download_attachment",
                "run_routing_rule",
                "route_attachments",
                "modify_messages",
            ]:
                assert (await client.call_tool(action, {})).isError
            for name, args in [
                ("list_accounts", {}),
                ("search_message_ids", {"account": account.email, "filters": {}}),
                ("search_messages", {"account": account.email, "filters": {}}),
                ("read_message", {"ref": root}),
                ("read_threads", {"refs": [root]}),
                ("mailbox_overview", {}),
            ]:
                result = await client.call_tool(name, args)
                assert not result.isError, result
                if name == "read_message":
                    data = json.loads(result.content[0].text)
                    assert "Заказ" in data["body"] and data["memory"] is None
            assert (
                await client.call_tool(
                    "search_messages",
                    {"account": account.email, "filters": {"modify": True}},
                )
            ).isError

    asyncio.run(exercise())
    assert not box.writable and not box.flags
    assert not list(accounts.DATA.rglob("*.jsonl"))
    with accounts.database() as db:
        assert not db.execute("SELECT count(*) FROM observed_uids").fetchone()[0]
        assert not db.execute("SELECT count(*) FROM contact_evidence").fetchone()[0]
        db.execute("DELETE FROM memory_exports")
    server.read_message(server.Ref(**root))
    with accounts.database() as db:
        assert db.execute("SELECT count(*) FROM observed_uids").fetchone()[0] == 1


def test_serve_read_starts_only_the_restricted_server(monkeypatch):
    from ya_mail import readonly

    started = []
    monkeypatch.setattr(sys, "argv", ["ya-mail", "serve-read"])
    monkeypatch.setattr(readonly.mcp, "run", lambda: started.append("restricted"))
    monkeypatch.setattr(server.mcp, "run", lambda: started.append("full"))
    monkeypatch.setattr(cli, "start_background", lambda: started.append("background"))
    cli.main()
    assert started == ["restricted"]


def test_economy_exec_ignores_normal_servers_and_does_not_fall_back(
    tmp_path, monkeypatch
):
    config = tmp_path / "config.toml"
    initial = '[mcp_servers.ordinary_mail]\ncommand="ya-mail"\nargs=["serve"]\n'
    config.write_text(initial, encoding="utf8")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(economy.shutil, "which", lambda name: str(tmp_path / "codex"))
    calls = []
    model = {"slug": "small-mini", "supported_reasoning_levels": [{"effort": "low"}]}

    def fake(args, **kw):
        if args[1:3] == ["debug", "models"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps({"models": [model]}))
        assert args[1] == "exec"
        calls.append(tuple(args))
        servers = tomllib.loads(config.read_text(encoding="utf8"))["mcp_servers"]
        assert "ordinary_mail" in servers
        if "--ignore-user-config" in args:
            servers.clear()
        overrides = [
            tomllib.loads(args[i + 1]) for i, v in enumerate(args) if v == "-c"
        ]
        for override in overrides:
            servers.update(override.get("mcp_servers", {}))
        assert set(servers) == {"ya_ma_read"}
        reader = servers["ya_ma_read"]
        assert reader["command"] == sys.executable and reader["args"] == [
            "-I",
            "-m",
            "ya_mail.cli",
            "serve-read",
        ]
        assert set(reader["enabled_tools"]) == ALLOWED and reader["required"]
        assert args[args.index("--sandbox") + 1] == "read-only"
        assert {"--ephemeral", "--strict-config"}.issubset(args)
        assert "--ignore-rules" not in args
        assert {"approval_policy": "never"} in overrides and {
            "web_search": "disabled"
        } in overrides
        disabled = {args[i + 1] for i, v in enumerate(args) if v == "--disable"}
        assert {
            "plugins",
            "apps",
            "hooks",
            "shell_tool",
            "unified_exec",
            "multi_agent",
            "multi_agent_v2",
            "computer_use",
            "mcp_connection_sharing",
        } <= disabled
        assert Path(kw["cwd"]).is_dir() and not list(Path(kw["cwd"]).iterdir())
        assert b"private prompt" in kw["input"] and "private prompt" not in str(args)
        return SimpleNamespace(returncode=2)

    monkeypatch.setattr(economy.subprocess, "run", fake)
    assert economy.launch("private prompt", False) == 2
    assert len(calls) == 1 and config.read_text(encoding="utf8") == initial
    assert economy.launch(None, True) == 0 and len(calls) == 1
