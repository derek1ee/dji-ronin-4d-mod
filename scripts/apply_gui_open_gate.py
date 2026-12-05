#!/usr/bin/env python3
"""Deploy a binary patch set to the touchscreen GUI (/system/bin/dji_gui_lcd).

This script is the deploy/rollback machinery. It applies NO patch by default.

Patch sets are listed in PATCH_SETS and must be chosen with --patch-set. Every
set currently defined is experimental and also needs --experimental. Read the
set's notes (printed by --list-patch-sets) before using one.

How a set is installed: the patched binary is staged as
/system/bin/dji_gui_lcd.new, given the stock owner, mode and SELinux label,
verified, then renamed over the original. A new file in /system/bin is labelled
system_file by default, and init refuses to start the GUI service from a binary
with that label (even in Permissive mode). The stock inode is kept as
/system/bin/dji_gui_lcd.stock for rollback, and the GUI is restarted and
health-checked, with automatic rollback to stock if a check fails.

Requires: Python 3.6+, pyserial, adb, TetherKit (see requirements.txt).
Prerequisite: the camera must be prepared once (prepare_camera.py, or the
first run of apply_config_mod.py): VOFF written, then a power cycle.

Usage:
  sudo $(which python3) scripts/apply_gui_open_gate.py --list-patch-sets
  sudo $(which python3) scripts/apply_gui_open_gate.py --patch-set NAME --experimental
  sudo $(which python3) scripts/restore_gui_open_gate.py      # back to stock
"""
import argparse
import hashlib
import os
import random
import re
import signal
import subprocess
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
    adb_remount_rw, adb_check_voff, adb_shell, ADB_TARGET,
)

GUI_PATH = "/system/bin/dji_gui_lcd"
GUI_BACKUP = "/data/dji_gui_lcd.stock"
GUI_STAGED = "/system/bin/dji_gui_lcd.new"
GUI_STOCK_LINK = "/system/bin/dji_gui_lcd.stock"
SELINUX_CTX = "u:object_r:dji_services_exec:s0"
PROCESS_DOMAIN = "u:r:dji_services:s0"
STOCK_SHA256 = "cfa86df734e3fd80e51592f255c5dc8e9521f09a02c3cf7d8153856b4c6f2bc3"
# The stock binary with the patch set g6-open-gate-ui applied. Used only to
# recognise an installed g6 (open_gate.py status); a test checks it against
# the patch table.
G6_SHA256 = "601d31b9fa5db7622faaec8bd125b173d2428820874a4b3875edf32dccdd4199"
G6_PATCH_SET = "g6-open-gate-ui"
GUI_OWNER = ("root", "shell")
GUI_MODE = "-rwxr-xr-x"

# Patch sets. Offsets are file offsets into the stock binary (STOCK_SHA256).
# "experimental": needs --experimental. Each set's notes say what has and has
# not been observed on a camera.
PATCH_SETS = {
    "c1-remap-16x9-to-3x2": {
        "experimental": True,
        "summary": "Aspect ratio \"16:9\" at 6K sends resolution 56 (6K 3:2) "
                   "instead of 51 (6K 16:9)",
        "notes": [
            "One instruction in DjiUtilsUtils_RemapResolution (mode 1, case 54).",
            "NOT expected to be enough on its own. The GUI would send image area "
            "Full Frame (daemon fov 1) with daemon resolution 94, but the only "
            "6008x4016 sensor modes are named 'wide', which is inferred (not yet "
            "measured) to be daemon fov 3, not 1. Use it only if "
            "live evidence shows the daemon reports fov byte 01 in open gate.",
            "While installed, 6K 16:9 cannot be selected. The label still reads 16:9.",
            "The daemon also needs the 6008x4016 modes in video_id (imx410 conf).",
        ],
        "done": "With Full Frame + 6K, choosing aspect ratio 16:9 now requests 6K 3:2.",
        "patches": [
            {
                "offset": 0x2AC89C,
                "original": bytes([0x60, 0x06, 0x80, 0x52]),   # mov w0, #0x33 (51)
                "patched":  bytes([0x00, 0x07, 0x80, 0x52]),   # mov w0, #0x38 (56)
                "label": "RemapResolution mode 1: res 54 -> 56 (was 51)",
            },
        ],
    },
    "g1-record-null-format": {
        "experimental": True,
        "summary": "Record button works when the GUI has no entry for the current "
                   "format (open gate set by CST or a User Profile)",
        "notes": [
            "One instruction in GuiModelCameraModel_IsAllowedRecord. With no current "
            "format entry the check used to return 'not allowed' silently; it now "
            "skips the two format-specific gates and goes to the remaining state "
            "check. Behaviour with a normal format is unchanged.",
            "Traced statically after the check: DoRecord -> TouchCamera (storage "
            "ready) -> DeviceRecordRecord status/action -> record request. None of "
            "these reads the current format, and the record-status observer "
            "null-checks it. No null dereference was found on the record path, "
            "but it has never been run on a camera.",
            "It does NOT fix the crash: in open gate, changing image area, codec "
            "or frame rate on the touchscreen still crashes the GUI. Touch only "
            "resolution, aspect ratio and User Profile.",
            "The HUD and menus still show '--' for the format. The daemon recorded "
            "this mode through CST on 2026-11-28; the GUI check is the only known "
            "blocker.",
        ],
        "done": "In open gate the record button should now start and stop recording.",
        "patches": [
            {
                "offset": 0x2C2D00,
                "original": bytes([0xD3, 0x04, 0x00, 0xB4]),   # cbz x19, 0x2c2d98
                "patched":  bytes([0xF3, 0x05, 0x00, 0xB4]),   # cbz x19, 0x2c2dbc
                "label": "IsAllowedRecord: null current format -> state check "
                         "(was: refuse)",
            },
        ],
    },
    "g2-register-6k-3x2": {
        "experimental": True,
        "summary": "Register DJI's disabled 6K 3:2 ProRes RAW 24 fps format entry so "
                   "the GUI knows the open gate format",
        "notes": [
            "Changes: (A) a branch at the end of the IMX410 format-table constructor "
            "to a 12-instruction cave that enables table entry 94 (image area 1, "
            "resolution 56, 24.00 fps, ProRes RAW) and posts its registration "
            "signal; the program header is extended so the cave lies inside the "
            "executable segment. (B) resolution 56 joins the 6K group in two of "
            "the three copies of GetResType (the third is in the g3 sets).",
            "Emulated off-camera against the stock binary: the constructor then "
            "enables 223 entries instead of 222, entry 94 is registered and no "
            "other entry changes; GetResType changes only for 56 (4K -> 6K). The "
            "patched file still parses as an ELF with no segment overlap.",
            "Observed on the camera (2026-11-28): in open gate the GUI finds its "
            "current format, the record button works through the stock check, and "
            "image area -> Full Frame leaves open gate with DJI's confirmation and "
            "no crash. The main-screen label and the resolution and image-area "
            "values show '--', the main-screen menu shows 4K selected, and "
            "'unkown resolution:56' is still traced (the g3 sets address these). "
            "Not tried on the camera: changing codec or frame rate in open gate. "
            "Open gate can be entered only by loading a User Profile saved in "
            "open gate (or by CST).",
            "ProRes RAW at 24.00 fps only. Open gate in ProRes 422 HQ is not covered.",
            "Needs the stock binary: a camera running g1-record-null-format (or any "
            "other set) must be restored with restore_gui_open_gate.py first. This "
            "set makes g1-record-null-format unnecessary.",
        ],
        "done": "In open gate (load the User Profile saved there) the record button "
                "should now work and an image-area change should not crash. The "
                "main-screen label still reads '--'.",
        "patches": [
            {
                "offset": 0xD0,
                "original": bytes([0xA4, 0xA0, 0x0F, 0x02]),
                "patched":  bytes([0x30, 0xA1, 0x0F, 0x02]),
                "label": "Program header #2 p_filesz: RX segment end 0x20FA0A4 -> 0x20FA130 (covers the cave)",
            },
            {
                "offset": 0xD8,
                "original": bytes([0xA4, 0xA0, 0x0F, 0x02]),
                "patched":  bytes([0x30, 0xA1, 0x0F, 0x02]),
                "label": "Program header #2 p_memsz: same",
            },
            {
                "offset": 0x207744,
                "original": bytes([0xFF, 0x0F, 0x40, 0x91]),
                "patched":  bytes([0x6F, 0xCA, 0x7B, 0x14]),
                "label": "Cfg410 constructor epilogue: branch to the cave at 0x20FA100",
            },
            {
                "offset": 0x20FA100,
                "original": bytes([0x00, 0x00, 0x00, 0x00]),
                "patched":  bytes([0x74, 0x0E, 0x40, 0x91]),
                "label": "Cave: entry 94 address (this + 0x3000)",
            },
            {
                "offset": 0x20FA104,
                "original": bytes([0x00, 0x00, 0x00, 0x00]),
                "patched":  bytes([0x94, 0x62, 0x04, 0x91]),
                "label": "Cave: entry 94 address (+ 0x118)",
            },
            {
                "offset": 0x20FA108,
                "original": bytes([0x00, 0x00, 0x00, 0x00]),
                "patched":  bytes([0x28, 0x00, 0x80, 0x52]),
                "label": "Cave: w8 = 1",
            },
            {
                "offset": 0x20FA10C,
                "original": bytes([0x00, 0x00, 0x00, 0x00]),
                "patched":  bytes([0x88, 0x52, 0x01, 0x39]),
                "label": "Cave: set entry 94 enable flag (+0x54)",
            },
            {
                "offset": 0x20FA110,
                "original": bytes([0x00, 0x00, 0x00, 0x00]),
                "patched":  bytes([0xE0, 0x03, 0x14, 0xAA]),
                "label": "Cave: x0 = entry 94",
            },
            {
                "offset": 0x20FA114,
                "original": bytes([0x00, 0x00, 0x00, 0x00]),
                "patched":  bytes([0x81, 0x08, 0xFF, 0xB0]),
                "label": "Cave: x1 = RegisterToSensor page",
            },
            {
                "offset": 0x20FA118,
                "original": bytes([0x00, 0x00, 0x00, 0x00]),
                "patched":  bytes([0x21, 0x20, 0x2E, 0x91]),
                "label": "Cave: x1 = RegisterToSensor (0x20bb88)",
            },
            {
                "offset": 0x20FA11C,
                "original": bytes([0x00, 0x00, 0x00, 0x00]),
                "patched":  bytes([0x93, 0x60, 0x80, 0x97]),
                "label": "Cave: bl EwNewSlot",
            },
            {
                "offset": 0x20FA120,
                "original": bytes([0x00, 0x00, 0x00, 0x00]),
                "patched":  bytes([0xE2, 0x03, 0x14, 0xAA]),
                "label": "Cave: x2 = entry 94",
            },
            {
                "offset": 0x20FA124,
                "original": bytes([0x00, 0x00, 0x00, 0x00]),
                "patched":  bytes([0xA1, 0x60, 0x80, 0x97]),
                "label": "Cave: bl EwPostSignal",
            },
            {
                "offset": 0x20FA128,
                "original": bytes([0x00, 0x00, 0x00, 0x00]),
                "patched":  bytes([0xFF, 0x0F, 0x40, 0x91]),
                "label": "Cave: displaced: add sp, sp, #3, lsl #12",
            },
            {
                "offset": 0x20FA12C,
                "original": bytes([0x00, 0x00, 0x00, 0x00]),
                "patched":  bytes([0x87, 0x35, 0x84, 0x17]),
                "label": "Cave: b 0x207748 (back to the epilogue)",
            },
            {
                "offset": 0x1DD388,
                "original": bytes([0x7F, 0xDA, 0x00, 0x71]),
                "patched":  bytes([0x7F, 0xE2, 0x00, 0x71]),
                "label": "BlocModel GetResType: bound 54 -> 56",
            },
            {
                "offset": 0x1DD398,
                "original": bytes([0x0A, 0x0D, 0xE0, 0xD2]),
                "patched":  bytes([0x0A, 0x2D, 0xE0, 0xD2]),
                "label": "BlocModel GetResType: add 56 to the 6K group",
            },
            {
                "offset": 0x2F2580,
                "original": bytes([0x7F, 0xDA, 0x00, 0x71]),
                "patched":  bytes([0x7F, 0xE2, 0x00, 0x71]),
                "label": "GuiModel GetResType: bound 54 -> 56",
            },
            {
                "offset": 0x2F2590,
                "original": bytes([0x0A, 0x0D, 0xE0, 0xD2]),
                "patched":  bytes([0x0A, 0x2D, 0xE0, 0xD2]),
                "label": "GuiModel GetResType: add 56 to the 6K group",
            },
        ],
    },
}

# --- G3 sets: built on the G2 entries above (each set applies to the stock binary) ---

_G2_PATCHES = PATCH_SETS["g2-register-6k-3x2"]["patches"]


def _entry(offset, original_hex, patched_hex, label):
    return {"offset": offset, "original": bytes.fromhex(original_hex),
            "patched": bytes.fromhex(patched_hex), "label": label}


def _with_segment_end(patches, end_hex, end_text, covers="both caves"):
    """Copy of `patches` with the two program-header entries (0xD0, 0xD8) set to
    a new end of the executable segment."""
    out = []
    for p in patches:
        if p["offset"] in (0xD0, 0xD8):
            field = "p_filesz" if p["offset"] == 0xD0 else "p_memsz"
            p = dict(p, patched=bytes.fromhex(end_hex),
                     label=f"Program header #2 {field}: RX segment end "
                           f"0x20FA0A4 -> {end_text} (covers {covers})")
        out.append(p)
    return out


# Third copy of GetResType (camera model); same edit as the two copies in G2.
_G3A_RESTYPE = [
    _entry(0x2C2560, "7fda0071", "7fe20071", "CameraModel GetResType: bound 54 -> 56"),
    _entry(0x2C2570, "0a0de0d2", "0a2de0d2",
           "CameraModel GetResType: add 56 to the 6K group"),
]

# List lengths in the metadata constructor (mov w1, #n before each OnSetLen).
_G3B_LENGTHS = [
    _entry(0x4062F4, "e1031f32", "61008052", "Image-area value list: length 2 -> 3"),
    _entry(0x40631C, "e1031f32", "61008052", "Image-area label list: length 2 -> 3"),
    _entry(0x408EFC, "e1071f32", "e1008052", "17:9 resolution value list: length 6 -> 7"),
    _entry(0x408F54, "e1071f32", "e1008052", "17:9 resolution label list: length 6 -> 7"),
    _entry(0x40A58C, "e1071f32", "e1008052", "16:9 resolution value list: length 6 -> 7"),
    _entry(0x40A5E4, "e1071f32", "e1008052", "16:9 resolution label list: length 6 -> 7"),
]

_G3B_HOOK = [
    _entry(0x40CB04, "ff074091", "8bb57314",
           "Metadata constructor epilogue: branch to the cave at 0x20FA130"),
]

# Second cave, directly after the G2 cave. All 31 words are zero in the stock file.
_G3B_CAVE_START = 0x20FA130
_G3B_CAVE_WORDS = [
    ("e0d343f9", "x0 = image-area value list"),
    ("21008052", "w1 = 1 (image area 1)"),
    ("40878697", "bl DjiDataIntOptionList10_OnSetOption02"),
    ("20030010", "x0 = address of \"Open Gate\" (0x20FA1A0)"),
    ("625c8097", "bl EwNewStringAnsi"),
    ("e10300aa", "x1 = the new string"),
    ("e0cf43f9", "x0 = image-area label list"),
    ("058a8697", "bl DjiDataStringOptionList10_OnSetOption02"),
    ("e0a740f9", "x0 = 17:9 resolution value list"),
    ("01078052", "w1 = 56"),
    ("4a838697", "bl DjiDataIntOptionList20_OnSetOption06"),
    ("e03b41f9", "x0 = 16:9 resolution value list"),
    ("01078052", "w1 = 56"),
    ("47838697", "bl DjiDataIntOptionList20_OnSetOption06"),
    ("e0030090", "x0 = \"6K/3:2\" string resource page"),
    ("00400291", "x0 = \"6K/3:2\" string resource (0x2176090)"),
    ("8a608097", "bl EwLoadString"),
    ("e10300aa", "x1 = the string"),
    ("e0ab40f9", "x0 = 17:9 resolution label list"),
    ("97848697", "bl DjiDataStringOptionList20_OnSetOption06"),
    ("e0030090", "x0 = \"6K/3:2\" string resource page"),
    ("00400291", "x0 = \"6K/3:2\" string resource (0x2176090)"),
    ("84608097", "bl EwLoadString"),
    ("e10300aa", "x1 = the string"),
    ("e03f41f9", "x0 = 16:9 resolution label list"),
    ("91848697", "bl DjiDataStringOptionList20_OnSetOption06"),
    ("ff074091", "displaced: add sp, sp, #1, lsl #12"),
    ("5b4a8c17", "b 0x40cb08 (back to the epilogue)"),
    ("4f70656e", "data \"Open\""),
    ("20476174", "data \" Gat\""),
    ("65000000", "data \"e\" and terminator"),
]
_G3B_CAVE = [
    _entry(_G3B_CAVE_START + 4 * i, "00000000", word, "Cave 2: " + label)
    for i, (word, label) in enumerate(_G3B_CAVE_WORDS)
]

PATCH_SETS["g3a-restype-camera-model"] = {
    "experimental": True,
    "summary": "G2 plus resolution 56 in the 6K group in the third GetResType copy "
               "(camera model), for the main-screen 6K/4K/2K menu",
    "notes": [
        "Contains all 19 entries of g2-register-6k-3x2 (unchanged) plus two "
        "instructions in GuiModelCameraModel_GetResType, the same edit G2 makes "
        "in the other two copies. 21 entries.",
        "Verified in the binary: the three copies are identical apart from a "
        "string address and there is no fourth; emulated for values 0-129, only "
        "56 changes (4K -> 6K). This copy feeds the camera model's resolution-"
        "type value (the main-screen 6K/4K/2K menu) and two loops that build "
        "that menu's candidate list; those loops are the source of the "
        "'unkown resolution:56' traces seen with G2.",
        "Inferred, never observed on a camera: in open gate the traces stop and "
        "the main-screen menu shows 6K selected. Tapping 4K or 2K there is then "
        "expected to be refused with DJI's message, because no image-area-1 "
        "entry exists in those groups.",
        "Does not change the '--' main-screen label or the image-area list; "
        "that is g3-open-gate-ui.",
        "Observed on the camera with G2 alone (2026-11-28): record works in open "
        "gate and leaving through image area -> Full Frame does not crash. "
        "Nothing in this set beyond G2 has run on a camera.",
        "Needs the stock binary: a camera running g2-register-6k-3x2 (or any "
        "other set) must be restored with restore_gui_open_gate.py first.",
    ],
    "done": "In open gate the main-screen resolution menu should now show 6K "
            "selected, and 'unkown resolution:56' should no longer be traced.",
    "patches": list(_G2_PATCHES) + _G3A_RESTYPE,
}

PATCH_SETS["g3-open-gate-ui"] = {
    "experimental": True,
    "summary": "G2 + G3a plus open gate display and touchscreen switch-in: label "
               "6K/3:2 for resolution 56 and a third image-area option 'Open Gate'",
    "notes": [
        "Contains g2-register-6k-3x2 and the two g3a entries, plus: six list-"
        "length instructions in the metadata constructor, a branch at the end "
        "of that constructor, and a second cave (28 instructions and the text "
        "'Open Gate') directly after the G2 cave. The cave adds value 56 with "
        "DJI's own label '6K/3:2' to the 17:9 and 16:9 resolution label lists, "
        "and value 1 with the label 'Open Gate' to the image-area list. The "
        "program header now ends the executable segment at 0x20FA1AC. 59 entries.",
        "Verified in the binary (emulation of the metadata constructor, stock "
        "versus patched, repeated by an independent review): the constructor "
        "returns normally; the lists end as image area [2, 3, 1], 17:9 "
        "[54, 53, 35, 34, 20, 62, 56], 16:9 [51, 53, 29, 34, 15, 63, 56]; "
        "nothing else in the object differs. The file parses as an ELF with no "
        "segment overlap.",
        "The two resolution lists feed display items only (the main-screen "
        "label and the resolution value text). The selectable resolution menus "
        "use a separate 6K/4K/2K list that this set does not touch, so no new "
        "selectable resolution row is expected.",
        "Observed on the camera (2026-11-28, no crash or GUI restart, no "
        "'unkown resolution' trace): the image-area menu lists Full Frame, "
        "Super 35 and Open Gate. From Full Frame 6K ProRes RAW at 24.00, "
        "choosing Open Gate shows DJI's confirmation ('Change Image Area to "
        "Open Gate. The following settings will be changed: Resolution: "
        "6K/3:2') and then switches; the label reads 6K/3:2 and record works. "
        "Leaving to Full Frame or Super 35 works through the normal "
        "confirmation. In Full Frame 6K the label and resolution value are "
        "unchanged in 17:9 and 16:9.",
        "Observed limit: the switch-in works ONLY from 6K at or below 24 fps. "
        "From Super 35 (4K) or from Full Frame at 30 fps it is refused with "
        "DJI's message and nothing is sent (g4-open-gate-ui addresses this).",
        "Observed in open gate: changing the frame rate from 24.00 to 23.976 "
        "is sent and the mode holds; a clip was recorded at 23.976 but its "
        "content has not been checked. 25 and 30 fps are refused, and so are "
        "ProRes 4444 XQ, 422 HQ, 422 LT and H.264; each refusal restores the "
        "displayed value and sends nothing. A switch-in starting from 23.976 "
        "was not tried.",
        "Observed gaps: the image-area preview panel is empty for Open Gate "
        "(shows '--'), and the aspect-ratio item still offers 17:9 and 16:9 "
        "in open gate (g4-open-gate-ui addresses both).",
        "Read in code, never observed: on the 8K sensor head the 'Open Gate' "
        "row also appears (the image-area list is shared) and is expected to "
        "be refused, because no open gate entry is registered for that sensor. "
        "The label is not translated.",
        "A confirmed switch-in stores image area 1 as the user's preferred "
        "image area. Observed: after loading a normal User Profile, a frame-"
        "rate change in Full Frame stayed in Full Frame.",
        "ProRes RAW only; open gate in ProRes 422 HQ is not covered. The daemon "
        "still needs the 6008x4016 modes in video_id (imx410 conf).",
        "Needs the stock binary: a camera running any other set must be "
        "restored with restore_gui_open_gate.py first.",
    ],
    "done": "In open gate the main-screen label should read 6K/3:2, and the "
            "image-area menu should offer Open Gate (ProRes RAW only; the switch "
            "works only from 6K at or below 24 fps).",
    "patches": (_with_segment_end(_G2_PATCHES, "aca10f02", "0x20FA1AC")
                + _G3A_RESTYPE + _G3B_LENGTHS + _G3B_HOOK + _G3B_CAVE),
}

# --- G4 set: g3 plus the image-area preview panel, switch-in from any ProRes RAW
# state, and the aspect-ratio lock (applies to the stock binary) ---

# Preview-panel list lengths in the metadata constructor (mov w1, #2 -> #3).
_G4_PREVIEW_LENGTHS = [
    _entry(0x408810, "e1031f32", "61008052", "Preview name value list: length 2 -> 3"),
    _entry(0x408838, "e1031f32", "61008052", "Preview name label list: length 2 -> 3"),
    _entry(0x408878, "e1031f32", "61008052", "Preview size value list: length 2 -> 3"),
    _entry(0x4088A0, "e1031f32", "61008052", "Preview size label list: length 2 -> 3"),
    _entry(0x4088E0, "e1031f32", "61008052", "Preview diagram value list: length 2 -> 3"),
    _entry(0x408908, "e1031f32", "61008052", "Preview diagram bitmap list: length 2 -> 3"),
]

# Third cave block, directly after the g3 cave. All 30 words are zero in the stock
# file. It is entered from the g3 cave, whose "add sp" word becomes a branch.
_G4_CAVE_START = 0x20FA1AC
_G4_CAVE_LINK_OFFSET = 0x20FA198
_G4_CAVE_WORDS = [
    ("e0db43f9", "x0 = preview name value list"),
    ("21008052", "w1 = 1 (image area 1)"),
    ("6b868697", "bl DjiDataIntOptionList05_OnSetOption02"),
    ("40ffff10", "x0 = address of \"Open Gate\" (0x20FA1A0, g3 cave)"),
    ("435c8097", "bl EwNewStringAnsi"),
    ("e10300aa", "x1 = the new string"),
    ("e0e343f9", "x0 = preview name label list"),
    ("f0888697", "bl DjiDataStringOptionList05_OnSetOption02"),
    ("e0e743f9", "x0 = preview size value list"),
    ("21008052", "w1 = 1"),
    ("63868697", "bl DjiDataIntOptionList05_OnSetOption02"),
    ("20020010", "x0 = address of \"36x24mm\" (0x20FA21C)"),
    ("3b5c8097", "bl EwNewStringAnsi"),
    ("e10300aa", "x1 = the new string"),
    ("e0eb43f9", "x0 = preview size label list"),
    ("e8888697", "bl DjiDataStringOptionList05_OnSetOption02"),
    ("e0ef43f9", "x0 = preview diagram value list"),
    ("21008052", "w1 = 1"),
    ("5b868697", "bl DjiDataIntOptionList05_OnSetOption02"),
    ("800400f0", "x0 = GOT page of LcdResourceimg_frame_opengate"),
    ("008043f9", "x0 = LcdResourceimg_frame_opengate"),
    ("610400f0", "x1 = GOT page of __vmt_ResourcesBitmap"),
    ("215845f9", "x1 = __vmt_ResourcesBitmap"),
    ("68618097", "bl EwLoadResource"),
    ("e80745f9", "x8 = preview diagram bitmap list"),
    ("001d00f9", "bitmap array slot 2 = the open-gate diagram"),
    ("ff074091", "displaced: add sp, sp, #1, lsl #12"),
    ("3c4a8c17", "b 0x40cb08 (back to the epilogue)"),
    ("33367832", "data \"36x2\""),
    ("346d6d00", "data \"4mm\" and terminator"),
]
_G4_CAVE = [
    _entry(_G4_CAVE_START + 4 * i, "00000000", word, "Cave 3: " + label)
    for i, (word, label) in enumerate(_G4_CAVE_WORDS)
]


def _g3_cave_linked_to_g4():
    """Copy of the g3 cave with its "add sp" word replaced by a branch to the
    third cave block (which then does the "add sp" and returns)."""
    out = []
    for p in _G3B_CAVE:
        if p["offset"] == _G4_CAVE_LINK_OFFSET:
            assert p["patched"] == bytes.fromhex("ff074091")
            p = dict(p, patched=bytes.fromhex("05000014"),
                     label="Cave 2: b 0x20fa1ac (continue in cave 3)")
        out.append(p)
    return out


# Switch-in: resolution 56 as a sixth value in the IMX410 resolution priority
# list. The function tail is re-ordered to hold one more setter call; the word at
# 0x1DAF34 is alignment padding in the stock file.
_G4_SWITCH_IN = [
    _entry(0x1DAEE4, "a1008052", "c1008052", "Resolution priority list: length 5 -> 6"),
    _entry(0x1DAF20, "fd7b41a9", "81028052", "Priority list tail: w1 = 20"),
    _entry(0x1DAF24, "81028052", "cbff0294",
           "Priority list tail: bl DjiDataIntOptionList20_OnSetOption04"),
    _entry(0x1DAF28, "e00313aa", "fd7b41a9", "Priority list tail: restore x29, x30"),
    _entry(0x1DAF2C, "f30742f8", "01078052", "Priority list tail: w1 = 56"),
    _entry(0x1DAF30, "c8ff0214", "f30742f8", "Priority list tail: restore x19, free frame"),
    _entry(0x1DAF34, "00000000", "cdff0214",
           "Priority list tail (was padding): b DjiDataIntOptionList20_OnSetOption05"),
]

# Aspect-ratio lock: DJI's own "ratio item disabled" mask gains resolution 56.
_G4_RATIO_LOCK = [
    _entry(0x2F22F8, "0a84e0f2", "0aa4e0f2",
           "UpdateResRatioEnable: lock mask {34, 53, 58} -> {34, 53, 56, 58}"),
]

PATCH_SETS["g4-open-gate-ui"] = {
    "experimental": True,
    "summary": "g3 plus: Open Gate switch-in from any ProRes RAW state, the image-"
               "area preview panel for Open Gate, and the aspect-ratio item locked "
               "in open gate",
    "notes": [
        "Contains every g3-open-gate-ui entry (three with new values: the two "
        "program-header entries and one g3 cave word that now branches on), "
        "plus 44 new entries: 7 in the resolution priority list constructor, 1 "
        "in UpdateResRatioEnable, 6 list lengths and a 30-word third cave block "
        "for the preview panel. The executable segment now ends at 0x20FA224. "
        "103 entries. Ran on the camera on 2026-11-28 with no crash, no GUI "
        "restart and no 'unkown resolution' trace.",
        "SWITCH-IN. Verified in the binary (disassembly and emulation by two "
        "sessions): g3 refused the switch from 4K or above 24 fps because DJI's "
        "resolution priority list for this sensor did not contain 56; this set "
        "adds it. The list has two readers, the image-area and codec selectors, "
        "and both filter by image area first; a sweep of 3,136 Full Frame and "
        "Super 35 selections gave identical results with and without the "
        "change. Frame-rate, project-rate and 6K/4K/2K changes do not read the "
        "list.",
        "Observed on the camera: choosing Open Gate from ProRes RAW asks for "
        "DJI's confirmation and then switches. From Super 35 4K at 23.976 the "
        "request is open gate at 23.976 and the mode holds; from Full Frame 6K "
        "at 30 the confirmation also lists the frame rate and the request is "
        "at 24.00, sensor and project. Rate rule (read in code, consistent "
        "with both): 23.976 is kept, 24.00 is kept, anything above 24 becomes "
        "24.00. The g3 behaviour is unchanged: switch-in from 6K at 24.00, "
        "record, 23.976 holding in open gate, 25 and 30 refused there, and "
        "both exits. Not tried: switch-in from Full Frame 4K or 2K.",
        "S&Q (slow and quick), observed on the camera: with S&Q on, a switch-in "
        "from a sensor rate above 24 requests sensor 24.00 and keeps the "
        "project rate (seen with project 30 and project 60), and the daemon "
        "accepts it; the main screen then shows for example '60/24'. In open "
        "gate with S&Q on, sensor rates 1 to 24 were accepted with project 24 "
        "and 23.976, and sensor 24 with project 29.97, 30, 50 and 60; sensor "
        "60 was refused. Clips were recorded in several of these states; "
        "their content has not been checked. Read in code, not checked on the "
        "camera: the switch-in overwrites the stored S&Q sensor rate.",
        "Other codecs are still refused with DJI's message and nothing is sent "
        "(observed on the camera from ProRes 422 LT 2K and from H.264 4K; "
        "g5-open-gate-ui changes this). In open gate, re-selecting ProRes RAW "
        "in the codec menu now resolves to the open gate format instead of a "
        "refusal (verified by emulation, not tried on the camera). ProRes 422 "
        "HQ open gate is not covered.",
        "ASPECT RATIO. Verified in the binary: DJI disables the aspect-ratio "
        "item when the resolution is 34, 53 or 58, the values its own lookup "
        "treats as having no 17:9/16:9 ratio; that lookup returns the same for "
        "56, and this set adds 56 to the mask. Emulated for values 0-129: only "
        "56 changes. Entering open gate does not alter the stored ratio. "
        "Observed on the camera: in open gate the item is greyed out and "
        "shows the stored ratio (17:9 or 16:9), and the resolution value "
        "shows 6K/3:2.",
        "PREVIEW PANEL. Verified in the binary: the panel looks up name, size "
        "and diagram in three lists that held only image areas 2 and 3; this "
        "set adds image area 1 with 'Open Gate', '36x24mm' and DJI's own unused "
        "open-gate diagram (LcdResourceimg_frame_opengate, decoded: the outer "
        "3:2 rectangle highlighted). Emulation of the metadata constructor: "
        "only those six lists change. The diagram is stored in the list's array "
        "slot directly because the class has setters for two entries only; "
        "verified in the runtime library: the garbage collector traces that "
        "slot. Observed on the camera: the panel shows the open-gate diagram "
        "with 'Open Gate' and '36x24mm' and follows the wheel through all "
        "three rows. Neither caption is translated.",
        "8K sensor head (read in code, never observed): the 'Open Gate' row and "
        "its preview appear there too, and selecting it is expected to be "
        "refused, because no open gate entry is registered for that sensor and "
        "its priority list is a different one that this set does not touch.",
        "A confirmed switch-in stores image area 1 as the user's preferred "
        "image area (observed with g3: no effect on later frame-rate changes "
        "in Full Frame). The daemon still needs the 6008x4016 modes in "
        "video_id (imx410 conf).",
        "Needs the stock binary: a camera running any other set must be "
        "restored with restore_gui_open_gate.py first.",
    ],
    "done": "Open Gate should now be selectable from any ProRes RAW state, its "
            "preview panel should show the open-gate diagram, and the aspect-"
            "ratio item should be locked while in open gate.",
    "patches": (_with_segment_end(_G2_PATCHES, "24a20f02", "0x20FA224",
                                  covers="all three cave blocks")
                + _G3A_RESTYPE + _G3B_LENGTHS + _G3B_HOOK + _g3_cave_linked_to_g4()
                + _G4_PREVIEW_LENGTHS + _G4_CAVE + _G4_SWITCH_IN + _G4_RATIO_LOCK),
}

# --- G5 set: g4 plus the row order Open Gate / Full Frame / Super 35 and the
# switch-in from any codec (applies to the stock binary) ---

_G4_PATCHES = PATCH_SETS["g4-open-gate-ui"]["patches"]


def _with_patched(patches, overrides):
    """Copy of `patches` in which the entries at the offsets in `overrides`
    ({offset: (patched_hex, label)}) get a new patched value and label. Every
    offset in `overrides` must be present in `patches`."""
    out = []
    seen = set()
    for p in patches:
        if p["offset"] in overrides:
            patched_hex, label = overrides[p["offset"]]
            p = dict(p, patched=bytes.fromhex(patched_hex), label=label)
            seen.add(p["offset"])
        out.append(p)
    assert seen == set(overrides)
    return out


# Row order. Eight lists hold one row per image area and stay index-aligned. The
# metadata constructor writes slots 0 and 1 and the g3/g4 caves write slot 2; the
# new order is Open Gate (1), Full Frame (2), Super 35 (3). Value lists get new
# constants; string setters are retargeted to the next slot; the bitmap list,
# which has setters for two slots only, gets one direct array store.
_G5_ORDER_NEW = [
    _entry(0x406300, "e1031f32", "21008052", "Image-area values: slot 0 = 1 (Open Gate)"),
    _entry(0x40630C, "e1070032", "41008052", "Image-area values: slot 1 = 2 (Full Frame)"),
    _entry(0x40633C, "6559fa97", "7759fa97", "Image-area labels: Full Frame string -> slot 1"),
    _entry(0x406354, "7159fa97", "8359fa97", "Image-area labels: Super 35 string -> slot 2"),
    _entry(0x40881C, "e1031f32", "21008052", "Preview name values: slot 0 = 1"),
    _entry(0x408828, "e1070032", "41008052", "Preview name values: slot 1 = 2"),
    _entry(0x408858, "284ffa97", "3a4ffa97", "Preview name labels: Full Frame -> slot 1"),
    _entry(0x408870, "344ffa97", "464ffa97", "Preview name labels: S35 -> slot 2"),
    _entry(0x408884, "e1031f32", "21008052", "Preview size values: slot 0 = 1"),
    _entry(0x408890, "e1070032", "41008052", "Preview size values: slot 1 = 2"),
    _entry(0x4088C0, "0e4ffa97", "204ffa97", "Preview size labels: 36x19mm -> slot 1"),
    _entry(0x4088D8, "1a4ffa97", "2c4ffa97", "Preview size labels: 24.5x13mm -> slot 2"),
    _entry(0x4088EC, "e1031f32", "21008052", "Preview diagram values: slot 0 = 1"),
    _entry(0x4088F8, "e1070032", "41008052", "Preview diagram values: slot 1 = 2"),
    _entry(0x40C244, "993dfa97", "9f3dfa97", "Preview bitmaps: full-frame diagram -> slot 1"),
    _entry(0x40C260, "983dfa97", "011c00f9",
           "Preview bitmaps: S35 diagram -> array slot 2 (str x1, [x0, #0x38])"),
]

# g4 entries whose patched value changes in g5: the two program-header entries
# and eight words in the g3 and g4 caves.
_G5_CHANGED_G4 = {
    0xD0: ("58a40f02", "Program header #2 p_filesz: RX segment end 0x20FA0A4 -> "
                       "0x20FA458 (covers all four cave blocks)"),
    0xD8: ("58a40f02", "Program header #2 p_memsz: RX segment end 0x20FA0A4 -> "
                       "0x20FA458 (covers all four cave blocks)"),
    0x20FA134: ("61008052", "Cave 2: w1 = 3 (image-area values slot 2 = Super 35)"),
    0x20FA14C: ("e1898697", "Cave 2: bl DjiDataStringOptionList10_OnSetOption00 "
                            "(\"Open Gate\" -> slot 0)"),
    0x20FA1B0: ("61008052", "Cave 3: w1 = 3 (preview name values slot 2)"),
    0x20FA1C8: ("cc888697", "Cave 3: bl DjiDataStringOptionList05_OnSetOption00 "
                            "(\"Open Gate\" -> slot 0)"),
    0x20FA1D0: ("61008052", "Cave 3: w1 = 3 (preview size values slot 2)"),
    0x20FA1E8: ("c4888697", "Cave 3: bl DjiDataStringOptionList05_OnSetOption00 "
                            "(\"36x24mm\" -> slot 0)"),
    0x20FA1F0: ("61008052", "Cave 3: w1 = 3 (preview diagram values slot 2)"),
    0x20FA210: ("001500f9", "Cave 3: bitmap array slot 0 = the open-gate diagram"),
}

# Switch-in from any codec: in the image-area selector, the call that fetches the
# current codec goes through a fourth cave block. For image area 1 it returns
# ProRes RAW (1100) when 1100 is in the codec item's current value list.
_G5_CODEC_HOOK = [
    _entry(0x1DDA64, "e5fdff97", "67727c94",
           "SelectBestWithFov: bl GetCurrentUiCodec -> bl 0x20fa400 (cave 4)"),
]

# Fourth cave block. All 22 words are zero in the stock file. 0x20FA224-0x20FA3FF
# stays zero.
_G5_CAVE_START = 0x20FA400
_G5_CAVE_WORDS = [
    ("fd7bbea9", "stp x29, x30, [sp, #-0x20]!"),
    ("f50b00f9", "save x21"),
    ("7c8b8397", "bl BlocModelCamRecFmtModel_GetCurrentUiCodec (the displaced call)"),
    ("f503002a", "w21 = current codec"),
    ("9f060071", "requested image area == 1 ?"),
    ("a1010054", "no: return the current codec"),
    ("600400f0", "x0 = GOT page of the metadata object"),
    ("00f443f9", "x0 = metadata object descriptor"),
    ("610400f0", "x1 = GOT page of its class"),
    ("21f843f9", "x1 = metadata class"),
    ("145f8097", "bl EwGetAutoObject"),
    ("08ab8c52", "w8 = 0x6558"),
    ("006868f8", "x0 = codec item's current value list"),
    ("a00000b4", "none: return the current codec"),
    ("81898052", "w1 = 1100 (ProRes RAW)"),
    ("c9958697", "bl list index of value"),
    ("4000f837", "not in the list: return the current codec"),
    ("95898052", "w21 = 1100"),
    ("e003152a", "w0 = w21"),
    ("f50b40f9", "restore x21"),
    ("fd7bc2a8", "ldp x29, x30, [sp], #0x20"),
    ("c0035fd6", "ret"),
]
_G5_CAVE = [
    _entry(_G5_CAVE_START + 4 * i, "00000000", word, "Cave 4: " + label)
    for i, (word, label) in enumerate(_G5_CAVE_WORDS)
]

PATCH_SETS["g5-open-gate-ui"] = {
    "experimental": True,
    "summary": "g4 plus: image-area rows in the order Open Gate, Full Frame, "
               "Super 35, and Open Gate switch-in from any codec (falls back to "
               "ProRes RAW)",
    "notes": [
        "Contains every g4-open-gate-ui entry (ten with new values: the two "
        "program-header entries and eight words in the g3 and g4 caves), plus "
        "39 new entries: 16 in the metadata constructor for the row order, 1 "
        "hook in the image-area selector and a 22-word fourth cave block at "
        "0x20FA400. The executable segment now ends at 0x20FA458. 142 entries. "
        "Observed on the camera (2026-11-28): the row order, and Open Gate "
        "chosen from ProRes RAW, 422 HQ, 422 LT, 4444 XQ and H.264. The '3:2' "
        "ratio label is NOT in this set; the aspect-ratio item is as in g4.",
        "ROW ORDER. Verified in the binary (emulation of the metadata "
        "constructor by two sessions): the eight per-row lists (the menu's "
        "values and labels, and the preview panel's three value lists with "
        "its name, size and diagram lists) all end in the order Open Gate, "
        "Full Frame, Super 35, and nothing else in the object changes. Full "
        "Frame and Super 35 still use DJI's own localized strings and "
        "diagrams; only the slot they are stored in changes.",
        "Read in code: every use found looks up by image-area value, not by "
        "row number: the menu's starting row, the selection, the per-row "
        "selectable flags, the wheel, the preview panel, the confirmation and "
        "trace text, the main-screen resolution button, and metadata item "
        "+0x6588, which shares the two menu lists for label-of-current-value "
        "lookups. No stored row index was found. Limit: a generic user reached "
        "only through pointers would not show in a search by offset. Observed "
        "on the camera: the menu and preview in the new order.",
        "SWITCH-IN FROM ANY CODEC. Verified in the binary (disassembly and "
        "emulation by two sessions): g4 refused Open Gate from H.264 and "
        "ProRes 422 because the image-area selector keeps the current codec "
        "and the only open gate entry is ProRes RAW. In this set, when Open "
        "Gate is chosen, the selector uses ProRes RAW if value 1100 is in the "
        "codec item's current list. DJI puts 1100 in that list only when the "
        "licence allows ProRes RAW, the same condition under which the codec "
        "menu offers it; there is no media check here, and none was found in "
        "DJI's codec menu. Without 1100 in the list the switch-in is refused "
        "as in g4.",
        "The override is reached only when Open Gate is selected and has no "
        "direct match. Selecting Full Frame or Super 35, codec changes "
        "(including in open gate), frame-rate, project-rate and 6K/4K/2K "
        "changes, User Profile loads and the 8K head do not reach it; 4,704 "
        "selections gave identical results with and without the change.",
        "Observed on the camera (2026-11-28): from ProRes 4444 XQ, 422 HQ, 422 "
        "LT and H.264, the confirmation listed the change to ProRes RAW, and "
        "the camera then set Open Gate, ProRes RAW, 6K/3:2 (from 30 fps at "
        "24.00). Cancel in the confirmation set nothing. After the switch-ins "
        "from 422 HQ and 422 LT the camera recorded in open gate. "
        "Read in code: confirming sends one request, with the fields DJI's own "
        "codec-menu change to ProRes RAW sends (codec, RAW profile, bit depth, "
        "quality, rates), plus image area and resolution, all taken from the "
        "open gate entry, whose codec fields equal DJI's Full Frame 6K ProRes "
        "RAW entry. As for every ProRes RAW format, stock code sends quality "
        "'Normal' (the camera's trace shows Normal) and turns the "
        "dynamic-range option off. "
        "Not examined: settings outside the record format (LUT, EI) that the "
        "daemon may adjust itself. The test compared only the dynamic-range "
        "and LUT settings shown on the screen.",
        "The previous codec is NOT restored on leaving open gate: the camera "
        "stays in ProRes RAW until another codec is selected.",
        "S&Q (slow and quick), observed on the camera with g4: with S&Q on, a "
        "switch-in from a sensor rate above 24 requests sensor 24.00 and keeps "
        "the project rate (seen with project 30 and 60), and the daemon "
        "accepts it. In open gate, sensor rates 1 to 24 were accepted with "
        "project 24 and 23.976, and sensor 24 with project 29.97, 30, 50 and "
        "60; sensor 60 was refused. Clip content from these states has not "
        "been checked. Observed with this set: with S&Q on, a switch-in from "
        "H.264 at sensor 60 and project 30 set ProRes RAW at sensor 24 and "
        "project 30.",
        "8K sensor head (read in code, never observed): the lists are shared, "
        "so 'Open Gate' is the top row there too, with its preview, and "
        "selecting it is still refused, because no open gate entry is "
        "registered for that sensor. The menu opens on the current image "
        "area, not on the top row.",
        "Unchanged from g4 and observed on the camera with it: switch-in from "
        "ProRes RAW with the rate rule (23.976 kept, 24.00 kept, above 24 "
        "becomes 24.00), the preview panel, the greyed aspect-ratio item, and "
        "both exits. ProRes 422 HQ open gate is not covered. The daemon still "
        "needs the 6008x4016 modes in video_id (imx410 conf).",
        "Needs the stock binary: a camera running any other set must be "
        "restored with restore_gui_open_gate.py first.",
    ],
    "done": "The image-area menu should list Open Gate, Full Frame, Super 35, and "
            "Open Gate should be selectable from any codec when ProRes RAW is "
            "licensed (the codec becomes ProRes RAW and stays so on leaving).",
    "patches": (_with_patched(_G4_PATCHES, _G5_CHANGED_G4)
                + _G5_ORDER_NEW + _G5_CODEC_HOOK + _G5_CAVE),
}


# --- g6: playback label "6K(3:2)" for 6008x4016 clips ---------------------------
# LcdPlaybackUtils_GetSizeStr (0x3e9460) compares the clip size with 30 of the 31
# sizes in its table and returns DJI's label for the one that matches. 6008x4016
# is in the table (object +0xe8) but is never compared, so an open-gate clip gets
# the generic text "6008X4016". The last instruction before that generic text
# goes through a fifth cave block that makes the missing comparison.
_G6_LABEL_HOOK = [
    _entry(0x3E965C, "d30a0034", "81437414",
           "GetSizeStr, after the last size comparison: cbz w19, 0x3e97b4 -> "
           "b 0x20fa460 (cave 5)"),
]

# Fifth cave block. All 14 words are zero in the stock file. 0x20FA458-0x20FA45F
# stays zero.
_G6_CAVE_START = 0x20FA460
_G6_CAVE_WORDS = [
    ("817640f9", "x1 = table entry +0xe8 (6008x4016)"),
    ("e00313aa", "x0 = the clip size"),
    ("04608097", "bl EwCompPoint"),
    ("80000034", "equal: go to the label (0x20fa47c)"),
    ("53000034", "displaced test: size is zero -> 0x20fa478"),
    ("7bbc8b17", "b 0x3e9660 (stock generic text, width X height)"),
    ("cfbc8b17", "b 0x3e97b4 (stock \"--\")"),
    ("a0000010", "x0 = address of \"6K(3:2)\" (0x20FA490)"),
    ("fd7b42a9", "stock epilogue: ldp x29, x30, [sp, #0x20]"),
    ("f44f41a9", "stock epilogue: ldp x20, x19, [sp, #0x10]"),
    ("f50743f8", "stock epilogue: ldr x21, [sp], #0x30"),
    ("8f5b8017", "b EwNewStringAnsi (tail call, as stock does with EwLoadString)"),
    ("364b2833", "data \"6K(3\""),
    ("3a322900", "data \":2)\" and terminator"),
]
_G6_CAVE = [
    _entry(_G6_CAVE_START + 4 * i, "00000000", word, "Cave 5: " + label)
    for i, (word, label) in enumerate(_G6_CAVE_WORDS)
]

PATCH_SETS["g6-open-gate-ui"] = {
    "experimental": True,
    "summary": "g5 plus: playback and the clip detail panel label a 6008x4016 "
               "clip \"6K(3:2)\" instead of \"6008X4016\"",
    "notes": [
        "Contains every g5-open-gate-ui entry (the two program-header entries "
        "with new values), plus 15 new entries: 1 hook in "
        "LcdPlaybackUtils_GetSizeStr and a 14-word fifth cave block at "
        "0x20FA460. The executable segment now ends at 0x20FA498. 157 entries. "
        "Observed on the camera (2026-11-29): an open-gate clip read "
        "\"6K(3:2)\" in the playback top bar and in the file list's detail "
        "panel. Everything else is g5; read the g5 notes for it.",
        "Verified in the binary (disassembly and emulation): for a clip size "
        "of 6008x4016 the function returns a new string \"6K(3:2)\", made "
        "with EwNewStringAnsi as the \"Open Gate\" text is. For every other "
        "size the result is the stock one: all 31 table sizes, zero and "
        "unknown sizes were run on the stock and the patched binary.",
        "Read in code: the function has two callers, the clip detail panel "
        "of the file list and the playback page. Both hand the text to a "
        "display object; neither parses it. DJI's size labels are used "
        "nowhere else. Cosmetic only: nothing is sent to the camera service.",
        "Not changed: DJI labels 8192x5456 (8K open gate) \"8K(16:9)\", the "
        "same label as 7680x4320.",
        "Needs the stock binary: a camera running any other set, g5 included, "
        "must be restored with restore_gui_open_gate.py first.",
    ],
    "done": "As g5. In playback and in the file list's detail panel, an "
            "open-gate clip should read \"6K(3:2)\".",
    "patches": (_with_segment_end(PATCH_SETS["g5-open-gate-ui"]["patches"],
                                  "98a40f02", "0x20FA498",
                                  covers="all five cave blocks")
                + _G6_LABEL_HOOK + _G6_CAVE),
}


# The set chosen with --patch-set; filled in by main() before any camera work.
PATCHES = []


def print_patch_sets():
    print("Patch sets (none is applied by default):")
    for name, ps in PATCH_SETS.items():
        tag = " [EXPERIMENTAL - needs --experimental]" if ps["experimental"] else ""
        print(f"\n  {name}{tag}")
        print(f"    {ps['summary']}")
        for line in ps["notes"]:
            print(f"    - {line}")
        for p in ps["patches"]:
            print(f"    0x{p['offset']:X}: {p['original'].hex()} -> {p['patched'].hex()}  {p['label']}")


def _adb_cmd(args, timeout=120):
    try:
        result = subprocess.run(
            ["adb", "-s", ADB_TARGET] + args,
            capture_output=True, text=True, timeout=timeout,
        )
        return result.returncode, (result.stdout.strip() or result.stderr.strip())
    except subprocess.TimeoutExpired:
        return 1, "timeout"
    except OSError as e:
        return 1, str(e)


def _classify_bytes(data):
    """Classify against the chosen patch set: 'stock', 'patched' or 'unknown'.

    'unknown' includes a binary patched with a different set: restore stock
    first.
    """
    if not PATCHES:
        # No set chosen: all() over nothing would call any binary "patched".
        return "unknown"
    stock = all(data[p["offset"]:p["offset"]+4] == p["original"] for p in PATCHES)
    patched = all(data[p["offset"]:p["offset"]+4] == p["patched"] for p in PATCHES)
    if patched:
        return "patched"
    elif stock:
        return "stock"
    return "unknown"


def pull_and_check():
    """Pull GUI binary once, return (state, local_path) or (error_state, None).

    The copy goes into a new private folder (mod_common.pull_private), never
    to a fixed name in the shared temp folder: this runs as root. The caller
    removes it with _drop_copy(). On the error return or an exception it is
    removed here, and in any case when the script ends.
    """
    print("  Pulling dji_gui_lcd (35MB)...")
    rc, out, local, folder = mod_common.pull_private(GUI_PATH, timeout=180, run=_adb_cmd)
    try:
        state, path = _check_pulled(rc, out, local)
    except BaseException:
        mod_common.remove_private_folder(folder)
        raise
    if path is None:
        mod_common.remove_private_folder(folder)
    return state, path


def _drop_copy(local_path):
    """Remove a copy from pull_and_check() and its private folder."""
    if local_path:
        mod_common._remove_file(local_path)
        mod_common.remove_private_folder(os.path.dirname(local_path))


def _check_pulled(rc, out, local):
    if rc != 0:
        print(f"  Pull: FAIL - {out}")
        return "error", None
    print("  Pull: OK")

    with open(local, "rb") as f:
        data = f.read()

    state = _classify_bytes(data)
    if state == "unknown":
        for p in PATCHES:
            actual = data[p["offset"]:p["offset"]+4]
            print(f"  {p['label']}: got {actual.hex()}, "
                  f"expected stock={p['original'].hex()} or patched={p['patched'].hex()}")
    return state, local


def _exists(path):
    rc, out = adb_shell(f"[ -e {path} ] && echo exists", timeout=10)
    return rc == 0 and "exists" in out


def remote_sha256(path):
    """SHA256 of a file on the camera, or None if it could not be read."""
    rc, out = adb_shell(f"sha256sum {path}", timeout=120)
    if rc != 0 or not out:
        return None
    digest = out.split()[0].lower()
    return digest if re.fullmatch(r"[0-9a-f]{64}", digest) else None


def check_meta(path, expected_size=None):
    """Check owner, mode, SELinux label (and optionally size) of a camera file.

    The label matters most: init refuses to start dji_gui_lcd unless the binary
    is labelled SELINUX_CTX, even when SELinux is Permissive.
    """
    rc, out = adb_shell(f"ls -lZ {path}", timeout=10)
    parts = out.split() if rc == 0 else []
    # -rwxr-xr-x 1 root shell u:object_r:dji_services_exec:s0 35336928 /system/bin/...
    if len(parts) < 6:
        print(f"  Metadata {path}: FAIL - cannot read ({out})")
        return False
    mode, owner, group, ctx, size = parts[0], parts[2], parts[3], parts[4], parts[5]
    problems = []
    if mode != GUI_MODE:
        problems.append(f"mode {mode} (want {GUI_MODE})")
    if (owner, group) != GUI_OWNER:
        problems.append(f"owner {owner}:{group} (want {':'.join(GUI_OWNER)})")
    if ctx != SELINUX_CTX:
        problems.append(f"label {ctx} (want {SELINUX_CTX})")
    if expected_size is not None and size != str(expected_size):
        problems.append(f"size {size} (want {expected_size})")
    if problems:
        print(f"  Metadata {path}: FAIL - " + "; ".join(problems))
        return False
    print(f"  Metadata {path}: OK ({owner}:{group} {mode} {ctx})")
    return True


def check_installed_file(path, expected_sha, expected_size=None):
    """Full check of a camera file: SHA256 plus owner/mode/label/size."""
    actual = remote_sha256(path)
    if actual != expected_sha:
        print(f"  SHA256 {path}: FAIL - got {actual}, want {expected_sha}")
        return False
    print(f"  SHA256 {path}: OK")
    return check_meta(path, expected_size)


def fix_metadata(path):
    """Give a freshly created file the owner, mode and label init requires."""
    rc, out = adb_shell(
        f"chown {':'.join(GUI_OWNER)} {path} && chmod 755 {path}"
        f" && chcon {SELINUX_CTX} {path}", timeout=20)
    if rc != 0:
        print(f"  Fix metadata {path}: FAIL - {out}")
        return False
    return True


def relabel_and_verify(path, expected_sha, expected_size=None):
    """restorecon by path, verify; if the label is still wrong, chcon and re-verify.

    restorecon depends on the camera's file_contexts lookup. If that ever
    resolves to the generic system_file label it would undo a correct chcon,
    so the explicit chcon is the fallback and the final word.
    """
    rc, out = adb_shell(f"restorecon -v {path}", timeout=20)
    if rc != 0:
        print(f"  restorecon: rc={rc} {out}")
    if check_installed_file(path, expected_sha, expected_size):
        return True
    if remote_sha256(path) != expected_sha:
        return False
    print("  Contents are correct but metadata is not; setting it explicitly...")
    return fix_metadata(path) and check_installed_file(path, expected_sha, expected_size)


def install_staged(expected_sha, expected_size=None):
    """Verify GUI_STAGED, rename it over GUI_PATH, relabel by path, re-verify.

    Nothing on the camera has changed until the rename, which is atomic and
    does not hit text-file-busy. Returns True if GUI_PATH is verified afterwards.
    """
    print("  Verifying staged file...")
    if not check_installed_file(GUI_STAGED, expected_sha, expected_size):
        return False
    adb_shell("sync", timeout=60)

    rc, out = adb_shell(f"mv -f {GUI_STAGED} {GUI_PATH}", timeout=30)
    if rc != 0:
        print(f"  Rename: FAIL - {out}")
        return False
    print("  Rename: OK")

    print("  Verifying installed file...")
    ok = relabel_and_verify(GUI_PATH, expected_sha, expected_size)
    adb_shell("sync", timeout=60)
    return ok


def rollback_to_stock_link():
    """Rename the stock hard link back over GUI_PATH. Returns True if verified."""
    if not _exists(GUI_STOCK_LINK):
        print(f"  Rollback: FAIL - {GUI_STOCK_LINK} not found")
        return False
    rc, out = adb_shell(f"mv -f {GUI_STOCK_LINK} {GUI_PATH}", timeout=30)
    if rc != 0:
        print(f"  Rollback rename: FAIL - {out}")
        return False
    ok = relabel_and_verify(GUI_PATH, STOCK_SHA256)
    adb_shell("sync", timeout=60)
    print(f"  Rollback to stock binary: {'OK' if ok else 'FAIL'}")
    return ok


def backup_gui():
    """Keep a verified stock copy in /data.

    This is a copy, not a hard link: /data and /system are different
    filesystems. Its label does not matter because the restore script stages
    it and sets the label before installing it.
    """
    if _exists(GUI_BACKUP):
        if remote_sha256(GUI_BACKUP) == STOCK_SHA256:
            print("  Backup already exists (SHA256 verified), skipping.")
            return True
        print("  Existing backup does not match stock SHA256, replacing it.")
    rc, out = adb_shell(f"cp {GUI_PATH} {GUI_BACKUP}", timeout=60)
    if rc != 0:
        print(f"  Backup: FAIL - {out}")
        return False
    ok = remote_sha256(GUI_BACKUP) == STOCK_SHA256
    print(f"  Backup: {'OK (SHA256 verified)' if ok else 'FAIL - SHA256 mismatch'}")
    return ok


def _ensure_stock_link():
    """Hard-link the stock inode as GUI_STOCK_LINK for instant rollback."""
    if _exists(GUI_STOCK_LINK):
        if remote_sha256(GUI_STOCK_LINK) == STOCK_SHA256:
            print("  Rollback link already exists (SHA256 verified).")
            return True
        print("  Stale rollback link does not match stock, recreating it.")
        adb_shell(f"rm -f {GUI_STOCK_LINK}", timeout=10)
    rc, out = adb_shell(f"ln {GUI_PATH} {GUI_STOCK_LINK}", timeout=10)
    if rc != 0 or remote_sha256(GUI_STOCK_LINK) != STOCK_SHA256:
        print(f"  Rollback link: FAIL - {out or 'not the stock binary'}")
        adb_shell(f"rm -f {GUI_STOCK_LINK}", timeout=10)
        return False
    print(f"  Rollback link: OK ({GUI_STOCK_LINK})")
    return True


def apply_patches(local_path):
    """Patch the pulled binary, stage it in /system/bin, rename it into place.

    Returns the SHA256 of the patched binary, or None on failure. On failure
    the camera is left running the stock binary.
    """
    try:
        with open(local_path, "rb") as f:
            data = bytearray(f.read())

        for p in PATCHES:
            actual = data[p["offset"]:p["offset"]+4]
            if actual != p["original"]:
                print(f"  FAIL: {p['label']}")
                print(f"    Expected {p['original'].hex()}, got {actual.hex()}")
                return None
            data[p["offset"]:p["offset"]+4] = p["patched"]
            print(f"  Patched: {p['label']}")

        patched_sha = hashlib.sha256(data).hexdigest()
        patched_size = len(data)
        print(f"  Patched SHA256: {patched_sha}")

        with open(local_path, "wb") as f:
            f.write(data)

        print(f"  Pushing patched binary to {GUI_STAGED}...")
        rc, out = _adb_cmd(["push", local_path, GUI_STAGED], timeout=180)
        if rc != 0:
            print(f"  Push: FAIL - {out}")
            return None
        print("  Push: OK")

        if not fix_metadata(GUI_STAGED):
            return None
        if not _ensure_stock_link():
            return None

        if not install_staged(patched_sha, patched_size):
            # Before the rename the target is untouched and this is a no-op
            # check; after it, put the stock inode back.
            if remote_sha256(GUI_PATH) != STOCK_SHA256:
                rollback_to_stock_link()
            return None
        print("  Install: OK")
        return patched_sha

    finally:
        adb_shell(f"rm -f {GUI_STAGED}", timeout=10)
        _drop_copy(local_path)


def verify_patches():
    """Verify patches are applied on camera by re-pulling and checking."""
    state, local = pull_and_check()
    _drop_copy(local)
    ok = state == "patched"
    print(f"  Verify: {'PASS' if ok else 'FAIL'} (state={state})")
    return ok


def _gui_pid():
    rc, out = adb_shell("pidof dji_gui_lcd", timeout=10)
    first = out.split()[0] if rc == 0 and out.strip() else ""
    return first if first.isdigit() else ""


# init logs ordinary lifecycle lines for every stop/start ("starting service",
# "Sending signal 9", "killed by signal 9"). Only these mean something is wrong.
_INIT_FAILURE = re.compile(
    r"incorrect label|no domain transition|could not (start|restart|ctl)"
    r"|cannot find|cannot execve|exited with status [1-9]"
    r"|(killed by|received) signal (4|5|6|7|8|11|31)\b", re.IGNORECASE)


def _init_errors():
    """init failure messages about the GUI service (empty set when healthy)."""
    _, out = adb_shell("dmesg | grep -iE 'dji_gui_lcd|incorrect label'", timeout=20)
    return {line.strip() for line in out.splitlines()
            if "init" in line and _INIT_FAILURE.search(line)}


def _wait_gui_gone(seconds):
    for _ in range(seconds):
        if not _gui_pid():
            return True
        time.sleep(1)
    return not _gui_pid()


def _stop_gui():
    """Stop the GUI through init. Returns True once the process is gone."""
    adb_shell("stop dji_gui_lcd", timeout=10)
    if _wait_gui_gone(6):
        return True
    # Same effect through the property trigger in hg330_local_gui.rc.
    print("  'stop' had no effect, trying setprop dji.gui_lcd 0...")
    adb_shell("setprop dji.gui_lcd 0", timeout=10)
    return _wait_gui_gone(6)


def _wait_gui_running(tries):
    pid = state = ""
    for _ in range(tries):
        time.sleep(2)
        pid = _gui_pid()
        _, state = adb_shell("getprop init.svc.dji_gui_lcd", timeout=10)
        state = state.strip()
        if pid and state == "running":
            break
    return pid, state


def _tombstones():
    _, out = adb_shell("ls -l /data/tombstones/ 2>/dev/null", timeout=10)
    return out


def _process_domain(pid):
    _, out = adb_shell("ps -AZ | grep dji_gui_lcd", timeout=10)
    for line in out.splitlines():
        if pid in line.split():
            return line.split()[0]
    _, out = adb_shell(f"cat /proc/{pid}/attr/current", timeout=10)
    return out.strip().strip("\x00")


def restart_and_check(expected_sha):
    """Restart the GUI through init and verify it is healthy.

    Returns True only if init reports the service running, in the
    dji_services domain, executing the expected binary, with a stable PID and
    no new init errors or tombstones.
    """
    old_pid = _gui_pid()
    errors_before = _init_errors()
    tombstones_before = _tombstones()

    print("  stop dji_gui_lcd...")
    gone = False
    try:
        gone = _stop_gui()
    finally:
        # Always ask init to start it again, even on Ctrl-C or a failed stop,
        # so the screen is never left off because this script gave up. The
        # command goes first: nothing that could fail may come before it.
        adb_shell('start dji_gui_lcd; [ "$(getprop dji.gui_lcd)" = "0" ]'
                  ' && setprop dji.gui_lcd 1', timeout=10)
        print("  start dji_gui_lcd...")
    if not gone:
        print("  FAIL: old GUI process did not exit")
        return False

    pid, state = _wait_gui_running(6)
    if not pid:
        print("  Not running yet, retrying through setprop dji.gui_lcd 0 -> 1...")
        adb_shell("setprop dji.gui_lcd 0; setprop dji.gui_lcd 1", timeout=10)
        pid, state = _wait_gui_running(6)

    ok = True

    def check(label, passed, detail=""):
        nonlocal ok
        ok = ok and passed
        print(f"  {label}: {'OK' if passed else 'FAIL'}{' - ' + detail if detail else ''}")

    check("init.svc.dji_gui_lcd = running", state == "running",
          state or "(empty)")
    check("New PID", bool(pid) and pid != old_pid,
          f"{old_pid or 'none'} -> {pid or 'none'}")

    new_errors = _init_errors() - errors_before
    check("No init errors in dmesg", not new_errors, "; ".join(sorted(new_errors)))

    if pid:
        domain = _process_domain(pid)
        check("Process domain", PROCESS_DOMAIN in domain, domain or "(unknown)")

        _, exe = adb_shell(f"readlink /proc/{pid}/exe", timeout=10)
        check("Running from installed path", exe.strip() == GUI_PATH, exe.strip())
        exe_sha = remote_sha256(f"/proc/{pid}/exe")
        check("Running binary SHA256", exe_sha == expected_sha, str(exe_sha))

        print("  Watching PID for 20 seconds...")
        stable = True
        for _ in range(5):
            time.sleep(4)
            if _gui_pid() != pid:
                stable = False
                break
        check("PID stable (not crash-looping)", stable,
              "" if stable else f"PID {pid} gone or changed")

    check("No new tombstones", _tombstones() == tombstones_before)
    return ok


def restart_gui(expected_sha):
    """Restart the GUI on the patched binary; roll back to stock if unhealthy.

    Returns True if the patched GUI is running and healthy.
    """
    if restart_and_check(expected_sha):
        return True

    # The rollback must not be cut off: ignore Ctrl-C, hang-up and kill.
    mod_common.set_signals(signal.SIG_IGN)
    print("\n  Patched GUI failed its checks. Rolling back to stock...")
    if not rollback_to_stock_link():
        print("  ROLLBACK FAILED. Do NOT power-cycle. Run:")
        print("    sudo $(which python3) scripts/restore_gui_open_gate.py")
        return False
    if restart_and_check(STOCK_SHA256):
        print("  Stock GUI restored and running.")
    else:
        # rollback_to_stock_link() verified contents, owner, mode and label,
        # so nothing is left to repair on disk.
        print("  The stock binary is installed and verified (contents and label),")
        print("  but the live restart could not be confirmed. Check the screen;")
        print("  a power-cycle will start the stock GUI.")
    return False


def finish_existing_patch(local_path):
    """Handle a binary that is already patched (e.g. an interrupted earlier run).

    Confirms it is exactly stock + these patches, correctly labelled, and that
    the running GUI is executing it; restarts (with rollback) if it is not.
    """
    with open(local_path, "rb") as f:
        data = bytearray(f.read())
    _drop_copy(local_path)
    patched_sha = hashlib.sha256(data).hexdigest()
    for p in PATCHES:
        data[p["offset"]:p["offset"]+4] = p["original"]
    if hashlib.sha256(data).hexdigest() != STOCK_SHA256:
        print("ERROR: Binary is patched but is not the known stock build underneath.")
        return 1
    if not check_meta(GUI_PATH, len(data)):
        print("ERROR: Patched binary has the wrong owner, mode or label.")
        print("  Run: sudo $(which python3) scripts/restore_gui_open_gate.py")
        return 1
    pid = _gui_pid()
    if pid and remote_sha256(f"/proc/{pid}/exe") == patched_sha:
        print("  This patch set is already installed and running. Nothing to do.")
        finalize_system()
        return 0
    print("  Patched binary is installed but the GUI is not running it. Restarting...")

    def restart():
        if not restart_gui(patched_sha):
            print("ERROR: Patched GUI did not come up healthy.")
            return 1
        finalize_system()
        return 0
    return guarded(restart)


def recover_to_stock():
    """After an interrupt: stock binary installed, verified and running.

    Returns True once the stock binary is at GUI_PATH with the right owner,
    mode and label. The GUI is then restarted on it unless it already runs it.
    """
    adb_remount_rw()
    if remote_sha256(GUI_PATH) == STOCK_SHA256:
        ok = relabel_and_verify(GUI_PATH, STOCK_SHA256)
        print(f"  Installed binary is stock: {'verified' if ok else 'NOT verified'}")
    else:
        ok = rollback_to_stock_link()
    if not ok:
        return False
    # The file is now verified stock. What follows only concerns the running
    # process, and must not turn that result into a failure.
    try:
        pid = _gui_pid()
        if pid and remote_sha256(f"/proc/{pid}/exe") == STOCK_SHA256:
            print("  The stock GUI is running.")
            return True
        running = restart_and_check(STOCK_SHA256)
    except Exception as e:
        print(f"  (restart check: {e!r})")
        running = False
    if running:
        print("  Stock GUI restored and running.")
    else:
        print("  The stock binary is installed and verified (contents and label),")
        print("  but the live restart could not be confirmed. Check the screen;")
        print("  a power-cycle will start the stock GUI.")
    return True


def guarded(step):
    """Run step() so that an interrupt cannot leave an unchecked binary.

    From here a closed terminal or a kill is handled like Ctrl-C, and printing
    cannot fail. On any of them, or on an error, the stock binary is put back
    and the GUI restarted on it, with further signals ignored. Returns step()'s
    result; 3 if that recovery could not finish; otherwise the interrupt or
    error continues once the stock GUI is back.
    """
    old_handlers = mod_common.get_signals()
    try:
        mod_common.safe_output()
        mod_common.set_signals(mod_common.raise_interrupt)
        return step()
    except BaseException as e:
        mod_common.set_signals(signal.SIG_IGN)
        stock = False
        try:
            print("\nInterrupted while the GUI binary was being installed or checked"
                  + ("." if isinstance(e, KeyboardInterrupt) else f": {e!r}"))
            print("  Going back to the stock binary...")
            stock = recover_to_stock()
            finalize_system()
        except BaseException:
            pass
        if not stock:
            print("  The stock binary could NOT be confirmed. Do NOT power-cycle.")
            print("  Reconnect and run: sudo $(which python3) scripts/restore_gui_open_gate.py")
            return 3                     # say so in the exit code
        raise
    finally:
        mod_common.restore_signals(old_handlers)


def install_and_restart(local_path):
    """Steps 8 to 10: install the patched binary, verify it, restart the GUI.

    Returns 0, or 1 with the stock binary back in place where that was
    possible (the messages say which)."""
    print("\n[8] Applying patches...")
    patched_sha = apply_patches(local_path)
    if not patched_sha:
        if remote_sha256(GUI_PATH) == STOCK_SHA256:
            print("ERROR: Patch failed. The stock binary is still installed.")
            print("  If in doubt: sudo $(which python3) scripts/restore_gui_open_gate.py")
        else:
            # The rename may have happened and the rollback may not have
            # (for example the ADB link dropped in between).
            print("ERROR: Patch failed and the installed binary could not be")
            print("  confirmed as stock. Do NOT power-cycle. Reconnect and run:")
            print("    sudo $(which python3) scripts/restore_gui_open_gate.py")
        return 1

    print("\n[9] Verifying patches...")
    if not verify_patches():
        mod_common.set_signals(signal.SIG_IGN)
        print("ERROR: Verification failed. Rolling back to stock...")
        if not rollback_to_stock_link():
            print("  Rollback failed. Do NOT restart the GUI or power-cycle.")
            print("  Run: sudo $(which python3) scripts/restore_gui_open_gate.py")
        return 1

    print("\n[10] Restarting GUI...")
    if not restart_gui(patched_sha):
        print("ERROR: Patched GUI did not come up healthy. Patch NOT applied.")
        return 1
    return 0


def finalize_system():
    """Flush and return /system to read-only. Not fatal if the remount fails."""
    adb_shell("sync", timeout=60)
    rc, out = adb_shell("mount -o remount,ro /system", timeout=20)
    if rc == 0:
        print("  /system: synced, read-only")
    else:
        print(f"  /system: synced; remount read-only failed ({out})")


def main():
    parser = argparse.ArgumentParser(
        description="Deploy a patch set to dji_gui_lcd (none by default)")
    parser.add_argument("--patch-set", metavar="NAME",
                        help="Patch set to install (see --list-patch-sets)")
    parser.add_argument("--experimental", action="store_true",
                        help="Required for patch sets marked experimental")
    parser.add_argument("--list-patch-sets", action="store_true",
                        help="Describe the available patch sets and exit")
    parser.add_argument("--port", help="Serial port (auto-detected if omitted)")
    parser.add_argument("--verbose", action="store_true",
                        help="Show DUSS protocol debug output")
    parser.add_argument("--manual", action="store_true",
                        help="Manual TetherKit/ADB setup (multi-terminal)")
    parser.add_argument("--tetherkit-bin", help="Path to tetherkit-cli binary")
    mod_common.add_desqueeze_argument(parser)
    args = parser.parse_args()
    mod_common.VERBOSE = args.verbose

    # Decide what to install before touching the camera or asking for sudo.
    if args.list_patch_sets:
        print_patch_sets()
        return 0
    if not args.patch_set:
        print("No patch set selected, so nothing was done.\n")
        print_patch_sets()
        print("\nTo return a patched camera to stock:")
        print("  sudo $(which python3) scripts/restore_gui_open_gate.py")
        return 2
    chosen = PATCH_SETS.get(args.patch_set)
    if chosen is None:
        print(f"Unknown patch set '{args.patch_set}'.\n")
        print_patch_sets()
        return 2
    if chosen["experimental"] and not args.experimental:
        print(f"Patch set '{args.patch_set}' is experimental. Its notes say what "
              "has and has not been observed on a camera.")
        print("Read its notes below, then pass --experimental to install it.\n")
        print_patch_sets()
        return 2
    PATCHES[:] = chosen["patches"]
    mod_common.require_root()            # also with --manual

    log_path = setup_logging(__file__)
    print("DJI Ronin 4D — Deploy GUI patch set")
    print(f"Patch set: {args.patch_set}"
          f"{' (EXPERIMENTAL)' if chosen['experimental'] else ''} - {chosen['summary']}")
    if log_path:
        print(f"Log file: {log_path}")

    print("\n[0] Environment...")
    log_environment()

    if not mod_common.check_dependencies():
        return 1

    # --- Phase 1: RCAM + network setup ---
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

    # --- Phase 2: ADB operations ---

    if not check_selinux_permissive():
        return 1

    print("\n[4] Checking dm-verity state...")
    if not adb_check_voff():
        print("\n  VOFF not present. Prepare the camera first, then power-cycle it:")
        print(f"    {mod_common.PREPARE_COMMAND}")
        return 1
    if not mod_common.check_head_for_apply():
        return 1
    if not mod_common.check_desqueeze_for_apply(args.desqueeze_off_confirmed):
        return 1

    print("\n[5] Remounting /system read-write...")
    if not adb_remount_rw():
        print("ERROR: Failed to remount /system read-write.")
        return 1

    print("\n[6] Pulling and checking GUI state...")
    state, local_path = pull_and_check()
    if state == "patched":
        return finish_existing_patch(local_path)
    elif state == "error":
        print("ERROR: Could not read GUI binary.")
        return 1
    elif state == "unknown":
        print("ERROR: GUI binary has unexpected bytes at patch offsets.")
        print("  It is a different firmware version, or it carries another patch set.")
        print("  To return to stock: sudo $(which python3) scripts/restore_gui_open_gate.py")
        _drop_copy(local_path)
        return 1
    with open(local_path, "rb") as f:
        pulled_sha = hashlib.sha256(f.read()).hexdigest()
    if pulled_sha != STOCK_SHA256:
        print("ERROR: GUI binary is not the known stock build.")
        print(f"  SHA256 {pulled_sha}, expected {STOCK_SHA256}")
        _drop_copy(local_path)
        return 1
    if not check_meta(GUI_PATH, os.path.getsize(local_path)):
        print("ERROR: Installed GUI binary has unexpected owner, mode or label.")
        print("  Run this command first:")
        print("    sudo $(which python3) scripts/restore_gui_open_gate.py")
        _drop_copy(local_path)
        return 1
    rc, out = adb_shell("df -k /system", timeout=10)
    fields = out.splitlines()[-1].split() if rc == 0 and out else []
    if len(fields) >= 4 and fields[3].isdigit() and int(fields[3]) < 50 * 1024:
        print(f"ERROR: Only {int(fields[3]) // 1024} MB free on /system; need 50 MB.")
        _drop_copy(local_path)
        return 1
    print(f"  State: {state} (stock SHA256 verified, ready to patch)")

    print("\n[7] Backing up dji_gui_lcd...")
    if not backup_gui():
        print("ERROR: Backup failed. Aborting.")
        _drop_copy(local_path)
        return 1
    try:
        with open(local_path, "rb") as f:
            mod_common.local_backup_save(GUI_PATH, f.read(), STOCK_SHA256)
    except OSError as e:
        print(f"  WARNING: no local copy of dji_gui_lcd on this Mac ({e}). Continuing.")

    rc = guarded(lambda: install_and_restart(local_path))
    if rc != 0:
        return rc

    print("\n[11] Finalizing...")
    finalize_system()

    print("\n" + "=" * 60)
    print(f"GUI PATCH SET INSTALLED: {args.patch_set}")
    print("=" * 60)
    print(chosen["done"])
    if chosen["experimental"]:
        print("This set is experimental: whether the camera accepts the request is")
        print("exactly what is being tested.")
    print("Check the touchscreen before power-cycling: the first reboot runs with")
    print("SELinux enforcing. If the GUI does not appear after a reboot, reconnect")
    print("and run the restore script.")
    print(f"\nRollback link: {GUI_STOCK_LINK}")
    print(f"Backup: {GUI_BACKUP}")
    print(f"Restore: sudo $(which python3) scripts/restore_gui_open_gate.py")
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
