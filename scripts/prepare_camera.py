#!/usr/bin/env python3
"""Prepare the camera so that the mods can change /system. Run once.

The camera checks its system partition against a hash tree at every boot
(dm-verity), and mounts it so that it cannot be written. Every mod in this
repository changes a file on /system. This script writes the 4-byte "VOFF"
marker that makes the camera skip that check from the next boot on. After
the power cycle the other scripts can make /system writable.

What you should know before you answer yes:

  - It stays until the firmware is reinstalled. No script here removes it:
    once /system has been written, a script cannot show that the partition
    still matches its hash tree, so switching the check back on could stop
    the camera from booting. The supported way back is DJI Assistant:
    install a different firmware version and then the wanted one again.
  - It changes no file. Only the 4-byte marker on the system partition.

Checks before the write: the firmware build is the one the mods were made
for; the partition is the one mounted as /system; the 4 bytes at the marker
position are exactly the "verity on" value. Otherwise nothing is written.
The write is one 4-byte write and is read back from the device.

apply_config_mod.py does the same step by itself on its first run, so you do
not need this script before the config mod.

Exit codes:
   0  the camera is ready; nothing to do (or --status)
   1  refused or failed; nothing was left half-written
   2  usage
   3  the marker reads as neither value after the write: do NOT power-cycle,
      run this script again
  10  the marker is written: power-cycle the camera now

Requires: Python 3.6+, pyserial, adb, TetherKit (see requirements.txt).

--check-mac checks this Mac instead (macOS, Python, Xcode Command Line Tools,
Homebrew, adb, pyserial, TetherKit and what it needs to build, disk space).
It needs no camera and no sudo, and installs nothing unless --install is added.

Usage:
  python3 scripts/prepare_camera.py --check-mac              # check this Mac
  sudo $(which python3) scripts/prepare_camera.py            # prepare
  sudo $(which python3) scripts/prepare_camera.py --status   # only report
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mod_common

# The build the system image layout (and so the marker position) was read
# from, and the only one the mod scripts accept.
EXPECTED_BUILD = mod_common.EXPECTED_BUILD

EXIT_POWER_CYCLE = 10

STATE_TEXT = {
    "ready": "ready - /system can be made writable",
    "power-cycle-pending": "VOFF is written, but this boot still runs with "
                           "verity on - power-cycle the camera",
    "verity-active": "not prepared - verity is on",
    "unknown": "UNKNOWN - the partition or its marker is not as expected",
}


def print_state(state, detail):
    print(f"  System access: {STATE_TEXT[state]}")
    print(f"    /system is mounted from {detail['source'] or '?'}"
          f"{' on ' + detail['device'] if detail['device'] else ''}; "
          f"marker bytes: {detail['magic'] or 'unreadable'}")


def run(args):
    print("\n[4] Checking the camera (read-only)...")
    rc, build = mod_common.adb_shell("getprop ro.build.display.id")
    build = build.strip() if rc == 0 else ""
    build_ok = build == EXPECTED_BUILD
    print(f"  Firmware build: {'OK' if build_ok else 'NOT the expected one'} "
          f"({build or 'unreadable'})")
    state, detail = mod_common.system_access_state()
    print_state(state, detail)

    if args.status:
        return 0
    if state == "ready":
        print("\nThe camera is already prepared. Nothing was written.")
        return 0
    if state == "power-cycle-pending":
        print("\nNothing was written now. Power-cycle the camera, then continue.")
        return EXIT_POWER_CYCLE
    if state == "unknown":
        print("\nERROR: the system partition is not in a state this script knows.")
        print("  Nothing was written. Do not power-cycle if an earlier run of this")
        print("  script reported a failed write; run it again first.")
        return 3 if detail["magic"] not in ("", mod_common.VOFF_HEX,
                                             mod_common.VERITY_ACTIVE_HEX) else 1
    if not build_ok:
        print("\nERROR: this camera runs another firmware build. The marker position")
        print("  was read from the build named above, and the mod scripts")
        print("  accept only that build. The marker was not written, and no file")
        print("  was changed.")
        return 1

    if not args.yes and not mod_common.ask_yes([
            "This writes the VOFF marker: from the next boot the camera no longer",
            "checks its system partition (dm-verity). The mods need that.",
            "No script can undo it. To undo it, reinstall the firmware with DJI",
            "Assistant (a different version, then the wanted one).",
            "Write it now?"]):
        print("Not confirmed. Nothing was written.")
        return 1

    # The write clears the partition's read-only flag and puts it back; it
    # must not be cut off in between, and a failed print must not stop it.
    mod_common.protect_writes()
    print("\n[5] Writing the marker...")
    result = mod_common.prepare_system_access()
    if result == "written":
        return EXIT_POWER_CYCLE
    if result == "ready":
        return 0
    state, detail = mod_common.system_access_state()
    print_state(state, detail)
    if detail["magic"] not in (mod_common.VOFF_HEX, mod_common.VERITY_ACTIVE_HEX):
        print("  Do NOT power-cycle the camera. Run this script again.")
        return 3
    print("  The marker is unchanged or complete; nothing is half-written.")
    return 1


def main():
    parser = argparse.ArgumentParser(
        description="Prepare the camera for the mods (write the dm-verity "
                    "VOFF marker once)")
    parser.add_argument("--status", action="store_true",
                        help="Only report the state; write nothing")
    parser.add_argument("--yes", action="store_true",
                        help="Do not ask for confirmation before the write")
    parser.add_argument("--check-mac", action="store_true",
                        help="Only check this Mac (tools, versions, disk space). "
                             "Needs no camera and no sudo; installs nothing")
    parser.add_argument("--install", action="store_true",
                        help="With --check-mac: install what is missing (asks first)")
    mod_common.add_session_arguments(parser)
    args = parser.parse_args()
    mod_common.VERBOSE = args.verbose
    if args.install and not args.check_mac:
        parser.error("--install applies only with --check-mac")
    if args.check_mac:
        print("DJI Ronin 4D — Checking this Mac (nothing is sent to the camera)")
        return mod_common.preflight(install=args.install)
    mod_common.require_root()            # all other modes connect to the camera

    log_path = mod_common.setup_logging(__file__)
    print("DJI Ronin 4D — Prepare the camera for the mods"
          + (" (status only)" if args.status else ""))
    if log_path:
        print(f"Log file: {log_path}")
    if not mod_common.start_session(args):
        return 1
    return run(args)


if __name__ == "__main__":
    try:
        rc = main()
    except KeyboardInterrupt:
        print("\nAborted.")
        rc = 130
    except Exception as e:
        print(f"\nUnexpected error: {e}")
        rc = 1
    finally:
        if mod_common._log_file:
            print(f"\nLog saved: {mod_common._log_file.name}")
    sys.exit(rc)
