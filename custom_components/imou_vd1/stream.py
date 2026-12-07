"""HTTP view serving the raw DHAV video stream to clients on demand."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import deque

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.helpers.network import get_url

from .connection import SESSION_START_TIMEOUT, CameraConnection, dhav_keyframe_offset
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# Live video is worth more than complete video. A consumer that can't
# keep up gets its oldest queued frames dropped rather than having the
# whole pipeline wait for it, because the video-reading thread is the
# only thing draining the camera socket: block it and TCP backpressure
# reaches the camera, which then keeps sending - just later and later.
# That kind of lag never recovers on its own, so the queue is bounded
# instead. The budget rides out an ordinary event-loop hiccup (roughly a
# second at VD1 bitrates) and the trim target is what a client falls
# back to once it has, deliberately well short of the budget so mild
# jitter doesn't put it straight back at the limit.
MAX_CLIENT_BACKLOG = 512 * 1024
BACKLOG_TRIM_TARGET = 128 * 1024

# A client joining a session that's already running starts at the next
# keyframe, so what it receives begins with a complete DHAV frame (which
# FFmpeg's probe insists on) and decodes from the first byte. If nothing
# recognisable as a keyframe shows up within this many bytes, bytes are
# passed through anyway: a stream we can't parse still has to flow.
KEYFRAME_SYNC_BUDGET = 4 * 1024 * 1024


class _QueueSink:
    """write()/flush() sink that Broadcaster can add_client() with
    directly - it already treats sinks generically, so no changes to
    Broadcaster are needed to plug this in alongside a raw socket.

    write() runs on the video-reading thread and must never block it, so
    it only appends to a bounded deque; the run() coroutine does all the
    awaiting on the event loop, and only this one client's output stalls
    when this one client is slow."""

    def __init__(self, response: web.StreamResponse, loop: asyncio.AbstractEventLoop) -> None:
        self._response = response
        self._loop = loop
        self._lock = threading.Lock()
        self._chunks: deque[bytes] = deque()
        self._queued = 0
        self._dropped = 0
        self._closed = False
        self._synced = False
        self._skipped = 0
        self._wakeup = asyncio.Event()

    # -- video-reading thread side -------------------------------------

    def write(self, data: bytes) -> None:
        with self._lock:
            if self._closed:
                # Broadcaster drops any client whose write() raises,
                # which is how a finished run() unregisters itself
                # without this module having to reach into Broadcaster.
                raise RuntimeError("stream client is gone")

            if not self._synced:
                offset = dhav_keyframe_offset(data)
                if offset is None:
                    self._skipped += len(data)
                    if self._skipped < KEYFRAME_SYNC_BUDGET:
                        return
                    _LOGGER.debug("No keyframe seen in %d bytes, passing stream through", self._skipped)
                else:
                    data = data[offset:]
                self._synced = True

            self._chunks.append(data)
            self._queued += len(data)

            if self._queued > MAX_CLIENT_BACKLOG:
                self._trim_locked()

        self._loop.call_soon_threadsafe(self._wakeup.set)

    def flush(self) -> None:
        pass  # write() has already handed everything to run()

    def abort(self) -> None:
        """Called from the connection's threads when the camera session
        behind this client has ended: there will be no more frames, so
        make run() return and let the client reconnect."""
        with self._lock:
            self._closed = True
            self._chunks.clear()
            self._queued = 0

        self._loop.call_soon_threadsafe(self._wakeup.set)

    def _drop_head_locked(self) -> None:
        dropped = self._chunks.popleft()
        self._queued -= len(dropped)
        self._dropped += len(dropped)

    def _trim_locked(self) -> None:
        # The newest keyframe still in the backlog is both the most live
        # place to restart this client and a clean one, so look for that
        # first, scanning from the newest chunk back because that's
        # where it usually is (write() trims right after appending).
        for index in reversed(range(len(self._chunks))):
            offset = dhav_keyframe_offset(self._chunks[index], newest=True)

            if offset is None:
                continue

            for _ in range(index):
                self._drop_head_locked()

            head = self._chunks[0]
            self._chunks[0] = head[offset:]
            self._queued -= offset
            self._dropped += offset
            return

        # Nothing to resync on anywhere in the backlog - a stream we
        # can't parse still has to keep flowing, so fall back to plain
        # drop-oldest. Whole chunks only: every one is a whole number of
        # transport frames, so the consumer's parser stays in sync and
        # just sees a gap.
        while self._chunks and self._queued > BACKLOG_TRIM_TARGET:
            self._drop_head_locked()

    # -- event loop side -----------------------------------------------

    def _take(self) -> bytes | None:
        with self._lock:
            if not self._chunks:
                return None

            chunks = list(self._chunks)
            self._chunks.clear()
            self._queued = 0
            dropped, self._dropped = self._dropped, 0

        if dropped:
            _LOGGER.warning(
                "Stream client fell behind, dropped %d bytes to stay live", dropped
            )

        return b"".join(chunks)

    async def run(self) -> None:
        """Writes queued bytes to the client until the client goes away
        (response.write() raises) or the session ends (abort() makes
        this return). Coalesces everything queued into a single write,
        so a burst costs one await rather than one per read off the
        camera."""
        while True:
            data = self._take()

            if data is None:
                if self._closed:
                    return

                self._wakeup.clear()
                # write() may have queued something between _take() and
                # clear(); re-check before sleeping or that data waits
                # for the next chunk to wake us.
                data = self._take()

                if data is None:
                    if self._closed:
                        return
                    await self._wakeup.wait()
                    continue

            await self._response.write(data)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._chunks.clear()
            self._queued = 0


def stream_url(hass: HomeAssistant, camera: str) -> str:
    """Absolute URL of the stream view for `camera` (host or entry id),
    as a consumer on the local network reaches it: the address Home
    Assistant itself listens on, not any reverse proxy in front of it,
    so that both Home Assistant's own go2rtc and one running elsewhere
    on the LAN can fetch it."""
    api = hass.config.api
    if api is not None:
        base = f"{'https' if api.use_ssl else 'http'}://{api.local_ip}:{api.port}"
    else:
        base = get_url(hass, allow_external=False, allow_cloud=False, prefer_external=False)

    return base + ImouVd1StreamView.url.format(camera=camera)


def _find_connection(hass: HomeAssistant, camera: str) -> CameraConnection | None:
    """Look a camera up by its config entry id, or by its host, which
    stays the same when the entry is removed and added again."""
    connections: dict[str, CameraConnection] = hass.data.get(DOMAIN, {})

    conn = connections.get(camera)
    if conn is not None:
        return conn

    for conn in connections.values():
        if conn.host == camera:
            return conn

    return None


class ImouVd1StreamView(HomeAssistantView):
    """Serves /api/imou_vd1/stream/{camera} - raw DHAV, on demand.

    Each GET registers as a client of the camera's CameraConnection,
    which wakes the camera and opens the video channel if nobody else is
    watching, and leaves it to go back to sleep a little while after the
    last client disconnects. The response headers are only sent once
    video is actually flowing, so a camera that can't be reached answers
    with a 503 and a reason instead of an empty 200."""

    url = "/api/imou_vd1/stream/{camera}"
    name = "api:imou_vd1:stream"
    requires_auth = False

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request: web.Request, camera: str) -> web.StreamResponse:
        conn = _find_connection(self._hass, camera)
        if conn is None:
            return web.Response(status=404, text="unknown camera")

        try:
            await self._hass.async_add_executor_job(conn.acquire, SESSION_START_TIMEOUT)
        except Exception as err:  # noqa: BLE001 - the reason is for the client
            _LOGGER.warning("Stream request for %s refused: %s", conn.host, err)
            return web.Response(status=503, text=f"camera unavailable: {err}")

        try:
            response = web.StreamResponse(
                status=200, headers={"Content-Type": "application/octet-stream"}
            )
            await response.prepare(request)

            sink = _QueueSink(response, asyncio.get_running_loop())

            conn.broadcaster.add_client(sink)
            try:
                # run() returns when the session ends, or raises when the
                # client goes away: aiohttp fails the write on a transport
                # that has gone, which is the disconnect notification this
                # view otherwise never gets. No polling needed for it.
                await sink.run()
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                _LOGGER.debug("Stream client disconnected")
            finally:
                conn.broadcaster.remove_client(sink)
                sink.close()

            return response
        finally:
            conn.release()
