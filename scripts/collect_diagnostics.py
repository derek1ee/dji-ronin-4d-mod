#!/usr/bin/env python3
"""Collect diagnostics from the camera into one .zip file. Read-only.

Run this when a script or the camera did something unexpected, and send the
.zip file to the person who helps you. It changes nothing on the camera: it
stops and starts no service, mounts nothing and writes no file there. Every
camera command is a read. (The session start is the same as in every script
here: the debug bridge, SELinux permissive and ADB for this power cycle.)

What it collects, and why:

  - The camera service's own log and the full Android log. They hold only
    the last few minutes, so the script reads them first.
  - The kernel log (dmesg): init's lines about a service that stopped.
  - The crash records in /data/tombstones: when the camera service stops on
    an assertion or a fault, Android writes one with the file name, the line
    number and the call stack. They stay after a power cycle.
  - The lists of /blackbox/camera/log, its perf_trace folder and
    /blackbox/system/coredump. The camera service writes a perf_trace file,
    named with the time and its PID, each time it stops abnormally. The
    perf_trace files are binary, and the script cannot clean them, so it
    copies them only with --perf-trace (the newest ones, if they are small).
    Core dumps are never copied: they are copies of the service's memory.
  - The state of each mod: the SHA-256 of every file a mod changes, compared
    with the values in the scripts (stock, new, other).
  - Some settings (display desqueeze, video format, focus mode, lens profile
    name and a few others), the processes, the free space and the clock.

Privacy. The camera's logs contain serial numbers (the camera, the sensor
and the lens), a Wi-Fi key on the kernel command line, and can contain
network names. Before anything is saved, the script replaces what it
recognises with marks like <removed:serial> and <removed:key>, and
writes the kind and the count of the replaced values (never the values) to
REMOVED_VALUES.txt. No program can promise that it found every value:
read the files before you send them, and send them privately, not on a
public issue. The script prints no such value on the terminal.

The result is logs/diagnostics_<date>_<time>/ and the same folder as a .zip,
owned by you.

Other scripts can call save_crash_records() to save the crash records before
they put files back (it starts no session and never raises).

Exit codes:
   0  the .zip file was written (the list shows any item that failed)
   1  not possible: no session with the camera, or nothing could be saved
   2  usage
 130  interrupted (what was read before that is saved)

Requires: Python 3.6+, pyserial, adb, TetherKit (see requirements.txt).

Usage:
  sudo $(which python3) scripts/collect_diagnostics.py
  sudo $(which python3) scripts/collect_diagnostics.py --perf-trace
"""
import argparse
import atexit
import contextlib
import datetime
import hashlib
import io
import json
import os
import pwd
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mod_common

# Used from mod_common (all exist in the published "mods" release and in the
# current one): ADB_TARGET, VERBOSE, setup_logging(),
# add_session_arguments(), start_session().
ADB_TARGET = mod_common.ADB_TARGET

# --- What is read ---------------------------------------------------------------

TOMBSTONE_DIR = "/data/tombstones"
PERF_TRACE_DIR = "/blackbox/camera/log/perf_trace"
CAMERA_LOG_DIR = "/blackbox/camera/log"
COREDUMP_DIR = "/blackbox/system/coredump"
HEAD_LINK = "/data/camera/dji_default_camera_us_json_link"
SETTINGS_FILES = ("/data/camera/dji_current_camera_imx410_us.json",
                  "/data/camera/dji_current_camera_imx366_us.json")

# DJI's log hook. The camera service writes its messages through this library
# and not into the normal log; DJI's own /system/bin/start_dji_camera.sh and
# cam_log_dump.sh use it the same way. It is used here only if the camera's
# copy is the stock file of firmware 01.05.1802 (build 17995).
HOOK_PATH = "/system/lib64/libdcam_hook.so"
HOOK_STOCK_SHA256 = "665bc95b9816b77b69d445178dd5986025d18514d16fe37b401f6bebd52a7672"

# Limits. A file larger than its limit is not copied (logs keep their newest
# part). Android keeps 10 tombstones; the count limit is only a safeguard.
MAX_TOMBSTONES = 32
MAX_TOMBSTONE_BYTES = 8 * 1024 * 1024
MAX_PERF_TRACE_FILES = 2
MAX_PERF_TRACE_BYTES = 16 * 1024 * 1024
MAX_LOG_BYTES = 64 * 1024 * 1024
MAX_SETTINGS_BYTES = 4 * 1024 * 1024

# Time limits in seconds, by kind of command.
LIMITS = {"quick": 15, "list": 20, "hash": 60, "log": 120, "pull": 120,
          "state": 240}
# After this many commands in a row at their time limit, the script checks if
# the camera still answers (see Collector._answered).
SILENT_LIMIT = 3

# Every file a mod changes: (mod, name, camera path, {sha256: state}).
# The values are those in the scripts (mod_common.py, apply_gui_open_gate.py,
# apply_open_gate_playback.py, apply_open_gate_af.py). A file whose state the
# scripts decide by content, not by one hash, has an empty table.
MOD_FILES = (
    ("CFexpress unlock (config)", "plugins.conf", "/system/etc/plugins.conf", {
        "a9e10984aef478ad1c9fa8d43c4a2b84b830b2ef5b62479329b1cf25baee62b5": "stock",
        "00faaeede977390effaca50523b284a51ffdb5612fccaa790f7c1dc0f25e9ea0": "new"}),
    ("CFexpress unlock (retired library mod)", "top-mode library",
     "/system/lib64/camera/plugins/state/libdcam_cs_topmode_common_video.so", {
         "b1d4ca596c2c3bae54bcaf10327ddb84b4d12408bfad97ff65b9da0d6cb7f7cb": "stock",
         "8831976067ab44ad6bd7b978e649ba1e384e3ac22b5ce95ecf3cce22fc09974e": "new"}),
    ("Open gate: modes and autofocus", "sensor conf", "/system/etc/imx410_hg330.conf", {
        "0358762b39ec10c8439b22690f9eeb6b17e8a1fea7bff5495796f4ca4f70c8eb": "stock"}),
    ("Open gate: dji_cst names", "service contexts",
     "/system/etc/selinux/plat_service_contexts", {}),
    ("Open gate: touchscreen program", "dji_gui_lcd", "/system/bin/dji_gui_lcd", {
        "cfa86df734e3fd80e51592f255c5dc8e9521f09a02c3cf7d8153856b4c6f2bc3": "stock",
        "601d31b9fa5db7622faaec8bd125b173d2428820874a4b3875edf32dccdd4199": "new"}),
    ("Open gate: playback", "IQ file", "/system/etc/iq/hg330_imx410_config.bin", {
        "eb56891715869cad529184efeba46b34cd9e750a3a67621428d1355617cd3b54": "stock",
        "1069d9aa4b92ca11e8134c6374009664f87ca332b4306e523dd88dfb07c58e42": "new"}),
    ("Open gate: playback", "stream-group library",
     "/system/lib64/camera/plugins/stream_group/libdcam_stream_group.so", {
         "437804e831b607a18bd9769be7ff73f95c696cb3c14b9df64ada9cc22efc2fee": "stock",
         "ac74817c63627b23853fdaf743c920529a3740b61ef185d56c3046bccd5ee6b3": "new"}),
    ("Open gate: playback", "scaler library", "/system/lib64/libOmxVideoGdcPyramidGen.so", {
        "867c345243f621e3c914dfa0af284a79f75c58b89c4d459bf358af3b7f7d6be1": "stock",
        "95949494fc5c80c53538dce66716d16b1e37329b177b43a20596ccc536e1f642": "new"}),
    ("Open gate: autofocus", "HAL library",
     "/system/lib64/camera/plugins/hal/libdcam_cam_info_e2_hg330_native.so", {
         "daf18f5675e1e9ec32d5dd59eb2e16850696ff50e43422fd12ca9f2ad278d5df": "stock",
         "ece9af71cf5bcd3ad91ab2e1e4307b6ede0f0c8a7a3bfae0b6a6426a3a1f43f0": "new"}),
    ("Log hook (used by this script)", "libdcam_hook.so", HOOK_PATH, {
        HOOK_STOCK_SHA256: "stock"}),
)

# Settings copied from the camera's settings file. Only these keys: the file
# also holds names that a user typed (LUT names, clip metadata), and those
# are not copied.
SETTINGS_KEYS = (
    "display_desqueeze", "v_format", "v_storage_format", "v_quality",
    "video_standard", "venc_strategy", "focus_mode", "afc_sensitivity",
    "mf_control_mode", "focus_region", "zoom_focus", "lens_calib_name",
    "hdmi_output_mode", "hdmi_output_area", "vout_param", "video_lut_mode",
    "hdmi_lut_mode", "lcd_lut_mode", "remote_lut_mode", "ei_mode",
    "shutter_type", "tc_run_mode",
)
# Top-level keys of the settings file that say which version it is.
SETTINGS_HEAD_KEYS = ("version", "usu_enable")

SAFE_NAME = re.compile(r"[A-Za-z0-9._+-]+\Z")
SHA_RE = re.compile(r"[0-9a-f]{64}\Z")

SEND_LINES = ("Read the files before you send them. "
              "Send them privately, not on a public issue.")


# --- Removing identity values ---------------------------------------------------

def _mark(kind):
    return f"<removed:{kind}>"


# A value after one of these keys is a serial number or a device identity.
_ID_KEYS = (r"[A-Za-z0-9_.]*(?:serial(?:[_ ]?(?:no|num|number))?|_sn|sn)"
            r"|imei|meid|uuid|guid|cid|chip_?id|cpu_?id|device_?id|board_?id"
            r"|hw_?id|hardware_?id|android_?id|machine_?id")
_NET_KEYS = (r"ssid|bssid|hostname|host_name|wifi_?name|ap_?name|bt_?name"
             r"|bd_?addr|bt_?addr|mac_?addr(?:ess)?|hwaddr|ether")
_NAME_KEYS = (r"device_?name|nick_?name|user_?name|owner|operator|director"
              r"|account|e_?mail|uav_?name")
_LOC_KEYS = r"gps[A-Za-z_]*|lat(?:itude)?|lon(?:gitude)?|lng|altitude"
# A key whose name ends in one of these words holds a secret (for example
# wifi_key=... on the kernel command line). Only with "=" or ":" after the
# key: "debug key hit, code:3" and "Key type asymmetric" are not such keys.
_SECRET_KEYS = (r"[A-Za-z0-9_.-]*(?:key|password|passwd|passphrase|pass_?word"
                r"|passcode|pin_?code|psk|pwd|token|secret)\d{0,2}")
# Between a secret key and its value: ":" or "=", or the form "key[value]" of
# the camera's logs.
_SECRET_SEP = r"(?:[\"']?\s*[:=]\s*[\"'\[(]?|\[[\"']?)"
# The value. In quotes it goes to the closing quote (a passphrase can have
# spaces). With no quotes it ends at the first space.
_SECRET_VALUE = r"""(?:(?<=")[^"\n]+(?=")|(?<=')[^'\n]+(?=')|[^\s"',;\])]+)"""
# Values after a secret key that are plainly a key code, a flag or a word.
_NOT_SECRET = re.compile(r"(?:KEY_[A-Z0-9_]+|0[xX][0-9A-Fa-f]{1,4}|null|none|true|false"
                         r"|unknown|invalid|down|up|pressed|released|press|release"
                         r"|long|short|hit|event|code|value|type|state|n/a)\Z", re.I)
# The Mac user's name after one of these keys (the scripts' logs have the
# line "SUDO_USER: <name>"). The name is replaced at any length.
_USER_KEYED = re.compile(r"(?<![A-Za-z0-9_])((?:SUDO_USER|USER|LOGNAME|USERNAME)"
                         r"[\"']?\s*[:=]\s*[\"']?)([^\s\"',;)\]]+)")
_NOT_A_USER = {"root", "n/a", "none", "shell", "system"}
# Between a key and its value: ": ", "=", "[", ":[", "(", " is ", or (for
# identities that logs print after a space) one space.
_SEP = r"(?:\s*[:=]\s*[\[(\"']?|\s*[\[(]\s*[\"']?|\s+is\s+)"
_VALUE = r"[A-Za-z0-9][A-Za-z0-9._:|+/-]{3,}"

_KEYED = (
    ("serial", re.compile(
        rf"(?<![A-Za-z0-9])({_ID_KEYS})({_SEP}|\s+)({_VALUE})", re.I)),
    ("network-name", re.compile(
        rf"(?<![A-Za-z0-9_])({_NET_KEYS})({_SEP}|\s+)([^\s\],;)\"']{{2,}})", re.I)),
    ("name", re.compile(
        rf"(?<![A-Za-z0-9_])({_NAME_KEYS})({_SEP})([^\],;)\"'\n]{{1,64}})", re.I)),
    # The touchscreen program's line about a paired device.
    ("name", re.compile(r"(Uav type\[\d+\], )(name)(\[)([^\]\n]*)")),
    ("location", re.compile(
        rf"(?<![A-Za-z0-9_])({_LOC_KEYS})({_SEP}|\s+)(-?\d+\.\d+)", re.I)),
    ("key", re.compile(
        rf"(?<![A-Za-z0-9])({_SECRET_KEYS})({_SECRET_SEP})({_SECRET_VALUE})", re.I)),
)

# The kernel command line (one line of dmesg). Only the values of these keys
# stay. They are the same on every camera with this firmware, or they are a
# state that a debug session needs (the slot, SELinux, the hardware version).
# The value of every other key is replaced: a list of the keys that must go
# cannot know a key that DJI adds later.
_CMDLINE = re.compile(r"(Kernel command line:[ \t]*)([^\n]*)")
_CMDLINE_KEEP = {
    "earlycon", "console", "user_debug", "audit", "pcie_ports", "mp_state",
    "splashboot", "coherent_pool", "uio_pdrv_genirq.of_id", "kmemleak", "maxcpus",
    "security", "loglevel", "panic", "init", "root", "rootfstype", "rootwait",
    "androidboot.hardware", "androidboot.selinux", "androidboot.veritymode",
    "androidboot.verity", "androidboot.slot_suffix", "androidboot.android_dt_dir",
    "androidboot.hw_version", "androidboot.secure_debug", "androidboot.mode",
}
# Words with no "=" that stay. A baud rate (digits only, 7 at most) and the
# filler characters at the end of the line also stay.
_CMDLINE_WORDS = {"quiet", "pd_ignore_unused", "clk_ignore_unused", "ro", "rw",
                  "rootwait", "debug", "skip_initramfs"}
_CMDLINE_SERIAL = re.compile(rf"(?:{_ID_KEYS})\Z", re.I)
_CMDLINE_SECRET = re.compile(rf"(?:{_SECRET_KEYS})\Z", re.I)
_PATTERNS = (
    ("mac-address", re.compile(r"(?<![0-9A-Fa-f:.-])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}"
                               r"(?![0-9A-Fa-f:-])")),
    ("mac-address", re.compile(r"\bfe80::[0-9A-Fa-f:]+")),
    ("name", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"
                        r"(?![A-Za-z0-9])")),
    # A token shaped like a DJI serial number: 10 to 24 capital letters and
    # digits, with at least 2 of each.
    ("serial-shaped", re.compile(
        r"(?<![A-Za-z0-9_])(?=[A-Z0-9]*[0-9][A-Z0-9]*[0-9])(?=[A-Z0-9]*[A-Z][A-Z0-9]*[A-Z])"
        r"[A-Z0-9]{10,24}(?![A-Za-z0-9_])")),
)
# A row of a memory or stack dump: an address, then data words. The words can
# hold pieces of any text the service had in memory, and a memory row also
# shows them as text. A stack row that names a library (one data word, then a
# path) is a return address and is kept. A "/" in the text column of a memory
# row does not make it a stack row.
_MEMORY_ROW = re.compile(r"^(.*?\b[0-9a-f]{8,16})((?:\s{1,3}[0-9a-f]{8,16}\b)+)(.*)$")
_STACK_LIBRARY = re.compile(r"\s+/[A-Za-z0-9._+/-]+(?: \([^)\n]*\))?\s*$")
_MAC_HOME = re.compile(r"/(?:Users|home)/[^/\s\"':]+")
# User names that are also ordinary words in a log are not replaced as words.
_COMMON_WORDS = {"root", "admin", "user", "test", "camera", "dji", "mac", "shell",
                 "system", "android", "staff", "wheel", "guest", "media", "video"}


class Redactor:
    """Replaces identity values in text with fixed marks, and counts them."""

    def __init__(self):
        self.counts = {}         # (file label, kind) -> count
        self.values = set()      # values seen after an identity key (never saved)
        self.local = []          # (compiled pattern, kind) for this Mac's user
        self.homes = []          # this Mac's user folders, as text
        self._add_local_user()

    def _add_local_user(self):
        names, homes = set(), set()
        for key in ("SUDO_USER", "USER", "LOGNAME"):
            if os.environ.get(key):
                names.add(os.environ[key])
        try:
            names.add(pwd.getpwuid(int(os.environ["SUDO_UID"])).pw_name)
        except (KeyError, ValueError):
            pass
        names.discard("root")
        full = set()
        for name in list(names):
            try:
                entry = pwd.getpwnam(name)
            except KeyError:
                continue
            homes.add(entry.pw_dir)
            full.add(entry.pw_gecos.split(",")[0].strip())
        homes.add(os.path.expanduser("~"))
        for home in sorted(homes, key=len, reverse=True):
            if home and home not in ("/", "/var/root", "/root"):
                self.homes.append(home)
                self.local.append((re.compile(re.escape(home)), "mac-user-folder"))
        try:
            host = os.uname().nodename
        except (AttributeError, OSError):
            host = ""
        for part in {host, host.split(".")[0]}:
            if len(part) >= 4 and part.lower() not in ("localhost",):
                self.local.append((re.compile(re.escape(part)), "mac-name"))
        for name in sorted(full, key=len, reverse=True):       # the user's full name
            if len(name) >= 4 and name.lower() not in _COMMON_WORDS:
                self.local.append((re.compile(
                    rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])"), "mac-user"))
        for name in sorted(names, key=len, reverse=True):
            esc = re.escape(name)
            if len(name) >= 3 and name.lower() not in _COMMON_WORDS:
                self.local.append((re.compile(
                    rf"(?<![A-Za-z0-9_]){esc}(?![A-Za-z0-9_])"), "mac-user"))
                continue
            # A short name can be an ordinary word in the camera's logs ("li",
            # "a"). It is replaced only where the text shows a user: after a
            # user key (_USER_KEYED, for every name), in "uid=501(name)", in
            # "name@host", and as the owner in a file list.
            self.local.append((re.compile(
                rf"(?<=\d\(){esc}(?=\))"
                rf"|(?<![A-Za-z0-9_.-]){esc}(?=@[A-Za-z0-9])"
                rf"|(?<=\s){esc}(?=\s+(?:staff|wheel|admin|everyone)\s)"), "mac-user"))

    def _count(self, label, kind, n=1):
        if n:
            self.counts[(label, kind)] = self.counts.get((label, kind), 0) + n

    def _is_identity(self, kind, value, sep=":"):
        """False for a value that is plainly a small number, a flag or an
        ordinary word. After a key and only a space (no ':' '=' '['), a value
        counts only if it has a digit: "sn changed" is not a serial."""
        loose = not sep.strip()
        if value.lstrip("[(\"'").startswith("<removed:"):
            return False              # a mark that an earlier rule wrote
        if kind == "location":
            return True
        if kind == "key":
            return len(value) >= 4 and not _NOT_SECRET.match(value)
        if kind in ("name", "network-name"):
            return not loose or any(ch.isdigit() for ch in value)
        core = value.strip("._:|+/-")
        if len(core) < 4:
            return False
        if core.isdigit():
            return len(core) >= 8
        if not any(ch.isdigit() for ch in core) and (loose or len(core) < 8):
            return False
        if core.lower() in ("null", "none", "true", "false", "unknown", "invalid",
                            "success", "failed", "fail", "done", "error"):
            return False
        return True

    def learn(self, text):
        """First pass: remember the values that follow an identity key, and
        the user names in /Users/<name> paths."""
        for m in _MAC_HOME.finditer(text):
            name = m.group(0).rsplit("/", 1)[1]
            if len(name) >= 3 and name.lower() not in _COMMON_WORDS and name != "Shared":
                self.values.add(name)
        for kind, rx in _KEYED:
            if kind == "location":
                continue
            for m in rx.finditer(text):
                value = m.group(m.lastindex)
                if kind == "key":
                    # A secret is searched for at other places if it is long
                    # enough, has a digit (a value of letters only can be an
                    # ordinary word or a setting's name) and is not a simple
                    # pattern like 00000000.
                    if (self._is_identity(kind, value) and len(value) >= 6
                            and len(set(value)) >= 4
                            and any(ch.isdigit() for ch in value)
                            and not (value.isdigit() and len(value) < 8)):
                        self.values.add(value)
                    continue
                if self._is_identity(kind, value, m.group(m.lastindex - 1)):
                    core = value.strip("._:|+/-[]() ")
                    # Only a value that cannot be an ordinary word is searched
                    # for at other places.
                    if (len(core) >= 5 and not core.isdigit()
                            and (kind != "serial" or any(ch.isdigit() for ch in core))):
                        self.values.add(core)
                        if core.upper().startswith("0X") and len(core) >= 7:
                            self.values.add(core[2:])

    def line(self, text, label):
        """Return one line with the identity values replaced."""
        for rx, kind in self.local:
            text, n = rx.subn(_mark(kind), text)
            self._count(label, kind, n)
        text, n = _MAC_HOME.subn(
            lambda m: "/" + m.group(0).split("/")[1] + "/" + _mark("mac-user"), text)
        self._count(label, "mac-user-folder", n)

        def user(m):
            if m.group(2).lower() in _NOT_A_USER or m.group(2).startswith("<removed:"):
                return m.group(0)
            self._count(label, "mac-user")
            return m.group(1) + _mark("mac-user")
        text = _USER_KEYED.sub(user, text)
        if "command line:" in text:
            text = _CMDLINE.sub(lambda m: m.group(1) + self._cmdline(m.group(2), label), text)

        m = _MEMORY_ROW.match(text)
        if m and not (len(m.group(2).split()) == 1 and _STACK_LIBRARY.match(m.group(3))):
            text = m.group(1) + "  " + _mark("memory")
            self._count(label, "memory-row")

        for kind, rx in _KEYED:
            def repl(m, kind=kind):
                value = m.group(m.lastindex)
                if not self._is_identity(kind, value, m.group(m.lastindex - 1)):
                    return m.group(0)
                self._count(label, kind)
                return m.group(0)[:m.start(m.lastindex) - m.start(0)] + _mark(kind)
            text = rx.sub(repl, text)
        for value in self._sorted_values():
            if value in text:
                n = text.count(value)
                text = text.replace(value, _mark("repeat"))
                self._count(label, "repeat-of-a-removed-value", n)
        for kind, rx in _PATTERNS:
            text, n = rx.subn(_mark(kind), text)
            self._count(label, kind, n)
        return text

    def _cmdline(self, rest, label):
        """The kernel command line: keep the values of the keys in
        _CMDLINE_KEEP, replace the value of every other key."""
        out = []
        for part in re.split(r"(\s+)", rest):
            key, eq, value = part.partition("=")
            if not part or part.isspace() or not part.strip("@"):
                pass
            elif not eq:
                if not (part in _CMDLINE_WORDS or (part.isdigit() and len(part) <= 7)
                        or part.startswith("<removed:")):
                    part = _mark("boot-value")
                    self._count(label, "boot-value")
            elif key not in _CMDLINE_KEEP and value and not value.startswith("<removed:"):
                kind = ("key" if _CMDLINE_SECRET.match(key) else
                        "serial" if _CMDLINE_SERIAL.match(key) else "boot-value")
                part = key + "=" + _mark(kind)
                self._count(label, kind)
            out.append(part)
        return "".join(out)

    def _sorted_values(self):
        if getattr(self, "_sorted_for", None) != len(self.values):
            self._sorted = sorted(self.values, key=len, reverse=True)
            self._sorted_for = len(self.values)
        return self._sorted

    def text(self, text, label):
        return "".join(self.line(part, label) for part in text.splitlines(True))

    def binary_has_identity(self, data):
        """True if a binary file holds a value this run saw after an identity
        key, a MAC address in text form, or this Mac's user folder. A binary
        file cannot be cleaned, so such a file is not saved."""
        for value in self.values:
            raw = value.encode("utf-8", "replace")
            if raw in data or raw.decode("utf-8", "replace").encode("utf-16-le") in data:
                return True
        if re.search(rb"(?<![0-9A-Fa-f:.-])(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f:-])",
                     data):
            return True
        return any(home.encode() in data for home in self.homes)

    def report(self):
        lines = [
            "Values that the script replaced before it saved the files.",
            "This list has the kind and the count only, never a value.",
            "",
            "Marks: <removed:serial> a value after a serial or identity key;",
            "<removed:serial-shaped> a token with the shape of a serial number;",
            "<removed:repeat> a value that was removed at another place;",
            "<removed:key> a value after a key, password or token name;",
            "<removed:boot-value> a value on the kernel command line that is not",
            "in the script's list of values that stay;",
            "<removed:network-name>, <removed:mac-address>, <removed:name>,",
            "<removed:location>; <removed:mac-user>, <removed:mac-user-folder> and",
            "<removed:mac-name> for this Mac; <removed:memory> the data words of a",
            "memory or stack dump row.",
            "",
            "The script cannot find every identity value. Read the files.",
            "",
        ]
        if not self.counts:
            lines.append("Nothing was replaced.")
        by_file = {}
        for (label, kind), n in self.counts.items():
            by_file.setdefault(label, {})[kind] = n
        for label in sorted(by_file):
            lines.append(f"{label}:")
            for kind in sorted(by_file[label]):
                lines.append(f"    {kind}: {by_file[label][kind]}")
        return "\n".join(lines) + "\n"


# --- The camera: read commands only ----------------------------------------------

def _run_adb(args, timeout, out_path=None):
    """Run adb with a time limit. Returns (rc, data, note). With out_path the
    output goes to that file and data is None. rc None means the time limit
    or a start failure; note says which. Never raises."""
    own = out_path is None
    try:
        if own:
            fd, out_path = tempfile.mkstemp(prefix="diag_out_")
            os.close(fd)
        with open(out_path, "wb") as out, tempfile.TemporaryFile() as err:
            try:
                proc = subprocess.Popen(["adb", "-s", ADB_TARGET] + list(args),
                                        stdin=subprocess.DEVNULL, stdout=out, stderr=err)
            except OSError:
                return None, b"" if own else None, "adb could not be run"
            try:
                rc = proc.wait(timeout=timeout)
                note = ""
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
                rc, note = None, f"time limit ({int(timeout)} s)"
            if rc not in (0, None) and not note:
                err.seek(0)
                absent = b"No such file or directory" in err.read(4096)
                note = "no such file" if absent else f"exit code {rc}"
        data = None
        if own:
            with open(out_path, "rb") as f:
                data = f.read()
        return rc, data, note
    except OSError as e:
        return None, b"" if own else None, f"local error ({e.__class__.__name__})"
    finally:
        if own and out_path and os.path.exists(out_path):
            try:
                os.unlink(out_path)
            except OSError:
                pass


class Collector:
    """Reads items from the camera into a private temporary folder, then
    writes cleaned copies into the output folder. Nothing here raises to the
    caller: a failed item is recorded and the next item runs."""

    def __init__(self, deadline=None, say=print):
        self.raw = tempfile.mkdtemp(prefix="ronin4d_diag_")   # mode 700, removed at the end
        # It holds the camera's files before they are cleaned: it must not stay
        # after any end of the script.
        atexit.register(shutil.rmtree, self.raw, ignore_errors=True)
        self.silent = 0          # commands in a row that reached their time limit
        self.gone = False        # the camera does not answer: no more commands
        self.items = []          # dicts: name, file, kind, status, note, reason
        self.commands = []       # (seconds, limit, status, command text)
        self.redactor = Redactor()
        self.deadline = deadline
        self.say = say
        self.binary = set()

    # -- low level --
    def _limit(self, kind):
        limit = LIMITS[kind]
        if self.deadline is not None:
            limit = min(limit, self.deadline - time.monotonic())
        return limit

    def _answered(self, rc, note):
        """After each command. When SILENT_LIMIT commands in a row reached
        their time limit, one short read shows if the camera still answers.
        If it does not, no more commands are sent: each would wait its full
        time limit."""
        if rc is not None or not note.startswith("time limit"):
            self.silent = 0
            return
        self.silent += 1
        if self.silent < SILENT_LIMIT:
            return
        limit = self._limit("quick")
        if limit > 1:
            start = time.monotonic()
            rc, data, _ = _run_adb(["shell", "echo alive"], limit)
            alive = rc == 0 and b"alive" in (data or b"")
            self.commands.append((time.monotonic() - start, limit,
                                  "ok" if alive else "no answer", "echo alive"))
            if alive:
                self.silent = 0
                return
        self.gone = True
        self.say("  The camera does not answer. The other items are not read.")

    def shell(self, cmd, kind="quick", to_file=None):
        """One read command on the camera. Returns (ok, text, note)."""
        limit = self._limit(kind)
        if self.gone or limit <= 1:
            why = "the camera does not answer" if self.gone else "no time left"
            self.commands.append((0.0, 0, f"skipped: {why}", cmd))
            return False, "", why
        start = time.monotonic()
        path = os.path.join(self.raw, to_file) if to_file else None
        rc, data, note = _run_adb(["shell", cmd], limit, out_path=path)
        took = time.monotonic() - start
        self.commands.append((took, limit, note or "ok", cmd))
        self._answered(rc, note)
        text = data.decode("utf-8", "replace") if data is not None else ""
        return rc == 0, text, note

    def pull(self, remote, local_name, max_bytes):
        """Copy one camera file. Returns (ok, note)."""
        limit = self._limit("pull")
        if self.gone or limit <= 1:
            why = "the camera does not answer" if self.gone else "no time left"
            self.commands.append((0.0, 0, f"skipped: {why}", f"pull {remote}"))
            return False, why
        local = os.path.join(self.raw, local_name)
        start = time.monotonic()
        rc, _, note = _run_adb(["pull", remote, local], limit)
        self.commands.append((time.monotonic() - start, limit, note or "ok", f"pull {remote}"))
        self._answered(rc, note)
        if rc != 0 or not os.path.isfile(local):
            self._drop(local)
            return False, note or "not copied"
        if os.path.getsize(local) > max_bytes:
            self._drop(local)
            return False, f"larger than the limit ({max_bytes // (1024 * 1024)} MB)"
        return True, ""

    def _drop(self, path):
        try:
            if os.path.exists(path):
                os.unlink(path)
        except OSError:
            pass

    def record(self, name, reason, file=None, status="ok", note="", kind="text"):
        self.items.append({"name": name, "file": file, "status": status,
                           "note": note, "reason": reason, "kind": kind})
        mark = {"ok": "OK", "failed": "FAILED", "skipped": "not copied"}.get(status, status)
        self.say(f"  {name}: {mark}" + (f" - {note}" if note else ""))

    def write_raw(self, name, text):
        with open(os.path.join(self.raw, name), "w", encoding="utf-8",
                  errors="replace") as f:
            f.write(text)

    # -- items --
    def command_item(self, name, reason, cmd, file, kind="quick", empty_ok=True):
        ok, text, note = self.shell(cmd, kind)
        if not ok and not text.strip():
            self.record(name, reason, status="failed", note=note or "no answer")
            return ""
        if not text.strip() and not empty_ok:
            self.record(name, reason, status="failed", note="empty answer")
            return ""
        self.write_raw(file, text if text.endswith("\n") else text + "\n")
        self.record(name, reason, file=file, note=note if not ok else "")
        return text

    def log_item(self, name, reason, cmd, file):
        """A log that can be large and slow: straight to a file, the newest
        MAX_LOG_BYTES kept."""
        ok, _, note = self.shell(cmd, "log", to_file=file)
        path = os.path.join(self.raw, file)
        size = os.path.getsize(path) if os.path.exists(path) else 0
        if size == 0:
            self._drop(path)
            self.record(name, reason, status="failed", note=note or "empty answer")
            return
        notes = []
        if not ok:
            notes.append(f"not complete: {note}")
        if size > MAX_LOG_BYTES:
            with open(path, "rb") as f:
                f.seek(size - MAX_LOG_BYTES)
                tail = f.read()
            cut = tail.find(b"\n")
            with open(path, "wb") as f:
                f.write(tail[cut + 1:] if cut >= 0 else tail)
            notes.append(f"only the newest {MAX_LOG_BYTES // (1024 * 1024)} MB kept")
        self.record(name, reason, file=file, note="; ".join(notes))

    def listing(self, name, reason, folder, file):
        """ls -l of a camera folder. Returns [(file name, size, time text)]."""
        ok, text, note = self.shell(f"ls -l {folder}/", "list")
        if not ok:
            # ls prints its error on stderr; the answer is then empty.
            self.record(name, reason, status="failed",
                        note=(note or "no answer") + " (the folder is absent or cannot be read)")
            return None
        self.write_raw(file, text if text.endswith("\n") else text + "\n")
        entries = []
        for line in text.splitlines():
            m = re.match(r"^-\S+\s+\d+\s+\S+\s+\S+\s+(\d+)\s+(\d{4}-\d\d-\d\d \d\d:\d\d)\s+(.+)$",
                         line.strip())
            if m:
                entries.append((m.group(3), int(m.group(1)), m.group(2)))
                continue
            fields = line.split()
            if line.startswith("-") and len(fields) >= 6:      # another date format
                entries.append((fields[-1], int(fields[4]) if fields[4].isdigit() else 0,
                                " ".join(fields[5:-1])))
        self.record(name, reason, file=file, note=f"{len(entries)} file(s)")
        return entries

    def files_from(self, title, reason, folder, entries, prefix, max_files, max_bytes,
                   binary=False):
        """Copy the newest files of a listed folder."""
        entries = sorted(entries, key=lambda e: (e[2], e[0]), reverse=True)
        for index, (fname, size, when) in enumerate(entries):
            if not SAFE_NAME.match(fname):
                self.record(f"{title} (a file with an unusual name)", reason,
                            status="skipped", note="the name has characters that are not copied")
                continue
            item = f"{title} {fname}"
            if index >= max_files:
                self.record(item, reason, status="skipped",
                            note=f"only the newest {max_files} are copied")
                continue
            if size > max_bytes:
                self.record(item, reason, status="skipped",
                            note=f"{size // 1024} kB, larger than the limit "
                                 f"({max_bytes // (1024 * 1024)} MB)")
                continue
            local = f"{prefix}{fname}" + ("" if binary else ".txt")
            ok, note = self.pull(f"{folder}/{fname}", local, max_bytes)
            if not ok:
                self.record(item, reason, status="failed", note=note)
                continue
            if binary:
                self.binary.add(local)
            self.record(item, reason, file=local, kind="binary" if binary else "text",
                        note=f"{when}, {size} bytes")

    def sha256(self, path):
        ok, text, _ = self.shell(f"sha256sum {path}", "hash")
        digest = text.split()[0].lower() if ok and text.split() else ""
        return digest if SHA_RE.match(digest) else ""

    # -- output --
    def finish(self, out_dir):
        """Second pass: clean every text file into out_dir. Returns the list
        of saved file names. The private folder is removed."""
        saved = []
        try:
            texts = [i for i in self.items if i["file"] and i["kind"] == "text"]
            seen = set()
            for item in texts:
                if item["file"] in seen:
                    continue
                seen.add(item["file"])
                try:
                    with open(os.path.join(self.raw, item["file"]), "r", encoding="utf-8",
                              errors="replace") as f:
                        for line in f:
                            self.redactor.learn(line)
                except OSError:
                    pass
            done = set()
            for item in self.items:
                name = item["file"]
                if not name or name in done:
                    continue
                done.add(name)
                src, dst = os.path.join(self.raw, name), os.path.join(out_dir, name)
                try:
                    if item["kind"] == "binary":
                        with open(src, "rb") as f:
                            data = f.read()
                        if self.redactor.binary_has_identity(data):
                            item.update(status="skipped", file=None,
                                        note="not saved: it holds an identity value "
                                             "and a binary file cannot be cleaned")
                            self.redactor._count(name, "binary-file-not-saved")
                            continue
                        with open(dst, "wb") as f:
                            f.write(data)
                    else:
                        with open(src, "r", encoding="utf-8", errors="replace") as fin, \
                                open(dst, "w", encoding="utf-8") as fout:
                            for line in fin:
                                fout.write(self.redactor.line(line, name))
                    saved.append(name)
                except OSError as e:
                    item.update(status="failed", file=None,
                                note=f"could not be saved ({e.__class__.__name__})")
        finally:
            shutil.rmtree(self.raw, ignore_errors=True)
        return saved


# --- The items --------------------------------------------------------------------

def collect_volatile(c):
    """What is lost first: the clock, the processes and the logs."""
    c.command_item("Clock and uptime",
                   "To match the camera's times with your Mac's times",
                   "date '+%Y-%m-%d %H:%M:%S %z'; date -u '+%Y-%m-%d %H:%M:%S UTC'; uptime",
                   "clock.txt")
    c.write_raw("mac_clock.txt", datetime.datetime.now().astimezone()
                .strftime("%Y-%m-%d %H:%M:%S %z") + "\n")
    c.items.append({"name": "Mac clock", "file": "mac_clock.txt", "status": "ok", "note": "",
                    "reason": "To match the camera's times with your Mac's times",
                    "kind": "text", "from_camera": False})
    c.command_item("Camera service and touchscreen program (PIDs)",
                   "Shows if they run, and a changed PID shows a restart",
                   "echo dji_camera3: $(pidof dji_camera3); echo dji_gui_lcd: $(pidof dji_gui_lcd)",
                   "pids.txt")

    hook = c.sha256(HOOK_PATH)
    reason = "The camera service's own messages: the cause of a stop is here"
    if hook == HOOK_STOCK_SHA256:
        c.log_item("Camera service log", reason,
                   f"LD_PRELOAD={HOOK_PATH.rsplit('/', 1)[1]} logcat -d -v threadtime",
                   "camera_service_log.txt")
    elif not hook:
        c.record("Camera service log", reason, status="skipped",
                 note="DJI's log hook library is absent or cannot be read")
    else:
        c.record("Camera service log", reason, status="skipped",
                 note="the log hook library is not DJI's stock file, so it is not used")
    c.log_item("Android log (all buffers)",
               "The other programs' messages and Android's crash reports",
               "logcat -b all -d -v threadtime", "logcat_all.txt")
    c.log_item("Kernel log (dmesg)",
               "init's lines about a service that stopped, and driver errors",
               "dmesg", "dmesg.txt")


def collect_crash_records(c, perf_trace=True):
    reason = "Android's crash reports: the assertion or fault and the call stack"
    entries = c.listing("Tombstone list", reason, TOMBSTONE_DIR, "tombstones_list.txt")
    if entries:
        c.files_from("Tombstone", reason, TOMBSTONE_DIR, entries, "",
                     MAX_TOMBSTONES, MAX_TOMBSTONE_BYTES)
    reason = ("The camera service writes one file, named with the time and its PID, "
              "each time it stops abnormally")
    entries = c.listing("perf_trace list", reason, PERF_TRACE_DIR, "perf_trace_list.txt")
    if entries and not perf_trace:
        c.record("perf_trace files", reason, status="skipped",
                 note="binary files are copied only with --perf-trace")
    if entries and perf_trace:
        c.files_from("perf_trace file", reason, PERF_TRACE_DIR, entries, "perf_trace__",
                     MAX_PERF_TRACE_FILES, MAX_PERF_TRACE_BYTES, binary=True)
    c.listing("Camera log folder list", "Which log files the camera keeps",
              CAMERA_LOG_DIR, "camera_log_list.txt")
    c.listing("Core dump list (the files are never copied)",
              "The names give the time and the PID of each crash",
              COREDUMP_DIR, "coredump_list.txt")


def collect_system(c):
    c.command_item("Firmware build, SELinux mode, service states",
                   "The scripts are made for one firmware build",
                   "echo build: $(getprop ro.build.display.id); "
                   "echo build type: $(getprop ro.build.type); "
                   "echo selinux: $(getenforce); "
                   "getprop | grep -E '^\\[(init\\.svc\\.[^]]*|sys\\.boot_completed)\\]'",
                   "system.txt")
    c.command_item("Processes", "Which programs run", "ps -A", "processes.txt", kind="list")
    c.command_item("Free space and mounts",
                   "A full partition stops crash reports; /system read-only or read-write",
                   "df -h /data /blackbox /system 2>&1; "
                   "grep -E ' /(system|data|blackbox) ' /proc/mounts",
                   "storage.txt", kind="list")
    c.command_item("Files in /data",
                   "The backup files and marks that the mod scripts keep there",
                   "ls -l /data/", "data_list.txt", kind="list")


def classify(table, digest):
    if not digest:
        return "unknown (not readable)"
    if digest in table:
        return table[digest]
    return "other" if len(table) > 1 else "not stock (see the note)" if table else "no fixed value"


def collect_mod_state(c, wrapper=True):
    """The SHA-256 of every file a mod changes, with its state."""
    reason = "Which mods are installed, and whether each file is complete"
    lines = ["State of each file that a mod changes. Read-only.",
             "stock = DJI's file. new = the mod's file. other = a different file.",
             "The sensor conf has many valid states (modes moved, autofocus lines):",
             "for it, 'not stock' is normal with open gate installed.", ""]
    rows = []
    for mod, name, path, table in MOD_FILES:
        digest = c.sha256(path)
        state = classify(table, digest)
        rows.append({"mod": mod, "file": name, "path": path, "sha256": digest, "state": state})
        lines.append(f"{state:<24} {digest or '-':<64}  {path}   [{mod}]")
    ok, text, _ = c.shell("pidof dji_gui_lcd")
    pid = text.split()[0] if ok and text.split() and text.split()[0].isdigit() else ""
    gui = next(entry for entry in MOD_FILES if entry[2] == "/system/bin/dji_gui_lcd")
    if pid:
        digest = c.sha256(f"/proc/{pid}/exe")
        state = classify(gui[3], digest)
        rows.append({"mod": gui[0], "file": "running program",
                     "path": "/proc/<pid>/exe", "sha256": digest, "state": state})
        lines.append(f"{state:<24} {digest or '-':<64}  the running dji_gui_lcd")
    else:
        lines.append("unknown                  the running dji_gui_lcd: no PID")
    c.write_raw("mod_state.txt", "\n".join(lines) + "\n")
    c.write_raw("mod_state.json", json.dumps(rows, indent=1) + "\n")
    known = sum(1 for r in rows if r["sha256"])
    c.record("State of each mod (file hashes)", reason, file="mod_state.txt",
             status="ok" if known else "failed", note=f"{known} of {len(rows)} files read")
    if known:
        c.items.append({"name": "State of each mod (data)", "file": "mod_state.json",
                        "status": "ok", "note": "", "reason": reason, "kind": "text"})
    if wrapper and known:
        _wrapper_state(c, reason)
    elif wrapper:
        c.record("Open gate status table", reason, status="skipped",
                 note="no file hash could be read, so this table was not read")


def _wrapper_state(c, reason):
    """The open-gate wrapper's own status table (read-only), if that script is
    here. It knows the states that need the file's content. Optional."""
    if c._limit("state") < 60:
        c.record("Open gate status table", reason, status="skipped", note="no time left")
        return
    if any("time limit" in status for _, _, status, _ in c.commands):
        # The wrapper's reads have their own time limits (up to 120 s each).
        c.record("Open gate status table", reason, status="skipped",
                 note="the camera answered slowly, so this optional table was not read")
        return
    buf = io.StringIO()
    try:
        import open_gate
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            state = open_gate.read_state()
            open_gate.print_state(state)
        simple = {k: v for k, v in state.items()
                  if isinstance(v, (str, int, bool, list, tuple, type(None)))}
        c.write_raw("open_gate_status.txt", buf.getvalue() + "\n"
                    + json.dumps(simple, indent=1, default=str) + "\n")
        c.record("Open gate status table", reason, file="open_gate_status.txt")
    except BaseException as e:           # also SystemExit from an imported script
        if isinstance(e, KeyboardInterrupt):
            raise
        c.record("Open gate status table", reason, status="failed",
                 note=f"the wrapper's status could not be read ({e.__class__.__name__})")


def decode_setting(key, raw):
    """A readable form of some values. Returns text or None."""
    digits = raw.split(";", 1)[0].strip()
    if not re.fullmatch(r"(?:[0-9a-fA-F]{2})+", digits):
        return None
    data = bytes.fromhex(digits)
    if key == "display_desqueeze" and len(data) == 4:
        return f"{struct.unpack('<f', data)[0]:.3f}"
    if key == "lens_calib_name":
        text = data.split(b"\0", 1)[0].decode("utf-8", "replace")
        return text if text.isprintable() else None
    if key in ("zoom_focus", "focus_region") and len(data) >= 12:
        return ", ".join(f"{v:.4f}" for v in struct.unpack("<3f", data[:12]))
    return None


def extract_settings(data):
    """Pure. From the bytes of a settings file, the chosen keys with the path
    of names that leads to each. Returns (rows, note)."""
    try:
        tree = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return [], "the file is not complete JSON"
    rows = []
    if isinstance(tree, dict):
        for key in SETTINGS_HEAD_KEYS:
            if isinstance(tree.get(key), str):
                rows.append({"where": "", "key": key, "value": tree[key][:64]})

    def node_name(node):
        value = node.get("node_key") if isinstance(node, dict) else None
        if isinstance(value, str):
            m = re.search(r"name=([A-Za-z0-9_]+)", value)
            return m.group(1) if m else value.split(";", 1)[0][:16]
        return ""

    def walk(node, where):
        if isinstance(node, dict):
            name = node_name(node)
            here = where + [name] if name else where
            for key, value in node.items():
                if key in SETTINGS_KEYS and isinstance(value, str):
                    row = {"where": "/".join(here), "key": key, "value": value[:400]}
                    decoded = decode_setting(key, value)
                    if decoded is not None:
                        row["decoded"] = decoded
                    rows.append(row)
                elif key == "cur_node" and isinstance(value, str):
                    rows.append({"where": "/".join(here), "key": "cur_node",
                                 "value": value[:64]})
                else:
                    walk(value, here + ([key] if isinstance(value, dict) else []))
        elif isinstance(node, list):
            for value in node:
                walk(value, where)
    walk(tree, [])
    return rows, ""


def collect_settings(c):
    reason = ("Display desqueeze, video format, focus mode, lens profile name: "
              "the conditions of a fault")
    ok, text, _ = c.shell(f"readlink {HEAD_LINK}")
    lines = [f"Sensor head link: {text.strip() if ok and text.strip() else 'not readable'}", ""]
    found = False
    for path in SETTINGS_FILES:
        short = path.rsplit("/", 1)[1]
        local = "raw_" + short
        ok, note = c.pull(path, local, MAX_SETTINGS_BYTES)
        if not ok and note == "no such file":
            # Each sensor head has its own settings file.
            lines.append(f"{short}: not on this camera")
            continue
        if not ok:
            lines.append(f"{short}: not read ({note})")
            continue
        try:
            with open(os.path.join(c.raw, local), "rb") as f:
                rows, note = extract_settings(f.read())
        except OSError:
            rows, note = [], "local read error"
        finally:
            c._drop(os.path.join(c.raw, local))     # the whole file is never saved
        if note:
            lines.append(f"{short}: {note}")
            continue
        found = found or bool(rows)
        lines.append(f"{short}: {len(rows)} value(s)")
        for row in rows:
            extra = f"   = {row['decoded']}" if "decoded" in row else ""
            lines.append(f"    {row['where'] or '(top)'}: {row['key']} = {row['value']}{extra}")
        lines.append("")
    lines.append("The camera saves a changed setting some seconds after the change.")
    c.write_raw("settings.txt", "\n".join(lines) + "\n")
    c.record("Settings (chosen keys only)", reason, file="settings.txt",
             status="ok" if found else "failed",
             note="" if found else "no settings file could be read")


# --- Output -----------------------------------------------------------------------

def _logs_dir():
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")


def _give_to_real_user(path):
    """Under sudo, make path belong to the user who ran sudo. Never raises."""
    if os.geteuid() != 0:
        return
    try:
        os.chown(path, int(os.environ["SUDO_UID"]), int(os.environ["SUDO_GID"]))
    except (KeyError, ValueError, OSError):
        pass


def _contents_text(c, title, saved):
    lines = [title, "",
             "Read the files before you send them.",
             "Send them privately, not on a public issue.",
             "REMOVED_VALUES.txt lists the kinds of values that the script replaced.",
             ""]
    for item in c.items:
        state = {"ok": "saved", "failed": "FAILED", "skipped": "not copied"}[item["status"]]
        target = item["file"] if item["file"] in saved else "-"
        lines.append(f"{state:<11} {item['name']}")
        lines.append(f"            file: {target}")
        if item["note"]:
            lines.append(f"            note: {item['note']}")
        lines.append(f"            why:  {item['reason']}")
    lines += ["", "Camera commands (all are reads), with time used and time limit:"]
    for took, limit, status, cmd in c.commands:
        lines.append(f"  {took:6.1f} s of {int(limit):>3} s  {status:<22} {cmd}")
    return "\n".join(lines) + "\n"


def write_output(c, base_name, title, run_log=None):
    """Clean and save everything, then make the .zip. Returns (folder, zip
    path, saved names) or (None, None, []). Never raises."""
    try:
        logs = _logs_dir()
        os.makedirs(logs, exist_ok=True)
        _give_to_real_user(logs)
        out_dir = os.path.join(logs, base_name)
        os.makedirs(out_dir, mode=0o700)
        _give_to_real_user(out_dir)
    except OSError as e:
        shutil.rmtree(c.raw, ignore_errors=True)
        c.say(f"  ERROR: the output folder could not be made ({e.__class__.__name__}).")
        return None, None, []
    saved = c.finish(out_dir)
    try:
        if run_log and os.path.isfile(run_log):
            try:
                with open(run_log, "r", encoding="utf-8", errors="replace") as fin, \
                        open(os.path.join(out_dir, "run_log.txt"), "w", encoding="utf-8") as fout:
                    for line in fin:
                        fout.write(c.redactor.line(line, "run_log.txt"))
                saved.append("run_log.txt")
            except OSError:
                pass
        extra = {"CONTENTS.txt": c.redactor.text(_contents_text(c, title, saved), "CONTENTS.txt"),
                 "REMOVED_VALUES.txt": None}
        extra["REMOVED_VALUES.txt"] = c.redactor.report()
        for name, text in extra.items():
            with open(os.path.join(out_dir, name), "w", encoding="utf-8") as f:
                f.write(text)
            saved.append(name)
        zip_path = out_dir + ".zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            for name in sorted(saved):
                z.write(os.path.join(out_dir, name), f"{base_name}/{name}")
        for name in saved:
            path = os.path.join(out_dir, name)
            os.chmod(path, 0o600)
            _give_to_real_user(path)
        os.chmod(zip_path, 0o600)
        _give_to_real_user(zip_path)
        return out_dir, zip_path, saved
    except (OSError, zipfile.BadZipFile, ValueError) as e:
        c.say(f"  ERROR: the output could not be completed ({e.__class__.__name__}).")
        return out_dir, None, saved


def _stamp():
    return datetime.datetime.now().strftime("%Y%m%d_%H%M%S")


def save_crash_records(label="crash", max_seconds=90, say=print):
    """For another script, before it puts files back after a failed check.

    Saves the logs and the crash records as they are now: the camera service
    log, the Android log, dmesg, the tombstones and the perf_trace list.
    Read-only on the camera. It uses the ADB session that the caller already
    has, asks nothing, takes at most about max_seconds, and never raises.
    Returns the path of the .zip file, or None.
    """
    try:
        label = re.sub(r"[^A-Za-z0-9_-]", "_", str(label))[:40] or "crash"
        say("  Saving the crash records (read-only)...")
        c = Collector(deadline=time.monotonic() + max_seconds, say=lambda *_: None)
        try:
            collect_volatile(c)
            collect_crash_records(c, perf_trace=False)
        except Exception:
            pass
        _, zip_path, saved = write_output(
            c, f"crash_records_{label}_{_stamp()}",
            "Crash records, saved by a script before it put files back")
        if zip_path:
            failed = sum(1 for i in c.items if i["status"] == "failed")
            say(f"  Crash records saved: {zip_path}"
                + (f" ({failed} item(s) could not be read)" if failed else ""))
            say(f"  {SEND_LINES}")
        else:
            say("  The crash records could not be saved.")
        return zip_path
    except BaseException as e:
        if isinstance(e, KeyboardInterrupt):
            raise
        try:
            say("  The crash records could not be saved.")
        except Exception:
            pass
        return None


def collect_all(args, run_log=None):
    c = Collector()
    groups = (
        ("[4] Reading the logs (they hold only the last minutes)...",
         lambda: collect_volatile(c)),
        ("[5] Reading the crash records...",
         lambda: collect_crash_records(c, perf_trace=args.perf_trace)),
        ("[6] Reading the system state...", lambda: collect_system(c)),
        ("[7] Reading the state of each mod...", lambda: collect_mod_state(c)),
        ("[8] Reading the settings...", lambda: collect_settings(c)),
    )
    interrupted = False
    try:
        for title, group in groups:
            print("\n" + title)
            try:
                group()
            except Exception as e:       # a fault of this script: the other groups still run
                c.record(title.split("] ", 1)[1].rstrip("."), "", status="failed",
                         note=f"script error ({e.__class__.__name__})")
    except KeyboardInterrupt:
        interrupted = True
        print("\n  Interrupted. Saving what was read...")
        c.record("The run", "", status="failed", note="interrupted before the end")
    print("\n[9] Removing identity values and saving...")
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass
    out_dir, zip_path, saved = write_output(
        c, f"diagnostics_{_stamp()}", "Diagnostics from the camera", run_log=run_log)
    if not zip_path:
        print("ERROR: the diagnostics could not be saved.")
        return 1
    ok = sum(1 for i in c.items if i["status"] == "ok")
    failed = [i for i in c.items if i["status"] == "failed"]
    skipped = [i for i in c.items if i["status"] == "skipped"]
    print("\n" + "=" * 64)
    print("DIAGNOSTICS SAVED")
    print("=" * 64)
    print(f"File to send:  {zip_path}")
    print(f"Same content:  {out_dir}/")
    print(f"Contents: {ok} item(s) saved, {len(failed)} failed, {len(skipped)} not copied.")
    for item in c.items:
        if item["status"] == "ok" and item["file"]:
            print(f"  {item['file']:<34} {item['name']}")
    for item in failed + skipped:
        word = "FAILED" if item["status"] == "failed" else "not copied"
        print(f"  {word}: {item['name']}" + (f" - {item['note']}" if item["note"] else ""))
    removed = sum(n for (_, kind), n in c.redactor.counts.items())
    print(f"  REMOVED_VALUES.txt                 {removed} value(s) replaced (kinds and counts)")
    print(f"\n{SEND_LINES}")
    if not any(i["status"] == "ok" and i.get("from_camera", True) for i in c.items):
        print("ERROR: no item could be read from the camera.")
        return 1
    return 130 if interrupted else 0


def main():
    parser = argparse.ArgumentParser(
        description="Collect diagnostics from the camera into one .zip file "
                    "(read-only on the camera)")
    parser.add_argument("--perf-trace", action="store_true",
                        help="Also copy the newest perf_trace files. They are binary: "
                             "the script cannot remove identity values from them. "
                             "Without this option, only their list is copied")
    mod_common.add_session_arguments(parser)
    args = parser.parse_args()
    mod_common.VERBOSE = args.verbose

    log_path = mod_common.setup_logging(__file__)
    print("DJI Ronin 4D — Collect diagnostics (read-only on the camera)")
    if not mod_common.start_session(args):
        print("ERROR: no session with the camera. Nothing was collected.")
        return 1
    return collect_all(args, run_log=log_path)


if __name__ == "__main__":
    try:
        rc = main()
    except KeyboardInterrupt:
        print("\nAborted.")
        rc = 130
    except Exception as e:
        print(f"\nUnexpected error: {e.__class__.__name__}")
        rc = 1
    sys.exit(rc)
