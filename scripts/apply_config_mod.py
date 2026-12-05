#!/usr/bin/env python3
"""Apply ProRes-on-CFexpress mod via plugins.conf config change.

Changes security_verify_enable=1 to =0, disabling PROSSD hardware
authentication. Phase 1 uses RCAM over USB serial to prepare ADB access.
Phase 2 uses ADB over TetherKit for all checks and file operations.

What it accepts and checks:

  - plugins.conf must be the stock file of firmware build 17995, or that
    file with only this change (then nothing is done). Both are checked by
    SHA256 (mod_common.CONF_STOCK_SHA256, CONF_MODDED_SHA256). Any other file
    is refused and nothing is changed: it has edits this script does not
    know (by hand, or by a retired script). restore_config_mod.py
    --replace-with-stock puts the stock file back first.
  - The stock file is backed up to /data/plugins.conf.bak and kept on this
    Mac as a verified stock copy. The new file is staged, verified and
    renamed into place.
  - The camera service is then restarted through init and checked: a new
    process, init reports it running, the same PID for 30 seconds, no new
    tombstone and no new init error. If the check fails, the stock file is
    put back the same way and the service is restarted and checked again.
  - /system is synced and remounted read-only at the end of every run that
    got as far as the remount, also when it stops early.

The camera must not be recording or playing a clip: the camera service is
restarted, and the live picture goes away for some seconds. From the build
check to the end, Ctrl-C, a closed terminal and a kill are ignored, so the
check and a rollback always finish. No question is asked.

Exit codes:
    0  applied and checked; already applied; or VOFF written (power-cycle,
       then run again)
    1  refused or failed; plugins.conf is the stock file (or was not changed)
    3  the stock file could not be confirmed after a failed check or write:
       do NOT power-cycle; run restore_config_mod.py

Requires: Python 3.6+, pyserial, adb, TetherKit (see requirements.txt).

Usage:
  sudo $(which python3) scripts/apply_config_mod.py [--port /dev/cu.usbmodemXXXX]
"""
import argparse
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mod_common
from mod_common import (
    setup_logging, log_environment, log_camera_info,
    find_serial_ports,
    rcam_prep_auto, wait_for_network_after_rcam,
    setup_network, connect_adb, check_camera_prepared, check_selinux_permissive,
    adb_remount_rw, adb_backup_config, adb_pull_bytes, adb_replace_system_file,
    CONF_PATH, CONF_STOCK_SHA256, CONF_MODDED_SHA256,
)

RESTORE = "sudo $(which python3) scripts/restore_config_mod.py"
PINS = {"stock": CONF_STOCK_SHA256, "modded": CONF_MODDED_SHA256}


def remote_state():
    return mod_common.remote_pinned_state(CONF_PATH, PINS)


def roll_back(stock, modded, restarted):
    """Make plugins.conf the stock file again. Returns (exit code, final line).

    The service is restarted again only if it had been restarted on the
    modded file; otherwise it still runs on the stock file it loaded."""
    print("\n[!] Rolling back to the stock plugins.conf...")
    state = remote_state()
    if state == "stock":
        print("  plugins.conf: stock (unchanged)")
    elif state == "modded":
        adb_replace_system_file(CONF_PATH, modded, stock, "plugins.conf -> stock")
        state = remote_state()
        if state == "stock":
            print("  plugins.conf now: stock")
    if state == "stock":
        if restarted:
            healthy = mod_common.restart_camera_service_and_check(init_checks=True)
            print("  Camera service after rollback: "
                  f"{'healthy' if healthy else 'NOT healthy - see above'}")
        return 1, "Mod NOT applied. plugins.conf is the stock file again."
    if state == "modded":
        print("  plugins.conf is still the modded file (the stock file could not be")
        print("  written back). It did not pass the checks above.")
        print("  Do NOT power-cycle. Reconnect and run:")
        print(f"    {RESTORE}")
        return 3, "Rollback incomplete: plugins.conf is still the modded file."
    print("  ROLLBACK INCOMPLETE. plugins.conf could not be confirmed as the stock file.")
    print("  Do NOT power-cycle. Reconnect and run:")
    print(f"    {RESTORE}")
    return 3, "Mod NOT applied; rollback incomplete."


def change_and_check(run):
    """Steps 5 to 10. Returns (exit code, lines to print after /system is
    read-only again). `run` records how far it got, for an unexpected error."""
    print("\n[5] Remounting /system read-write...")
    if not adb_remount_rw():
        print("ERROR: Failed to remount /system read-write.")
        return 1, []

    print("\n[6] Checking current config...")
    before = adb_pull_bytes(CONF_PATH, "Read plugins.conf")
    if before is None:
        print(f"ERROR: Could not read {CONF_PATH}. Nothing was changed.")
        return 1, []
    state = mod_common.plugins_conf_state(before)
    if state == "modded":
        print("  plugins.conf: modded")
        print("\n  Config already set to 0. Mod is active.")
        return 0, []
    if state != "stock":
        line = mod_common.plugins_conf_line(before)
        print("  plugins.conf: other (neither the stock file nor the modded one)")
        print(f"    security_verify_enable line: {'=' + line if line else 'not found exactly once'}")
        print("ERROR: plugins.conf has changes this script does not know (made by hand, or by")
        print("  an older script). Nothing was changed.")
        print("  To put the stock file back first (this also removes those changes):")
        print(f"    {RESTORE} --replace-with-stock")
        return 1, []
    print("  plugins.conf: stock")
    after = mod_common.plugins_conf_edit(before, "1", "0")
    if after is None or mod_common._local_sha256(after) != CONF_MODDED_SHA256:
        print("ERROR: the edit did not give the expected file. Nothing was changed.")
        return 1, []
    run["stock"], run["modded"] = before, after
    pid_before = mod_common.camera_service_pid()
    print(f"  Camera service before the change: "
          f"{'running (PID ' + pid_before + ')' if pid_before else 'NOT running'}")

    print("\n[7] Backing up plugins.conf...")
    if not adb_backup_config():
        print("ERROR: Backup failed. Aborting to avoid unrecoverable state.")
        return 1, []

    print("\n[8] Applying config change...")
    mod_common.local_backup_save(CONF_PATH, before, CONF_STOCK_SHA256)
    run["written"] = True
    ok = adb_replace_system_file(CONF_PATH, before, after,
                                 "sed security_verify_enable 1 → 0")
    if ok:
        print("\n  Verifying...")
        ok = remote_state() == "modded"
        print(f"  plugins.conf now: {'modded' if ok else 'NOT the modded file'}")
    if not ok:
        print("ERROR: the change could not be installed or verified.")
        rc, final = roll_back(before, after, restarted=False)
        return rc, ["", final]

    print("\n[9] Restarting the camera service and checking it...")
    run["restarted"] = True
    if not mod_common.restart_camera_service_and_check(init_checks=True):
        print("ERROR: the camera service did not pass the check on the modded plugins.conf.")
        note = mod_common.service_note(pid_before)
        if note:
            print(note)
        rc, final = roll_back(before, after, restarted=True)
        return rc, ["", final]

    print("\n[10] Finalizing...")
    return 0, ["", "=" * 50, "MOD APPLIED", "=" * 50,
               "security_verify_enable changed from 1 to 0.",
               "The camera service restarted on the new file and passed its check.",
               "Test recording:",
               "  - Select ProRes RAW, 4444XQ, or 422HQ",
               "  - Insert a CFexpress card and press record"]


def on_unexpected(error, run):
    """A bug after step 4. Roll back if the file may have been changed."""
    print(f"\nUnexpected error: {error!r}")
    if not run.get("written"):
        return 1, ["", "Nothing was changed."]
    try:
        rc, final = roll_back(run["stock"], run["modded"], run.get("restarted", False))
    except Exception as e:
        print(f"  The rollback could not run: {e!r}")
        print("  Do NOT power-cycle. Reconnect and run:")
        print(f"    {RESTORE}")
        rc, final = 3, "Mod NOT applied; rollback incomplete."
    return rc, ["", final]


def main():
    parser = argparse.ArgumentParser(
        description="Apply ProRes-on-CFexpress mod")
    parser.add_argument("--port", help="Serial port (auto-detected if omitted)")
    parser.add_argument("--verbose", action="store_true",
                        help="Show DUSS protocol debug output")
    parser.add_argument("--manual", action="store_true",
                        help="Manual TetherKit/ADB setup (multi-terminal)")
    parser.add_argument("--tetherkit-bin", help="Path to tetherkit-cli binary")
    args = parser.parse_args()
    mod_common.VERBOSE = args.verbose
    mod_common.require_root()            # also with --manual

    log_path = setup_logging(__file__)
    print("DJI Ronin 4D — Apply ProRes mod")
    if log_path:
        print(f"Log file: {log_path}")

    print("\n[0] Environment...")
    log_environment()

    if not mod_common.check_dependencies():
        return 1

    if args.manual:
        seq = random.randint(10000, 60000)
        ports = [args.port] if args.port else find_serial_ports()
        ok, seq = rcam_prep_auto(ports, seq)
        if not ok:
            return 1
        print("\n[*] Connecting via ADB...")
        if not setup_network(manual=True, tetherkit_bin=args.tetherkit_bin):
            return 1
    else:
        print("\n[1] Setting up network...")
        network_up = setup_network(tetherkit_bin=args.tetherkit_bin)

        need_rcam = True
        if network_up:
            print("\n[2] Checking for existing session...")
            if check_camera_prepared():
                need_rcam = False

        if need_rcam:
            if not network_up:
                print("  RNDIS not available yet — will retry after RCAM.\n")
            seq = random.randint(10000, 60000)
            ports = [args.port] if args.port else find_serial_ports()
            ok, seq = rcam_prep_auto(ports, seq)
            if not ok:
                return 1

            if network_up:
                wait_for_network_after_rcam(tetherkit_bin=args.tetherkit_bin)
            else:
                print("\n  Waiting for RNDIS to enumerate...")
                for attempt in range(4):
                    if attempt > 0:
                        print(f"  RNDIS not ready, retrying ({attempt}/3)...")
                        time.sleep(5)
                    if setup_network(tetherkit_bin=args.tetherkit_bin):
                        break
                else:
                    print("  ERROR: Network setup failed after RCAM.")
                    return 1

            print("\n[3] Connecting ADB...")
            if not connect_adb(fresh_server=True):
                print("  ERROR: Could not connect ADB.")
                return 1
            if not check_selinux_permissive():
                return 1

    log_camera_info()

    # Gate every branch above (existing session, --manual, fresh RCAM prep).
    if not check_selinux_permissive():
        return 1

    # The mod was verified on one firmware build only.
    if not mod_common.check_firmware_build(refuse=True):
        return 1
    # From here to the end the script is not to be cut off: the VOFF write
    # clears a read-only flag it must put back, and the service check and a
    # rollback must finish. Ctrl-C, a closed terminal and a kill are ignored
    # from this point on.
    mod_common.protect_writes()

    print("\n[4] Checking dm-verity state...")
    # Shared with prepare_camera.py; same checks, writes and messages as before.
    prepared = mod_common.prepare_system_access()
    if prepared == "failed":
        return 1
    if prepared == "written":
        return 0

    # From the remount on, every path ends with /system synced and read-only
    # again: an early return, a refusal, a rollback, a remount whose write test
    # failed after the mount itself succeeded, and an unexpected error.
    run = {}
    try:
        rc, tail = change_and_check(run)
    except Exception as e:
        rc, tail = on_unexpected(e, run)
    finally:
        mod_common.finalize_system_quietly()
    for line in tail:
        print(line)
    return rc


if __name__ == "__main__":
    try:
        rc = main()
    except Exception as e:
        print(f"\nFATAL: {e}")
        rc = 1
    finally:
        if mod_common._log_file:
            print(f"\nLog saved: {mod_common._log_file.name}")
    sys.exit(rc)
