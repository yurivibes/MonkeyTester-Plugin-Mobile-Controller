"""Request validation and the rules every id and action must pass.

Pure functions with no device or network access: the id/bundle-id patterns
that keep input out of argv and device shells, the bind/token and APPIUM_URL
startup checks, path containment, and `validate_action` with the per-action
parameter rules. `ApiError` is the one failure type routes raise; see
"Errors" in API.md. device_controller re-exports every name here.
"""
import ipaddress
import os
import re
from urllib.parse import urlsplit

# Device ids go into argv (`adb -s <id>`, `devicectl --device <id>`). They
# start with a letter or digit, so they can never be read as an option. `_` is
# kept because adb's mDNS serials contain it (`adb-X._adb-tls-connect._tcp`).
DEVICE_ID = r"([0-9A-Za-z][0-9A-Za-z:._-]{3,127})"
DEVICE_ID_RE = re.compile(DEVICE_ID)
# iOS bundle ids (letters, digits, `.`, `-`) and Android package names
# (letters, digits, `.`, `_`). adb joins its arguments into a device shell
# command line, so nothing else may get through.
BUNDLE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}")
RECORDING_TOKEN = re.compile(r"[0-9a-f]{12}")
# `pkg/activity` as printed by `cmd package resolve-activity --brief`.
LAUNCH_COMPONENT = re.compile(r"[A-Za-z0-9._]+/[A-Za-z0-9._$]+")
UDID_SHAPE = re.compile(r"[0-9A-Fa-f]{8,}(-[0-9A-Fa-f]+)*")
LOOPBACK_NAMES = ("localhost",)


class ApiError(Exception):
    """A failure with a stable machine-readable code. See "Errors" in API.md."""

    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


# ── Startup checks ──

def is_loopback(host):
    """True for 127.0.0.0/8, ::1 and `localhost`; False for anything else,
    including 0.0.0.0, :: and names that only might resolve to loopback."""
    host = (host or "").strip().strip("[]").lower()
    if host in LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_bind_token(bind, token):
    """None when this bind/token pair may start, else the reason it may not.

    Listening beyond loopback without a token would hand every phone (install,
    tap, screenshots) to anyone on the network, so that is refused.
    """
    if token.upper().startswith("REPLACE"):
        return ("refusing to start: CONTROLLER_TOKEN is still the plist placeholder. "
                "Generate a real one: python3 -c 'import secrets; "
                "print(secrets.token_urlsafe(32))'")
    if token or is_loopback(bind):
        return None
    return (
        f"refusing to start: CONTROLLER_BIND={bind or '(empty)'} listens beyond this "
        "Mac, and CONTROLLER_TOKEN is not set.\n"
        "  Generate a token:  python3 -c 'import secrets; print(secrets.token_urlsafe(32))'\n"
        "  Then set CONTROLLER_TOKEN=<token> in the environment (for launchd: the "
        "EnvironmentVariables dict of the plist) and enter the same token in the "
        "MonkeyTester viewer's Settings.\n"
        "  Or bind to loopback only: CONTROLLER_BIND=127.0.0.1 (token optional there).\n"
        "  See SECURITY.md.")


def check_appium_url(url):
    """None when APPIUM_URL is usable, else why not. Only http(s) is opened,
    so urlopen can never be pointed at file:// or a custom scheme."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return f"refusing to start: APPIUM_URL must be an http(s) URL, got {url!r}"
    return None


def safe_path_under(root, path):
    """`path` resolved, if it stays under `root` (also resolved); else None.

    Symlinks are followed before comparing, so a link out of root is refused.
    """
    if not path or "\x00" in str(path):
        return None
    root_real = os.path.realpath(root)
    real = os.path.realpath(path)
    try:
        if os.path.commonpath([root_real, real]) != root_real:
            return None
    except ValueError:  # different drives / mix of absolute and relative
        return None
    return real


# ── Ids and parameters ──

def validate_device_id(dev):
    if not isinstance(dev, str) or not DEVICE_ID_RE.fullmatch(dev):
        raise ApiError(400, "invalid_request", "invalid device id")
    return dev


def validate_recording_token(token):
    if not isinstance(token, str) or not RECORDING_TOKEN.fullmatch(token):
        raise ApiError(400, "invalid_request", "invalid recording token")
    return token


def optional_int(body, name, default=None, low=None, high=None):
    """An integer body field, or 400. Missing/null gives the default."""
    value = body.get(name)
    if value is None:
        return default
    if isinstance(value, bool):
        raise ApiError(400, "invalid_request", f"{name} must be an integer")
    try:
        value = int(value)
    except (TypeError, ValueError, OverflowError):  # OverflowError: JSON Infinity
        raise ApiError(400, "invalid_request", f"{name} must be an integer") from None
    if (low is not None and value < low) or (high is not None and value > high):
        raise ApiError(400, "invalid_request", f"{name} must be between {low} and {high}")
    return value


# ── Actions ──

# Required parameters of each action; API.md lists the optional ones.
ACTION_PARAMS = {
    "tap": ("x", "y"),
    "swipe": ("x1", "y1", "x2", "y2"),
    "text": ("text",),
    "delete": (),
    "dismiss-keyboard": (),
    "keyevent": ("code",),
    "launch": ("bundle_id",),
    "terminate": ("bundle_id",),
    "clear-data": ("bundle_id",),
    "unlock": (),
    "long-press": ("x", "y"),
    # Mobile system actions (the runner's `MOBILE:` steps and the Devices page
    # buttons). The controller owns how each platform does them.
    "home": (),
    "back": (),
    "recents": (),
    "swipe-back": (),
}
# Android only: an iPhone has no back button, and WDA can't double-press Home
# fast enough to open the App Switcher (each press blocks ~0.5 s).
ANDROID_ONLY_ACTIONS = ("back", "recents")
ANDROID_KEYCODES = {"home": "3", "back": "4", "recents": "187"}
# Edge swipe back: from SWIPE_BACK_START_PX at mid-height to
# SWIPE_BACK_END_FRACTION of the width, in SWIPE_BACK_MS. Android gesture
# navigation and iOS navigation stacks treat it as Back.
SWIPE_BACK_START_PX = 2
SWIPE_BACK_END_FRACTION = 0.7
SWIPE_BACK_MS = 300
LONG_PRESS_DEFAULT_MS = 800
LONG_PRESS_MS_RANGE = (50, 10000)  # the same range swipe is clamped to on Android
# tap `count` (multi-tap gestures such as a triple tap) and iOS `interval_ms`,
# the pause between one tap's release and the next touch.
TAP_COUNT_RANGE = (1, 10)
TAP_INTERVAL_DEFAULT_MS = 100
TAP_INTERVAL_MS_RANGE = (0, 1000)
TAP_HOLD_MS = 50
# Each Android backspace is one `adb shell` call: an unbounded count would hold
# a request thread (and the device) for as long as the client liked.
DELETE_COUNT_MAX = 1000
_INTEGER_PARAMS = ("x", "y", "x1", "y1", "x2", "y2", "code", "count", "duration_ms")


def validate_action(action, params):
    """Reject a malformed action with a 400 before anything reaches a device."""
    if action not in ACTION_PARAMS:
        raise ApiError(400, "unknown_action", f"unknown action: {action!r}")
    missing = [name for name in ACTION_PARAMS[action] if name not in params]
    if missing:
        raise ApiError(400, "invalid_request",
                       f"{action} needs {', '.join(missing)}")
    for name in _INTEGER_PARAMS:
        if name in params:
            try:
                int(params[name])
            except (TypeError, ValueError, OverflowError):  # OverflowError: JSON Infinity
                raise ApiError(400, "invalid_request",
                               f"{name} must be an integer") from None
    if action == "text" and not isinstance(params["text"], str):
        raise ApiError(400, "invalid_request", "text must be a string")
    if "bundle_id" in params:
        validate_bundle_id(params["bundle_id"])
    if action == "long-press":
        low, high = LONG_PRESS_MS_RANGE
        optional_int(params, "duration_ms", LONG_PRESS_DEFAULT_MS, low, high)
    if action == "tap":
        tap_count(params)
        tap_interval_ms(params)
    if action == "delete":
        delete_count(params)


def delete_count(params):
    """Backspaces to send: at most DELETE_COUNT_MAX; 0 or less still means one."""
    count = optional_int(params, "count", 1)
    if count > DELETE_COUNT_MAX:
        raise ApiError(400, "invalid_request", f"count must be at most {DELETE_COUNT_MAX}")
    return max(1, count)


def tap_count(params):
    low, high = TAP_COUNT_RANGE
    return optional_int(params, "count", 1, low, high)


def tap_interval_ms(params):
    low, high = TAP_INTERVAL_MS_RANGE
    return optional_int(params, "interval_ms", TAP_INTERVAL_DEFAULT_MS, low, high)


def long_press_ms(params):
    low, high = LONG_PRESS_MS_RANGE
    return optional_int(params, "duration_ms", LONG_PRESS_DEFAULT_MS, low, high)


def validate_bundle_id(bundle_id):
    """adb joins its arguments into a device shell command, so only let real ids through."""
    if not isinstance(bundle_id, str) or not BUNDLE_ID.fullmatch(bundle_id):
        raise ApiError(400, "invalid_request", "invalid bundle_id")
