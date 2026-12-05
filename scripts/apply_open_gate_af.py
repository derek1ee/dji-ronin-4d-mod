#!/usr/bin/env python3
"""Make LiDAR autofocus work in open gate (6K 3:2, 6008x4016).

EXPERIMENTAL. Requires --experimental. Verified on one camera on 2026-11-29
(X9-6K, firmware 01.05.1802): autofocus, AMF and tap to focus in open gate at
24.00 and 23.976, and 7 power cycles into open gate. Not verified: the 8K
head, and the YUV (422) open-gate mode.

Why autofocus fails on stock firmware: in open gate the camera sends the
LiDAR (ToF) module a 1280x854 "vision" frame of the picture. The module
returns no depth for a frame of that size, so autofocus has no distance.
Every other mode sends at most 1280x720.

What this script changes: the vision frame in open gate becomes 1024x684, a
true 3:2 frame the module answers. The size is stored in two files, which
must agree (with only one changed, the camera service stops when open gate
is selected):

  1. /system/lib64/camera/plugins/hal/libdcam_cam_info_e2_hg330_native.so
     The vision size in the four open-gate records of the 6K sensor head:
     8 data bytes each, no code. (HAL_PATCH.)
  2. /system/etc/imx410_hg330.conf
     "res = 1280,854" -> "res = 1024,684" in the vision sections of the two
     open-gate mode groups (RAW and YUV). Two lines, nothing else.

Only open gate is affected. The recorded picture is not changed.

How it is done:

  - Read-only checks first: firmware build, both files, and two libraries
    the fix relies on, by SHA256. The conf is checked by content: with this
    fix's two lines and the open-gate mode move (cst_open_gate.py) undone it
    must be the stock file. Any mismatch: nothing is changed.
  - Stamped keep-first backups on /data. Each file is replaced as a whole by
    stage-and-rename, the library first.
  - The camera service is restarted and checked, and you are asked to
    confirm the live picture, then to select Open Gate and confirm the
    picture again. If the service is not healthy, or you answer no, or you
    do not answer, both stock versions are put back in the same run.
  - If the run is interrupted, run it again or run restore_open_gate_af.py
    BEFORE you power-cycle the camera.

This fix and cst_open_gate.py edit different lines of the same conf and can
be applied and restored in any order. The usual order: cst_open_gate.py
(power-cycle), then this script. Without the mode move this fix is inert.

The camera must not be recording or playing a clip when you run this: the
camera service is restarted, and the live picture goes away for some seconds.

Display desqueeze must be off. On one camera (2026-12-04), with display
desqueeze on (1.33x), the camera service restarted at this script's Open Gate
check, and the script put the stock files back. With it off, the same run
completed. The cause is not known. So the script reads the camera's saved
setting before any change and stops while it is on (as do the other
open-gate install scripts; see mod_common.check_desqueeze_for_apply).

Requires: Python 3.6+, pyserial, adb, TetherKit (see requirements.txt).
Prerequisite: the camera must be prepared once (prepare_camera.py, or the
first run of apply_config_mod.py): VOFF written, then a power cycle.

Usage:
  sudo $(which python3) scripts/apply_open_gate_af.py --experimental
  sudo $(which python3) scripts/restore_open_gate_af.py        # back to stock
"""
import argparse
import re
import select
import signal
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mod_common
from mod_common import setup_logging, adb_remount_rw

# Session start, service restart and file checks are shared with the playback
# fix so that the scripts cannot drift apart. One-way imports.
import apply_open_gate_playback as pb
import cst_open_gate as cst

EXPECTED_BUILD = pb.EXPECTED_BUILD

# Not changed by this script. The fix relies on how they behave: the first
# applies the record's size to the video port, the second sends the frame to
# the LiDAR module as width x height x 1.5 bytes with no line padding (which
# is why the new width is a multiple of the conf's 256 alignment).
REQUIRED_UNCHANGED = {
    "/system/lib64/libduml_hal_cam.so":
        "5858246a219da5d316e645ed0125fa24863a12ff5ae9572cbf92c54490c99878",
    "/system/lib64/camera/plugins/disp/libdcam_disp_e2_pcie.so":
        "e4c73de8d5e501236b6686d1b49a1cec95a183aa12ca64556963bdc88504aff7",
}

STOCK_SIZE = (1280, 854)
NEW_SIZE = (1024, 684)

HAL_PATH = "/system/lib64/camera/plugins/hal/libdcam_cam_info_e2_hg330_native.so"
HAL_BACKUP = "/data/libdcam_cam_info_e2_hg330_native.so.stock"
HAL_STOCK_SHA256 = "daf18f5675e1e9ec32d5dd59eb2e16850696ff50e43422fd12ca9f2ad278d5df"
HAL_NEW_SHA256 = "ece9af71cf5bcd3ad91ab2e1e4307b6ede0f0c8a7a3bfae0b6a6426a3a1f43f0"

# The 6K head's topology records are an array at file offset 0x966a0, 0x5e8
# bytes each; the vision size (width, height) is at +0x5c4 of a record.
_REC_BASE, _REC_SIZE, _VISION_AT = 0x966A0, 0x5E8, 0x5C4
_OPEN_GATE_RECORDS = (
    (0, "TPLG_CFG_IMX410_VIDEO_6008x4016_2400_OPENGATE (YUV)"),
    (1, "TPLG_CFG_IMX410_VIDEO_RAW_6008x4016_2400_OPENGATE"),
    (32, "TPLG_CFG_IMX410_VIDEO_RAW_VO_6008x4016_2397_OPENGATE"),
    (33, "TPLG_CFG_IMX410_VIDEO_RAW_VO_6008x4016_2400_OPENGATE"),
)
# (file offset, stock bytes, new bytes, meaning)
HAL_PATCH = [
    (_REC_BASE + index * _REC_SIZE + _VISION_AT,
     struct.pack("<II", *STOCK_SIZE), struct.pack("<II", *NEW_SIZE),
     f"record {index}, {name}: vision 1280x854 -> 1024x684")
    for index, name in _OPEN_GATE_RECORDS
]

CONF_PATH = cst.IMX410_CONF_PATH
CONF_BACKUP = "/data/imx410_hg330.conf.before_af"
# The stock conf: open-gate modes in other_id, vision lines 1280,854.
CONF_STOCK_SHA256 = "0358762b39ec10c8439b22690f9eeb6b17e8a1fea7bff5495796f4ca4f70c8eb"
CONF_SECTIONS = (b"[video_6008x4016_2400_wide_10bit_yuv422:vision]",
                 b"[video_6008x4016_2400_wide_raw:vision]")
_RES_LINE = re.compile(rb"^([ \t]*)res = (\d+),(\d+)([ \t]*\r?\n)$")


def _sha256(data):
    return pb._sha256(data)


# --- The conf edit (pure functions on the file's bytes) ---------------------

def _res_lines(lines):
    """Line numbers of the two vision `res` lines, or None if the layout is
    not the expected one (each section once, `res` as its first line)."""
    found = []
    for section in CONF_SECTIONS:
        at = [i for i, l in enumerate(lines) if l.strip() == section]
        if len(at) != 1 or at[0] + 1 >= len(lines):
            return None
        if not _RES_LINE.match(lines[at[0] + 1]):
            return None
        found.append(at[0] + 1)
    return found


def conf_vision_sizes(data):
    """((w, h), (w, h)) for the YUV and RAW open-gate vision lines, or None."""
    lines = data.splitlines(keepends=True)
    at = _res_lines(lines)
    if at is None:
        return None
    return tuple((int(m.group(2)), int(m.group(3)))
                 for m in (_RES_LINE.match(lines[i]) for i in at))


def conf_set_vision(data, size):
    """The conf with both vision lines set to size, or None. Only those two
    lines change; indentation and line endings are kept."""
    lines = data.splitlines(keepends=True)
    at = _res_lines(lines)
    if at is None:
        return None
    for i in at:
        m = _RES_LINE.match(lines[i])
        lines[i] = m.group(1) + b"res = %d,%d" % tuple(size) + m.group(4)
    return b"".join(lines)


def conf_af_state(data):
    """'stock' (both lines 1280,854), 'new' (both 1024,684) or 'unknown'.

    'stock' and 'new' also require that the edit to the other state and back
    gives the same bytes. Anything else is never edited."""
    sizes = conf_vision_sizes(data)
    for state, here, there in (("stock", STOCK_SIZE, NEW_SIZE),
                               ("new", NEW_SIZE, STOCK_SIZE)):
        if sizes == (here, here):
            other = conf_set_vision(data, there)
            if other is not None and conf_set_vision(other, here) == data:
                return state
    return "unknown"


def conf_is_known(data):
    """True if the conf is the stock file apart from this fix's two lines and
    the open-gate mode move of cst_open_gate.py."""
    if conf_af_state(data) == "unknown":
        return False
    base = conf_set_vision(data, STOCK_SIZE)
    modes = cst.conf_state(base)
    if modes == "moved":
        base = cst.conf_move_to_other_id(base, quiet=True)
    return modes != "unknown" and base is not None and _sha256(base) == CONF_STOCK_SHA256


# --- Targets ----------------------------------------------------------------

class ConfTarget:
    """The conf. Its two versions depend on the file found on the camera
    (the open-gate modes may or may not have been moved), so their SHA256s
    are worked out when it is read."""

    name, path, backup, table = "sensor conf", CONF_PATH, CONF_BACKUP, None

    def __init__(self):
        self.sha = {"stock": None, "new": None}
        self.data = {"stock": None, "new": None}

    def remote_state(self):
        digest = mod_common._adb_sha256(self.path)
        for state, sha in self.sha.items():
            if digest and digest == sha:
                return state
        return "unknown"

    def fill(self, data, need_known=True):
        """Given the file as pulled, derive both versions. Returns its state."""
        state = conf_af_state(data)
        if state == "unknown" or (need_known and not conf_is_known(data)):
            return "unknown"
        other = "new" if state == "stock" else "stock"
        self.data[state] = data
        self.data[other] = conf_set_vision(data, NEW_SIZE if other == "new" else STOCK_SIZE)
        self.sha = {k: _sha256(v) for k, v in self.data.items()}
        return state


class HalTarget(pb.Target):
    def __init__(self):
        super().__init__("HAL library", HAL_PATH, HAL_BACKUP,
                         HAL_STOCK_SHA256, HAL_NEW_SHA256, HAL_PATCH)

    def fill(self, data, need_known=True):
        return pb.fill_versions(self, data, None)


def make_targets():
    # Install order: library, then conf. Restore order: the reverse. The
    # service is not restarted between the two, so it never starts on a
    # mismatched pair unless a run is cut off there.
    return [HalTarget(), ConfTarget()]


def set_target(target, want):
    """Make the camera's file the 'stock' or 'new' version. True if it is."""
    have = target.remote_state()
    if have == want:
        print(f"  {target.name}: already {want}")
        return pb.check_file_meta(target.path)
    if have == "unknown":
        print(f"  {target.name}: FAIL - {target.path} is neither the stock nor "
              "the new file; not touched")
        return False
    ok = mod_common.adb_replace_system_file(
        target.path, target.data[have], target.data[want],
        f"{target.name} -> {want}")
    return ok and target.remote_state() == want and pb.check_file_meta(target.path)


# --- Pre-checks (read-only) -------------------------------------------------

def precheck_environment():
    ok = True
    rc, build = mod_common.adb_shell("getprop ro.build.display.id")
    build = build.strip()
    good = rc == 0 and build == EXPECTED_BUILD
    print(f"  Firmware build: {'OK' if good else 'MISMATCH'} ({build or 'unreadable'})")
    ok = ok and good
    for path, want in REQUIRED_UNCHANGED.items():
        got = mod_common._adb_sha256(path)
        good = got == want
        print(f"  {path}: {'OK' if good else 'MISMATCH'}"
              f"{'' if good else ' (' + (got or 'unreadable') + ')'}")
        ok = ok and good
    if not ok:
        print("  This camera's firmware is not the one the fix was made for.")
    return ok


def read_targets(targets):
    """Pull both files and work out their states. Returns the states or None."""
    states = []
    for t in targets:
        if not pb.check_file_meta(t.path):
            return None
        data = mod_common.adb_pull_bytes(t.path, t.name)
        if data is None:
            return None
        state = t.fill(data)
        print(f"  {t.name}: {state}")
        if state == "unknown":
            print(f"    {t.path} is neither the stock file nor this fix's file.")
            return None
        states.append(state)
    return states


# --- Asking the person at the camera ----------------------------------------

def ask_yes(lines, timeout=180):
    """Ask a yes/no question. Anything but a clear yes is no, also no answer.

    No other program may be reading the terminal while this waits. (A
    long-running `adb shell` started without stdin redirected reads the
    terminal too and takes the keys; this script starts none.)
    """
    print()
    for line in lines:
        print(f"  {line}")
    sys.stdout.write(f"  Type y and Enter for yes, n for no "
                     f"(no answer in {timeout} s counts as no): ")
    sys.stdout.flush()
    try:
        stdin = sys.__stdin__
        if stdin.isatty():
            import termios
            termios.tcflush(stdin.fileno(), termios.TCIFLUSH)
        ready, _, _ = select.select([stdin], [], [], timeout)
        answer = stdin.readline().strip().lower() if ready else ""
    except Exception:
        answer = ""
    print(f"\n  Answer: {answer or '(none)'}")
    return answer in ("y", "yes")


def check_on_camera(modes_moved):
    """Health check on the new files. Returns True only if all of it passes."""
    if not pb.restart_daemon_and_check():
        return False
    if not ask_yes(["Look at the camera's touchscreen now.",
                    "Is the live picture showing, as it normally does?"]):
        print("  Live picture not confirmed.")
        return False
    if not modes_moved:
        print("  The open-gate modes are not in the camera's mode list")
        print("  (cst_open_gate.py), so open gate cannot be checked now.")
        return True
    pid, tombstones = pb._daemon_pid(), pb._tombstones()
    yes = ask_yes(["Now set the image area to Open Gate on the camera (if it is",
                   "already in Open Gate, switch to Full Frame and back).",
                   "Is the live picture showing in Open Gate?"])
    same = pb._daemon_pid() == pid and pb._tombstones() == tombstones
    if not same:
        print("  The camera service restarted or crashed during the open-gate check.")
    elif not yes:
        print("  Open-gate picture not confirmed.")
    return yes and same


# --- Rollback ---------------------------------------------------------------

def roll_back(targets):
    """Put both stock versions back and restart the service. True if stock."""
    print("\n[!] Rolling back to the stock files...")
    stock = True
    for t in reversed(targets):          # conf first, then the library
        stock = set_target(t, "stock") and stock
    if stock:
        print("  Both files are stock again.")
        healthy = pb.restart_daemon_and_check()
        print("  Camera service after rollback: "
              f"{'healthy' if healthy else 'NOT healthy - see above'}")
    else:
        print("  ROLLBACK INCOMPLETE. Each file on the camera is still a complete")
        print("  stock or new file, but the two may not match.")
        print("  Do NOT power-cycle. Reconnect and run:")
        print("    sudo $(which python3) scripts/restore_open_gate_af.py")
    return stock


# A closed terminal or a kill is handled like Ctrl-C (or ignored), so the
# rollback runs with the connection still up, and printing cannot fail once
# the terminal has gone. The helpers live in mod_common.
_SafeOut = mod_common._SafeOut
safe_output = mod_common.safe_output
_raise_interrupt = mod_common.raise_interrupt
_signals = mod_common.set_signals


# --- Main -------------------------------------------------------------------

def install_and_check(targets, states, modes_moved):
    """Steps 7 to 10. Returns the exit code."""
    already = all(s == "new" for s in states)

    if not already:
        print("\n[7] Remounting /system read-write...")
        if not adb_remount_rw():
            print("ERROR: Failed to remount /system read-write.")
            return 1

        print("\n[8] Backing up the files as they are now...")
        for t, state in zip(targets, states):
            if state != "stock":
                print(f"  {t.name}: already new, no backup taken now")
                continue
            # The conf backup is a snapshot: the file legitimately changes
            # when the open-gate modes are moved. The restore never writes it
            # back; it reverses the two lines instead.
            if not mod_common.adb_backup_file(t.path, t.backup, f"Backup {t.name}",
                                              keep_current=t.table is not None):
                print("ERROR: Backup failed. Nothing was changed.")
                pb.finalize_system()
                return 1
            # The library is saved as the pinned stock file; the conf has no
            # single stock SHA256 and is saved as found.
            mod_common.local_backup_save(
                t.path, t.data["stock"], t.sha["stock"] if t.table is not None else None)
    else:
        print("\n[7] Already applied: both files are the new versions.")
        print("  Nothing to install. Running the health check only.")

    old = {sig: signal.getsignal(sig) for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)}
    try:
        safe_output()
        _signals(_raise_interrupt)
        if not already:
            print("\n[9] Installing (library first, then the conf)...")
            for t in targets:
                if not set_target(t, "new"):
                    print(f"ERROR: could not install the {t.name}.")
                    stock = roll_back(targets)
                    pb.finalize_system()
                    return 1 if stock else 3

        print("\n[10] Restarting the camera service and checking it...")
        if not check_on_camera(modes_moved):
            print("ERROR: the camera did not pass the check on the new files.")
            _signals(signal.SIG_IGN)
            if not adb_remount_rw():
                print("  (could not confirm /system is read-write)")
            stock = roll_back(targets)
            pb.finalize_system()
            print("\nFix NOT applied." if stock else "\nFix NOT applied; rollback incomplete.")
            return 1 if stock else 3
    except BaseException as e:
        # Ctrl-C, a closed terminal, a lost connection or a bug: do not leave
        # unproven files. Further signals are ignored while this runs.
        _signals(signal.SIG_IGN)
        stock = False
        try:
            print("\nInterrupted after the camera was changed"
                  + ("." if isinstance(e, KeyboardInterrupt) else f": {e!r}"))
            adb_remount_rw()
            stock = roll_back(targets)
            pb.finalize_system()
        except BaseException:
            print("  Rollback could not run. Do NOT power-cycle. Reconnect and run")
            print("  this script again, or:")
            print("    sudo $(which python3) scripts/restore_open_gate_af.py")
        if not stock:
            return 3                     # rollback incomplete: say so in the exit code
        raise
    finally:
        for sig, handler in old.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError, TypeError):
                pass

    if not already:
        print("\n[11] Finalizing...")
        pb.finalize_system()
    return 0


def main():
    parser = argparse.ArgumentParser(
        description="Make LiDAR autofocus work in open gate (vision frame 1024x684)")
    parser.add_argument("--experimental", action="store_true",
                        help="Required: this fix has been verified on one camera "
                             "only")
    pb.add_session_arguments(parser)
    mod_common.add_desqueeze_argument(parser)
    args = parser.parse_args()
    mod_common.VERBOSE = args.verbose

    if not args.experimental:
        print("This fix is experimental: it has been verified on one camera only,")
        print("including power cycles into open gate. It replaces a camera")
        print("service plugin and edits the 6K sensor head's conf. Read the notes at")
        print("the top of this script, then pass --experimental to install it.")
        print("\nTo return to stock: sudo $(which python3) scripts/restore_open_gate_af.py")
        return 2
    mod_common.require_root()            # also with --manual

    log_path = setup_logging(__file__)
    print("DJI Ronin 4D — Open-gate autofocus fix (EXPERIMENTAL)")
    if log_path:
        print(f"Log file: {log_path}")

    if not pb.start_session(args):
        return 1

    print("\n[5] Checking the firmware (read-only)...")
    if not precheck_environment():
        print("ERROR: Nothing was changed.")
        return 1
    if not mod_common.check_head_for_apply():
        return 1
    if not mod_common.check_desqueeze_for_apply(args.desqueeze_off_confirmed):
        return 1

    print("\n[6] Reading the files to change (read-only)...")
    targets = make_targets()
    states = read_targets(targets)
    if states is None:
        print("ERROR: Nothing was changed.")
        print("  If the conf was edited by hand or by an unfinished experiment,")
        print("  put it back first. This command undoes this fix:")
        print("    sudo $(which python3) scripts/restore_open_gate_af.py")
        return 1
    if not pb.free_space_ok():
        print("ERROR: Nothing was changed.")
        return 1
    conf = targets[1]
    modes_moved = cst.conf_state(conf.data["stock"]) == "moved"
    print(f"  Open-gate modes: {'in the mode list' if modes_moved else 'NOT in the mode list'}")
    if not modes_moved:
        print("  Without cst_open_gate.py open gate cannot be selected, so this fix")
        print("  has no effect until that is applied. Installing it anyway.")
    if "new" in states and "stock" in states:
        print("  One file already has the fix (an interrupted run). This run finishes it.")

    rc = install_and_check(targets, states, modes_moved)
    if rc != 0:
        return rc

    print("\n" + "=" * 60)
    print("OPEN-GATE AUTOFOCUS FIX INSTALLED")
    print("=" * 60)
    print("The camera service runs on the new files and you confirmed the picture.")
    print("Now, before you power-cycle:")
    print("  1. In Open Gate, turn autofocus on and aim at something near, then")
    print("     far. The lens should follow.")
    print("  2. In Full Frame, check autofocus the same way. It must work as before.")
    print("If either fails, run the restore script before you power-cycle.")
    print(f"\nBackups: {HAL_BACKUP}")
    print(f"         {CONF_BACKUP}")
    print("Restore: sudo $(which python3) scripts/restore_open_gate_af.py")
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
