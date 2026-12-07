"""Camera entity for the Imou VD1 integration."""

from __future__ import annotations

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import ImouVd1Entity
from .stream import stream_url


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    conn = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([ImouVd1Camera(conn, entry)])


class ImouVd1Camera(ImouVd1Entity, Camera):
    """The camera, played by Home Assistant's own stream engine.

    stream_source() is the plain HTTP endpoint this integration serves
    (stream.py). That endpoint is the camera's raw DHAV container, and
    FFmpeg - which backs Home Assistant's `stream` component and its
    snapshots - demuxes DHAV natively, so Home Assistant plays it over
    HLS and grabs stills from it with nothing else installed: no go2rtc
    add-on, no go2rtc config, no camera YAML.

    Why a plain URL and not `ffmpeg:<url>` (which is what go2rtc wants):
    the one `stream_source()` string is read by two different consumers.
    Home Assistant's own stream/snapshot pipeline opens it with FFmpeg
    and so needs a real URL - an `ffmpeg:` prefix makes it fail with
    "Protocol not found". go2rtc, by contrast, can only demux this
    camera's DHAV through its `ffmpeg:` source; its plain `http` source
    can't. The two needs conflict, and the proven-working one is FFmpeg
    reading the plain URL, so that's what we return. The managed go2rtc
    may still register as a WebRTC provider (it does for any `http`
    source) but it can't produce a stream here; the live view and stills
    go through the HLS path, which works. If a frontend insists on
    WebRTC and shows nothing, use the default (HLS) stream.

    Opening the camera wakes it and starts a session; stills do the same
    (use_stream_for_stills keeps them on the stream rather than needing a
    separate snapshot channel the VD1 doesn't have). Because the camera
    is served over the LAN unauthenticated, HomeKit Bridge and other
    FFmpeg-based consumers can take stream_source() verbatim.
    """

    _attr_name = None  # the device's name
    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(self, conn, entry: ConfigEntry) -> None:
        ImouVd1Entity.__init__(self, conn, entry)
        Camera.__init__(self)
        self._attr_unique_id = f"{entry.entry_id}-camera"

    @property
    def use_stream_for_stills(self) -> bool:
        # The VD1 has no separate snapshot endpoint, so stills are a
        # keyframe pulled from the stream - the same wake-on-demand path
        # as the live view.
        return True

    @property
    def is_streaming(self) -> bool:
        return self._conn.streaming

    async def stream_source(self) -> str | None:
        return stream_url(self.hass, self._conn.host)
