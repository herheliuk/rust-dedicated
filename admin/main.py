#!/usr/bin/env python3

from time import time
from contextlib import AsyncExitStack, asynccontextmanager
from ipaddress import ip_address

from fastapi import FastAPI, Request, HTTPException, WebSocket, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from authlib.integrations.starlette_client import OAuth

from starlette.config import Config
from starlette.middleware.sessions import SessionMiddleware
from starlette.websockets import WebSocketState

import asyncio
from secrets import token_urlsafe
from json import loads as json_loads

from rcon import get_rcon, send_message, read_message
from polling import PollConnection
from rcon_security import RconLimits


@asynccontextmanager
async def lifespan(app):
    yield
    await asyncio.gather(*(session.close() for session in POLL_SESSIONS.values()))
    POLL_SESSIONS.clear()
    LIMITS.connections.clear()
    LIMITS.activity.clear()


app = FastAPI(openapi_url=None, lifespan=lifespan)

app.add_middleware(
    SessionMiddleware, secret_key=token_urlsafe(32), https_only=True,
    session_cookie="__Host-rcon-oauth",
)

config = Config()

outh = OAuth(config)

outh.register(
    name="google",
    server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
    client_id=config("GOOGLE_OAUTH_CLIENT_ID"),
    client_secret=config("GOOGLE_OAUTH_CLIENT_SECRET"),
    client_kwargs=({"scope": "openid"})
)

WHITE_LIST = set(config("WHITE_LISTED_GOOGLE_OPEN_IDS").split(","))

ORIGINAL_PAGE = config("ORIGINAL_PAGE")

templates = Jinja2Templates(directory="templates")

TOKENS = {}
POLL_SESSIONS = {}
TOKEN_LIFETIME = 86400
AUTH_COOKIE = "__Host-rcon-token"
MAX_COMMAND_BYTES = 16 * 1024
LIMITS = RconLimits()


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def is_authorized(token):
    session = TOKENS.get(token)
    if session and session[1] > time():
        return True
    TOKENS.pop(token, None)
    return False


def require_login(request):
    token = request.cookies.get(AUTH_COOKIE)
    if not is_authorized(token):
        raise HTTPException(status_code=401, detail="Login required")
    return token


def same_origin(connection):
    return connection.headers.get("origin") == f"https://{connection.headers.get('host')}"


def require_internal_request(connection):
    # Internal routes are not published by Docker or exposed through Caddy.
    forwarded = any(name.lower().startswith("x-forwarded-") for name in connection.headers)
    if (connection.client is None or forwarded or "forwarded" in connection.headers
            or "origin" in connection.headers):
        raise HTTPException(status_code=403, detail="Internal container request required")
    try:
        peer = ip_address(connection.client.host)
    except ValueError:
        raise HTTPException(status_code=403, detail="Internal container request required")
    if not peer.is_private or peer.is_unspecified or peer.is_multicast:
        raise HTTPException(status_code=403, detail="Internal container request required")
    return str(peer)


def require_poll_request(request):
    token = require_login(request)
    if not same_origin(request) or request.headers.get("x-rcon-request") != "1":
        raise HTTPException(status_code=403, detail="Same-origin request required")
    return token


def owned_poll_session(session_id, token):
    session = POLL_SESSIONS.get(session_id)
    if session is not None and session.owner == token and not session.closed.is_set():
        return session


def poll_session(request, *, disconnect=False):
    token = require_poll_request(request)
    session = owned_poll_session(request.headers.get("x-rcon-session"), token)
    if session is None:
        raise HTTPException(status_code=404, detail="Connection unavailable")
    if session.websocket_active and not disconnect:
        raise HTTPException(status_code=409, detail="Connection switched to WebSocket")
    session.last_used = asyncio.get_running_loop().time()
    return session


def parse_command(raw):
    if len(raw) > MAX_COMMAND_BYTES:
        raise HTTPException(status_code=413, detail="Command too large")
    try:
        payload = json_loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise HTTPException(status_code=400, detail="Invalid command")
    message = payload.get("Message") if isinstance(payload, dict) else None
    if not isinstance(message, str) or not message.strip():
        raise HTTPException(status_code=400, detail="Invalid command")
    return message


@app.post("/console/poll/connect")
async def poll_connect(request: Request):
    token = require_poll_request(request)
    reservation = LIMITS.reserve(TOKENS[token][0])
    session_id = token_urlsafe(32)
    session = PollConnection(token, is_authorized)
    POLL_SESSIONS[session_id] = session

    def forget_connection(task):
        POLL_SESSIONS.pop(session_id, None)
        LIMITS.release(reservation)

    session.task.add_done_callback(forget_connection)
    try:
        await session.ready.wait()
        require_login(request)
        if session.closed.is_set():
            raise HTTPException(status_code=503, detail="RCON unavailable")
        return JSONResponse({"session": session_id}, headers={"Cache-Control": "no-store"})
    except BaseException:
        POLL_SESSIONS.pop(session_id, None)
        await session.close()
        raise


@app.post("/console/poll/messages")
async def poll_messages(request: Request):
    session = poll_session(request)
    if not session.poll_finished.is_set():
        raise HTTPException(status_code=409, detail="Poll already in progress")
    messages = await session.receive()
    require_login(request)
    if session.closed.is_set():
        raise HTTPException(status_code=503, detail="RCON disconnected")
    return JSONResponse({"messages": messages}, headers={"Cache-Control": "no-store"})


@app.post("/console/poll/command")
async def poll_command(request: Request):
    session = poll_session(request)
    LIMITS.check(TOKENS[session.owner][0], "command")
    raw = bytearray()
    try:
        async with asyncio.timeout(10):
            async for chunk in request.stream():
                if len(raw) + len(chunk) > MAX_COMMAND_BYTES:
                    raise HTTPException(status_code=413, detail="Command too large")
                raw.extend(chunk)
    except TimeoutError:
        raise HTTPException(status_code=408, detail="Command timed out")
    message = parse_command(raw)
    require_login(request)
    try:
        await session.send(message)
    except Exception:
        await session.close()
        raise HTTPException(status_code=503, detail="RCON disconnected")
    return Response(status_code=204)


@app.post("/console/poll/disconnect")
async def poll_disconnect(request: Request):
    session = poll_session(request, disconnect=True)
    POLL_SESSIONS.pop(request.headers.get("x-rcon-session"), None)
    await session.close()
    return Response(status_code=204)


@app.get("/")
async def homepage(request: Request):
    token = request.cookies.get(AUTH_COOKIE)
    if not is_authorized(token):
        return RedirectResponse(url="/login")
    
    nonce = token_urlsafe(32)
    response = templates.TemplateResponse(
        request=request, name="index.html",
        context={"original_page": ORIGINAL_PAGE, "script_nonce": nonce},
    )
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; "
        f"script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; "
        f"connect-src 'self' wss://{request.url.netloc}; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    )
    return response

async def relay_websocket(websocket, user, authorized, send, receive, *, internal=False):
    async def web_to_rcon():
        while True:
            raw = await websocket.receive_text()
            if not authorized():
                return
            LIMITS.check(user, "command")
            if internal:
                if not raw.strip() or len(raw.encode("utf-8")) > MAX_COMMAND_BYTES:
                    raise HTTPException(status_code=400, detail="Invalid command")
                message = raw
            else:
                message = parse_command(raw.encode("utf-8"))
            await send(message)

    async def rcon_to_web():
        while True:
            message = await receive()
            if message is None or not authorized():
                return
            async with asyncio.timeout(10):
                await websocket.send_text(message)

    async def watch_login():
        while authorized():
            await asyncio.sleep(1)

    tasks = [asyncio.create_task(web_to_rcon()), asyncio.create_task(rcon_to_web())]
    if not internal:
        tasks.append(asyncio.create_task(watch_login()))
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def upgrade_polling_websocket(websocket, session_id, token, user, authorized):
    session = owned_poll_session(session_id, token)
    if session is None or session.websocket_attached:
        await websocket.close(code=4404)
        return
    try:
        LIMITS.check(user, "connect")
    except HTTPException:
        await websocket.close(code=4429)
        return

    session.websocket_attached = True
    try:
        await websocket.accept()
        async with asyncio.timeout(60):
            if await websocket.receive_text() != "switch_to_websocket":
                return
        if not authorized() or session.closed.is_set():
            return
        session.start_websocket()
        await relay_websocket(websocket, user, authorized, session.send, session.receive_websocket)
    except Exception:
        pass
    finally:
        if session.websocket_active:
            await session.close()
        session.websocket_attached = False
        if websocket.client_state != WebSocketState.DISCONNECTED:
            await websocket.close()


async def proxy_websocket(websocket: WebSocket, *, internal=False):
    token = None
    if internal:
        try:
            user = f"container:{require_internal_request(websocket)}"
        except HTTPException:
            await websocket.close(code=4403)
            return
    else:
        token = websocket.cookies.get(AUTH_COOKIE)
        if not is_authorized(token):
            await websocket.close(code=4401)
            return
        if not same_origin(websocket):
            await websocket.close(code=4403)
            return
        user = TOKENS[token][0]

    def authorized():
        return internal or is_authorized(token)

    if not internal and "poll_session" in websocket.query_params:
        await upgrade_polling_websocket(websocket, websocket.query_params["poll_session"],
                                        token, user, authorized)
        return

    try:
        reservation = LIMITS.reserve(user)
    except HTTPException:
        await websocket.close(code=4429)
        return
    try:
        async with AsyncExitStack() as stack:
            async with asyncio.timeout(10):
                rcon = await stack.enter_async_context(await get_rcon())
            if not authorized():
                await websocket.close(code=4401)
                return
            await websocket.accept()

            async def send(message):
                async with asyncio.timeout(10):
                    await send_message(rcon, message)

            async def receive():
                return await read_message(rcon)

            await relay_websocket(websocket, user, authorized, send, receive, internal=internal)
    except Exception:
        pass
    finally:
        LIMITS.release(reservation)
        if websocket.client_state != WebSocketState.DISCONNECTED:
            await websocket.close()


@app.websocket("/")
async def rcon_ws(websocket: WebSocket):
    await proxy_websocket(websocket)

@app.get("/login")
async def login(request: Request):
    redirect_uri = str(request.url_for('auth')).replace('http:', 'https:')
    return await outh.google.authorize_redirect(request, redirect_uri)

@app.get("/auth/google/callback")
async def auth(request: Request, response: Response):
    token = await outh.google.authorize_access_token(request)
    user_id = token.get("userinfo").get("sub")
    
    if user_id not in WHITE_LIST:
        raise HTTPException(status_code=403, detail=f"{user_id} isn't whitelisted")
    
    TOKENS.pop(request.cookies.get(AUTH_COOKIE), None)
    for old_token, (_, expires_at) in list(TOKENS.items()):
        if expires_at <= time():
            TOKENS.pop(old_token, None)
    token = token_urlsafe(32)
    TOKENS[token] = (user_id, time() + TOKEN_LIFETIME)
    
    response = RedirectResponse(url="/")
    response.set_cookie(
        key=AUTH_COOKIE,
        value=token,
        httponly=True,
        max_age=TOKEN_LIFETIME,
        secure=True,
        samesite="lax"
    )
    
    return response

@app.post("/logout")
async def logout(request: Request):
    require_poll_request(request)
    token = request.cookies.get(AUTH_COOKIE)
    TOKENS.pop(token, None)
    sessions = [session for session in POLL_SESSIONS.values() if session.owner == token]
    await asyncio.gather(*(session.close() for session in sessions))
    for key, session in list(POLL_SESSIONS.items()):
        if session.owner == token:
            del POLL_SESSIONS[key]
    request.session.clear()
    response = Response(status_code=204)
    response.delete_cookie(AUTH_COOKIE, secure=True, httponly=True, samesite="lax")
    return response

@app.post("/docker/restart")
async def restart_docker(request: Request):
    require_internal_request(request)
    try:
        async with AsyncExitStack() as stack:
            async with asyncio.timeout(10):
                rcon = await stack.enter_async_context(await get_rcon())
                await send_message(rcon, 'restart 0')
    except Exception:
        raise HTTPException(status_code=503, detail="RCON unavailable")
    return Response(status_code=201)

@app.websocket("/rcon/ws")
async def raw_rcon_ws(websocket: WebSocket):
    await proxy_websocket(websocket, internal=True)
