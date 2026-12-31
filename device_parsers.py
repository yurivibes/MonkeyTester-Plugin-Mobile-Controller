"""Parsers for what the device tools print, and screen geometry.

Pure functions, no subprocesses: `devicectl list devices` tables, PNG
headers, XCUITest page sources and `uiautomator dump` XML (DOCTYPE/ENTITY
refused), `adb mdns services`, `wm density`, `cmd package resolve-activity`,
and the edge-swipe-back points. device_controller re-exports every name here.
"""
import re
import xml.etree.ElementTree as ET  # nosec B405 - parse_device_xml refuses DOCTYPE/ENTITY

from validation import LAUNCH_COMPONENT, SWIPE_BACK_END_FRACTION, SWIPE_BACK_START_PX


def parse_device_xml(xml_text):
    """Parse XML from Appium or uiautomator. A DOCTYPE/ENTITY is refused, so
    entity-expansion tricks from a hostile app under test can't apply; neither
    tool ever emits one."""
    head = xml_text if isinstance(xml_text, str) else bytes(xml_text).decode("utf-8", "replace")
    if "<!DOCTYPE" in head or "<!ENTITY" in head:
        raise RuntimeError("device XML contains a DOCTYPE/ENTITY; refused")
    return ET.fromstring(xml_text)  # nosec B314 - DOCTYPE/ENTITY rejected above


# ── iOS (devicectl, WebDriverAgent) ──

def parse_devicectl_devices(output):
    """UDIDs of usable iPhones in `devicectl list devices` output.

    A row reads `Name  Host  00008030-... (UDID)  available (paired)  Model  physical`.
    The state can be `available` or `connected`; only `unavailable` means unusable.
    Booted simulators are listed too, ending in `simulated`; they are skipped
    here and listed as simulators (virtual_devices.py).
    """
    udids = []
    for line in (output or "").splitlines():
        parts = line.split()
        if "(UDID)" not in parts or parts[-1] == "simulated":
            continue
        idx = parts.index("(UDID)")
        state = parts[idx + 1].lower() if idx + 1 < len(parts) else ""
        if idx > 0 and state in ("available", "connected") and parts[idx - 1] not in udids:
            udids.append(parts[idx - 1])
    return udids


def parse_devicectl_names(output):
    """udid -> {"name", "model"} from the `devicectl list devices` table.

    The columns are aligned under the header, so the header's column starts
    cut each row: the name (it may contain spaces) ends where `Hostname`
    starts, the model sits between `Model` and `Reality`.
    """
    lines = (output or "").splitlines()
    header = next((ln for ln in lines if "Identifier" in ln and "Model" in ln), None)
    if header is None:
        return {}
    host_at, model_at = header.find("Hostname"), header.find("Model")
    reality_at = header.find("Reality")
    info = {}
    for line in lines:
        parts = line.split()
        if "(UDID)" not in parts:
            continue
        udid = parts[parts.index("(UDID)") - 1]
        name = line[:host_at].strip() if host_at > 0 else ""
        model = (line[model_at:reality_at] if reality_at > model_at else line[model_at:]).strip()
        info[udid] = {"name": name or None, "model": model or None}
    return info


def png_size(data):
    """(width, height) from a PNG's IHDR chunk."""
    if data[:8] != b"\x89PNG\r\n\x1a\n" or len(data) < 24:
        raise RuntimeError("device returned a screenshot that is not a PNG")
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


def parse_xcuitest_elements(xml_text, scale):
    """Visible, named elements in an XCUITest page source, in device pixels.

    `name` is the accessibility identifier when one is set (a Compose testTag
    on iOS). The source gives points; multiplying by scale gives pixels.
    """
    root = parse_device_xml(xml_text)
    elements = []
    for node in root.iter():
        name = (node.get("name") or "").strip()
        if not name or node.get("visible") != "true":
            continue
        try:
            x, y, w, h = (float(node.get(k) or "") for k in ("x", "y", "width", "height"))
        except ValueError:
            continue
        el = {"id": name, "x": int(round(x * scale)), "y": int(round(y * scale)),
              "w": int(round(w * scale)), "h": int(round(h * scale))}
        if node.get("label"):
            el["label"] = node.get("label")
        elements.append(el)
    return elements


# ── Android (adb) ──

def parse_adb_mdns_connect_services(output):
    """Connectable wireless services in `adb mdns services` output, as
    [{"serial": <mDNS adb serial>, "target": "IP:PORT"}], without duplicates."""
    services = []
    seen = set()
    for line in (output or "").splitlines():
        parts = line.split()
        if len(parts) < 3 or not parts[1].startswith("_adb-tls-connect._tcp"):
            continue
        name, service, target = parts[0], parts[1].rstrip("."), parts[2]
        if target not in seen:
            seen.add(target)
            services.append({"serial": f"{name}.{service}", "target": target})
    return services


def parse_adb_mdns_connect_targets(output):
    return [s["target"] for s in parse_adb_mdns_connect_services(output)]


def parse_wm_density(output):
    """dpi from `wm density` output; an `Override density` line wins."""
    found = dict(re.findall(r"(Physical|Override) density:\s*(\d+)", output or ""))
    dpi = found.get("Override") or found.get("Physical")
    if not dpi:
        raise RuntimeError(f"could not parse screen density from: {(output or '')[:100]}")
    return int(dpi)


_BOUNDS = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


def parse_uiautomator_elements(xml_text):
    """Elements with a resource-id in a `uiautomator dump`, in device pixels.

    The id drops any `<pkg>:id/` prefix, so a Compose testTag exposed with
    testTagsAsResourceId reads the same as on iOS. The dump holds only nodes
    shown on screen; nodes with no area are dropped too.
    """
    root = parse_device_xml(xml_text)
    elements = []
    for node in root.iter("node"):
        rid = (node.get("resource-id") or "").strip()
        m = _BOUNDS.fullmatch(node.get("bounds") or "")
        if not rid or not m:
            continue
        x1, y1, x2, y2 = (int(v) for v in m.groups())
        if x2 <= x1 or y2 <= y1:
            continue
        el = {"id": rid.split(":id/", 1)[-1], "x": x1, "y": y1, "w": x2 - x1, "h": y2 - y1}
        label = node.get("text") or node.get("content-desc")
        if label:
            el["label"] = label
        elements.append(el)
    return elements


def parse_launch_component(resolve_activity_output, package_name):
    """Pick pkg/activity from `cmd package resolve-activity --brief` output.

    Falls back to pkg/.MainActivity. Asking the device matters because an app's
    activity class need not live under its applicationId.
    """
    prefix = f"{package_name}/"
    for line in reversed((resolve_activity_output or "").splitlines()):
        line = line.strip()
        # The line goes back into a device shell command: only a plain
        # pkg/activity name is used, anything else falls back.
        if line.startswith(prefix) and LAUNCH_COMPONENT.fullmatch(line):
            return line
    return f"{package_name}/.MainActivity"


def swipe_back_points(width, height):
    """(x1, y1, x2, y2) of the edge swipe back on a width x height screen."""
    y = height // 2
    return SWIPE_BACK_START_PX, y, int(width * SWIPE_BACK_END_FRACTION), y
