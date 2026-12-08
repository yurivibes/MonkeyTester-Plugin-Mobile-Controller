# AGENTS.md — MonkeyTester-Plugin-Mobile-Controller

## Purpose
The device-control backend for MonkeyTester: runs on a Mac (`device_controller.py`, :8090), owns
every iPhone and Android phone, and exposes them over HTTP. It knows nothing about tests or vision
models. See README.md (setup), ARCHITECTURE.md (design), API.md (the HTTP contract) and
SECURITY.md (threat model).

## Setup (do this first)
README.md → **Setup** is the single source for dependencies: Python standard library for the
service, plus Xcode, Appium with the XCUITest driver, Android platform-tools and ffmpeg on the Mac.

## Tests
`python3 -m unittest discover tests`. They need ffmpeg with libx264 and use `tests/fake_adb.py`
instead of a phone; iOS paths that need Appium are mocked.

## App install contract
`POST /devices/<id>/apps` answers `{ok, platform, app_id, app_name}`; MonkeyTester's viewer
launches the app with `app_id`, so keep both keys. `app_id` comes from the uploaded file (iOS
`CFBundleIdentifier` in the `.app`'s `Info.plist`; Android `aapt2 dump packagename`, aapt2 from
`AAPT2_BIN` or the highest-versioned `$ANDROID_HOME/build-tools/*/aapt2`) and must pass the
`validate_bundle_id` rule. `app_name` is `CFBundleDisplayName`/`CFBundleName` or aapt2's
`application-label`. Read them before the work dir is removed. A missing aapt2, an aapt2 error or
a bad plist gives `null` and one log line, never a failed install. Tests: `tests/test_app_info.py`
with `tests/fake_aapt2.py`.

## Device checks contract
`GET /devices` entries in state `available`/`booted` carry `check: {status: ok|locked|error,
reason}` (API.md, "Device checks"); MonkeyTester's Build & Test colours its state box from it,
the runner ignores it. Keep `state` unchanged and the check additive. Checks are cheap probes only
(`devicectl device info lockState`, adb `dumpsys window` keyguard lines, booted simulators always
`ok`; booted AVDs via their `emulator-<port>` serial), never Appium/WDA. They run in the
background (`DeviceChecks`, one per device at a time, cached `DEVICE_CHECK_TTL_SECS`) and must
never block the listing. Tests: `DeviceCheckTests` in `tests/test_controller.py`; the keyguard
output comes from `tests/fake_adb.py` (`FAKE_ADB_KEYGUARD`).

## Keeping documentation up to date

Documentation is part of every change, not a follow-up.

- Any change to behavior, endpoints, request/response shapes, config keys, environment variables, ports, CLI flags, step syntax, setup or test commands must update the affected docs (README.md, ARCHITECTURE.md, API.md, SECURITY.md) in the same PR. A PR that changes such behavior without updating the docs is incomplete.
- Before opening a PR, re-read the docs that cover the code you touched and fix anything that is now stale, including examples and tables.
- Update this AGENTS.md yourself whenever the setup, test commands, workflow or project facts it states change. Do it as part of the change; never ask the user whether to update it.
- In the PR description, list the doc files you updated, or say why no doc change was needed.
- If the change affects anything the MonkeyTester website documentation describes (setup, ports, step syntax, plugins, security), add a "Website docs" line to the PR description naming what must change there; otherwise write "Website docs: no change".

## Hosting and review workflow
This repo isn't tied to one code host: it can live on GitHub, Gitea/Forgejo, GitLab, Bitbucket or a
mirror. Find the host from the remote you were asked to work against (`git remote -v`, usually
`origin`) and use that host's tools; the docs never assume one.

| Remote host | Review is called | CLI |
|---|---|---|
| github.com or GitHub Enterprise | pull request | `gh pr create` |
| Gitea / Forgejo | pull request | `tea pr create` |
| GitLab | merge request | `glab mr create` |
| Bitbucket | pull request | web UI or REST API |

- `master` changes only through a reviewed PR/MR that a maintainer merges. Never push to `master`
  and never merge your own PR/MR.
- Work on a feature branch in its own git worktree, based on the remote's `master`.
- CI is in `.github/workflows/`, which both GitHub Actions and Gitea Actions run. Its test job runs the same command as `python3 -m unittest discover tests`; on a host without Actions, run that locally before opening the PR/MR.
- In docs, name sibling repos (e.g. MonkeyTester-Plugin-AI) instead of linking a host URL, link
  files in this repo with relative paths, and stick to CommonMark plus GFM tables and code
  fences (no host-only syntax such as `> [!NOTE]` callouts or `#123` autolinks).
