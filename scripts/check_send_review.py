"""Exercise the mobile review page with synthetic data and no live network."""

import argparse
import base64
import json
import re
import secrets
import time
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from playwright.sync_api import expect, sync_playwright

SITE = "https://ya-ma-approve.grebennikov.xyz/ya-ma/approve/"
CATALOG = "https://plugins.grebennikov.xyz/ya-ma/approve/"
ROOT = Path(__file__).resolve().parents[1] / "deploy" / "send-review"
ASSETS = {"": "index.html", "app.js": "app.js", "style.css": "style.css"}
DEVICE = secrets.token_hex(16)
REVIEW = {
    "kind": "review",
    "from": "studio@example.org",
    "to": ["art@example.net", "Макетная мастерская <print@example.net>"],
    "cc": ["proof@example.net"],
    "bcc": ["archive@example.org"],
    "subject": "Макет каталога к печати",
    "text": "Добрый день!\n\nПроверьте, пожалуйста, обложку и корешок.\n"
    '<img src="https://external.invalid/pixel">',
    "attachments": ["Обложка.pdf", "Страницы " + "1234" * 20 + ".pdf"],
    "warnings": ["В письме есть скрытая копия."],
    "digest": "a3" * 32,
    "message_id": "<print-proof@example.org>",
    "request_id": "proof-001",
}


def encode(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode(text):
    assert re.fullmatch(r"[A-Za-z0-9_-]+", text)
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class Relay:
    """Intercept every request, including any unexpected navigation or image."""

    def __init__(self):
        self.boxes = {}
        self.requests = []
        self.unexpected = []
        self.fail_reply = False

    def route(self, route):
        req = route.request
        name = req.url.removeprefix(SITE).removeprefix(CATALOG)
        if req.method == "GET" and name in ASSETS:
            path = ROOT / ASSETS[name]
            if path.is_file():
                route.fulfill(path=path)
            else:
                route.fulfill(status=404, content_type="text/html", body="Missing page")
            return
        if (
            name == "api"
            and req.method == "POST"
            and req.headers.get("content-type") == "application/json"
            and "cookie" not in req.headers
            and "referer" not in req.headers
        ):
            body = req.post_data_json
            self.requests.append(body)
            if body.get("op") == "get":
                if body["id"] in self.boxes:
                    route.fulfill(json={"box": self.boxes[body["id"]]})
                else:
                    route.fulfill(status=404, json={"ok": False})
                return
            if body.get("op") == "reply":
                if self.fail_reply:
                    route.abort()
                else:
                    route.fulfill(json={"ok": True})
                return
        self.unexpected.append(req.resource_type)
        route.abort()

    def prepare(self, key, data, *, expires=None, tamper=False):
        self.id = DEVICE if data["kind"] == "pair" else secrets.token_hex(16)
        self.expires = expires or int(time.time()) + 600
        self.secret = secrets.token_urlsafe(32)
        payload = dict(data, expires=self.expires, reply=self.secret)
        iv = secrets.token_bytes(12)
        cipher = AESGCM(key).encrypt(
            iv,
            json.dumps(payload, ensure_ascii=False).encode(),
            f"ya-ma/1/{self.id}/request".encode(),
        )
        if tamper:
            cipher = cipher[:-1] + bytes([cipher[-1] ^ 1])
        self.boxes[self.id] = encode(iv + cipher)
        self.requests.clear()
        if data["kind"] == "pair":
            return SITE + f"#pair.{DEVICE}.{encode(key)}"
        return SITE + f"#open.{DEVICE}.{self.id}"

    def check_open(self, tabs=1):
        assert self.requests == [{"op": "get", "id": self.id}] * tabs
        assert not self.unexpected

    def response(self, key, tabs=1):
        *reads, reply = self.requests
        assert reads == [{"op": "get", "id": self.id}] * tabs
        assert reply == {
            "op": "reply",
            "id": self.id,
            "secret": self.secret,
            "box": reply["box"],
        }
        raw = decode(reply["box"])
        payload = AESGCM(key).decrypt(
            raw[:12], raw[12:], f"ya-ma/1/{self.id}/response".encode()
        )
        assert not self.unexpected
        return json.loads(payload)


def fits(page):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    for button in page.get_by_role("button").all():
        assert button.bounding_box()["height"] >= 44


def exercise(context, device, shots):
    relay = Relay()
    context.route("**/*", relay.route)
    errors = []
    context.on("weberror", lambda error: errors.append(error.error))
    page = context.new_page()
    status = page.get_by_role("status")

    def screenshot(name):
        if shots:
            shots.mkdir(parents=True, exist_ok=True)
            page.screenshot(
                path=shots / f"{device}-{name}.png", full_page=True, scale="css"
            )

    pairing_key = AESGCM.generate_key(bit_length=256)
    pair_url = relay.prepare(pairing_key, {"kind": "pair"})
    # A misplaced copy of the frontend must stop before opening storage or the API.
    page.goto(pair_url.replace(SITE, CATALOG))
    expect(page).to_have_url(CATALOG)
    expect(page.get_by_role("alert")).to_be_visible(timeout=2000)
    assert not relay.requests and not relay.unexpected
    assert page.evaluate("indexedDB.databases().then(items => items.length)") == 0
    # Alter only a padding bit: tolerant base64 decoders still return the same key.
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    page.goto(pair_url[:-1] + alphabet[alphabet.index(pair_url[-1]) + 1])
    expect(page).to_have_url(SITE)
    expect(page.get_by_role("alert")).to_be_visible(timeout=2000)
    assert not relay.requests

    page.goto(pair_url)
    expect(page).to_have_url(SITE)
    pair = page.get_by_role("button", name="Привязать устройство")
    expect(pair).to_be_visible()
    relay.check_open()
    fits(page)
    screenshot("pair")
    page.keyboard.press("Tab")
    expect(pair).to_be_focused()
    page.keyboard.press("Enter")
    expect(status).to_contain_text("терминал")
    response = relay.response(pairing_key)
    key = decode(response.pop("key"))
    assert len(key) == 32 and key != pairing_key
    assert response == {"kind": "pair", "expires": relay.expires}
    assert page.evaluate(
        """id => new Promise((resolve, reject) => {
          const open = indexedDB.open("ya-ma-approval");
          open.onerror = reject;
          open.onsuccess = () => {
            const db = open.result;
            const read = db.transaction("devices").objectStore("devices").get(id);
            read.onerror = reject;
            read.onsuccess = () => resolve(
              read.result instanceof CryptoKey && !read.result.extractable
            );
            db.close();
          };
        })""",
        DEVICE,
    )
    assert page.evaluate("!localStorage.length && !sessionStorage.length")
    assert not context.cookies()

    # A second visit must never replace the key saved by the original pairing.
    page.goto(pair_url)
    expect(page.get_by_role("alert")).to_be_visible()
    expect(pair).to_be_hidden()
    assert len([r for r in relay.requests if r["op"] == "reply"]) == 1
    page.close()
    page = context.new_page()
    status = page.get_by_role("status")
    send = page.get_by_role("button", name="Отправить")
    cancel = page.get_by_role("button", name="Отменить")
    alert = page.get_by_role("alert")
    review_url = relay.prepare(key, REVIEW)
    page.goto(review_url)
    expect(send).to_be_visible()
    expect(page.get_by_text("Тема письма", exact=True)).to_be_visible()
    relay.check_open()
    for field in (
        "from",
        "to",
        "cc",
        "bcc",
        "subject",
        "text",
        "attachments",
        "warnings",
    ):
        values = REVIEW[field]
        for value in values if isinstance(values, list) else [values]:
            expect(page.get_by_text(value, exact=True)).to_be_visible()
    assert not page.locator("img, iframe, a").count()
    assert page.evaluate("!localStorage.length && !sessionStorage.length")
    fits(page)
    screenshot("review")
    page.get_by_text("Данные для сверки").click()
    for field in ("request_id", "message_id", "digest"):
        expect(page.get_by_text(REVIEW[field], exact=True)).to_be_visible()
    fits(page)
    # A scripted DOM click is not an owner's action.
    send.evaluate("button => button.click()")
    expect(send).to_be_visible()
    relay.check_open()
    second = context.new_page()
    second.goto(review_url)
    expect(second.get_by_role("button", name="Отправить")).to_be_visible()
    relay.check_open(tabs=2)
    # Two quick taps and a second tab must still issue exactly one reply.
    send.dblclick()
    expect(status).to_contain_text("Ya-Ma")
    expect(send).to_be_hidden()
    expect(page.get_by_text(REVIEW["subject"])).to_be_hidden()
    second.get_by_role("button", name="Отменить").click()
    expect(second.get_by_role("alert")).to_be_visible()
    second.close()
    screenshot("accepted")
    assert relay.response(key, tabs=2) == {
        "kind": "review",
        "expires": relay.expires,
        "digest": REVIEW["digest"],
        "decision": "send",
    }

    page.set_viewport_size({"width": 320, "height": 650})
    page.emulate_media(color_scheme="dark")
    page.goto(
        relay.prepare(key, dict(REVIEW, warnings=[], cc=[], bcc=[], attachments=[]))
    )
    expect(cancel).to_be_visible()
    fits(page)
    screenshot("narrow")
    cancel.click()
    expect(status).to_contain_text("Ya-Ma")
    assert relay.response(key) == {
        "kind": "review",
        "expires": relay.expires,
        "digest": REVIEW["digest"],
        "decision": "cancel",
    }

    for url in (
        relay.prepare(key, REVIEW, tamper=True),
        relay.prepare(key, dict(REVIEW, bcc="invalid")),
        relay.prepare(key, REVIEW, expires=int(time.time()) - 1),
        SITE + f"#open.{DEVICE}.{'0' * 32}",
        SITE + f"#open.{'1' * 32}.{'2' * 32}",
        SITE + "#pair.invalid",
    ):
        page.goto(url)
        # Same-page hash changes may finish after WebKit's navigation event.
        expect(page).to_have_url(SITE)
        expect(alert).to_be_visible()
        expect(page.get_by_role("button")).to_have_count(0)
        assert REVIEW["subject"] not in page.content()
    assert not any(r["op"] == "reply" for r in relay.requests)

    page.goto(relay.prepare(key, REVIEW, expires=int(time.time()) + 3))
    expect(send).to_be_visible()
    expect(alert).to_contain_text("истёк", timeout=5000)
    expect(send).to_be_hidden()
    relay.check_open()

    relay.fail_reply = True
    url = relay.prepare(key, REVIEW)
    page.goto(url)
    expect(send).to_be_visible()
    send.click()
    expect(alert).to_contain_text("Ya-Ma")
    expect(send).to_be_hidden()
    assert relay.response(key)["decision"] == "send"
    page.goto(url)
    expect(page).to_have_url(SITE)
    expect(alert).to_contain_text("уже принято")
    expect(send).to_be_hidden()
    assert len([r for r in relay.requests if r["op"] == "reply"]) == 1
    assert not relay.unexpected and not errors, (relay.unexpected, errors)
    print(device, "OK")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    with sync_playwright() as pw:
        for engine, device in ((pw.chromium, "Pixel 7"), (pw.webkit, "iPhone 13")):
            with engine.launch() as browser:
                context = browser.new_context(
                    **pw.devices[device], locale="ru-RU", service_workers="block"
                )
                exercise(context, device, args.screenshots)
                context.close()


if __name__ == "__main__":
    main()
