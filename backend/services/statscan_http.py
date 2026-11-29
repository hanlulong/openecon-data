"""Loop-scoped HTTP/2 transport for Statistics Canada's public web services."""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import httpx


_loop_sessions: dict[asyncio.AbstractEventLoop, tuple[httpx.AsyncClient, asyncio.Task]] = {}
_loop_sessions_lock = threading.Lock()


async def _own_session(loop: asyncio.AbstractEventLoop, session: httpx.AsyncClient) -> None:
    """Release pooled connections on their own event loop during shutdown."""
    try:
        await loop.create_future()
    finally:
        with _loop_sessions_lock:
            entry = _loop_sessions.get(loop)
            if entry is not None and entry[0] is session:
                del _loop_sessions[loop]
        await session.aclose()


def _session_for_running_loop() -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    with _loop_sessions_lock:
        entry = _loop_sessions.get(loop)
        if entry is not None and not entry[0].is_closed:
            return entry[0]
        for stale_loop in [key for key in _loop_sessions if key.is_closed()]:
            del _loop_sessions[stale_loop]
        if entry is not None:
            entry[1].cancel()
        session = httpx.AsyncClient(http2=True, follow_redirects=True)
        owner = loop.create_task(_own_session(loop, session), name="statscan-http-session-owner")
        _loop_sessions[loop] = (session, owner)
        return session


class StatsCanHTTPClient:
    """Resolve the current loop's pool at request time."""

    def __init__(self, session: httpx.AsyncClient | None = None) -> None:
        self._fixed_session = session

    @property
    def _session(self) -> httpx.AsyncClient:
        return self._fixed_session if self._fixed_session is not None else _session_for_running_loop()

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self._session.post(url, **kwargs)

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self._session.get(url, **kwargs)

    def stream(self, method: str, url: str, **kwargs: Any):
        return self._session.stream(method, url, **kwargs)


def get_statscan_http_client() -> StatsCanHTTPClient:
    return StatsCanHTTPClient()
