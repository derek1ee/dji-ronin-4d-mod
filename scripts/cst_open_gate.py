#!/usr/bin/env python3
"""Let the camera daemon accept open gate (6008x4016 at 24 fps).

DJI ships two open-gate sensor modes for the X9-6K in a list the daemon does
not use (other_id in /system/etc/imx410_hg330.conf). The daemon only accepts
modes listed in video_id; anything else is rejected with "not support mode
profile".

DEFAULT: move the two modes, and nothing else.
  - /system/etc/imx410_hg330.conf: video_6008x4016_2400_wide_10bit_yuv422 and
    video_6008x4016_2400_wide_raw move from other_id to video_id.
  This is all the touchscreen route needs (apply_gui_open_gate.py adds Open
  Gate to the camera's menus). The script checks the file first, backs it up
  to /data, replaces it by stage-and-rename, and asks for a power cycle. Run
  again, it reports that the modes are already moved and changes nothing.

--cst: also switch the camera into open gate with DJI's headless test tool
dji_cst, which is on the camera at /system/bin/dji_cst. This is a developer
check of the daemon; the touchscreen route does not need it. It uses the same
Binder call the GUI uses (camera_set_video_format). It additionally:
  - adds four Binder service names to /system/etc/selinux/plat_service_contexts
    as dji_service, so that the test tool can reach them. This file must keep
    the label service_contexts_file; servicemanager reads it at boot. The
    first --cst run stops after this change with exit code 2 and asks for a
    power cycle;
  - copies og_cases.json to /data (mode-switch sequences; the script runs only
    those without a Record step);
  - restarts the camera daemon and runs the dji_cst case, which leaves the
    camera in open gate.

--restore undoes whichever of the two /system changes it finds, and removes
/data/og_cases.json. It needs neither dji_cst nor the service-contexts change.

Both /system files are replaced by stage-and-rename: the new file is staged
next to the original, given its owner, mode and SELinux label, verified, then
renamed into place.

Prerequisite on a fresh camera: run prepare_camera.py first (or the first run
of apply_config_mod.py). It writes the dm-verity VOFF magic; power-cycle
afterwards. This script does not write VOFF.

Requires: Python 3, pyserial, adb, TetherKit.

Usage:
  sudo $(which python3) scripts/cst_open_gate.py                # move the modes
  sudo $(which python3) scripts/cst_open_gate.py --restore      # undo
  sudo $(which python3) scripts/cst_open_gate.py --cst [--mode raw|422hq]
"""
import argparse
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mod_common
from mod_common import (
    find_serial_port, open_serial, rcam_prep,
    setup_network, connect_adb, check_camera_prepared, check_selinux_permissive,
    adb_remount_rw, adb_check_voff, adb_backup_file, adb_backup_state,
    adb_pull_bytes, adb_replace_system_file, _adb_sha256,
    adb_shell, ADB_TARGET,
)

CST_CASES = {
    "raw": "og_proresraw_hq_6K_3x2_p24",
    "422hq": "og_prores_422hq_6K_3x2_p24",
}

IMX410_CONF_PATH = "/system/etc/imx410_hg330.conf"
IMX410_CONF_BACKUP = "/data/imx410_hg330.conf.bak"
OG_CASES_LOCAL = str(Path(__file__).resolve().parent / "og_cases.json")
OG_CASES_REMOTE = "/data/og_cases.json"
SERVICE_CONTEXTS_PATH = "/system/etc/selinux/plat_service_contexts"
SERVICE_CONTEXTS_BACKUP = "/data/plat_service_contexts.bak"
# plat_file_contexts: /system/etc/selinux/plat_service_contexts
SERVICE_CONTEXTS_CTX = "u:object_r:service_contexts_file:s0"

OG_YUV = "video_6008x4016_2400_wide_10bit_yuv422"
OG_RAW = "video_6008x4016_2400_wide_raw"


_adb_cmd = mod_common._adb_cmd   # timeout- and OSError-safe


def check_open_gate_in_video_id():
    """Check if open gate modes are in video_id (required for CST).

    Scans from line 1 to the other_id line, excluding the mode definition
    sections later in the file which also contain '6008x4016'.
    """
    rc, out = adb_shell(
        f"sed -n '1,/^[[:space:]]*other_id/p' {IMX410_CONF_PATH} | grep -c '6008x4016'")
    in_video = rc == 0 and out.strip() != "0"
    print(f"  Open gate in video_id: {'YES' if in_video else 'NO (needs config mod)'}")
    return in_video


def verify_config_mod():
    """Verify open gate is in video_id AND absent from other_id.

    Anchors on the other_id line to bound both checks. The mode definition
    sections ([video_6008x4016_*:basic] etc.) also contain '6008x4016' but
    are excluded by the sed range stopping at the first [section] header.
    """
    rc, out = adb_shell(
        f"sed -n '1,/^[[:space:]]*other_id/p' {IMX410_CONF_PATH} | grep -c '6008x4016'")
    in_video = rc == 0 and out.strip() != "0"
    print(f"  Open gate in video_id: {'YES' if in_video else 'NO'}")

    rc, out = adb_shell(
        f"sed -n '/^[[:space:]]*other_id/,/^\\[/p' {IMX410_CONF_PATH} | grep -c '6008x4016'")
    in_other = rc == 0 and out.strip() != "0"
    print(f"  Open gate in other_id: {'NO (correct)' if not in_other else 'YES (still there!)'}")

    return in_video and not in_other


_VIDEO_ID_LAST = b"12000_narrow_12bit_yuv4444"
_OTHER_ID_LAST = b"2397_normal_10bit_yuv422_f2f"
_OG_MARK = b"6008x4016_2400_wide"
_HEAD_LINES = 50   # the [group_id] lists end well before this line


def _indent(line):
    return line[:len(line) - len(line.lstrip(b" \t"))]


def conf_move_to_video_id(data, quiet=False):
    """imx410 conf: move the two open gate modes from other_id to video_id.

    Pure function on the file's bytes. Returns the new bytes, or None (after
    printing why, unless quiet) if the file does not have the expected layout.
    """
    say = (lambda *a: None) if quiet else print
    lines = data.splitlines(keepends=True)
    head = lines[:_HEAD_LINES]
    other = [i for i, l in enumerate(head) if l.lstrip().startswith(b"other_id")]
    last = [i for i, l in enumerate(head) if _VIDEO_ID_LAST in l]
    og = [i for i, l in enumerate(head) if _OG_MARK in l]
    f2f = [i for i, l in enumerate(head) if _OTHER_ID_LAST in l]
    if len(other) != 1 or len(last) != 1 or len(f2f) != 1 or len(og) != 2:
        say("  FAIL: imx410 conf does not have the expected group_id layout "
            f"(other_id {len(other)}, video_id end {len(last)}, f2f {len(f2f)}, "
            f"open gate lines {len(og)})")
        return None
    if not (last[0] < other[0] <= f2f[0] and og == [f2f[0] + 1, f2f[0] + 2]):
        say("  FAIL: open gate modes are not the last two entries of other_id")
        return None
    for i in reversed(og):
        del lines[i]
    lines[f2f[0]] = lines[f2f[0]].rstrip().rstrip(b"\\").rstrip().rstrip(b",") + b"\n"
    v = last[0]
    indent = _indent(lines[v])
    lines[v] = lines[v].rstrip() + b", \\\n"
    lines.insert(v + 1, indent + OG_YUV.encode() + b", \\\n")
    lines.insert(v + 2, indent + OG_RAW.encode() + b"\n")
    return b"".join(lines)


def conf_move_to_other_id(data, quiet=False):
    """Exact inverse of conf_move_to_video_id(). Returns bytes or None."""
    say = (lambda *a: None) if quiet else print
    lines = data.splitlines(keepends=True)
    head = lines[:_HEAD_LINES]
    other = [i for i, l in enumerate(head) if l.lstrip().startswith(b"other_id")]
    last = [i for i, l in enumerate(head) if _VIDEO_ID_LAST in l]
    og = [i for i, l in enumerate(head) if _OG_MARK in l]
    f2f = [i for i, l in enumerate(head) if _OTHER_ID_LAST in l]
    if len(other) != 1 or len(last) != 1 or len(f2f) != 1 or len(og) != 2:
        say("  FAIL: imx410 conf does not have the expected group_id layout")
        return None
    if not (og == [last[0] + 1, last[0] + 2] and og[1] < other[0] <= f2f[0]):
        say("  FAIL: open gate modes are not the last two entries of video_id")
        return None
    f = f2f[0]
    indent = _indent(lines[f])
    lines[f] = lines[f].rstrip() + b", \\\n"
    lines.insert(f + 1, indent + OG_YUV.encode() + b", \\\n")
    lines.insert(f + 2, indent + OG_RAW.encode() + b"\n")
    for i in reversed(og):
        del lines[i]
    v = last[0]
    lines[v] = lines[v].rstrip().rstrip(b"\\").rstrip().rstrip(b",") + b"\n"
    return b"".join(lines)


def conf_state(data):
    """Where the two open gate modes are: 'stock', 'moved' or 'unknown'.

    'stock': last two entries of other_id, and the move is exactly reversible.
    'moved': last two entries of video_id, and the move back is exactly
    reversible. Anything else is 'unknown' and is never edited.
    """
    after = conf_move_to_video_id(data, quiet=True)
    if after is not None and conf_move_to_other_id(after, quiet=True) == data:
        return "stock"
    before = conf_move_to_other_id(data, quiet=True)
    if before is not None and conf_move_to_video_id(before, quiet=True) == data:
        return "moved"
    return "unknown"


def apply_config_mod():
    """Move open gate from other_id to video_id, by stage-and-rename."""
    before = adb_pull_bytes(IMX410_CONF_PATH, "Config mod")
    if before is None:
        return False
    after = conf_move_to_video_id(before)
    if after is None:
        return False
    # The edit must be exactly reversible, or it touched something unexpected.
    if conf_move_to_other_id(after) != before:
        print("  FAIL: config edit is not exactly reversible on this file; not applying it")
        return False

    # Keep-first, but only a backup stamped for the running firmware build
    # counts; one from an older firmware is set aside and replaced. The live
    # file is unmodified by this mod at this point (checked by the caller).
    if not adb_backup_file(IMX410_CONF_PATH, IMX410_CONF_BACKUP,
                           "Backup imx410 conf", keep_current=True):
        print(f"  FAIL: Backup not confirmed at {IMX410_CONF_BACKUP}")
        return False
    mod_common.local_backup_save(IMX410_CONF_PATH, before)
    return adb_replace_system_file(IMX410_CONF_PATH, before, after,
                                   "Config mod (open gate -> video_id)")


def restore_config_mod():
    """Move open gate back to other_id, by stage-and-rename. Returns bool."""
    before = adb_pull_bytes(IMX410_CONF_PATH, "Config restore")
    if before is None:
        return False
    after = conf_move_to_other_id(before)
    if after is None:
        return False
    if conf_move_to_video_id(after) != before:
        print("  FAIL: config edit is not exactly reversible on this file; not applying it")
        return False
    # Informational cross-check against the stamped backup, when there is one
    # for this firmware build. Other mods also edit this file, so a difference
    # is reported, not treated as an error.
    if adb_backup_state(IMX410_CONF_BACKUP) == "current":
        same = _adb_sha256(IMX410_CONF_BACKUP) == mod_common._local_sha256(after)
        print(f"  Result {'matches' if same else 'differs from'} the stamped backup "
              f"{IMX410_CONF_BACKUP}")
    return adb_replace_system_file(IMX410_CONF_PATH, before, after,
                                   "Config restore (open gate -> other_id)")


CST_BINDER_SERVICES = [
    "camera_manager",
    "storage_manager",
    "media_file_mgr_server_cfcard",
    "media_file_mgr_server_ssd",
]


def check_selinux_service_context():
    """Check if all CST Binder services have correct SELinux service type.

    su:s0 can only find dji_service typed services (not default_android_service).
    CST needs camera_manager, storage_manager, and media_file_mgr_server_cfcard.
    The media_file_mgr name is dynamic: media_file_mgr_server_%s (storage device name).
    """
    missing = []
    for svc in CST_BINDER_SERVICES:
        rc, out = adb_shell(f"grep -c '{svc}' {SERVICE_CONTEXTS_PATH}")
        has_entry = rc == 0 and out.strip() != "0"
        if has_entry:
            _, entry = adb_shell(f"grep '{svc}' {SERVICE_CONTEXTS_PATH}")
            print(f"  {svc}: {entry.strip()}")
        else:
            missing.append(svc)
            print(f"  {svc}: MISSING (will fall to default_android_service)")
    if missing:
        print(f"  su:s0 cannot find default_android_service — SELinux will block CST")
    return len(missing) == 0


def _service_line(svc):
    padding = " " * max(1, 42 - len(svc))
    return f"{svc}{padding}u:object_r:dji_service:s0\n".encode()


def _service_present(data, svc):
    """Same test the camera-side check uses: the name appears anywhere."""
    return svc.encode() in data


def contexts_add_services(data):
    """plat_service_contexts with the missing CST services appended.

    Pure function. Returns (new bytes, list of names added).
    """
    added = [svc for svc in CST_BINDER_SERVICES if not _service_present(data, svc)]
    new = data if (not data or data.endswith(b"\n")) else data + b"\n"
    for svc in added:
        new += _service_line(svc)
    return new, added


def contexts_remove_services(data):
    """Remove the lines contexts_add_services() appended. Pure function.

    Only the run of such lines at the very end of the file is removed, which
    is where an append puts them. An identical line anywhere else was not
    appended by this script (a firmware could ship one) and is left alone.
    """
    ours = {_service_line(svc) for svc in CST_BINDER_SERVICES}
    lines = data.splitlines(keepends=True)
    kept = len(lines)
    while kept and lines[kept - 1] in ours:
        kept -= 1
    return b"".join(lines[:kept]), len(lines) - kept


def apply_selinux_fix():
    """Add all missing CST Binder services as dji_service to plat_service_contexts.

    su:s0 has: (allow su dji_service (service_manager (add find)))
    Requires reboot — servicemanager loads contexts at startup.
    The file is replaced by stage-and-rename and must keep the label
    service_contexts_file; with any other label servicemanager cannot read it.
    """
    before = adb_pull_bytes(SERVICE_CONTEXTS_PATH, "Service contexts")
    if before is None:
        return False
    after, added = contexts_add_services(before)
    if not added:
        print("  All CST services already present")
        return True
    base = before if before.endswith(b"\n") else before + b"\n"
    if after != base + b"".join(_service_line(svc) for svc in added):
        print("  FAIL: service contexts edit is not a pure append; not applying it")
        return False

    if len(added) == len(CST_BINDER_SERVICES):
        # None of our entries is present, so the live file is a valid original.
        # Keep-first: only a backup stamped for the running firmware build
        # counts; a stale one is set aside and replaced.
        if not adb_backup_file(SERVICE_CONTEXTS_PATH, SERVICE_CONTEXTS_BACKUP,
                               "Backup service contexts", keep_current=True):
            print(f"  FAIL: Backup not confirmed at {SERVICE_CONTEXTS_BACKUP}")
            return False
        mod_common.local_backup_save(SERVICE_CONTEXTS_PATH, before)
    else:
        print("  Some CST entries are already present; not taking a backup of a "
              "partly modified file.")

    if not adb_replace_system_file(SERVICE_CONTEXTS_PATH, before, after,
                                   "Service contexts", expected_ctx=SERVICE_CONTEXTS_CTX):
        return False
    print(f"  Added {len(added)} service(s) as dji_service: {', '.join(added)}")
    return True


def restore_selinux_fix():
    """Remove the entries apply_selinux_fix() added. Returns (ok, changed)."""
    before = adb_pull_bytes(SERVICE_CONTEXTS_PATH, "Service contexts restore")
    if before is None:
        return False, False
    after, removed = contexts_remove_services(before)
    if not removed:
        print("  No CST entries in service contexts. Nothing to remove.")
        return True, False
    ok = adb_replace_system_file(SERVICE_CONTEXTS_PATH, before, after,
                                 "Service contexts restore",
                                 expected_ctx=SERVICE_CONTEXTS_CTX)
    if ok:
        print(f"  Removed {removed} CST entr{'y' if removed == 1 else 'ies'}")
    return ok, ok


def reboot_camera():
    """Instruct user to power-cycle the camera.

    adb shell reboot is unreliable over network ADB — connection drops before
    the reboot command executes. Manual power cycle is more reliable.
    """
    print("\n  *** MANUAL REBOOT REQUIRED ***")
    print("  SELinux service_contexts changed — servicemanager loads at boot.")
    print("  Please power-cycle the camera now.")
    print("  (The fix is written to disk and will persist across reboots.)")
    print("  Then run: sudo $(which python3) scripts/cst_open_gate.py --cst")
    print("  To undo it later: sudo $(which python3) scripts/cst_open_gate.py --restore")
    return False


def check_cst_exists():
    """Verify dji_cst binary exists on camera."""
    rc, out = adb_shell("test -f /system/bin/dji_cst && echo exists")
    ok = "exists" in (out or "")
    print(f"  /system/bin/dji_cst: {'found' if ok else 'NOT FOUND'}")
    return ok


def check_camera_service_running():
    """Check if camera daemon is running (CST connects to it as a client)."""
    rc, out = adb_shell("pidof dji_camera3")
    pid = out.strip() if rc == 0 else ""
    running = bool(pid)
    print(f"  dji_camera3: {'running (PID ' + pid + ')' if running else 'NOT RUNNING'}")
    return running


def restart_camera_service():
    """Restart camera daemon via init property (the blessed path).

    Uses setprop dji.camera_service 0->1 transition, which triggers
    init to stop and restart the service, ensuring clean Binder
    re-registration of camera_manager.
    """
    rc, old_pid = adb_shell("pidof dji_camera3")
    old_pid = old_pid.strip() if rc == 0 else ""

    print("  Stopping camera service (setprop dji.camera_service 0)...")
    try:
        adb_shell("setprop dji.camera_service 0")
        time.sleep(3)

        if old_pid:
            rc, mid_pid = adb_shell("pidof dji_camera3")
            mid_pid = mid_pid.strip() if rc == 0 else ""
            if mid_pid == old_pid:
                print(f"  WARNING: daemon PID {old_pid} still alive after stop, waiting...")
                time.sleep(3)
    finally:
        # A stopped service is always started again, whatever happened above.
        # The command goes first: nothing that could fail may come before it.
        adb_shell("setprop dji.camera_service 1")
        print("  Starting camera service (setprop dji.camera_service 1)...")
    time.sleep(5)

    if not check_camera_service_running():
        print("  Waiting longer for daemon...")
        time.sleep(5)
        if not check_camera_service_running():
            return False

    rc, new_pid = adb_shell("pidof dji_camera3")
    new_pid = new_pid.strip() if rc == 0 else ""
    if old_pid and new_pid == old_pid:
        print(f"  ERROR: daemon PID unchanged ({old_pid}) — restart failed")
        return False
    if old_pid and new_pid:
        print(f"  Daemon PID changed: {old_pid} -> {new_pid}")

    # Non-fatal diagnostic: service list uses non-blocking checkService which
    # gives false negatives. CST's getService blocks/retries ~5s, so we don't
    # gate on this — just log what we see.
    time.sleep(5)
    for svc in CST_BINDER_SERVICES:
        rc, out = adb_shell(f"service check {svc} 2>/dev/null")
        found = rc == 0 and "not found" not in (out or "").lower()
        status = out.strip() if found else "not visible"
        print(f"  {svc}: {status}")
    print("  (service check gives false negatives for su:s0 — CST retries internally)")
    return True


def push_cases_file():
    """Push custom CST cases-file to camera."""
    if not os.path.exists(OG_CASES_LOCAL):
        print(f"  FAIL: {OG_CASES_LOCAL} not found")
        return False
    rc, out = _adb_cmd(["push", OG_CASES_LOCAL, OG_CASES_REMOTE])
    if rc != 0:
        print(f"  Push cases-file: FAIL - {out}")
        return False
    print(f"  Pushed {OG_CASES_REMOTE}")
    return True


def run_cst_case(case_name, timeout=60):
    """Run a single dji_cst test case. Returns (success, output)."""
    print(f"\n  Running: dji_cst -m {case_name}")
    print(f"  Cases file: {OG_CASES_REMOTE}")
    print(f"  (timeout: {timeout}s)")

    # Do not clear the log buffer: a live trace capture may be reading it.
    # Mark the camera's clock instead and read only what is logged after it.
    rc, marker = adb_shell("date '+%m-%d %H:%M:%S.000'", timeout=10)
    marker = marker.strip()
    if rc != 0 or not re.fullmatch(r"\d\d-\d\d \d\d:\d\d:\d\d\.000", marker):
        print("  Could not read the camera clock; clearing the log buffer instead.")
        marker = ""
        adb_shell("logcat -c")
    logcat_dump = f"logcat -d -t '{marker}'" if marker else "logcat -d"

    # -d cst: log strategy, -f: force mode
    # -m (not -c): -c is for legacy/built-in cases, -m is for JSON sequence cases
    rc, out = adb_shell(
        f"LD_PRELOAD=libdcam_hook.so dji_cst"
        f" -d cst -f"
        f" --cases-file {OG_CASES_REMOTE}"
        f" -m {case_name} 2>&1",
        timeout=timeout,
    )
    print(f"  Exit code: {rc}")
    if out:
        for line in out.strip().splitlines()[-20:]:
            print(f"    {line}")

    time.sleep(2)

    _, logs = adb_shell(
        f"{logcat_dump} 2>/dev/null | grep -ivE 'adbd.*subprocess' | grep -iE "
        "'cst.*result|cst.*fail|cst.*pass|cst.*error|"
        "set_video_format|set_mode_profile|US_V_FORMAT|6008x4016|3x2|"
        "switch.*mode|mode.*switch|format.*set|mode_profile|"
        "not.support.*mode|camera_manager' "
        "2>/dev/null | tail -40",
        timeout=15,
    )
    if logs:
        print(f"\n  Logcat:")
        for line in logs.strip().splitlines():
            print(f"    {line}")
    else:
        print("\n  No relevant logcat messages")

    out_lower = (out or "").lower()
    if "cst_camdev_init failed" in out_lower or "camera_manager_create fail" in out_lower:
        if "init storage manager fail" in out_lower:
            print("\n  >>> CST INIT FAILED: storage_manager Binder lookup failed (SELinux)")
        elif "media_file_mgr" in out_lower:
            print("\n  >>> CST INIT FAILED: media_file_mgr Binder lookup failed (SELinux)")
        else:
            print("\n  >>> CST INIT FAILED: could not connect to camera daemon via Binder")
        return False, out

    if "invalid test case" in out_lower:
        print("\n  >>> INVALID TEST CASE: case name not found in cases-file sequences")
        return False, out

    success = rc == 0
    mode_switched = False
    if logs:
        logs_lower = logs.lower()
        if "mode_profile" in logs_lower and "success" in logs_lower:
            mode_switched = True
        if "set_mode_profile success" in logs_lower:
            mode_switched = True
        if "not support mode profile" in logs_lower:
            print("\n  >>> MODE REJECTED: profile not in supported list")
            print("  >>> Check that open gate is in video_id (config mod applied)")
            return False, out
        if "cst_rlt" in logs_lower and "pass" in logs_lower:
            success = True

    return success or mode_switched, out


def _print_voff_missing():
    print("ERROR: VOFF not present, so /system cannot be made writable.")
    print("  On a camera that has not been modded before, run")
    print(f"    {mod_common.PREPARE_COMMAND}")
    print("  once (it writes VOFF and asks for a power-cycle), power-cycle the")
    print("  camera, then run this script again.")


def finalize_system():
    """Flush and return /system to read-only. Not fatal if the remount fails."""
    adb_shell("sync", timeout=60)
    rc, out = adb_shell("mount -o remount,ro /system", timeout=20)
    if rc == 0:
        print("  /system: synced, read-only")
    else:
        print(f"  /system: synced; remount read-only failed ({out})")


def read_state():
    """Read both files (read-only). Returns (conf state, CST entries, cases) or None.

    conf state: 'stock', 'moved' or 'unknown' (see conf_state).
    CST entries: how many of this script's service-contexts lines are at the
    end of plat_service_contexts (0 to 4).
    cases: True if /data/og_cases.json exists.
    """
    conf = adb_pull_bytes(IMX410_CONF_PATH, "Read imx410 conf")
    if conf is None:
        return None
    contexts = adb_pull_bytes(SERVICE_CONTEXTS_PATH, "Read service contexts")
    if contexts is None:
        return None
    rc, out = adb_shell(f"[ -f {OG_CASES_REMOTE} ] && echo exists || echo absent")
    answer = out.strip()
    if rc != 0 or answer not in ("exists", "absent"):
        print(f"  Could not check {OG_CASES_REMOTE}")
        return None
    state = conf_state(conf)
    _, entries = contexts_remove_services(contexts)
    where = {"stock": "other_id (stock)", "moved": "video_id (moved)",
             "unknown": "NOT in the expected place"}[state]
    print(f"  Open gate modes: {where}")
    print(f"  CST service entries in service contexts: {entries} of "
          f"{len(CST_BINDER_SERVICES)}")
    print(f"  {OG_CASES_REMOTE}: {'present' if answer == 'exists' else 'absent'}")
    return state, entries, answer == "exists"


def run_modes_only(desqueeze_confirmed=False):
    """Default route: move the two modes to video_id and change nothing else."""
    print("\n[4] Reading the camera's files (read-only)...")
    found = read_state()
    if found is None:
        print("ERROR: Could not read the camera's files. Nothing was changed.")
        return 1
    state, entries, _ = found
    if state == "unknown":
        print("ERROR: imx410_hg330.conf does not have the layout this script knows")
        print("  (another firmware version, or an edit made by hand). Nothing was changed.")
        return 1
    if state == "moved":
        print("\n" + "=" * 50)
        print("ALREADY APPLIED: the open gate modes are in video_id")
        print("=" * 50)
        print("Nothing was changed. If the camera has not been power-cycled since")
        print("the modes were moved, power-cycle it now.")
        if entries:
            print("Note: the dji_cst service entries are also present. The touchscreen")
            print("route does not need them. To remove them: run --restore, power-cycle,")
            print("then run this script again without options.")
        return 0

    if not mod_common.check_head_for_apply():
        return 1
    if not mod_common.check_desqueeze_for_apply(desqueeze_confirmed):
        return 1
    print("\n[5] Checking dm-verity state...")
    if not adb_check_voff():
        _print_voff_missing()
        return 1
    # From the first write to the end: not to be cut off (see mod_common).
    mod_common.protect_writes()
    print("\n[6] Remounting /system read-write...")
    if not adb_remount_rw():
        print("ERROR: Failed to remount /system read-write.")
        return 1
    print("\n[7] Moving the open gate modes to video_id...")
    ok = apply_config_mod()
    if ok:
        after = adb_pull_bytes(IMX410_CONF_PATH, "Verify imx410 conf")
        ok = after is not None and conf_state(after) == "moved"
    finalize_system()
    if not ok:
        print("ERROR: The mode move failed or did not verify. The file was not")
        print("  replaced unless a line above says so.")
        print("  To undo: sudo $(which python3) scripts/cst_open_gate.py --restore")
        return 1

    print("\n" + "=" * 50)
    print("OPEN GATE MODES MOVED TO video_id")
    print("=" * 50)
    print("Power-cycle the camera now, so the daemon loads the new mode list.")
    print("Nothing else was changed. Next: sudo $(which python3) scripts/apply_gui_open_gate.py")
    print("(see 'Open gate' in the instructions).")
    print(f"Backup: {IMX410_CONF_BACKUP}")
    print("To undo: sudo $(which python3) scripts/cst_open_gate.py --restore")
    return 0


def run_restore():
    """Undo whichever of this script's changes are present."""
    print("\n[4] Reading the camera's files (read-only)...")
    found = read_state()
    if found is None:
        print("ERROR: Could not read the camera's files. Nothing was changed.")
        return 1
    state, entries, cases = found
    if state == "unknown":
        print("  The imx410 conf is not in a layout this script knows; it is left alone.")

    # From the first write to the end: not to be cut off between the two file
    # replacements or before /system is read-only again (see mod_common).
    mod_common.protect_writes()
    conf_changed = ctx_changed = False
    if state == "moved" or entries:
        print("\n[5] Checking dm-verity state...")
        if not adb_check_voff():
            print("ERROR: VOFF not present, so /system cannot be made writable.")
            print("  With dm-verity active /system cannot carry these changes; if the")
            print("  camera was reinstalled with DJI Assistant there is nothing to undo.")
            return 1
        print("\n[6] Remounting /system read-write...")
        if not adb_remount_rw():
            print("ERROR: Failed to remount /system read-write.")
            return 1

        if state == "moved":
            print("\n[7] Restoring imx410 conf (open gate -> other_id)...")
            ok = restore_config_mod()
            if ok:
                after = adb_pull_bytes(IMX410_CONF_PATH, "Verify imx410 conf")
                ok = after is not None and conf_state(after) == "stock"
            if not ok:
                finalize_system()
                print("ERROR: Config restore failed or did not verify. The file was "
                      "not replaced unless a line above says so.")
                return 1
            conf_changed = True

        if entries:
            print("\n[8] Removing CST entries from service contexts...")
            ok, ctx_changed = restore_selinux_fix()
            if not ok:
                finalize_system()
                print("ERROR: Service contexts restore failed. The file was not "
                      "replaced unless a line above says so.")
                return 1
        finalize_system()

    cases_removed = False
    if cases:
        adb_shell(f"rm -f {OG_CASES_REMOTE}")
        rc, out = adb_shell(f"[ -f {OG_CASES_REMOTE} ] && echo exists || echo absent")
        cases_removed = rc == 0 and out.strip() == "absent"
        print(f"  {OG_CASES_REMOTE}: {'removed' if cases_removed else 'could NOT be removed'}")

    print("\n" + "=" * 50)
    print("OPEN GATE /SYSTEM CHANGES RESTORED" if (conf_changed or ctx_changed)
          else "NOTHING TO RESTORE ON /system")
    print("=" * 50)
    if conf_changed or ctx_changed:
        print("Power-cycle the camera so the daemon and servicemanager load the")
        print("restored files. If the camera was left in open gate, the daemon")
        print("falls back to a supported format on that boot.")
    print("Not removed: the backups under /data.")
    return 0


def main():
    parser = argparse.ArgumentParser(
        description="Move DJI's two open gate sensor modes into the list the "
                    "camera daemon uses (default), undo that (--restore), or "
                    "also switch into open gate with dji_cst (--cst)")
    parser.add_argument("--port", help="Serial port (auto-detected if omitted)")
    parser.add_argument("--restore", action="store_true",
                        help="Undo whichever of this script's changes are present")
    parser.add_argument("--cst", action="store_true",
                        help="Developer check: also add the service-contexts "
                             "entries, copy og_cases.json and run dji_cst")
    parser.add_argument("--mode", choices=["raw", "422hq"],
                        help="With --cst: raw (ProRes RAW HQ, default) or "
                             "422hq (ProRes 422HQ)")
    parser.add_argument("--no-config-mod", action="store_true",
                        help="With --cst: do not move the modes; test dji_cst "
                             "connectivity only")
    parser.add_argument("--verbose", action="store_true",
                        help="Show DUSS protocol debug output")
    mod_common.add_desqueeze_argument(parser)
    args = parser.parse_args()
    mod_common.VERBOSE = args.verbose

    # Decide before touching the camera or asking for sudo.
    if args.restore and args.cst:
        parser.error("--restore and --cst cannot be used together")
    if (args.mode or args.no_config_mod) and not args.cst:
        parser.error("--mode and --no-config-mod apply only with --cst")
    mod_common.require_root()

    case_name = CST_CASES[args.mode or "raw"]
    log_path = mod_common.setup_logging(__file__)
    print("DJI Ronin 4D - Open gate sensor modes")
    if log_path:
        print(f"Log file: {log_path}")
    if not mod_common.check_dependencies():
        return 1
    if args.restore:
        print("Mode: restore")
    elif args.cst:
        print(f"Mode: dji_cst check, case {case_name}")
    else:
        print("Mode: move the open gate modes to video_id (nothing else)")

    # --- Phase 1: RCAM + network setup ---
    print("\n[1] Setting up network...")
    network_up = setup_network()

    need_rcam = True
    if network_up:
        print("\n[2] Checking for existing session...")
        if check_camera_prepared():
            need_rcam = False

    if need_rcam:
        if not network_up:
            print("  RNDIS not available yet — will retry after RCAM.\n")
        port = args.port or find_serial_port()
        if not port:
            print("ERROR: No serial port found.")
            return 1
        print(f"  Serial port: {port}")
        sp = open_serial(port)
        seq = random.randint(10000, 60000)
        try:
            ok, seq = rcam_prep(sp, seq)
            if not ok:
                return 1
        finally:
            sp.close()

        if network_up:
            mod_common.wait_for_network_after_rcam()
        else:
            print("\n  Waiting for RNDIS to enumerate...")
            for attempt in range(4):
                if attempt > 0:
                    print(f"  RNDIS not ready, retrying ({attempt}/3)...")
                    time.sleep(5)
                if setup_network():
                    break
            else:
                print("  ERROR: Network setup failed after RCAM.")
                return 1

        print("\n[3] Connecting ADB...")
        if not connect_adb(fresh_server=True):
            print("  ERROR: Could not connect ADB.")
            return 1
    else:
        print("  Previous session active.")

    # Gate every branch above: /system writes need SELinux Permissive.
    if not check_selinux_permissive():
        return 1

    if args.restore:
        return run_restore()
    if not args.cst:
        return run_modes_only(args.desqueeze_off_confirmed)

    # --- Phase 2 (--cst only): Verify prerequisites ---
    print("\n" + "=" * 50)
    print("PHASE 2: Verify prerequisites")
    print("=" * 50)

    print("\n[4] Checking dji_cst binary...")
    if not check_cst_exists():
        print("ERROR: dji_cst not found on camera.")
        return 1

    print("\n[5] Checking camera daemon...")
    if not check_camera_service_running():
        print("  Daemon not running, starting via setprop...")
        adb_shell("setprop dji.camera_service 1")
        time.sleep(5)
        if not check_camera_service_running():
            print("ERROR: Camera daemon not running and could not start it.")
            return 1

    need_restart = False
    if not mod_common.check_head_for_apply():
        return 1
    if not mod_common.check_desqueeze_for_apply(args.desqueeze_off_confirmed):
        return 1

    # From the first possible write to the end: not to be cut off between a
    # file replacement and its verification, or with the camera service
    # stopped (see mod_common). The dji_cst run below has its own time limit.
    mod_common.protect_writes()

    print("\n[6] Checking open gate config...")
    if args.no_config_mod:
        print("  --no-config-mod: skipping config check (testing CST connectivity only)")
    elif not check_open_gate_in_video_id():
        print("  Applying config mod (open gate -> video_id)...")
        if not adb_check_voff():
            _print_voff_missing()
            return 1
        if not adb_remount_rw():
            print("ERROR: Failed to remount /system read-write.")
            return 1
        if not apply_config_mod():
            print("ERROR: Config mod failed.")
            return 1
        if not verify_config_mod():
            print("ERROR: Config mod verification failed.")
            print("  To undo: sudo $(which python3) scripts/cst_open_gate.py --restore")
            return 1
        need_restart = True
    else:
        rc, _ = adb_shell(f"test -f {IMX410_CONF_BACKUP}")
        if rc == 0:
            print("  Config mod already applied. Will restart daemon to ensure it's loaded.")
            need_restart = True

    need_reboot = False

    print("\n[7] Checking SELinux service contexts for CST Binder services...")
    if not check_selinux_service_context():
        print("  Applying SELinux fix (adding missing services as dji_service)...")
        if not adb_check_voff():
            _print_voff_missing()
            return 1
        if not adb_remount_rw():
            print("ERROR: Failed to remount /system read-write.")
            return 1
        if not apply_selinux_fix():
            print("ERROR: SELinux fix failed.")
            return 1
        if not check_selinux_service_context():
            print("ERROR: SELinux fix verification failed.")
            print("  To undo: sudo $(which python3) scripts/cst_open_gate.py --restore")
            return 1
        need_reboot = True

    print("\n[8] Pushing custom CST cases-file...")
    if not push_cases_file():
        print("ERROR: Could not push cases-file to camera.")
        return 1

    # --- Phase 2b: Reboot or restart camera service ---
    if need_reboot:
        print("\n[9] Camera reboot needed...")
        reboot_camera()
        return 2
    elif need_restart:
        print("\n[9] Restarting camera daemon (loading new config)...")
        if not restart_camera_service():
            print("ERROR: Daemon did not restart.")
            return 1
    else:
        print("\n[9] Cycling camera service for clean Binder registration...")
        adb_shell("setprop dji.dsp_service 0")
        time.sleep(2)
        if not restart_camera_service():
            print("ERROR: Camera service restart failed.")
            return 1

    # --- Phase 3: Run CST test case ---
    print("\n" + "=" * 50)
    print("PHASE 3: Run CST open gate test case")
    print("=" * 50)

    success, output = run_cst_case(case_name, timeout=60)

    if success:
        print("\n" + "=" * 50)
        print("CST CASE COMPLETED")
        print("=" * 50)
        print(f"Case: {case_name}")
        print("\nCheck camera display for 6008x4016 / 3:2 framing.")
        return 0

    # --- CST case reported failure ---
    print("\n" + "=" * 50)
    print("CST CASE RESULT: CHECK OUTPUT ABOVE")
    print("=" * 50)
    print(f"Case: {case_name}")
    print("\nDiagnostic commands:")
    print(f"  adb shell service list | grep camera")
    print(f"  adb shell logcat -d | grep -iE 'cst|format|mode|6008|3x2|profile'")
    print(f"  adb shell logcat -d | grep -iE 'camera_manager|add_to_service|ServiceManager'")

    return 1


if __name__ == "__main__":
    sys.exit(main())
