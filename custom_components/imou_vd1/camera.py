"""Camera entity for the Imou VD1 integration."""

from __future__ import annotations

import logging

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import ImouVd1Entity
from .stream import stream_url

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    conn = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([ImouVd1Camera(conn, entry)])


class ImouVd1Camera(ImouVd1Entity, Camera):
    """The camera, played through Home Assistant's own go2rtc.

    Home Assistant hands every camera that has CameraEntityFeature.STREAM
    and a stream_source() to its WebRTC provider, which is the go2rtc it
    runs itself (or the one `go2rtc: url:` points at). go2rtc can't read
    DHAV but FFmpeg can, so the stream source is an `ffmpeg:` source
    pointing at this integration's own stream view, and go2rtc runs
    FFmpeg only while someone is watching - which is what keeps the
    on-demand behaviour intact end to end. Snapshots go through the same
    provider (go2rtc's frame grab), so a snapshot wakes the camera just
    like a live view does.

    The `ffmpeg:` prefix means the source is only meaningful to go2rtc:
    Home Assistant's HLS fallback and recording, which read the source
    with PyAV, don't work for this camera. The frontend uses WebRTC as
    long as the go2rtc integration is loaded, which it is by default.
    """

    _attr_name = None  # the device's name
    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(self, conn, entry: ConfigEntry) -> None:
        ImouVd1Entity.__init__(self, conn, entry)
        Camera.__init__(self)
        self._attr_unique_id = f"{entry.entry_id}-camera"

    @property
    def is_streaming(self) -> bool:
        return self._conn.streaming

    async def stream_source(self) -> str | None:
        return f"ffmpeg:{stream_url(self.hass, self._conn.host)}#video=copy#audio=copy"

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        provider = self.webrtc_provider
        if provider is None:
            _LOGGER.warning(
                "No WebRTC provider for %s: snapshots need the go2rtc integration", self.entity_id
            )
            return None

        return await provider.async_get_image(self, width, height)
