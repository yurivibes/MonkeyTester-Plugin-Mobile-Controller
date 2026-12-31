"""iOS live stream (WDA MJPEG proxy + screenshot fallback) and the iOS long-press,
with Appium mocked and WDA's MJPEG server played by a local socket server."""
import io
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from email.message import Message
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import android_stream  # noqa: E402
import device_controller as controller  # noqa: E402
import fake_adb  # noqa: E402
import ios_stream  # noqa: E402

controller._virtual.avd_home = tempfile.mkdtemp(prefix="mt-no-avds-")
controller._virtual.simctl = ["mt-test-no-simctl"]

FAKE_ADB = str(ROOT / "tests" / "fake_adb.py")
UDID = "00008030-ABCDEF"


def jpeg(tag):
    """A JPEG-shaped blob. The FFD9 inside the payload checks that a part's
    Content-Length wins over scanning for the end marker."""
    return b"\xff\xd8\xff\xe0" + tag + b"\xff\xd9inside" + tag + b"\xff\xd9"


def wda_part(frame, boundary=b"--BoundaryString", length=True):
    """One part the way WDA's FBMjpegServer writes it."""
    head = boundary + b"\r\nContent-type: image/jpg\r\n"
    if length:
        head += b"Content-Length: %d\r\n" % len(frame)
    return head + b"\r\n" + frame + b"\r\n\r\n"


class FakeWda:
    """A local MJPEG server shaped like WDA's: one HTTP header, then parts."""

    def __init__(self, frames, status=b"200 OK", hold_open=True, interval=0.05):
        self.frames, self.status, self.hold_open, self.interval = frames, status, hold_open, interval
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.connections = 0
        self.stop = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

    def _client(self, conn):
        try:
            conn.recv(4096)
            conn.sendall(b"HTTP/1.0 " + self.status + b"\r\nServer: WDA MJPEG Server\r\n"
                         b"Connection: close\r\nMax-Age: 0\r\nExpires: 0\r\n"
                         b"Cache-Control: no-cache, private\r\nPragma: no-cache\r\n"
                         b"Content-Type: multipart/x-mixed-replace; boundary=--BoundaryString\r\n\r\n")
            for frame in self.frames:
                conn.sendall(wda_part(frame))
                time.sleep(self.interval)
            while self.hold_open and not self.stop.is_set():
                time.sleep(0.05)
        except OSError:
            pass
        finally:
            conn.close()

    def close(self):
        self.stop.set()
        self.sock.close()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class MjpegParserTests(unittest.TestCase):
    def test_wda_parts_byte_by_byte_keep_their_full_length(self):
        body = b"".join(wda_part(jpeg(t)) for t in (b"a", b"b", b"c"))
        parser, frames = ios_stream.MjpegParser(), []
        for i in range(len(body)):
            frames += parser.feed(body[i:i + 1])
        self.assertEqual(frames, [jpeg(b"a"), jpeg(b"b"), jpeg(b"c")])

    def test_parts_without_length_are_cut_at_the_end_marker(self):
        frame = b"\xff\xd8abc\xff\xd9"
        body = wda_part(frame, length=False) * 2
        self.assertEqual(ios_stream.MjpegParser().feed(body), [frame, frame])

    def test_non_jpeg_part_is_skipped(self):
        body = wda_part(b"not an image") + wda_part(jpeg(b"x"))
        self.assertEqual(ios_stream.MjpegParser().feed(body), [jpeg(b"x")])

    def test_any_boundary_name_works(self):
        body = wda_part(jpeg(b"z"), boundary=b"--whatever")
        self.assertEqual(ios_stream.MjpegParser().feed(body), [jpeg(b"z")])


class WdaMjpegReaderTests(unittest.TestCase):
    def test_reads_frames_from_the_server(self):
        wda = FakeWda([jpeg(b"1"), jpeg(b"2")])
        try:
            frames = ios_stream.wda_mjpeg_frames(wda.port)
            self.assertEqual([next(frames), next(frames)], [jpeg(b"1"), jpeg(b"2")])
            frames.close()
        finally:
            wda.close()

    def test_idle_screen_resends_the_last_frame(self):
        wda = FakeWda([jpeg(b"only")])
        try:
            frames = ios_stream.wda_mjpeg_frames(wda.port, idle_resend_secs=0.1)
            self.assertEqual([next(frames) for _ in range(3)], [jpeg(b"only")] * 3)
            frames.close()
        finally:
            wda.close()

    def test_nothing_listening_is_no_frames(self):
        with self.assertRaises(ios_stream.NoFrames):
            next(ios_stream.wda_mjpeg_frames(free_port()))

    def test_error_status_is_no_frames(self):
        wda = FakeWda([], status=b"404 Not Found", hold_open=False)
        try:
            with self.assertRaises(ios_stream.NoFrames):
                next(ios_stream.wda_mjpeg_frames(wda.port))
        finally:
            wda.close()

    def test_silent_server_is_no_frames_after_the_wait(self):
        wda = FakeWda([])
        try:
            with self.assertRaises(ios_stream.NoFrames):
                next(ios_stream.wda_mjpeg_frames(wda.port, first_frame_secs=0.3,
                                                 idle_resend_secs=0.1))
        finally:
            wda.close()


class PolledFramesTests(unittest.TestCase):
    def test_screenshots_become_jpegs(self):
        frames = ios_stream.polled_frames(lambda: fake_adb.png(8, 8), fps=50)
        first = next(frames)
        self.assertTrue(first.startswith(b"\xff\xd8") and first.endswith(b"\xff\xd9"))
        frames.close()

    def test_first_failure_is_raised(self):
        def broken():
            raise RuntimeError("device locked")
        with self.assertRaises(RuntimeError):
            next(ios_stream.polled_frames(broken, to_jpeg=lambda png: png))


class SessionCapsTests(unittest.TestCase):
    def setUp(self):
        controller._sessions.clear()
        controller._mjpeg_ports.clear()
        self.patches = [patch.object(controller, "ensure_appium", return_value=True),
                        patch.object(controller._virtual, "is_simulator", return_value=False)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        controller._sessions.clear()
        controller._mjpeg_ports.clear()

    def test_each_device_gets_its_own_mjpeg_port(self):
        with patch.object(controller, "IOS_MJPEG_PORT_BASE", free_port()):
            a, b = controller.mjpeg_port_for("A"), controller.mjpeg_port_for("B")
            self.assertNotEqual(a, b)
            self.assertEqual(controller.mjpeg_port_for("A"), a, "stable per device")

    def test_a_port_in_use_is_skipped(self):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen(1)
            port = busy.getsockname()[1]
            with patch.object(controller, "IOS_MJPEG_PORT_BASE", port):
                self.assertNotEqual(controller.mjpeg_port_for("A"), port)

    def test_session_asks_for_the_mjpeg_port(self):
        sent = []

        def fake_http(method, url, payload=None, timeout=60):
            sent.append(payload)
            return {"value": {"sessionId": "S1"}}
        with patch.object(controller, "http_json", side_effect=fake_http), \
                patch.object(controller, "mjpeg_port_for", return_value=9123):
            self.assertEqual(controller.get_session(UDID), "S1")
        caps = sent[0]["capabilities"]["alwaysMatch"]
        self.assertEqual(caps["appium:mjpegServerPort"], 9123)
        self.assertEqual(caps["appium:udid"], UDID)
        self.assertEqual(controller._sessions[UDID]["mjpeg_port"], 9123)

    def test_refused_mjpeg_port_retries_without_it(self):
        sent = []

        def fake_http(method, url, payload=None, timeout=60):
            sent.append(json.loads(json.dumps(payload)))
            if len(sent) == 1:
                raise urllib.error.HTTPError(url, 500, "err", Message(), io.BytesIO(
                    b'{"value":{"message":"Cannot ensure MJPEG broadcast functionality"}}'))
            return {"value": {"sessionId": "S2"}}
        with patch.object(controller, "http_json", side_effect=fake_http), \
                patch.object(controller, "mjpeg_port_for", return_value=9123):
            self.assertEqual(controller.get_session(UDID), "S2")
        self.assertNotIn("appium:mjpegServerPort", sent[1]["capabilities"]["alwaysMatch"])
        self.assertIsNone(controller._sessions[UDID]["mjpeg_port"])

    def test_other_failures_are_not_retried(self):
        calls = []

        def fake_http(method, url, payload=None, timeout=60):
            calls.append(url)
            raise urllib.error.HTTPError(url, 500, "err", Message(), io.BytesIO(b'{"value":{"message":"xcodebuild failed"}}'))
        with patch.object(controller, "http_json", side_effect=fake_http), \
                patch.object(controller, "mjpeg_port_for", return_value=9123):
            with self.assertRaises(RuntimeError):
                controller.get_session(UDID)
        self.assertEqual(len(calls), 1)


class IosLongPressTests(unittest.TestCase):
    def test_pixels_become_points_and_the_pointer_pauses(self):
        sent = []
        with patch.object(controller, "screen_scale", return_value=2.0), \
                patch.object(controller, "get_session", return_value="S"), \
                patch.object(controller, "http_json",
                             side_effect=lambda m, url, payload=None, timeout=60:
                             sent.append((url, payload)) or {"value": None}):
            controller.do_action(UDID, "long-press", {"x": 300, "y": 601, "platform": "ios"})
            controller.do_action(UDID, "long-press",
                                 {"x": 10, "y": 20, "duration_ms": 2000, "platform": "ios"})
        url, payload = sent[0]
        self.assertTrue(url.endswith("/session/S/actions"))
        source = payload["actions"][0]
        self.assertEqual(source["parameters"], {"pointerType": "touch"})
        self.assertEqual(source["actions"], [
            {"type": "pointerMove", "duration": 0, "x": 150, "y": 300},
            {"type": "pointerDown", "button": 0},
            {"type": "pause", "duration": 800},
            {"type": "pointerUp", "button": 0}])
        self.assertNotIn("origin", json.dumps(payload))
        self.assertEqual(sent[1][1]["actions"][0]["actions"][2]["duration"], 2000)

    def test_ios_keyevent_187_is_skipped(self):
        result = controller.do_action(UDID, "keyevent", {"code": 187, "platform": "ios"})
        self.assertIn("skipped", result)


class IosMobileSystemActionTests(unittest.TestCase):
    def test_back_and_recents_are_refused_on_ios(self):
        for name in ("back", "recents"):
            with self.assertRaises(controller.ApiError) as caught:
                controller.do_action(UDID, name, {"platform": "ios"})
            self.assertEqual((caught.exception.status, caught.exception.code),
                             (400, "unsupported_platform"))
            self.assertIn("Android only", str(caught.exception))

    def test_home_presses_the_home_button(self):
        with patch.object(controller, "mobile", return_value=None) as mobile:
            controller.do_action(UDID, "home", {"platform": "ios"})
        mobile.assert_called_once_with(UDID, "mobile: pressButton", {"name": "home"}, timeout=15)

    def test_swipe_back_is_an_edge_swipe_in_points(self):
        controller._screen_sizes.pop(UDID, None)
        with patch.object(controller, "screen_size", return_value=(750, 1334)) as size, \
                patch.object(controller, "screen_scale", return_value=2.0), \
                patch.object(controller, "w3c_swipe", return_value=None) as swipe:
            controller.do_action(UDID, "swipe-back", {"platform": "ios"})
            controller.do_action(UDID, "swipe-back", {"platform": "ios"})
        # 750x1334 px: (2, 667) -> (525, 667) px = (1, 334) -> (262, 334) pt.
        swipe.assert_called_with(UDID, 1, 334, 262, 334, ms=300)
        size.assert_called_once_with(UDID)  # cached after the first swipe
        controller._screen_sizes.pop(UDID, None)


class IosStreamServiceTests(unittest.TestCase):
    """GET /devices/<udid>/stream on the real HTTP service, Appium mocked."""

    @classmethod
    def setUpClass(cls):
        os.chmod(FAKE_ADB, os.stat(FAKE_ADB).st_mode | stat.S_IEXEC)
        cls.tmp = tempfile.TemporaryDirectory()
        os.environ["FAKE_ADB_LOG"] = str(Path(cls.tmp.name) / "adb.log")
        cls.patches = [
            patch.object(controller, "ADB_BIN", FAKE_ADB),
            patch.object(controller, "_streams", android_stream.StreamManager(FAKE_ADB)),
            patch.object(controller, "list_devices", return_value=([UDID], None)),
            patch.object(controller, "appium_ready", return_value=False),
            patch.object(controller, "TOKEN", ""),
            patch.object(controller, "get_session", return_value="S"),
        ]
        for p in cls.patches:
            p.start()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), controller.Handler)
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        for p in cls.patches:
            p.stop()
        cls.tmp.cleanup()

    def setUp(self):
        controller._android_serials.update(at=0.0, serials=frozenset())
        controller._sessions.clear()

    def tearDown(self):
        controller._sessions.clear()

    def read_parts(self, count):
        """Status headers and the first `count` parts of the iOS stream."""
        with urllib.request.urlopen(f"{self.url}/devices/{UDID}/stream", timeout=20) as r:
            ctype = r.headers["Content-Type"]
            parts = []
            while len(parts) < count:
                line = r.readline()
                if not line:
                    break
                if line != b"--frame\r\n":
                    continue
                headers = {}
                while True:
                    h = r.readline().rstrip(b"\r\n")
                    if not h:
                        break
                    k, _, v = h.decode().partition(":")
                    headers[k.strip().lower()] = v.strip()
                body = r.read(int(headers["content-length"]))
                parts.append((headers["content-type"], body))
        return ctype, parts

    def test_wda_mjpeg_is_reframed_with_boundary_frame(self):
        wda = FakeWda([jpeg(b"1"), jpeg(b"2")])
        settings = []
        controller._sessions[UDID] = {"sid": "S", "mjpeg_port": wda.port}
        try:
            with patch.object(controller, "http_json",
                              side_effect=lambda m, url, payload=None, timeout=60:
                              settings.append((url, payload)) or {"value": None}):
                ctype, parts = self.read_parts(2)
        finally:
            wda.close()
        self.assertEqual(ctype, "multipart/x-mixed-replace; boundary=frame")
        self.assertEqual(parts, [("image/jpeg", jpeg(b"1")), ("image/jpeg", jpeg(b"2"))])
        # Only the settings call: a polling stream left over from an earlier
        # test can still be taking a screenshot through http_json meanwhile.
        calls = [(u, p) for u, p in settings if u.endswith("/appium/settings")]
        self.assertEqual(len(calls), 1, settings)
        url, payload = calls[0]
        self.assertTrue(url.endswith("/session/S/appium/settings"))
        self.assertEqual(set(payload["settings"]), {
            "mjpegServerFramerate", "mjpegScalingFactor", "mjpegServerScreenshotQuality"})

    def test_session_without_mjpeg_port_polls_screenshots(self):
        controller._sessions[UDID] = {"sid": "S"}  # created before the capability existed
        with patch.object(controller, "screenshot_png", return_value=fake_adb.png(8, 8)), \
                patch.object(controller, "IOS_STREAM_POLL_FPS", 20):
            ctype, parts = self.read_parts(2)
        self.assertEqual(ctype, "multipart/x-mixed-replace; boundary=frame")
        self.assertEqual(len(parts), 2)
        for kind, body in parts:
            self.assertEqual(kind, "image/jpeg")
            self.assertTrue(body.startswith(b"\xff\xd8"))

    def test_dead_mjpeg_port_falls_back_to_polling(self):
        controller._sessions[UDID] = {"sid": "S", "mjpeg_port": free_port(),
                                      "mjpeg_settings": True}
        with patch.object(controller, "screenshot_png", return_value=fake_adb.png(8, 8)), \
                patch.object(controller, "IOS_STREAM_POLL_FPS", 20):
            ctype, parts = self.read_parts(1)
        self.assertEqual(ctype, "multipart/x-mixed-replace; boundary=frame")
        self.assertTrue(parts[0][1].startswith(b"\xff\xd8"))

    def test_unreachable_device_is_a_json_error_not_an_empty_stream(self):
        controller._sessions[UDID] = {"sid": "S"}
        with patch.object(controller, "screenshot_png",
                          side_effect=RuntimeError("Appium screenshot failed: HTTP 500")):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(f"{self.url}/devices/{UDID}/stream", timeout=20)
        self.assertEqual(caught.exception.code, 502)
        self.assertEqual(json.loads(caught.exception.read())["error"]["code"], "device_error")


if __name__ == "__main__":
    unittest.main()
