"""Bounded, login-owned RCON connections that can upgrade from polling to WebSocket."""

import asyncio
from collections import deque
from contextlib import AsyncExitStack, suppress
from time import monotonic

from rcon import get_rcon, read_message, send_message


class PollConnection:
    IDLE_TIMEOUT = 60
    HANDOFF_GRACE = 5
    MAX_BUFFER_MESSAGES = 128
    MAX_BUFFER_BYTES = 2 * 1024 * 1024

    def __init__(self, owner, is_authorized):
        self.owner = owner
        self.is_authorized = is_authorized
        self.last_used = monotonic()
        self.messages = deque()
        self.message_available = asyncio.Event()
        self.buffer_bytes = 0
        self.ready = asyncio.Event()
        self.closed = asyncio.Event()
        self.poll_finished = asyncio.Event()
        self.poll_finished.set()
        self.poll_timeout = None
        self.websocket_attached = False
        self.websocket_active = False
        self.rcon = None
        self.task = asyncio.create_task(self.run())

    async def run(self):
        try:
            async with AsyncExitStack() as stack:
                async with asyncio.timeout(10):
                    self.rcon = await stack.enter_async_context(await get_rcon())
                self.ready.set()
                while self.is_authorized(self.owner):
                    if not self.websocket_active and monotonic() - self.last_used > self.IDLE_TIMEOUT:
                        break
                    try:
                        message = await asyncio.wait_for(read_message(self.rcon), 1)
                    except TimeoutError:
                        continue
                    if not isinstance(message, str):
                        continue
                    size = len(message.encode("utf-8"))
                    if (self.buffer_bytes + size > self.MAX_BUFFER_BYTES
                            or len(self.messages) >= self.MAX_BUFFER_MESSAGES):
                        break
                    self.messages.append((message, size))
                    self.buffer_bytes += size
                    self.message_available.set()
        except Exception:
            # Never expose upstream URLs or credentials in browser errors.
            pass
        finally:
            self.closed.set()
            self.ready.set()
            self.message_available.set()

    def start_websocket(self):
        self.websocket_active = True
        if self.poll_timeout is not None and not self.poll_timeout.expired():
            deadline = asyncio.get_running_loop().time() + self.HANDOFF_GRACE
            self.poll_timeout.reschedule(min(self.poll_timeout.when(), deadline))

    async def wait_for_messages(self):
        while not self.messages and not self.closed.is_set():
            self.message_available.clear()
            await self.message_available.wait()
        return not self.closed.is_set()

    def pop_message(self):
        message, size = self.messages.popleft()
        self.buffer_bytes -= size
        return message

    async def receive(self):
        self.poll_finished.clear()
        try:
            async with asyncio.timeout(20) as self.poll_timeout:
                if await self.wait_for_messages():
                    return [self.pop_message() for _ in range(min(len(self.messages), 32))]
        except TimeoutError:
            pass
        finally:
            self.poll_timeout = None
            self.poll_finished.set()
        return []

    async def receive_websocket(self):
        await self.poll_finished.wait()
        if await self.wait_for_messages():
            return self.pop_message()

    async def send(self, message):
        async with asyncio.timeout(10):
            await send_message(self.rcon, message)

    async def close(self):
        self.task.cancel()
        with suppress(asyncio.CancelledError):
            await self.task
