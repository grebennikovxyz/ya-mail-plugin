"""Print local MCP configuration fragments without touching client profiles."""

import json
import sys
from pathlib import Path

CLIENTS = (
    "amp",
    "astrbot",
    "copilot",
    "cursor",
    "droid",
    "gemini",
    "goose",
    "hermes",
    "junie",
    "kiro",
    "nanobot",
    "openhands",
    "pi",
    "roo",
)


def register(actions):
    parser = actions.add_parser(
        "client-config",
        help="Напечатать настройки MCP для клиента без записи в профиль",
    )
    parser.add_argument("client", choices=CLIENTS)
    parser.add_argument(
        "--full",
        action="store_true",
        help="Подключить полный набор инструментов с правами ящика (по умолчанию только чтение)",
    )


def dispatch(args):
    # Resolving symlinks would bypass the virtual environment on POSIX.
    python = str(Path(sys.executable).absolute())
    argv = ["-I", "-m", "ya_mail.cli", "serve" if args.full else "serve-read"]
    server = {"command": python, "args": argv}

    if args.client in {"hermes", "goose"}:
        section = "mcp_servers"
        if args.client == "goose":
            section = "extensions"
            server = {
                "type": "stdio",
                "name": "yandex-mail",
                "enabled": True,
                "cmd": python,
                "args": argv,
                "env_keys": [],
                "envs": {},
                "timeout": 300,
            }
        print(f"{section}:\n  yandex-mail:")
        for key, value in server.items():
            # JSON literals keep path separators and quotes intact in YAML.
            print(f"    {key}: {json.dumps(value)}")
        return

    if args.client in {"copilot", "cursor"}:
        server["type"] = "stdio"
    if args.client == "copilot":
        server["tools"] = ["*"]
    if args.client == "openhands":
        server["transport"] = "stdio"
    section = "amp.mcpServers" if args.client == "amp" else "mcpServers"
    config = {section: {"yandex-mail": server}}
    if args.client == "nanobot":
        config = {"tools": config}
    print(json.dumps(config, indent=2))
