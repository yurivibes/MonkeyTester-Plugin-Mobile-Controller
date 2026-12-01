"""app_id / app_name returned by POST /devices/<id>/apps: Info.plist (iOS) and
aapt2 (Android). None of these may ever fail an install."""
import io
import os
import plistlib
import stat
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import device_controller as controller

FAKE_AAPT2 = str(ROOT / "tests" / "fake_aapt2.py")

# Real `aapt2 dump badging` (build-tools 36.0.0) output, trimmed.
REAL_BADGING = """package: name='com.blackjackfruit.timeappdemo' versionCode='1' versionName='1.0'
minSdkVersion:'24'
application-label:'TimeAppDemo'
application-label-af:'TimeAppDemo'
application-label-zu:'TimeAppDemo'
application: label='TimeAppDemo' icon='res/mipmap-anydpi-v26/ic_launcher.xml'
"""


def write_apk(path, manifest, label=None):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("AndroidManifest.xml", manifest)
        if label is not None:
            zf.writestr("label.txt", label)
    return str(path)


class IosAppInfoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = Path(self.tmp.name) / "My.app"
        self.app.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def plist(self, data):
        (self.app / "Info.plist").write_bytes(plistlib.dumps(data))
        return controller.ios_app_info(self.app)

    def test_display_name_is_preferred(self):
        info = self.plist({"CFBundleIdentifier": "com.x.my", "CFBundleDisplayName": "My App",
                           "CFBundleName": "MyApp"})
        self.assertEqual(info, {"app_id": "com.x.my", "app_name": "My App"})

    def test_bundle_name_is_the_fallback(self):
        info = self.plist({"CFBundleIdentifier": "com.x.my", "CFBundleName": "MyApp"})
        self.assertEqual(info, {"app_id": "com.x.my", "app_name": "MyApp"})

    def test_binary_plist_is_read(self):
        (self.app / "Info.plist").write_bytes(plistlib.dumps(
            {"CFBundleIdentifier": "com.x.bin"}, fmt=plistlib.FMT_BINARY))
        self.assertEqual(controller.ios_app_info(self.app), {"app_id": "com.x.bin", "app_name": None})

    def test_values_that_are_not_strings_are_null(self):
        info = self.plist({"CFBundleIdentifier": 42, "CFBundleDisplayName": ["x"], "CFBundleName": ""})
        self.assertEqual(info, {"app_id": None, "app_name": None})

    def test_an_id_failing_the_bundle_id_rule_is_null(self):
        info = self.plist({"CFBundleIdentifier": "com.x;reboot", "CFBundleName": "X"})
        self.assertEqual(info, {"app_id": None, "app_name": "X"})

    def test_unreadable_or_missing_plist_is_null(self):
        self.assertEqual(controller.ios_app_info(self.app), {"app_id": None, "app_name": None})
        (self.app / "Info.plist").write_bytes(b"not a plist")
        self.assertEqual(controller.ios_app_info(self.app), {"app_id": None, "app_name": None})
        (self.app / "Info.plist").write_bytes(plistlib.dumps(["a", "list"]))
        self.assertEqual(controller.ios_app_info(self.app), {"app_id": None, "app_name": None})


class FindAapt2Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def tool(self, version, executable=True):
        d = self.home / "build-tools" / version
        d.mkdir(parents=True)
        f = d / "aapt2"
        f.write_text("#!/bin/sh\n")
        f.chmod(0o755 if executable else 0o644)
        return str(f)

    def test_highest_version_by_tuple_not_by_string(self):
        self.tool("9.0.0")
        self.tool("35.0.0")
        best = self.tool("100.0.0")
        self.tool("36.0.0")
        self.assertEqual(controller.find_aapt2(self.home, override=""), best)

    def test_dir_without_an_executable_aapt2_is_skipped(self):
        best = self.tool("35.0.0")
        (self.home / "build-tools" / "37.0.0").mkdir(parents=True)
        self.tool("36.0.0", executable=False)
        self.assertEqual(controller.find_aapt2(self.home, override=""), best)

    def test_release_candidate_sorts_with_its_numbers(self):
        self.tool("35.0.0")
        rc = self.tool("36.0.0-rc1")
        self.assertEqual(controller.find_aapt2(self.home, override=""), rc)

    def test_aapt2_bin_wins(self):
        self.tool("36.0.0")
        self.assertEqual(controller.find_aapt2(self.home, override="/opt/aapt2"), "/opt/aapt2")
        with patch.object(controller, "AAPT2_BIN", "/env/aapt2"):
            self.assertEqual(controller.find_aapt2(self.home), "/env/aapt2")

    def test_no_build_tools_is_none(self):
        self.assertIsNone(controller.find_aapt2(self.home, override=""))


class Aapt2ParseTests(unittest.TestCase):
    def test_packagename_is_the_first_non_empty_line(self):
        self.assertEqual(controller.parse_aapt2_packagename("\n  \ncom.example.app\nmore\n"),
                         "com.example.app")
        self.assertIsNone(controller.parse_aapt2_packagename(""))

    def test_label_is_the_default_application_label(self):
        self.assertEqual(controller.parse_aapt2_label(REAL_BADGING), "TimeAppDemo")
        self.assertIsNone(controller.parse_aapt2_label("package: name='x'\n"))


class ApkAppInfoTests(unittest.TestCase):
    def setUp(self):
        os.chmod(FAKE_AAPT2, os.stat(FAKE_AAPT2).st_mode | stat.S_IEXEC)
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_package_and_label_from_aapt2(self):
        apk = write_apk(self.dir / "app.apk", "pkg:com.example.app", "Example")
        self.assertEqual(controller.apk_app_info(apk, aapt2=FAKE_AAPT2),
                         {"app_id": "com.example.app", "app_name": "Example"})

    def test_no_label_is_a_null_name(self):
        apk = write_apk(self.dir / "app.apk", "pkg:com.example.app")
        self.assertEqual(controller.apk_app_info(apk, aapt2=FAKE_AAPT2),
                         {"app_id": "com.example.app", "app_name": None})

    def test_aapt2_failure_is_null(self):
        apk = write_apk(self.dir / "app.apk", "binary junk")
        self.assertEqual(controller.apk_app_info(apk, aapt2=FAKE_AAPT2),
                         {"app_id": None, "app_name": None})

    def test_invalid_package_name_is_null(self):
        apk = write_apk(self.dir / "app.apk", "pkg:com.x;reboot", "X")
        self.assertEqual(controller.apk_app_info(apk, aapt2=FAKE_AAPT2),
                         {"app_id": None, "app_name": None})

    def test_missing_aapt2_is_null(self):
        apk = write_apk(self.dir / "app.apk", "pkg:com.example.app")
        self.assertEqual(controller.apk_app_info(apk, aapt2=str(self.dir / "no-aapt2")),
                         {"app_id": None, "app_name": None})
        with patch.object(controller, "AAPT2_BIN", ""), \
                patch.object(controller, "ANDROID_HOME", str(self.dir / "no-sdk")):
            self.assertEqual(controller.apk_app_info(apk), {"app_id": None, "app_name": None})


if __name__ == "__main__":
    unittest.main()
