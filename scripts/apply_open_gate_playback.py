#!/usr/bin/env python3
"""Let the camera play back open-gate (6K 3:2, 6008x4016) ProRes RAW clips.

EXPERIMENTAL. Requires --experimental. All three parts below were verified
on one camera on 2026-11-29 (X9-6K, firmware 01.05.1802), including power
cycles.

Why playback fails on stock firmware: two tables have no entry for
6008x4016 RAW playback, and each miss stops the camera service.

  1. /system/lib64/camera/plugins/stream_group/libdcam_stream_group.so
     has no rate entry for the group "video_6008x4016_raw_playback".
  2. /system/etc/iq/hg330_imx410_config.bin has no topology named
     "TPLG_IMX410_VIDEO_RAW_6008x4016_2400_PLAYBACK".

With those two fixed the clip plays, but the picture is cropped to 16:9:

  3. /system/lib64/libOmxVideoGdcPyramidGen.so, the scaler of the RAW
     playback path, only knows how to make its 1920x1080 output shorter
     (for 17:9 and wider pictures). For a 3:2 picture it keeps 1920x1080.

What this script changes:

  1. The stream-group library gets a 15-instruction addition in its "not
     found" path: for exactly that group name, at a rate of 24 fps or less,
     it answers 2400. Every other lookup behaves as before. (LIB_PATCH.)
  2. The IQ file gets one added topology entry that points at geometry group
     25, which DJI ships in the file but does not use. The change is stored
     as a delta in open_gate_playback_iq_delta.json: the inserted bytes, and
     the 32-bit values (offsets, and one list length) that the insertion
     changes.
  3. The scaler library gets an 18-instruction addition where it sizes its
     outputs: when the output is 1920x1080 and the input is 3:2, the output
     becomes 1616x1080, the size DJI's player and display already use for
     3:2. Every other input gives the same size as before. (GDC_PATCH.)

The IQ file is used for every image the 6K sensor head makes (live view,
recording, playback), so this script is careful:

  - Read-only checks first: firmware build, the three files to change, and
    four more libraries the fix relies on, all by SHA256. Any mismatch:
    nothing is changed.
  - Each file is replaced as a whole by stage-and-rename, never written in
    place. A file is therefore always either the complete stock file or the
    complete new file.
  - The camera service is then restarted and checked. You are asked to
    confirm the live picture on the touchscreen. If the service is not
    healthy, or you answer no, or you do not answer, all stock files are put
    back and the service is restarted again, in the same run.
  - If the run is interrupted, run it again (it finishes the job and does the
    check) or run restore_open_gate_playback.py. Do this before you
    power-cycle the camera.
  - A camera that already has parts 1 and 2 from an earlier version of this
    script gets part 3 added by running this script again.

The camera must not be recording or playing a clip when you run this: the
camera service is restarted, and the live picture goes away for some seconds.

Requires: Python 3.6+, pyserial, adb, TetherKit (see requirements.txt).
Prerequisite: the camera must be prepared once (prepare_camera.py, or the
first run of apply_config_mod.py): VOFF written, then a power cycle.

Usage:
  sudo $(which python3) scripts/apply_open_gate_playback.py --experimental
  sudo $(which python3) scripts/restore_open_gate_playback.py     # back to stock
"""
import argparse
import hashlib
import json
import random
import select
import signal
import struct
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
    adb_remount_rw, adb_check_voff,
)

# --- What the fix was analysed against (all checked before any change) -----

EXPECTED_BUILD = mod_common.EXPECTED_BUILD

# Not changed by this script. The fix relies on how they behave: pbdev builds
# the group and topology names, librcam looks the topology up, and the player
# and its display sink choose and expect 1616x1080 for a 3:2 picture.
REQUIRED_UNCHANGED = {
    "/system/lib64/librcam.so":
        "6ed3f38dd996c374fbd9affd6b8134c213559d6335ee3c42a6e8862a1bf8db7d",
    "/system/lib64/libdcam_pbdev.so":
        "3bdf8522928a02855e196f570372899cb053b7ea265b0bddae4e4e7da08fd656",
    "/system/lib64/libOmxPlayer.so":
        "eda067977759745655d67fc9800b99f83178dfa382f8041e6bedc7ff9ecc16ef",
    "/system/lib64/libOmxCamDispEngSink.so":
        "f55f827fc4f7e6ff7ddd31a25ab74fc51bc9157be8030a226146a6814a7328e9",
}

IQ_PATH = "/system/etc/iq/hg330_imx410_config.bin"
IQ_BACKUP = "/data/hg330_imx410_config.bin.stock"
IQ_STOCK_SHA256 = "eb56891715869cad529184efeba46b34cd9e750a3a67621428d1355617cd3b54"
IQ_NEW_SHA256 = "1069d9aa4b92ca11e8134c6374009664f87ca332b4306e523dd88dfb07c58e42"
IQ_DELTA_FILE = Path(__file__).resolve().parent / "open_gate_playback_iq_delta.json"

LIB_PATH = "/system/lib64/camera/plugins/stream_group/libdcam_stream_group.so"
LIB_BACKUP = "/data/libdcam_stream_group.so.stock"
LIB_STOCK_SHA256 = "437804e831b607a18bd9769be7ff73f95c696cb3c14b9df64ada9cc22efc2fee"
LIB_NEW_SHA256 = "ac74817c63627b23853fdaf743c920529a3740b61ef185d56c3046bccd5ee6b3"

GDC_PATH = "/system/lib64/libOmxVideoGdcPyramidGen.so"
GDC_BACKUP = "/data/libOmxVideoGdcPyramidGen.so.stock"
GDC_STOCK_SHA256 = "867c345243f621e3c914dfa0af284a79f75c58b89c4d459bf358af3b7f7d6be1"
GDC_NEW_SHA256 = "95949494fc5c80c53538dce66716d16b1e37329b177b43a20596ccc536e1f642"

FILE_OWNER, FILE_GROUP, FILE_MODE = "root", "root", "644"
MIN_FREE_KB = 16 * 1024          # the staged IQ copy needs about 3.3 MB

# --- Library patches --------------------------------------------------------
# (file offset, stock bytes, new bytes, meaning). File offset equals address.
#
# 1. libdcam_stream_group.so
# stream_group_fps_gen() is at 0x880; its "group not found" path starts at
# 0x980. The addition sits in zero padding after the code (0x1100) and the
# text segment's size in the program header is raised to cover it.

_CAVE_WORDS = [
    ("080100b0", "adrp x8, 0x22000"),
    ("08512b91", "add  x8, x8, #0xad4     ; the playback rate table"),
    ("1f0308eb", "cmp  x24, x8            ; was that the table searched?"),
    ("41010054", "b.ne 0x1134             ; no: stock path"),
    ("61010010", "adr  x1, 0x113c         ; our group name"),
    ("e00315aa", "mov  x0, x21            ; requested group name"),
    ("a6fdff97", "bl   0x7b0              ; strcmp"),
    ("c0000035", "cbnz w0, 0x1134         ; another name: stock path"),
    ("690a40b9", "ldr  w9, [x19, #8]      ; requested rate (fps x 100)"),
    ("0b2c8152", "mov  w11, #2400"),
    ("3f010b6b", "cmp  w9, w11"),
    ("48000054", "b.hi 0x1134             ; above 24 fps: stock path"),
    ("40feff17", "b    0xa30              ; stock 'found' path, rate in w11"),
    ("000100d0", "adrp x0, 0x23000        ; the instruction moved from 0x980"),
    ("13feff17", "b    0x984              ; stock 'not found' path"),
]
_CAVE_NAME = b"video_6008x4016_raw_playback"
_CAVE = (bytes.fromhex("".join(w for w, _ in _CAVE_WORDS))
         + _CAVE_NAME + bytes(4))                      # 0x1100 .. 0x115b

LIB_PATCH = [
    (0x98, bytes.fromhex("e410000000000000"), bytes.fromhex("5c11000000000000"),
     "text segment size in file: 0x10e4 -> 0x115c"),
    (0xa0, bytes.fromhex("e410000000000000"), bytes.fromhex("5c11000000000000"),
     "text segment size in memory: 0x10e4 -> 0x115c"),
    (0x980, bytes.fromhex("000100f0"), bytes.fromhex("e0010014"),
     "not-found path: adrp x0, 0x23000 -> b 0x1100"),
    (0x1100, bytes(len(_CAVE)), _CAVE,
     "the addition (15 instructions and the group name)"),
]


# 2. libOmxVideoGdcPyramidGen.so
# GdcPyramidGen::setoutPortsDef() is at 0x6370. For each output it compares the
# output's shape with the input's. Stock code only handles an input that is
# wider than the output (it reduces the output height, 1920x1080 -> 1920x1012
# for 17:9). For an input that is taller than the output it changes nothing.
# The addition runs first, at the start of that comparison (0x6818):
#   w9 = output width, w11 = output height, w10 = input width, w12 = input
#   height, x22 = the output's description.
# Offered a 1616x1080 output, stock code would cut its height to 1077; the
# addition also covers that case, so a repeated call changes nothing.

_GDC_CAVE_WORDS = [
    ("7fe11071", "cmp  w11, #1080          ; output height is 1080?"),
    ("e1010054", "b.ne 0xf440              ; no: stock path"),
    ("3f011e71", "cmp  w9, #1920           ; output width is 1920 ..."),
    ("0eca8052", "mov  w14, #1616"),
    ("24114e7a", "ccmp w9, w14, #4, ne     ; ... or already 1616?"),
    ("61010054", "b.ne 0xf440              ; neither: stock path"),
    ("6d7d0a1b", "mul  w13, w11, w10"),
    ("ad09cc1a", "udiv w13, w13, w12       ; width for full height: 1080 * inW / inH"),
    ("ad010e6b", "subs w13, w13, w14"),
    ("ad558d5a", "cneg w13, w13, mi        ; |that width - 1616|"),
    ("bf210071", "cmp  w13, #8"),
    ("ac000054", "b.gt 0xf440              ; input is not 3:2: stock path"),
    ("3f010e6b", "cmp  w9, w14"),
    ("ce7a00b9", "str  w14, [x22, #0x78]   ; output width = 1616"),
    ("a0affb54", "b.eq 0x6a2c              ; it already was: stock 'unchanged' path"),
    ("41dcff17", "b    0x6540              ; stock 'size changed' path"),
    ("6d7d0a1b", "mul  w13, w11, w10       ; (0xf440) the instruction moved from 0x6818"),
    ("f6dcff17", "b    0x681c              ; stock comparison"),
]
_GDC_CAVE = bytes.fromhex("".join(w for w, _ in _GDC_CAVE_WORDS))   # 0xf400 .. 0xf447

GDC_PATCH = [
    (0x98, bytes.fromhex("d4f3000000000000"), bytes.fromhex("48f4000000000000"),
     "text segment size in file: 0xf3d4 -> 0xf448"),
    (0xa0, bytes.fromhex("d4f3000000000000"), bytes.fromhex("48f4000000000000"),
     "text segment size in memory: 0xf3d4 -> 0xf448"),
    (0x6818, bytes.fromhex("6d7d0a1b"), bytes.fromhex("fa220014"),
     "shape comparison: mul w13, w11, w10 -> b 0xf400"),
    (0xf400, bytes(len(_GDC_CAVE)), _GDC_CAVE,
     "the addition (18 instructions)"),
]


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _table_swap(data, table, src):
    out = bytearray(data)
    for offset, stock, new, _ in table:
        have, want = (stock, new) if src == "stock" else (new, stock)
        if bytes(out[offset:offset + len(have)]) != have:
            return None
        out[offset:offset + len(have)] = want
    return bytes(out)


def table_stock_to_new(data, table, stock_sha, new_sha):
    """Patched file from the stock one, or None if it is not the stock file."""
    if _sha256(data) != stock_sha:
        return None
    out = _table_swap(data, table, "stock")
    return out if out is not None and _sha256(out) == new_sha else None


def table_new_to_stock(data, table, stock_sha, new_sha):
    """Stock file rebuilt from the patched one, or None."""
    if _sha256(data) != new_sha:
        return None
    out = _table_swap(data, table, "new")
    return out if out is not None and _sha256(out) == stock_sha else None


def lib_stock_to_new(data):
    return table_stock_to_new(data, LIB_PATCH, LIB_STOCK_SHA256, LIB_NEW_SHA256)


def lib_new_to_stock(data):
    return table_new_to_stock(data, LIB_PATCH, LIB_STOCK_SHA256, LIB_NEW_SHA256)


def gdc_stock_to_new(data):
    return table_stock_to_new(data, GDC_PATCH, GDC_STOCK_SHA256, GDC_NEW_SHA256)


def gdc_new_to_stock(data):
    return table_new_to_stock(data, GDC_PATCH, GDC_STOCK_SHA256, GDC_NEW_SHA256)


# --- IQ file delta ----------------------------------------------------------

def load_iq_delta():
    """The delta, or None (with a message) if the file is missing or not ours."""
    try:
        with open(IQ_DELTA_FILE) as f:
            delta = json.load(f)
        ok = (delta["stock_sha256"] == IQ_STOCK_SHA256
              and delta["new_sha256"] == IQ_NEW_SHA256
              and isinstance(delta["insert_offset"], int)
              and bytes.fromhex(delta["insert_hex"])
              and all(isinstance(o, int) for v in delta["add32"].values() for o in v))
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"  ERROR: cannot read {IQ_DELTA_FILE.name}: {e}")
        return None
    if not ok:
        print(f"  ERROR: {IQ_DELTA_FILE.name} does not match this script.")
        return None
    return delta


def _add32(buf, delta, sign):
    for d, offsets in delta["add32"].items():
        for off in offsets:
            (w,) = struct.unpack_from("<I", buf, off)
            struct.pack_into("<I", buf, off, (w + sign * int(d)) & 0xFFFFFFFF)


def iq_stock_to_new(data, delta):
    """New IQ file from the stock one, or None if it is not the stock file."""
    if _sha256(data) != IQ_STOCK_SHA256:
        return None
    at = delta["insert_offset"]
    out = bytearray(data[:at] + bytes.fromhex(delta["insert_hex"]) + data[at:])
    try:
        _add32(out, delta, +1)
    except struct.error:
        return None
    return bytes(out) if _sha256(out) == IQ_NEW_SHA256 else None


def iq_new_to_stock(data, delta):
    """Stock IQ file rebuilt from the new one, or None."""
    if _sha256(data) != IQ_NEW_SHA256:
        return None
    out = bytearray(data)
    try:
        _add32(out, delta, -1)
    except struct.error:
        return None
    at = delta["insert_offset"]
    out = bytes(out[:at] + out[at + len(delta["insert_hex"]) // 2:])
    return out if _sha256(out) == IQ_STOCK_SHA256 else None


# --- Targets ----------------------------------------------------------------

class Target:
    """One file this fix changes, with both of its versions in memory."""

    def __init__(self, name, path, backup, stock_sha, new_sha, table=None):
        self.name, self.path, self.backup = name, path, backup
        self.table = table               # byte table, or None for the IQ delta
        self.sha = {"stock": stock_sha, "new": new_sha}
        self.data = {"stock": None, "new": None}

    def state_of(self, digest):
        for state, sha in self.sha.items():
            if digest == sha:
                return state
        return "unknown"

    def remote_state(self):
        return self.state_of(mod_common._adb_sha256(self.path))


def make_targets():
    # Order matters: the IQ file is installed first and removed last. The IQ
    # entry alone is never used; the stream-group change alone would only move
    # the open-gate playback failure to the IQ lookup. The scaler change only
    # matters once a 3:2 clip plays, so it goes in last and comes out first.
    return [Target("IQ file", IQ_PATH, IQ_BACKUP, IQ_STOCK_SHA256, IQ_NEW_SHA256),
            Target("stream-group library", LIB_PATH, LIB_BACKUP,
                   LIB_STOCK_SHA256, LIB_NEW_SHA256, LIB_PATCH),
            Target("scaler library", GDC_PATH, GDC_BACKUP,
                   GDC_STOCK_SHA256, GDC_NEW_SHA256, GDC_PATCH)]


def fill_versions(target, data, delta):
    """Given the file as pulled, derive its other version. Returns its state."""
    state = target.state_of(_sha256(data))
    if state == "unknown":
        return state
    other = "new" if state == "stock" else "stock"
    if target.table is None:
        derived = (iq_stock_to_new if state == "stock" else iq_new_to_stock)(data, delta)
    else:
        derived = (table_stock_to_new if state == "stock" else table_new_to_stock)(
            data, target.table, target.sha["stock"], target.sha["new"])
    if derived is None:
        return "unknown"
    target.data[state], target.data[other] = data, derived
    return state


def set_target(target, want):
    """Make the camera's file the 'stock' or 'new' version. Returns True if it is."""
    have = target.remote_state()
    if have == want:
        print(f"  {target.name}: already {want}")
        return True
    if have == "unknown":
        print(f"  {target.name}: FAIL - {target.path} is neither the stock nor "
              "the new file; not touched")
        return False
    ok = mod_common.adb_replace_system_file(
        target.path, target.data[have], target.data[want],
        f"{target.name} -> {want}")
    return ok and target.remote_state() == want


def check_file_meta(path):
    meta = mod_common._adb_file_meta(path)
    ok = (meta is not None and meta["ctx"] == mod_common.SYSTEM_FILE_CTX
          and (meta["owner"], meta["group"], meta["mode"])
          == (FILE_OWNER, FILE_GROUP, FILE_MODE))
    if not ok:
        print(f"  {path}: unexpected owner, mode or label: {meta}")
    return ok


# --- Pre-checks (read-only) -------------------------------------------------

def precheck_environment():
    """Firmware build and the two libraries the fix relies on. Read-only."""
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


def read_targets(targets, delta):
    """Pull the files and work out their states. Returns the states or None."""
    states = []
    for t in targets:
        if not check_file_meta(t.path):
            return None
        data = mod_common.adb_pull_bytes(t.path, t.name)
        if data is None:
            return None
        state = fill_versions(t, data, delta)
        print(f"  {t.name}: {state}")
        if state == "unknown":
            print(f"    {t.path} is neither the stock file nor this fix's file.")
            return None
        states.append(state)
    return states


def free_space_ok():
    rc, out = mod_common.adb_shell("df -k /system", timeout=10)
    fields = out.splitlines()[-1].split() if rc == 0 and out else []
    if len(fields) >= 4 and fields[3].isdigit():
        if int(fields[3]) < MIN_FREE_KB:
            print(f"  Only {int(fields[3]) // 1024} MB free on /system; "
                  f"need {MIN_FREE_KB // 1024} MB.")
            return False
        return True
    print("  Could not read free space on /system.")
    return False


# --- Camera service ---------------------------------------------------------
# The restart and its check live in mod_common (the config mod uses them too).
# These names are kept: the autofocus fix and both restore scripts call them
# from here. restart_daemon_and_check() is called without init_checks, so it
# prints and does exactly what it did when it was defined here.

_daemon_pid = mod_common.camera_service_pid
_tombstones = mod_common.tombstone_listing
_wait = mod_common._wait_until
restart_daemon_and_check = mod_common.restart_camera_service_and_check


def ask_live_view(timeout=180):
    """Ask the person at the camera whether the live picture is there.

    Anything but a clear yes counts as no, including no answer in time.
    """
    print("\n  Look at the camera's touchscreen now.")
    print("  Is the live picture showing, as it normally does?")
    sys.stdout.write(f"  Type y and Enter for yes, n for no "
                     f"(no answer in {timeout} s counts as no): ")
    sys.stdout.flush()
    try:
        stdin = sys.__stdin__
        if stdin.isatty():
            # Drop anything typed before the question was shown, so that an
            # earlier keypress cannot count as the answer.
            import termios
            termios.tcflush(stdin.fileno(), termios.TCIFLUSH)
        ready, _, _ = select.select([stdin], [], [], timeout)
        answer = stdin.readline().strip().lower() if ready else ""
    except Exception:
        # No usable terminal input (closed, redirected, not a terminal).
        answer = ""
    print(f"\n  Answer: {answer or '(none)'}")
    return answer in ("y", "yes")


def roll_back(targets):
    """Put all stock files back and restart the service. Returns True if stock."""
    print("\n[!] Rolling back to the stock files...")
    stock = True
    for t in reversed(targets):          # libraries first, the IQ file last
        stock = set_target(t, "stock") and stock
    if stock:
        print("  All files are stock again.")
        healthy = restart_daemon_and_check()
        print("  Camera service after rollback: "
              f"{'healthy' if healthy else 'NOT healthy - see above'}")
    else:
        print("  ROLLBACK INCOMPLETE. Each file on the camera is still a complete")
        print("  stock or new file, but they may not all be stock.")
        print("  Do NOT power-cycle. Reconnect and run:")
        print("    sudo $(which python3) scripts/restore_open_gate_playback.py")
    return stock


finalize_system = mod_common.finalize_system     # same text; moved to mod_common


# --- Interrupts and a closed terminal ---------------------------------------

# The helpers live in mod_common; these names are kept for the restore script
# and for the autofocus fix, which import them from here.
_SafeOut = mod_common._SafeOut
safe_output = mod_common.safe_output
_SIGNALS = mod_common.GUARDED_SIGNALS
_raise_interrupt = mod_common.raise_interrupt
set_signals = mod_common.set_signals


# --- Session start (shared with the restore script) -------------------------

def add_session_arguments(parser):
    parser.add_argument("--port", help="Serial port (auto-detected if omitted)")
    parser.add_argument("--verbose", action="store_true",
                        help="Show DUSS protocol debug output")
    parser.add_argument("--manual", action="store_true",
                        help="Manual TetherKit/ADB setup (multi-terminal)")
    parser.add_argument("--tetherkit-bin", help="Path to tetherkit-cli binary")


def start_session(args):
    """RCAM preparation, network and ADB, then the VOFF check. Returns bool.
    Root only (mod_common.require_root)."""
    mod_common.require_root()
    print("\n[0] Environment...")
    log_environment()
    if not mod_common.check_dependencies():
        return False

    if args.manual:
        seq = random.randint(10000, 60000)
        ports = [args.port] if args.port else find_serial_ports()
        ok, seq = rcam_prep_auto(ports, seq)
        if not ok:
            return False
        print("\n[*] Connecting via ADB...")
        if not setup_network(manual=True, tetherkit_bin=args.tetherkit_bin):
            return False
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
                return False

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
                    return False

            print("\n[3] Connecting ADB...")
            if not connect_adb(fresh_server=True):
                print("  ERROR: Could not connect ADB.")
                return False
            if not check_selinux_permissive():
                return False

    log_camera_info()
    if not check_selinux_permissive():
        return False

    print("\n[4] Checking dm-verity state...")
    if not adb_check_voff():
        print("\n  VOFF not present. Prepare the camera first, then power-cycle it:")
        print(f"    {mod_common.PREPARE_COMMAND}")
        return False
    return True


# --- Main -------------------------------------------------------------------

def install_and_check(targets, states):
    """Steps 7 to 10. Returns the exit code."""
    already = all(s == "new" for s in states)

    if not already:
        print("\n[7] Remounting /system read-write...")
        if not adb_remount_rw():
            print("ERROR: Failed to remount /system read-write.")
            return 1

        print("\n[8] Backing up the stock files...")
        for t, state in zip(targets, states):
            if state != "stock":
                print(f"  {t.name}: already new, no backup taken now")
                continue
            if not mod_common.adb_backup_file(t.path, t.backup, f"Backup {t.name}",
                                              keep_current=True):
                print("ERROR: Backup failed. Nothing was changed.")
                finalize_system()
                return 1
            mod_common.local_backup_save(t.path, t.data["stock"], t.sha["stock"])
    else:
        print("\n[7] Already applied: all files are the new versions.")
        print("  Nothing to install. Running the health check only.")

    old_handlers = {sig: signal.getsignal(sig) for sig in _SIGNALS}
    try:
        # From here a closed terminal or a kill is handled like Ctrl-C, and
        # printing cannot fail: the rollback below must be able to run.
        safe_output()
        set_signals(_raise_interrupt)
        if not already:
            print("\n[9] Installing (IQ file first, then the two libraries)...")
            for t in targets:
                if not set_target(t, "new"):
                    print(f"ERROR: could not install the {t.name}.")
                    stock = roll_back(targets)
                    finalize_system()
                    return 1 if stock else 3

        print("\n[10] Restarting the camera service and checking it...")
        healthy = restart_daemon_and_check()
        if healthy:
            healthy = ask_live_view()
            if not healthy:
                print("  Live picture not confirmed.")
        if not healthy:
            print("ERROR: the camera did not come up healthy on the new files.")
            set_signals(signal.SIG_IGN)
            if not adb_remount_rw():
                print("  (could not confirm /system is read-write)")
            stock = roll_back(targets)
            finalize_system()
            print("\nFix NOT applied." if stock else "\nFix NOT applied; rollback incomplete.")
            return 1 if stock else 3
    except BaseException as e:
        # Ctrl-C, a closed terminal, a lost connection or a bug: do not leave
        # unproven files. Further signals are ignored while this runs.
        set_signals(signal.SIG_IGN)
        stock = False
        try:
            print("\nInterrupted after the camera was changed"
                  + ("." if isinstance(e, KeyboardInterrupt) else f": {e!r}"))
            adb_remount_rw()
            stock = roll_back(targets)
            finalize_system()
        except BaseException:
            print("  Rollback could not run. Do NOT power-cycle. Reconnect and run")
            print("  this script again, or:")
            print("    sudo $(which python3) scripts/restore_open_gate_playback.py")
        if not stock:
            return 3                     # rollback incomplete: say so in the exit code
        raise
    finally:
        for sig, handler in old_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError, TypeError):
                pass

    if not already:
        print("\n[11] Finalizing...")
        finalize_system()
    return 0


def main():
    parser = argparse.ArgumentParser(
        description="Enable on-camera playback of open-gate ProRes RAW clips")
    parser.add_argument("--experimental", action="store_true",
                        help="Required: this fix has been verified on one camera "
                             "only")
    add_session_arguments(parser)
    mod_common.add_desqueeze_argument(parser)
    args = parser.parse_args()
    mod_common.VERBOSE = args.verbose

    # Decide before touching the camera or asking for sudo.
    if not args.experimental:
        print("This fix is experimental: it has been verified on one camera only.")
        print("It replaces the 6K sensor head's IQ file, which live view and")
        print("recording also use. Read the notes at the top of this script, then")
        print("pass --experimental to install it.")
        print("\nTo return to stock: sudo $(which python3) scripts/restore_open_gate_playback.py")
        return 2
    delta = load_iq_delta()
    if delta is None:
        return 2
    mod_common.require_root()            # also with --manual

    log_path = setup_logging(__file__)
    print("DJI Ronin 4D — Open-gate RAW playback fix (EXPERIMENTAL)")
    if log_path:
        print(f"Log file: {log_path}")

    if not start_session(args):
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
    states = read_targets(targets, delta)
    if states is None:
        print("ERROR: Nothing was changed.")
        print("  If the camera has an earlier version of this fix, first run:")
        print("    sudo $(which python3) scripts/restore_open_gate_playback.py")
        return 1
    if not free_space_ok():
        print("ERROR: Nothing was changed.")
        return 1
    if "new" in states and "stock" in states:
        print("  Some files already have the fix (an interrupted run, or an earlier")
        print("  version of this script). This run finishes it.")

    rc = install_and_check(targets, states)
    if rc != 0:
        return rc

    print("\n" + "=" * 60)
    print("OPEN-GATE PLAYBACK FIX INSTALLED")
    print("=" * 60)
    print("The camera service runs on the new files and you confirmed live view.")
    print("Now, before you power-cycle:")
    print("  1. Play a normal Full Frame RAW clip. It must play as before.")
    print("  2. Play an open-gate RAW clip. The whole 3:2 picture should show,")
    print("     with black bars left and right.")
    print("If a normal clip no longer plays, or the picture is wrong, run the")
    print("restore script before you power-cycle.")
    print("Open-gate playback itself is what is being tested: it may still fail.")
    print(f"\nBackups: {IQ_BACKUP}")
    print(f"         {LIB_BACKUP}")
    print(f"         {GDC_BACKUP}")
    print("Restore: sudo $(which python3) scripts/restore_open_gate_playback.py")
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
