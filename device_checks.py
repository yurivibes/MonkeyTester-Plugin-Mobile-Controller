"""Device checks: is a listed device locked, or failing?

`GET /devices` adds `check: {status: ok|locked|error, reason}` to each usable
device (API.md, "Device checks"). The probes are cheap: `devicectl device
info lockState` for an iPhone and the keyguard lines of adb `dumpsys window`
for Android. `DeviceChecks` runs them in the background, one per device at a
time, and caches the result, so a listing never waits for one.

device_controller binds the probes to its own devicectl/adb and re-exports
every name here.
"""
import json
import os
import re
import subprocess
import tempfile
import threading
import time

import virtual_devices

DEVICE_CHECK_TTL_SECS = 10.0  # how long a lock/error check result is reused
DEVICE_CHECK_TIMEOUT_SECS = 8  # longest one devicectl/adb check may run
DEVICE_CHECK_REASON_MAX = 200


def _check_reason(text):
    """One line of at most DEVICE_CHECK_REASON_MAX characters."""
    text = " ".join(str(text or "").split())
    return text[:DEVICE_CHECK_REASON_MAX]


def check_ok():
    return {"status": "ok", "reason": ""}


def check_error(reason):
    return {"status": "error", "reason": _check_reason(reason) or "check failed"}


def ios_lock_check(udid, devicectl, timeout=None):
    """`check` of an iPhone from `devicectl device info lockState`.

    `devicectl(*args, timeout=, quiet=)` runs the tool and returns
    (returncode, stdout, stderr), like device_controller.devicectl.
    """
    timeout = DEVICE_CHECK_TIMEOUT_SECS if timeout is None else timeout
    with tempfile.TemporaryDirectory(prefix="mt-lockstate-") as tmp:
        path = os.path.join(tmp, "lockstate.json")
        rc, out, err = devicectl("device", "info", "lockState", "--device", udid,
                                 "--json-output", path, timeout=timeout, quiet=True)
        if rc != 0:
            return check_error(err or out or f"devicectl exited with {rc}")
        try:
            with open(path) as f:
                passcode = json.load(f)["result"]["passcodeRequired"]
        except (OSError, ValueError, KeyError, TypeError) as e:
            return check_error(f"devicectl lockState output unreadable: {e}")
    if passcode is True:
        return {"status": "locked", "reason": "passcode lock"}
    return check_ok()


ANDROID_LOCK_SHELL = "dumpsys window | grep -E 'mIsShowing=|mDreamingLockscreen='"
_ANDROID_LOCKED = re.compile(r"\b(mIsShowing|mDreamingLockscreen)=true\b")


def android_lock_check(serial, adb_bin, timeout=None):
    """`check` of an Android phone or emulator from the keyguard lines of
    `dumpsys window`, read with the adb at `adb_bin`."""
    timeout = DEVICE_CHECK_TIMEOUT_SECS if timeout is None else timeout
    try:
        result = subprocess.run([adb_bin, "-s", serial, "shell", ANDROID_LOCK_SHELL],
                                capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return check_error(f"adb: not found at {adb_bin}")
    except subprocess.TimeoutExpired:
        return check_error(f"adb: timed out after {timeout}s")
    except Exception as e:
        return check_error(f"adb: {e}")
    err = (result.stderr or "").strip()
    if result.returncode != 0 and err:
        # e.g. "adb: device offline", "error: device 'X' not found"
        err = re.sub(r"^(adb: )?(error: )?", "", err)
        return check_error(f"adb: {err}")
    if _ANDROID_LOCKED.search(result.stdout or ""):
        return {"status": "locked", "reason": "lock screen showing"}
    return check_ok()  # grep found no keyguard line (exit 1, no stderr): nothing locks it


class DeviceChecks:
    """Cached per-device checks that never block the caller.

    `get` answers the last result (None before the first one) and, when that
    is older than `ttl` or missing, starts one background probe for the
    device (never two at once for the same device).
    """

    def __init__(self, ttl=None, probes=None):
        self.ttl = ttl
        # kind ("ios", "android") -> probe(target) returning a check.
        self.probes = probes or {}
        self._lock = threading.Lock()
        self._results = {}  # (dev_id, kind, target) -> (monotonic time, check)
        self._running = set()

    def get(self, dev_id, kind, target):
        key = (dev_id, kind, target)
        ttl = DEVICE_CHECK_TTL_SECS if self.ttl is None else self.ttl
        with self._lock:
            at, check = self._results.get(key, (None, None))
            stale = at is None or time.monotonic() - at >= ttl
            if stale and key not in self._running:
                self._running.add(key)
                threading.Thread(target=self._probe, args=(key,), daemon=True,
                                 name=f"check-{dev_id}").start()
        return dict(check) if check else None

    def _probe(self, key):
        _dev_id, kind, target = key
        try:
            check = self.probes[kind](target)
        except Exception as e:
            check = check_error(str(e))
        with self._lock:
            self._results[key] = (time.monotonic(), check)
            self._running.discard(key)

    def forget_others(self, keep):
        """Drop results of devices no longer listed."""
        with self._lock:
            for key in [k for k in self._results if k[0] not in keep]:
                del self._results[key]


def add_checks(devices, running, checks):
    """Adds `check` to every available/booted entry that has a result.

    `running` maps AVD names to their emulator serial. Booted simulators are
    always ok; shutdown/booting entries get no check.
    """
    running = running or {}
    for d in devices:
        if d.get("state") not in ("available", "booted"):
            continue
        if d["kind"] == "simulator":
            check = check_ok()
        elif d["platform"] == "ios":
            check = checks.get(d["id"], "ios", d["id"])
        elif d["id"].startswith(virtual_devices.AVD_PREFIX):
            serial = running.get(d["id"][len(virtual_devices.AVD_PREFIX):])
            check = checks.get(d["id"], "android", serial) if serial else None
        else:
            check = checks.get(d["id"], "android", d["id"])
        if check is not None:
            d["check"] = check
    checks.forget_others({d["id"] for d in devices})
    return devices
