"""Bounded, login-owned RCON connections for the HTTPS polling transport."""

import asyncio
from contextlib import AsyncExitStack, suppress
from time import monotonic

from rcon import get_rcon, read_message, send_message


class PollConnection:
    IDLE_TIMEOUT = 60
    MAX_BUFFER_BYTES = 2 * 1024 * 1024

    def __init__(self, owner, is_authorized):
        self.owner = owner
        self.is_authorized = is_authorized
        self.last_used = monotonic()
        self.messages = asyncio.Queue(maxsize=128)
        self.buffer_bytes = 0
        self.ready = asyncio.Event()
        self.closed = asyncio.Event()
        self.polling = False
        self.rcon = None
        self.task = asyncio.create_task(self.run())

    async def run(self):
        try:
            async with AsyncExitStack() as stack:
                async with asyncio.timeout(10):
                    self.rcon = await stack.enter_async_context(await get_rcon())
                self.ready.set()
                while self.is_authorized(self.owner):
                    if monotonic() - self.last_used > self.IDLE_TIMEOUT:
                        break
                    try:
                        message = await asyncio.wait_for(read_message(self.rcon), 1)
                    except TimeoutError:
                        continue
                    if not isinstance(message, str):
                        continue
                    size = len(message.encode("utf-8"))
                    if self.buffer_bytes + size > self.MAX_BUFFER_BYTES:
                        break
                    self.messages.put_nowait((message, size))
                    self.buffer_bytes += size
        except Exception:
            # Never expose upstream URLs or credentials in browser errors.
            pass
        finally:
            self.closed.set()
            self.ready.set()

    async def receive(self):
        next_message = asyncio.create_task(self.messages.get())
        disconnected = asyncio.create_task(self.closed.wait())
        try:
            done, _ = await asyncio.wait(
                (next_message, disconnected), timeout=20,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if next_message not in done:
                return []
            message, size = next_message.result()
            self.buffer_bytes -= size
            messages = [message]
            while not self.messages.empty() and len(messages) < 32:
                message, size = self.messages.get_nowait()
                self.buffer_bytes -= size
                messages.append(message)
            return messages
        finally:
            for task in (next_message, disconnected):
                task.cancel()
            await asyncio.gather(next_message, disconnected, return_exceptions=True)

    async def send(self, message):
        async with asyncio.timeout(10):
            await send_message(self.rcon, message)

    async def close(self):
        self.task.cancel()
        with suppress(asyncio.CancelledError):
            await self.task
