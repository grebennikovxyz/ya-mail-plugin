"""Advisory release checks. Never run installers or send mailbox data."""

import re
import sqlite3
import threading
import time
from datetime import UTC, datetime

import httpx

from .accounts import database
from .plugin_catalog import catalog, channels_differ

RELEASES = "https://github.com/grebennikovxyz/ya-mail-plugin/releases"
LATEST = "https://api.github.com/repos/grebennikovxyz/ya-mail-plugin/releases/latest"
INTERVAL = 86400


def installed():
    return catalog.installed()


def numbers(value):
    if isinstance(value, str) and re.fullmatch(
        r"(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})", value
    ):
        return tuple(map(int, value.split(".")))
    return ()


def fetch():
    response = httpx.get(LATEST, timeout=4.0, follow_redirects=False, trust_env=False)
    response.raise_for_status()
    release = response.json()
    tag = release["tag_name"]
    if (
        release["draft"]
        or release["prerelease"]
        or not tag.startswith("v")
        or not numbers(tag[1:])
    ):
        raise ValueError("Unexpected release metadata")
    return tag[1:]


def row(db):
    db.execute("INSERT OR IGNORE INTO release_checks(id) VALUES(1)")
    return db.execute("SELECT * FROM release_checks WHERE id=1").fetchone()


def state(db):
    entry = row(db)
    current = installed()
    latest = entry["latest"]
    available = bool(numbers(current) and numbers(latest) > numbers(current))
    return {
        "installed": current,
        "latest": latest,
        "available": available,
        "automatic_check": bool(entry["enabled"]),
        "last_success": datetime.fromtimestamp(entry["success"], UTC).isoformat()
        if entry["success"]
        else None,
        "check_failed": bool(entry["failed"]),
        "release_url": f"{RELEASES}/tag/v{latest}" if latest else RELEASES,
    }


def check(*, force=False):
    now = int(time.time())
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        entry = row(db)
        if not force and (
            not entry["enabled"] or 0 <= now - entry["attempt"] < INTERVAL
        ):
            return state(db)
        db.execute("UPDATE release_checks SET attempt=? WHERE id=1", (now,))
    try:
        latest = fetch()
    except (httpx.HTTPError, ValueError, KeyError, AttributeError, TypeError):
        with database() as db:
            db.execute(
                "UPDATE release_checks SET failed=1 WHERE id=1 AND attempt=?", (now,)
            )
            return state(db)
    with database() as db:
        db.execute(
            "UPDATE release_checks SET success=?, latest=?, failed=0 WHERE id=1 AND attempt=?",
            (now, latest, now),
        )
        return state(db)


def status(
    *, refresh=False, channel="", automatic=None, all_channels=False, scheduled=False
):
    """Present both interfaces with the same comparison and honor legacy opt-outs."""
    if automatic is False:
        # Turning checks off must not trigger a last outbound request.
        refresh = False
    with database() as db:
        legacy = state(db)
    if automatic is None and not legacy["automatic_check"]:
        automatic = False
    report = catalog.check_plugin_updates(False, channel, automatic)
    if report["automatic"] != legacy["automatic_check"]:
        legacy = configure(report["automatic"])
    source = report["installed_from"]
    if refresh or (scheduled and report["automatic"]):
        legacy = check(force=refresh)
        if all_channels or source != "unknown":
            # Reuse the one GitHub request, including its failure. Never issue a
            # second request to compensate for offline or invalid metadata.
            catalog.refresh(
                refresh, legacy["latest"] if not legacy["check_failed"] else False
            )
            report = catalog.check_plugin_updates(refresh=False)
    if source == "unknown":
        # Existing installations without channel metadata have always used GitHub.
        for row in report["channels"]:
            if row["channel"] == "github" and (
                legacy["last_success"] or legacy["check_failed"]
            ):
                row.update(
                    version=legacy["latest"],
                    last_success=legacy["last_success"],
                    failed=legacy["check_failed"],
                )
        return {
            **report,
            **legacy,
            "comparison_channel": "github",
            "channels_differ": channels_differ(report["channels"]),
            "update_available": legacy["available"],
        }
    selected = next(row for row in report["channels"] if row["channel"] == source)
    return {
        **report,
        "comparison_channel": source,
        "latest": selected["version"],
        "available": bool(report["update_available"]),
        "automatic_check": report["automatic"],
        "last_success": selected["last_success"],
        "check_failed": selected["failed"],
        "release_url": selected["url"],
    }


def start():
    def background():
        while True:
            try:
                status(scheduled=True, all_channels=True)
                with database() as db:
                    last = row(db)["attempt"]
                delay = (
                    min(INTERVAL, max(60, last + INTERVAL - time.time()))
                    if last
                    else INTERVAL
                )
            except (OSError, sqlite3.Error):
                delay = INTERVAL
            time.sleep(delay)

    threading.Thread(target=background, name="ya-mail-updates", daemon=True).start()


def configure(enabled):
    with database() as db:
        row(db)
        db.execute("UPDATE release_checks SET enabled=? WHERE id=1", (enabled,))
        return state(db)


def notice():
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        entry = row(db)
        data = state(db)
        if (
            entry["enabled"]
            and data["available"]
            and entry["notified"] != data["latest"]
        ):
            db.execute(
                "UPDATE release_checks SET notified=? WHERE id=1", (data["latest"],)
            )
            return {
                "installed": data["installed"],
                "available_version": data["latest"],
                "release_url": data["release_url"],
            }
    return None
