"""Build the portable plugin, MCP bundle and registry entry, plus Windows on request."""

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from marketplaces import sync

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "yandex-mail"
DIST = ROOT / "dist"
VERSION = sync(ROOT)
FILES = [
    "plugin.json",
    ".codex-plugin/plugin.json",
    "mcp.json",
    "launch.mjs",
    ".mcp.json",
    ".claude-plugin/plugin.json",
    "assets/ya-ma.png",
    "skills/yandex-mail/SKILL.md",
]


def backend_files():
    backend = PLUGIN / "backend"
    return [backend / "pyproject.toml", *sorted((backend / "ya_mail").glob("*.py"))]


def mcpb_package():
    """Publishable extension and Registry metadata bound to these exact bytes."""
    repository = "https://github.com/grebennikovxyz/ya-mail-plugin"
    homepage = "https://plugins.grebennikov.xyz/ya-ma/"
    description = "Search, read, draft and send mail with Yandex Mail or other IMAP and SMTP accounts."
    manifest = {
        "manifest_version": "0.3",
        "name": "yandex-mail",
        "display_name": "Ya-Ma",
        "version": VERSION,
        "description": description,
        "author": {"name": "Антон Гребенников"},
        "repository": {"type": "git", "url": repository},
        "homepage": homepage,
        "icon": "assets/ya-ma.png",
        "license": "Apache-2.0",
        "tools_generated": True,
        "server": {
            "type": "node",
            "entry_point": "launch.mjs",
            "mcp_config": {
                "command": "node",
                "args": ["${__dirname}/launch.mjs", "serve"],
            },
        },
    }
    path = DIST / f"yandex-mail-{VERSION}.mcpb"
    with ZipFile(path, "w") as archive:
        # Fixed timestamps keep the Registry checksum stable on a repeated build.
        archive.writestr(
            ZipInfo("manifest.json"),
            json.dumps(manifest, ensure_ascii=False, indent=2),
            ZIP_DEFLATED,
        )
        for source in (
            PLUGIN / "launch.mjs",
            PLUGIN / manifest["icon"],
            *backend_files(),
        ):
            name = source.relative_to(PLUGIN).as_posix()
            archive.writestr(ZipInfo(name), source.read_bytes(), ZIP_DEFLATED)
        for name in ("LICENSE", "NOTICE"):
            archive.writestr(ZipInfo(name), (ROOT / name).read_bytes(), ZIP_DEFLATED)

    server = {
        "$schema": "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json",
        "name": "io.github.grebennikovxyz/ya-mail-plugin",
        "title": "Ya-Ma",
        "description": description,
        "repository": {"url": repository, "source": "github"},
        "websiteUrl": homepage,
        "version": VERSION,
        "packages": [
            {
                "registryType": "mcpb",
                "identifier": f"{repository}/releases/download/v{VERSION}/{path.name}",
                "fileSha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "transport": {"type": "stdio"},
            }
        ],
    }
    (DIST / "server.json").write_text(
        json.dumps(server, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    print(path.name)


def runtime_files(archive, runtime, packages):
    for path in runtime.rglob("*"):
        rel = path.relative_to(runtime)
        if (
            rel.parts[0] in {"include", "libs", "Scripts"}
            or rel.parts[:2] == ("Lib", "site-packages")
            or "__pycache__" in rel.parts
            or path.suffix == ".pyc"
        ):
            continue
        if path.is_file():
            archive.write(path, "runtime/" + rel.as_posix())
    for path in packages.rglob("*"):
        rel = path.relative_to(packages)
        if (
            rel.parts[0] in {"Scripts", "bin"}
            or "__pycache__" in rel.parts
            or path.suffix == ".pyc"
            or path.name in {"direct_url.json", "uv_cache.json", "uv_build.json"}
        ):
            continue
        if path.is_file():
            archive.write(path, "runtime/Lib/site-packages/" + rel.as_posix())


def package(runtime=None):
    DIST.mkdir(exist_ok=True)
    name = f"yandex-mail-{VERSION}" + ("-windows-x64" if runtime else "")
    path = DIST / (name + ".zip")
    with tempfile.TemporaryDirectory() as tmp:
        packages = Path(tmp) / "packages"
        if runtime:
            if sys.platform != "win32" or not (runtime / "python.exe").is_file():
                raise SystemExit(
                    "Select a clean uv standalone Windows x64 runtime directory."
                )
            wheel = next(DIST.glob(f"grebennikov_ya_mail-{VERSION}-*.whl"))
            subprocess.run(
                [
                    "uv",
                    "pip",
                    "install",
                    "--python",
                    str(runtime / "python.exe"),
                    "--target",
                    str(packages),
                    "--cache-dir",
                    str(ROOT / ".cache/uv"),
                    "--only-binary",
                    ":all:",
                    str(wheel),
                ],
                check=True,
            )
        with ZipFile(path, "w", ZIP_DEFLATED) as archive:
            for f in FILES:
                if runtime and f == "launch.mjs":
                    continue
                content = (PLUGIN / f).read_bytes()
                if runtime and f in {"mcp.json", ".mcp.json"}:
                    config = json.loads(content)
                    for server in config["mcpServers"].values():
                        server["command"] = "./runtime/python.exe"
                        server["args"] = [
                            "-I",
                            "-B",
                            "-m",
                            "ya_mail.cli",
                            "serve",
                        ]
                    content = json.dumps(config, indent=2).encode()
                archive.writestr(f, content)
            if not runtime:
                for name in ("openclaw.plugin.json", "openclaw.js", "package.json"):
                    archive.write(PLUGIN / name, name)
                for source in backend_files():
                    archive.write(source, source.relative_to(PLUGIN).as_posix())
            readme = (ROOT / "README.md").read_text(encoding="utf-8")
            for guide in ("docs/clients.md", "docs/send-approval.md"):
                archive.write(ROOT / guide, guide)
            archive.writestr(
                "README.md", readme.replace("plugins/yandex-mail/assets/", "assets/")
            )
            for f in ("LICENSE", "NOTICE"):
                archive.write(ROOT / f, f)
            if runtime:
                runtime_files(archive, runtime, packages)
                for cmd in ("connect",):
                    archive.writestr(
                        cmd + ".cmd",
                        f'@echo off\r\n"%~dp0runtime\\python.exe" -I -B -m ya_mail.cli {cmd}\r\nif errorlevel 1 pause\r\n',
                    )
    print(path.name)


def clawhub_package():
    """ClawHub accepts one bundle manifest. Package the Claude-format entrypoint."""
    import io
    import tarfile

    path = DIST / f"yandex-mail-{VERSION}-clawhub.tgz"
    with tarfile.open(path, "w:gz", format=tarfile.USTAR_FORMAT) as archive:
        metadata = json.dumps(
            {"name": "yandex-mail", "version": VERSION, "license": "Apache-2.0"}
        ).encode()
        entry = tarfile.TarInfo("package/package.json")
        entry.size = len(metadata)
        archive.addfile(entry, io.BytesIO(metadata))
        for name in (
            ".claude-plugin/plugin.json",
            ".mcp.json",
            "launch.mjs",
            "assets/ya-ma.png",
            "skills/yandex-mail/SKILL.md",
        ):
            archive.add(PLUGIN / name, arcname="package/" + name, recursive=False)
        for source in backend_files():
            archive.add(
                source, arcname="package/" + source.relative_to(PLUGIN).as_posix()
            )
        for name in (
            "LICENSE",
            "NOTICE",
            "README.md",
            "docs/clients.md",
            "docs/send-approval.md",
        ):
            archive.add(ROOT / name, arcname="package/" + name, recursive=False)
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--windows-runtime", type=Path)
    args = parser.parse_args()
    package()
    clawhub_package()
    mcpb_package()
    if args.windows_runtime:
        package(args.windows_runtime.resolve())
    with (DIST / "SHA256SUMS.txt").open("w", encoding="utf-8", newline="\n") as sums:
        for path in sorted(DIST.iterdir()):
            if path.name == "server.json" or (
                VERSION in path.name
                and path.suffix in {".zip", ".whl", ".tgz", ".mcpb"}
            ):
                with path.open("rb") as f:
                    sums.write(
                        f"{hashlib.file_digest(f, 'sha256').hexdigest()}  {path.name}\n"
                    )
