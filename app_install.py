"""App uploads: unpacking, finding the bundle, and reading the app's id and name.

Used by POST /devices/<id>/apps. Archive members are checked before anything
is unpacked (no `..`, absolute paths or zip bombs); the app id and name come
from the .app's Info.plist (iOS) or aapt2 (Android) and are null, never an
error, when unreadable (AGENTS.md, "App install contract").

Settings (upload cap, ANDROID_HOME, AAPT2_BIN, the app directory) are passed
in; device_controller binds them and re-exports every name here.
"""
import os
import plistlib
import re
import shutil
import subprocess
import zipfile
from pathlib import Path

from logutil import log
from validation import BUNDLE_ID, ApiError

AAPT2_TIMEOUT_SECS = 60


# ── Archives ──

def check_archive_members(archive, max_unpacked):
    """Refuse a zip whose member names escape the extraction dir (absolute,
    `..`, NUL, drive letters) or that unpacks to more than max_unpacked bytes.
    Checked before ditto runs, since ditto doesn't promise either."""
    try:
        with zipfile.ZipFile(archive) as zf:
            infos = zf.infolist()
    except zipfile.BadZipFile:
        raise ApiError(400, "invalid_app", "upload is not a valid zip archive") from None
    total = 0
    for info in infos:
        name = info.filename.replace("\\", "/")
        parts = name.split("/")
        if name.startswith("/") or "\x00" in name or ".." in parts \
                or (len(parts[0]) >= 2 and parts[0][1] == ":"):
            raise ApiError(400, "invalid_app", f"unsafe path in archive: {info.filename[:100]!r}")
        total += info.file_size
        if total > max_unpacked:
            raise ApiError(413, "body_too_large",
                           f"archive unpacks to more than {max_unpacked} bytes")
    return infos


def extract_app_archive(archive, dest, max_unpacked):
    """Unpack an app archive into dest. ditto keeps the symlinks and exec bits
    the code signature covers; zipfile (which loses them) is only for non-Macs.
    Refused first (check_archive_members) if it would unpack past max_unpacked."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    check_archive_members(archive, max_unpacked)
    ditto = "/usr/bin/ditto"
    if os.path.exists(ditto):
        result = subprocess.run([ditto, "-x", "-k", str(archive), str(dest)],
                                capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or "ditto failed")
        return
    with zipfile.ZipFile(archive) as zf:
        zf.extractall(dest)


def find_app_bundle(root):
    """Return the shallowest *.app directory under root, or None."""
    level = [Path(root)]
    while level:
        dirs = sorted(c for parent in level for c in parent.iterdir()
                      if c.is_dir() and not c.is_symlink())
        apps = [d for d in dirs if d.suffix == ".app"]
        if apps:
            return apps[0]
        level = dirs
    return None


# ── Install failures ──

_INSTALL_HINTS = (
    (("provision", "0xe8008012", "not included"),
     "the signing profile may not include this device; register its UDID with "
     "the team and rebuild the IPA."),
    (("signature", "not signed", "0xe8008015", "0xe8008016", "0xe8008018", "0xe8008019", "0xe800801c"),
     "the app may not be validly signed for this device; a simulator or unsigned "
     "build cannot be installed."),
    (("developer mode",), "enable Developer Mode on the iPhone."),
    (("passcode", "device is locked"), "unlock the iPhone."),
    (("not paired", "pairing", "trust"), "trust this Mac on the iPhone."),
)


def describe_install_failure(out, err):
    """Short devicectl failure text, with a next step when the cause is known."""
    detail = "\n".join(part.strip() for part in (err or "", out or "") if part and part.strip())
    lowered = detail.lower()
    for needles, hint in _INSTALL_HINTS:
        if any(needle in lowered for needle in needles):
            return f"install failed: {hint} devicectl said: {detail[:400]}"
    return f"install failed: {detail[:400]}"


# ── App id and name ──

APP_NAME_MAX = 200


def checked_app_id(value):
    """The app id if it passes the same rule as validate_bundle_id, else None."""
    if isinstance(value, str) and BUNDLE_ID.fullmatch(value):
        return value
    return None


def checked_app_name(value):
    """A display name: a non-empty string without control characters, else None."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > APP_NAME_MAX or any(ord(c) < 32 or ord(c) == 127 for c in value):
        return None
    return value


def ios_app_info(app_dir):
    """{app_id, app_name} from a .app's Info.plist; None for anything unreadable.
    Never raises: a bad plist must not fail the install."""
    try:
        with open(Path(app_dir) / "Info.plist", "rb") as f:
            plist = plistlib.load(f)
        if not isinstance(plist, dict):
            raise ValueError("Info.plist is not a dictionary")
    except Exception as e:
        log(f"[install] could not read Info.plist of {Path(app_dir).name}: {e}")
        return {"app_id": None, "app_name": None}
    app_id = checked_app_id(plist.get("CFBundleIdentifier"))
    if app_id is None:
        log(f"[install] {Path(app_dir).name}: no valid CFBundleIdentifier in Info.plist")
    name = checked_app_name(plist.get("CFBundleDisplayName")) or \
        checked_app_name(plist.get("CFBundleName"))
    return {"app_id": app_id, "app_name": name}


def _version_key(name):
    """(35, 0, 0) for "35.0.0"; a dir without a leading number sorts first."""
    m = re.match(r"\d+(?:\.\d+)*", name)
    return tuple(int(p) for p in m.group().split(".")) if m else ()


def find_aapt2(android_home, override=""):
    """`override` (AAPT2_BIN) if set, else the highest-versioned
    <android_home>/build-tools/*/aapt2 (by version tuple, so 100.0.0 beats
    99.0.0). None when there is none."""
    if override:
        return override
    tools = Path(android_home) / "build-tools"
    try:
        dirs = [d for d in tools.iterdir() if d.is_dir()]
    except OSError:
        return None
    for d in sorted(dirs, key=lambda d: (_version_key(d.name), d.name), reverse=True):
        candidate = d / "aapt2"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _aapt2_dump(aapt2, what, apk_path):
    r = subprocess.run([aapt2, "dump", what, str(apk_path)], capture_output=True,
                       text=True, errors="replace", timeout=AAPT2_TIMEOUT_SECS)
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).strip().splitlines()
        raise RuntimeError(f"aapt2 dump {what} exited {r.returncode}"
                           + (f": {detail[-1][:200]}" if detail else ""))
    return r.stdout


def parse_aapt2_packagename(stdout):
    """The first non-empty stdout line of `aapt2 dump packagename`."""
    for line in (stdout or "").splitlines():
        if line.strip():
            return line.strip()
    return None


def parse_aapt2_label(stdout):
    """X from the `application-label:'X'` line of `aapt2 dump badging` (the
    default label, not the per-locale application-label-xx lines)."""
    for line in (stdout or "").splitlines():
        if line.startswith("application-label:'") and line.rstrip().endswith("'"):
            return line.rstrip()[len("application-label:'"):-1]
    return None


def apk_app_info(apk_path, aapt2):
    """{app_id, app_name} of an .apk via the aapt2 at `aapt2` (None: no aapt2);
    None values when aapt2 is missing or fails. Never raises: this must not
    fail an install that already worked."""
    if not aapt2:
        log("[install] aapt2 not found (set AAPT2_BIN or install Android build-tools); "
            "app_id is null")
        return {"app_id": None, "app_name": None}
    try:
        raw = parse_aapt2_packagename(_aapt2_dump(aapt2, "packagename", apk_path))
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        log(f"[install] aapt2 could not read the package name: {e}")
        return {"app_id": None, "app_name": None}
    app_id = checked_app_id(raw)
    if app_id is None:
        log(f"[install] aapt2 returned an invalid package name: {raw!r:.100}")
        return {"app_id": None, "app_name": None}
    try:
        name = checked_app_name(parse_aapt2_label(_aapt2_dump(aapt2, "badging", apk_path)))
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        log(f"[install] aapt2 could not read the app label: {e}")
        name = None
    return {"app_id": app_id, "app_name": name}


def app_platforms(app_dir):
    """CFBundleSupportedPlatforms of a .app (e.g. ["iPhoneSimulator"]), [] if unreadable."""
    try:
        with open(Path(app_dir) / "Info.plist", "rb") as f:
            value = plistlib.load(f).get("CFBundleSupportedPlatforms") or []
    except Exception:
        return []
    return [str(v) for v in value] if isinstance(value, list) else []


def clean_app_dir(app_dir):
    """Remove uploads left by a previous run (e.g. killed mid-install) from
    app_dir. Called at startup, before any request can be using it."""
    app_dir = Path(app_dir)
    if not app_dir.is_dir():
        return []
    removed = []
    for child in app_dir.iterdir():
        if not child.name.startswith(("install_", "upload_")):
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)
        removed.append(child.name)
    return removed
