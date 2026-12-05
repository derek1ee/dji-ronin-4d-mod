#!/usr/bin/env python3
"""Restore DJI Ronin 4D PROSSD verification (undo config mod).

Changes security_verify_enable=0 back to =1. Phase 1 uses RCAM over
USB serial to prepare ADB access. Phase 2 uses ADB over TetherKit.

It writes only the stock plugins.conf of firmware build 17995, checked by
SHA256 (mod_common.CONF_STOCK_SHA256) before it is staged:

  - plugins.conf is the modded file (the stock file with only this mod's
    change, by SHA256): the one line is set back. That gives the stock file
    exactly, so this works on any firmware build.
  - plugins.conf is the stock file: nothing to do.
  - Any other file has edits this script does not know (by hand, or by a
    retired script). It is refused and nothing is changed, unless you pass
    --replace-with-stock: then the whole file is replaced with the stock
    file, which also removes those edits. The stock file comes from
    /data/plugins.conf.bak if its SHA256 is the stock one, else from the
    copy on this Mac (same build, SHA256 checked); without either, nothing
    is changed. Only on firmware build 17995. The file as found is kept at
    /data/plugins.conf.found and on this Mac.

Then the camera service is restarted through init and checked. If it does
not pass, the file is still the verified stock file: the script warns and
does not put the modded file back. /system is synced and remounted
read-only at the end of every run that got as far as the remount.

The camera must not be recording or playing a clip: the camera service is
restarted. From the build check to the end, Ctrl-C, a closed terminal and a
kill are ignored.

Exit codes:
    0  restored (also when the service check only warned), or nothing to do
    1  refused or failed; nothing was written, or plugins.conf is confirmed
       as it was
    3  plugins.conf could not be confirmed after a write: do NOT power-cycle;
       run this script again

Requires: Python 3.6+, pyserial, adb, TetherKit (see requirements.txt).

Usage:
  sudo $(which python3) scripts/restore_config_mod.py [--port /dev/cu.usbmodemXXXX]
  sudo $(which python3) scripts/restore_config_mod.py --replace-with-stock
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
    adb_remount_rw, adb_backup_config, adb_check_voff, adb_backup_file,
    adb_pull_bytes, adb_replace_system_file,
    CONF_PATH, CONF_BACKUP, CONF_FOUND, CONF_STOCK_SHA256, CONF_MODDED_SHA256,
)

ME = "sudo $(which python3) scripts/restore_config_mod.py"
PINS = {"stock": CONF_STOCK_SHA256, "modded": CONF_MODDED_SHA256}


def restore(args, run):
    """Steps 5 to 10. Returns (exit code, lines to print after /system is
    read-only again)."""
    print("\n[5] Remounting /system read-write...")
    if not adb_remount_rw():
        print("ERROR: Failed to remount /system read-write.")
        return 1, []

    print("\n[6] Checking current config...")
    current = adb_pull_bytes(CONF_PATH, "Read plugins.conf")
    if current is None:
        print(f"ERROR: Could not read {CONF_PATH}. Nothing was changed.")
        return 1, []
    run["found"] = current
    state = mod_common.plugins_conf_state(current)
    if state == "stock":
        print("  plugins.conf: stock")
        print("\n  Config already at stock value. Nothing to restore.")
        return 0, []
    if state == "modded":
        print("  plugins.conf: modded")
        stock = mod_common.plugins_conf_edit(current, "0", "1")
    else:
        line = mod_common.plugins_conf_line(current)
        print("  plugins.conf: other (neither the stock file nor the modded one)")
        print(f"    security_verify_enable line: {'=' + line if line else 'not found exactly once'}")
        if not args.replace_with_stock:
            print("ERROR: plugins.conf has changes other than this mod. Nothing was changed.")
            print("  (With =0 the CFexpress unlock is on; with =1 it is off.)")
            print("  To replace the whole file with the stock file of this firmware build")
            print("  (this also removes those other changes), run:")
            print(f"    {ME} --replace-with-stock")
            return 1, []
        if not mod_common.camera_build_is_expected():
            print("ERROR: --replace-with-stock is only for firmware build 17995: the stock")
            print("  file this script knows is that build's. Nothing was changed.")
            return 1, []
        stock, where = mod_common.pinned_stock_copy(CONF_PATH, CONF_BACKUP,
                                                    CONF_STOCK_SHA256, "plugins.conf")
        if stock is None:
            print(f"ERROR: no stock copy of plugins.conf was found ({CONF_BACKUP} is not")
            print("  the stock file, and this Mac has none for this build). Nothing was")
            print("  changed. See 'Full rollback to stock' in the instructions.")
            return 1, []
        print(f"  Stock source: {where} (SHA256 is the stock file)")
    if stock is None or mod_common._local_sha256(stock) != CONF_STOCK_SHA256:
        print("ERROR: the stock file could not be rebuilt. Nothing was changed.")
        return 1, []
    pid_before = mod_common.camera_service_pid()
    print(f"  Camera service before the change: "
          f"{'running (PID ' + pid_before + ')' if pid_before else 'NOT running'}")

    if state == "modded":
        print("\n[7] Backing up current config...")
        if not adb_backup_config():
            print("ERROR: Backup failed. Aborting to avoid unrecoverable state.")
            return 1, []
        print("\n[8] Restoring stock config...")
        label = "sed security_verify_enable 0 → 1"
    else:
        # Not to plugins.conf.bak: that may be the stock source just used, and a
        # failed write must not lose the camera's only stock copy.
        print("\n[7] Saving the file as found...")
        if not adb_backup_file(CONF_PATH, CONF_FOUND, "Backup config"):
            print("ERROR: Backup failed. Aborting to avoid unrecoverable state.")
            return 1, []
        mod_common.local_backup_save(CONF_PATH, current)
        print("\n[8] Replacing plugins.conf with the stock file...")
        label = "plugins.conf -> stock file"

    run["written"] = True
    ok = adb_replace_system_file(CONF_PATH, current, stock, label)
    if ok:
        print("\n  Verifying...")
        ok = mod_common.remote_pinned_state(CONF_PATH, PINS) == "stock"
        print(f"  plugins.conf now: {'stock' if ok else 'NOT the stock file'}")
    if not ok:
        return unconfirmed(run)

    print("\n[9] Restarting the camera service and checking it...")
    healthy = mod_common.restart_camera_service_and_check(init_checks=True)
    if not healthy:
        print("  WARNING: the camera service did not pass the check on the stock file.")
        note = mod_common.service_note(pid_before)
        if note:
            print(note)
        print("  The file is verified stock, so the cause is elsewhere. Power-cycle the")
        print("  camera and check live view.")

    print("\n[10] Finalizing...")
    check_line = ("The camera service restarted on the stock file and passed its check."
                  if healthy else "The camera service did not pass its check (see the WARNING above).")
    if state == "modded":
        what = ["security_verify_enable changed from 0 to 1."]
    else:
        what = ["plugins.conf is the stock file again (security_verify_enable=1). Its other",
                f"changes are removed; the file as found is at {CONF_FOUND}."]
    return 0, ["", "=" * 50, "RESTORE COMPLETE", "=" * 50] + what + [
        check_line, "Verify:", "  - ProRes RAW on CFexpress should require PROSSD"]


def unconfirmed(run):
    """After a failed write, or an error once a write may have run: what is
    plugins.conf now? Returns (exit code, lines)."""
    state = mod_common.remote_pinned_state(CONF_PATH, PINS)
    found = run.get("found")
    if found is not None and mod_common._adb_sha256(CONF_PATH) == mod_common._local_sha256(found):
        print(f"ERROR: the stock file could not be written. plugins.conf is unchanged ({state}).")
        return 1, []
    print(f"ERROR: plugins.conf could not be confirmed after the write (it reads as: {state}).")
    print("  Do NOT power-cycle. Reconnect and run this script again:")
    print(f"    {ME}")
    return 3, []


def on_unexpected(error, run):
    print(f"\nUnexpected error: {error!r}")
    if not run.get("written"):
        return 1, ["", "Nothing was changed."]
    try:
        if mod_common.remote_pinned_state(CONF_PATH, PINS) == "stock":
            print("  plugins.conf is the stock file. The run stopped early (see the error above).")
            return 1, []
        return unconfirmed(run)
    except Exception as e:
        print(f"  Its state could not be read: {e!r}")
        print("  Do NOT power-cycle. Reconnect and run this script again.")
        return 3, []


def main():
    parser = argparse.ArgumentParser(
        description="Restore PROSSD verification")
    parser.add_argument("--port", help="Serial port (auto-detected if omitted)")
    parser.add_argument("--verbose", action="store_true",
                        help="Show DUSS protocol debug output")
    parser.add_argument("--manual", action="store_true",
                        help="Manual TetherKit/ADB setup (multi-terminal)")
    parser.add_argument("--tetherkit-bin", help="Path to tetherkit-cli binary")
    parser.add_argument("--replace-with-stock", action="store_true",
                        help="If plugins.conf is neither the stock file nor the modded "
                             "one, replace the whole file with the stock file (from "
                             "/data/plugins.conf.bak or this Mac's copy, SHA256-checked). "
                             "This also removes its other changes. Build 17995 only")
    args = parser.parse_args()
    mod_common.VERBOSE = args.verbose
    mod_common.require_root()            # also with --manual

    log_path = setup_logging(__file__)
    print("DJI Ronin 4D — Restore PROSSD verification")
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

    # The mod was verified on one firmware build only. A restore writes only
    # the stock file, checked by SHA256, so another build is a warning.
    if not mod_common.check_firmware_build(refuse=False):
        return 1
    # From here to the end the script is not to be cut off: a write and the
    # remount to read-only must finish. Ctrl-C, a closed terminal and a kill
    # are ignored from this point on.
    mod_common.protect_writes()

    print("\n[4] Checking dm-verity state...")
    if not adb_check_voff():
        print("ERROR: VOFF not present. Cannot write to /system.")
        return 1

    # From the remount on, every path ends with /system synced and read-only.
    run = {}
    try:
        rc, tail = restore(args, run)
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
