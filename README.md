# Imou VD1 for Home Assistant

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/hacs/integration)

Custom [HACS](https://hacs.xyz/) integration for Home Assistant that gets the video stream of an Imou VD1 (battery door view camera) **locally**, without the Imou cloud streaming API.

The VD1 has no RTSP server. This integration speaks the camera's two local protocols instead (DVRIP on port 37777 and the Dahua HTTP video protocol on port 8086), republishes the camera's raw DHAV stream over a plain HTTP endpoint, and provides a camera entity that Home Assistant plays with its built-in FFmpeg-backed stream engine. No go2rtc add-on and no go2rtc configuration are needed; the HTTP endpoint is still there for Scrypted, Frigate or a separate go2rtc.

## How it behaves

The camera is **only contacted while someone is watching**, the same way the Imou app works:

1. A client (go2rtc's FFmpeg, normally) requests the stream endpoint.
2. If the camera is asleep and does not answer, it is woken through the Imou Cloud OpenAPI (optional, see below), then the control and video connections are opened. From cold this takes a few seconds; an awake camera answers in well under a second.
3. Video flows to every connected client. A control-channel keepalive keeps the camera awake for as long as the session lasts.
4. When the last client disconnects, the session is kept up for 15 more seconds in case the client comes straight back (Home Assistant takes a snapshot and then opens the live view, go2rtc restarts FFmpeg), then everything is closed and the camera is free to fall asleep again.

Waking a sleeping camera is the one thing that still needs the cloud: the camera's radio only listens to Imou's servers while it sleeps. The wake-up call is only made when a session starts from cold and a direct connection failed, so it amounts to a handful of API calls a day rather than a permanent cloud dependency. Without cloud credentials the integration still works whenever the camera is awake (for example when it is on mains power and configured not to sleep, or right after someone pressed its button).

Entities: a **camera** and a **Wake** button that sends the cloud wake-up call. There is no motion sensor: motion events come over the control channel, which is only open while streaming.

## Installation

### Via HACS (custom repository)

1. Go to HACS → Integrations → ⋮ → Custom repositories.
2. Add this repo with category **Integration**.
3. Search for "Imou VD1" in HACS and install it.
4. Restart Home Assistant.

### Manual

Copy `custom_components/imou_vd1` to `config/custom_components/imou_vd1` in your Home Assistant installation, and restart.

## Setup

Add the integration via **Settings → Devices & Services → Add Integration → Imou VD1**. You need the camera's IP address and its admin password (the device password from the Imou app / sticker). Channel and stream are normally 0; stream 1 is the sub stream.

The Imou Cloud fields are optional and only used to wake a sleeping camera. They come from the [Imou Open Platform](https://open.imoulife.com/): create an app to get an App ID and App Secret, and use the camera's serial number as the device ID. Pick the data center your Imou account lives in (`fk` Europe, `sg` Asia, `or` Americas).

The setup test connects to the camera once (waking it if it can) and then disconnects; nothing stays connected after setup.

## The camera entity

The camera entity works out of the box with nothing else installed: no go2rtc add-on, no go2rtc configuration, no camera YAML. Open it in a dashboard and Home Assistant plays it; snapshots come from the same stream. Both wake the camera if it is asleep, and a dashboard that shows the camera's picture tile refreshes that picture every few seconds, which keeps the camera awake for as long as the dashboard is open.

How it fits together: the camera's stream source is the plain HTTP endpoint below, and Home Assistant's built-in `stream` component plays it with FFmpeg, which demuxes the camera's DHAV container natively. This is Home Assistant's standard HLS camera path, so the live view, stills and the `camera.record` action all work.

A note on go2rtc and WebRTC: the one thing that cannot read this camera's DHAV is go2rtc's own stream reader, so the integration does not route through go2rtc. Home Assistant's managed go2rtc may still advertise itself as a WebRTC provider for the camera (it does that for any HTTP source), but it cannot produce a picture here. In normal dashboard use Home Assistant plays the HLS stream and go2rtc is never invoked. If a particular card insists on WebRTC and shows nothing, switch it to the default stream, which is HLS.

## The stream endpoint

The raw stream is served at

```
http://<home-assistant-ip>:8123/api/imou_vd1/stream/<camera-ip>
```

for example `http://192.168.1.10:8123/api/imou_vd1/stream/192.168.1.51`. The config entry id works in place of the camera IP as well. The endpoint requires no authentication, so anyone on your network who knows the camera's IP can pull the video. The response is the camera's raw DHAV container, and FFmpeg reads it directly (`ffmpeg -i <url>`); as long as nobody is connected to this URL, the camera is left alone.

### A separate go2rtc, Scrypted, Frigate

Anything backed by FFmpeg can read the endpoint directly. Scrypted's FFmpeg camera plugin takes the endpoint URL as its input. A standalone go2rtc cannot read DHAV through its `http` source, but it can through FFmpeg, so give it an `ffmpeg:` source:

```yaml
streams:
  doorbell:
    - ffmpeg:http://192.168.1.10:8123/api/imou_vd1/stream/192.168.1.51#video=copy
```

Then use `rtsp://<go2rtc-host>:8554/doorbell` wherever you need the camera. Drop `#audio=copy`-style audio options unless the camera actually sends audio; on an audio-less stream they can make FFmpeg fail.

Expect the first picture to take up to about 8 seconds when the camera was asleep. Clients that connect while a session is already running are started at the next keyframe.

### HomeKit

HomeKit (both Home Assistant's HomeKit Bridge and Scrypted) only accepts H.264. The VD1 can be switched from H.265 to H.264 with the Dahua config tool, or go2rtc can transcode (`#video=h264`, expensive on a Raspberry Pi). HomeKit expects cameras to answer at any time, so every live view, snapshot or recording will wake the camera; that is the trade-off of letting it sleep.

The camera's stream source is already a plain URL, so the HomeKit Bridge can use the camera entity directly; `video_codec: copy` avoids re-encoding when the camera is set to H.264:

```yaml
homekit:
  - filter:
      include_entities:
        - camera.192_168_1_51
    entity_config:
      camera.192_168_1_51:
        video_codec: copy
```

## Development

Structure:

```
cli.py                              # Standalone CLI: always-on variant of the protocol for testing in isolation
custom_components/imou_vd1/
├── __init__.py        # Config entry setup/teardown
├── config_flow.py      # UI-based configuration flow
├── const.py             # Constants (DOMAIN etc.)
├── connection.py          # Protocol library: wake-up, DVRIP, HTTP/8086 streaming, on-demand session
├── stream.py               # HTTP view that exposes the raw DHAV stream
├── camera.py                 # Camera entity, played through Home Assistant's go2rtc
├── button.py                   # Button entity to force a cloud wake-up
├── entity.py                   # Shared device_info() helper
├── manifest.json                # HA integration manifest
├── strings.json                  # Config flow UI text (source of truth)
└── translations/                  # Translations for the config flow UI (en.json)
```

`connection.py` has no Home Assistant imports and can be exercised standalone. `cli.py` is an earlier, self-contained copy of the same wire protocol that keeps both channels open for as long as it runs; it is useful for checking that the camera talks at all.
