#!/usr/bin/env python3
"""Live video for iOS devices.

WebDriverAgent runs an MJPEG server (`appium:mjpegServerPort`). On a real
iPhone Appium forwards that port to the same port on this Mac; a simulator's
WDA listens on it directly. `wda_mjpeg_frames` reads that stream and yields
bare JPEGs, so the controller can re-frame them with its own boundary
(`frame`), the same as the Android stream.

When there is no MJPEG port (the session was created without one, or WDA
can't be reached on it), `polled_frames` takes screenshots through the Appium
session instead and turns each PNG into a JPEG with ffmpeg. Slower (about
one or two frames a second), but it works with any session.
"""
import shutil
import socket
import subprocess
import time

MAX_BUFFERED_BYTES = 5_000_000
MAX_HEADER_BYTES = 16 * 1024


class NoFrames(OSError):
    """The MJPEG server could not be reached or sent no picture in time."""


def _jpeg_end(buf, start):
    """Index just past the EOI of the JPEG starting at `start`, or -1."""
    i = start + 2
    n = len(buf)
    while i < n - 1:
        if buf[i] == 0xFF and buf[i + 1] == 0xD9:
            return i + 2
        i += 2 if buf[i] == 0xFF and buf[i + 1] == 0x00 else 1
    return -1


class MjpegParser:
    """Turns a multipart MJPEG body, whatever its boundary, into JPEG frames.

    Each part's `Content-Length` is used when it has one (WDA sends it), so a
    JPEG that happens to contain FFD9 inside isn't cut short. A part without
    it is read from its SOI to its EOI.
    """

    def __init__(self):
        self.buf = b""

    def feed(self, data):
        self.buf += data
        frames = []
        while True:
            frame = self._next()
            if frame is None:
                break
            frames.append(frame)
        if len(self.buf) > MAX_BUFFERED_BYTES:
            self.buf = b""  # garbage that never became a frame
        return frames

    def _next(self):
        """The next complete frame in the buffer, or None until more data comes."""
        while True:
            buf = self.buf
            soi = buf.find(b"\xff\xd8")
            head_end = buf.find(b"\r\n\r\n")
            if head_end == -1 or (soi != -1 and soi < head_end):
                break  # no part header before the picture: scan SOI..EOI
            length = _content_length(buf[:head_end])
            body_at = head_end + 4
            if not length:
                self.buf = buf[body_at:]  # header without a length: scan the body
                continue
            if len(buf) < body_at + length:
                return None
            frame = buf[body_at:body_at + length]
            self.buf = buf[body_at + length:]
            if frame[:2] == b"\xff\xd8":
                return frame
            # Not a JPEG part: skip it and look at the next one.
        buf = self.buf
        soi = buf.find(b"\xff\xd8")
        if soi == -1:
            return None
        end = _jpeg_end(buf, soi)
        if end == -1:
            self.buf = buf[soi:]
            return None
        self.buf = buf[end:]
        return buf[soi:end]


def _content_length(header_block):
    """Content-Length in a block of part headers, or None."""
    for line in header_block.decode("latin-1", "replace").split("\r\n"):
        name, _, value = line.partition(":")
        if name.strip().lower() == "content-length":
            try:
                return int(value.strip())
            except ValueError:
                return None
    return None


def _read_http_head(sock):
    """Read up to the end of the HTTP response headers; return (status, rest)."""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            raise NoFrames("MJPEG server closed the connection before answering")
        data += chunk
        if len(data) > MAX_HEADER_BYTES:
            raise NoFrames("MJPEG server sent an oversized header")
    head, _, rest = data.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
    parts = status_line.split()
    status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    return status, rest


def wda_mjpeg_frames(port, host="127.0.0.1", first_frame_secs=5.0, idle_resend_secs=1.0,
                     connect_timeout=3.0):
    """Yield JPEG frames from WDA's MJPEG server until the consumer stops.

    Raises NoFrames when the server can't be reached, answers with an error,
    or sends no picture within `first_frame_secs`. While the screen is idle
    the last frame is re-sent every `idle_resend_secs`, so viewers don't stall
    and a viewer that went away is noticed by the next write. Returns when
    the server closes the stream after it has sent frames.
    """
    try:
        sock = socket.create_connection((host, port), timeout=connect_timeout)
    except OSError as e:
        raise NoFrames(f"MJPEG server on {host}:{port} unreachable: {e}") from None
    try:
        sock.settimeout(first_frame_secs)
        sock.sendall(f"GET / HTTP/1.1\r\nHost: {host}:{port}\r\n"
                     "Accept: multipart/x-mixed-replace\r\nConnection: close\r\n\r\n".encode())
        try:
            status, rest = _read_http_head(sock)
        except socket.timeout:
            raise NoFrames(f"MJPEG server on {host}:{port} did not answer") from None
        except OSError as e:
            raise NoFrames(f"MJPEG server on {host}:{port} failed: {e}") from None
        if status != 200:
            raise NoFrames(f"MJPEG server on {host}:{port} answered HTTP {status}")
        parser = MjpegParser()
        last = None
        started = time.monotonic()
        pending = parser.feed(rest)
        sock.settimeout(idle_resend_secs)
        while True:
            for frame in pending:
                last = frame
                yield frame
            pending = []
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                if last is None:
                    if time.monotonic() - started >= first_frame_secs:
                        raise NoFrames(f"MJPEG server on {host}:{port} sent no frame "
                                       f"in {first_frame_secs:g}s") from None
                    continue
                yield last
                continue
            except OSError as e:
                if last is None:
                    raise NoFrames(f"MJPEG stream on {host}:{port} failed: {e}") from None
                return
            if not chunk:
                if last is None:
                    raise NoFrames(f"MJPEG server on {host}:{port} closed without a frame")
                return
            pending = parser.feed(chunk)
    finally:
        sock.close()


def ffmpeg_available():
    return shutil.which("ffmpeg") is not None


def png_to_jpeg(png, quality=5):
    """One PNG screenshot as a JPEG (ffmpeg, the same encoder Android uses)."""
    result = subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "png_pipe", "-i", "-",
                             "-f", "mjpeg", "-q:v", str(quality), "-"],
                            input=png, capture_output=True, timeout=20)
    jpeg = result.stdout
    if not jpeg.startswith(b"\xff\xd8"):
        raise RuntimeError("ffmpeg could not turn the screenshot into a JPEG: "
                           + result.stderr.decode(errors="replace").strip()[:200])
    return jpeg


def polled_frames(screenshot_png, fps=2.0, to_jpeg=png_to_jpeg, sleep=time.sleep):
    """Yield JPEGs made from `screenshot_png()` at most `fps` times a second.

    The first failure is raised; a later one only ends the stream, since the
    response is already under way by then.
    """
    interval = 1.0 / fps if fps > 0 else 0.5
    first = True
    while True:
        started = time.monotonic()
        try:
            frame = to_jpeg(screenshot_png())
        except Exception:
            if first:
                raise
            return
        first = False
        yield frame
        left = interval - (time.monotonic() - started)
        if left > 0:
            sleep(left)
