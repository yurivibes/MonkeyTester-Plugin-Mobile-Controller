#!/usr/bin/env python3
"""Stand-in for aapt2 `dump packagename` / `dump badging`.

A test .apk is a zip whose AndroidManifest.xml holds `pkg:<package name>`
(and optionally `label.txt`); anything else fails like a real aapt2 does on a
file it can't parse.
"""
import sys
import zipfile


def main():
    if len(sys.argv) != 4 or sys.argv[1] != "dump" or sys.argv[2] not in ("packagename", "badging"):
        print("usage: fake_aapt2.py dump packagename|badging <apk>", file=sys.stderr)
        return 2
    try:
        with zipfile.ZipFile(sys.argv[3]) as zf:
            manifest = zf.read("AndroidManifest.xml").decode()
            label = zf.read("label.txt").decode() if "label.txt" in zf.namelist() else None
    except (OSError, KeyError, zipfile.BadZipFile):
        print(f"{sys.argv[3]}: error: failed opening zip: I/O error.", file=sys.stderr)
        return 1
    if not manifest.startswith("pkg:"):
        print("W ziparchive: noise on stderr", file=sys.stderr)
        print(f"{sys.argv[3]}: error: failed to parse binary XML.", file=sys.stderr)
        return 1
    package = manifest[4:]
    if sys.argv[2] == "packagename":
        print(package)
    else:
        print(f"package: name='{package}' versionCode='1' versionName='1.0'")
        if label is not None:
            print(f"application-label:'{label}'")
            print(f"application-label-de:'{label} DE'")
            print(f"application: label='{label}' icon='res/icon.png'")
    return 0


if __name__ == "__main__":
    sys.exit(main())
