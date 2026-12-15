"""Count IMAP FETCH calls/rows on synthetic mail without opening a user profile."""

import json
import runpy
from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ya_mail import accounts, mail, server

TESTS = Path(__file__).resolve().parents[1] / "tests"


def measure():
    fixtures = runpy.run_path(str(TESTS / "conftest.py"))
    insert = runpy.run_path(str(TESTS / "test_conversations.py"))["insert"]
    box = fixtures["Box"]()
    acc = accounts.Account("cache@example.org", "read", "fixture")
    counts = Counter()
    fetch = box.fetch

    def trace(ids, fields):
        result = fetch(ids, fields)
        counts["calls"] += 1
        if "BODY.PEEK[]" in fields:
            raise AssertionError("Unexpected full body request")
        if "FLAGS" in fields:
            counts["summaries"] += len(result)
        elif "INTERNALDATE" in fields:
            counts["chronology"] += len(result)
        else:
            counts["identifiers"] += len(result)
        return result

    with (
        TemporaryDirectory() as profile,
        patch.object(accounts, "DATA", Path(profile)),
        patch.object(accounts, "vault", return_value=fixtures["Vault"]()),
        patch.object(server, "mailbox", lambda _: nullcontext(box)),
        patch.object(box, "fetch", trace),
    ):
        accounts.save(acc)
        root = insert((acc, box), 1)
        for uid in range(2, 251):
            insert((acc, box), uid, uid - 1)
        actions = {
            "thread": lambda: server.read_thread(root, limit=25),
            "search": lambda: server.search_messages(
                acc.email, mail.Filter(), "INBOX", limit=25
            ),
            "digest": lambda: server.reply_digest(acc.email, days=365),
        }
        report = {}
        for action, run in actions.items():
            report[action] = []
            for _ in range(2):
                counts.clear()
                response = run()
                rows = response["items" if action == "digest" else "messages"]
                report[action].append({"returned": len(rows), **counts})
        return report


if __name__ == "__main__":
    print(json.dumps(measure(), indent=2))
