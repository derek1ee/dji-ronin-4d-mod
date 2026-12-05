#!/usr/bin/env python3
"""Undo apply_open_gate_playback.py: put the three stock files back.

Restores
  /system/lib64/libOmxVideoGdcPyramidGen.so
  /system/lib64/camera/plugins/stream_group/libdcam_stream_group.so
  /system/etc/iq/hg330_imx410_config.bin
to the stock files, verified by SHA256 on the camera.

It needs neither a running camera service nor the backups. Stock bytes come
from the backup on /data when its SHA256 is the stock one. Otherwise they are
rebuilt from the file on the camera: each library patch is a fixed byte table
and the IQ change is a delta, and all are exactly reversible. Each file is
replaced as a whole by stage-and-rename, the libraries first.

On a camera that runs another firmware build, a file that is not this fix's
own version is left alone.

It leaves the backups on /data. It does not touch the GUI patch or the
sensor-mode change; those have their own restore commands and can be undone
before or after this one.

Uses the same Phase 1 (RCAM) + Phase 2 (ADB) pipeline.

Usage:
  sudo $(which python3) scripts/restore_open_gate_playback.py [--port /dev/cu.usbmodemXXXX]
"""
import argparse
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mod_common
from mod_common import setup_logging, adb_remount_rw

# Shared with the apply script so the two can never disagree. This is a
# one-way import: apply_open_gate_playback does not import this module.
import apply_open_gate_playback as _apply
from apply_open_gate_playback import (
    add_session_arguments, start_session, load_iq_delta, make_targets,
    fill_versions, check_file_meta, restart_daemon_and_check, finalize_system,
)


def stock_from_backup(target):
    """Stock bytes from the /data backup, or None if it is absent or not stock."""
    if mod_common._adb_sha256(target.backup) != target.sha["stock"]:
        return None
    data = mod_common.adb_pull_bytes(target.backup, f"{target.name} backup")
    if data is None or _apply._sha256(data) != target.sha["stock"]:
        return None
    return data


def restore_target(target, delta, same_build):
    """Make one file stock. Returns 'stock', 'restored', 'foreign' or 'failed'.

    'foreign': the file is neither version of this fix and the camera runs
    another firmware build. It is left alone. The stock bytes this script
    knows belong to one build only; after a firmware update they must not be
    written over the new firmware's file, even from a backup.
    """
    have = target.remote_state()
    if have == "stock":
        print(f"  {target.name}: already stock")
        return "stock" if check_file_meta(target.path) else "failed"
    if have == "unknown" and not same_build:
        print(f"  {target.name}: left alone - not this fix's file, and the "
              "firmware build is not the one the fix was made for")
        return "foreign"

    current = mod_common.adb_pull_bytes(target.path, target.name)
    if current is None:
        return "failed"
    stock = stock_from_backup(target)
    if stock is not None:
        print(f"  {target.name}: using the backup {target.backup}")
    elif ((delta is not None or target.table is not None)
          and fill_versions(target, current, delta) == "new"):
        stock = target.data["stock"]
        print(f"  {target.name}: no usable backup; stock file rebuilt from "
              "the installed one")
    else:
        # Last source: the copy saved on this Mac (same firmware build only,
        # and only if it is the stock file by SHA256).
        stock = mod_common.local_backup_load(target.path, target.sha["stock"])
        if stock is not None:
            print(f"  {target.name}: using the copy saved on this Mac "
                  "(SHA256 verified, same firmware build)")
    if stock is None:
        print(f"  {target.name}: FAIL - {target.path} is not this fix's file and "
              f"there is no stock backup at {target.backup}.")
        print("    Nothing was written. A DJI Assistant firmware update to a "
              "different version rewrites /system.")
        return "failed"

    if not mod_common.adb_replace_system_file(target.path, current, stock,
                                              f"{target.name} -> stock"):
        return "failed"
    if target.remote_state() != "stock":
        print(f"  {target.name}: FAIL - not stock after the replacement")
        return "failed"
    return "restored"


def main():
    parser = argparse.ArgumentParser(
        description="Restore the stock files changed by the open-gate playback fix")
    add_session_arguments(parser)
    args = parser.parse_args()
    mod_common.VERBOSE = args.verbose

    # A missing delta file is tolerated: the backup may be enough.
    delta = load_iq_delta()
    mod_common.require_root()            # also with --manual

    log_path = setup_logging(__file__)
    print("DJI Ronin 4D — Restore stock files (open-gate playback fix)")
    if log_path:
        print(f"Log file: {log_path}")

    if not start_session(args):
        return 1

    rc, build = mod_common.adb_shell("getprop ro.build.display.id")
    same_build = rc == 0 and build.strip() == _apply.EXPECTED_BUILD

    # From the first write to the end, an interrupt, a closed terminal or a
    # kill must not stop the restore between two files, and a failed print
    # must not either.
    _apply.safe_output()
    _apply.set_signals(signal.SIG_IGN)

    print("\n[5] Remounting /system read-write...")
    if not adb_remount_rw():
        print("ERROR: Failed to remount /system read-write.")
        return 1

    print("\n[6] Restoring (libraries first, then the IQ file)...")
    results = []
    for target in reversed(make_targets()):
        results.append(restore_target(target, delta, same_build))
    if "failed" in results:
        finalize_system()
        print("\nERROR: Restore incomplete. Do NOT power-cycle until all files")
        print("are stock. Fix the cause above and run this script again.")
        return 1
    if "foreign" in results:
        finalize_system()
        print("\nNothing to restore for the file(s) left alone above: this camera")
        print(f"runs firmware build '{build.strip() or 'unreadable'}',")
        print("not the build the fix was made for. A firmware update to another")
        print("version replaces all three files, which removes the fix.")
        if "restored" in results:
            print("What was restored above is stock again; restart the camera to load it.")
        return 1

    if "restored" in results:
        print("\n[7] Restarting the camera service...")
        if not restart_daemon_and_check():
            print("  WARNING: the camera service did not pass the check on the stock")
            print("  files. The files are verified stock, so the cause is elsewhere.")
            print("  Power-cycle the camera and check live view.")
    else:
        print("\n[7] Nothing was changed; the camera service was left running.")

    print("\n[8] Finalizing...")
    finalize_system()

    print("\n" + "=" * 60)
    print("STOCK FILES IN PLACE (open-gate playback fix removed)")
    print("=" * 60)
    print("All three files match the stock SHA256 on the camera.")
    print("Open-gate clips will again fail to play on the camera.")
    print(f"Backups kept: {_apply.IQ_BACKUP}")
    print(f"              {_apply.LIB_BACKUP}")
    print(f"              {_apply.GDC_BACKUP}")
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
