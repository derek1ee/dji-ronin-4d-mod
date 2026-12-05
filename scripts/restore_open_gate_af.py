#!/usr/bin/env python3
"""Undo apply_open_gate_af.py: put the stock vision size (1280x854) back.

Restores
  /system/etc/imx410_hg330.conf         the two open-gate vision lines
  /system/lib64/camera/plugins/hal/libdcam_cam_info_e2_hg330_native.so
to their stock contents, verified on the camera.

It needs neither a running camera service nor the backups:

  - The conf is never copied back from a backup. Its two lines are set back
    in the file that is on the camera now, so a later change to that file
    (the open-gate mode move of cst_open_gate.py, in either direction) is
    kept.
  - The library's stock bytes are rebuilt from the installed file: the
    patch is a fixed byte table and exactly reversible. If the installed
    file is not this fix's, the backup on /data is used, and only when its
    SHA256 is the stock one.

Each file is replaced as a whole by stage-and-rename, the conf first.

On a camera that runs another firmware build, a file that is not this fix's
own version is left alone.

It leaves the backups on /data. It does not touch the open-gate mode move,
the GUI patch or the playback fix; those have their own restore commands and
can be undone before or after this one.

Usage:
  sudo $(which python3) scripts/restore_open_gate_af.py [--port /dev/cu.usbmodemXXXX]
"""
import argparse
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mod_common
from mod_common import setup_logging, adb_remount_rw

# Shared with the apply script so the two can never disagree (one-way import).
import apply_open_gate_af as af
from apply_open_gate_af import pb


def restore_hal(target, same_build):
    """Make the library stock. Returns 'stock', 'restored', 'foreign' or 'failed'."""
    have = target.remote_state()
    if have == "stock":
        print(f"  {target.name}: already stock")
        return "stock" if pb.check_file_meta(target.path) else "failed"
    if have == "unknown" and not same_build:
        print(f"  {target.name}: left alone - not this fix's file, and the "
              "firmware build is not the one the fix was made for")
        return "foreign"

    current = mod_common.adb_pull_bytes(target.path, target.name)
    if current is None:
        return "failed"
    if have == "new" and target.fill(current) == "new":
        stock = target.data["stock"]                 # rebuilt, SHA256-checked
        print(f"  {target.name}: stock file rebuilt from the installed one")
    else:
        # Not this fix's file, on the firmware build the fix was made for:
        # only a backup that is the stock file by SHA256 can be used.
        stock = None
        source = "camera"
        if mod_common._adb_sha256(target.backup) == target.sha["stock"]:
            stock = mod_common.adb_pull_bytes(target.backup, f"{target.name} backup")
            if stock is not None and af._sha256(stock) != target.sha["stock"]:
                stock = None
        if stock is None:
            # Last source: the copy saved on this Mac (same firmware build
            # only, and only if it is the stock file by SHA256).
            stock = mod_common.local_backup_load(target.path, target.sha["stock"])
            if stock is not None:
                print(f"  {target.name}: not this fix's file; using the copy saved on "
                      "this Mac (SHA256 verified, same firmware build)")
                source = "mac"
        if stock is None:
            print(f"  {target.name}: FAIL - {target.path} is neither the stock file "
                  f"nor this fix's file, and there is no stock backup at {target.backup}.")
            print("    Nothing was written.")
            return "failed"
        if source != "mac":
            print(f"  {target.name}: not this fix's file; using the backup {target.backup}")
    if not mod_common.adb_replace_system_file(target.path, current, stock,
                                              f"{target.name} -> stock"):
        return "failed"
    if target.remote_state() != "stock" or not pb.check_file_meta(target.path):
        print(f"  {target.name}: FAIL - not stock after the replacement")
        return "failed"
    return "restored"


def restore_conf(target, same_build):
    """Set the two vision lines back. Same return values as restore_hal."""
    current = mod_common.adb_pull_bytes(target.path, target.name)
    if current is None:
        return "failed"
    state = af.conf_af_state(current)
    known = af.conf_is_known(current)
    if state == "stock":
        print(f"  {target.name}: vision lines already stock")
        return "stock" if pb.check_file_meta(target.path) else "failed"
    if state == "unknown" or (not known and not same_build):
        if not same_build:
            print(f"  {target.name}: left alone - not this fix's lines, and the "
                  "firmware build is not the one the fix was made for")
            return "foreign"
        print(f"  {target.name}: FAIL - the two open-gate vision lines are not "
              f"both {af.NEW_SIZE[0]},{af.NEW_SIZE[1]} (found "
              f"{af.conf_vision_sizes(current)}). Nothing was written.")
        return "failed"
    if not known:
        print(f"  {target.name}: the file differs from the stock conf in more than")
        print("    this fix and the mode move. Only the two vision lines are set back.")
    target.fill(current, need_known=False)
    if not mod_common.adb_replace_system_file(target.path, current, target.data["stock"],
                                              f"{target.name} -> stock vision lines"):
        return "failed"
    if target.remote_state() != "stock" or not pb.check_file_meta(target.path):
        print(f"  {target.name}: FAIL - not as expected after the replacement")
        return "failed"
    return "restored"


def main():
    parser = argparse.ArgumentParser(
        description="Restore the stock files changed by the open-gate autofocus fix")
    pb.add_session_arguments(parser)
    args = parser.parse_args()
    mod_common.VERBOSE = args.verbose
    mod_common.require_root()            # also with --manual

    log_path = setup_logging(__file__)
    print("DJI Ronin 4D — Restore stock files (open-gate autofocus fix)")
    if log_path:
        print(f"Log file: {log_path}")

    if not pb.start_session(args):
        return 1

    rc, build = mod_common.adb_shell("getprop ro.build.display.id")
    same_build = rc == 0 and build.strip() == af.EXPECTED_BUILD

    # From the first write to the end, an interrupt, a closed terminal or a
    # kill must not stop the restore between the two files, and a failed print
    # must not either.
    af.safe_output()
    af._signals(signal.SIG_IGN)

    print("\n[5] Remounting /system read-write...")
    if not adb_remount_rw():
        print("ERROR: Failed to remount /system read-write.")
        return 1

    print("\n[6] Restoring (conf first, then the library)...")
    hal, conf = af.make_targets()
    # Both are always attempted: one failure must not leave the other undone.
    results = [restore_conf(conf, same_build), restore_hal(hal, same_build)]
    if "failed" in results:
        pb.finalize_system()
        print("\nERROR: Restore incomplete. Do NOT power-cycle until both files")
        print("are stock. Fix the cause above and run this script again.")
        return 1
    if "foreign" in results:
        pb.finalize_system()
        print("\nNothing to restore for the file(s) left alone above: this camera")
        print(f"runs firmware build '{build.strip() or 'unreadable'}',")
        print("not the build the fix was made for. A firmware update to another")
        print("version replaces both files, which removes the fix.")
        if "restored" in results:
            print("What was restored above is stock again; restart the camera to load it.")
        return 1

    if "restored" in results:
        print("\n[7] Restarting the camera service...")
        if not pb.restart_daemon_and_check():
            print("  WARNING: the camera service did not pass the check on the stock")
            print("  files. The files are verified stock, so the cause is elsewhere.")
            print("  Power-cycle the camera and check live view.")
    else:
        print("\n[7] Nothing was changed; the camera service was left running.")

    print("\n[8] Finalizing...")
    pb.finalize_system()

    print("\n" + "=" * 60)
    print("STOCK VISION SIZE IN PLACE (open-gate autofocus fix removed)")
    print("=" * 60)
    print("The library matches the stock SHA256 and both conf lines are 1280,854.")
    print("LiDAR autofocus will again not work in open gate.")
    print(f"Backups kept: {af.HAL_BACKUP}")
    print(f"              {af.CONF_BACKUP}")
    return 0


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
