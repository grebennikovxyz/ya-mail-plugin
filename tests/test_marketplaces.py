import hashlib
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize(
    "version,latest,ref,main,tag,expected",
    [
        ("0.8.0", "v0.6.0", "refs/heads/main", "new", None, "publish"),
        ("0.10.0", "v0.9.0", "refs/heads/main", "new", None, "publish"),
        ("0.8.0", "v0.8.0", "refs/heads/main", "new", "old", "sync"),
        ("0.8.0", "v0.6.0", "refs/heads/main", "new", "new", "publish"),
        ("0.8.0", "v0.6.0", "refs/tags/v0.8.0", "later", "new", "publish"),
        ("0.8.0", "v0.6.0", "refs/heads/main", "later", None, "skip"),
        ("0.8.0", "v0.6.0", "refs/heads/dev", "new", None, "skip"),
        ("0.8.0", "v0.6.0", "refs/pull/5/merge", "new", None, "skip"),
    ],
)
def test_release_decision(monkeypatch, version, latest, ref, main, tag, expected):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from release import decision

    assert decision(version, latest, ref, "new", main, tag) == expected


@pytest.mark.parametrize(
    "latest,ref,tag",
    [
        ("v0.9.0", "refs/heads/main", None),
        ("v0.6.0", "refs/heads/main", "unrelated"),
        ("v0.6.0", "refs/tags/v0.8.0", "unrelated"),
        ("v0.6.0", "refs/tags/v0.8.0", None),
        ("v0.6.0", "refs/tags/v0.7.0", "new"),
        ("v0.8.0", "refs/heads/main", None),
        ("v0.6.0-rc1", "refs/heads/main", None),
        ("", "refs/heads/main", None),
    ],
)
def test_release_refuses_unsafe_state(monkeypatch, latest, ref, tag):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from release import decision

    with pytest.raises(ValueError):
        decision("0.8.0", latest, ref, "new", "new", tag)


def test_release_uses_live_commit_of_annotated_tag(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import release

    monkeypatch.setenv("GITHUB_REPOSITORY", "grebennikovxyz/ya-mail-plugin")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("GITHUB_SHA", "checked")
    monkeypatch.setattr(release, "sync", lambda root: "0.8.0")

    def output(*args):
        if args[0] == "gh":
            return "v0.6.0"
        assert args[:3] == ("git", "ls-remote", "origin")
        return (
            "checked\trefs/heads/main\n"
            "object\trefs/tags/v0.8.0\n"
            "checked\trefs/tags/v0.8.0^{}"
        )

    monkeypatch.setattr(release, "output", output)
    release.main()
    assert capsys.readouterr().out.strip() == "publish"


def test_single_version_bump_and_release_checks(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "scripts"))
    import marketplaces as m

    for path in (
        *m.MANIFESTS,
        "pyproject.toml",
        m.PLUGIN / "backend/pyproject.toml",
        ".agents/plugins/marketplace.json",
        ".claude-plugin/marketplace.json",
    ):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / path, tmp_path / path)
    m.sync(tmp_path, new_version="7.2.4")
    gemini = json.loads((tmp_path / "gemini-extension.json").read_bytes())
    assert gemini["version"] == "7.2.4"
    assert gemini["mcpServers"]["yandex-mail"] == {
        "command": "node",
        "args": ["${extensionPath}/plugins/yandex-mail/launch.mjs", "serve"],
    }
    assert (root / "plugins/yandex-mail/launch.mjs").is_file()
    assert m.sync(tmp_path, tag="v7.2.4") == "7.2.4"
    with pytest.raises(ValueError, match="Tag"):
        m.sync(tmp_path, tag="v7.2.5")
    path = tmp_path / "n8n/package-lock.json"
    data = json.loads(path.read_bytes())
    data["packages"][""]["version"] = "7.2.3"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="Version mismatch"):
        m.sync(tmp_path)


def test_skill_retry_requires_exact_version_and_bytes(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "scripts"))
    import clawhub_release as c

    version = "0.5.1"
    file = c.ROOT / c.SKILL / "SKILL.md"
    item = {"path": "SKILL.md", "sha256": hashlib.sha256(file.read_bytes()).hexdigest()}
    response = {"version": {"version": version, "files": [item]}}
    monkeypatch.setattr(
        c.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout=json.dumps(response)),
    )
    assert c.skill_visible("clawhub", {}, "owner", version)
    assert not c.skill_visible("clawhub", {}, "owner", "0.5.2")
    item["sha256"] = "wrong"
    with pytest.raises(SystemExit, match="different content"):
        c.skill_visible("clawhub", {}, "owner", version)
    response.clear()
    response["publication"] = {"stage": "blocked"}
    with pytest.raises(SystemExit, match="blocked"):
        c.skill_visible("clawhub", {}, "owner", version)
