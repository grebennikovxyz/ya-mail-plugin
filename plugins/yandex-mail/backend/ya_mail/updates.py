"""Advisory release checks. Never run installers or send mailbox data."""

import re
import sqlite3
import threading
import time
from contextlib import closing
from datetime import UTC, datetime

import httpx

from .accounts import database
from .plugin_catalog import catalog, channels_differ

RELEASES = "https://github.com/grebennikovxyz/ya-mail-plugin/releases"
LATEST = "https://api.github.com/repos/grebennikovxyz/ya-mail-plugin/releases/latest"
INTERVAL = 86400
AUTHOR_INTERVAL = 7 * 86400
CHANGES = {
    "0.9.2": [
        "В Dot и CLI можно один раз подтвердить письмо на привязанном телефоне, включая отправку новому адресату.",
        "Для подтверждения выделен отдельный домен ya-ma-approve.grebennikov.xyz без аналитики. Подключение ящика осталось на прежнем сайте.",
        "После 30 секунд на отмену Ya-Ma проверяет ответ SMTP и отдельно ищет копию в Отправленных по Message-ID.",
    ],
    "0.9.1": [
        "В Dots и других локальных чатах одного «Да» достаточно для ответа исходному отправителю без копий, если нет предупреждений об адресе.",
        "Перед отправкой Ya-Ma сверяет показанный черновик с сохранённым письмом, включая текст и вложения.",
        "На вопрос «Ушло?» агент может проверить очередь по точной ссылке на черновик. На отмену по-прежнему есть 30 секунд.",
    ],
    "0.9.0": [
        "Почтовый дежурный проверяет почту без модели и вызывает Codex по вашим правилам.",
        "По папке или метке можно получить список писем с именами вложений без загрузки текста.",
        "Добавлены чтение таблиц в Markdown и одноразовые локальные ссылки на вложения на 120 секунд.",
    ],
    "0.8.0": [
        "Добавлены настройки MCP для 14 клиентов и расширение Gemini CLI.",
        "Список писем для метки можно просмотреть, применить по частям и отменить.",
        "Добавлены сведения об установленном обновлении и сборка MCPB.",
    ],
}


def record_installation(prior_state):
    """Observe the local version on launch, never a version advertised by a registry."""
    current = installed()
    if not numbers(current):
        return
    try:
        with closing(catalog.database()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS author_reminder(
                id INTEGER PRIMARY KEY CHECK(id=1), version TEXT NOT NULL,
                pending INTEGER NOT NULL, shown INTEGER, enabled INTEGER NOT NULL DEFAULT 1)""")
            previous = db.execute("SELECT version FROM author_reminder").fetchone()
            if not previous:
                # Before 0.8.0 an existing installation stored only its first-launch marker.
                legacy = (
                    prior_state
                    and db.execute(
                        "SELECT 1 FROM preferences WHERE name='first_launch'"
                    ).fetchone()
                    is not None
                )
                db.execute(
                    "INSERT INTO author_reminder(id,version,pending) VALUES(1,?,?)",
                    (current, int(legacy)),
                )
            elif numbers(current) > numbers(previous[0]):
                db.execute(
                    "UPDATE author_reminder SET version=?,pending=enabled", (current,)
                )
    except (OSError, sqlite3.Error):
        pass  # Optional notifications must never block mail access.


def author_fields(*, enabled=None):
    """Claim one pending note across local interactive clients, including after restarts."""
    now = int(time.time())
    try:
        with closing(catalog.database()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if enabled is not None:
                db.execute(
                    "UPDATE author_reminder SET enabled=?,pending=CASE WHEN ? THEN pending ELSE 0 END",
                    (enabled, enabled),
                )
                return {"author_reminders": enabled}
            row = db.execute(
                """UPDATE author_reminder SET pending=0,shown=?
                   WHERE version=? AND enabled=1 AND pending=1 AND (shown IS NULL OR shown<=?)
                   RETURNING version""",
                (now, installed(), now - AUTHOR_INTERVAL),
            ).fetchone()
            if row:
                return {
                    "author_note": (
                        f"Почтовый плагин Ya-Ma (Yandex Mail) обновлён до {row[0]}. "
                        "Автор — Антон Гребенников. Другие плагины на "
                        "[Boosty](https://boosty.to/grebennikov.xyz)."
                    )
                }
    except (OSError, sqlite3.Error):
        if enabled is not None:
            from .accounts import Problem

            raise Problem("Не удалось сохранить настройку напоминаний.") from None
    return {}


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
