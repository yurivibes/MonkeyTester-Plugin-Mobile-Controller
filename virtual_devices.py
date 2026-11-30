"""iOS simulators and Android emulators (AVDs): listing, boot on demand, idle shutdown.

Ids are stable across boots, so a client can pick a shut-down device from
`/devices` and use the same id once it runs:

- a simulator is its UDID, as `simctl` prints it;
- an AVD is `avd-<AVD name>`. While it runs, adb knows it as `emulator-<port>`;
  `resolve()` maps the id to that serial for the adb code.

Only devices this controller booted are shut down when idle. Devices booted by
someone else (Simulator.app, Android Studio) are used but never stopped.
"""
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

AVD_PREFIX = "avd-"
# AVD names are letters, digits, `.`, `_`, `-` (avdmanager refuses anything else).
AVD_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}")
EMULATOR_SERIAL = re.compile(r"emulator-(\d+)")
FIRST_EMULATOR_PORT = 5554
LAST_EMULATOR_PORT = 5682
LIST_TTL_SECS = 2.0
# Booted is not ready: right after sys.boot_completed, /sdcard and screencap
# can still fail for a few seconds, so the first screenshot would 502.
EMULATOR_READY_CHECK = ('[ "$(getprop sys.boot_completed)" = 1 ] && test -w /sdcard/ '
                        '&& screencap -p > /dev/null && echo READY')


class CapacityError(Exception):
    """Booting one more virtual device would pass VIRTUAL_MAX_BOOTED."""


def _int_env(env, name, default):
    try:
        return int(env.get(name, "").strip() or default)
    except ValueError:
        return default


def parse_simctl_devices(text):
    """Available iOS simulators in `simctl list devices available -j` output, as
    [{"udid", "name", "state", "runtime"}]. `state` is lower-cased
    (`booted`, `shutdown`, `booting`, `shutting down`)."""
    try:
        data = json.loads(text or "{}")
    except ValueError:
        return []
    sims = []
    for runtime, devices in sorted((data.get("devices") or {}).items()):
        if ".SimRuntime.iOS-" not in runtime:
            continue  # watchOS / tvOS / visionOS simulators are not phones
        for d in devices or []:
            if d.get("isAvailable") is False or not d.get("udid"):
                continue
            sims.append({"udid": d["udid"], "name": d.get("name") or None,
                         "state": str(d.get("state") or "").lower(),
                         "runtime": runtime.rsplit(".", 1)[-1]})
    return sims


def parse_avd_ini(text):
    """key -> value of an AVD .ini / config.ini file."""
    values = {}
    for line in (text or "").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip()
    return values


def list_avds(avd_home):
    """[{"name", "model"}] for each AVD under avd_home, sorted by name.

    Read from the `<name>.ini` files directly: no emulator binary needed, and
    it is cheap enough to run on every device poll.
    """
    home = Path(avd_home)
    if not home.is_dir():
        return []
    avds = []
    for ini in sorted(home.glob("*.ini")):
        name = ini.stem
        if not AVD_NAME.fullmatch(name):
            continue
        try:
            path = parse_avd_ini(ini.read_text(errors="replace")).get("path", "")
            cfg_file = Path(path) / "config.ini" if path else home / f"{name}.avd" / "config.ini"
            cfg = parse_avd_ini(cfg_file.read_text(errors="replace")) if cfg_file.is_file() else {}
        except OSError:
            continue
        model = cfg.get("hw.device.name") or cfg.get("avd.ini.displayname") or None
        avds.append({"name": name, "model": model})
    return avds


def parse_emu_avd_name(output):
    """AVD name from `adb -s emulator-N emu avd name` (`NAME\\r\\nOK`)."""
    for line in (output or "").splitlines():
        line = line.strip()
        if line and line != "OK":
            return line if AVD_NAME.fullmatch(line) else None
    return None


class VirtualDevices:
    """State for simulators and emulators. One per controller process.

    `adb(serial, *args, timeout=)` and `adb_serials()` come from the controller,
    so emulators share its adb binary and its error messages.
    """

    def __init__(self, adb, adb_serials, log, on_shutdown=None, env=None):
        env = os.environ if env is None else env
        self.adb = adb
        self.adb_serials = adb_serials
        self.log = log
        self.on_shutdown = on_shutdown or (lambda dev_id: None)
        android_home = env.get("ANDROID_HOME", "").strip() or \
            os.path.expanduser("~/Library/Android/sdk")
        self.simctl = shlex.split(env.get("SIMCTL", "xcrun simctl"))
        self.emulator_bin = env.get("EMULATOR_BIN", "").strip() or \
            os.path.join(android_home, "emulator", "emulator")
        self.avd_home = env.get("ANDROID_AVD_HOME", "").strip() or \
            os.path.expanduser("~/.android/avd")
        self.emulator_args = shlex.split(env.get(
            "EMULATOR_ARGS", "-no-window -no-audio -no-boot-anim"))
        self.idle_secs = _int_env(env, "VIRTUAL_IDLE_SHUTDOWN_SECS", 900)
        self.max_booted = _int_env(env, "VIRTUAL_MAX_BOOTED", 3)
        self.boot_timeout = _int_env(env, "VIRTUAL_BOOT_TIMEOUT_SECS", 300)
        self._lock = threading.Lock()
        self._boot_locks = {}       # id -> Lock, so two requests never boot one device twice
        self._last_used = {}        # id -> monotonic time of the last request
        self._busy = {}             # id -> open streams/recordings holding it awake
        self._ours = set()          # ids this controller booted (the only ones it shuts down)
        self._booting = set()
        self._procs = {}            # AVD id -> emulator Popen
        self._avd_serials = {}      # emulator serial -> AVD name, cached once read
        self._sims = {"at": -1e9, "list": [], "error": None}

    # ── listing ──

    def simctl_available(self):
        return bool(self.simctl) and shutil.which(self.simctl[0]) is not None

    def emulator_available(self):
        return os.path.exists(self.emulator_bin)

    def _run(self, cmd, timeout):
        self.log(f"[VIRTUAL] {' '.join(cmd)}")
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError:
            raise RuntimeError(f"{cmd[0]} not found")
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"timed out after {timeout}s: {' '.join(cmd[:4])}")
        if r.returncode != 0:
            raise RuntimeError(f"{' '.join(cmd[:4])} failed: "
                               f"{(r.stderr or r.stdout).strip()[:300]}")
        return r.stdout

    def simulators(self, fresh=False):
        """(sims, error). Cached for LIST_TTL_SECS; `fresh` skips the cache."""
        with self._lock:
            if not fresh and time.monotonic() - self._sims["at"] < LIST_TTL_SECS:
                return self._sims["list"], self._sims["error"]
        try:
            sims, error = parse_simctl_devices(self._run(
                self.simctl + ["list", "devices", "available", "-j"], 30)), None
        except RuntimeError as e:
            sims, error = [], str(e)
        with self._lock:
            self._sims.update(at=time.monotonic(), list=sims, error=error)
        return sims, error

    def simulator(self, udid):
        for s in self.simulators()[0]:
            if s["udid"] == udid:
                return s
        return None

    def is_simulator(self, dev_id):
        return self.simulator(dev_id) is not None

    def running_emulators(self, serials=None):
        """AVD name -> adb serial, for emulators adb lists as online."""
        serials = self.adb_serials() if serials is None else serials
        running = {}
        for serial in serials:
            if not EMULATOR_SERIAL.fullmatch(serial):
                continue
            name = self._avd_serials.get(serial)
            if name is None:
                try:
                    name = parse_emu_avd_name(self.adb(serial, "emu", "avd", "name", timeout=10))
                except Exception:
                    name = None
                if name:
                    self._avd_serials[serial] = name
            if name:
                running[name] = serial
        return running

    def listing(self, adb_serials):
        """(entries, errors, hidden serials) for GET /devices.

        `hidden` are the emulator serials now listed under their AVD id, so the
        controller doesn't list the same emulator twice.
        """
        entries, errors = [], {}
        sims, err = self.simulators()
        if err and self.simctl_available():
            errors["simulators"] = err
        for s in sims:
            state = "booting" if s["udid"] in self._booting else s["state"]
            entries.append({"id": s["udid"], "platform": "ios", "kind": "simulator",
                            "model": s["name"], "name": s["name"],
                            "state": "booted" if state == "booted" else
                                     "booting" if state == "booting" else "shutdown"})
        try:
            avds = list_avds(self.avd_home)
        except Exception as e:
            avds, errors["emulators"] = [], str(e)
        running = self.running_emulators(adb_serials)
        for a in avds:
            dev_id = AVD_PREFIX + a["name"]
            state = ("booted" if a["name"] in running else
                     "booting" if dev_id in self._booting else "shutdown")
            entries.append({"id": dev_id, "platform": "android", "kind": "emulator",
                            "model": a["model"], "name": a["name"], "state": state})
        return entries, errors, set(running.values())

    # ── resolve + boot ──

    def is_virtual_id(self, dev_id):
        return dev_id.startswith(AVD_PREFIX) or self.is_simulator(dev_id)

    def resolve(self, dev_id, boot=True):
        """Id to use against the device: the adb serial for an AVD, the UDID for
        a simulator, the id itself for anything else. Boots a shut-down virtual
        device first when `boot` is set."""
        if dev_id.startswith(AVD_PREFIX):
            name = dev_id[len(AVD_PREFIX):]
            if not AVD_NAME.fullmatch(name) or name not in {a["name"] for a in list_avds(self.avd_home)}:
                return dev_id  # not an AVD here: let the caller fail on it like any unknown id
            self.touch(dev_id)
            serial = self.running_emulators().get(name)
            if serial or not boot:
                return serial or dev_id
            return self._boot_emulator(dev_id, name)
        sim = self.simulator(dev_id)
        if sim is None:
            return dev_id
        self.touch(dev_id)
        if boot and sim["state"] != "booted":
            self._boot_simulator(dev_id)
        return dev_id

    def _boot_lock(self, dev_id):
        with self._lock:
            return self._boot_locks.setdefault(dev_id, threading.Lock())

    def _check_capacity(self):
        if self.max_booted <= 0:
            return
        booted = [s for s in self.simulators(fresh=True)[0] if s["state"] == "booted"]
        count = len(booted) + len(self.running_emulators()) + len(self._booting)
        if count >= self.max_booted:
            raise CapacityError(
                f"{count} simulators/emulators already running "
                f"(VIRTUAL_MAX_BOOTED={self.max_booted}); shut one down first")

    def _boot_simulator(self, udid):
        with self._boot_lock(udid):
            sim = None
            for s in self.simulators(fresh=True)[0]:
                if s["udid"] == udid:
                    sim = s
            if sim is None or sim["state"] == "booted":
                return
            if sim["state"] != "booting":
                self._check_capacity()
            self._booting.add(udid)
            try:
                self.log(f"booting simulator {sim['name']} ({udid})")
                if sim["state"] != "booting":
                    self._run(self.simctl + ["boot", udid], 120)
                self._run(self.simctl + ["bootstatus", udid], self.boot_timeout)
                with self._lock:
                    self._ours.add(udid)
                    self._last_used[udid] = time.monotonic()
            finally:
                self._booting.discard(udid)
                self.simulators(fresh=True)

    def _free_port(self):
        used = {int(m.group(1)) for s in self.adb_serials()
                for m in [EMULATOR_SERIAL.fullmatch(s)] if m}
        for port in range(FIRST_EMULATOR_PORT, LAST_EMULATOR_PORT + 1, 2):
            if port in used or port + 1 in used:
                continue
            try:
                with socket.socket() as a, socket.socket() as b:
                    a.bind(("127.0.0.1", port))
                    b.bind(("127.0.0.1", port + 1))
            except OSError:
                continue
            return port
        raise RuntimeError("no free emulator console port in 5554-5682")

    def _boot_emulator(self, dev_id, name):
        with self._boot_lock(dev_id):
            serial = self.running_emulators().get(name)
            if serial:
                return serial
            if not self.emulator_available():
                raise RuntimeError(f"Android emulator not found at {self.emulator_bin} "
                                   "(install it: sdkmanager emulator; or set EMULATOR_BIN)")
            self._check_capacity()
            port = self._free_port()
            serial = f"emulator-{port}"
            log_path = Path(tempfile.gettempdir()) / f"mt_emulator_{name}.log"
            cmd = [self.emulator_bin, "-avd", name, "-port", str(port)] + self.emulator_args
            self.log(f"booting emulator {name} as {serial}: {' '.join(cmd)}")
            self._booting.add(dev_id)
            try:
                with open(log_path, "ab") as out:
                    proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT,
                                            stdin=subprocess.DEVNULL, start_new_session=True)
                self._procs[dev_id] = proc
                deadline = time.monotonic() + self.boot_timeout
                while True:
                    if proc.poll() is not None:
                        raise RuntimeError(f"emulator {name} exited with {proc.returncode} "
                                           f"while booting; see {log_path}")
                    if time.monotonic() > deadline:
                        self._kill_emulator(dev_id, serial)
                        raise RuntimeError(f"emulator {name} did not finish booting in "
                                           f"{self.boot_timeout}s; see {log_path}")
                    try:
                        if self.adb(serial, "shell", EMULATOR_READY_CHECK,
                                    timeout=20).strip() == "READY":
                            break
                    except Exception:
                        pass  # not on adb yet
                    time.sleep(2)
                self._avd_serials[serial] = name
                with self._lock:
                    self._ours.add(dev_id)
                    self._last_used[dev_id] = time.monotonic()
                self.log(f"emulator {name} booted as {serial}")
                return serial
            finally:
                self._booting.discard(dev_id)

    # ── shutdown ──

    def shutdown(self, dev_id):
        """Shut a virtual device down (whoever booted it). Returns False when it
        isn't a simulator or AVD here."""
        if dev_id.startswith(AVD_PREFIX):
            name = dev_id[len(AVD_PREFIX):]
            if name not in {a["name"] for a in list_avds(self.avd_home)}:
                return False
            with self._boot_lock(dev_id):
                serial = self.running_emulators().get(name)
                self.on_shutdown(dev_id)
                if serial:
                    self.on_shutdown(serial)
                    self._kill_emulator(dev_id, serial)
        elif self.is_simulator(dev_id):
            with self._boot_lock(dev_id):
                self.on_shutdown(dev_id)
                self._stop_wda(dev_id)
                sim = self.simulator(dev_id)
                if sim and sim["state"] != "shutdown":
                    self._run(self.simctl + ["shutdown", dev_id], 120)
                self.simulators(fresh=True)
        else:
            return False
        with self._lock:
            self._ours.discard(dev_id)
            self._last_used.pop(dev_id, None)
        self.log(f"shut down {dev_id}")
        return True

    def _stop_wda(self, udid):
        """End the WebDriverAgent xcodebuild run on this simulator.

        The XCUITest driver keeps WDA running after its session is deleted, and
        a running `xcodebuild -destination id=<udid>` boots the simulator again
        right after `simctl shutdown`.
        """
        if not re.fullmatch(r"[0-9A-Fa-f-]{8,64}", udid):
            return
        try:
            subprocess.run(["pkill", "-f", f"xcodebuild.*-destination id={udid}"],
                           capture_output=True, timeout=10)
        except Exception as e:
            self.log(f"stopping WDA on {udid} failed: {e}")

    def _kill_emulator(self, dev_id, serial):
        try:
            self.adb(serial, "emu", "kill", timeout=20)
        except Exception as e:
            self.log(f"adb emu kill {serial} failed: {e}")
        proc = self._procs.pop(dev_id, None)
        if proc is not None:
            try:
                proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        self._avd_serials.pop(serial, None)

    # ── idle tracking ──

    def touch(self, dev_id):
        with self._lock:
            self._last_used[dev_id] = time.monotonic()

    def hold(self, dev_id):
        """Keep the device awake while a stream or recording uses it."""
        with self._lock:
            self._busy[dev_id] = self._busy.get(dev_id, 0) + 1
            self._last_used[dev_id] = time.monotonic()

    def release(self, dev_id):
        with self._lock:
            n = self._busy.get(dev_id, 0) - 1
            if n > 0:
                self._busy[dev_id] = n
            else:
                self._busy.pop(dev_id, None)
            self._last_used[dev_id] = time.monotonic()

    def idle_devices(self, now=None):
        """Ids this controller booted that nothing has used for idle_secs."""
        if self.idle_secs <= 0:
            return []
        now = time.monotonic() if now is None else now
        with self._lock:
            return [d for d in self._ours
                    if not self._busy.get(d) and d not in self._booting
                    and now - self._last_used.get(d, now) >= self.idle_secs]

    def reap_idle(self):
        for dev_id in self.idle_devices():
            self.log(f"{dev_id} idle for {self.idle_secs}s, shutting it down")
            try:
                self.shutdown(dev_id)
            except Exception as e:
                self.log(f"idle shutdown of {dev_id} failed: {e}")

    def shutdown_ours(self):
        """On controller exit: stop the devices it booted."""
        for dev_id in list(self._ours):
            try:
                self.shutdown(dev_id)
            except Exception as e:
                self.log(f"shutdown of {dev_id} failed: {e}")
