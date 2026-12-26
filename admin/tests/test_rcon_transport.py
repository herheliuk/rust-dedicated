import asyncio
import importlib
import json
import re
from pathlib import Path
from time import monotonic, time

import httpx2
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect


@pytest.fixture
def server(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    for name in ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET",
                 "WHITE_LISTED_GOOGLE_OPEN_IDS", "ORIGINAL_PAGE"):
        monkeypatch.setenv(name, "test")
    main = importlib.import_module("main")
    polling = importlib.import_module("polling")
    main.TOKENS.clear()
    main.POLL_SESSIONS.clear()
    monkeypatch.setattr(main, "LIMITS", main.RconLimits())
    main.TOKENS["owner"] = ("user", time() + 3600)
    main.TOKENS["other"] = ("other-user", time() + 3600)
    connections = []

    class Rcon:
        def __init__(self):
            self.messages = asyncio.Queue()
            self.commands = []
            self.closed = False
            self.closed_event = asyncio.Event()
            connections.append(self)

        async def __aenter__(self):
            await self.messages.put(json.dumps({"Message": "hello"}))
            return self

        async def __aexit__(self, *args):
            self.closed = True
            self.closed_event.set()

        async def recv(self):
            return await self.messages.get()

        async def send(self, raw):
            self.commands.append(json.loads(raw)["Message"])
            await self.messages.put(json.dumps({"Message": "command accepted"}))

    async def get_rcon():
        return Rcon()

    monkeypatch.setattr(main, "get_rcon", get_rcon)
    monkeypatch.setattr(polling, "get_rcon", get_rcon)
    main.test_connections = connections
    return main


HEADERS = {"Origin": "https://console.test", "X-RCON-Request": "1"}


def client(server, token="owner"):
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=server.app),
        base_url="https://console.test", headers=HEADERS,
        cookies={server.AUTH_COOKIE: token},
    )


async def connect(client):
    response = await client.post("/console/poll/connect")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    return {"X-RCON-Session": response.json()["session"]}


def test_polling_messages_commands_and_disconnect(server):
    async def scenario():
        async with client(server) as browser:
            headers = await connect(browser)
            response = await browser.post("/console/poll/messages", headers=headers)
            assert response.json() == {"messages": ["hello"]}
            response = await browser.post("/console/poll/command", headers=headers,
                                          json={"Message": "status"})
            assert response.status_code == 204
            assert server.test_connections[0].commands == ["status"]
            assert (await browser.post("/console/poll/disconnect", headers=headers)).status_code == 204
            assert server.test_connections[0].closed
            assert not server.POLL_SESSIONS
    asyncio.run(scenario())


@pytest.mark.parametrize("path", ["connect", "messages", "command", "disconnect"])
def test_polling_requires_login(server, path):
    async def scenario():
        async with client(server, "invalid") as browser:
            assert (await browser.post(f"/console/poll/{path}")).status_code == 401
        assert not server.test_connections
    asyncio.run(scenario())


@pytest.mark.parametrize("headers", [
    {"Origin": "https://evil.test", "X-RCON-Request": "1"},
    {"Origin": "http://console.test", "X-RCON-Request": "1"},
    {"Origin": "https://console.test"},
    {"X-RCON-Request": "1"},
])
def test_polling_rejects_cross_site_and_missing_csrf_headers(server, headers):
    async def scenario():
        async with client(server) as browser:
            browser.headers.clear()
            response = await browser.post("/console/poll/connect", headers=headers)
            assert response.status_code == 403
        assert not server.test_connections
    asyncio.run(scenario())


def test_connection_ownership_and_command_validation(server):
    async def scenario():
        async with client(server) as owner, client(server, "other") as other:
            headers = await connect(owner)
            for path in ("messages", "command", "disconnect"):
                response = await other.post(f"/console/poll/{path}", headers=headers,
                                             json={"Message": "status"})
                assert response.status_code == 404
            for body, status in [(b"[]", 400), (b"invalid", 400),
                                 (b'{"Message":null}', 400),
                                 (b'{"Message":""}', 400), (b"x" * 16385, 413)]:
                response = await owner.post("/console/poll/command", headers=headers, content=body)
                assert response.status_code == status
            assert not server.test_connections[0].commands
            await owner.post("/console/poll/disconnect", headers=headers)
    asyncio.run(scenario())


def test_logout_revokes_cookie_and_active_connections(server):
    async def scenario():
        async with client(server) as browser:
            headers = await connect(browser)
            assert (await browser.post("/logout")).status_code == 204
            assert "owner" not in server.TOKENS
            assert server.test_connections[0].closed
            assert not server.POLL_SESSIONS
            browser.cookies.set(server.AUTH_COOKIE, "owner")
            assert (await browser.post("/console/poll/messages", headers=headers)).status_code == 401
    asyncio.run(scenario())


def test_restart_and_expiry_return_unauthorized(server):
    async def scenario():
        async with client(server) as browser:
            server.TOKENS["owner"] = ("user", time() - 1)
            assert (await browser.post("/console/poll/connect")).status_code == 401
            server.TOKENS.clear()  # A restarted container loses its in-memory logins.
            assert (await browser.post("/console/poll/connect")).status_code == 401
            assert (await browser.get("/")).status_code == 307
    asyncio.run(scenario())


def test_pending_poll_is_revoked_by_logout(server):
    async def scenario():
        async with client(server) as browser:
            headers = await connect(browser)
            await browser.post("/console/poll/messages", headers=headers)
            pending = asyncio.create_task(browser.post("/console/poll/messages", headers=headers))
            await asyncio.sleep(0)
            await browser.post("/logout")
            assert (await asyncio.wait_for(pending, 2)).status_code == 401
    asyncio.run(scenario())


def test_upstream_failure_returns_generic_error_without_leaking_credentials(server, monkeypatch):
    async def fail():
        raise RuntimeError("ws://private-host/secret-password")

    monkeypatch.setattr(importlib.import_module("polling"), "get_rcon", fail)

    async def scenario():
        async with client(server) as browser:
            response = await browser.post("/console/poll/connect")
            assert response.status_code == 503
            assert "secret-password" not in response.text
            assert not server.POLL_SESSIONS
    asyncio.run(scenario())


def test_connection_limit_and_buffer_limit(server, monkeypatch):
    async def scenario():
        async with client(server) as browser:
            headers = [await connect(browser) for _ in range(4)]
            assert (await browser.post("/console/poll/connect")).status_code == 429
            session = server.POLL_SESSIONS[headers[0]["X-RCON-Session"]]
            monkeypatch.setattr(session, "MAX_BUFFER_BYTES", 8)
            await server.test_connections[0].messages.put(json.dumps({"Message": "too much data"}))
            await asyncio.wait_for(session.closed.wait(), 2)
            assert server.test_connections[0].closed
            assert (await browser.post("/console/poll/messages", headers=headers[0])).status_code == 404
            for session in list(server.POLL_SESSIONS.values()):
                await session.close()
    asyncio.run(scenario())


def test_idle_connections_close(server, monkeypatch):
    async def scenario():
        async with client(server) as browser:
            headers = await connect(browser)
            session = server.POLL_SESSIONS[headers["X-RCON-Session"]]
            session.last_used -= session.IDLE_TIMEOUT + 1
            await asyncio.wait_for(session.closed.wait(), 2)
            assert server.test_connections[0].closed
    asyncio.run(scenario())


@pytest.mark.parametrize("peer", ["testclient", "172.20.0.2"])
def test_browser_websocket_requires_login_and_rejects_foreign_origins(server, peer):
    with TestClient(server.app, base_url="https://console.test", client=(peer, 12345)) as browser:
        with pytest.raises(WebSocketDisconnect) as denied:
            with browser.websocket_connect("wss://console.test/"):
                pytest.fail("Unauthenticated websocket accepted")
        assert denied.value.code == 4401
        browser.cookies.set(server.AUTH_COOKIE, "owner")
        with pytest.raises(WebSocketDisconnect) as denied:
            with browser.websocket_connect("wss://console.test/",
                                           headers={"Origin": "https://evil.test"}):
                pytest.fail("Cross-site websocket accepted")
        assert denied.value.code == 4403


def test_authenticated_websocket_still_works(server):
    with TestClient(server.app, base_url="https://console.test") as browser:
        browser.cookies.set(server.AUTH_COOKIE, "owner")
        with browser.websocket_connect("wss://console.test/",
                                       headers={"Origin": "https://console.test"}) as socket:
            assert socket.receive_text() == "hello"
            socket.send_json({"Message": "status"})
            assert socket.receive_text() == "command accepted"
            assert server.test_connections[0].commands == ["status"]
            server.TOKENS.clear()
            with pytest.raises(WebSocketDisconnect):
                socket.receive_text()


@pytest.mark.parametrize("finish_poll_with_message", [True, False])
def test_websocket_handoff_delivers_late_polling_replies(server, monkeypatch, finish_poll_with_message):
    async def wait_until(predicate):
        async with asyncio.timeout(2):
            while not predicate():
                await asyncio.sleep(0.001)

    async def read_poll():
        async with client(server) as browser:
            return await browser.post("/console/poll/messages", headers=poll_headers)

    with TestClient(server.app, base_url="https://console.test") as browser:
        browser.cookies.set(server.AUTH_COOKIE, "owner")
        session_id = browser.post("/console/poll/connect", headers=HEADERS).json()["session"]
        poll_headers = {"X-RCON-Session": session_id}
        assert browser.post("/console/poll/messages", headers=poll_headers | HEADERS).json() == {
            "messages": ["hello"]
        }
        upstream, = server.test_connections
        session = server.POLL_SESSIONS[session_id]
        pending = browser.portal.start_task_soon(read_poll)
        browser.portal.call(wait_until, lambda: not session.poll_finished.is_set())

        async def defer_reply(raw):
            upstream.commands.append(json.loads(raw)["Message"])

        original_send = upstream.send
        monkeypatch.setattr(upstream, "send", defer_reply)
        with browser.websocket_connect(f"wss://console.test/?poll_session={session_id}",
                                       headers={"Origin": "https://console.test"}) as socket:
            assert browser.post("/console/poll/command", headers=poll_headers | HEADERS,
                                json={"Message": "status"}).status_code == 204
            started = monotonic()
            socket.send_text("switch_to_websocket")
            browser.portal.call(wait_until, lambda: session.websocket_active)
            for path in ("messages", "command"):
                assert browser.post(f"/console/poll/{path}", headers=poll_headers | HEADERS).status_code == 409
            assert not pending.done()

            if finish_poll_with_message:
                browser.portal.call(upstream.messages.put, json.dumps({"Message": "last HTTP reply"}))
                assert pending.result(timeout=2).json() == {"messages": ["last HTTP reply"]}
            else:
                assert pending.result(timeout=8).json() == {"messages": []}
                assert monotonic() - started >= 5

            browser.portal.call(upstream.messages.put, json.dumps({"Message": "late status reply"}))
            assert socket.receive_text() == "late status reply"
            monkeypatch.setattr(upstream, "send", original_send)
            socket.send_json({"Message": "fps"})
            assert socket.receive_text() == "command accepted"
            assert upstream.commands == ["status", "fps"]
            assert server.test_connections == [upstream]
            socket.close()
            browser.portal.call(upstream.closed_event.wait)
    assert not server.POLL_SESSIONS
    assert not server.LIMITS.connections


def test_websocket_cannot_attach_to_another_login_poll_session(server):
    with TestClient(server.app, base_url="https://console.test") as browser:
        browser.cookies.set(server.AUTH_COOKIE, "owner")
        session_id = browser.post("/console/poll/connect", headers=HEADERS).json()["session"]
        browser.cookies.set(server.AUTH_COOKIE, "other")
        with pytest.raises(WebSocketDisconnect) as denied:
            with browser.websocket_connect(f"wss://console.test/?poll_session={session_id}",
                                           headers={"Origin": "https://console.test"}):
                pytest.fail("Another login attached to the polling session")
        assert denied.value.code == 4404


@pytest.mark.parametrize("origin", [None, "null", "http://console.test",
                                    "https://console.test.evil.test"])
def test_browser_websocket_requires_exact_https_origin(server, origin):
    with TestClient(server.app, base_url="https://console.test") as browser:
        browser.cookies.set(server.AUTH_COOKIE, "owner")
        headers = {} if origin is None else {"Origin": origin}
        with pytest.raises(WebSocketDisconnect) as denied:
            with browser.websocket_connect("wss://console.test/", headers=headers):
                pytest.fail("Invalid origin accepted")
        assert denied.value.code == 4403
        assert not server.test_connections


def test_polling_and_websockets_share_account_connection_limits(server, monkeypatch):
    monkeypatch.setattr(server.LIMITS, "MAX_PER_USER", 1)
    server.TOKENS["same-account"] = ("user", time() + 3600)
    with TestClient(server.app, base_url="https://console.test") as browser:
        browser.cookies.set(server.AUTH_COOKIE, "owner")
        with browser.websocket_connect("wss://console.test/", headers={"Origin": "https://console.test"}) as socket:
            assert socket.receive_text() == "hello"
            browser.cookies.set(server.AUTH_COOKIE, "same-account")
            response = browser.post("/console/poll/connect", headers=HEADERS)
            assert response.status_code == 429
            with pytest.raises(WebSocketDisconnect) as denied:
                with browser.websocket_connect("wss://console.test/", headers={"Origin": "https://console.test"}):
                    pytest.fail("Connection limit bypassed")
            assert denied.value.code == 4429
            server.TOKENS.pop("owner")
            with pytest.raises(WebSocketDisconnect):
                socket.receive_text()
    assert not server.LIMITS.connections
    assert server.test_connections[0].closed


def test_command_rate_limits_apply_across_polling_connections(server, monkeypatch):
    monkeypatch.setattr(server.LIMITS, "RATE_LIMITS", {"connect": (30, 60), "command": (1, 10)})
    server.TOKENS["same-account"] = ("user", time() + 3600)

    async def scenario():
        async with client(server) as first, client(server, "same-account") as second:
            first_session, second_session = await connect(first), await connect(second)
            response = await first.post("/console/poll/command", headers=first_session, json={"Message": "status"})
            assert response.status_code == 204
            response = await second.post("/console/poll/command", headers=second_session, json={"Message": "status"})
            assert response.status_code == 429
            assert int(response.headers["retry-after"]) > 0
            assert not server.test_connections[1].commands
            await first.post("/console/poll/disconnect", headers=first_session)
            await second.post("/console/poll/disconnect", headers=second_session)
            assert not server.LIMITS.connections
    asyncio.run(scenario())


def test_websocket_command_flood_is_disconnected(server, monkeypatch):
    monkeypatch.setattr(server.LIMITS, "RATE_LIMITS", {"connect": (30, 60), "command": (1, 10)})
    with TestClient(server.app, base_url="https://console.test") as browser:
        browser.cookies.set(server.AUTH_COOKIE, "owner")
        with browser.websocket_connect("wss://console.test/", headers={"Origin": "https://console.test"}) as socket:
            assert socket.receive_text() == "hello"
            socket.send_json({"Message": "status"})
            assert socket.receive_text() == "command accepted"
            socket.send_json({"Message": "status"})
            with pytest.raises(WebSocketDisconnect):
                socket.receive_text()
            assert server.test_connections[0].commands == ["status"]


@pytest.mark.parametrize("message", ["x" * 16385, "[" * 2000, '{"Message":null}'])
def test_invalid_websocket_commands_never_reach_rcon(server, message):
    with TestClient(server.app, base_url="https://console.test") as browser:
        browser.cookies.set(server.AUTH_COOKIE, "owner")
        with browser.websocket_connect("wss://console.test/", headers={"Origin": "https://console.test"}) as socket:
            assert socket.receive_text() == "hello"
            socket.send_text(message)
            with pytest.raises(WebSocketDisconnect):
                socket.receive_text()
            assert not server.test_connections[0].commands


def test_nonce_policy_and_security_headers(server, monkeypatch):
    monkeypatch.setattr(server, "ORIGINAL_PAGE", "https://example.test/'><script>alert(1)</script>")

    async def scenario():
        async with client(server) as browser:
            first, second = await browser.get("/"), await browser.get("/")
            assert first.status_code == 200
            assert first.headers["cache-control"] == "no-store"
            assert first.headers["x-frame-options"] == "DENY"
            assert first.headers["x-content-type-options"] == "nosniff"
            assert first.headers["referrer-policy"] == "no-referrer"
            nonce = re.search(r'<script nonce="([^"]+)"', first.text)[1]
            policy = first.headers["content-security-policy"]
            assert f"script-src 'nonce-{nonce}'" in policy
            assert "wss://console.test" in policy
            assert "frame-ancestors 'none'" in policy
            assert "onclick=" not in first.text
            assert "<script>alert(1)</script>" not in first.text
            assert nonce not in second.text
            denied = await browser.post("/console/poll/connect", headers={"Origin": "https://evil.test"})
            assert denied.status_code == 403
            assert denied.headers["cache-control"] == "no-store"
    asyncio.run(scenario())


def test_fallback_path_is_not_blocked_by_existing_private_route_rules(server):
    proxy = (Path(__file__).resolve().parents[2] / "Caddyfile").read_text()
    assert "respond /rcon/* 403" in proxy
    paths = {route.path for route in server.app.routes}
    assert "/console/poll/connect" in paths
    assert "/rcon/poll/connect" not in paths


def test_proxy_allows_restart_among_docker_routes():
    proxy = (Path(__file__).resolve().parents[2] / "Caddyfile").read_text()
    assert "respond /docker/* 403" not in proxy
    assert re.search(r"@privateDocker\s*\{\s*path /docker/\*\s+not path /docker/restart\s*\}", proxy)
    assert "respond @privateDocker 403" in proxy


@pytest.mark.parametrize("peer", ["172.20.0.2", "172.20.0.3", "10.0.0.5", "fd00::2"])
def test_internal_rcon_connects_and_reconnects_without_login(server, peer):
    server.TOKENS.clear()  # Internal clients must work immediately after an admin restart.
    with TestClient(server.app, base_url="http://admin.internal", client=(peer, 12345)) as internal:
        for command in ("restart 0", "inventory.giveto 76561198000000000 wood 100"):
            with internal.websocket_connect("ws://admin.internal/rcon/ws") as socket:
                assert socket.receive_text() == "hello"
                socket.send_text(command)
                assert socket.receive_text() == "command accepted"
                assert server.test_connections[-1].commands == [command]
                socket.close()
                socket.portal.call(server.test_connections[-1].closed_event.wait)
    assert all(connection.closed for connection in server.test_connections)
    assert not server.LIMITS.connections


@pytest.mark.parametrize("message", ["", "   ", "x" * 16385, "é" * 8193])
def test_internal_rcon_still_rejects_invalid_commands(server, message):
    with TestClient(server.app, client=("172.20.0.3", 12345)) as internal:
        with internal.websocket_connect("/rcon/ws") as socket:
            assert socket.receive_text() == "hello"
            socket.send_text(message)
            with pytest.raises(WebSocketDisconnect):
                socket.receive_text()
            assert not server.test_connections[0].commands


@pytest.mark.parametrize("peer", ["172.20.0.2", "172.20.0.3", "10.0.0.5", "fd00::2"])
def test_restart_hook_accepts_internal_containers_without_login_or_dns(server, monkeypatch, peer):
    server.TOKENS.clear()

    async def scenario():
        async def resolve(*args, **kwargs):
            pytest.fail("Internal requests must not depend on game container DNS")

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
        transport = httpx2.ASGITransport(app=server.app, client=(peer, 12345))
        async with httpx2.AsyncClient(transport=transport, base_url="http://admin.internal") as internal:
            response = await internal.post("/docker/restart")
            assert response.status_code == 201
            assert server.test_connections[0].commands == ["restart 0"]
            assert server.test_connections[0].closed
    asyncio.run(scenario())


def test_restart_hook_accepts_unauthenticated_forwarded_requests(server):
    headers = {"Origin": "https://example.test", "X-Forwarded-For": "8.8.8.8"}
    with TestClient(server.app, client=("8.8.8.8", 12345)) as caller:
        assert caller.get("/docker/restart", headers=headers).status_code == 405
        assert not server.test_connections
        assert caller.post("/docker/restart", headers=headers).status_code == 201
        assert server.test_connections[0].commands == ["restart 0"]
        assert server.test_connections[0].closed


@pytest.mark.parametrize("peer,headers", [
    ("8.8.8.8", {}),
    ("2606:4700:4700::1111", {}),
    ("0.0.0.0", {}),
    ("::", {}),
    ("ff02::1", {}),
    ("invalid", {}),
    ("172.20.0.2", {"Origin": "https://console.test"}),
    ("172.20.0.2", {"Origin": "null"}),
    ("172.20.0.2", {"X-Forwarded-For": "172.20.0.2"}),
    ("172.20.0.2", {"X-Forwarded-Proto": "https"}),
    ("172.20.0.2", {"Forwarded": "for=172.20.0.2"}),
])
def test_internal_rcon_rejects_public_browser_and_forwarded_requests(server, peer, headers):
    with TestClient(server.app, client=(peer, 12345),
                    cookies={server.AUTH_COOKIE: "owner"}) as caller:
        with pytest.raises(WebSocketDisconnect) as denied:
            with caller.websocket_connect("/rcon/ws", headers=headers):
                pytest.fail("Non-internal websocket accepted")
        assert denied.value.code == 4403
        assert not server.test_connections


def test_login_rotates_host_only_secure_cookie_and_prunes_expired_tokens(server, monkeypatch):
    async def access_token(request):
        return {"userinfo": {"sub": "test"}}

    monkeypatch.setattr(server.outh.google, "authorize_access_token", access_token)
    server.TOKENS["expired"] = ("user", time() - 1)

    async def scenario():
        async with client(server) as browser:
            response = await browser.get("/auth/google/callback")
            assert response.status_code == 307
            cookie = response.headers["set-cookie"]
            assert cookie.startswith("__Host-")
            assert "HttpOnly" in cookie and "Secure" in cookie
            assert "SameSite=lax" in cookie and "Path=/" in cookie
            assert "Domain=" not in cookie
            assert "owner" not in server.TOKENS and "expired" not in server.TOKENS
            assert (await browser.get("/")).status_code == 200
    asyncio.run(scenario())

