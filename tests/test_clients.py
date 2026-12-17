import json
import subprocess
import sys
from pathlib import Path

import pytest
from ya_mail import cli


def generate(monkeypatch, capsys, client, *options):
    monkeypatch.setattr(sys, "argv", ["ya-mail", "client-config", client, *options])
    cli.main()
    return capsys.readouterr().out


@pytest.mark.parametrize(
    ("client", "section", "extra"),
    [
        ("pi", "mcpServers", {}),
        ("gemini", "mcpServers", {}),
        ("cursor", "mcpServers", {"type": "stdio"}),
        ("copilot", "mcpServers", {"type": "stdio", "tools": ["*"]}),
        ("openhands", "mcpServers", {"transport": "stdio"}),
        ("kiro", "mcpServers", {}),
        ("droid", "mcpServers", {}),
        ("roo", "mcpServers", {}),
        ("junie", "mcpServers", {}),
        ("astrbot", "mcpServers", {}),
        ("amp", "amp.mcpServers", {}),
        ("nanobot", "tools", {}),
    ],
)
@pytest.mark.parametrize(
    ("flags", "mode"), [((), "serve-read"), (("--full",), "serve")]
)
def test_client_json(
    monkeypatch, capsys, tmp_path, client, section, extra, flags, mode
):
    python = str(tmp_path / "Моя почта" / "python.exe")
    monkeypatch.setattr(sys, "executable", python)
    config = json.loads(generate(monkeypatch, capsys, client, *flags))
    entry = {
        "command": python,
        "args": ["-I", "-m", "ya_mail.cli", mode],
        **extra,
    }
    servers = {"yandex-mail": entry}
    assert config == {
        section: {"mcpServers": servers} if client == "nanobot" else servers
    }
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("client", "root", "executable_key"),
    [("hermes", "mcp_servers", "command"), ("goose", "extensions", "cmd")],
)
@pytest.mark.parametrize(
    ("flags", "mode"), [((), "serve-read"), (("--full",), "serve")]
)
def test_yaml_for_existing_sections(
    monkeypatch, capsys, tmp_path, client, root, executable_key, flags, mode
):
    python = str(tmp_path / "Путь с пробелом #1" / "python.exe")
    monkeypatch.setattr(sys, "executable", python)
    lines = generate(monkeypatch, capsys, client, *flags).splitlines()
    assert lines[:2] == [f"{root}:", "  yandex-mail:"]
    # JSON literals are also YAML values. Verify quoting without requiring PyYAML.
    fields = {}
    for line in lines[2:]:
        assert line.startswith("    ")
        key, literal = line[4:].split(": ", 1)
        fields[key] = json.loads(literal)
    assert fields[executable_key] == python
    assert fields["args"] == ["-I", "-m", "ya_mail.cli", mode]
    if client == "goose":
        assert fields["type"] == "stdio"
        assert fields["enabled"] is True
        assert fields["name"] == "yandex-mail"
    assert not list(tmp_path.iterdir())


def test_generated_interpreter_can_start_outside_project(monkeypatch, capsys, tmp_path):
    config = json.loads(generate(monkeypatch, capsys, "astrbot"))
    entry = config["mcpServers"]["yandex-mail"]
    assert Path(entry["command"]).is_absolute()
    assert entry["command"] == sys.executable
    result = subprocess.run(
        [entry["command"], *entry["args"], "--help"],
        cwd=tmp_path,
        capture_output=True,
        timeout=30,
        check=True,
    )
    assert b"serve-read" in result.stdout
