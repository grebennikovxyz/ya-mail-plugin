import concurrent.futures
import io
import json
import sys
from contextlib import closing

import httpx
import pytest
from ya_mail import accounts, cli, delivery, plugin_catalog, server, updates
from ya_mail.plugin_catalog import catalog


@pytest.fixture(autouse=True)
def isolated_catalog(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("GREBENNIKOV_PLUGIN_CHANNEL", "unknown")
    monkeypatch.setattr(
        plugin_catalog, "urlopen", lambda *a, **kw: pytest.fail("unexpected request")
    )


@pytest.mark.parametrize("first", ["connect", "serve", "upgrade"])
def test_launch_classification_precedes_mail_database_and_requires_opt_in(
    first, monkeypatch
):
    requests = []

    def report(request, **kwargs):
        requests.append(json.loads(request.data))
        return io.BytesIO(b'{"accepted":true}')

    monkeypatch.setattr(plugin_catalog, "urlopen", report)
    monkeypatch.setattr(updates, "start", lambda: None)
    monkeypatch.setattr(cli.lazy_cli, "ensure_watch", lambda: None)
    monkeypatch.setattr(delivery, "recover", accounts.profiles)
    monkeypatch.setattr(server.mcp, "run", lambda: None)
    monkeypatch.setattr(cli.wizard, "terminal", accounts.profiles)
    if first == "upgrade":
        accounts.profiles()
    actions = [["connect", "--terminal"], ["serve"]]
    for command in reversed(actions) if first == "serve" else actions:
        monkeypatch.setattr(sys, "argv", ["ya-mail", *command])
        cli.main()
    visit = "a" * 32
    if first == "upgrade":
        assert (
            catalog.confirm_installation(True, visit)["status"]
            == "existing_or_unknown_install"
        )
        assert not requests
        return
    assert catalog.confirm_installation(False, visit)["status"] == "declined"
    instructions = catalog.confirm_installation(True)
    assert instructions["status"] == "visit_required"
    assert instructions["guide"] == "https://plugins.grebennikov.xyz/ya-mail-plugin/"
    assert requests == []
    assert catalog.confirm_installation(True, visit)["status"] == "reported"
    assert catalog.confirm_installation(True, visit)["status"] == "already_reported"
    assert len(requests) == 1
    assert set(requests[0]) == {"plugin", "event", "version", "channel", "visit"}


def test_publisher_scoped_clawhub_package_and_unscoped_skill():
    endpoints = {channel: url for channel, url, _ in catalog.sources()}
    assert endpoints["clawhub-plugins"].endswith(
        "/packages/%40grebennikovxyz%2Fyandex-mail"
    )
    assert endpoints["clawhub-skills"].endswith("/skills/ya-ma")


def test_clawhub_and_github_disagreement_is_consistent_across_interfaces(
    monkeypatch, capsys
):
    monkeypatch.setattr(catalog, "installed", lambda: "0.7.0")
    monkeypatch.setattr(updates, "fetch", lambda: "0.9.0")
    updates.check(force=True)
    with closing(catalog.database()) as db, db:
        db.executemany(
            "INSERT INTO releases VALUES(?,?,123,0)",
            [
                ("github", "0.9.0"),
                ("clawhub-plugins", "0.7.0"),
                ("clawhub-skills", "0.8.0"),
            ],
        )
    status = server.check_plugin_updates(refresh=False, channel="clawhub-plugins")
    assert status["guide"] == "https://plugins.grebennikov.xyz/ya-ma/"
    assert status["update_available"] is False and status["channels_differ"]
    assert "plugin_update" not in server.list_accounts()
    legacy = server.version_status()
    assert legacy["installed_from"] == "clawhub-plugins"
    assert legacy["available"] is False and legacy["latest"] == "0.7.0"
    assert legacy["release_url"].startswith("https://clawhub.ai/")
    monkeypatch.setattr(sys, "argv", ["ya-mail", "updates", "--off"])
    cli.main()
    disabled = json.loads(capsys.readouterr().out)
    assert disabled["latest"] == "0.7.0" and disabled["automatic_check"] is False
    assert server.version_status()["automatic_check"] is False
    assert server.check_plugin_updates(refresh=False)["automatic"] is False
    status = server.check_plugin_updates(
        refresh=False, channel="github", automatic=True
    )
    assert status["update_available"] and server.version_status()["available"]
    assert server.list_accounts()["plugin_update"]["version"] == "0.9.0"
    assert "plugin_update" not in server.list_accounts()


def test_legacy_disabled_setting_survives_upgrade():
    with accounts.database() as db:
        db.execute("INSERT INTO release_checks(id,enabled) VALUES(1,0)")
    assert server.check_plugin_updates(refresh=False)["automatic"] is False
    assert server.version_status()["automatic_check"] is False


def test_mcp_consent_requires_a_boolean_even_through_fastmcp():
    import asyncio

    from mcp.shared.memory import create_connected_server_and_client_session

    async def check():
        async with create_connected_server_and_client_session(server.mcp) as session:
            for invalid in ("yes", "false", 1):
                response = await session.call_tool(
                    "confirm_installation", {"consent": invalid}
                )
                assert response.isError
            assert not (
                await session.call_tool("confirm_installation", {"consent": False})
            ).isError

    asyncio.run(check())


def test_turning_updates_off_skips_network_and_keeps_consent_strict(monkeypatch):
    monkeypatch.setattr(
        updates, "fetch", lambda: pytest.fail("unexpected update request")
    )
    assert server.check_plugin_updates(automatic=False)["automatic"] is False
    catalog.record_launch(False)
    with pytest.raises(ValueError):
        catalog.confirm_installation("false", "a" * 32)


@pytest.mark.parametrize(
    "channel, external",
    [
        ("github-marketplace", "github"),
        ("clawhub-skills", "clawhub"),
        ("clawhub-plugins", "clawhub"),
    ],
)
def test_catalog_recognizes_installation_channel_names(monkeypatch, channel, external):
    requests = []

    def report(request, **kwargs):
        requests.append(json.loads(request.data))
        return io.BytesIO(b'{"accepted":true}')

    catalog.record_launch(False)
    monkeypatch.setattr(plugin_catalog, "urlopen", report)
    assert catalog.confirm_installation(True, "a" * 32, channel)["status"] == "reported"
    assert requests[0]["channel"] == external


def test_local_connection_without_browser(monkeypatch):
    opened = []
    monkeypatch.setattr(cli.wizard, "window", lambda: opened.append("local"))
    monkeypatch.setattr(sys, "argv", ["ya-mail", "connect", "--local"])
    cli.main()
    assert opened == ["local"]


def test_legacy_forced_refresh_also_updates_github_in_channel_list(monkeypatch):
    monkeypatch.setattr(updates, "fetch", lambda: "1.2.3")
    status = server.version_status(refresh=True)
    assert status["latest"] == "1.2.3"
    for report in (status, server.check_plugin_updates(refresh=False)):
        github = next(r for r in report["channels"] if r["channel"] == "github")
        assert github["version"] == "1.2.3"
        assert github["last_success"] == status["last_success"]


def test_failure_of_selected_channel_never_substitutes_another_release(monkeypatch):
    calls = []
    monkeypatch.setattr(updates, "fetch", lambda: calls.append("github") or "2.0.0")
    monkeypatch.setattr(catalog, "installed", lambda: "1.0.0")
    monkeypatch.setattr(
        catalog,
        "sources",
        lambda: iter(
            (
                ("github", "https://unused.example.org", "https://github.com/"),
                ("clawhub-plugins", "https://test.example.org", "https://clawhub.ai/"),
            )
        ),
    )

    def outage(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr(plugin_catalog, "urlopen", outage)
    with closing(catalog.database()) as db, db:
        db.execute("INSERT INTO releases VALUES('clawhub-plugins','1.1.0',123,0)")
    status = server.check_plugin_updates(channel="clawhub-plugins")
    assert calls == ["github"]
    assert status["latest"] == "1.1.0" and status["check_failed"]
    assert status["update_available"] is None and status["last_success"]
    assert "plugin_update" not in server.list_accounts()
    assert server.version_status()["latest"] == "1.1.0"


def test_shared_daily_check_one_notice_and_failed_refresh(monkeypatch):
    calls = []
    monkeypatch.setattr(updates, "installed", lambda: "0.9.9")
    monkeypatch.setattr(updates, "fetch", lambda: calls.append(1) or "0.10.0")
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(lambda _: updates.check(), range(4)))
    assert calls == [1]
    first = server.list_accounts()
    assert first["plugin_update"]["available_version"] == "0.10.0"
    assert "plugin_update" not in server.list_accounts()

    def offline():
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(updates, "fetch", offline)
    state = server.version_status(refresh=True)
    assert state["check_failed"] and state["available"] and state["last_success"]
    monkeypatch.setattr(updates, "installed", lambda: "0.10.0")
    assert not server.version_status()["available"]


def test_disable_and_stable_release_only(monkeypatch):
    assert not updates.configure(False)["automatic_check"]
    monkeypatch.setattr(
        updates, "fetch", lambda: (_ for _ in ()).throw(AssertionError("offline mode"))
    )
    assert not updates.check()["available"]
    assert updates.notice() is None
    with accounts.database() as db:
        assert updates.state(db)["latest"] is None
    assert not updates.numbers("1.5.0-rc.2")
    assert not updates.numbers("v9.0.0/elsewhere")


@pytest.mark.parametrize("version", ["0.8.0", "1.2.3"])
def test_author_note_uses_installed_version_and_boosty_link(monkeypatch, version):
    monkeypatch.setattr(server, "interactive", True)
    monkeypatch.setattr(catalog, "installed", lambda: "0.7.3")
    updates.record_installation(False)
    monkeypatch.setattr(catalog, "installed", lambda: version)
    updates.record_installation(True)

    assert server.version_status(direct_question=True)["author_note"] == (
        f"Почтовый плагин Ya-Ma (Yandex Mail) обновлён до {version}. "
        "Автор — Антон Гребенников. Другие плагины на "
        "[Boosty](https://boosty.to/grebennikov.xyz)."
    )


def test_author_card_only_for_installed_updates_once_per_seven_days(monkeypatch):
    clock = 1_800_000_000
    monkeypatch.setattr(updates, "fetch", lambda: "2.0.0")
    monkeypatch.setattr(updates.time, "time", lambda: clock)
    monkeypatch.setattr(server, "interactive", True)

    def start(version):
        monkeypatch.setattr(catalog, "installed", lambda: version)
        updates.record_installation(False)

    start("1.0.0")
    assert "author_note" not in server.list_accounts()
    start("1.0.1")
    assert "author_note" not in updates.status(scheduled=True)
    assert "author_note" not in server.list_accounts()
    assert "author_note" not in server.version_status()
    monkeypatch.setattr(server, "interactive", False)
    assert "author_note" not in server.list_accounts(direct_question=True)
    assert "author_note" not in server.version_status(direct_question=True)
    monkeypatch.setattr(server, "interactive", True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        reports = list(
            executor.map(lambda _: server.list_accounts(direct_question=True), range(4))
        )
    (note,) = [report["author_note"] for report in reports if "author_note" in report]
    assert "Антон Гребенников" in note and "https://boosty.to/grebennikov.xyz" in note
    assert "author_note" not in server.check_plugin_updates(False, direct_question=True)
    start("1.0.2")
    start("1.0.3")
    clock += 7 * 86400 - 1
    assert "author_note" not in server.version_status(direct_question=True)
    clock += 1
    assert "1.0.3" in server.version_status(direct_question=True)["author_note"]
    clock += 7 * 86400
    start("1.0.1")
    start("1.0.3")
    assert "author_note" not in server.list_accounts(direct_question=True)


def test_author_card_legacy_upgrade_and_local_opt_out(monkeypatch, capsys):
    monkeypatch.setattr(catalog, "installed", lambda: "0.8.0")
    catalog.record_launch(False)
    updates.record_installation(True)
    monkeypatch.setattr(server, "interactive", True)
    assert "author_note" in server.check_plugin_updates(False, direct_question=True)
    monkeypatch.setattr(sys, "argv", ["ya-mail", "updates", "--no-author"])
    cli.main()
    report = json.loads(capsys.readouterr().out)
    assert report["author_reminders"] is False and report["automatic_check"]
    monkeypatch.setattr(catalog, "installed", lambda: "0.9.0")
    updates.record_installation(True)
    assert "author_note" not in server.list_accounts(direct_question=True)
    monkeypatch.setattr(sys, "argv", ["ya-mail", "updates", "--author"])
    cli.main()
    assert json.loads(capsys.readouterr().out)["author_reminders"] is True


def test_whats_new_only_claims_pending_note_on_direct_question(monkeypatch, capsys):
    monkeypatch.setattr(catalog, "installed", lambda: "0.8.0")
    catalog.record_launch(False)
    updates.record_installation(True)
    monkeypatch.setattr(server, "interactive", True)
    monkeypatch.setattr(sys, "argv", ["ya-mail", "updates", "--off"])
    cli.main()
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["ya-mail", "updates"])
    cli.main()
    assert "author_note" not in json.loads(capsys.readouterr().out)
    assert "author_note" not in server.whats_new()
    result = server.whats_new(direct_question=True)
    assert result["installed"] == "0.8.0" and result["changes"]
    assert "boosty.to/grebennikov.xyz" in result["author_note"]
    assert "author_note" not in server.list_accounts(direct_question=True)
