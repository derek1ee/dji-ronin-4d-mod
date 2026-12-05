#!/usr/bin/env python3
"""Restore dji_gui_lcd to stock, whatever patch set (if any) is installed.

It does not need to know which patch set was applied: it keys only on the
stock SHA256.

Preferred source is the hard link /system/bin/dji_gui_lcd.stock left by the
apply script: it is renamed back over the target (atomic, keeps the label).
Otherwise the copy in /data/dji_gui_lcd.stock is staged in /system/bin, given
the stock owner, mode and SELinux label, verified, and renamed into place.
A plain cp over the target fails with text-file-busy while the GUI runs, and
never repairs a wrong label. Also repairs a stock binary with a wrong label.
Uses the same Phase 1 (RCAM) + Phase 2 (ADB) pipeline.

Usage:
  sudo $(which python3) scripts/restore_gui_open_gate.py [--port /dev/cu.usbmodemXXXX]
"""
import argparse
import hashlib
import os
import random
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mod_common
from mod_common import (
    setup_logging, log_environment, log_camera_info,
    find_serial_ports,
    rcam_prep_auto, wait_for_network_after_rcam,
    setup_network, connect_adb, check_camera_prepared, check_selinux_permissive,
    adb_remount_rw, adb_check_voff, adb_shell,
)
# Shared with the apply script so the two can never disagree. This is a
# one-way import: apply_gui_open_gate does not import this module.
import apply_gui_open_gate as _apply
from apply_gui_open_gate import (
    remote_sha256, fix_metadata, install_staged, relabel_and_verify,
    rollback_to_stock_link, restart_and_check, finalize_system,
)

GUI_PATH = _apply.GUI_PATH                # /system/bin/dji_gui_lcd
GUI_BACKUP = _apply.GUI_BACKUP            # /data/dji_gui_lcd.stock
GUI_STAGED = _apply.GUI_STAGED            # /system/bin/dji_gui_lcd.new
GUI_STOCK_LINK = _apply.GUI_STOCK_LINK    # /system/bin/dji_gui_lcd.stock
SELINUX_CTX = _apply.SELINUX_CTX          # u:object_r:dji_services_exec:s0
STOCK_SHA256 = _apply.STOCK_SHA256


def _exists(path):
    rc, out = adb_shell(f"[ -e {path} ] && echo exists", timeout=10)
    return rc == 0 and "exists" in out


def restore_binary():
    """Put the stock binary at GUI_PATH with the correct label. Returns bool."""
    if remote_sha256(GUI_PATH) == STOCK_SHA256:
        print("  Installed binary is already stock; checking owner, mode and label.")
        if not relabel_and_verify(GUI_PATH, STOCK_SHA256):
            return False
        # Target is verified stock, so the rollback link is redundant.
        adb_shell(f"rm -f {GUI_STOCK_LINK}", timeout=10)
        return True

    if _exists(GUI_STOCK_LINK):
        if remote_sha256(GUI_STOCK_LINK) == STOCK_SHA256:
            print(f"  Using rollback link {GUI_STOCK_LINK}...")
            if rollback_to_stock_link():
                return True
            print("  Rollback link failed, falling back to /data backup.")
        else:
            print("  Rollback link does not match stock SHA256, ignoring it.")

    if not _exists(GUI_BACKUP):
        print(f"  Backup not found at {GUI_BACKUP}.")
    elif remote_sha256(GUI_BACKUP) != STOCK_SHA256:
        print(f"  {GUI_BACKUP} does not match the stock SHA256; not used.")
    else:
        print(f"  Staging {GUI_BACKUP} as {GUI_STAGED}...")
        try:
            rc, out = adb_shell(f"cp {GUI_BACKUP} {GUI_STAGED}", timeout=120)
            if rc != 0:
                print(f"  Stage: FAIL - {out}")
                return False
            if not fix_metadata(GUI_STAGED):
                return False
            return install_staged(STOCK_SHA256)
        finally:
            adb_shell(f"rm -f {GUI_STAGED}", timeout=10)

    # Neither camera-side copy can be used. Two more sources, both checked
    # against the stock SHA256 before anything is written.
    print("  Trying to rebuild the stock binary from the installed one...")
    stock = rebuild_stock_from_installed()
    if stock is None:
        stock = mod_common.local_backup_load(GUI_PATH, STOCK_SHA256)
        if stock is not None:
            print("  Using the copy saved on this Mac (SHA256 verified, same firmware build).")
    if stock is None:
        print("  ERROR: no verified stock binary is available from any source.")
        return False
    return install_from_host(stock)


def rebuild_stock_from_installed():
    """Stock binary rebuilt by reversing a known patch set, or None.

    The installed binary is pulled. For each patch set in the apply script's
    table: if every entry's offset holds that entry's patched bytes, the
    original bytes are written back. A result counts only if its SHA256 is the
    stock one, so at most one set can match and nothing else is ever returned.
    """
    rc, out, local, folder = mod_common.pull_private(GUI_PATH, timeout=180,
                                                     run=_apply._adb_cmd)
    try:
        if rc != 0:
            print(f"  Pull: FAIL - {out}")
            return None
        with open(local, "rb") as f:
            data = f.read()
    finally:
        mod_common.remove_private_folder(folder)
    for name, patch_set in _apply.PATCH_SETS.items():
        patches = patch_set["patches"]
        if not all(data[p["offset"]:p["offset"] + 4] == p["patched"] for p in patches):
            continue
        candidate = bytearray(data)
        for p in patches:
            candidate[p["offset"]:p["offset"] + 4] = p["original"]
        if hashlib.sha256(candidate).hexdigest() == STOCK_SHA256:
            print(f"  The installed binary is stock plus the patch set '{name}'; "
                  "rebuilt (SHA256 verified).")
            return bytes(candidate)
    print("  The installed binary is not stock plus one known patch set; no rebuild.")
    return None


def install_from_host(stock):
    """Push verified stock bytes as the staged file and install them."""
    if hashlib.sha256(stock).hexdigest() != STOCK_SHA256:
        print("  ERROR: refusing to write a file that is not the stock binary.")
        return False
    rc, out = adb_shell("df -k /system", timeout=10)
    fields = out.splitlines()[-1].split() if rc == 0 and out else []
    if len(fields) >= 4 and fields[3].isdigit() and int(fields[3]) < 50 * 1024:
        print(f"  ERROR: only {int(fields[3]) // 1024} MB free on /system; need 50 MB.")
        return False
    fd, local = tempfile.mkstemp(prefix="ronin4d_gui_")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(stock)
        print(f"  Pushing the stock binary to {GUI_STAGED}...")
        rc, out = _apply._adb_cmd(["push", local, GUI_STAGED], timeout=180)
        if rc != 0:
            print(f"  Push: FAIL - {out}")
            return False
        if not fix_metadata(GUI_STAGED):
            return False
        return install_staged(STOCK_SHA256, len(stock))
    finally:
        adb_shell(f"rm -f {GUI_STAGED}", timeout=10)
        if os.path.exists(local):
            os.unlink(local)


def main():
    parser = argparse.ArgumentParser(
        description="Restore stock dji_gui_lcd (remove any GUI patch set)")
    parser.add_argument("--port", help="Serial port (auto-detected if omitted)")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--manual", action="store_true")
    parser.add_argument("--tetherkit-bin", help="Path to tetherkit-cli binary")
    args = parser.parse_args()
    mod_common.VERBOSE = args.verbose
    mod_common.require_root()            # also with --manual

    log_path = setup_logging(__file__)
    print("DJI Ronin 4D — Restore Stock GUI (remove any GUI patch set)")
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

    if not check_selinux_permissive():
        return 1

    print("\n[4] Checking dm-verity state...")
    if not adb_check_voff():
        print("ERROR: VOFF not present. Cannot remount /system.")
        print("  If the camera was reinstalled with DJI Assistant there is nothing to")
        print(f"  restore. Otherwise prepare it first: {mod_common.PREPARE_COMMAND}")
        return 1

    # From the first write to the end, an interrupt, a closed terminal or a
    # kill must not stop the restore (for example between the rename and the
    # GUI restart), and a failed print must not either.
    mod_common.protect_writes()

    print("\n[5] Remounting /system read-write...")
    if not adb_remount_rw():
        print("ERROR: Failed to remount /system read-write.")
        return 1

    print("\n[6] Restoring stock dji_gui_lcd...")
    if not restore_binary():
        print("ERROR: Restore failed. Do NOT power-cycle the camera.")
        print("  No source gave a verified stock binary: not the rollback link, not")
        print("  " + GUI_BACKUP + ", not a rebuild from the installed binary, and")
        print("  not a copy on this Mac. Push a stock dji_gui_lcd to " + GUI_BACKUP)
        print("  and run this script again, or reinstall the firmware with DJI")
        print("  Assistant (a different version, then the wanted one).")
        return 1
    print("  Restore: OK")

    print("\n[7] Restarting GUI...")
    if not restart_and_check(STOCK_SHA256):
        print("ERROR: Stock binary is installed and labelled correctly, but the")
        print("  GUI did not pass its checks. See the failed checks above.")
        return 1

    print("\n[8] Finalizing...")
    finalize_system()

    print("\n" + "=" * 50)
    print("STOCK GUI RESTORED")
    print("=" * 50)
    print("The stock dji_gui_lcd is installed, verified and running; any GUI patch")
    print("set is gone.")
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
