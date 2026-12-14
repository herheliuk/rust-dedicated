"""Resource limits shared by WebSocket and polling connections."""

from collections import deque
from math import ceil
from time import monotonic

from fastapi import HTTPException


class RconLimits:
    MAX_PER_USER = 4
    MAX_TOTAL = 128
    RATE_LIMITS = {"connect": (30, 60), "command": (30, 10)}

    def __init__(self):
        self.connections = {}
        self.activity = {}

    def check(self, user, action):
        limit, window = self.RATE_LIMITS[action]
        now = monotonic()
        recent = self.activity.setdefault((user, action), deque())
        while recent and recent[0] <= now - window:
            recent.popleft()
        if len(recent) >= limit:
            raise HTTPException(
                status_code=429, detail="Rate limit reached",
                headers={"Retry-After": str(max(1, ceil(recent[0] + window - now)))},
            )
        recent.append(now)

    def reserve(self, user):
        self.check(user, "connect")
        owned = sum(owner == user for owner in self.connections.values())
        if owned >= self.MAX_PER_USER or len(self.connections) >= self.MAX_TOTAL:
            raise HTTPException(status_code=429, detail="Connection limit reached")
        reservation = object()
        self.connections[reservation] = user
        return reservation

    def release(self, reservation):
        self.connections.pop(reservation, None)
