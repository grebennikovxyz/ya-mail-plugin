"""Select a checked main commit or a matching explicit tag for GitHub Releases."""

import os
import subprocess

from marketplaces import ROOT, stable_version, sync

MAIN = "refs/heads/main"


def decision(version, latest, ref, commit, main, tagged):
    if ref == MAIN:
        if main != commit:
            return "skip"
    elif ref.startswith("refs/tags/"):
        if ref != f"refs/tags/v{version}" or tagged != commit:
            raise ValueError("The pushed tag must match the checked version and commit")
    else:
        return "skip"

    if not latest.startswith("v"):
        raise ValueError(f"Unexpected stable release tag: {latest!r}")
    if stable_version(version) < stable_version(latest[1:]):
        raise ValueError(f"Refusing to downgrade {latest} to v{version}")
    if latest == f"v{version}":
        if not tagged:
            raise ValueError(f"Published release {latest} has no tag")
        return "sync"
    if tagged and tagged != commit:
        raise ValueError(f"Tag v{version} already belongs to another commit")
    return "publish"


def output(*args):
    return subprocess.check_output(args, text=True).strip()


def main():
    version = sync(ROOT)
    tag = f"refs/tags/v{version}"
    latest = output(
        "gh",
        "api",
        f"repos/{os.environ['GITHUB_REPOSITORY']}/releases/latest",
        "--jq",
        ".tag_name",
    )
    # Resolve annotated tags to commits and check the live branch even on reruns.
    remote = output("git", "ls-remote", "origin", MAIN, tag, tag + "^{}")
    refs = {ref: sha for sha, ref in (line.split() for line in remote.splitlines())}
    print(
        decision(
            version,
            latest,
            os.environ["GITHUB_REF"],
            os.environ["GITHUB_SHA"],
            refs[MAIN],
            refs.get(tag + "^{}", refs.get(tag)),
        )
    )


if __name__ == "__main__":
    main()
