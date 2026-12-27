import hashlib
import json
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from zipfile import ZipFile

import pytest

ROOT = Path(__file__).resolve().parents[1]
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"][
    "version"
]
REPOSITORY = "https://github.com/grebennikovxyz/ya-mail-plugin"


@pytest.fixture(scope="module")
def release(tmp_path_factory):
    # Exercise the release command without touching the developer's dist or profiles.
    root = tmp_path_factory.mktemp("Ya Ma release")
    for folder in (
        "scripts",
        "plugins/yandex-mail",
        ".agents/plugins",
        ".claude-plugin",
    ):
        shutil.copytree(
            ROOT / folder, root / folder, ignore=shutil.ignore_patterns("__pycache__")
        )
    (root / "n8n").mkdir()
    (root / "docs").mkdir()
    for name in (
        "docs/clients.md",
        "docs/send-approval.md",
        "pyproject.toml",
        "gemini-extension.json",
        "LICENSE",
        "NOTICE",
        "README.md",
        "n8n/package.json",
        "n8n/package-lock.json",
    ):
        shutil.copyfile(ROOT / name, root / name)
    plugin = root / "plugins/yandex-mail"
    for name in (
        ".env",
        "backend/.env",
        "backend/ya_mail/profile.sqlite",
        "assets/private.json",
    ):
        (plugin / name).write_bytes(b"private")
    subprocess.run([sys.executable, "scripts/package.py"], cwd=root, check=True)
    return root / "dist"


def test_mcpb_contains_portable_node_launcher_and_only_distributable_files(release):
    with ZipFile(release / f"yandex-mail-{VERSION}.zip") as portable:
        assert (
            portable.read("docs/send-approval.md")
            == (ROOT / "docs/send-approval.md").read_bytes()
        )
    bundle = release / f"yandex-mail-{VERSION}.mcpb"
    assert bundle.is_file()
    plugin = ROOT / "plugins/yandex-mail"
    with ZipFile(bundle) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["version"] == VERSION
        assert manifest["author"]["name"]
        assert manifest["icon"] in archive.namelist()
        assert manifest["server"] == {
            "type": "node",
            "entry_point": "launch.mjs",
            "mcp_config": {
                "command": "node",
                "args": ["${__dirname}/launch.mjs", "serve"],
            },
        }
        assert archive.read("launch.mjs") == (plugin / "launch.mjs").read_bytes()
        assert (
            archive.read("backend/pyproject.toml")
            == (plugin / "backend/pyproject.toml").read_bytes()
        )
        for source in (plugin / "backend/ya_mail").glob("*.py"):
            assert archive.read("backend/ya_mail/" + source.name) == source.read_bytes()
        assert {"LICENSE", "NOTICE"} <= set(archive.namelist())
        assert not any(
            name.endswith((".env", ".sqlite", ".pyc", "private.json"))
            for name in archive.namelist()
        )


def test_registry_references_exact_tagged_bundle_and_verifiable_checksums(release):
    metadata = release / "server.json"
    assert metadata.is_file()
    server = json.loads(metadata.read_bytes())
    assert server["name"] == "io.github.grebennikovxyz/ya-mail-plugin"
    assert server["repository"] == {"url": REPOSITORY, "source": "github"}
    assert server["version"] == VERSION
    assert 0 < len(server["description"]) <= 100
    bundle = release / f"yandex-mail-{VERSION}.mcpb"
    assert server["packages"] == [
        {
            "registryType": "mcpb",
            "identifier": f"{REPOSITORY}/releases/download/v{VERSION}/{bundle.name}",
            "transport": {"type": "stdio"},
            "fileSha256": hashlib.sha256(bundle.read_bytes()).hexdigest(),
        }
    ]
    checksums = (release / "SHA256SUMS.txt").read_text("utf-8").splitlines()
    for path in (bundle, metadata):
        assert (
            f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}" in checksums
        )
