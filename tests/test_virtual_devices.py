import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import android_stream
import device_controller as controller
import virtual_devices as vd

FAKE_SIMCTL = str(ROOT / "tests" / "fake_simctl.py")
FAKE_ADB = str(ROOT / "tests" / "fake_adb.py")
IOS = "com.apple.CoreSimulator.SimRuntime.iOS-27-2"
SIM = "AD57B1FD-6717-4F14-9117-1228FA397481"
SIM2 = "C583ED39-9999-4E54-A3CE-6E7EF8AC4491"
PHONE = "00008030-ABCDEF"


def sim_state(*states):
    """simctl state with SIM (and SIM2) in the given states, plus devices that must be skipped."""
    devices = {IOS: [{"udid": SIM, "name": "iPhone 18 Pro", "state": states[0], "isAvailable": True}],
               "com.apple.CoreSimulator.SimRuntime.watchOS-12-0":
                   [{"udid": "WATCH-1", "name": "Watch", "state": "Shutdown", "isAvailable": True}]}
    if len(states) > 1:
        devices[IOS].append({"udid": SIM2, "name": "iPhone 17", "state": states[1], "isAvailable": True})
    devices[IOS].append({"udid": "GONE-1", "name": "Old", "state": "Shutdown", "isAvailable": False})
    return {"devices": devices}


def make_avd(home, name, device="pixel_9"):
    avd_dir = Path(home) / f"{name}.avd"
    avd_dir.mkdir(parents=True)
    (avd_dir / "config.ini").write_text(f"hw.device.name={device}\nhw.lcd.width=1080\n")
    (Path(home) / f"{name}.ini").write_text(f"avd.ini.encoding=UTF-8\npath={avd_dir}\ntarget=android-36\n")


class FakeAdb:
    """adb + adb_serials callables for VirtualDevices: emulators come online once booted."""

    def __init__(self):
        self.running = {}  # serial -> avd name
        self.calls = []
        self.on_kill = lambda: None

    def serials(self):
        return list(self.running)

    def __call__(self, serial, *args, timeout=60):
        self.calls.append((serial,) + args)
        if serial not in self.running:
            raise RuntimeError(f"device '{serial}' not found")
        if args == ("emu", "avd", "name"):
            return f"{self.running[serial]}\r\nOK"
        if args == ("shell", vd.EMULATOR_READY_CHECK):
            return "READY"
        if args == ("emu", "kill"):
            self.running.pop(serial)
            self.on_kill()  # the real console kill ends the emulator process
            return "OK"
        return ""


class Fixture:
    def __init__(self, test, states=("Shutdown",), env=None):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.state_file = self.dir / "simctl.json"
        self.state_file.write_text(json.dumps(sim_state(*states)))
        os.chmod(FAKE_SIMCTL, os.stat(FAKE_SIMCTL).st_mode | stat.S_IEXEC)
        self.avd_home = self.dir / "avd"
        self.avd_home.mkdir()
        make_avd(self.avd_home, "MT_Pixel")
        self.emulator = self.dir / "emulator"
        self.emulator.write_text("#!/bin/sh\nexec sleep 60\n")
        self.emulator.chmod(0o755)
        self.adb = FakeAdb()
        self.log = []
        self.forgotten = []
        test_env = {"SIMCTL": f"{sys.executable} {FAKE_SIMCTL}", "ANDROID_AVD_HOME": str(self.avd_home),
                    "EMULATOR_BIN": str(self.emulator), "VIRTUAL_IDLE_SHUTDOWN_SECS": "60",
                    "VIRTUAL_BOOT_TIMEOUT_SECS": "20", "TMPDIR": str(self.dir)}
        test_env.update(env or {})
        p = patch.dict(os.environ, {"FAKE_SIMCTL_STATE": str(self.state_file), "TMPDIR": str(self.dir)})
        p.start()
        test.addCleanup(p.stop)
        self.v = vd.VirtualDevices(self.adb, self.adb.serials, self.log.append,
                                   on_shutdown=self.forgotten.append, env=test_env)
        self.adb.on_kill = lambda: [proc.terminate() for proc in self.v._procs.values()]
        test.addCleanup(self.stop_emulators)

    def stop_emulators(self):
        for proc in list(self.v._procs.values()):
            proc.kill()
            proc.wait()

    def simctl_calls(self):
        return json.loads(self.state_file.read_text()).get("calls", [])

    def start_external_emulator(self, name="MT_Pixel", serial="emulator-5556"):
        self.adb.running[serial] = name


class ParsingTests(unittest.TestCase):
    def test_lists_available_ios_simulators_only(self):
        sims = vd.parse_simctl_devices(json.dumps(sim_state("Booted", "Shutdown")))
        self.assertEqual([(s["udid"], s["state"]) for s in sims], [(SIM, "booted"), (SIM2, "shutdown")])
        self.assertEqual(sims[0]["runtime"], "iOS-27-2")

    def test_bad_simctl_output_is_no_simulators(self):
        self.assertEqual(vd.parse_simctl_devices("not json"), [])

    def test_reads_avds_from_ini_files(self):
        with tempfile.TemporaryDirectory() as home:
            make_avd(home, "Pixel_A", "pixel_9")
            make_avd(home, "Tablet", "pixel_tablet")
            (Path(home) / "bad name.ini").write_text("path=/nowhere\n")
            self.assertEqual(vd.list_avds(home), [{"name": "Pixel_A", "model": "pixel_9"},
                                                  {"name": "Tablet", "model": "pixel_tablet"}])
        self.assertEqual(vd.list_avds("/no/such/avd/home"), [])

    def test_avd_name_from_emu_console(self):
        self.assertEqual(vd.parse_emu_avd_name("MT_Pixel\r\nOK\r\n"), "MT_Pixel")
        self.assertIsNone(vd.parse_emu_avd_name("OK"))


class SimulatorTests(unittest.TestCase):
    def test_listing_has_kind_name_and_state(self):
        f = Fixture(self, states=("Booted", "Shutdown"))
        entries, errors, hidden = f.v.listing([])
        self.assertEqual(errors, {})
        self.assertEqual(hidden, set())
        self.assertEqual(entries, [
            {"id": SIM, "platform": "ios", "kind": "simulator", "model": "iPhone 18 Pro",
             "name": "iPhone 18 Pro", "state": "booted"},
            {"id": SIM2, "platform": "ios", "kind": "simulator", "model": "iPhone 17",
             "name": "iPhone 17", "state": "shutdown"},
            {"id": "avd-MT_Pixel", "platform": "android", "kind": "emulator", "model": "pixel_9",
             "name": "MT_Pixel", "state": "shutdown"},
        ])

    def test_first_use_boots_a_shut_down_simulator(self):
        f = Fixture(self)
        self.assertEqual(f.v.resolve(SIM), SIM)
        self.assertEqual(f.v.simulator(SIM)["state"], "booted")
        self.assertIn(["boot", SIM], f.simctl_calls())
        self.assertIn(["bootstatus", SIM], f.simctl_calls())
        boots = len(f.simctl_calls())
        f.v.resolve(SIM)  # already booted: no second boot
        self.assertNotIn(["boot", SIM], f.simctl_calls()[boots:])

    def test_resolve_without_boot_leaves_it_off(self):
        f = Fixture(self)
        f.v.resolve(SIM, boot=False)
        self.assertNotIn(["boot", SIM], f.simctl_calls())

    def test_physical_ids_pass_through(self):
        f = Fixture(self)
        self.assertEqual(f.v.resolve(PHONE), PHONE)
        self.assertFalse(f.v.is_virtual_id(PHONE))
        self.assertFalse(f.v.shutdown(PHONE))

    def test_idle_simulator_it_booted_is_shut_down(self):
        f = Fixture(self)
        f.v.resolve(SIM)
        self.assertEqual(f.v.idle_devices(), [])
        later = time.monotonic() + 61
        self.assertEqual(f.v.idle_devices(now=later), [SIM])
        with patch.object(vd.time, "monotonic", return_value=later):
            f.v.reap_idle()
        self.assertEqual(f.v.simulator(SIM)["state"], "shutdown")
        self.assertIn(SIM, f.forgotten)

    def test_shutdown_stops_the_wda_run_that_would_boot_it_again(self):
        f = Fixture(self)
        f.v.resolve(SIM)
        real_run = vd.subprocess.run
        with patch.object(vd.subprocess, "run", side_effect=real_run) as run:
            f.v.shutdown(SIM)
        self.assertIn(["pkill", "-f", f"xcodebuild.*-destination id={SIM}"],
                      [c.args[0] for c in run.call_args_list])

    def test_held_device_is_never_idle(self):
        f = Fixture(self)
        f.v.resolve(SIM)
        f.v.hold(SIM)
        self.assertEqual(f.v.idle_devices(now=time.monotonic() + 3600), [])
        f.v.release(SIM)
        self.assertEqual(f.v.idle_devices(now=time.monotonic() + 3600), [SIM])

    def test_simulator_booted_by_someone_else_is_not_reaped(self):
        f = Fixture(self, states=("Booted",))
        f.v.resolve(SIM)
        self.assertEqual(f.v.idle_devices(now=time.monotonic() + 3600), [])

    def test_idle_shutdown_can_be_turned_off(self):
        f = Fixture(self, env={"VIRTUAL_IDLE_SHUTDOWN_SECS": "0"})
        f.v.resolve(SIM)
        self.assertEqual(f.v.idle_devices(now=time.monotonic() + 3600), [])

    def test_boot_past_the_limit_is_refused(self):
        f = Fixture(self, states=("Booted", "Shutdown"), env={"VIRTUAL_MAX_BOOTED": "1"})
        with self.assertRaises(vd.CapacityError):
            f.v.resolve(SIM2)
        self.assertNotIn(["boot", SIM2], f.simctl_calls())

    def test_missing_simctl_is_no_simulators_and_no_error(self):
        f = Fixture(self, env={"SIMCTL": "mt-test-no-simctl"})
        entries, errors, _ = f.v.listing([])
        self.assertEqual([e["kind"] for e in entries], ["emulator"])
        self.assertEqual(errors, {})


class EmulatorTests(unittest.TestCase):
    def test_first_use_boots_the_avd_and_maps_it_to_its_serial(self):
        f = Fixture(self)
        real_popen = vd.subprocess.Popen

        def popen(cmd, **kw):
            if "-avd" not in cmd:  # subprocess.run (simctl) goes through Popen too
                return real_popen(cmd, **kw)
            f.adb.running[f"emulator-{cmd[cmd.index('-port') + 1]}"] = cmd[cmd.index("-avd") + 1]
            return real_popen(cmd, **kw)

        with patch.object(vd.subprocess, "Popen", side_effect=popen) as spawned:
            serial = f.v.resolve("avd-MT_Pixel")
        self.assertRegex(serial, r"emulator-\d+")
        cmd = spawned.call_args[0][0]
        self.assertEqual(cmd[:3], [str(f.emulator), "-avd", "MT_Pixel"])
        self.assertIn("-no-window", cmd)
        entries, _, hidden = f.v.listing(f.adb.serials())
        self.assertEqual(hidden, {serial})
        self.assertEqual(entries[-1]["state"], "booted")
        # The same id keeps working and doesn't boot it again.
        with patch.object(f.v, "_boot_emulator") as again:
            self.assertEqual(f.v.resolve("avd-MT_Pixel"), serial)
        again.assert_not_called()
        self.assertTrue(f.v.shutdown("avd-MT_Pixel"))
        self.assertNotIn(serial, f.adb.running)
        self.assertEqual(f.forgotten, ["avd-MT_Pixel", serial])

    def test_running_emulator_is_used_not_booted(self):
        f = Fixture(self)
        f.start_external_emulator()
        with patch.object(f.v, "_boot_emulator") as spawned:
            self.assertEqual(f.v.resolve("avd-MT_Pixel"), "emulator-5556")
        spawned.assert_not_called()
        self.assertEqual(f.v.idle_devices(now=time.monotonic() + 3600), [])

    def test_emulator_that_exits_while_booting_is_an_error(self):
        f = Fixture(self)
        f.emulator.write_text("#!/bin/sh\nexit 3\n")
        with self.assertRaisesRegex(RuntimeError, "exited with 3"):
            f.v.resolve("avd-MT_Pixel")

    def test_missing_emulator_binary_says_how_to_install_it(self):
        f = Fixture(self, env={"EMULATOR_BIN": "/no/emulator"})
        with self.assertRaisesRegex(RuntimeError, "sdkmanager emulator"):
            f.v.resolve("avd-MT_Pixel")

    def test_unknown_avd_id_passes_through(self):
        f = Fixture(self)
        self.assertEqual(f.v.resolve("avd-Nope"), "avd-Nope")
        self.assertFalse(f.v.shutdown("avd-Nope"))


class CapsTests(unittest.TestCase):
    def test_simulator_session_has_no_signing_caps(self):
        env = {"APPIUM_ORG_ID": "TEAM", "APPIUM_WDA_BUNDLE_ID": "com.x.WDA"}
        with patch.dict(os.environ, env):
            sim = controller.build_caps(SIM, simulator=True)
            phone = controller.build_caps(PHONE, simulator=False)
        self.assertNotIn("appium:xcodeOrgId", sim)
        self.assertNotIn("appium:updatedWDABundleId", sim)
        self.assertEqual(sim["appium:udid"], SIM)
        self.assertEqual(phone["appium:xcodeOrgId"], "TEAM")


class ServiceTests(unittest.TestCase):
    """The HTTP routes, with simctl, the emulator and adb faked."""

    def setUp(self):
        self.f = Fixture(self)
        os.chmod(FAKE_ADB, os.stat(FAKE_ADB).st_mode | stat.S_IEXEC)
        for p in (patch.object(controller, "_virtual", self.f.v),
                  patch.object(controller, "ADB_BIN", FAKE_ADB),
                  patch.object(controller, "_streams", android_stream.StreamManager(FAKE_ADB)),
                  patch.object(controller, "list_devices", return_value=([PHONE], None)),
                  patch.object(controller, "appium_ready", return_value=False),
                  patch.object(controller, "TOKEN", "")):
            p.start()
            self.addCleanup(p.stop)
        controller._snapshot_cache.update(at=0.0, body=None)
        controller._android_serials.update(at=0.0, serials=frozenset())
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), controller.Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, data=None, headers=None):
        req = urllib.request.Request(self.url + path, data, headers or {}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_devices_lists_simulators_and_avds(self):
        status, body = self.request("GET", "/devices")
        self.assertEqual(status, 200)
        kinds = {d["id"]: (d["kind"], d["state"]) for d in body["devices"]}
        self.assertEqual(kinds[PHONE], ("physical", "available"))
        self.assertEqual(kinds[SIM], ("simulator", "shutdown"))
        self.assertEqual(kinds["avd-MT_Pixel"], ("emulator", "shutdown"))

    def test_boot_and_shutdown_a_simulator(self):
        self.assertEqual(self.request("POST", f"/devices/{SIM}/boot", b"{}"), (200, {"ok": True}))
        self.assertEqual(self.f.v.simulator(SIM)["state"], "booted")
        _, body = self.request("GET", "/devices")
        self.assertEqual([d["state"] for d in body["devices"] if d["id"] == SIM], ["booted"])
        self.assertEqual(self.request("POST", f"/devices/{SIM}/shutdown", b"{}"), (200, {"ok": True}))
        self.assertEqual(self.f.v.simulator(SIM)["state"], "shutdown")

    def test_boot_on_a_phone_is_refused(self):
        status, body = self.request("POST", f"/devices/{PHONE}/boot", b"{}")
        self.assertEqual((status, body["error"]["code"]), (400, "not_virtual"))

    def test_boot_past_the_limit_is_409(self):
        self.f.v.max_booted = 1
        self.f.start_external_emulator()
        status, body = self.request("POST", f"/devices/{SIM}/boot", b"{}")
        self.assertEqual((status, body["error"]["code"]), (409, "capacity_exceeded"))

    def test_malformed_action_does_not_boot(self):
        status, body = self.request("POST", f"/devices/{SIM}/actions",
                                    json.dumps({"action": "tap"}).encode())
        self.assertEqual(status, 400)
        self.assertNotIn(["boot", SIM], self.f.simctl_calls())

    def test_action_on_simulator_boots_it_then_runs(self):
        with patch.object(controller, "mobile", return_value={"ok": True}) as mobile:
            status, _ = self.request("POST", f"/devices/{SIM}/actions",
                                     json.dumps({"action": "dismiss-keyboard"}).encode())
        self.assertEqual(status, 200)
        self.assertIn(["boot", SIM], self.f.simctl_calls())
        mobile.assert_called_once_with(SIM, "mobile: hideKeyboard", {}, timeout=15)

    def test_device_build_is_refused_on_a_simulator(self):
        import plistlib
        import zipfile
        import io
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("Payload/My.app/Info.plist",
                        plistlib.dumps({"CFBundleIdentifier": "com.x.my",
                                        "CFBundleSupportedPlatforms": ["iPhoneOS"]}))
        status, body = self.request("POST", f"/devices/{SIM}/apps", buf.getvalue(),
                                    {"Content-Type": "application/octet-stream"})
        self.assertEqual((status, body["error"]["code"]), (400, "invalid_app"))
        self.assertIn("simulator build", body["error"]["message"])

    def test_simulator_build_installs_with_simctl(self):
        import plistlib
        import zipfile
        import io
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("Payload/My.app/Info.plist",
                        plistlib.dumps({"CFBundleIdentifier": "com.x.my",
                                        "CFBundleSupportedPlatforms": ["iPhoneSimulator"]}))
        status, body = self.request("POST", f"/devices/{SIM}/apps", buf.getvalue(),
                                    {"Content-Type": "application/octet-stream"})
        self.assertEqual((status, body), (200, {"ok": True, "platform": "ios",
                                                "app_id": "com.x.my", "app_name": None}))
        installs = [c for c in self.f.simctl_calls() if c[0] == "install"]
        self.assertEqual(installs[0][1], SIM)
        self.assertTrue(installs[0][2].endswith("My.app"))
        status, body = self.request("DELETE", f"/devices/{SIM}/apps/com.x.my")
        self.assertEqual((status, body), (200, {"ok": True}))
        self.assertIn(["uninstall", SIM, "com.x.my"], self.f.simctl_calls())

    def test_health_reports_virtual_tooling(self):
        _, body = self.request("GET", "/health")
        self.assertTrue(body["emulator"])
        self.assertIn("simctl", body)


if __name__ == "__main__":
    unittest.main()
