"""VD1 camera protocol implementation - HA-agnostic, stdlib-only.

Adapted from the standalone cli.py in the repo root. Speaks the camera's
two local channels: DVRIP/37777 (login + A1 keepalive, which is what
keeps the camera awake) and HTTP/8086 realmonitor.xav (HTTP Digest auth,
PLAY) whose DHAV-framed bytes get fanned out to any number of consumers
via Broadcaster. A sleeping camera that doesn't answer is woken through
the Imou Cloud OpenAPI, if credentials were given.

Unlike cli.py, which holds both channels open for as long as the process
runs, this module streams on demand: nothing is connected while nobody
is watching, so the camera is free to fall asleep. The first client to
attach starts a session that brings both channels up; the session is
torn down a short while after the last client leaves. See
CameraConnection.acquire()/release().

This module imports nothing from `homeassistant`, so it can be run and
smoke-tested standalone exactly like cli.py.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import socket
import struct
import threading
import time
import uuid
from urllib.error import HTTPError
from urllib.request import Request, urlopen

_LOGGER = logging.getLogger(__name__)

IMOU_DATA_CENTERS = {
    "sg": "https://openapi-sg.easy4ip.com:443/openapi",
    "fk": "https://openapi-fk.easy4ip.com:443/openapi",
    "or": "https://openapi-or.easy4ip.com:443/openapi",
}

# Reverse-engineered from a packet capture of the official app: the
# HTTP/8086 video connection has its own idle timeout, separate from
# (and not covered by) any DVRIP control-channel heartbeat.
HTTP_KEEPALIVE_INTERVAL = 30.0

# Without a periodic A1 on the DVRIP control socket, the device falls
# back asleep after a period of silence (observed after ~35s).
DVRIP_KEEPALIVE_INTERVAL = 5.0

# How long to wait after a cloud wake-up before the device answers on
# its sockets again.
WAKE_SETTLE_DELAY = 2.0

# Session pacing (see CameraConnection): how long a client may wait for
# video to start flowing - a cold start is wake-up + settle + two logins
# + the first frame - and how long a session outlives its last client
# before being torn down. The grace period exists because consumers
# routinely reconnect within seconds (a snapshot followed by a live
# view, go2rtc restarting FFmpeg), and each cold start costs a cloud
# wake-up call and several seconds of black screen.
SESSION_START_TIMEOUT = 30.0
IDLE_TIMEOUT = 15.0

# Per-chunk framing on the HTTP/8086 "Private" transport: 0x24 sync byte,
# 1 reserved byte, then a big-endian uint32 body length; the body starts
# with the "DHAV" ASCII tag.
FRAME_MARKER = 0x24
FRAME_HEADER_SIZE = 6
# No real transport frame is anywhere near this large; a length past it
# means we've lost sync and read 4 bytes of something else as a length.
MAX_FRAME_LEN = 4 * 1024 * 1024


# ============================================================
# CLOUD WAKE-UP (Imou OpenAPI)
# ============================================================

def calc_sign(app_secret, timestamp, nonce):
    source = f"time:{timestamp},nonce:{nonce},appSecret:{app_secret}"
    password = hashlib.sha256(app_secret.encode("utf-8")).hexdigest().lower()
    digest = hmac.new(
        password.encode("utf-8"), source.encode("utf-8"), hashlib.sha256
    ).digest()
    return base64.b64encode(digest).decode("utf-8")


def call_openapi(base_url, method, app_id, app_secret, params, timeout=10):
    timestamp = int(time.time())
    nonce = str(uuid.uuid4())
    body = {
        "system": {
            "ver": "1.0",
            "appId": app_id,
            "sign": calc_sign(app_secret, timestamp, nonce),
            "time": timestamp,
            "nonce": nonce,
        },
        "id": str(uuid.uuid4()),
        "params": params,
    }
    req = Request(
        f"{base_url}/{method}",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            response_body = json.loads(resp.read().decode("utf-8"))
    except HTTPError as e:
        response_body = json.loads(e.read().decode("utf-8"))

    result = response_body.get("result", {})
    if result.get("code") != "0":
        raise RuntimeError(
            f"{method} failed: code={result.get('code')} msg={result.get('msg')}"
        )
    return result.get("data", {})


def wake_camera(app_id, app_secret, device_id, data_center):
    if not (app_id and app_secret and device_id):
        return

    base_url = IMOU_DATA_CENTERS[data_center]

    token = call_openapi(base_url, "accessToken", app_id, app_secret, {})["accessToken"]

    call_openapi(base_url, "wakeUpDevice", app_id, app_secret, {
        "token": token,
        "deviceId": device_id,
        "url": "/device/wakeup",
    })


# ============================================================
# HTTP/8086 DIGEST AUTH + STREAM
# ============================================================

def md5(s):
    return hashlib.md5(s.encode()).hexdigest()


def recv_until(sock, marker=b"\r\n\r\n"):
    data = bytearray()

    while marker not in data:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk

    pos = data.find(marker)

    if pos < 0:
        return bytes(data), b""

    end = pos + len(marker)

    return bytes(data[:end]), bytes(data[end:])


def digest_challenge(headers):
    m = re.search(r'WWW-Authenticate:\s*Digest\s+([^\r\n]+)', headers, re.I)

    if not m:
        raise RuntimeError("Did not find Digest challenge")

    fields = dict(re.findall(r'(\w+)="([^"]*)"', m.group(1)))

    return fields["realm"], fields["nonce"]


def make_http_request(host, port, path, cseq, authorization=None):
    lines = [
        f"PLAY {path} HTTP/1.1",
        "Accpet-Sdp: Private",
    ]

    if authorization:
        lines.append(f"Authorization: {authorization}")

    lines += [
        "Connection: keep-alive",
        f"Cseq: {cseq}",
        f"Host: {host}:{port}",
        "Speed: 1.000000",
        "User-Agent: Http Stream Client/1.0",
        "",
        "",
    ]

    return "\r\n".join(lines).encode()


def _next_frame_start(buffer, start, end):
    """Index of the next real frame at or after `start`, or None if the
    buffer doesn't contain one yet. A frame is the FRAME_MARKER byte,
    one reserved byte, a 4-byte length, then a body that always begins
    with the b"DHAV" tag - so a genuine start is a marker byte with
    b"DHAV" exactly FRAME_HEADER_SIZE bytes later. Keying resync on that
    pair (not the marker alone) steps over the stray 0x24 bytes that
    turn up inside frame payloads."""
    search = start
    while True:
        tag = buffer.find(DHAV_MAGIC, search, end)
        if tag == -1:
            return None

        candidate = tag - FRAME_HEADER_SIZE
        if candidate >= start and buffer[candidate] == FRAME_MARKER:
            return candidate

        search = tag + 1


def strip_transport_framing(buffer):
    """Pop every complete framed chunk off the front of buffer, joined
    into one payload with each chunk's transport header stripped. Any
    trailing partial chunk is left in buffer for the next call.

    The byte stream isn't always clean: a 'HTTP/1.1 ...' reply to our own
    ping (see http_keepalive) can be interleaved into it, and in practice
    the odd unexpected byte shows up between frames too. Neither can be
    allowed to kill the session - a live video demuxer that aborts on one
    stray byte just drops the stream for everyone - so anything that
    isn't a frame or a recognised HTTP reply is skipped by resyncing to
    the next real frame, and the skip is logged so it can be diagnosed."""
    parts = []
    pos = 0
    end = len(buffer)
    skipped = 0
    first_skip = None

    def resync(from_pos):
        nonlocal skipped, first_skip
        nxt = _next_frame_start(buffer, from_pos, end)
        target = nxt if nxt is not None else max(from_pos, end - (FRAME_HEADER_SIZE + 4))
        if first_skip is None:
            first_skip = bytes(buffer[pos:pos + 16])
        skipped += target - pos
        return target, nxt is not None

    while end - pos >= FRAME_HEADER_SIZE:
        if buffer[pos] == FRAME_MARKER:
            frame_len = int.from_bytes(buffer[pos + 2:pos + 6], "big")

            if not (DHAV_HEADER_SIZE <= frame_len <= MAX_FRAME_LEN):
                pos, found = resync(pos + 1)
                if not found:
                    break
                continue

            body = pos + FRAME_HEADER_SIZE
            if end - body < 4:
                break  # header's here but not yet the bytes that confirm it

            if buffer[body:body + 4] != DHAV_MAGIC:
                pos, found = resync(pos + 1)
                if not found:
                    break
                continue

            total = FRAME_HEADER_SIZE + frame_len
            if end - pos < total:
                break  # whole frame not buffered yet

            parts.append(buffer[body:pos + total])
            pos += total
            continue

        if buffer[pos:pos + 5] == b"HTTP/":
            header_end = buffer.find(b"\r\n\r\n", pos)
            if header_end == -1:
                break  # header not fully buffered yet, wait for more
            pos = header_end + 4
            continue

        pos, found = resync(pos + 1)
        if not found:
            break

    if skipped:
        _LOGGER.warning(
            "Resynced past %d unexpected byte(s) in the video stream (started with %s)",
            skipped,
            first_skip.hex(" ") if first_skip else "?",
        )

    del buffer[:pos]

    return b"".join(parts)


# A DHAV frame starts with the b"DHAV" tag, carries its packet type in
# the next byte, and its total length (header + body + 8-byte b"dhav"
# tail) as a little-endian uint32 at offset 12.
DHAV_MAGIC = b"DHAV"
DHAV_HEADER_SIZE = 16
DHAV_TYPE_KEYFRAME = 0xFC


def dhav_keyframe_offset(payload, newest=False):
    """Offset of a video keyframe in payload - the first one, or with
    newest=True the last one - or None if there isn't one. Callers use
    this to resync a consumer that has fallen behind, so None must
    always mean "don't resync" and never "throw this away": anything
    unrecognised on the wire has to degrade to passing bytes through
    untouched, not to a dead stream.

    Nothing guarantees the caller's slice begins on a DHAV boundary, so
    a mismatched tag is a cue to scan forward for the next one rather
    than to give up - a resync only needs *a* keyframe, not a complete
    parse of everything before it."""
    found = None
    pos = 0
    end = len(payload)

    while pos + DHAV_HEADER_SIZE <= end:
        if payload[pos:pos + 4] != DHAV_MAGIC:
            pos = payload.find(DHAV_MAGIC, pos)
            if pos == -1:
                break

            continue

        if payload[pos + 4] == DHAV_TYPE_KEYFRAME:
            if not newest:
                return pos

            found = pos

        frame_len = int.from_bytes(payload[pos + 12:pos + 16], "little")
        # A length too short to even cover its own header is garbage
        # (most likely a b"DHAV" byte sequence inside frame data), so
        # step past the tag and go looking for the real next one.
        pos += frame_len if frame_len >= DHAV_HEADER_SIZE else 4

    return found


def open_http_connection(host, port, username, password, channel, stream):
    """Open, Digest-authenticate, and PLAY one HTTP/8086 realmonitor.xav
    connection, then read the SDP. Returns (sock, buffer, ping_path):
    `buffer` holds any DHAV bytes that arrived packed into the same
    read(s) as the SDP, `ping_path` is the query string http_keepalive needs.
    Closes the socket itself and re-raises on any failure along the way."""
    # This HTTP/8086 endpoint is 1-indexed for the channel query
    # parameter, unlike the 0-indexed DVRIP channel/stream convention.
    http_channel = channel + 1

    # method=3 makes the camera close the connection right after
    # replying 200 OK (a teardown); method=2 is the keepalive value
    # observed in real traffic, used here for the ping instead.
    ping_path = f"/live/realmonitor.xav?channel={http_channel}&subtype={stream}&method=2"
    request_path = f"/live/realmonitor.xav?channel={http_channel}&subtype={stream}&method=0"
    # The URI in the Digest header must NOT include method=0.
    digest_uri = f"/live/realmonitor.xav?channel={http_channel}&subtype={stream}"

    sock = socket.create_connection((host, port), timeout=10)

    try:
        # 1. Provoke a Digest challenge
        sock.sendall(make_http_request(host, port, request_path, 0))

        headers, extra = recv_until(sock)
        header_text = headers.decode("latin1", errors="replace")

        if "401" not in header_text:
            raise RuntimeError("Expected HTTP 401")

        realm, nonce = digest_challenge(header_text)

        # 2. Compute Digest response (HA2 uses "GET", not "PLAY", even
        # though the request itself is PLAY - confirmed against a
        # packet capture)
        ha1 = md5(f"{username}:{realm}:{password}")
        ha2 = md5(f"GET:{digest_uri}")
        response = md5(f"{ha1}:{nonce}:{ha2}")

        authorization = (
            f'Digest '
            f'username="{username}", '
            f'realm="{realm}", '
            f'nonce="{nonce}", '
            f'uri="{digest_uri}", '
            f'response="{response}"'
        )

        # 3. Authenticated PLAY
        sock.sendall(make_http_request(host, port, request_path, 1, authorization))

        headers, extra = recv_until(sock)
        header_text = headers.decode("latin1", errors="replace")

        if "200 OK" not in header_text:
            raise RuntimeError("PLAY/authentication failed")

        # 4. Read SDP
        m = re.search(r"Private-Length:\s*(\d+)", header_text, re.I)
        private_length = int(m.group(1)) if m else 0

        buffer = bytearray(extra)

        while len(buffer) < private_length:
            chunk = sock.recv(4096)
            if not chunk:
                raise RuntimeError("Connection closed while reading SDP")
            buffer += chunk

        del buffer[:private_length]
    except Exception:
        sock.close()
        raise

    return sock, buffer, ping_path


def http_keepalive(sock, host, port, ping_path, stop_event):
    """Sends a periodic 'PLAY ...' ping on the HTTP/8086 stream socket
    itself, on a separate thread from the one reading it (safe: full
    duplex TCP, one thread only ever writes, the other only reads).
    Stops as soon as stop_event is set, without waiting out the rest of
    the current interval - the supervisor sets it the moment the reader
    side of this same channel dies, so there's no point sending on a
    socket that's about to be replaced."""
    cseq = 2

    while not stop_event.wait(HTTP_KEEPALIVE_INTERVAL):
        try:
            lines = [
                f"PLAY {ping_path} HTTP/1.1",
                "Accpet-Sdp: Private",
                "Connection: keep-alive",
                f"Cseq: {cseq}",
                f"Host: {host}:{port}",
                "User-Agent: Http Stream Client/1.0",
                "",
                "",
            ]

            sock.sendall("\r\n".join(lines).encode())
            _LOGGER.debug("HTTP: KeepAlive packet sent")

            cseq += 1
        except Exception:
            break


def stream_to_stdout(sock, buffer, out, streaming_event=None):
    """Keeps reading and demuxing frames until the connection dies,
    writing them to out. With a streaming_event, frames are only written
    while it is set (the socket keeps being drained either way, which is
    what cli.py relies on to keep its always-open session warm); without
    one, every frame is written."""
    try:
        while True:
            payload = strip_transport_framing(buffer)
            if payload and (streaming_event is None or streaming_event.is_set()):
                out.write(payload)
                out.flush()

            chunk = sock.recv(64 * 1024)
            if not chunk:
                break
            buffer += chunk
    finally:
        sock.close()


# ============================================================
# DVRIP EVENTS (eventManager.attach on port 37777, F6 JSON framing)
# ============================================================

A1_KEEPALIVE = b"\xa1" + (b"\x00" * 31)


def dvrip_keepalive(sock, stop_event):
    """Same stop_event reasoning as http_keepalive above."""
    while not stop_event.wait(DVRIP_KEEPALIVE_INTERVAL):
        try:
            sock.sendall(A1_KEEPALIVE)
            _LOGGER.debug("DVRIP: KeepAlive packet sent")
        except Exception:
            break


def compressor(data):
    out = []
    for i in range(len(data) // 2):
        value = (data[2 * i] + data[2 * i + 1]) % 62
        if value < 10:
            value += 48
        elif value < 36:
            value += 55
        else:
            value += 61
        out.append(value)
    return out


def dvrip_md5_hash(random_value, username, password):
    gen1 = "".join(chr(x) for x in compressor(hashlib.md5(password.encode("latin-1")).digest()))
    value = f"{username}:{random_value}:{gen1}"
    return hashlib.md5(value.encode("latin-1")).hexdigest().upper()


def gen2_md5_hash(random_value, realm, username, password):
    inner = hashlib.md5(f"{username}:{realm}:{password}".encode("latin-1")).hexdigest().upper()
    value = f"{username}:{random_value}:{inner}"
    return hashlib.md5(value.encode("latin-1")).hexdigest().upper()


def recv_exact(sock, size):
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("Camera closed connection")
        data.extend(chunk)
    return bytes(data)


def dvrip_login(sock, username, password):
    sock.sendall(b"\xa0\x01\x00\x00" + (b"\x00" * 20) + bytes.fromhex("05 02 01 01 00 00 a1 aa"))
    text = sock.recv(4096)[32:].decode("latin-1", errors="ignore").strip("\x00")

    realm = random_value = None
    for line in text.split("\r\n"):
        if line.startswith("Realm:"):
            realm = line[len("Realm:"):]
        elif line.startswith("Random:"):
            random_value = line[len("Random:"):]

    payload = (
        username + "&&"
        + gen2_md5_hash(random_value, realm, username, password)
        + dvrip_md5_hash(random_value, username, password)
    ).encode("latin-1")

    header = (
        b"\xa0\x05\x00\x60" + struct.pack("<I", len(payload)) + (b"\x00" * 16)
        + bytes.fromhex("05 02 00 08 00 00 a1 aa")
    )
    sock.sendall(header + payload)
    response = sock.recv(4096)

    if response[8:10] != b"\x00\x08":
        raise RuntimeError("DVRIP login failed")

    return struct.unpack("<I", response[16:20])[0]  # session


def open_dvrip_connection(host, port, username, password):
    """Open and log into one DVRIP/37777 control connection. Returns
    (sock, session) - the DVRIP analogue of open_http_connection()."""
    sock = socket.create_connection((host, port), timeout=10)
    session = dvrip_login(sock, username, password)
    sock.settimeout(None)  # block indefinitely between events

    return sock, session


def listen_events(sock, session, stop_event, on_event=None):
    """Attach to the camera's eventManager (codes=All) and, for every
    pushed event, log it at debug level and (if given) call
    on_event(body) with the raw event body. Runs until stop_event is
    set - but since the thread is blocked in recv_exact()/sock.recv(),
    stop_event alone can't interrupt an in-flight read; the caller must
    also close `sock` from another thread to unblock it. The is_set()
    check here only prevents looping back into another blocking read
    once that happens."""
    payload = json.dumps(
        {"id": 1, "method": "eventManager.attach", "params": {"codes": ["All"]}, "session": session},
        separators=(",", ":"),
    ).encode("latin-1") + b"\n\x00"

    sock.sendall(
        struct.pack("<IIIIIIII", 0xF6, len(payload), 1, 0, len(payload), 0, session, 0) + payload
    )

    while not stop_event.is_set():
        first = recv_exact(sock, 2)
        if first != b"\xf6\x00":
            recv_exact(sock, 30)
            continue

        length = struct.unpack("<I", recv_exact(sock, 30)[2:6])[0]
        body = recv_exact(sock, length)

        if b'"result"' not in body:  # skip the attach ack itself
            _LOGGER.debug("Event: %s", body)
            if on_event is not None:
                try:
                    on_event(body)
                except Exception:
                    _LOGGER.exception("imou_vd1: event subscriber raised")


# ============================================================
# HTTP VIDEO FAN-OUT
# ============================================================

class Broadcaster:
    """A write()/flush() sink - drops straight into stream_to_stdout's
    `out` parameter in place of a single file - that fans each write
    out to every currently connected client instead. A client whose
    write() raises is dropped; that's how a client that has gone away
    unregisters itself."""

    def __init__(self):
        self._lock = threading.Lock()
        self._clients = []

    def add_client(self, wfile):
        with self._lock:
            self._clients.append(wfile)
        _LOGGER.info("Broadcaster: client connected")

    def remove_client(self, wfile):
        with self._lock:
            if wfile in self._clients:
                self._clients.remove(wfile)
                _LOGGER.info("Broadcaster: client disconnected")

    def drop_all(self):
        """Detach every client and tell those that support it (abort())
        to finish. Used when the camera session behind them has ended:
        they would never see another frame, so they're better off
        reconnecting, which starts a fresh session."""
        with self._lock:
            clients, self._clients = self._clients, []

        for wfile in clients:
            abort = getattr(wfile, "abort", None)
            if abort is None:
                continue
            try:
                abort()
            except Exception:
                pass

    def write(self, data):
        with self._lock:
            clients = list(self._clients)

        for wfile in clients:
            try:
                wfile.write(data)
            except Exception:
                self.remove_client(wfile)

    def flush(self):
        with self._lock:
            clients = list(self._clients)

        for wfile in clients:
            try:
                wfile.flush()
            except Exception:
                self.remove_client(wfile)


# ============================================================
# ON-DEMAND SESSION
#
# A _Session is one period of the camera being awake and streaming. It
# brings up the DVRIP control channel first (its A1 keepalive is what
# keeps the camera from going back to sleep), then the HTTP/8086 video
# channel, and pumps DHAV frames into the Broadcaster until stopped or
# until either channel dies. Each channel's socket is shared by a
# writer (keepalive) and a reader thread, so a failure of either side
# ends the whole session rather than restarting one half: the clients
# are dropped and reconnect, which starts a fresh session (and a fresh
# wake-up, if the camera has meanwhile gone to sleep).
# ============================================================

def _connect_or_wake(conn, open_connection, stop_event):
    """Bare connect first; if that fails, cloud wake-up (a no-op without
    cloud credentials), settle, and one retry. The retry's exception is
    the caller's to report: without credentials it fails the same way
    the bare attempt did, which is the right message to surface."""
    try:
        return open_connection()
    except Exception:
        if stop_event.is_set():
            raise
        _LOGGER.debug("imou_vd1: %s not answering, trying cloud wake-up", conn.host)
        wake_camera(conn.imou_app_id, conn.imou_app_secret, conn.imou_device_id, conn.imou_data_center)
        stop_event.wait(WAKE_SETTLE_DELAY)
        return open_connection()


def _shutdown_and_close(sock):
    """Closing a socket from another thread does not reliably unblock a
    recv() that's in progress on it; shutdown() does, so do both."""
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


class _Session:
    """One streaming session. start() runs it on its own thread,
    wait_ready() blocks a client until video is flowing (or raises with
    the reason it isn't), stop() tears it down. `done` is set once every
    socket is closed; `error` holds whatever ended the session early."""

    def __init__(self, conn):
        self._conn = conn
        self._stop = threading.Event()
        self.ready = threading.Event()
        self.done = threading.Event()
        self.error = None
        self._sock_lock = threading.Lock()
        self._sockets = []
        self._thread = threading.Thread(
            target=self._run,
            daemon=True,
            name=f"imou_vd1-session-{conn.host}",
        )

    def start(self):
        self._thread.start()

    def wait_ready(self, timeout):
        if not self.ready.wait(timeout):
            raise TimeoutError(
                f"camera {self._conn.host} did not start streaming within {timeout:.0f}s"
            )
        # ready is also set when the session fails before producing
        # video, so that waiters never hang; error says which it was.
        if self.error is not None:
            raise self.error

    def stop(self):
        self._stop.set()
        self._close_sockets()

    def _track(self, sock):
        with self._sock_lock:
            self._sockets.append(sock)

    def _close_sockets(self):
        with self._sock_lock:
            sockets, self._sockets = self._sockets, []
        for sock in sockets:
            _shutdown_and_close(sock)

    def _drain_dvrip(self, sock, session):
        """Reader side of the control channel. The camera pushes event
        notifications here (logged at debug level by listen_events); the
        only reason to read them is to keep the socket drained. If the
        channel dies the camera is about to sleep, so end the session."""
        try:
            listen_events(sock, session, self._stop)
        except Exception as err:
            if not self._stop.is_set():
                self.error = ConnectionError(f"control connection lost: {err}")
        finally:
            self.stop()

    def _run(self):
        conn = self._conn
        keepalive_stops = []
        try:
            dvrip_sock, dvrip_session = _connect_or_wake(
                conn,
                lambda: open_dvrip_connection(conn.host, conn.dvrip_port, conn.username, conn.password),
                self._stop,
            )
            self._track(dvrip_sock)

            dvrip_keepalive_stop = threading.Event()
            keepalive_stops.append(dvrip_keepalive_stop)
            threading.Thread(
                target=dvrip_keepalive, args=(dvrip_sock, dvrip_keepalive_stop), daemon=True
            ).start()
            threading.Thread(
                target=self._drain_dvrip, args=(dvrip_sock, dvrip_session), daemon=True
            ).start()

            http_sock, buffer, ping_path = _connect_or_wake(
                conn,
                lambda: open_http_connection(
                    conn.host, conn.http_port, conn.username, conn.password, conn.channel, conn.stream
                ),
                self._stop,
            )
            self._track(http_sock)

            http_keepalive_stop = threading.Event()
            keepalive_stops.append(http_keepalive_stop)
            threading.Thread(
                target=http_keepalive,
                args=(http_sock, conn.host, conn.http_port, ping_path, http_keepalive_stop),
                daemon=True,
            ).start()

            _LOGGER.info("imou_vd1: %s streaming", conn.host)
            self.ready.set()

            stream_to_stdout(http_sock, buffer, conn.broadcaster)

            if not self._stop.is_set() and self.error is None:
                self.error = ConnectionError("video connection closed by camera")
        except Exception as err:
            if not self._stop.is_set() and self.error is None:
                self.error = err
        finally:
            for stop in keepalive_stops:
                stop.set()
            self.stop()

            if self.error is not None:
                if self.ready.is_set():
                    _LOGGER.warning("imou_vd1: %s stream session ended: %s", conn.host, self.error)
                else:
                    _LOGGER.warning("imou_vd1: %s could not start streaming: %s", conn.host, self.error)
            else:
                _LOGGER.info("imou_vd1: %s stream session closed", conn.host)

            self.ready.set()
            self.done.set()
            conn._session_ended(self)


# ============================================================
# CAMERA CONNECTION
# ============================================================

class CameraConnection:
    """Owns one VD1 camera's on-demand streaming. Clients call acquire()
    to register and get video flowing, and release() when they're done;
    the first acquire starts a _Session, and the session is torn down
    IDLE_TIMEOUT after the last release. Frames arrive through
    `broadcaster`, which clients attach to with add_client(). wake() is
    a one-shot best-effort cloud wake-up, independent of any session."""

    def __init__(
        self,
        host,
        username,
        password,
        *,
        dvrip_port=37777,
        http_port=8086,
        channel=0,
        stream=0,
        imou_app_id=None,
        imou_app_secret=None,
        imou_device_id=None,
        imou_data_center="fk",
        idle_timeout=IDLE_TIMEOUT,
    ):
        self.host = host
        self.username = username
        self.password = password
        self.dvrip_port = dvrip_port
        self.http_port = http_port
        self.channel = channel
        self.stream = stream
        self.imou_app_id = imou_app_id
        self.imou_app_secret = imou_app_secret
        self.imou_device_id = imou_device_id
        self.imou_data_center = imou_data_center
        self.idle_timeout = idle_timeout

        self.broadcaster = Broadcaster()

        self._lock = threading.Lock()
        self._clients = 0
        self._session = None
        self._idle_timer = None
        self._closed = False

    def wake(self):
        wake_camera(self.imou_app_id, self.imou_app_secret, self.imou_device_id, self.imou_data_center)

    @property
    def streaming(self):
        """True while a session is up and producing video."""
        session = self._session
        return session is not None and session.ready.is_set() and session.error is None

    def acquire(self, timeout=SESSION_START_TIMEOUT):
        """Register one client and block until video is flowing. Raises
        if it isn't within timeout, or if the session fails to start; the
        client is already unregistered again by then."""
        with self._lock:
            if self._closed:
                raise RuntimeError("camera connection is closed")

            self._cancel_idle_timer_locked()
            self._clients += 1

            session = self._session
            if session is None or session.done.is_set():
                _LOGGER.info("imou_vd1: %s starting stream session", self.host)
                session = self._session = _Session(self)
                session.start()

        try:
            session.wait_ready(timeout)
        except Exception:
            self.release()
            raise

    def release(self):
        """Unregister one client. The session outlives the last client
        by idle_timeout, so a quick reconnect doesn't cost a cold start."""
        with self._lock:
            if self._clients == 0:
                return

            self._clients -= 1
            if self._clients == 0 and self._session is not None:
                self._idle_timer = threading.Timer(self.idle_timeout, self._idle_teardown)
                self._idle_timer.daemon = True
                self._idle_timer.start()

    def close(self, timeout=5.0):
        """Stop streaming for good (config entry unload)."""
        with self._lock:
            self._closed = True
            self._cancel_idle_timer_locked()
            session, self._session = self._session, None

        if session is not None:
            session.stop()
            if not session.done.wait(timeout):
                _LOGGER.warning("imou_vd1: %s session did not stop within %.1fs", self.host, timeout)

        self.broadcaster.drop_all()

    def _cancel_idle_timer_locked(self):
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _idle_teardown(self):
        with self._lock:
            self._idle_timer = None
            if self._clients or self._session is None:
                return
            session, self._session = self._session, None

        _LOGGER.info("imou_vd1: %s idle for %.0fs, closing stream session", self.host, self.idle_timeout)
        session.stop()

    def _session_ended(self, session):
        """Called from the session's own thread once it has torn down."""
        with self._lock:
            if self._session is session:
                self._session = None

        # A session that died on its own leaves its clients waiting for
        # frames that will never come; drop them so they reconnect. A
        # session stopped deliberately had no clients (idle) or is being
        # unloaded (close() drops them itself).
        if session.error is not None:
            self.broadcaster.drop_all()
