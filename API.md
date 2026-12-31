# Mobile Controller HTTP API (api_version 2)

This contract is the only coupling between MonkeyTester and this service. Change
`API_VERSION` in `device_controller.py` when you break it.

Device ids are iPhone UDIDs, adb serials (`R58N123`, `IP:PORT`), iOS simulator UDIDs or
`avd-<AVD name>` for an Android emulator. A simulator or emulator id stays the same whether it is
running or not; any device route boots it first if it is shut down (see
"Simulators and emulators" below). Coordinates are
always device pixels. If `CONTROLLER_TOKEN` is set, every request except `GET /health`
must send it as `X-Controller-Token`. The token is mandatory whenever the service listens beyond
loopback, which it does by default (see SECURITY.md).

## Errors

Every failure has a non-2xx status and the same body:

```json
{"error": {"code": "device_error", "message": "adb: device offline"}}
```

Branch on `code`. `message` is for people and can change.

| Status | Codes | Meaning |
|---|---|---|
| 400 | `invalid_request`, `unknown_action`, `invalid_app`, `not_virtual`, `unsupported_platform` (`back`/`recents` on iOS) | The request is wrong. Retrying won't help |
| 401 | `unauthorized` | Missing or wrong token |
| 404 | `not_found`, `recording_not_found`, `stream_unsupported` | No such route or recording, or the device can't do this (`stream_unsupported`: an iOS stream with neither a WebDriverAgent MJPEG stream nor ffmpeg on the Mac) |
| 409 | `device_locked`, `capacity_exceeded` | The device's state prevents this right now, or booting one more simulator/emulator would pass `VIRTUAL_MAX_BOOTED` |
| 411 | `length_required` | An upload without `Content-Length`, or any chunked body |
| 413 | `body_too_large` | JSON over 1 MiB, an app over `CONTROLLER_MAX_UPLOAD_MB` (default 2048 MiB), or an archive that unpacks to more than 4× that |
| 502 | `device_error`, `install_failed`, `uninstall_failed` | The device or its tooling failed |

## Endpoints

| Endpoint | Purpose |
|---|---|
| `GET /health` | `{ok, service, api_version, appium, adb, simctl, emulator, recordings, docs?}`. `simctl` and `emulator` say whether those tools are installed. Needs no token, doesn't touch any device, and answers quickly, so use it for readiness checks. `docs` is `"/docs"` when README.md is readable, and is omitted otherwise |
| `GET /docs` | README.md rendered as a self-contained HTML page (`text/html; charset=utf-8`, strict `Content-Security-Policy`, `Cache-Control: no-store`). Needs the token like every other route. 404 `not_found` if README.md can't be read. The MonkeyTester viewer shows it via its `/plugins/docs/<name>` link |
| `GET /devices` | `{devices: [{id, platform, kind, model, name, state, check?}], errors: {ios?, android?, simulators?, emulators?}}`. Always 200: one platform failing leaves the other listed, with the reason in `errors`. `kind` is `physical`, `simulator` or `emulator`. `state` is `available` for a phone and `shutdown`, `booting` or `booted` for a simulator/emulator. `name` is the iPhone's name from `devicectl` or the simulator/AVD name (`null` on Android phones); `model` is the iPhone's model from `devicectl`, the simulator's device type, the AVD's `hw.device.name`, or the Android phone's `ro.product.model`. `check` is described under "Device checks" below |
| `GET /devices/events` | Device list changes, see below |
| `GET /devices/<id>/frame` | One PNG screenshot |
| `GET /devices/<id>/screen` | `{width, height, scale}`. `width`/`height` in device pixels; `scale` is pixels per point (iOS, from `mobile: deviceScreenInfo`) or per dp (Android, `wm density` / 160, the override density when one is set) |
| `GET /devices/<id>/elements` | Layout of the current screen, see below |
| `GET /devices/<id>/stream` | Live MJPEG, `multipart/x-mixed-replace; boundary=frame`, each part `Content-Type: image/jpeg` with a `Content-Length`. Android and iOS (iPhones and simulators), see "Live stream" below |
| `POST /devices/<id>/boot` | Boots a simulator/emulator and returns `{ok}` once it is ready. 400 `not_virtual` for a phone |
| `POST /devices/<id>/shutdown` | Shuts a simulator/emulator down (also one this service didn't boot). Returns `{ok}` |
| `POST /devices/<id>/actions` | `{action, ...}`, see below. Returns `{ok, value}` |
| `POST /devices/<id>/apps` | Raw `.ipa`, `.apk` or zip body installs it. Returns `{ok, platform, app_id, app_name}`. `app_id` is the installed app's id (iOS `CFBundleIdentifier` from the `.app`'s `Info.plist`, Android `aapt2 dump packagename`), checked against the bundle-id rule; `app_name` is iOS `CFBundleDisplayName` or `CFBundleName`, Android's `application-label`. Either is `null` when it can't be read (no aapt2, aapt2 error, bad plist, invalid id); that never fails the install. Pass `app_id` as `bundle_id` to the `launch` action |
| `DELETE /devices/<id>/apps/<bundle_id>` | Uninstalls. Returns `{ok}` |
| `POST /devices/<id>/recordings` | Body `{time_limit?, fps?, codec?}` starts recording and returns `{ok, token, replaced}`. `time_limit` (seconds, 0 to 86400; unset or 0 means no limit, retried with 180 on Androids that refuse 0) applies to Android; `fps` (1 to 120, default 30) and `codec` (0 to 10, default 0) to iOS. Out-of-range values are 400 `invalid_request`. One recording per device: starting one while an earlier recording on that device was never stopped (its run died) stops the earlier one first and lists its token in `replaced`; that video stays downloadable. Android records with `screenrecord` writing the MP4 on the phone (no length limit, idle stretches keep their real length), separately from the live stream, so the two can run at once |
| `POST /recordings/<token>/stop` | Finishes it. Returns `{ok}`. Stopping twice is fine |
| `GET /recordings/<token>/video` | The MP4, once stopped. Kept for 24 hours |

## Simulators and emulators

Every available iOS simulator (`xcrun simctl`, iOS runtimes only) and every Android AVD on the
Mac is listed, running or not.

- **Boot on demand.** Any device route (`frame`, `screen`, `elements`, `stream`, `actions`,
  `apps`, `recordings`) on a shut-down simulator/emulator boots it first and answers once it is
  ready, which takes from a few seconds (emulator snapshot) to a few minutes (first iOS session
  builds WebDriverAgent). A malformed action is rejected before anything boots.
- **Idle shutdown.** A simulator/emulator this service booted is shut down after
  `VIRTUAL_IDLE_SHUTDOWN_SECS` (default 900) without requests. Never while a recording or stream
  on it is open. One booted by someone else (Simulator.app, Android Studio) is left running.
- **Limit.** At most `VIRTUAL_MAX_BOOTED` (default 3) run at once; one more boot is 409
  `capacity_exceeded`.
- **Emulator ids.** A running emulator is listed once, as `avd-<name>`. Its adb serial
  (`emulator-5554`) also works as an id.
- **Apps on a simulator** need a simulator build (`xcodebuild -sdk iphonesimulator`). A device
  build is refused with 400 `invalid_app`.

## Live stream

`GET /devices/<id>/stream` answers the same way on both platforms:

```
HTTP/1.1 200 OK
Content-Type: multipart/x-mixed-replace; boundary=frame

--frame
Content-Type: image/jpeg
Content-Length: 48213

<JPEG bytes>
--frame
...
```

The stream runs until the client disconnects. While the screen is idle the last frame is sent
again about once a second. Headers are sent only once the first frame exists, so a device that
can't be reached (Appium down, WebDriverAgent failing) gets the usual JSON error instead of an
empty stream. Frames are in device pixels (full size) unless `IOS_MJPEG_SCALE` says otherwise.

| Platform | Source |
|---|---|
| Android | `adb exec-out screenrecord` decoded by ffmpeg, shared by every viewer of the device. No picture within 20 seconds is a 502 `device_error` |
| iOS | WebDriverAgent's MJPEG server, re-framed with the `frame` boundary. Each device's Appium session is created with its own `appium:mjpegServerPort` (from `IOS_MJPEG_PORT_BASE`, default 9100, upwards); on an iPhone Appium forwards it to the same port on the Mac. About 15 frames a second (`IOS_MJPEG_FPS`), set through the session's `mjpegServerFramerate`, `mjpegScalingFactor` and `mjpegServerScreenshotQuality` settings |
| iOS fallback | When the session has no MJPEG port, or WebDriverAgent sends no frame on it within 5 seconds, the controller takes screenshots through the session and encodes them with ffmpeg instead: about 2 frames a second (`IOS_STREAM_POLL_FPS`) |

The iOS session is created on demand, like for actions, and is shared with them. The fallback
is used rather than recreating a working session. It covers a session created without the
port, a port that couldn't be forwarded (the session is then created without it), and a
WebDriverAgent that was already running on the phone and was reused: WebDriverAgent picks its
MJPEG port when it starts, so a reused one keeps the port it started with. The default port
9100 is WebDriverAgent's own default, so one phone streams at full rate even then.

## Elements

`GET /devices/<id>/elements` returns the visible elements that have an id, for layout
assertions:

```json
{"width": 750, "height": 1334, "scale": 2.0,
 "elements": [{"id": "accept_button", "x": 175, "y": 1200, "w": 400, "h": 88, "label": "Accept"}]}
```

`width`, `height` and `scale` are the same as `/screen`. `x, y, w, h` are device pixels;
divide by `scale` for points/dp. `label` is present only when the element has one.
Elements are listed in tree order, parents before children.

| Platform | Source | `id` | `label` |
|---|---|---|---|
| Android | `uiautomator dump`. Only nodes on screen are dumped; nodes with no area are dropped | `resource-id` without any `<pkg>:id/` prefix. A Compose `testTag` shows up here when the root sets `testTagsAsResourceId = true` | `text`, else `content-desc` |
| iOS | Appium page source, elements with `visible="true"`. Points are multiplied by `scale` and rounded | `name`, which is the accessibility identifier when one is set (Compose Multiplatform puts the `testTag` there) | `label` |

## Device checks

Each `GET /devices` entry whose `state` is `available` (a phone) or `booted` (a
simulator/emulator) gains `check: {status, reason}` once the device has been checked;
`shutdown` and `booting` entries never have one. `state` itself is unchanged, so a client
that ignores `check` sees the same list as before.

| `status` | Meaning | `reason` |
|---|---|---|
| `ok` | The device can be driven | `""` |
| `locked` | iPhone: `devicectl device info lockState` reports `passcodeRequired: true`. Android phone or emulator: `dumpsys window` shows `mIsShowing=true` or `mDreamingLockscreen=true` | `passcode lock` or `lock screen showing` |
| `error` | The check itself failed: devicectl exited non-zero, timed out or wrote unreadable JSON; adb failed or timed out | devicectl's stderr, or `adb: <message>` (e.g. `adb: device offline`), at most 200 characters |

Booted iOS simulators are always `ok` (they don't lock). A booted AVD (`avd-<name>`) is
checked through its running `emulator-<port>` serial. Checks never use Appium or
WebDriverAgent and never slow the listing down: each result is reused for 10 seconds
(`DEVICE_CHECK_TTL_SECS`); an older or missing result starts one background check per device
(at most one at a time, each limited to 8 seconds) while the listing returns the last result,
or no `check` before the first one finishes. A changed result shows up in the next listing,
so `GET /devices/events` sends it as a change.

## Device events

`GET /devices/events` is a [server-sent events](https://html.spec.whatwg.org/multipage/server-sent-events.html)
stream (`text/event-stream`) that stays open until the subscriber disconnects. It
sends one event on connect and one each time the list changes, checked every 2
seconds:

```
event: devices
data: {"devices": [{"id", "platform", "model"}], "errors": {}}
```

`data` is the same as the body of `GET /devices`. A failed device listing is an event
with `errors` set, not a dropped connection. A `: keepalive` comment is sent after 15
seconds without an event.

## Actions

The action's name and parameters go in one JSON object, for example
`{"action": "tap", "x": 100, "y": 200}`. Add `"platform": "ios"` or `"android"` to skip
auto-detection. A missing or malformed parameter returns 400 without touching the device.

| Action | Params | Notes |
|---|---|---|
| `tap` | `x, y, count?, interval_ms?` | `count` 1 to 10 (default 1) taps the same point that many times in one request, for multi-tap gestures (a triple tap is `count: 3`). Android runs all the `input tap` commands in one `adb shell`; iOS sends one W3C pointer sequence with `interval_ms` (0 to 1000, default 100) between a release and the next touch; Android ignores `interval_ms`. Out-of-range values are 400 `invalid_request` |
| `swipe` | `x1, y1, x2, y2, duration_ms?` | `duration_ms` defaults to 300. Android clamps it to 50 to 10000 and sends `input swipe`; iOS sends W3C pointer actions in points |
| `long-press` | `x, y, duration_ms?` | Touch and hold, `duration_ms` 50 to 10000 (default 800); anything else is 400 `invalid_request`. Android sends `input swipe x y x y duration_ms`; iOS sends W3C pointer actions (move, down, pause, up) after converting pixels to points |
| `text` | `text` | `text` must be a string; anything else is 400 `invalid_request` |
| `delete` | `count?` | Backspace `count` times (default 1, at most 1000; more is 400 `invalid_request`, 0 or less deletes once). Android sends `KEYCODE_DEL` (67); iOS types `\b` |
| `dismiss-keyboard` | | Android sends the back key (`input keyevent 4`); iOS `mobile: hideKeyboard` |
| `keyevent` | `code` | Android key code, sent with `input keyevent`: e.g. 3 home, 4 back, 66 enter, 187 recent apps (`KEYCODE_APP_SWITCH`). iOS maps 3 (home button), 4 (hides the keyboard) and 66 (return) and answers any other code, 187 included, with `value: {skipped}` |
| `launch` | `bundle_id` | |
| `terminate` | `bundle_id` | |
| `clear-data` | `bundle_id` | Android only; iOS returns `value: {skipped}` because data can't be cleared there |
| `unlock` | | Wakes the device. Android sends `input keyevent 82` (`KEYCODE_MENU`); iOS calls `mobile: unlock` and returns 409 `device_locked` if the device is still locked afterwards (passcode or Face ID required) |
| `home` | | Leave the app: Android `input keyevent 3`, iOS `mobile: pressButton home`. MonkeyTester's `MOBILE: HOME` step |
| `back` | | Android back button (`input keyevent 4`). **Android only**: iOS returns 400 `unsupported_platform`. `MOBILE: BACK` |
| `recents` | | Android app switcher (`input keyevent 187`). **Android only**: iOS returns 400 `unsupported_platform` (WDA can't double-press Home fast enough to open the App Switcher). `MOBILE: RECENTS` |
| `swipe-back` | | Edge swipe back: from x=2 px at mid-height to 70% of the width in 300 ms. Android sizes it with `wm size` and sends `input swipe`; iOS sizes it from a screenshot (cached per device) and sends W3C pointer actions in points. Android gesture navigation and iOS navigation stacks treat it as Back (Android 3-button navigation ignores it). `MOBILE: SWIPE_BACK` |

## Migrating from version 1

| Version 1 | Version 2 |
|---|---|
| `{"error": "text"}` | `{"error": {"code", "message"}}` |
| `/frame/<id>`, `/screen/<id>`, `/stream/<id>` | `/devices/<id>/frame`, `/screen`, `/stream` |
| `POST /action` with `udid` | `POST /devices/<id>/actions` |
| `POST /app` with `X-App-UDID` | `POST /devices/<id>/apps` |
| `POST /app` with `op: uninstall` | `DELETE /devices/<id>/apps/<bundle_id>` |
| `POST /record` with `op` | `POST /devices/<id>/recordings`, `POST /recordings/<token>/stop` |
| `GET /video/<token>` | `GET /recordings/<token>/video` |
| `/devices`: `udids`, `android`, `error`, 502 on any failure | `devices`, `errors`, always 200 |
| `/health`: `devices`, `android`, `device_error`; needs the token | Removed, use `/devices`; no token needed |
