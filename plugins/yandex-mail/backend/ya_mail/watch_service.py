"""Explicit user-session startup for ya-mail watch, without a shell or elevation."""

import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path
from typing import Literal
from xml.sax.saxutils import escape

from . import accounts
from .accounts import Problem

_LABEL = accounts.SERVICE + ".watch"
_ARGS = ["-I", "-m", "ya_mail.cli", "watch", "run"]
_CONFLICT = "Имя автозапуска уже занято другой конфигурацией. Проверьте её вручную."
_HINT = (_LABEL + "\n").encode()


def _saved_codex():
    hint = accounts.DATA / "watch-codex.path"
    if hint.is_file() and not hint.is_symlink():
        raw = hint.read_bytes()
        if raw.startswith(_HINT):
            return Path(os.fsdecode(raw[len(_HINT) :]))
    return None


def _search_path():
    home = Path.home()
    dirs = [home / ".local/bin", home / ".cargo/bin", home / ".codex/bin"]
    if sys.platform == "win32":
        dirs.append(home / "AppData/Local/Microsoft/WindowsApps")
    else:
        dirs.extend(
            [
                Path("/usr/local/bin"),
                Path("/opt/homebrew/bin"),
                Path("/Applications/Codex.app/Contents/Resources"),
            ]
        )
    saved = _saved_codex()
    if (
        saved
        and saved.is_absolute()
        and saved.name in ("codex", "codex.exe")
        and saved.is_file()
    ):
        dirs.insert(0, saved.parent)
    paths = [str(p) for p in dirs if os.pathsep not in str(p) and p.is_dir()]
    paths.extend(p for p in os.get_exec_path() if os.path.isabs(p))
    return os.pathsep.join(dict.fromkeys(paths))


def prepare_path():
    """Restore only CLI search directories, never the installer's environment."""
    os.environ["PATH"] = _search_path()


def _run(*argv, allow=()):
    proc = subprocess.run(
        list(argv),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
        check=False,
    )
    if proc.returncode and proc.returncode not in allow:
        raise Problem(
            f"Не удалось выполнить {Path(argv[0]).name} {argv[1]} (код {proc.returncode})."
        )
    return proc


def _owned(path, expected):
    if path.is_symlink() or (path.exists() and path.read_bytes() != expected):
        raise Problem(_CONFLICT)
    return path.exists()


@contextmanager
def _provision(path, data, create):
    if not create:
        yield
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(data)
    try:
        yield
    except Exception:
        if _owned(path, data):
            path.unlink()
        raise


def _unix(action, python):
    mac = sys.platform == "darwin"
    if mac:
        path = Path.home() / "Library/LaunchAgents" / (_LABEL + ".plist")
        domain = f"gui/{os.getuid()}"
        target = f"{domain}/{_LABEL}"
        data = plistlib.dumps(
            {
                "Label": _LABEL,
                "ProgramArguments": [python, *_ARGS],
                "RunAtLoad": True,
                "KeepAlive": True,
                "ThrottleInterval": 30,
            }
        )
        manager = ["/bin/launchctl"]
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        if not base.is_absolute() or "$" in python:
            raise Problem("Нужны абсолютные пути без подстановки переменных.")
        path = base / "systemd/user" / (_LABEL + ".service")
        escaped = python.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
        data = (
            "[Unit]\nDescription=Ya-Ma watch\n\n[Service]\n"
            f'ExecStart="{escaped}" {" ".join(_ARGS)}\n'
            "Restart=on-failure\nRestartSec=30\n\n[Install]\nWantedBy=default.target\n"
        ).encode()
        manager = ["systemctl", "--user"]

    exists = _owned(path, data)
    name = _LABEL if mac else path.name
    if not exists and action != "install":
        return name, False
    if mac:
        state = _run(*manager, "print", target, allow=(113,))
        loaded = state.returncode == 0
        if loaded and (
            not exists
            or f"path = {path}"
            not in [x.strip() for x in state.stdout.decode().splitlines()]
        ):
            raise Problem(_CONFLICT)
    else:
        loaded_path = (
            _run(
                *manager, "show", "--property=FragmentPath", "--value", name, allow=(4,)
            )
            .stdout.decode()
            .strip()
        )
        if loaded_path and (not exists or loaded_path != str(path)):
            raise Problem(_CONFLICT)

    if action == "status":
        return name, loaded if mac else _run(
            *manager, "is-enabled", "--quiet", name, allow=(1,)
        ).returncode == 0
    if action == "install":
        with _provision(path, data, not exists):
            if mac:
                _run(*manager, "enable", target)
                if loaded:
                    _run(*manager, "kickstart", target)
                else:
                    _run(*manager, "bootstrap", domain, str(path))
            else:
                _run(*manager, "daemon-reload")
                _run(*manager, "enable", "--now", name)
    else:
        if mac:
            if loaded:
                _run(*manager, "bootout", target)
        else:
            _run(*manager, "disable", "--now", name)
        if _owned(path, data):
            path.unlink()
        if not mac:
            _run(*manager, "daemon-reload")
    return name, action == "install"


def _task_xml(raw):
    # schtasks can emit its UTF-16 declaration even on a byte-oriented pipe.
    if raw.lstrip().startswith(b"<?xml"):
        body = raw.partition(b"?>")[2]
        try:
            raw = body.decode()
        except UnicodeDecodeError:
            raw = body.decode("oem" if os.name == "nt" else "utf-8")
    return ET.fromstring(raw)


def _windows(action, python):
    system = Path(os.environ["SystemRoot"]) / "System32"
    raw = _run(str(system / "whoami.exe"), "/user", "/fo", "csv", "/nh").stdout
    found = re.search(rb'"(S-1-[0-9-]+)"\s*$', raw)
    if not found or "%" in python or '"' in python:
        raise Problem(
            "Проверьте текущего пользователя и путь к Python для планировщика."
        )
    sid = found[1].decode()
    name = f"{_LABEL}-{sid}"
    exe = str(system / "schtasks.exe")
    args = " ".join(_ARGS)
    task = _run(exe, "/Query", "/TN", name, "/XML", allow=(1,))
    exists = task.returncode == 0
    enabled = False
    if exists:
        root = _task_xml(task.stdout)
        enabled = root.findtext("./{*}Settings/{*}Enabled") != "false"
        actions = root.findall("./{*}Actions/*")
        if (
            root.findtext(".//{*}Description") != _LABEL
            or root.findtext(".//{*}Principal/{*}UserId") != sid
            or root.findtext(".//{*}Principal/{*}RunLevel", "LeastPrivilege")
            != "LeastPrivilege"
            or root.findtext(".//{*}Principal/{*}LogonType", "InteractiveToken")
            != "InteractiveToken"
            or len(actions) != 1
            or actions[0].findtext("{*}Command") != python
            or actions[0].findtext("{*}Arguments") != args
        ):
            raise Problem(_CONFLICT)

    if action == "install":
        if not exists:
            task = f"""<?xml version="1.0" encoding="UTF-16"?>
                <Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
                <RegistrationInfo><Description>{_LABEL}</Description></RegistrationInfo>
                <Triggers><LogonTrigger><UserId>{sid}</UserId></LogonTrigger></Triggers>
                <Principals><Principal id="User"><UserId>{sid}</UserId>
                <LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
                <Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
                <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
                <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
                <ExecutionTimeLimit>PT0S</ExecutionTimeLimit></Settings>
                <Actions Context="User"><Exec><Command>{escape(python)}</Command><Arguments>{args}</Arguments></Exec></Actions></Task>"""
            with tempfile.TemporaryDirectory() as tmp:
                xml = Path(tmp) / "watch.xml"
                xml.write_bytes(task.encode("utf-16"))
                _run(exe, "/Create", "/TN", name, "/XML", str(xml))
        elif not enabled:
            _run(exe, "/Change", "/TN", name, "/ENABLE")
        try:
            _run(exe, "/Run", "/TN", name)
        except (Problem, OSError, subprocess.TimeoutExpired):
            if not exists:
                # Recheck task ownership before rolling back this new registration.
                _windows("uninstall", python)
            raise
        return name, True
    if exists and action == "uninstall":
        _run(exe, "/End", "/TN", name, allow=(1,))
        _run(exe, "/Delete", "/TN", name, "/F")
        return name, False
    return name, enabled


def service(action: Literal["install", "uninstall", "status"]) -> dict:
    manager = {"win32": "task-scheduler", "linux": "systemd", "darwin": "launchd"}.get(
        sys.platform
    )
    if not manager or action not in ("install", "uninstall", "status"):
        raise Problem("Неизвестное действие или неподдерживаемая система автозапуска.")
    # Do not resolve symlinks: the virtual environment must stay active.
    python = sys.executable
    if not python or not Path(python).is_absolute() or not python.isprintable():
        raise Problem(
            "Для автозапуска нужен абсолютный путь к Python без управляющих символов."
        )
    try:
        windows = sys.platform == "win32"
        codex = shutil.which("codex.exe" if windows else "codex", path=_search_path())
        hint = accounts.DATA / "watch-codex.path"
        save = action == "install" and codex and not hint.exists()
        with _provision(hint, _HINT + os.fsencode(codex or ""), save):
            name, installed = (_windows if windows else _unix)(action, python)
        if action == "uninstall" and _saved_codex():
            hint.unlink()
        return {
            "manager": manager,
            "name": name,
            "installed": installed,
            "codex_available": bool(codex),
        }
    except (OSError, subprocess.TimeoutExpired, ET.ParseError, UnicodeError, KeyError):
        raise Problem(
            "Проверьте доступ к планировщику в сеансе текущего пользователя."
        ) from None
