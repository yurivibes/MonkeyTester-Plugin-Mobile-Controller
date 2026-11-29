#!/usr/bin/env python3
"""Stand-in for `xcrun simctl`, keeping simulator state in $FAKE_SIMCTL_STATE (JSON).

State: {"devices": {"<runtime>": [{"udid", "name", "state", "isAvailable"}]}, "calls": [...]}.
"""
import json
import os
import sys


def main(argv):
    path = os.environ["FAKE_SIMCTL_STATE"]
    with open(path) as f:
        state = json.load(f)
    state.setdefault("calls", []).append(argv)
    sims = [d for devs in state["devices"].values() for d in devs]
    by_udid = {d["udid"]: d for d in sims}
    rc = 0
    if argv[:1] == ["list"]:
        print(json.dumps({"devices": state["devices"]}))
    elif argv[:1] == ["boot"]:
        by_udid[argv[1]]["state"] = "Booted"
    elif argv[:1] == ["bootstatus"]:
        rc = 0 if by_udid[argv[1]]["state"] == "Booted" else 1
    elif argv[:1] == ["shutdown"]:
        by_udid[argv[1]]["state"] = "Shutdown"
    elif argv[:1] in (["install"], ["uninstall"]):
        rc = 0 if by_udid[argv[1]]["state"] == "Booted" else 149
        if rc:
            print("Unable to install: device is not booted", file=sys.stderr)
    else:
        rc = 2
    with open(path, "w") as f:
        json.dump(state, f)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
