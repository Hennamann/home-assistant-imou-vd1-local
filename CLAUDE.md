# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Repository state

A HACS custom integration for Home Assistant (`custom_components/imou_vd1/`) for the Imou VD1 battery door camera, plus `cli.py`, a standalone stdlib-only script that speaks the same wire protocol. There is no build system, package manifest, test suite, or linter config. Do not invent build/test/lint tooling that isn't here; if you add tests or dependencies, set up the corresponding manifest/config as part of that change. Bump `manifest.json`'s `version` on user-visible changes.

The two copies of the protocol are deliberately separate:

- `custom_components/imou_vd1/connection.py` is the one the integration uses. It imports nothing from `homeassistant`, so it can be smoke-tested standalone (monkeypatch `open_dvrip_connection`/`open_http_connection`/`wake_camera` with fakes).
- `cli.py` is an earlier always-on variant (both channels held open for the life of the process, output over a plain `http.server`). Its docstring refers to `lib.py` and an `__init__.py` from the repo this was extracted from; ignore that. Keep `cli.py` free of imports from the component, and run it as `python3 cli.py ...`.

There's no test suite; verifying a change means running against a real camera (or a fake one) and checking the byte stream / logs.

## Architecture (the integration)

**On demand, not always on.** Nothing is connected at setup. `CameraConnection` (connection.py) hands out video through `acquire()`/`release()`: the first `acquire()` starts a `_Session` thread, and `IDLE_TIMEOUT` (15 s) after the last `release()` the session is torn down so the camera can fall asleep. A `_Session` brings up two channels, in this order, and ends as a whole if either dies:

1. **DVRIP/37777 control channel**: login, `eventManager.attach`, then a 5 s `A1` keepalive (`dvrip_keepalive`). The keepalive is the only reason this channel exists: without it the camera sleeps after ~35 s. Events read off the socket are logged at debug level and otherwise ignored (`_drain_dvrip` just keeps the socket drained).
2. **HTTP/8086 video channel**: `realmonitor.xav` with HTTP Digest auth and `PLAY` (`open_http_connection`), its own 30 s keepalive (`http_keepalive`, required even though DVRIP is alive), and `stream_to_stdout` (misnomer: writes to any `write()/flush()` sink) demuxing the `0x24` transport framing into DHAV frames pushed into the `Broadcaster`.

Connecting uses `_connect_or_wake`: bare connect, and if that fails, `wake_camera` through the Imou Cloud OpenAPI (a no-op without `imou_app_id`/`imou_app_secret`/`imou_device_id`), a 2 s settle, one retry. The cloud is never tried first.

**`Broadcaster`** fans each write out to all attached sinks and drops sinks whose `write()` raises. `drop_all()` calls `abort()` on sinks when a session dies on its own, so clients disconnect and reconnect (which starts a fresh session) instead of waiting forever.

**`stream.py`** registers `/api/imou_vd1/stream/{camera}` (`camera` = config entry id or the camera host; unauthenticated). A GET calls `acquire()` in an executor, only then sends headers (503 with the reason on failure), attaches a `_QueueSink` to the broadcaster, and `release()`s when the client leaves. `_QueueSink` never blocks the video thread: it queues, bounds its backlog (dropping to the newest keyframe when behind), and starts a late-joining client at the next keyframe because FFmpeg's DHAV probe needs the stream to begin with a complete `DHAV` frame. `stream_url()` builds the endpoint's absolute URL from `hass.config.api` (Home Assistant's own listen address, not a reverse proxy).

**`camera.py`** is a `Camera` with `CameraEntityFeature.STREAM` whose `stream_source()` is the plain `stream_url()` (no scheme prefix) and `use_stream_for_stills=True`. Home Assistant's own `stream` component opens that URL with FFmpeg, which demuxes DHAV natively, so the live view (HLS), stills (keyframe off the stream) and `camera.record` all work with nothing else installed. Design history: a `ffmpeg:<url>` source was tried first so the managed go2rtc would do WebRTC, but the single `stream_source()` string is read by two consumers with opposite needs - Home Assistant's own stream/snapshot pipeline opens it with FFmpeg and chokes on the `ffmpeg:` prefix ("Protocol not found"), while go2rtc can only demux this camera through `ffmpeg:` (its `http` source has no DHAV). The FFmpeg-reads-a-plain-URL path is the proven one (the go2rtc add-on worked that way), so the integration uses it and does not route through go2rtc. The managed go2rtc may still attach as a WebRTC provider for the `http` source but cannot produce a picture; normal dashboard use plays HLS and never invokes it. Don't re-add an `ffmpeg:` prefix to "use go2rtc": it breaks the HA stream/snapshot path that is what actually works here.

**Entities**: `camera` and a `button` (Wake). The motion `binary_sensor` of 0.2.x was removed because it needed the control channel to be permanently open; `__init__.py` deletes stale registry entries of platforms not in `PLATFORMS` on setup.

**Socket teardown**: close sockets with `shutdown()` before `close()` (`_shutdown_and_close`), otherwise a thread blocked in `recv()` is not reliably unblocked and `close()` times out.

## Protocol notes worth knowing before touching the wire-level code

- HTTP/8086 Digest auth: `HA2` is computed with method `GET`, not `PLAY`, even though the request line says `PLAY` (confirmed against a packet capture).
- The HTTP/8086 channel query param is 1-indexed (`channel + 1`); DVRIP is 0-indexed. Config `channel`/`stream` are DVRIP-style (0-indexed).
- Transport framing is `0x24` + 1 reserved byte + big-endian uint32 length, body always starting with `DHAV`. `strip_transport_framing` discards interleaved `HTTP/1.1 ...` keepalive replies, and on any other unexpected byte it resyncs to the next real frame (a `0x24` with `DHAV` at +6, via `_next_frame_start`) rather than raising, logging the skipped bytes once. It never dies on a stray byte: a session-killing `RuntimeError` here drops video for every client.
- DHAV frames: `DHAV` tag, type byte (`0xFC` video keyframe, `0xFD` P-frame, `0xF0`/`0xF1` audio), little-endian uint32 total length at offset 12. `dhav_keyframe_offset` is the shared helper for finding a keyframe.
- go2rtc has no DHAV demuxer; only FFmpeg does. The integration serves a plain HTTP endpoint and lets Home Assistant's FFmpeg-backed `stream` play it. A *separate* go2rtc must use an `ffmpeg:http://...` source, and FFmpeg's `dhav` probe requires the stream to begin on a `DHAV` frame header (which the view guarantees by starting each client at a keyframe).
