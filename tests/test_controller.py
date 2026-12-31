import io
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import android_stream
import device_controller as controller

# No real simulators or AVDs from the machine running the tests.
_NO_AVDS = tempfile.mkdtemp(prefix="mt-no-avds-")
controller._virtual.avd_home = _NO_AVDS
controller._virtual.simctl = ["mt-test-no-simctl"]

FAKE_ADB = str(ROOT / "tests" / "fake_adb.py")
FAKE_AAPT2 = str(ROOT / "tests" / "fake_aapt2.py")
SERIAL = "10.0.0.9:5555"
REAL_ADD_CHECKS = controller.add_checks


class ArchiveTests(unittest.TestCase):
    def test_finds_top_level_bundle_in_ipa_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            nested = Path(tmp) / "Payload" / "My.app" / "Watch" / "W.app"
            nested.mkdir(parents=True)
            self.assertEqual(controller.find_app_bundle(tmp).name, "My.app")

    def test_no_bundle_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "Payload").mkdir()
            self.assertIsNone(controller.find_app_bundle(tmp))

    def test_failure_text_explains_known_causes_and_keeps_detail(self):
        message = controller.describe_install_failure("", "Failed to verify code signature (0xe8008015)")
        self.assertIn("signed", message)
        self.assertIn("0xe8008015", message)
        self.assertEqual(controller.describe_install_failure("boom", ""), "install failed: boom")


class LaunchComponentTests(unittest.TestCase):
    def test_uses_activity_reported_by_device(self):
        output = "priority=0 preferredOrder=0\ncom.blackbox.tempsensor/com.application.tempsensor.MainActivity\n"
        self.assertEqual(
            controller.parse_launch_component(output, "com.blackbox.tempsensor"),
            "com.blackbox.tempsensor/com.application.tempsensor.MainActivity")

    def test_falls_back_when_not_resolved(self):
        self.assertEqual(controller.parse_launch_component("No activity found", "a.b"), "a.b/.MainActivity")


class AdbMdnsDiscoveryTests(unittest.TestCase):
    def test_extracts_connect_services_only(self):
        output = """
List of discovered mdns services
adb-ABC123 _adb-tls-connect._tcp. 192.168.1.100:37123
adb-ABC123 _adb-tls-pairing._tcp. 192.168.1.100:42017
adb-DEF456 _adb-tls-connect._tcp. 192.168.1.101:38123
"""
        self.assertEqual(controller.parse_adb_mdns_connect_targets(output),
                         ["192.168.1.100:37123", "192.168.1.101:38123"])

    def test_deduplicates_connect_targets(self):
        output = "adb-A _adb-tls-connect._tcp. 1.1.1.1:37\nadb-A _adb-tls-connect._tcp. 1.1.1.1:37\n"
        self.assertEqual(controller.parse_adb_mdns_connect_targets(output), ["1.1.1.1:37"])

    def test_maps_mdns_serial_to_endpoint(self):
        self.assertEqual(
            controller.parse_adb_mdns_connect_services("adb-ABC123 _adb-tls-connect._tcp. 192.168.1.100:37123"),
            [{"serial": "adb-ABC123._adb-tls-connect._tcp", "target": "192.168.1.100:37123"}])

    def test_phone_registered_twice_is_one_device(self):
        alias = "adb-X._adb-tls-connect._tcp"
        with patch.object(controller, "adb_global",
                          return_value=f"List\n{alias}\tdevice\n{SERIAL}\tdevice"), \
                patch.dict(controller._mdns_aliases, {alias: SERIAL}):
            self.assertEqual(controller.adb_connected(), [SERIAL])


class FrameParsingTests(unittest.TestCase):
    def test_keeps_partial_frame_for_next_read(self):
        frames, rest = android_stream.extract_frames(b"x\xff\xd8a\xff\xd9\xff\xd8b")
        self.assertEqual(frames, [b"\xff\xd8a\xff\xd9"])
        self.assertEqual(rest, b"\xff\xd8b")

    def test_stuffed_bytes_do_not_end_a_frame(self):
        frames, rest = android_stream.extract_frames(b"\xff\xd8\xff\x00\xff\xd9")
        self.assertEqual(frames, [b"\xff\xd8\xff\x00\xff\xd9"])
        self.assertEqual(rest, b"")


class CaptureLatencyTests(unittest.TestCase):
    """screenrecord sends frames only while the screen changes. A short burst
    (a tap that switches screens) must reach viewers and recordings while the
    stream is still open, not when the next change comes along."""

    def test_short_burst_is_published_without_waiting_for_more_input(self):
        os.chmod(FAKE_ADB, os.stat(FAKE_ADB).st_mode | stat.S_IEXEC)
        manager = android_stream.StreamManager(FAKE_ADB, log=lambda *_: None)
        env = patch.dict(os.environ, {"FAKE_ADB_SCREENRECORD": "burst"})
        env.start()  # until the end: the capture thread starts adb when it gets to it
        self.addCleanup(env.stop)
        capture = manager.acquire(SERIAL)
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and capture.seq < 30:
                time.sleep(0.05)
            # 29 pictures come out of ffmpeg; the parser holds the 30th until
            # the next one starts, so a screenshot stands in for it.
            self.assertEqual(capture.seq, 30)
            self.assertEqual(capture._pictures_in, 30)
            self.assertEqual(capture._pictures_out, 29)
            self.assertEqual(capture._skip_through, 30)
        finally:
            manager.release(SERIAL)

    def test_held_picture_is_dropped_after_the_screenshot(self):
        capture = android_stream._Capture(FAKE_ADB, SERIAL, log=lambda *_: None)
        capture._pictures_in = 3
        for name in (b"1", b"2"):
            capture._on_decoded(name)
        with patch.object(capture, "_screenshot_jpeg", return_value=b"shot"):
            capture._fill_idle()
        capture._on_decoded(b"3")  # the held picture, older than the shot
        self.assertEqual((capture.frame, capture.seq), (b"shot", 3))
        capture._pictures_in = 4
        capture._on_decoded(b"4")
        self.assertEqual((capture.frame, capture.seq), (b"4", 4))

    def test_no_screenshot_when_nothing_is_held(self):
        capture = android_stream._Capture(FAKE_ADB, SERIAL, log=lambda *_: None)
        capture._pictures_in = 1
        capture._on_decoded(b"1")
        with patch.object(capture, "_screenshot_jpeg", return_value=b"shot"):
            capture._fill_idle()
        self.assertEqual((capture.frame, capture.seq), (b"1", 1))

    def test_pictures_are_counted_across_reads(self):
        idr = b"\x00\x00\x00\x01\x67\x42" + b"\x00\x00\x00\x01\x68\xce" + b"\x00\x00\x01\x65\x88\x84"
        second_slice = b"\x00\x00\x01\x41\x20\x11"   # first_mb_in_slice != 0
        p = b"\x00\x00\x01\x41\x9a\x02"
        stream = idr + second_slice + p + p
        for cut in range(1, len(stream)):
            total, carry = android_stream.count_pictures(stream[:cut])
            more, carry = android_stream.count_pictures(carry + stream[cut:] + b"\x00\x00\x00\x00")
            self.assertEqual(total + more, 3, cut)


class StreamFirstFrameTests(unittest.TestCase):
    def test_unreachable_device_fails_instead_of_waiting_forever(self):
        """adb that never yields a picture: the stream must raise (so the
        client gets a JSON error) and stop the capture, not hang."""
        manager = android_stream.StreamManager("/bin/false", log=lambda *_: None)
        outcome = {}

        def consume():
            try:
                next(manager.frames(SERIAL, first_frame_secs=0.5))
                outcome["result"] = "frame"
            except Exception as e:  # noqa: BLE001 - recorded for the assertion
                outcome["result"] = e
        worker = threading.Thread(target=consume, daemon=True)
        worker.start()
        worker.join(10)
        self.assertFalse(worker.is_alive(), "stream waited forever for a first frame")
        self.assertIsInstance(outcome.get("result"), RuntimeError)
        self.assertEqual(manager._captures, {}, "capture left running")


class AndroidRecordingTests(unittest.TestCase):
    """Recordings are made by screenrecord on the (fake) phone."""

    def setUp(self):
        os.chmod(FAKE_ADB, os.stat(FAKE_ADB).st_mode | stat.S_IEXEC)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, {"FAKE_ADB_SDCARD": self.tmp.name + "/sdcard"})
        env.start()
        self.addCleanup(env.stop)

    def record(self, secs):
        path = os.path.join(self.tmp.name, "abc123.mp4")
        rec = android_stream.AndroidRecording(FAKE_ADB, SERIAL, path, log=lambda *_: None)
        time.sleep(secs)
        return rec.stop()

    def duration(self, path):
        return float(subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
            capture_output=True, text=True).stdout)

    def test_video_lasts_as_long_as_the_recording(self):
        path = self.record(3)
        self.assertAlmostEqual(self.duration(path), 4, delta=1.2)  # +1 s start check
        self.assertEqual(os.listdir(self.tmp.name + "/sdcard"), [], "file left on the phone")

    def test_falls_back_to_180_s_where_0_is_refused(self):
        with patch.dict(os.environ, {"FAKE_ADB_NO_UNLIMITED": "1"}):
            path = self.record(2)
        self.assertGreater(self.duration(path), 1)


class ServiceTests(unittest.TestCase):
    """The real HTTP service, with only the adb binary faked."""

    @classmethod
    def setUpClass(cls):
        os.chmod(FAKE_ADB, os.stat(FAKE_ADB).st_mode | stat.S_IEXEC)
        os.chmod(FAKE_AAPT2, os.stat(FAKE_AAPT2).st_mode | stat.S_IEXEC)
        cls.tmp = tempfile.TemporaryDirectory()
        cls.adb_log = Path(cls.tmp.name) / "adb.log"
        os.environ["FAKE_ADB_LOG"] = str(cls.adb_log)
        cls.patches = [
            patch.object(controller, "ADB_BIN", FAKE_ADB),
            patch.object(controller, "AAPT2_BIN", FAKE_AAPT2),
            patch.object(controller, "_streams", android_stream.StreamManager(FAKE_ADB)),
            patch.object(controller, "list_devices", return_value=(["00008030-ABCDEF"], None)),
            patch.object(controller, "appium_ready", return_value=False),
            patch.object(controller, "TOKEN", ""),
            # Device checks run in the background; their own tests are in
            # DeviceCheckTests and test_devices_gain_a_check_once_probed.
            patch.object(controller, "add_checks", side_effect=lambda devices, running=None: devices),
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
        self.adb_log.write_text("")
        controller._snapshot_cache.update(at=0.0, body=None)
        controller._android_serials.update(at=0.0, serials=frozenset())

    def get(self, path):
        with urllib.request.urlopen(self.url + path, timeout=20) as r:
            return r.read()

    def post(self, path, payload):
        req = urllib.request.Request(self.url + path, json.dumps(payload).encode(),
                                     {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())

    def action(self, name, **params):
        return self.post(f"/devices/{SERIAL}/actions", {"action": name, **params})

    def error_of(self, method, path, payload=None, headers=None):
        """Status and error body of a request that should fail."""
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(self.url + path, data, headers or {}, method=method)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(req, timeout=20)
        return caught.exception.code, json.loads(caught.exception.read())["error"]

    def test_health_reports_api_version(self):
        body = json.loads(self.get("/health"))
        self.assertEqual(body["api_version"], controller.API_VERSION)
        self.assertEqual(body["service"], "monkeytester-mobile-controller")

    def test_devices_lists_both_platforms(self):
        body = json.loads(self.get("/devices"))
        self.assertEqual(body["devices"], [
            {"id": "00008030-ABCDEF", "platform": "ios", "kind": "physical", "model": None,
             "name": None, "state": "available"},
            {"id": SERIAL, "platform": "android", "kind": "physical", "model": "Fake-Model",
             "name": None, "state": "available"},
        ])

    def test_devices_gain_a_check_once_probed(self):
        def fake_devicectl(*args, timeout=None, quiet=False):
            path = args[args.index("--json-output") + 1]
            Path(path).write_text(json.dumps({"result": {"passcodeRequired": True}}))
            return 0, "", ""
        checks = controller.DeviceChecks()
        with patch.object(controller, "add_checks", REAL_ADD_CHECKS), \
                patch.object(controller, "_checks", checks), \
                patch.object(controller, "devicectl", side_effect=fake_devicectl), \
                patch.object(controller, "DEVICE_SNAPSHOT_TTL_SECS", 0):
            first = json.loads(self.get("/devices"))["devices"]
            deadline = time.monotonic() + 10
            while True:
                devices = json.loads(self.get("/devices"))["devices"]
                if all("check" in d for d in devices) or time.monotonic() > deadline:
                    break
                time.sleep(0.05)
        self.assertTrue(all("check" not in d for d in first))  # never waits for a probe
        self.assertEqual({d["id"]: d.get("check") for d in devices}, {
            "00008030-ABCDEF": {"status": "locked", "reason": "passcode lock"},
            SERIAL: {"status": "ok", "reason": ""},
        })
        self.assertEqual(devices[1]["state"], "available")  # existing fields unchanged

    def test_device_events_send_the_list_then_each_change(self):
        with patch.object(controller, "DEVICE_EVENTS_POLL_SECS", 0.01), \
                patch.object(controller, "DEVICE_SNAPSHOT_TTL_SECS", 0):
            with urllib.request.urlopen(f"{self.url}/devices/events", timeout=20) as r:
                self.assertEqual(r.headers["Content-Type"], "text/event-stream")
                self.assertEqual(self.next_device_event(r)["devices"][0]["id"], "00008030-ABCDEF")
                with patch.object(controller, "list_devices", return_value=([], "devicectl down")):
                    changed = self.next_device_event(r)
        self.assertEqual(changed["errors"], {"ios": "devicectl down"})
        self.assertEqual(changed["devices"], [
            {"id": SERIAL, "platform": "android", "kind": "physical", "model": "Fake-Model",
             "name": None, "state": "available"},
        ])

    def test_device_events_require_the_token(self):
        with patch.object(controller, "TOKEN", "secret"):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.get("/devices/events")
        self.assertEqual(caught.exception.code, 401)

    @staticmethod
    def next_device_event(response):
        for line in response:
            if line.startswith(b"data: "):
                return json.loads(line[len(b"data: "):])
        raise AssertionError("stream ended without an event")

    def test_frame_is_png(self):
        self.assertEqual(self.get(f"/devices/{SERIAL}/frame")[:4], b"\x89PNG")

    def test_screen_size(self):
        self.assertEqual(json.loads(self.get(f"/devices/{SERIAL}/screen")),
                         {"width": 1080, "height": 2400, "scale": 3.0})

    def test_ios_screen_has_scale(self):
        with patch.object(controller, "screen_size", return_value=(750, 1334)), \
                patch.object(controller, "screen_scale", return_value=2.0):
            self.assertEqual(json.loads(self.get("/devices/00008030-ABCDEF/screen")),
                             {"width": 750, "height": 1334, "scale": 2.0})

    def test_android_elements_come_from_uiautomator(self):
        body = json.loads(self.get(f"/devices/{SERIAL}/elements"))
        self.assertEqual(body, {"width": 1080, "height": 2400, "scale": 3.0, "elements": [
            {"id": "content", "x": 0, "y": 0, "w": 1080, "h": 2400},
            {"id": "title", "x": 100, "y": 200, "w": 880, "h": 100, "label": "Welcome"},
            {"id": "accept_button", "x": 340, "y": 2000, "w": 400, "h": 140, "label": "Accept"},
        ]})
        log = self.adb_log.read_text()
        self.assertIn("shell uiautomator dump /sdcard/mt_window_", log)
        self.assertIn("shell rm -f /sdcard/mt_window_", log, "dump left on the phone")

    def test_ios_elements_are_in_pixels(self):
        with patch.object(controller, "screen_size", return_value=(750, 1334)), \
                patch.object(controller, "screen_scale", return_value=2.0), \
                patch.object(controller, "page_source", return_value=XCUITEST_SOURCE):
            body = json.loads(self.get("/devices/00008030-ABCDEF/elements"))
        self.assertEqual((body["width"], body["height"], body["scale"]), (750, 1334, 2.0))
        self.assertEqual([e["id"] for e in body["elements"]],
                         ["TempSensor", "eula_title", "accept_button"])

    def test_stream_sends_jpeg_frames(self):
        with urllib.request.urlopen(f"{self.url}/devices/{SERIAL}/stream", timeout=20) as r:
            self.assertIn("multipart/x-mixed-replace", r.headers["Content-Type"])
            data = b""
            while data.count(b"\xff\xd9") < 2:
                data += r.read1(65536)
        self.assertIn(b"--frame", data)
        self.assertIn(b"\xff\xd8", data)

    def test_ios_stream_without_mjpeg_or_ffmpeg_points_to_frame(self):
        with patch.object(controller, "ios_mjpeg_port", return_value=None), \
                patch.object(controller.ios_stream, "ffmpeg_available", return_value=False):
            status, error = self.error_of("GET", "/devices/00008030-ABCDEF/stream")
        self.assertEqual((status, error["code"]), (404, "stream_unsupported"))
        self.assertIn("/devices/00008030-ABCDEF/frame", error["message"])

    def test_long_press_is_a_swipe_that_does_not_move(self):
        self.action("long-press", x=100, y=200)
        self.action("long-press", x=5, y=6, duration_ms=1500)
        log = self.adb_log.read_text()
        self.assertIn("input swipe 100 200 100 200 800", log)
        self.assertIn("input swipe 5 6 5 6 1500", log)

    def test_long_press_is_validated_before_the_device(self):
        for bad in ({"x": 1}, {"x": 1, "y": "a"}, {"x": 1, "y": 2, "duration_ms": 10},
                    {"x": 1, "y": 2, "duration_ms": 10001}, {"x": 1, "y": 2, "duration_ms": "x"},
                    {"x": 1, "y": 2, "duration_ms": True}):
            status, error = self.error_of("POST", f"/devices/{SERIAL}/actions",
                                          {"action": "long-press", **bad})
            self.assertEqual((status, error["code"]), (400, "invalid_request"), bad)
        self.assertNotIn("input swipe", self.adb_log.read_text())

    def test_tap_count_taps_in_one_adb_shell(self):
        self.action("tap", x=10, y=20, count=3)
        self.assertIn("shell input tap 10 20; input tap 10 20; input tap 10 20",
                      self.adb_log.read_text())

    def test_tap_count_is_validated_before_the_device(self):
        for bad in ({"count": 0}, {"count": 11}, {"count": "x"}, {"count": True},
                    {"interval_ms": -1}, {"interval_ms": 1001}):
            status, error = self.error_of("POST", f"/devices/{SERIAL}/actions",
                                          {"action": "tap", "x": 1, "y": 2, **bad})
            self.assertEqual((status, error["code"]), (400, "invalid_request"), bad)
        self.assertNotIn("input tap", self.adb_log.read_text())

    def test_non_finite_numbers_are_400(self):
        # json accepts Infinity; int(inf) raises OverflowError, which used to be a 502.
        for bad in ({"action": "tap", "x": float("inf"), "y": 2},
                    {"action": "long-press", "x": 1, "y": 2, "duration_ms": float("-inf")},
                    {"action": "tap", "x": 1, "y": 2, "count": float("inf")}):
            status, error = self.error_of("POST", f"/devices/{SERIAL}/actions", bad)
            self.assertEqual((status, error["code"]), (400, "invalid_request"), bad)
        self.assertNotIn("input", self.adb_log.read_text())

    def test_text_must_be_a_string(self):
        for bad in (123, None, ["a"], {"a": 1}):
            status, error = self.error_of("POST", f"/devices/{SERIAL}/actions",
                                          {"action": "text", "text": bad})
            self.assertEqual((status, error["code"]), (400, "invalid_request"), bad)
        self.assertNotIn("input text", self.adb_log.read_text())

    def test_delete_count_is_bounded(self):
        status, error = self.error_of("POST", f"/devices/{SERIAL}/actions",
                                      {"action": "delete", "count": controller.DELETE_COUNT_MAX + 1})
        self.assertEqual((status, error["code"]), (400, "invalid_request"))
        self.assertNotIn("keyevent 67", self.adb_log.read_text())
        self.action("delete", count=2)
        self.assertEqual(self.adb_log.read_text().count("input keyevent 67"), 2)
        self.adb_log.write_text("")
        self.action("delete", count=0)  # unchanged: 0 or less still deletes once
        self.assertEqual(self.adb_log.read_text().count("input keyevent 67"), 1)

    def test_ios_delete_count_is_bounded(self):
        with patch.object(controller, "mobile") as mobile:
            with self.assertRaises(controller.ApiError) as caught:
                controller.do_action("00008030-ABCDEF", "delete", {"count": 10 ** 9})
        self.assertEqual(caught.exception.status, 400)
        mobile.assert_not_called()

    def test_ios_swipe_accepts_a_numeric_string_duration(self):
        # validate_action lets "400" through as an integer; iOS used to crash on it.
        sent = []
        with patch.object(controller, "get_session", return_value="S"), \
                patch.object(controller, "px_to_pt", side_effect=lambda u, x, y: (int(x), int(y))), \
                patch.object(controller, "http_json",
                             side_effect=lambda m, u, body=None, **k: sent.append(body) or {}):
            self.assertEqual(controller.do_action(
                "00008030-ABCDEF", "swipe",
                {"x1": 1, "y1": 2, "x2": 3, "y2": 4, "duration_ms": "400", "platform": "ios"}),
                {"ok": True})
        self.assertEqual(sent[0]["actions"][0]["duration"], 400)

    def test_failed_screenshot_is_removed_from_the_phone(self):
        with patch.object(controller, "adb_bytes", return_value=b"not a png"):
            status, error = self.error_of("GET", f"/devices/{SERIAL}/frame")
        self.assertEqual((status, error["code"]), (502, "device_error"))
        self.assertIn("shell rm -f /sdcard/mt_ctrl_shot_", self.adb_log.read_text(),
                      "screenshot left on the phone")

    def test_recording_stopped_while_starting_releases_its_hold(self):
        """A stop (or a takeover) that lands between the start and the reply
        must not leave the device held awake forever."""
        real_start = controller.android_record_start

        def start_then_stop(*args, **kwargs):
            token = real_start(*args, **kwargs)
            controller.record_stop(token)  # a concurrent stop in that window
            return token
        with patch.object(controller, "android_record_start", side_effect=start_then_stop):
            self.post(f"/devices/{SERIAL}/recordings", {})
        self.assertEqual(controller._virtual._busy.get(SERIAL), None)

    def test_ios_tap_count_is_one_pointer_sequence(self):
        sent = []
        with patch.object(controller, "get_session", return_value="S"), \
                patch.object(controller, "px_to_pt", return_value=(50, 60)), \
                patch.object(controller, "http_json",
                             side_effect=lambda m, u, body=None, **k: sent.append((u, body)) or {}):
            self.assertEqual(controller.do_action("00008030-ABCDEF", "tap",
                                                  {"x": 100, "y": 120, "count": 3}),
                             {"ok": True})
        self.assertEqual(len(sent), 1, "all taps must go in one request")
        url, body = sent[0]
        self.assertTrue(url.endswith("/session/S/actions"))
        steps = body["actions"][0]["actions"]
        self.assertEqual([s["type"] for s in steps].count("pointerDown"), 3)
        self.assertEqual(steps[0], {"type": "pointerMove", "duration": 0, "x": 50, "y": 60})
        self.assertNotIn("origin", steps[0])
        pauses = [s["duration"] for s in steps if s["type"] == "pause"]
        self.assertEqual(pauses, [50, 100, 50, 100, 50])

    def test_mobile_system_actions_on_android(self):
        for name, code in (("home", 3), ("back", 4), ("recents", 187)):
            self.assertEqual(self.action(name), {"ok": True, "value": {"ok": True}})
            self.assertIn(f"input keyevent {code}", self.adb_log.read_text())

    def test_swipe_back_is_an_edge_swipe_sized_from_wm_size(self):
        self.action("swipe-back")
        # fake adb: 1080x2400 -> x=2 at mid-height to 70% of the width.
        self.assertIn("input swipe 2 1200 756 1200 300", self.adb_log.read_text())

    def test_keyevent_187_opens_recents_on_android(self):
        self.action("keyevent", code=187)
        self.assertIn("input keyevent 187", self.adb_log.read_text())

    def test_recording_downloads_an_mp4(self):
        started = self.post(f"/devices/{SERIAL}/recordings", {})
        self.assertEqual(started["replaced"], [])
        time.sleep(2)
        token = started["token"]
        self.assertTrue(self.post(f"/recordings/{token}/stop", {})["ok"])
        self.assertTrue(self.post(f"/recordings/{token}/stop", {})["ok"], "stop is idempotent")
        self.assertIn(b"ftyp", self.get(f"/recordings/{token}/video")[:32])

    def test_new_recording_takes_over_one_that_was_never_stopped(self):
        """A run that died mid-recording must not block the device: the next
        start stops the orphan, and the orphan's video is still served."""
        orphan = self.post(f"/devices/{SERIAL}/recordings", {})["token"]
        time.sleep(2)
        started = self.post(f"/devices/{SERIAL}/recordings", {})
        self.assertEqual(started["replaced"], [orphan])
        self.assertNotEqual(started["token"], orphan)
        self.assertIn(b"ftyp", self.get(f"/recordings/{orphan}/video")[:32])
        self.assertTrue(self.post(f"/recordings/{orphan}/stop", {})["ok"],
                        "stopping the replaced recording again is a no-op")
        time.sleep(2)
        token = started["token"]
        self.assertTrue(self.post(f"/recordings/{token}/stop", {})["ok"])
        self.assertIn(b"ftyp", self.get(f"/recordings/{token}/video")[:32])

    def test_video_is_not_served_until_the_recording_stops(self):
        started = self.post(f"/devices/{SERIAL}/recordings", {})
        try:
            status, error = self.error_of("GET", f"/recordings/{started['token']}/video")
            self.assertEqual((status, error["code"]), (404, "recording_not_found"))
        finally:
            self.post(f"/recordings/{started['token']}/stop", {})

    def test_unknown_recording_is_404(self):
        status, error = self.error_of("POST", "/recordings/0123456789ab/stop", {})
        self.assertEqual((status, error["code"]), (404, "recording_not_found"))

    def test_restart_actions_use_the_devices_activity(self):
        self.action("terminate", bundle_id="com.example.app")
        self.action("clear-data", bundle_id="com.example.app")
        result = self.action("launch", bundle_id="com.example.app")
        self.assertEqual(result["value"]["component"], "com.example.app/com.other.MainActivity")
        log = self.adb_log.read_text()
        self.assertIn("am force-stop com.example.app", log)
        self.assertIn("pm clear com.example.app", log)
        self.assertIn("am start -n com.example.app/com.other.MainActivity", log)

    def install(self, payload):
        req = urllib.request.Request(self.url + f"/devices/{SERIAL}/apps", payload, {
            "Content-Type": "application/zip"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())

    @staticmethod
    def zip_of(entries):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            for name, content in entries.items():
                archive.writestr(name, content)
        return buf.getvalue()

    def test_raw_apk_installs(self):
        self.assertTrue(self.install(self.zip_of({"AndroidManifest.xml": b"x"}))["ok"])
        self.assertIn("install -r -t", self.adb_log.read_text())

    def test_raw_apk_is_handed_to_adb_with_an_apk_name(self):
        # Real adb refuses "filename doesn't end .apk"; the streamed upload is
        # upload_*.bin, so the controller must rename it before installing.
        self.install(self.zip_of({"AndroidManifest.xml": b"x"}))
        line = [l for l in self.adb_log.read_text().splitlines() if "install -r -t" in l][-1]
        self.assertTrue(line.rstrip().endswith(".apk"), line)

    def test_zip_holding_an_apk_installs(self):
        apk = self.zip_of({"AndroidManifest.xml": b"x"})
        self.assertTrue(self.install(self.zip_of({"build/app.apk": apk}))["ok"])
        line = [l for l in self.adb_log.read_text().splitlines() if "install -r -t" in l][-1]
        self.assertTrue(line.rstrip().endswith(".apk"), line)

    def test_install_reports_the_app_id_and_name(self):
        apk = {"AndroidManifest.xml": b"pkg:com.example.app", "label.txt": b"Example"}
        self.assertEqual(self.install(self.zip_of(apk)), {
            "ok": True, "platform": "android", "app_id": "com.example.app", "app_name": "Example"})
        # also for an .apk inside a zip
        self.assertEqual(self.install(self.zip_of({"out/app.apk": self.zip_of(apk)}))["app_id"],
                         "com.example.app")

    def test_unreadable_apk_still_installs_with_a_null_app_id(self):
        self.assertEqual(self.install(self.zip_of({"AndroidManifest.xml": b"x"})), {
            "ok": True, "platform": "android", "app_id": None, "app_name": None})

    def test_missing_aapt2_still_installs_with_a_null_app_id(self):
        apk = {"AndroidManifest.xml": b"pkg:com.example.app"}
        with patch.object(controller, "AAPT2_BIN", str(Path(self.tmp.name) / "no-aapt2")):
            body = self.install(self.zip_of(apk))
        self.assertEqual((body["ok"], body["app_id"], body["app_name"]), (True, None, None))
        self.assertIn("install -r -t", self.adb_log.read_text())

    def test_ios_device_install_reports_the_bundle_id(self):
        import plistlib
        udid = "00008030-ABCDEF"
        ipa = self.zip_of({"Payload/My.app/Info.plist": plistlib.dumps(
            {"CFBundleIdentifier": "com.x.my", "CFBundleDisplayName": "My App"})})
        calls = []

        def fake_devicectl(*args, timeout=None):
            calls.append(args)
            return 0, "App installed.", ""

        with patch.object(controller, "devicectl", side_effect=fake_devicectl):
            req = urllib.request.Request(f"{self.url}/devices/{udid}/apps", ipa,
                                         {"Content-Type": "application/octet-stream"})
            with urllib.request.urlopen(req, timeout=30) as r:
                body = json.loads(r.read())
        self.assertEqual(body, {"ok": True, "platform": "ios", "app_id": "com.x.my",
                                "app_name": "My App"})
        self.assertEqual(calls[0][:4], ("device", "install", "app", "--device"))

    def test_zip_without_an_apk_is_rejected(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.install(self.zip_of({"readme.txt": b"x"}))
        self.assertEqual(caught.exception.code, 400)

    def test_text_is_quoted_for_the_device_shell(self):
        self.action("text", text="a b;$(x)")
        self.assertIn("input text 'a%sb;$(x)'", self.adb_log.read_text())

    def test_delete_sends_one_backspace_per_count(self):
        self.action("delete", count=3)
        self.assertEqual(self.adb_log.read_text().count("input keyevent 67"), 3)

    def test_keyevent_rejects_non_numeric_codes(self):
        status, error = self.error_of("POST", f"/devices/{SERIAL}/actions",
                                      {"action": "keyevent", "code": "3; reboot"})
        self.assertEqual((status, error["code"]), (400, "invalid_request"))
        self.assertNotIn("reboot", self.adb_log.read_text())

    def test_uninstall_uses_delete(self):
        req = urllib.request.Request(f"{self.url}/devices/{SERIAL}/apps/com.example.app", method="DELETE")
        with urllib.request.urlopen(req, timeout=20) as r:
            self.assertTrue(json.loads(r.read())["ok"])
        self.assertIn("pm uninstall --user 0 com.example.app", self.adb_log.read_text())

    def test_ios_uninstall_uses_the_app_subcommand(self):
        # devicectl's syntax is `device uninstall app --device <udid> <bundle>`;
        # without `app` it fails with "Unknown option '--device'".
        calls = []

        def fake_devicectl(*args, **kwargs):
            calls.append(args)
            return 0, "App uninstalled.", ""

        udid = "00008030-000C50D42EE3802E"
        with patch.object(controller, "devicectl", side_effect=fake_devicectl):
            req = urllib.request.Request(f"{self.url}/devices/{udid}/apps/com.example.app", method="DELETE")
            with urllib.request.urlopen(req, timeout=20) as r:
                self.assertTrue(json.loads(r.read())["ok"])
        self.assertEqual(calls, [("device", "uninstall", "app", "--device", udid, "com.example.app")])

    def test_bundle_ids_cannot_reach_the_device_shell(self):
        for action in ("launch", "terminate", "clear-data"):
            status, error = self.error_of("POST", f"/devices/{SERIAL}/actions",
                                          {"action": action, "bundle_id": "x;reboot"})
            self.assertEqual((status, error["code"]), (400, "invalid_request"))
        status, _ = self.error_of("DELETE", f"/devices/{SERIAL}/apps/x;reboot")
        self.assertEqual(status, 400)
        self.assertNotIn("reboot", self.adb_log.read_text())

    def test_missing_parameter_is_a_client_error_not_a_device_error(self):
        status, error = self.error_of("POST", f"/devices/{SERIAL}/actions", {"action": "tap", "x": 1})
        self.assertEqual((status, error["code"]), (400, "invalid_request"))
        self.assertIn("y", error["message"])

    def test_unknown_action_and_bad_json_are_client_errors(self):
        status, error = self.error_of("POST", f"/devices/{SERIAL}/actions", {"action": "explode"})
        self.assertEqual((status, error["code"]), (400, "unknown_action"))
        req = urllib.request.Request(f"{self.url}/devices/{SERIAL}/actions", b"{not json")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(req, timeout=20)
        self.assertEqual(caught.exception.code, 400)

    def test_device_failures_are_structured_502s(self):
        with patch.object(controller, "adb", side_effect=RuntimeError("no such device")):
            status, error = self.error_of("POST", f"/devices/{SERIAL}/actions", {"action": "tap", "x": 1, "y": 2})
        self.assertEqual((status, error), (502, {"code": "device_error", "message": "no such device"}))

    def test_oversized_json_is_refused_unread(self):
        with patch.object(controller, "MAX_JSON_BYTES", 8):
            status, error = self.error_of("POST", f"/devices/{SERIAL}/actions", {"action": "unlock"})
        self.assertEqual((status, error["code"]), (413, "body_too_large"))

    def test_unknown_route_is_404(self):
        status, error = self.error_of("GET", "/nope")
        self.assertEqual((status, error["code"]), (404, "not_found"))

    def test_health_is_open_but_everything_else_needs_the_token(self):
        with patch.object(controller, "TOKEN", "secret"):
            self.assertTrue(json.loads(self.get("/health"))["ok"])
            status, error = self.error_of("GET", "/devices")
            self.assertEqual((status, error["code"]), (401, "unauthorized"))
            req = urllib.request.Request(self.url + "/devices", headers={"X-Controller-Token": "secret"})
            with urllib.request.urlopen(req, timeout=20) as r:
                self.assertEqual(r.status, 200)

    def test_health_does_not_expose_devices(self):
        body = json.loads(self.get("/health"))
        self.assertNotIn("devices", body)
        self.assertNotIn("android", body)

    def test_one_platform_failing_does_not_hide_the_other(self):
        with patch.object(controller, "list_devices", return_value=([], "no Xcode")):
            controller._snapshot_cache.update(at=0.0, body=None)
            with urllib.request.urlopen(self.url + "/devices", timeout=20) as r:
                self.assertEqual(r.status, 200)
                body = json.loads(r.read())
        self.assertEqual([d["id"] for d in body["devices"]], [SERIAL])
        self.assertEqual(body["errors"], {"ios": "no Xcode"})


DEVICECTL_OUTPUT = """\
Name              Hostname   Identifier                         State                Model                    Reality
---------------   --------   --------------------------------   ------------------   ----------------------   --------
Server\u2019s iPhone              00008030-000C50D42EE3802E (UDID)   available (paired)   iPhone SE (iPhone12,8)   physical
Plugged iPhone               00008030-AAAAAAAAAAAAAAAA (UDID)   connected            iPhone 15                physical
Gone iPhone                  00008030-BBBBBBBBBBBBBBBB (UDID)   unavailable          iPhone 12                physical
iPhone 17                    C583ED39-9999-4E54-A3CE-6E7EF8AC4491 (UDID)   connected   iPhone 17 (iPhone18,3)       simulated
"""


class DeviceCheckTests(unittest.TestCase):
    """GET /devices `check`: the probes, the cache, and which entries get one."""

    UDID = "00008030-000C50D42EE3802E"

    @staticmethod
    def devicectl_writing(payload, rc=0, err=""):
        calls = []

        def fake(*args, timeout=None, quiet=False):
            calls.append((args, timeout))
            if payload is not None:
                path = args[args.index("--json-output") + 1]
                Path(path).write_text(payload if isinstance(payload, str) else json.dumps(payload))
            return rc, "", err
        return fake, calls

    def ios(self, payload, rc=0, err=""):
        fake, calls = self.devicectl_writing(payload, rc, err)
        with patch.object(controller, "devicectl", side_effect=fake):
            return controller.ios_lock_check(self.UDID), calls

    def test_ios_unlocked_is_ok(self):
        # The shape real devicectl writes for the iPhone SE on the Mac.
        check, calls = self.ios({"result": {"deviceIdentifier": "X", "passcodeRequired": False,
                                            "unlockedSinceBoot": True}})
        self.assertEqual(check, {"status": "ok", "reason": ""})
        args, timeout = calls[0]
        self.assertEqual(args[:5], ("device", "info", "lockState", "--device", self.UDID))
        self.assertEqual(timeout, controller.DEVICE_CHECK_TIMEOUT_SECS)

    def test_ios_passcode_required_is_locked(self):
        check, _ = self.ios({"result": {"passcodeRequired": True, "unlockedSinceBoot": True}})
        self.assertEqual(check, {"status": "locked", "reason": "passcode lock"})

    def test_ios_devicectl_failure_is_an_error_with_its_trimmed_stderr(self):
        check, _ = self.ios(None, rc=1, err="ERROR: The device is not connected.\n" + "x" * 500)
        self.assertEqual(check["status"], "error")
        self.assertTrue(check["reason"].startswith("ERROR: The device is not connected. xx"))
        self.assertEqual(len(check["reason"]), controller.DEVICE_CHECK_REASON_MAX)

    def test_ios_timeout_is_an_error(self):
        # devicectl() turns a TimeoutExpired into rc 1 with the message.
        check, _ = self.ios(None, rc=1, err="Command '['xcrun']' timed out after 8 seconds")
        self.assertEqual(check, {"status": "error",
                                 "reason": "Command '['xcrun']' timed out after 8 seconds"})

    def test_ios_unreadable_json_is_an_error(self):
        for payload in ("not json", {"result": {}}, None):
            check, _ = self.ios(payload)
            self.assertEqual(check["status"], "error", payload)
            self.assertIn("lockState output unreadable", check["reason"])

    def android(self, keyguard):
        with patch.object(controller, "ADB_BIN", FAKE_ADB), \
                patch.dict(os.environ, {"FAKE_ADB_KEYGUARD": keyguard}):
            return controller.android_lock_check("ZA2235GDS8")

    def test_android_lock_states(self):
        os.chmod(FAKE_ADB, os.stat(FAKE_ADB).st_mode | stat.S_IEXEC)
        self.assertEqual(self.android("unlocked"), {"status": "ok", "reason": ""})
        self.assertEqual(self.android("locked"), {"status": "locked", "reason": "lock screen showing"})
        self.assertEqual(self.android("dreaming"), {"status": "locked", "reason": "lock screen showing"})
        self.assertEqual(self.android("offline"), {"status": "error", "reason": "adb: device offline"})

    def test_android_runs_the_keyguard_grep_on_the_serial(self):
        with patch.object(controller.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "mIsShowing=false\n", "")
            self.assertEqual(controller.android_lock_check("emulator-5554")["status"], "ok")
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[1:4], ["-s", "emulator-5554", "shell"])
        self.assertEqual(cmd[4], "dumpsys window | grep -E 'mIsShowing=|mDreamingLockscreen='")
        self.assertEqual(run.call_args[1]["timeout"], controller.DEVICE_CHECK_TIMEOUT_SECS)

    def test_android_timeout_and_missing_adb_are_errors(self):
        with patch.object(controller.subprocess, "run",
                          side_effect=subprocess.TimeoutExpired("adb", 8)):
            self.assertEqual(controller.android_lock_check("S", timeout=8),
                             {"status": "error", "reason": "adb: timed out after 8s"})
        with patch.object(controller, "ADB_BIN", "/nonexistent/adb"):
            check = controller.android_lock_check("S")
        self.assertEqual(check["status"], "error")
        self.assertIn("adb: not found", check["reason"])

    @staticmethod
    def wait_for(fn, timeout=5):
        deadline = time.monotonic() + timeout
        while not fn():
            if time.monotonic() > deadline:
                raise AssertionError("timed out")
            time.sleep(0.01)

    def test_probes_never_block_and_run_once_per_device(self):
        release = threading.Event()
        calls = []

        def slow(target):
            calls.append(target)
            release.wait(5)
            return {"status": "locked", "reason": "passcode lock"}
        checks = controller.DeviceChecks(ttl=60, probes={"ios": slow})
        started = time.monotonic()
        self.assertIsNone(checks.get("U", "ios", "U"))
        self.assertIsNone(checks.get("U", "ios", "U"))
        self.assertLess(time.monotonic() - started, 0.5)
        self.wait_for(lambda: calls)
        self.assertEqual(calls, ["U"])  # one in flight, not two
        release.set()
        self.wait_for(lambda: checks.get("U", "ios", "U") is not None)
        self.assertEqual(checks.get("U", "ios", "U"), {"status": "locked", "reason": "passcode lock"})
        time.sleep(0.05)
        self.assertEqual(calls, ["U"])  # fresh result is reused, no new probe

    def test_a_stale_result_is_served_while_it_is_rechecked(self):
        results = iter([{"status": "ok", "reason": ""}, {"status": "error", "reason": "adb: x"}])
        checks = controller.DeviceChecks(ttl=0, probes={"android": lambda serial: next(results)})
        checks.get("S", "android", "S")
        self.wait_for(lambda: checks.get("S", "android", "S") is not None)
        # The first result is stale at once (ttl 0): it is returned and a recheck starts.
        self.wait_for(lambda: checks.get("S", "android", "S")["status"] == "error")

    def test_a_crashing_probe_is_an_error(self):
        def boom(target):
            raise RuntimeError("kaput")
        checks = controller.DeviceChecks(probes={"ios": boom})
        checks.get("U", "ios", "U")
        self.wait_for(lambda: checks.get("U", "ios", "U") is not None)
        self.assertEqual(checks.get("U", "ios", "U"), {"status": "error", "reason": "kaput"})

    def test_entries_that_get_a_check(self):
        probed = []

        def probe(target):
            probed.append(target)
            return {"status": "ok", "reason": ""}
        checks = controller.DeviceChecks(probes={"ios": probe, "android": probe})
        devices = [
            {"id": "U1", "platform": "ios", "kind": "physical", "state": "available"},
            {"id": "R58N", "platform": "android", "kind": "physical", "state": "available"},
            {"id": "SIM-BOOTED", "platform": "ios", "kind": "simulator", "state": "booted"},
            {"id": "SIM-OFF", "platform": "ios", "kind": "simulator", "state": "shutdown"},
            {"id": "SIM-UP", "platform": "ios", "kind": "simulator", "state": "booting"},
            {"id": "avd-Pixel", "platform": "android", "kind": "emulator", "state": "booted"},
            {"id": "avd-Off", "platform": "android", "kind": "emulator", "state": "shutdown"},
            {"id": "avd-Up", "platform": "android", "kind": "emulator", "state": "booting"},
        ]
        running = {"Pixel": "emulator-5556"}
        first = controller.add_checks([dict(d) for d in devices], running, checks)
        # Only the booted simulator has one before any probe finished.
        self.assertEqual({d["id"] for d in first if "check" in d}, {"SIM-BOOTED"})
        self.wait_for(lambda: len(probed) == 3)
        self.assertEqual(sorted(probed), ["R58N", "U1", "emulator-5556"])  # the AVD via its serial
        self.wait_for(lambda: len([d for d in controller.add_checks(
            [dict(d) for d in devices], running, checks) if "check" in d]) == 4)
        later = controller.add_checks([dict(d) for d in devices], running, checks)
        self.assertEqual({d["id"] for d in later if "check" in d},
                         {"U1", "R58N", "SIM-BOOTED", "avd-Pixel"})
        for d in later:
            self.assertEqual(d["state"], next(x["state"] for x in devices if x["id"] == d["id"]))
        self.assertEqual(len(probed), 3)  # cached within the TTL

    def test_results_of_gone_devices_are_dropped(self):
        checks = controller.DeviceChecks(probes={"ios": lambda t: {"status": "ok", "reason": ""}})
        dev = {"id": "U1", "platform": "ios", "kind": "physical", "state": "available"}
        controller.add_checks([dict(dev)], {}, checks)
        self.wait_for(lambda: "check" in controller.add_checks([dict(dev)], {}, checks)[0])
        controller.add_checks([], {}, checks)
        self.assertEqual(checks._results, {})


class DeviceListingTests(unittest.TestCase):
    def test_paired_and_connected_phones_are_usable_and_unavailable_is_not(self):
        # The first row is verbatim output from a real iPhone on macOS 27, the
        # simulator row verbatim from a booted simulator: listed as a simulator, not here.
        self.assertEqual(controller.parse_devicectl_devices(DEVICECTL_OUTPUT),
                         ["00008030-000C50D42EE3802E", "00008030-AAAAAAAAAAAAAAAA"])

    def test_names_and_models_come_from_the_aligned_columns(self):
        info = controller.parse_devicectl_names(DEVICECTL_OUTPUT)
        self.assertEqual(info["00008030-000C50D42EE3802E"],
                         {"name": "Server\u2019s iPhone", "model": "iPhone SE (iPhone12,8)"})
        self.assertEqual(info["00008030-AAAAAAAAAAAAAAAA"]["model"], "iPhone 15")
        self.assertEqual(controller.parse_devicectl_names("no table"), {})

    def test_names_from_real_output_with_a_booted_simulator(self):
        # Verbatim from macOS 27.2 with the iPhone SE plugged in and a simulator booted.
        out = (
            "Name              Hostname   Identifier                                    State       Model                        Reality  \n"
            "---------------   --------   -------------------------------------------   ---------   --------------------------   ---------\n"
            "Server\u2019s iPhone              00008030-000C50D42EE3802E (UDID)              connected   iPhone SE (iPhone12,8)       physical \n"
            "iPhone 17                    C583ED39-9999-4E54-A3CE-6E7EF8AC4491 (UDID)   connected   iPhone 17 (iPhone18,3)       simulated\n")
        self.assertEqual(controller.parse_devicectl_devices(out), ["00008030-000C50D42EE3802E"])
        self.assertEqual(controller.parse_devicectl_names(out)["00008030-000C50D42EE3802E"],
                         {"name": "Server\u2019s iPhone", "model": "iPhone SE (iPhone12,8)"})

    def test_hex_usb_android_serial_is_not_mistaken_for_a_udid(self):
        controller._android_serials.update(at=0.0, serials=frozenset())
        with patch.object(controller, "adb_connected", return_value=["ce0417c1d3a5"]):
            self.assertEqual(controller.detect_platform("ce0417c1d3a5"), "android")
            self.assertEqual(controller.detect_platform("00008030-ABCDEF"), "ios")
        controller._android_serials.update(at=0.0, serials=frozenset())

    def test_explicit_platform_wins(self):
        self.assertEqual(controller.detect_platform("1.2.3.4:5", "ios"), "ios")


class IosGeometryTests(unittest.TestCase):
    def setUp(self):
        controller._screen_scales.clear()

    def test_scale_is_asked_once_per_device(self):
        with patch.object(controller, "mobile", return_value={"scale": 3}) as mobile:
            self.assertEqual(controller.px_to_pt("U", 300, 600), (100, 200))
            self.assertEqual(controller.px_to_pt("U", 30, 60), (10, 20))
        self.assertEqual(mobile.call_count, 1)

    def test_unknown_scale_fails_rather_than_tapping_the_wrong_place(self):
        with patch.object(controller, "mobile", return_value={}):
            with self.assertRaises(RuntimeError):
                controller.px_to_pt("U", 300, 600)
        self.assertNotIn("U", controller._screen_scales)

    def test_screen_size_comes_from_a_real_screenshot(self):
        sys.path.insert(0, str(ROOT / "tests"))
        import fake_adb
        with patch.object(controller, "screenshot_png", return_value=fake_adb.png(750, 1334)):
            self.assertEqual(controller.screen_size("U"), (750, 1334))

    def test_non_png_is_an_error(self):
        with self.assertRaises(RuntimeError):
            controller.png_size(b"not a png")


# Shaped like XCUITest's page source (attributes trimmed): coordinates in points.
XCUITEST_SOURCE = """<?xml version="1.0" encoding="UTF-8"?>
<XCUIElementTypeApplication type="XCUIElementTypeApplication" name="TempSensor" label="TempSensor"
    enabled="true" visible="true" accessible="false" x="0" y="0" width="375" height="667" index="0">
  <XCUIElementTypeWindow type="XCUIElementTypeWindow" enabled="true" visible="true"
      accessible="false" x="0" y="0" width="375" height="667" index="0">
    <XCUIElementTypeStaticText type="XCUIElementTypeStaticText" value="End User License Agreement"
        name="eula_title" label="End User License Agreement" enabled="true" visible="true"
        accessible="true" x="16" y="40.5" width="343" height="24.25" index="0"/>
    <XCUIElementTypeButton type="XCUIElementTypeButton" name="accept_button" enabled="true"
        visible="true" accessible="true" x="87.5" y="600" width="200" height="44" index="1"/>
    <XCUIElementTypeButton type="XCUIElementTypeButton" name="offscreen_button" label="Later"
        enabled="true" visible="false" accessible="true" x="87.5" y="900" width="200" height="44"/>
    <XCUIElementTypeOther type="XCUIElementTypeOther" enabled="true" visible="true"
        accessible="false" x="0" y="0" width="375" height="20"/>
  </XCUIElementTypeWindow>
</XCUIElementTypeApplication>"""


class ElementParsingTests(unittest.TestCase):
    def test_xcuitest_points_become_pixels(self):
        self.assertEqual(controller.parse_xcuitest_elements(XCUITEST_SOURCE, 2.0), [
            {"id": "TempSensor", "x": 0, "y": 0, "w": 750, "h": 1334, "label": "TempSensor"},
            {"id": "eula_title", "x": 32, "y": 81, "w": 686, "h": 48,
             "label": "End User License Agreement"},
            {"id": "accept_button", "x": 175, "y": 1200, "w": 400, "h": 88},
        ])

    def test_xcuitest_fractional_scale_rounds(self):
        el = controller.parse_xcuitest_elements(XCUITEST_SOURCE, 3.0)[1]
        self.assertEqual((el["x"], el["y"], el["w"], el["h"]), (48, 122, 1029, 73))

    def test_uiautomator_prefix_is_removed_and_unnamed_nodes_dropped(self):
        sys.path.insert(0, str(ROOT / "tests"))
        import fake_adb
        ids = [e["id"] for e in controller.parse_uiautomator_elements(fake_adb.WINDOW_XML)]
        self.assertEqual(ids, ["content", "title", "accept_button"])

    def test_density_override_wins(self):
        self.assertEqual(controller.parse_wm_density("Physical density: 390"), 390)
        self.assertEqual(controller.parse_wm_density(
            "Physical density: 420\nOverride density: 480"), 480)
        with self.assertRaises(RuntimeError):
            controller.parse_wm_density("error: no display")


class RecordingStateTests(unittest.TestCase):
    def tearDown(self):
        controller._recordings.clear()

    def test_failed_start_releases_the_device(self):
        with patch.object(controller, "mobile", side_effect=RuntimeError("no appium")):
            with self.assertRaises(RuntimeError):
                controller.record_start("U")
        self.assertEqual(controller._recordings, {})

    def test_failed_stop_releases_the_device(self):
        with patch.object(controller, "mobile", return_value={"uuid": "x"}):
            token = controller.record_start("U")
        with patch.object(controller, "mobile", side_effect=RuntimeError("appium died")):
            with self.assertRaises(RuntimeError):
                controller.record_stop(token)
        with patch.object(controller, "mobile", return_value={"uuid": "y"}):
            controller.record_start("U")  # would raise 409 if still marked active

    def test_only_old_finished_recordings_are_pruned(self):
        with tempfile.TemporaryDirectory() as tmp:
            old, recent = Path(tmp) / "old.mp4", Path(tmp) / "new.mp4"
            old.write_bytes(b"x")
            recent.write_bytes(b"x")
            controller._recordings.update({
                "old": {"path": str(old), "udid": "U", "done": True, "finished": 100.0},
                "new": {"path": str(recent), "udid": "U", "done": True, "finished": 990.0},
                "active": {"path": "unused", "udid": "V", "done": False, "finished": None},
            })
            self.assertEqual(controller.prune_recordings(max_age=100, now=1000.0), ["old"])
            self.assertFalse(old.exists())
            self.assertTrue(recent.exists())
            self.assertEqual(sorted(controller._recordings), ["active", "new"])


class ShutdownTests(unittest.TestCase):
    def test_sigterm_stops_the_service_cleanly(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        env = dict(os.environ, CONTROLLER_PORT=str(port), CONTROLLER_BIND="127.0.0.1", ADB_BIN=FAKE_ADB)
        proc = subprocess.Popen([sys.executable, str(ROOT / "device_controller.py")], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(100):
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2):
                        break
                except OSError:
                    time.sleep(0.1)
            proc.send_signal(signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=15), 0)
        finally:
            proc.kill()
            proc.wait()

    def test_appium_listens_only_where_appium_url_points(self):
        started = []

        class Proc:
            def poll(self):
                return None
        with patch.object(controller, "appium_ready", side_effect=[False, True]), \
                patch.object(controller.shutil, "which", return_value="/bin/appium"), \
                patch.object(controller.subprocess, "Popen",
                             side_effect=lambda cmd, **kw: started.append(cmd) or Proc()), \
                patch.object(controller, "_appium_proc", None), \
                patch.object(controller, "APPIUM_URL", "http://127.0.0.1:4799"):
            self.assertTrue(controller._ensure_appium_locked())
        cmd = started[0]
        self.assertEqual(cmd[cmd.index("--address") + 1], "127.0.0.1")
        self.assertEqual(cmd[cmd.index("--port") + 1], "4799")

    def test_stop_appium_terminates_our_child_only(self):
        child = subprocess.Popen(["sleep", "60"])
        with patch.object(controller, "_appium_proc", child):
            controller.stop_appium()
        self.assertIsNotNone(child.poll())
        controller.stop_appium()  # nothing started: a no-op


if __name__ == "__main__":
    unittest.main()
