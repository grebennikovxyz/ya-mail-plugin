"""Service managers are external. Exercise the real files and command boundary."""

import os
import plistlib
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from ya_mail import accounts

LABEL = "org.grebennikov.ya-mail.watch"
SID = "S-1-5-21-123-456-789-1000"
ARGS = ["-I", "-m", "ya_mail.cli", "watch", "run"]


@pytest.fixture
def profile(tmp_path, monkeypatch):
    from ya_mail import watch_service

    def unexpected(*args, **kwargs):
        pytest.fail(f"unexpected command {args!r}")

    monkeypatch.setattr(subprocess, "run", unexpected)
    monkeypatch.setattr(accounts, "DATA", tmp_path)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "Путь & Venv" / "python.exe"))
    monkeypatch.setenv("SystemRoot", str(tmp_path / "Windows"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(watch_service.shutil, "which", lambda *a, **kw: None)
    return watch_service


def test_systemd_quotes_path_and_enables_only_current_user(
    profile, tmp_path, monkeypatch
):
    monkeypatch.setattr(sys, "platform", "linux")
    python = tmp_path / 'venv 50% & "x"' / "python"
    monkeypatch.setattr(sys, "executable", str(python))
    unit = tmp_path / "cfg/systemd/user" / f"{LABEL}.service"
    calls = []

    def systemctl(argv, **kw):
        assert Path(argv[0]).name == "systemctl" and argv[1] == "--user"
        assert not kw.get("shell")
        calls.append(argv[2:])
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(subprocess, "run", systemctl)
    result = profile.service("install")
    assert result["installed"] and not result["codex_available"]
    text = unit.read_text(encoding="utf-8")
    escaped = str(python).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    assert f'ExecStart="{escaped}" -I -m ya_mail.cli watch run\n' in text
    assert "WantedBy=default.target" in text
    assert ["daemon-reload"] in calls
    assert ["enable", "--now", unit.name] in calls
    assert profile.service("status")["installed"]
    assert not profile.service("uninstall")["installed"]
    assert ["disable", "--now", unit.name] in calls and not unit.exists()
    assert not profile.service("uninstall")["installed"]


def test_launch_agent_starts_in_gui_session_and_preserves_argv(
    profile, tmp_path, monkeypatch
):
    monkeypatch.setattr(sys, "platform", "darwin")
    agent = tmp_path / "Library/LaunchAgents" / f"{LABEL}.plist"
    target = f"gui/501/{LABEL}"
    calls = []

    def launchctl(argv, **kw):
        assert Path(argv[0]).name == "launchctl" and not kw.get("shell")
        calls.append(argv[1:])
        if argv[1] == "print":
            loaded = ["bootstrap", "gui/501", str(agent)] in calls
            return subprocess.CompletedProcess(
                argv, 0 if loaded else 113, f"\tpath = {agent}\n".encode(), b""
            )
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(subprocess, "run", launchctl)
    assert profile.service("install")["installed"]
    data = plistlib.loads(agent.read_bytes())
    assert data["Label"] == LABEL and data["RunAtLoad"]
    assert data["ProgramArguments"] == [sys.executable, *ARGS]
    assert profile.service("install")["installed"]
    assert calls.count(["bootstrap", "gui/501", str(agent)]) == 1
    assert not profile.service("uninstall")["installed"]
    assert ["bootout", target] in calls and not agent.exists()


def test_windows_task_is_user_scoped_non_elevated_and_reusable(profile, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    name = f"{LABEL}-{SID}"
    calls = []
    xml = b""

    def schedule(argv, **kw):
        nonlocal xml
        assert not kw.get("shell")
        if Path(argv[0]).name.lower() == "whoami.exe":
            return subprocess.CompletedProcess(argv, 0, f'"user","{SID}"'.encode(), b"")
        assert Path(argv[0]).name.lower() == "schtasks.exe"
        args = argv[1:]
        assert args[args.index("/TN") + 1] == name
        calls.append(args[0])
        if args[0] == "/Query":
            assert "/XML" in args
            return subprocess.CompletedProcess(argv, 0 if xml else 1, xml, b"")
        if args[0] == "/Create":
            assert "/F" not in args
            xml = Path(args[args.index("/XML") + 1]).read_bytes()
        if args[0] == "/Delete":
            xml = b""
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(subprocess, "run", schedule)
    assert profile.service("install")["installed"]
    root = ET.fromstring(xml)
    assert root.findtext(".//{*}LogonTrigger/{*}UserId") == SID
    assert root.findtext(".//{*}Principal/{*}UserId") == SID
    assert root.findtext(".//{*}LogonType") == "InteractiveToken"
    assert root.findtext(".//{*}RunLevel") == "LeastPrivilege"
    assert root.findtext(".//{*}Command") == sys.executable
    assert root.findtext(".//{*}Arguments") == " ".join(ARGS)
    assert root.findtext(".//{*}ExecutionTimeLimit") == "PT0S"
    assert profile.service("status")["installed"]
    # An exported task may carry a UTF-16 declaration on a byte-oriented pipe.
    xml = xml.decode("utf-16").encode("utf-8")
    assert profile.service("status")["installed"]
    root.find(".//{*}Settings").append(ET.fromstring("<Enabled>false</Enabled>"))
    xml = ET.tostring(root)
    assert not profile.service("status")["installed"]
    assert profile.service("install")["installed"]
    assert "/Change" in calls
    assert calls.count("/Create") == 1 and "/Run" in calls
    assert not profile.service("uninstall")["installed"]
    assert calls.index("/End") < calls.index("/Delete")
    xml = b"<Task><Actions/></Task>"
    for action in ("install", "uninstall"):
        with pytest.raises(accounts.Problem):
            profile.service(action)
    assert calls.count("/Delete") == calls.count("/Create") == 1


@pytest.mark.parametrize("action", ["install", "uninstall"])
def test_unrelated_unit_never_changed(profile, tmp_path, monkeypatch, action):
    monkeypatch.setattr(sys, "platform", "linux")
    unit = tmp_path / "cfg/systemd/user" / f"{LABEL}.service"
    unit.parent.mkdir(parents=True)
    unit.write_bytes(b"[Service]\nExecStart=/other\n")
    with pytest.raises(accounts.Problem):
        profile.service(action)
    assert unit.read_bytes() == b"[Service]\nExecStart=/other\n"


def test_installed_codex_survives_minimal_login_path(profile, tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    binary = tmp_path / "custom cli" / "codex"
    binary.parent.mkdir()
    binary.touch()
    monkeypatch.setattr(profile.shutil, "which", lambda *a, **kw: str(binary))
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, 0, b"", b""),
    )
    assert profile.service("install")["codex_available"]
    monkeypatch.setenv("PATH", str(tmp_path / "safe"))
    profile.prepare_path()
    assert str(binary.parent) in os.environ["PATH"].split(os.pathsep)
    assert str(tmp_path / "safe") in os.environ["PATH"].split(os.pathsep)


def test_bad_path_and_unknown_action_do_not_touch_manager(profile, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sys, "executable", "/usr/bin/python\nExecStart=/evil")
    with pytest.raises(accounts.Problem):
        profile.service("install")
    with pytest.raises(accounts.Problem):
        profile.service("unexpected")


def test_failed_bootstrap_does_not_leave_agent_for_next_login(
    profile, tmp_path, monkeypatch
):
    monkeypatch.setattr(sys, "platform", "darwin")

    def launchctl(argv, **kw):
        code = {"print": 113, "enable": 0, "bootstrap": 5}[argv[1]]
        return subprocess.CompletedProcess(argv, code, b"", b"PRIVATE")

    monkeypatch.setattr(subprocess, "run", launchctl)
    with pytest.raises(accounts.Problem) as error:
        profile.service("install")
    assert "PRIVATE" not in str(error.value)
    assert not (tmp_path / "Library/LaunchAgents" / f"{LABEL}.plist").exists()


def test_foreign_loaded_service_cannot_be_replaced(profile, tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")

    def systemctl(argv, **kw):
        assert argv[2] == "show"
        return subprocess.CompletedProcess(
            argv, 0, b"/etc/systemd/user/foreign.service\n", b""
        )

    monkeypatch.setattr(subprocess, "run", systemctl)
    with pytest.raises(accounts.Problem):
        profile.service("install")
    assert not (tmp_path / "cfg/systemd/user" / f"{LABEL}.service").exists()


def test_removal_is_independent_of_current_codex_location(
    profile, tmp_path, monkeypatch
):
    monkeypatch.setattr(sys, "platform", "linux")
    binary = tmp_path / "old" / "codex"
    binary.parent.mkdir()
    binary.touch()
    monkeypatch.setattr(profile.shutil, "which", lambda *a, **kw: str(binary))
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, 0, b"", b""),
    )
    assert profile.service("install")["installed"]
    binary.unlink()
    binary = tmp_path / "new" / "codex"
    binary.parent.mkdir()
    binary.touch()
    assert not profile.service("uninstall")["installed"]
    assert not (tmp_path / "watch-codex.path").exists()


def test_first_run_failure_does_not_leave_windows_task_or_cli_hint(
    profile, tmp_path, monkeypatch
):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        profile.shutil, "which", lambda *a, **kw: str(tmp_path / "codex.exe")
    )
    tasks = {}

    def schedule(argv, **kw):
        if Path(argv[0]).name.lower() == "whoami.exe":
            return subprocess.CompletedProcess(argv, 0, f'"user","{SID}"'.encode(), b"")
        name = argv[argv.index("/TN") + 1]
        if argv[1] == "/Query":
            return subprocess.CompletedProcess(
                argv, 0 if name in tasks else 1, tasks.get(name, b""), b""
            )
        if argv[1] == "/Create":
            tasks[name] = Path(argv[argv.index("/XML") + 1]).read_bytes()
        if argv[1] == "/Delete":
            del tasks[name]
        return subprocess.CompletedProcess(
            argv, 1 if argv[1] == "/Run" else 0, b"", b""
        )

    monkeypatch.setattr(subprocess, "run", schedule)
    with pytest.raises(accounts.Problem):
        profile.service("install")
    assert not tasks
    assert not (tmp_path / "watch-codex.path").exists()
