# Architecture

The Mobile Controller owns every phone and exposes them over HTTP. It knows nothing about
tests or vision models. For setup, see [README.md](README.md). For the exact contract, see
[API.md](API.md).

## Where it fits

```
MonkeyTester viewer ──┐                       ┌── Appium :4723 + WDA ──► iPhone, iOS simulator
                      ├─ HTTP ─► controller ──┼── xcrun devicectl ─────► iPhone (list, install)
MonkeyTester runner ──┘           :8090       ├── xcrun simctl ────────► iOS simulator (list, boot, install)
                                              ├── emulator ────────────► Android emulator (boot)
                                              └── adb + ffmpeg ────────► Android phone + emulator
```

Clients are the viewer and test runner in MonkeyTester. The API is the only coupling to them.

## Files

| File | Responsibility |
|---|---|
| `device_controller.py` | Entry point: settings, HTTP routes (`Handler`), Appium sessions, adb and devicectl calls, recordings, device listing. Re-exports every name of the modules below, so `device_controller.<name>` still works |
| `validation.py` | `ApiError`, id/bundle-id patterns, the bind/token and `APPIUM_URL` startup checks, `safe_path_under`, and `validate_action` with the per-action parameter rules. No device access |
| `device_parsers.py` | Parsers for tool output: `devicectl` tables, PNG size, XCUITest page source, `uiautomator dump`, adb mDNS, `wm density`, launch component; the swipe-back points |
| `device_checks.py` | The `check` of `GET /devices`: lock probes (`devicectl` lockState, adb keyguard) and `DeviceChecks`, the cached background runner. `device_controller` binds the probes to its own `devicectl`/`ADB_BIN` |
| `app_install.py` | App uploads: archive member checks and unpacking, finding the `.app`, install failure hints, `app_id`/`app_name` from Info.plist or aapt2, upload leftovers at startup. Settings are passed in by `device_controller` |
| `logutil.py` | The shared `log()` line format |
| `virtual_devices.py` | iOS simulators and Android AVDs: listing, stable ids, boot on demand, idle shutdown |
| `android_stream.py` | One shared `screenrecord | ffmpeg` capture per Android device, for streams and recordings |
| `ios_stream.py` | Reads WebDriverAgent's MJPEG stream into bare JPEGs, and the screenshot-polling fallback |
| `docs_page.py` | Renders README.md as the `GET /docs` HTML page. Shared verbatim by every MonkeyTester plugin; don't edit this copy |
| `packaging/launchd/` | LaunchAgent template that starts the service at login (see README.md, "Setup") |
| `tests/test_controller.py` | The HTTP service end to end with `fake_adb.py`: routes, errors, Android actions, recordings, streams, device events and device checks |
| `tests/fake_adb.py` | Stand-in for adb that serves real PNG and H.264 |
| `tests/fake_aapt2.py` | Stand-in for aapt2 `dump packagename` / `dump badging` |
| `tests/test_app_info.py` | `app_id`/`app_name` on install: Info.plist read, aapt2 lookup and parsing |
| `tests/fake_simctl.py` | Stand-in for `xcrun simctl` that keeps simulator state in a JSON file |
| `tests/test_ios_stream.py` | The iOS stream (MJPEG parsing, a fake WDA MJPEG server, the fallback, session caps) and the iOS long-press, the iOS `home`/`back`/`recents`/`swipe-back` actions |
| `tests/test_virtual_devices.py` | Simulator/AVD listing, boot, idle shutdown, limits, and their HTTP routes |
| `tests/test_security.py` | Bind/token rule, auth, validators, traversal, size limits, upload cleanup, `/docs` |
| `tests/test_docs_page.py` | The shared README renderer (copied with `docs_page.py`) |

Only the Python standard library is used.

## Startup

`main()` runs `check_bind_token` and `check_appium_url` before binding. If `CONTROLLER_BIND` is
not loopback and `CONTROLLER_TOKEN` is empty (or is still the plist placeholder), or
`APPIUM_URL` isn't http(s), it prints the reason to stderr and exits with code 2. It then deletes
upload leftovers in the app directory. `ControllerServer` picks an IPv6 socket for binds like
`::1`.

## Request handling

Every request goes through `Handler._dispatch`, which:

1. Checks the token, except on `/health`, before any body is read.
2. Runs the route. Routes raise `ApiError(status, code, message)` for failures they understand.
3. Turns any failure into the one error body in API.md. `RuntimeError`/`OSError` from devices and
   tools become a 502 `device_error` with their message. Any other exception becomes the same 502
   with a generic message, and its traceback goes only to the log.

Bodies need a `Content-Length` within the limit (JSON 1 MiB, uploads `CONTROLLER_MAX_UPLOAD_MB`),
otherwise 413 is sent before the body is read. Chunked bodies get 411. Uploads are streamed into
a private per-request work directory, which is deleted before the reply.

An app install reads the app's id and name from that work directory before it is deleted: the
`.app`'s `Info.plist` with `plistlib` (iOS), or `aapt2 dump packagename` / `dump badging` on the
`.apk` (Android; `AAPT2_BIN`, else the highest-versioned `$ANDROID_HOME/build-tools/*/aapt2`).
Ids go through the same rule as `validate_bundle_id`. Anything unreadable becomes `null` with
one log line; it never fails an install that adb or devicectl already finished.

A stream sends its headers only once it has its first frame, so a failure to reach the device is
still a JSON error (an Android capture gives up after 20 seconds without a picture,
`android_stream.FIRST_FRAME_SECS`). After that, a failure can only close the connection, so it's
logged.

Actions are validated by `validate_action` before anything reaches a device. This also keeps
input out of the device shell: `adb shell` joins its arguments into a command line, so bundle
ids must match a strict pattern, numbers must be integers, and text is quoted.

## Telling platforms apart

Each request works out its device's platform in `detect_platform`:

1. An explicit `platform` wins.
2. A `:` means a wireless adb serial, and `emulator-<port>` means a running Android emulator.
3. Anything adb currently lists is Android. This is cached for 3 seconds.
4. Everything else is treated as iOS.

adb has to be asked because many USB Android serials are plain hex, the same shape as a UDID.

## Concurrency

The server uses one thread per request.

| Shared state | Protection |
|---|---|
| Appium sessions | One lock per device, because creating a session can take minutes while WDA builds. Other phones keep working meanwhile |
| Starting Appium | One lock, so two devices can't both start it |
| Recordings | One lock. The device is claimed before the slow start call, so two starts can't both succeed |
| Device list | Shared for 1 second, so event subscribers don't each run `devicectl` and `adb` every poll |
| Device checks | One lock around the per-device results and the set of checks in flight, so a device has at most one background `devicectl`/`adb` check at a time; results are reused for 10 seconds |
| Android capture | One per device, reference counted, in `android_stream.py` |
| iOS stream | One connection to WebDriverAgent's MJPEG server per viewer (it serves several). MJPEG ports are handed out under one lock, one per device for the life of the process |

## Failure behaviour

- **Devices:** one platform failing leaves the other listed, with the reason in `errors`.
- **iOS coordinates:** the screen scale comes from the device and is cached. If it can't be read,
  the action fails instead of guessing a scale and tapping the wrong place. The screen size comes
  from a real screenshot, so it can't disagree with one.
- **iOS stream:** each Appium session asks for its own `appium:mjpegServerPort`. If Appium can't
  forward that port, the session is created again without it, so actions keep working, and the
  stream polls screenshots instead. The same fallback covers a WebDriverAgent that sends nothing
  on the port (a reused one keeps the MJPEG port it started with). See API.md, "Live stream".
- **Recordings:** a failed start or stop still releases the device. Finished videos are deleted
  after 24 hours.
- **Simulators and emulators:** each route maps the id first (`resolve_device`): an AVD id
  becomes its emulator serial, and a shut-down simulator/emulator is booted, one boot per device
  at a time. An emulator counts as ready only once `/sdcard` is writable and `screencap` works,
  not at `sys.boot_completed`, because the first screenshot fails for a few seconds after that.
  Shutting one down drops its Appium session and cached scale. The 30-second background thread
  also shuts down idle ones this process booted, and process exit shuts them all down.
- **Wireless Android:** a background thread reconnects configured and mDNS-advertised phones
  every 30 seconds.
- **Shutdown:** SIGTERM and SIGINT stop the server and the Appium this process started. An Appium
  it didn't start is left running.

## Security

See [SECURITY.md](SECURITY.md) for the full list. In short: a token is mandatory on any
non-loopback bind (and the default bind is `0.0.0.0`), compared in constant time. `/health` needs no
token and reports only service status, no config or device ids. Appium is spawned only on loopback.
Every subprocess gets an argument list, ids are allowlisted, and file paths are resolved and kept
under their directory. Traffic is plain HTTP, so anyone who can sniff the network can read the
token and screenshots. Keep it on a network you trust, or use a VPN.

## Testing

`tests/` runs the real HTTP service with only adb faked, on Linux or macOS, and needs ffmpeg with
libx264. The `devicectl` parser is tested against output captured from a real iPhone. Paths that
need Appium are tested with mocks only, so they don't show that a real phone responds as expected.
