const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const html = fs.readFileSync(path.join(__dirname, "../templates/index.html"), "utf8");
const script = html.match(/<script\b[^>]*>([\s\S]*?)<\/script>/)[1];
const settle = () => new Promise(resolve => setImmediate(resolve));

function browser({ connectStatus = 200, messagesStatus = 200 } = {}) {
    let now = 0;
    let timerId = 0;
    let deliveredMessages = false;
    const timers = new Map();
    const requests = [];
    const sockets = [];
    const elements = new Map();
    const windowHandlers = new Map();
    function element() {
        return {
            children: [], dataset: {}, style: {}, value: "",
            listeners: new Map(),
            classList: { add() {}, remove() {}, toggle() {} },
            addEventListener(type, handler) { this.listeners.set(type, handler); },
            getBoundingClientRect: () => ({ bottom: 600 }),
            scrollHeight: 0, scrollTop: 0, clientHeight: 600,
            appendChild(child) { this.children.push(child); child.parent = this; },
            remove() { this.parent.children.splice(this.parent.children.indexOf(this), 1); }
        };
    }
    const location = { host: "console.test", href: "https://console.test/" };
    const context = vm.createContext({
        document: {
            getElementById(id) {
                if (!elements.has(id)) elements.set(id, element());
                return elements.get(id);
            },
            createElement: element, addEventListener() {}
        },
        window: {
            innerHeight: 600, location,
            addEventListener(type, handler) { windowHandlers.set(type, handler); }
        },
        localStorage: { getItem: () => null, setItem() {} },
        performance: { now: () => now },
        requestAnimationFrame: callback => callback(),
        ResizeObserver: class { observe() {} },
        WebSocket: class {
            constructor(url) { this.url = url; sockets.push(this); }
            close() { this.onclose?.(); }
            send(raw) { this.sent = JSON.parse(raw); }
        },
        fetch: async (url, options) => {
            requests.push({ url, options });
            const response = (status, body) => ({
                ok: status < 400, status, json: async () => body
            });
            if (url.endsWith("/connect")) return response(connectStatus, { session: "owned-session" });
            if (url.endsWith("/messages")) {
                if (messagesStatus !== 200) return response(messagesStatus);
                if (!deliveredMessages) {
                    deliveredMessages = true;
                    return response(200, { messages: ["fallback message"] });
                }
                return new Promise((resolve, reject) => {
                    options.signal.addEventListener("abort", () => reject(new Error("Aborted")), { once: true });
                });
            }
            return response(204);
        },
        setTimeout(callback, delay) { const id = ++timerId; timers.set(id, { callback, delay }); return id; },
        clearTimeout(id) { timers.delete(id); },
        AbortController, TextEncoder, URL, console
    });
    vm.runInContext(script, context);
    return {
        context, requests, sockets, elements, location, windowHandlers,
        setTime(value) { now = value; },
        messages() { return elements.get("console-content").children.map(line => line.textContent); },
        runTimer(delay) {
            const entry = [...timers].find(([, timer]) => timer.delay === delay);
            assert.ok(entry, `Expected a ${delay}ms timer`);
            timers.delete(entry[0]);
            entry[1].callback();
        },
        stop() { context.stopTransport(); }
    };
}

test("WebSocket remains primary and Clear preserves the five-second boundary", () => {
    const page = browser();
    page.sockets[0].onopen();
    page.context.logMessage("old");
    page.setTime(5000);
    page.context.logMessage("boundary");
    page.setTime(10000);
    page.sockets[0].onmessage({ data: "recent" });
    page.context.clearConsole();
    assert.deepEqual(page.messages(), ["boundary", "recent"]);
    assert.equal(page.requests.length, 0);
    page.stop();
});

test("WebSocket error falls back once, polls messages, and sends authenticated commands", async () => {
    const page = browser();
    page.sockets[0].onerror();
    page.sockets[0].onclose();
    await settle();
    assert.equal(page.requests.filter(request => request.url.endsWith("/connect")).length, 1);
    assert.ok(page.messages().includes("fallback message"));
    page.elements.get("command").value = "status";
    await page.context.sendCommand();
    const command = page.requests.find(request => request.url.endsWith("/command"));
    assert.equal(command.options.credentials, "same-origin");
    assert.equal(command.options.headers["X-RCON-Request"], "1");
    assert.equal(command.options.headers["X-RCON-Session"], "owned-session");
    assert.equal(JSON.parse(command.options.body).Message, "status");
    page.stop();
    await settle();
});

test("a stalled WebSocket automatically falls back after eight seconds", async () => {
    const page = browser();
    page.runTimer(8000);
    await settle();
    assert.ok(page.messages().includes("fallback message"));
    page.stop();
    await settle();
});

test("a lost login after container restart redirects to login", async () => {
    const page = browser({ connectStatus: 401 });
    page.sockets[0].onerror();
    await settle();
    assert.equal(page.location.href, "/login");
    page.stop();
});

test("login revocation while polling redirects to login", async () => {
    const page = browser({ messagesStatus: 401 });
    page.sockets[0].onerror();
    await settle();
    assert.equal(page.location.href, "/login");
    page.stop();
});

test("temporary upstream failures automatically reconnect without a button", async () => {
    const page = browser({ connectStatus: 503 });
    page.sockets[0].onerror();
    await settle();
    assert.equal(page.location.href, "https://console.test/");
    page.runTimer(5000);
    assert.equal(page.sockets.length, 2);
    assert.doesNotMatch(html, /id="reconnect"|reconnectBtn|onclick="reconnect\(\)"/);
    page.stop();
});

test("restoring the page from browser history reconnects automatically", () => {
    const page = browser();
    page.windowHandlers.get("pagehide")();
    page.windowHandlers.get("pageshow")({ persisted: true });
    assert.equal(page.sockets.length, 2);
    page.stop();
});

test("buttons work without inline handlers and Back rejects script URLs", () => {
    const page = browser();
    page.context.logMessage("old");
    page.setTime(6000);
    page.elements.get("clear").listeners.get("click")();
    assert.deepEqual(page.messages(), []);
    const back = page.elements.get("back-to-original_page");
    back.dataset.url = "javascript:alert(1)";
    back.listeners.get("click")();
    assert.equal(page.location.href, "https://console.test/");
    back.dataset.url = "https://example.test/";
    back.listeners.get("click")();
    assert.equal(page.location.href, "https://example.test/");
    page.stop();
});

test("hostile log content is escaped before JSON highlighting", () => {
    const page = browser();
    page.context.logMessage(JSON.stringify({ Message: '<img src=x onerror="alert(1)">' }));
    const line = page.elements.get("console-content").children.at(-1);
    assert.doesNotMatch(line.innerHTML, /<img|<script/);
    assert.match(line.innerHTML, /&lt;img/);
    page.stop();
});
