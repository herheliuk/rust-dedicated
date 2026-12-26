const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const html = fs.readFileSync(path.join(__dirname, "../templates/index.html"), "utf8");
const script = html.match(/<script\b[^>]*>([\s\S]*?)<\/script>/)[1];
const settle = () => new Promise(resolve => setImmediate(resolve));

function browser({ connectStatus = 200, messagesStatus = 200, commandResponse, storage = new Map() } = {}) {
    let now = 0;
    let timerId = 0;
    let deliveredMessages = false;
    let resolvePendingPoll;
    let selection = null;
    const timers = new Map();
    const requests = [];
    const sockets = [];
    const openedTabs = [];
    const elements = new Map();
    const windowHandlers = new Map();
    function element() {
        return {
            children: [], dataset: {}, style: {}, value: "",
            listeners: new Map(), selectionStart: 0, selectionEnd: 0,
            classList: { add() {}, remove() {}, toggle() {} },
            addEventListener(type, handler) { this.listeners.set(type, handler); },
            setAttribute(name, value) { this[name] = value; },
            focus() {},
            showModal() { this.open = true; },
            close() { this.open = false; },
            setSelectionRange(start, end) { this.selectionStart = start; this.selectionEnd = end; },
            setRangeText(text, start, end) {
                this.value = this.value.slice(0, start) + text + this.value.slice(end);
                this.setSelectionRange(start + text.length, start + text.length);
            },
            getBoundingClientRect: () => ({ bottom: 600 }),
            scrollHeight: 0, scrollTop: 0, clientHeight: 600,
            appendChild(child) { this.children.push(child); child.parent = this; },
            contains(node) { return node === this || this.children.some(child => child.contains(node)); },
            replaceChildren(...children) { this.children = children; },
            remove() { this.parent.children.splice(this.parent.children.indexOf(this), 1); }
        };
    }
    const location = { host: "console.test", href: "https://console.test/" };
    const context = vm.createContext({
        document: {
            getElementById(id) {
                if (!elements.has(id)) {
                    const node = element();
                    if (id === "format-panel") node.hidden = true;
                    if (id === "startup-commands") node.defaultValue = "fps";
                    if (id === "scheduled-command-template") {
                        node.content = { firstElementChild: { cloneNode() {
                            const row = element();
                            const controls = new Map([
                                [".scheduled-command-text", element()],
                                [".scheduled-command-interval", element()],
                                [".remove-scheduled-command", element()]
                            ]);
                            row.querySelector = selector => controls.get(selector);
                            return row;
                        } } };
                    }
                    elements.set(id, node);
                }
                return elements.get(id);
            },
            createElement: element, addEventListener() {}
        },
        window: {
            innerHeight: 600, location,
            getSelection: () => selection,
            open(...args) { openedTabs.push(args); },
            addEventListener(type, handler) { windowHandlers.set(type, handler); }
        },
        localStorage: { getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value) },
        performance: { now: () => now },
        requestAnimationFrame: callback => callback(),
        ResizeObserver: class { observe() {} },
        WebSocket: class {
            static OPEN = 1;
            readyState = 0;
            constructor(url) { this.url = url; sockets.push(this); }
            open() { this.readyState = 1; this.onopen(); }
            close() { this.readyState = 3; this.onclose?.(); }
            commands = [];
            handoffStarted = false;
            send(raw) {
                if (raw === "switch_to_websocket") {
                    this.handoffStarted = true;
                    return;
                }
                this.sent = JSON.parse(raw);
                this.commands.push(this.sent.Message);
            }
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
                    return response(200, { messages: ["polling message"] });
                }
                return new Promise((resolve, reject) => {
                    resolvePendingPoll = messages => resolve(response(200, { messages }));
                    options.signal.addEventListener("abort", () => reject(new Error("Aborted")), { once: true });
                });
            }
            if (url.endsWith("/command")) {
                const status = await commandResponse?.(JSON.parse(options.body).Message);
                return response(status ?? 204);
            }
            return response(204);
        },
        setTimeout(callback, delay) { const id = ++timerId; timers.set(id, { callback, delay }); return id; },
        clearTimeout(id) { timers.delete(id); },
        AbortController, TextEncoder, URL, console
    });
    vm.runInContext(script, context);
    return {
        context, requests, sockets, openedTabs, elements, location, windowHandlers,
        completePoll(...messages) { resolvePendingPoll(messages); },
        selectConsoleText(text) {
            const node = elements.get("console-content");
            selection = text ? { anchorNode: node, focusNode: node, toString: () => text } : null;
        },
        setTime(value) { now = value; },
        messages() { return elements.get("console-content").children.map(line => line.textContent); },
        commands() {
            return requests.filter(request => request.url.endsWith("/command"))
                .map(request => JSON.parse(request.options.body).Message);
        },
        hasTimer(delay) { return [...timers.values()].some(timer => timer.delay === delay); },
        runTimer(delay) {
            const entry = [...timers].find(([, timer]) => timer.delay === delay);
            assert.ok(entry, `Expected a ${delay}ms timer`);
            timers.delete(entry[0]);
            entry[1].callback();
        },
        stop() { context.stopTransport(); }
    };
}

function addScheduledCommand(page, text, seconds) {
    page.elements.get("add-scheduled-command").listeners.get("click")();
    const row = page.elements.get("scheduled-command-list").children.at(-1);
    row.querySelector(".scheduled-command-text").value = text;
    row.querySelector(".scheduled-command-interval").value = String(seconds);
}

test("WebSocket takes over the polling session without aborting the outstanding request", async () => {
    const page = browser();
    assert.equal(page.requests[0].url, "/console/poll/connect");
    assert.equal(page.sockets.length, 0);
    await settle();
    assert.ok(page.messages().includes("polling message"));
    const poll = page.requests.at(-1);
    assert.equal(poll.url, "/console/poll/messages");
    assert.equal(poll.options.signal.aborted, false);
    assert.equal(page.elements.get("command").disabled, false);

    const socket = page.sockets[0];
    assert.equal(new URL(socket.url).searchParams.get("poll_session"), "owned-session");
    socket.open();
    await settle();
    assert.equal(socket.handoffStarted, true);
    assert.equal(poll.options.signal.aborted, false);
    assert.equal(page.requests.at(-1), poll);

    socket.onmessage({ data: "websocket message" });
    assert.ok(page.messages().includes("websocket message"));
    page.elements.get("command").value = "status";
    await page.context.sendCommand();
    assert.deepEqual(socket.sent, { Message: "status" });
    assert.equal(page.requests.at(-1), poll);

    page.completePoll();
    await settle();
    assert.equal(poll.options.signal.aborted, false);
    assert.equal(page.requests.at(-1), poll);

    page.stop();
    const disconnect = page.requests.at(-1);
    assert.equal(disconnect.url, "/console/poll/disconnect");
    assert.equal(disconnect.options.headers["X-RCON-Session"], "owned-session");
});

test("a poll can finish during the WebSocket handoff without starting another poll", async () => {
    const page = browser();
    await settle();
    const requestCount = page.requests.length;
    page.sockets[0].open();
    page.completePoll("final polling message");
    await settle();
    assert.ok(page.messages().includes("final polling message"));
    assert.equal(page.requests.length, requestCount);

    page.sockets[0].onmessage({ data: "later reply over WebSocket" });
    assert.ok(page.messages().includes("later reply over WebSocket"));
    page.stop();
});

test("Clear preserves the five-second boundary", async () => {
    const page = browser();
    await settle();
    page.sockets[0].open();
    page.context.logMessage("old");
    page.setTime(5000);
    page.context.logMessage("boundary");
    page.setTime(10000);
    page.sockets[0].onmessage({ data: "recent" });
    page.context.clearConsole();
    assert.deepEqual(page.messages(), ["boundary", "recent"]);
    page.stop();
});

test("a WebSocket error leaves polling active and commands authenticated", async () => {
    const page = browser();
    await settle();
    page.sockets[0].onerror();
    page.sockets[0].onclose();
    assert.equal(page.requests.filter(request => request.url.endsWith("/connect")).length, 1);
    assert.equal(page.requests.at(-1).options.signal.aborted, false);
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

test("a stalled WebSocket is closed after eight seconds while polling continues", async () => {
    const page = browser();
    await settle();
    page.runTimer(8000);
    assert.equal(page.sockets[0].readyState, 3);
    page.sockets[0].onopen();
    assert.equal(page.requests.at(-1).options.signal.aborted, false);
    page.stop();
    await settle();
});

test("polling sends a batch in order before switching to WebSocket", async () => {
    let completeCommand;
    const commandResponse = new Promise(resolve => { completeCommand = resolve; });
    const page = browser({ commandResponse: () => commandResponse });
    await settle();
    page.elements.get("command").value = 'status;; say "hello; world" ; fps';
    const sent = page.context.sendCommand();
    const command = page.requests.at(-1);
    const socket = page.sockets[0];
    socket.open();
    assert.equal(socket.handoffStarted, false);
    assert.equal(page.requests.at(-1), command);
    assert.equal(command.options.signal.aborted, false);
    assert.deepEqual(page.commands(), ["status"]);

    completeCommand();
    await sent;
    assert.deepEqual(page.commands(), ["status", 'say "hello; world"', "fps"]);
    assert.deepEqual(page.messages().filter(line => line.startsWith(">")), ["> status", '> say "hello; world"', "> fps"]);
    assert.equal(socket.handoffStarted, true);
    assert.equal(page.requests.at(-1).url, "/console/poll/command");
    page.stop();
});

test("startup settings default to fps and run saved commands only on the first connection", async () => {
    const storage = new Map();
    const page = browser({ storage });
    await settle();
    page.elements.get("settings").listeners.get("click")();
    const enabled = page.elements.get("startup-enabled");
    const startup = page.elements.get("startup-commands");
    assert.equal(enabled.checked, false);
    assert.equal(startup.value, "fps");
    enabled.checked = true;
    const message = "x".repeat(255);
    startup.value = `fps; say ${message} more; status`;
    page.elements.get("settings-form").listeners.get("submit")({ preventDefault() {} });
    assert.deepEqual(page.commands(), []);
    page.stop();

    const reopened = browser({ storage });
    await settle();
    const expected = ["fps", `say ${message}`, "say more", "status"];
    assert.deepEqual(reopened.commands(), expected);
    reopened.sockets[0].open();
    reopened.sockets[0].close();
    await settle();
    assert.deepEqual(reopened.commands(), expected);
    reopened.stop();
});

test("scheduled commands run directly and can include an explicit chat command", async () => {
    const storage = new Map();
    const page = browser({ storage });
    await settle();
    page.elements.get("settings").listeners.get("click")();
    addScheduledCommand(page, "status; fps", 13);
    const chat = String.raw`say "Welcome; server says \"hi\""`;
    addScheduledCommand(page, chat, 17);
    page.elements.get("settings-form").listeners.get("submit")({ preventDefault() {} });
    assert.deepEqual(page.commands(), []);

    page.runTimer(13000);
    await settle();
    assert.deepEqual(page.commands(), ["status", "fps"]);
    const socket = page.sockets[0];
    socket.open();
    page.runTimer(17000);
    await settle();
    page.runTimer(13000);
    await settle();
    assert.deepEqual(socket.commands, [chat, "status", "fps"]);

    page.windowHandlers.get("pagehide")();
    assert.equal(page.hasTimer(13000), false);
    assert.equal(page.hasTimer(17000), false);
    const reopened = browser({ storage });
    await settle();
    assert.deepEqual(reopened.commands(), []);
    assert.equal(reopened.hasTimer(13000), true);
    assert.equal(reopened.hasTimer(17000), true);
    reopened.stop();
});

test("legacy chat entries remain chat until edited into commands", async () => {
    const text = String.raw`status; read "C:\Rust"`;
    const storage = new Map([["rconStartupSettings", JSON.stringify({
        scheduledMessages: [{ text, seconds: 13 }]
    })]]);
    const page = browser({ storage });
    await settle();
    page.runTimer(13000);
    await settle();
    const chat = String.raw`say "status; read \"C:\\Rust\""`;
    assert.deepEqual(page.commands(), [chat]);

    page.elements.get("settings").listeners.get("click")();
    const row = page.elements.get("scheduled-command-list").children[0];
    const input = row.querySelector(".scheduled-command-text");
    assert.equal(input.value, chat);
    input.value = "status";
    page.elements.get("settings-form").listeners.get("submit")({ preventDefault() {} });
    page.runTimer(13000);
    await settle();
    assert.deepEqual(page.commands(), [chat, "status"]);
    page.stop();
});

test("removing a scheduled command cancels a send waiting behind another command", async () => {
    let completeCommand;
    const commandResponse = new Promise(resolve => { completeCommand = resolve; });
    const page = browser({ commandResponse: () => commandResponse });
    await settle();
    const openSettings = page.elements.get("settings").listeners.get("click");
    const saveSettings = () => page.elements.get("settings-form").listeners.get("submit")({ preventDefault() {} });
    openSettings();
    addScheduledCommand(page, "say Welcome", 13);
    saveSettings();

    page.elements.get("command").value = "status";
    const sent = page.context.sendCommand();
    page.runTimer(13000);
    openSettings();
    const row = page.elements.get("scheduled-command-list").children[0];
    row.querySelector(".remove-scheduled-command").listeners.get("click")();
    saveSettings();
    completeCommand();
    await sent;
    await settle();
    assert.deepEqual(page.commands(), ["status"]);
    assert.equal(page.hasTimer(13000), false);
    page.stop();
});

test("hiding command lines applies to existing and future sends and preserves console replies", async () => {
    const storage = new Map();
    const page = browser({ storage });
    await settle();
    const socket = page.sockets[0];
    socket.open();
    const command = page.elements.get("command");
    command.value = "status";
    await page.context.sendCommand();

    page.elements.get("settings").listeners.get("click")();
    page.elements.get("hide-command-echoes").checked = true;
    page.elements.get("settings-form").listeners.get("submit")({ preventDefault() {} });
    command.value = "fps";
    await page.context.sendCommand();
    socket.onmessage({ data: "server reply" });
    const consoleContent = page.elements.get("console-content");
    assert.match(html, /\[data-hide-command-echoes="true"\] \.command-echo\{display:none\}/);
    assert.equal(consoleContent.dataset.hideCommandEchoes, "true");
    assert.deepEqual(consoleContent.children.filter(line => line.className.includes("command-echo"))
        .map(line => line.textContent), ["> status", "> fps"]);
    assert.equal(consoleContent.children.at(-1).className, "console-line");
    assert.equal(consoleContent.children.at(-1).textContent, "server reply");
    page.stop();

    const reopened = browser({ storage });
    assert.equal(reopened.elements.get("console-content").dataset.hideCommandEchoes, "true");
    reopened.stop();
});

test("a failed polling command stops the batch without replaying it on reconnect", async () => {
    const page = browser({ commandResponse: command => command === "status" ? 503 : 204 });
    await settle();
    page.elements.get("command").value = "fps; status; say hello";
    await page.context.sendCommand();
    assert.deepEqual(page.commands(), ["fps", "status"]);
    assert.ok(page.messages().some(line => line.includes("after 1 of 3 commands")));
    page.runTimer(5000);
    await settle();
    assert.deepEqual(page.commands(), ["fps", "status"]);
    page.stop();
});

test("the picker is say-only and sends literal emoji codes and color tags", async () => {
    const page = browser();
    await settle();
    const command = page.elements.get("command");
    const toggle = page.elements.get("format-toggle").listeners.get("click");
    const emoji = page.elements.get("emoji-list").children;
    const preview = page.elements.get("chat-preview-content");
    assert.equal(emoji.length, 24);
    assert.equal(emoji[4].textContent, "😄");

    command.value = "status :happy:";
    command.listeners.get("input")();
    assert.equal(preview.children.length, 0);
    toggle();
    assert.equal(command.value, "status :happy:; say ");
    assert.equal(page.elements.get("format-fields").disabled, false);
    assert.equal(preview.children.length, 0);

    command.value = "fps;say";
    command.setSelectionRange(command.value.length, command.value.length);
    command.listeners.get("input")();
    assert.equal(page.elements.get("format-fields").disabled, false);
    emoji[4].listeners.get("click")();
    assert.equal(command.value, "fps;say :happy:");
    assert.equal(preview.children[0].children[0].textContent, "😄");
    assert.equal(page.elements.get("format-panel").hidden, false);
    emoji[21].listeners.get("click")();
    assert.equal(command.value, "fps;say :happy::wave:");

    page.elements.get("chat-color").value = "#b51a00";
    page.elements.get("apply-color").listeners.get("click")();
    assert.equal(command.value, "fps;say <color=#b51a00>:happy::wave:</color>");
    assert.equal(preview.children[0].children[0].style.color, "#b51a00");
    assert.equal(page.elements.get("format-panel").hidden, false);
    page.elements.get("chat-color").value = "#ffcc44";
    page.elements.get("apply-color").listeners.get("click")();
    assert.equal(command.value, "fps;say <color=#ffcc44>:happy::wave:</color>");
    const socket = page.sockets[0];
    socket.open();
    await page.context.sendCommand();
    assert.deepEqual(socket.commands, ["fps", "say <color=#ffcc44>:happy::wave:</color>"]);
    assert.equal(preview.children.length, 0);
    page.stop();
});

test("opening the picker adds say to empty slots and reuses an existing chat command", async () => {
    const page = browser();
    await settle();
    const command = page.elements.get("command");
    const toggle = page.elements.get("format-toggle").listeners.get("click");
    for (const [draft, expected] of [
        ["", "say "],
        ["fps;  ", "fps; say "],
        ["fps; say", "fps; say "],
        ["fps; say hello", "fps; say hello"],
        ['server.description "unfinished', 'server.description "unfinished']
    ]) {
        command.value = draft;
        command.setSelectionRange(draft.length, draft.length);
        toggle();
        assert.equal(command.value, expected);
        toggle();
    }
    page.stop();
});

test("the picker defaults to gray and remembers the five most recent sent chat colors", async () => {
    assert.match(html, /id="chat-color" value="#808080"/);
    const storage = new Map();
    const page = browser({ storage });
    await settle();
    const command = page.elements.get("command");
    const colors = ["#aabbcc", "#123456", "#234567", "#345678", "#456789", "#567890"];
    command.value = colors.map(color => `say <color=${color}>hello</color>`).join("; ");
    command.value += "; status <color=#ffffff>not chat</color>; say <color=#AABBCC>hello again</color>";
    await page.context.sendCommand();
    const expected = [colors[0], ...colors.slice(2).reverse()];
    assert.deepEqual(page.elements.get("recent-color-list").children.map(button => button.title), expected);
    page.stop();

    const reopened = browser({ storage });
    await settle();
    const swatches = reopened.elements.get("recent-color-list");
    assert.deepEqual(swatches.children.map(button => button.title), expected);
    const draft = reopened.elements.get("command");
    draft.value = "say hello again";
    draft.setSelectionRange(draft.value.length, draft.value.length);
    reopened.elements.get("format-toggle").listeners.get("click")();
    swatches.children.at(-1).listeners.get("click")();
    assert.equal(draft.value, `say <color=${colors[2]}>hello again</color>`);
    assert.deepEqual(swatches.children.map(button => button.title), expected);
    reopened.sockets[0].open();
    await reopened.context.sendCommand();
    assert.deepEqual(swatches.children.map(button => button.title), [colors[2], ...expected.slice(0, -1)]);
    reopened.stop();
});

test("long chat previews and sends split messages with intact color tags and emoji codes", async () => {
    const page = browser();
    await settle();
    const command = page.elements.get("command");
    const preview = page.elements.get("chat-preview-content");
    const firstWord = "x".repeat(228);
    command.value = `fps; say <color=#b51a00>${firstWord} :happy: goes here</color>; status`;
    command.listeners.get("input")();
    assert.equal(preview.children.length, 2);
    assert.equal(preview.children[0].children[0].textContent, firstWord);
    assert.equal(preview.children[1].children[0].textContent, "😄");
    assert.equal(preview.children[1].children[0].style.color, "#b51a00");
    await page.context.sendCommand();
    assert.deepEqual(page.commands(), [
        "fps", `say <color=#b51a00>${firstWord}</color>`, "say <color=#b51a00>:happy: goes here</color>", "status"
    ]);
    page.stop();
});

test("long quoted chat keeps its semicolon and multi-codepoint emoji intact", async () => {
    const page = browser();
    await settle();
    const emoji = "👩🏽‍🔬";
    const first = emoji.repeat(Math.floor(253 / emoji.length));
    const command = page.elements.get("command");
    command.value = `say "${first}${emoji}; tail"; fps`;
    await page.context.sendCommand();
    assert.deepEqual(page.commands(), [`say "${first}"`, `say "${emoji}; tail"`, "fps"]);
    page.stop();
});

test("a dropped WebSocket restores polling immediately and probes again after five seconds", async () => {
    const page = browser();
    await settle();
    const socket = page.sockets[0];
    socket.open();
    socket.onclose();
    await settle();
    assert.equal(page.requests.filter(request => request.url.endsWith("/connect")).length, 2);
    assert.equal(page.requests.at(-1).url, "/console/poll/messages");
    assert.equal(page.elements.get("command").disabled, false);
    assert.equal(page.sockets.length, 1);
    page.runTimer(5000);
    assert.equal(page.sockets.length, 2);
    page.stop();
});

test("a lost login after container restart redirects to login", async () => {
    const page = browser({ connectStatus: 401 });
    await settle();
    assert.equal(page.location.href, "/login");
    assert.equal(page.sockets.length, 0);
    page.stop();
});

test("login revocation while polling redirects to login", async () => {
    const page = browser({ messagesStatus: 401 });
    await settle();
    assert.equal(page.location.href, "/login");
    assert.equal(page.sockets[0].readyState, 3);
    page.stop();
});

test("temporary upstream failures automatically reconnect without a button", async () => {
    const page = browser({ connectStatus: 503 });
    await settle();
    assert.equal(page.location.href, "https://console.test/");
    page.runTimer(5000);
    assert.equal(page.requests.filter(request => request.url.endsWith("/connect")).length, 2);
    assert.doesNotMatch(html, /id="reconnect"|reconnectBtn|onclick="reconnect\(\)"/);
    page.stop();
});

test("restoring the page from browser history reconnects through polling", async () => {
    const page = browser();
    await settle();
    page.windowHandlers.get("pagehide")();
    page.windowHandlers.get("pageshow")({ persisted: true });
    assert.equal(page.requests.filter(request => request.url.endsWith("/connect")).length, 2);
    await settle();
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

test("Show on Steam validates a typed ID without losing 64-bit precision", () => {
    const page = browser();
    page.elements.get("show-on-steam").listeners.get("click")({ detail: 1 });
    const dialog = page.elements.get("steam-dialog");
    const input = page.elements.get("steam-id");
    const submit = () => page.elements.get("steam-form").listeners.get("submit")({ preventDefault() {} });
    assert.equal(dialog.open, true);
    for (const value of ["76561197960265727", "76561197960265729/../", "123"]) {
        input.value = value;
        submit();
        assert.equal(dialog.open, true);
        assert.equal(page.elements.get("steam-error").hidden, false);
        assert.equal(page.openedTabs.length, 0);
    }
    input.value = " 76561197960265728 ";
    submit();
    assert.equal(dialog.open, false);
    assert.deepEqual(page.openedTabs, [["https://steamcommunity.com/profiles/76561197960265728", "_blank", "noopener,noreferrer"]]);
    page.stop();
});

test("Show on Steam opens a selected console ID even when the click clears the selection", () => {
    const page = browser();
    const button = page.elements.get("show-on-steam");
    page.selectConsoleText('"steamid": "76561197960265729"');
    button.listeners.get("pointerdown")();
    page.selectConsoleText("");
    button.listeners.get("click")({ detail: 1 });
    assert.ok(!page.elements.get("steam-dialog").open);
    assert.deepEqual(page.openedTabs, [["https://steamcommunity.com/profiles/76561197960265729", "_blank", "noopener,noreferrer"]]);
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
