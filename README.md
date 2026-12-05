# Imou VD1 for Home Assistant

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/hacs/integration)

Custom [HACS](https://hacs.xyz/) integration for Home Assistant that gets the video stream of an Imou VD1 (battery door view camera) **locally**, without the Imou cloud streaming API.

The VD1 has no RTSP server. This integration speaks the camera's two local protocols instead (DVRIP on port 37777 and the Dahua HTTP video protocol on port 8086) and republishes the camera's raw DHAV stream over a plain HTTP endpoint that [go2rtc](https://github.com/AlexxIT/go2rtc) can turn into RTSP/WebRTC for Home Assistant, Scrypted, HomeKit and anything else.

## How it behaves

The camera is **only contacted while someone is watching**, the same way the Imou app works:

1. A client (go2rtc's FFmpeg, normally) requests the stream endpoint.
2. If the camera is asleep and does not answer, it is woken through the Imou Cloud OpenAPI (optional, see below), then the control and video connections are opened. From cold this takes a few seconds; an awake camera answers in well under a second.
3. Video flows to every connected client. A control-channel keepalive keeps the camera awake for as long as the session lasts.
4. When the last client disconnects, the session is kept up for 15 more seconds in case the client comes straight back (Home Assistant takes a snapshot and then opens the live view, go2rtc restarts FFmpeg), then everything is closed and the camera is free to fall asleep again.

Waking a sleeping camera is the one thing that still needs the cloud: the camera's radio only listens to Imou's servers while it sleeps. The wake-up call is only made when a session starts from cold and a direct connection failed, so it amounts to a handful of API calls a day rather than a permanent cloud dependency. Without cloud credentials the integration still works whenever the camera is awake (for example when it is on mains power and configured not to sleep, or right after someone pressed its button).

Entities: a **Wake** button that sends the cloud wake-up call. There is deliberately no camera entity; go2rtc provides it. There is no motion sensor either: motion events come over the control channel, which is only open while streaming.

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

## Using the stream

The stream is served at

```
http://<home-assistant-host>:8123/api/imou_vd1/stream/<camera-ip>
```

for example `http://192.168.1.10:8123/api/imou_vd1/stream/192.168.1.51`. The config entry id works in place of the IP as well. The endpoint requires no authentication, so anyone on your network who knows the camera's IP can pull the video. The response is the camera's raw DHAV container; as long as nobody is connected to this URL, the camera is left alone.

### go2rtc

go2rtc cannot read DHAV itself, but FFmpeg can, so use go2rtc's `ffmpeg:` source. go2rtc only starts FFmpeg while someone is watching, which is exactly what makes the on-demand behaviour above work end to end:

```yaml
streams:
  doorbell:
    - ffmpeg:http://192.168.1.10:8123/api/imou_vd1/stream/192.168.1.51#video=copy#audio=copy
```

Then use `rtsp://<go2rtc-host>:8554/doorbell` wherever you need the camera: Home Assistant's Generic Camera integration, Scrypted, Frigate. With the go2rtc add-on, Home Assistant needs `go2rtc: url: http://<addon-hostname>:1984` in `configuration.yaml` so its WebRTC playback uses that same instance.

Expect the first picture to take up to about 8 seconds when the camera was asleep. Clients that connect while a session is already running are started at the next keyframe.

### HomeKit

HomeKit (both Home Assistant's HomeKit Bridge and Scrypted) only accepts H.264. The VD1 can be switched from H.265 to H.264 with the Dahua config tool, or go2rtc can transcode (`#video=h264`, expensive on a Raspberry Pi). HomeKit expects cameras to answer at any time, so every live view, snapshot or recording will wake the camera; that is the trade-off of letting it sleep.

## Development

Structure:

```
cli.py                              # Standalone CLI: always-on variant of the protocol for testing in isolation
custom_components/imou_vd1/
├── __init__.py        # Config entry setup/teardown
├── config_flow.py      # UI-based configuration flow
├── const.py             # Constants (DOMAIN etc.)
├── connection.py          # Protocol library: wake-up, DVRIP, HTTP/8086 streaming, on-demand session
├── stream.py               # HTTP view that exposes the stream for go2rtc
├── button.py                 # Button entity to force a cloud wake-up
├── entity.py                   # Shared device_info() helper
├── manifest.json                # HA integration manifest
├── strings.json                  # Config flow UI text (source of truth)
└── translations/                  # Translations for the config flow UI (en.json)
```

`connection.py` has no Home Assistant imports and can be exercised standalone. `cli.py` is an earlier, self-contained copy of the same wire protocol that keeps both channels open for as long as it runs; it is useful for checking that the camera talks at all.
