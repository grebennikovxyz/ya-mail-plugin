(() => {
  "use strict";
  const $ = selector => document.querySelector(selector);
  const utf8 = new TextEncoder();
  const expired = "Срок запроса истёк. Проверьте статус в Ya-Ma.";
  const used = "Решение уже принято в этом браузере. Проверьте статус в Ya-Ma.";
  const invalid = "Не удалось проверить запрос. Откройте исходную ссылку из Ya-Ma.";
  // A 32-byte secret ends with four significant bits and two zero padding bits.
  const secret = /^[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]$/;
  const now = () => Date.now() / 1000;
  let generation = 0;
  let timer;

  function encode(bytes) {
    // Only short replies and 32-byte keys are encoded here.
    return btoa(String.fromCharCode(...bytes))
      .replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }

  function decode(text) {
    const binary = atob(text.replace(/-/g, "+").replace(/_/g, "/"));
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
    return bytes;
  }

  const importKey = raw => crypto.subtle.importKey(
    "raw", raw, "AES-GCM", false, ["encrypt", "decrypt"]
  );

  function params(id, direction, iv) {
    return {
      name: "AES-GCM", iv, tagLength: 128,
      additionalData: utf8.encode(`ya-ma/1/${id}/${direction}`),
    };
  }

  async function readRequest(key, id, box, kind) {
    if (typeof box !== "string" || box.length > 4 * 1024 * 1024 ||
        !/^[A-Za-z0-9_-]+$/.test(box)) throw Error();
    const bytes = decode(box);
    const plain = await crypto.subtle.decrypt(
      params(id, "request", bytes.subarray(0, 12)), key, bytes.subarray(12)
    );
    const data = JSON.parse(new TextDecoder("utf-8", {fatal: true}).decode(plain));
    if (data.kind !== kind || !Number.isSafeInteger(data.expires) ||
        typeof data.reply !== "string" || !secret.test(data.reply)) throw Error();
    if (kind === "review") {
      for (const field of ["digest", "from", "subject", "request_id", "message_id", "text"]) {
        if (typeof data[field] !== "string") throw Error();
      }
      for (const field of ["to", "cc", "bcc", "attachments", "warnings"]) {
        if (!Array.isArray(data[field]) ||
            !data[field].every(item => typeof item === "string")) throw Error();
      }
      if (!/^[a-f0-9]{64}$/.test(data.digest) || !data.from ||
          !(data.to.length || data.cc.length || data.bcc.length)) throw Error();
    }
    return data;
  }

  async function seal(key, id, response) {
    const iv = crypto.getRandomValues(new Uint8Array(12));
    const encrypted = await crypto.subtle.encrypt(
      params(id, "response", iv), key, utf8.encode(JSON.stringify(response))
    );
    const box = new Uint8Array(12 + encrypted.byteLength);
    box.set(iv);
    box.set(new Uint8Array(encrypted), 12);
    return encode(box);
  }

  async function relay(request) {
    const result = await fetch("./api", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify(request), redirect: "error", credentials: "omit",
      mode: "same-origin", cache: "no-store", referrerPolicy: "no-referrer",
      signal: AbortSignal.timeout(15000),
    });
    if (result.status !== 200) throw Error();
    return result.json();
  }

  // add() is atomic across tabs. Never overwrite a device key or retry a
  // decision, even if a reply reached the relay but its acknowledgement was lost.
  function storage(name, id, value) {
    return new Promise((resolve, reject) => {
      const open = indexedDB.open("ya-ma-approval", 1);
      open.onupgradeneeded = () => {
        open.result.createObjectStore("devices");
        open.result.createObjectStore("decisions").createIndex("expiry", "expires");
      };
      open.onerror = () => reject(open.error);
      open.onsuccess = () => {
        const db = open.result;
        try {
          const tx = db.transaction(name, "readwrite");
          const store = tx.objectStore(name);
          if (name === "decisions" && !value) {
            const sweep = store.index("expiry").openCursor(IDBKeyRange.upperBound(now()));
            sweep.onsuccess = () => {
              if (!sweep.result) return;
              sweep.result.delete();
              sweep.result.continue();
            };
          }
          const request = value ? store.add(value, id) : store.get(id);
          tx.oncomplete = () => resolve(request.result);
          tx.onabort = () => reject(tx.error);
        } catch (error) {
          reject(error);
        } finally {
          db.close();
        }
      };
    });
  }

  function show(title, status = "", error = "") {
    clearInterval(timer);
    $("#clock").hidden = true;
    $("#actions").replaceChildren();
    $("#content").replaceChildren();
    $("h1").textContent = title;
    $("[role=status]").textContent = status;
    $("[role=alert]").textContent = error;
    $("[role=alert]").hidden = !error;
  }

  function fail(message) {
    show("Запрос недоступен", "", message);
  }

  function add(parent, tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    parent.append(node);
    return node;
  }

  function review(data) {
    show("");
    add($("h1"), "span", "Тема письма", "caption");
    add($("h1"), "span", data.subject || "Без темы", "mail");
    const content = $("#content");
    const fields = add(content, "dl");
    for (const [label, values] of [
      ["От кого", [data.from]], ["Кому", data.to],
      ["Копия", data.cc], ["Скрытая копия", data.bcc],
    ]) {
      if (!values.length) continue;
      add(fields, "dt", label);
      const list = add(fields, "dd");
      for (const value of values) add(list, "div", value, "mail");
    }
    for (const warning of data.warnings) add(content, "p", warning, "notice mail");
    const body = add(content, "section");
    add(body, "h2", "Текст письма");
    add(body, "div", data.text || "Без текста", "mail");
    if (data.attachments.length) {
      const files = add(content, "section");
      add(files, "h2", "Вложения · " + data.attachments.length);
      const list = add(files, "ul");
      for (const file of data.attachments) add(list, "li", file, "mail");
    }
    const details = add(content, "details");
    add(details, "summary", "Данные для сверки");
    const ids = add(details, "dl");
    for (const [label, value] of [
      ["Запрос", data.request_id], ["Message-ID", data.message_id], ["SHA-256", data.digest],
    ]) {
      add(ids, "dt", label);
      add(ids, "dd", value);
    }
  }

  async function respond(key, id, data, decision, current) {
    const pairing = data.kind === "pair";
    show("Передаём решение…");
    $("h1").focus();
    try {
      const response = {kind: data.kind, expires: data.expires};
      if (pairing) {
        const raw = crypto.getRandomValues(new Uint8Array(32));
        const device = await importKey(raw);
        response.key = encode(raw);
        raw.fill(0);
        await storage("devices", id, device);
      } else {
        await storage("decisions", id, {expires: data.expires});
        response.digest = data.digest;
        response.decision = decision;
      }
      const box = await seal(key, id, response);
      if (!current()) return;
      if (now() >= data.expires) return fail(expired);
      const ack = await relay({op: "reply", id, secret: data.reply, box});
      if (!current()) return;
      if (ack.ok !== true) throw Error();
      if (pairing) {
        show("Ключ сохранён", "Проверьте результат привязки в личном терминале Ya-Ma.");
      } else {
        show(decision === "send" ? "Согласие передано" : "Отказ передан",
          "Проверьте статус письма в Ya-Ma.");
      }
    } catch (error) {
      if (!current()) return;
      if (error.name === "ConstraintError") return fail(used);
      show("Нет подтверждения", "", pairing
        ? "Проверьте привязку в терминале Ya-Ma. При необходимости создайте новую ссылку."
        : "Не удалось подтвердить получение решения. Проверьте статус в Ya-Ma перед новой попыткой.");
    }
  }

  function present(key, id, data, current) {
    const pairing = data.kind === "pair";
    if (pairing) {
      show("Привязка устройства", "В этом браузере вы сможете проверять письма и подтверждать их отправку.");
      add($("#content"), "p", "Продолжайте, только если сами создали эту ссылку в личном терминале Ya-Ma.", "notice");
      add($("#content"), "p", "Открывайте ссылки на письма в этом же браузере. Отозвать доступ можно в терминале.");
    } else {
      review(data);
    }
    function tick() {
      const left = Math.ceil(data.expires - now());
      if (left <= 0) return fail(expired);
      $("#clock").hidden = false;
      $("#clock").classList.toggle("urgent", left < 60);
      $("[role=timer]").textContent = Math.floor(left / 60) + ":" + String(left % 60).padStart(2, "0");
    }
    let chosen = false;
    function action(label, decision) {
      const button = add($("#actions"), "button", label);
      button.type = "button";
      button.onclick = event => {
        if (!event.isTrusted || chosen || !current()) return;
        if (now() >= data.expires) return fail(expired);
        chosen = true;
        respond(key, id, data, decision, current);
      };
    }
    if (pairing) {
      action("Привязать устройство");
    } else {
      action("Отменить", "cancel");
      action("Отправить", "send");
    }
    timer = setInterval(tick, 1000);
    tick();
  }

  async function start(fragment) {
    const version = ++generation;
    const current = () => generation === version;
    show("Проверяем ссылку…");
    try {
      if (location.origin !== "https://ya-ma-approve.grebennikov.xyz" ||
          window.top !== window || !isSecureContext || !crypto.subtle) throw Error();
      const pair = /^pair\.([a-f0-9]{32})\.([A-Za-z0-9_-]{43})$/.exec(fragment);
      const open = /^open\.([a-f0-9]{32})\.([a-f0-9]{32})$/.exec(fragment);
      if (!open && (!pair || !secret.test(pair[2]))) return fail("Откройте полную ссылку из Ya-Ma.");
      const id = pair ? pair[1] : open[2];
      const device = await storage("devices", pair ? id : open[1]);
      if (!current()) return;
      if (pair && device) return fail("Ключ уже сохранён. Проверьте привязку в терминале Ya-Ma.");
      if (open && !device) return fail("Откройте ссылку в браузере, который вы привязали к Ya-Ma.");
      const key = pair ? await importKey(decode(pair[2])) : device;
      const {box} = await relay({op: "get", id});
      const data = await readRequest(key, id, box, pair ? "pair" : "review");
      const decided = open && await storage("decisions", id);
      if (!current()) return;
      if (now() >= data.expires) return fail(expired);
      if (decided) return fail(used);
      present(key, id, data, current);
    } catch {
      if (current()) fail(invalid);
    }
  }

  function openLink() {
    const fragment = location.hash.slice(1);
    history.replaceState(null, "", location.pathname);
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", () => start(fragment), {once: true});
    } else {
      start(fragment);
    }
  }
  window.addEventListener("hashchange", openLink);
  window.addEventListener("pagehide", () => {
    generation++;
    fail("Откройте ссылку из Ya-Ma ещё раз.");
  });
  openLink();
})();
